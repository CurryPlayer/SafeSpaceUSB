#!/usr/bin/env python3
"""
limited_hid.py
--------------
100% Linux User-Space "Limited HID Driver" equivalent for SafeSpaceUSB
(inspired by GoodUSB Section 4.4, implemented purely in User Space).

How it works:
1. Locates all /dev/input/eventX device nodes created by the kernel for the target USB device.
2. Acquires an exclusive grab via ioctl(fd, EVIOCGRAB, 1) so the host display server
   (Wayland/X11/libinput) and virtual consoles (tty) receive NO raw events from the device.
3. Creates a virtual input device via /dev/uinput that registers ONLY the permitted
   volume/mute key capabilities (KEY_VOLUMEUP, KEY_VOLUMEDOWN, KEY_MUTE, KEY_MICMUTE).
4. Inspects every incoming EV_KEY event in user space:
   - Permitted keys (Volume Up, Volume Down, Mute) are forwarded to /dev/uinput.
   - All other keys and key combinations (A-Z, 0-9, ENTER, CTRL, ALT, WIN, etc.)
     are strictly blocked and logged to the console and files/limited_hid_blocked.log.
"""

import fcntl
import os
import select
import struct
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Set

# ============================================================
#          LINUX INPUT / UINPUT KERNEL CONSTANTS
# ============================================================

# From <linux/input.h> and <linux/uinput.h> (64-bit Linux)
EVIOCGRAB = 0x40044590          # _IOW('E', 0x90, int)
UI_DEV_CREATE = 0x5501          # _IO('U', 1)
UI_DEV_DESTROY = 0x5502         # _IO('U', 2)
UI_DEV_SETUP = 0x405C5503       # _IOW('U', 3, struct uinput_setup [92 bytes])
UI_SET_EVBIT = 0x40045564       # _IOW('U', 100, int)
UI_SET_KEYBIT = 0x40045565      # _IOW('U', 101, int)

BUS_USB = 0x03

# Event types
EV_SYN = 0x00
EV_KEY = 0x01
SYN_REPORT = 0x00

# struct input_event on 64-bit Linux:
# struct timeval (tv_sec: int64, tv_usec: int64), __u16 type, __u16 code, __s32 value
INPUT_EVENT_STRUCT = struct.Struct("<qqHHi")
# struct uinput_setup:
# struct input_id (bustype: u16, vendor: u16, product: u16, version: u16), char name[80], u32 ff_effects_max
UINPUT_SETUP_STRUCT = struct.Struct("<4H80sI")

# ============================================================
#             ALLOWED vs. BLOCKED KEY DEFINITIONS
# ============================================================

KEY_MUTE = 113
KEY_VOLUMEDOWN = 114
KEY_VOLUMEUP = 115
KEY_MICMUTE = 248

# Strictly allowed keys in Limited HID mode
ALLOWED_LIMITED_HID_KEYS: Dict[int, str] = {
    KEY_MUTE: "KEY_MUTE",
    KEY_VOLUMEDOWN: "KEY_VOLUMEDOWN",
    KEY_VOLUMEUP: "KEY_VOLUMEUP",
    KEY_MICMUTE: "KEY_MICMUTE",
}

# Human-readable key code lookup table for security logging of blocked keystrokes
KEY_CODE_NAMES: Dict[int, str] = {
    1: "ESC", 2: "1", 3: "2", 4: "3", 5: "4", 6: "5", 7: "6", 8: "7", 9: "8", 10: "9", 11: "0",
    12: "MINUS", 13: "EQUAL", 14: "BACKSPACE", 15: "TAB",
    16: "Q", 17: "W", 18: "E", 19: "R", 20: "T", 21: "Y", 22: "U", 23: "I", 24: "O", 25: "P",
    26: "LEFTBRACE", 27: "RIGHTBRACE", 28: "ENTER", 29: "LEFTCTRL",
    30: "A", 31: "S", 32: "D", 33: "F", 34: "G", 35: "H", 36: "J", 37: "K", 38: "L",
    39: "SEMICOLON", 40: "APOSTROPHE", 41: "GRAVE", 42: "LEFTSHIFT", 43: "BACKSLASH",
    44: "Z", 45: "X", 46: "C", 47: "V", 48: "B", 49: "N", 50: "M",
    51: "COMMA", 52: "DOT", 53: "SLASH", 54: "RIGHTSHIFT", 55: "KPASTERISK",
    56: "LEFTALT", 57: "SPACE", 58: "CAPSLOCK",
    59: "F1", 60: "F2", 61: "F3", 62: "F4", 63: "F5", 64: "F6",
    65: "F7", 66: "F8", 67: "F9", 68: "F10", 87: "F11", 88: "F12",
    97: "RIGHTCTRL", 100: "RIGHTALT", 102: "HOME", 103: "UP", 104: "PAGEUP",
    105: "LEFT", 106: "RIGHT", 107: "END", 108: "DOWN", 109: "PAGEDOWN",
    110: "INSERT", 111: "DELETE",
    113: "KEY_MUTE", 114: "KEY_VOLUMEDOWN", 115: "KEY_VOLUMEUP",
    125: "LEFTMETA (WIN)", 126: "RIGHTMETA (WIN)", 127: "COMPOSE",
    248: "KEY_MICMUTE",
}

