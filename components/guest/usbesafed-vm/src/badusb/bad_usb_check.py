import sys
import time
from select import select

import evdev
from evdev import InputDevice
from evdev.ecodes import *

import host_communication

# Keyboard key code to character mappings
KEY_MAP_LOWER = {
    KEY_A: 'a', KEY_B: 'b', KEY_C: 'c', KEY_D: 'd', KEY_E: 'e',
    KEY_F: 'f', KEY_G: 'g', KEY_H: 'h', KEY_I: 'i', KEY_J: 'j',
    KEY_K: 'k', KEY_L: 'l', KEY_M: 'm', KEY_N: 'n', KEY_O: 'o',
    KEY_P: 'p', KEY_Q: 'q', KEY_R: 'r', KEY_S: 's', KEY_T: 't',
    KEY_U: 'u', KEY_V: 'v', KEY_W: 'w', KEY_X: 'x', KEY_Y: 'y', KEY_Z: 'z',
    KEY_1: '1', KEY_2: '2', KEY_3: '3', KEY_4: '4', KEY_5: '5',
    KEY_6: '6', KEY_7: '7', KEY_8: '8', KEY_9: '9', KEY_0: '0',
    KEY_MINUS: '-', KEY_EQUAL: '=', KEY_LEFTBRACE: '[', KEY_RIGHTBRACE: ']',
    KEY_SEMICOLON: ';', KEY_APOSTROPHE: "'", KEY_GRAVE: '`', KEY_BACKSLASH: '\\',
    KEY_COMMA: ',', KEY_DOT: '.', KEY_SLASH: '/', KEY_SPACE: ' '
}

KEY_MAP_UPPER = {
    KEY_A: 'A', KEY_B: 'B', KEY_C: 'C', KEY_D: 'D', KEY_E: 'E',
    KEY_F: 'F', KEY_G: 'G', KEY_H: 'H', KEY_I: 'I', KEY_J: 'J',
    KEY_K: 'K', KEY_L: 'L', KEY_M: 'M', KEY_N: 'N', KEY_O: 'O',
    KEY_P: 'P', KEY_Q: 'Q', KEY_R: 'R', KEY_S: 'S', KEY_T: 'T',
    KEY_U: 'U', KEY_V: 'V', KEY_W: 'W', KEY_X: 'X', KEY_Y: 'Y', KEY_Z: 'Z',
    KEY_1: '!', KEY_2: '@', KEY_3: '#', KEY_4: '$', KEY_5: '%',
    KEY_6: '^', KEY_7: '&', KEY_8: '*', KEY_9: '(', KEY_0: ')',
    KEY_MINUS: '_', KEY_EQUAL: '+', KEY_LEFTBRACE: '{', KEY_RIGHTBRACE: '}',
    KEY_SEMICOLON: ':', KEY_APOSTROPHE: '"', KEY_GRAVE: '~', KEY_BACKSLASH: '|',
    KEY_COMMA: '<', KEY_DOT: '>', KEY_SLASH: '?', KEY_SPACE: ' '
}

SPECIAL_KEYS = {
    KEY_ENTER: '\n',
    KEY_TAB: ' [TAB] ',
    KEY_BACKSPACE: ' [BACKSPACE] ',
    KEY_ESC: ' [ESC] ',
    KEY_UP: ' [UP] ',
    KEY_DOWN: ' [DOWN] ',
    KEY_LEFT: ' [LEFT] ',
    KEY_RIGHT: ' [RIGHT] ',
    KEY_DELETE: ' [DEL] ',
    KEY_INSERT: ' [INS] ',
    KEY_HOME: ' [HOME] ',
    KEY_END: ' [END] ',
    KEY_PAGEUP: ' [PAGEUP] ',
    KEY_PAGEDOWN: ' [PAGEDOWN] ',
    KEY_CAPSLOCK: ' [CAPS] '
}

RELEVANT_KEYBOARD_KEYS = list(KEY_MAP_LOWER.keys()) + [
    KEY_ENTER, KEY_ESC, KEY_BACKSPACE, KEY_SPACE, KEY_LEFTCTRL, KEY_LEFTALT,
    KEY_RIGHTCTRL, KEY_RIGHTALT, KEY_LEFTMETA, KEY_RIGHTMETA, KEY_LEFTSHIFT, KEY_RIGHTSHIFT
]


_SCREEN_HANDLE = None


def get_screen_handle():
    """
    Returns an open file handle to exactly one active screen terminal
    (prefers /dev/tty1 for the primary QEMU display).
    """
    global _SCREEN_HANDLE
    if _SCREEN_HANDLE is not None:
        return _SCREEN_HANDLE

    for tty_path in ("/dev/tty1", "/dev/console"):
        try:
            _SCREEN_HANDLE = open(tty_path, "a")
            return _SCREEN_HANDLE
        except Exception:
            pass

    _SCREEN_HANDLE = sys.stdout
    return _SCREEN_HANDLE


def print_to_screens(text: str, newline: bool = True):
    """
    Prints output to stdout (logging) and exactly once to the VM screen.
    Avoids duplicate printing caused by writing to both /dev/tty1 and /dev/console.
    """
    if newline:
        text += "\n"

    # Log to stdout (e.g. orchestrator log file)
    sys.stdout.write(text)
    sys.stdout.flush()

    # Write once to the screen terminal if stdout is redirected
    handle = get_screen_handle()
    if handle is not sys.stdout:
        try:
            handle.write(text)
            handle.flush()
        except Exception:
            pass


def get_ev_key_input_devices(vid: str, pid: str) -> list[InputDevice]:
    """
    Returns all EV_KEY-capable input devices matching the passed VID/PID,
    and logs whether each device claims full keyboard capabilities or only media/mouse buttons.
    """
    vid_int = int(vid, 16)
    pid_int = int(pid, 16)

    key_input_devices: list[InputDevice] = []

    for path in evdev.list_devices():
        try:
            device = evdev.InputDevice(path)
            if device.info.vendor == vid_int and device.info.product == pid_int:
                caps_dict = device.capabilities()
                if EV_KEY in caps_dict:
                    caps = set(caps_dict[EV_KEY])
                    has_kb_keys = any(key in caps for key in RELEVANT_KEYBOARD_KEYS)
                    if has_kb_keys:
                        print_to_screens(
                            f"[!] Found KEYBOARD-capable input device: {device.name} ({device.path})"
                        )
                    else:
                        print_to_screens(
                            f"[+] Found button/media input device (no A-Z keyboard keys): {device.name} ({device.path})"
                        )
                    key_input_devices.append(device)
                    continue
            device.close()
        except Exception:
            continue

    return key_input_devices