MODIFIER_CODES: Dict[int, str] = {
    29: "CTRL",
    97: "CTRL",
    42: "SHIFT",
    54: "SHIFT",
    56: "ALT",
    100: "ALT",
    125: "WIN",
    126: "WIN",
}

# Log file path
SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = (SCRIPT_DIR / ".." / ".." / ".." / "..").resolve()
LOG_FILE_PATH = PROJECT_ROOT / "files" / "limited_hid_blocked.log"


def get_key_name(code: int) -> str:
    return KEY_CODE_NAMES.get(code, f"KEY_CODE_{code}")


def _log_security_event(message: str):
    """Logs a Limited HID event to stdout and appends it to files/limited_hid_blocked.log."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    formatted = f"[{timestamp}] {message}"
    print(formatted)
    try:
        LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE_PATH, "a", encoding="utf-8") as f:
            f.write(formatted + "\n")
    except Exception:
        pass


# ============================================================
#            USER-SPACE LIMITED HID PROXY SESSION
# ============================================================

class LimitedHIDSession:
    """
    Manages the exclusive evdev grab and uinput virtual device for a single physical USB device.
    """

    def __init__(
        self,
        device_sys_path: str,
        device_info: dict,
        allowed_keys: Optional[Dict[int, str]] = None,
    ):
        self.device_sys_path = device_sys_path
        self.device_info = device_info
        self.allowed_keys = allowed_keys or ALLOWED_LIMITED_HID_KEYS
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.grabbed_fds: Dict[int, str] = {}
        self.uinput_fd: Optional[int] = None

        vid = device_info.get("vid", "0000")
        pid = device_info.get("pid", "0000")
        product = device_info.get("product_name", "USB Device")
        self.dev_label = f"{product} ({vid}:{pid} @ {Path(device_sys_path).name})"

    def _find_device_event_nodes(self, timeout_sec: float = 3.0) -> List[str]:
        """
        Finds all /dev/input/eventX character device nodes belonging to this USB device
        by walking its sysfs tree. Polls briefly after drivers_probe until udev creates the nodes.
        """
        sys_dir = Path(self.device_sys_path)
        deadline = time.time() + timeout_sec
        found_nodes: List[str] = []

        while time.time() < deadline:
            if not sys_dir.exists():
                break

            event_dirs = sorted(sys_dir.glob("**/input/input*/event*"))
            nodes = []
            for ev_dir in event_dirs:
                dev_node = f"/dev/input/{ev_dir.name}"
                if os.path.exists(dev_node):
                    nodes.append(dev_node)

            if nodes:
                found_nodes = nodes
                break

            time.sleep(0.01)

        return found_nodes

    def _create_uinput_proxy(self) -> Optional[int]:
        """
        Creates a virtual input device via /dev/uinput that registers ONLY the permitted
        volume/mute keys (KEY_VOLUMEUP, KEY_VOLUMEDOWN, KEY_MUTE, KEY_MICMUTE).
        """
        uinput_path = "/dev/uinput"
        if not os.path.exists(uinput_path):
            # Try loading uinput kernel module if not yet loaded
            os.system("modprobe uinput >/dev/null 2>&1")

        try:
            ufd = os.open(uinput_path, os.O_WRONLY | os.O_NONBLOCK)
        except Exception as e:
            print(f"[LIMITED-HID] [WARN] Could not open /dev/uinput ({e}). Allowed keys will not be re-injected.")
            return None

        try:
            # Enable EV_KEY and EV_SYN events on virtual device
            fcntl.ioctl(ufd, UI_SET_EVBIT, EV_KEY)
            fcntl.ioctl(ufd, UI_SET_EVBIT, EV_SYN)

            # Register ONLY the allowed keys on the virtual device
            for key_code in self.allowed_keys:
                fcntl.ioctl(ufd, UI_SET_KEYBIT, key_code)

            vid_int = int(self.device_info.get("vid", "0000"), 16)
            pid_int = int(self.device_info.get("pid", "0000"), 16)
            proxy_name = f"SafeSpaceUSB Limited HID ({vid_int:04x}:{pid_int:04x})".encode("utf-8")[:79]

            setup_data = UINPUT_SETUP_STRUCT.pack(
                BUS_USB,
                vid_int,
                pid_int,
                1,
                proxy_name.ljust(80, b"\x00"),
                0,
            )
            fcntl.ioctl(ufd, UI_DEV_SETUP, setup_data)
            fcntl.ioctl(ufd, UI_DEV_CREATE)
            return ufd
        except Exception as e:
            print(f"[LIMITED-HID] [WARN] Failed to configure /dev/uinput proxy: {e}")
            try:
                os.close(ufd)
            except Exception:
                pass
            return None

    def _emit_uinput_event(self, ev_type: int, ev_code: int, ev_value: int):
        """Forwards an allowed key event to the host via /dev/uinput."""
        if self.uinput_fd is None:
            return
        now = time.time()
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        try:
            pkt = INPUT_EVENT_STRUCT.pack(sec, usec, ev_type, ev_code, ev_value)
            syn = INPUT_EVENT_STRUCT.pack(sec, usec, EV_SYN, SYN_REPORT, 0)
            os.write(self.uinput_fd, pkt + syn)
        except Exception as e:
            print(f"[LIMITED-HID] [WARN] Could not write to uinput proxy: {e}")

    def start(self) -> bool:
        """
        Finds and grabs all input event nodes for the device, initializes the uinput proxy,
        and launches the background user-space keystroke filter thread.
        """
        event_nodes = self._find_device_event_nodes(timeout_sec=3.0)
        if not event_nodes:
            print(f"[LIMITED-HID] [INFO] No /dev/input/event* nodes found for {self.dev_label}.")
            return False

        for node in event_nodes:
            fd: Optional[int] = None
            try:
                fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
                fcntl.ioctl(fd, EVIOCGRAB, 1)
                self.grabbed_fds[fd] = node
                _log_security_event(
                    f"[LIMITED-HID] 🔒 Exclusively grabbed {node} for {self.dev_label} "
                    f"(Permitted keys: {', '.join(self.allowed_keys.values())})"
                )
            except Exception as e:
                print(f"[LIMITED-HID] [ERROR] Failed to grab {node}: {e}")
                if fd is not None and fd not in self.grabbed_fds:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
                # Fail-closed: if any event node cannot be exclusively grabbed, release all grabs and abort
                self._cleanup()
                return False

        if not self.grabbed_fds:
            return False

        self.uinput_fd = self._create_uinput_proxy()

        try:
            self.thread = threading.Thread(target=self._filter_loop, daemon=True)
            self.thread.start()
        except Exception as e:
            print(f"[LIMITED-HID] [ERROR] Failed to start filter thread for {self.dev_label}: {e}")
            self._cleanup()
            return False

        return True

    def _filter_loop(self):
        """
        Background loop that reads raw input_event structs from the grabbed device(s),
        forwards allowed volume/mute keys to uinput, and blocks + logs all other keys.
        """
        active_modifiers: Set[str] = set()
        event_size = INPUT_EVENT_STRUCT.size

        try:
            while not self.stop_event.is_set() and self.grabbed_fds:
                try:
                    ready_fds, _, _ = select.select(list(self.grabbed_fds.keys()), [], [], 0.2)
                except Exception:
                    break

                for fd in ready_fds:
                    try:
                        raw_data = os.read(fd, event_size * 16)
                    except BlockingIOError:
                        continue
                    except OSError:
                        # Device was unplugged or ejected
                        node_name = self.grabbed_fds.pop(fd, "unknown")
                        try:
                            os.close(fd)
                        except Exception:
                            pass
                        _log_security_event(
                            f"[LIMITED-HID] [INFO] Input node {node_name} disconnected for {self.dev_label}."
                        )
                        continue

                    if not raw_data:
                        continue

                    offset = 0
                    while offset + event_size <= len(raw_data):
                        _sec, _usec, ev_type, ev_code, ev_value = INPUT_EVENT_STRUCT.unpack_from(raw_data, offset)
                        offset += event_size

                        if ev_type != EV_KEY:
                            continue

                        # 1. Check if key is in the strict Limited HID whitelist (Volume Up/Down/Mute)
                        if ev_code in self.allowed_keys:
                            self._emit_uinput_event(EV_KEY, ev_code, ev_value)
                            if ev_value == 1:  # Key press
                                _log_security_event(
                                    f"[LIMITED-HID] ✅ [ALLOWED] {self.dev_label}: "
                                    f"Forwarded permitted key '{self.allowed_keys[ev_code]}' (code={ev_code})"
                                )
                            continue

                        # 2. Unauthorized key detected! Track modifiers to log key combinations clearly
                        if ev_code in MODIFIER_CODES:
                            mod_name = MODIFIER_CODES[ev_code]
                            if ev_value == 1:  # Modifier pressed
                                active_modifiers.add(mod_name)
                                _log_security_event(
                                    f"[LIMITED-HID] 🚫 [BLOCKED] {self.dev_label}: "
                                    f"Blocked unauthorized modifier key '{ get_key_name(ev_code) }' (code={ev_code})"
                                )
                            elif ev_value == 0:  # Modifier released
                                active_modifiers.discard(mod_name)
                            continue

                        # Log unauthorized key press (ev_value == 1) or autorepeat (ev_value == 2)
                        if ev_value == 1:
                            key_name = get_key_name(ev_code)
                            if active_modifiers:
                                combo_str = " + ".join(sorted(active_modifiers) + [key_name])
                                _log_security_event(
                                    f"[LIMITED-HID] 🚫 [BLOCKED] {self.dev_label}: "
                                    f"Blocked unauthorized key combination '[{combo_str}]' (code={ev_code})"
                                )
                            else:
                                _log_security_event(
                                    f"[LIMITED-HID] 🚫 [BLOCKED] {self.dev_label}: "
                                    f"Blocked unauthorized keystroke '{key_name}' (code={ev_code})"
                                )
        finally:
            self._cleanup()

    def stop(self):
        """Signals the filter loop to stop and cleans up grabbed nodes and uinput."""
        self.stop_event.set()
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=1.0)
        self._cleanup()

    def _cleanup(self):
        for fd, node in list(self.grabbed_fds.items()):
            try:
                fcntl.ioctl(fd, EVIOCGRAB, 0)
            except Exception:
                pass
            try:
                os.close(fd)
            except Exception:
                pass
        self.grabbed_fds.clear()

        if self.uinput_fd is not None:
            try:
                fcntl.ioctl(self.uinput_fd, UI_DEV_DESTROY)
            except Exception:
                pass
            try:
                os.close(self.uinput_fd)
            except Exception:
                pass
            self.uinput_fd = None


# ============================================================
#                 GLOBAL SESSION REGISTRY
# ============================================================

_ACTIVE_SESSIONS: Dict[str, LimitedHIDSession] = {}
_REGISTRY_LOCK = threading.Lock()


def start_limited_hid_for_device(device_sys_path: str, device_info: dict) -> bool:
    """
    Starts a User-Space Limited HID filter session for the given USB device sysfs path.
    Only Volume Up, Volume Down, and Mute keys are permitted; all other keys are blocked and logged.
    """
    with _REGISTRY_LOCK:
        if device_sys_path in _ACTIVE_SESSIONS:
            _ACTIVE_SESSIONS.pop(device_sys_path).stop()

        session = LimitedHIDSession(device_sys_path=device_sys_path, device_info=device_info)
        try:
            if session.start():
                _ACTIVE_SESSIONS[device_sys_path] = session
                return True
        except Exception as e:
            print(f"[LIMITED-HID] [ERROR] Unexpected error starting Limited HID for {device_sys_path}: {e}")
            try:
                session.stop()
            except Exception:
                pass
        return False


def stop_limited_hid_for_device(device_sys_path: str):
    """Stops an active Limited HID filter session for a specific USB device."""
    with _REGISTRY_LOCK:
        session = _ACTIVE_SESSIONS.pop(device_sys_path, None)
    if session:
        session.stop()


def stop_all_limited_hid():
    """Stops all active Limited HID filter sessions (called on daemon shutdown)."""
    with _REGISTRY_LOCK:
        sessions = list(_ACTIVE_SESSIONS.values())
        _ACTIVE_SESSIONS.clear()
    for session in sessions:
        try:
            session.stop()
        except Exception:
            pass