def start_hid_inspector(vid: str, pid: str) -> bool:
    """
    Intercepts and displays all keystrokes from the specified HID device.
    Keystrokes are grabbed exclusively so they are NOT executed inside the VM shell.
    """
    devices: list[InputDevice] = []
    # Wait up to 5 seconds for udev to create /dev/input/event* after USB hotplug
    for _ in range(100):
        devices = get_ev_key_input_devices(vid, pid)
        if devices:
            break
        time.sleep(0.05)

    if not devices:
        print_to_screens("[!] No EV_KEY input capabilities found for this HID device.")
        host_communication.send_to_host("HID_INSPECTOR_READY")
        return True

    # Grab devices to protect VM shell from command execution
    grabbed_devices = []
    for dev in devices:
        try:
            dev.grab()
            grabbed_devices.append(dev)
            print_to_screens(f"[+] Device {dev.path} grabbed exclusively (shell execution blocked).")
        except Exception as e:
            print_to_screens(f"[!] Warning: Could not grab {dev.path}: {e}")

    # Display clean inspection banner
    banner = (
        "\n"
        "\033[1;36m============================================================\033[0m\n"
        "\033[1;32m         USBeSafe - Secure HID Inspection Console          \033[0m\n"
        "\033[1;36m============================================================\033[0m\n"
        f" Target Device  : VID={vid} PID={pid}\n"
        f" Protection     : Active (Keystrokes are safely intercepted)\n"
        f" Status         : Ready! Type on the device to inspect input.\n"
        "\033[1;36m------------------------------------------------------------\033[0m\n"
        "\033[1;33m[LIVE KEYSTROKE LOG]:\033[0m\n"
    )
    print_to_screens(banner, newline=False)

    # Inform the host that inspector is running
    host_communication.send_to_host("HID_INSPECTOR_READY")

    shift_pressed = False
    ctrl_pressed = False
    alt_pressed = False
    meta_pressed = False
    current_line = []
    last_key_press = {}

    fd_to_dev = {dev.fd: dev for dev in grabbed_devices}

    # Infinite inspection loop - protected against any exceptions
    while True:
        try:
            r, _, _ = select(fd_to_dev.keys(), [], [], 0.5)

            for fd in r:
                dev = fd_to_dev[fd]
                try:
                    events = list(dev.read())
                except (OSError, IOError):
                    # Buffer overflow or temporary bus issue -> flush and continue
                    continue

                for event in events:
                    if event.type != EV_KEY:
                        continue

                    key_code = event.code
                    is_down = (event.value == 1)
                    is_up = (event.value == 0)

                    # Modifier tracking
                    if key_code in (KEY_LEFTSHIFT, KEY_RIGHTSHIFT):
                        shift_pressed = is_down
                        continue
                    elif key_code in (KEY_LEFTCTRL, KEY_RIGHTCTRL):
                        ctrl_pressed = is_down
                        continue
                    elif key_code in (KEY_LEFTALT, KEY_RIGHTALT):
                        alt_pressed = is_down
                        continue
                    elif key_code in (KEY_LEFTMETA, KEY_RIGHTMETA):
                        meta_pressed = is_down
                        continue

                    # Only process key down events for typing
                    if not is_down:
                        continue

                    # Deduplication: Ignore identical keydown events within 50ms
                    now = time.time()
                    if key_code in last_key_press and (now - last_key_press[key_code]) < 0.05:
                        continue
                    last_key_press[key_code] = now

                    # Check for combo modifiers (e.g. CTRL+ALT+T, WIN+R)
                    modifiers = []
                    if ctrl_pressed:
                        modifiers.append("CTRL")
                    if alt_pressed:
                        modifiers.append("ALT")
                    if meta_pressed:
                        modifiers.append("WIN")

                    if modifiers:
                        key_name = evdev.ecodes.KEY.get(key_code, f"CODE_{key_code}").replace("KEY_", "")
                        combo_str = f" [{' + '.join(modifiers)} + {key_name}] "
                        print_to_screens(f"\033[1;31m{combo_str}\033[0m", newline=False)
                        current_line.append(combo_str)
                        continue

                    # Special keys
                    if key_code in SPECIAL_KEYS:
                        char = SPECIAL_KEYS[key_code]
                        if char == '\n':
                            print_to_screens("\n", newline=False)
                            full_line = "".join(current_line)
                            try:
                                host_communication.send_to_host(f"HID_INPUT:{full_line}", non_blocking=True)
                            except Exception:
                                pass
                            current_line = []
                        else:
                            print_to_screens(f"\033[1;35m{char}\033[0m", newline=False)
                            current_line.append(char)
                        continue

                    # Normal character
                    char_map = KEY_MAP_UPPER if shift_pressed else KEY_MAP_LOWER
                    char = char_map.get(key_code)

                    if char:
                        print_to_screens(f"\033[1;37m{char}\033[0m", newline=False)
                        current_line.append(char)
                    else:
                        key_name = evdev.ecodes.KEY.get(key_code, f"CODE_{key_code}")
                        raw_tag = f" [{key_name}] "
                        print_to_screens(f"\033[0;33m{raw_tag}\033[0m", newline=False)
                        current_line.append(raw_tag)

        except (KeyboardInterrupt, SystemExit):
            break
        except Exception:
            # Catch-all: Never crash the inspector loop!
            time.sleep(0.05)

    return True


# Backward compatibility
def start_red_light_green_light(vid: str, pid: str) -> bool:
    return start_hid_inspector(vid, pid)
