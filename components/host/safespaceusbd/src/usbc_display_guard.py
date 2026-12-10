#!/usr/bin/env python3
"""
usbc_display_guard.py
---------------------
User-space USB-C DisplayPort video output blocker for SafeSpaceUSB.

Because USB-C DisplayPort Alternate Mode (SVID 0xff01) and USB4/Thunderbolt
DisplayPort tunneling bypass /sys/bus/usb/ authorization, this module adds
defense-in-depth at the Linux DRM and Type-C sysfs layers:

1. Primary Layer (/sys/class/drm/card*-DP-*/status):
   - Forces all currently disconnected external DisplayPort connectors to 'off'
     (DRM_FORCE_OFF in drivers/gpu/drm/drm_sysfs.c). While forced off, no video
     signal is transmitted to any newly connected USB-C display or USB-C dock
     (including USB-C-to-HDMI adapters, which use DP Alt Mode).
   - Never touches internal laptop panels (eDP/LVDS/DSI) or displays that were
     already connected before SafeSpaceUSB started.
   - Monitors DRM udev events in the background to also block newly appearing
     DP MST connectors or previously connected external DP ports once unplugged.

2. Secondary Best-Effort Layer (/sys/class/typec/):
   - Monitors newly attached USB-C partners for DisplayPort Alternate Mode
     (svid == ff01) and attempts to write '0' to their 'active' sysfs attribute.
   - If the platform's UCSI/EC firmware rejects OS override (e.g. EOPNOTSUPP),
     the event is logged cleanly while Layer 1 (DRM force-off) guarantees that
     no video frames are transmitted.

3. Guaranteed Cleanup:
   - restore_usbc_display_state() writes 'detect' back to all forced-off DRM
     connectors and re-enables any deactivated Type-C altmodes on daemon exit.
"""

import re
import select
import threading
import time
from pathlib import Path
from typing import Optional, Set

import pyudev

DRM_CLASS_DIR = Path("/sys/class/drm")
# Match external DisplayPort connectors only (e.g. card1-DP-1); NEVER match eDP-*, LVDS-*, HDMI-A-*
EXTERNAL_DP_RE = re.compile(r"^card\d+-DP-\d+$")

_LOCK = threading.Lock()
_STOP_EVENT = threading.Event()
_MONITOR_THREAD: Optional[threading.Thread] = None

_BLOCKED_DRM_CONNECTORS: Set[Path] = set()
_INITIAL_CONNECTED_CONNECTORS: Set[str] = set()
_DEACTIVATED_TYPEC_ALTMODES: Set[Path] = set()


def _iter_external_dp_connectors():
    """Yields (connector_name, status_file_path) for external DisplayPort connectors."""
    if not DRM_CLASS_DIR.exists():
        return
    for entry in sorted(DRM_CLASS_DIR.iterdir()):
        if not EXTERNAL_DP_RE.match(entry.name):
            continue
        status_file = entry / "status"
        if status_file.exists():
            yield entry.name, status_file


def _force_connector_off(name: str, status_file: Path) -> bool:
    """Forces a DRM DisplayPort connector to 'off' (DRM_FORCE_OFF)."""
    try:
        status_file.write_text("off")
        _BLOCKED_DRM_CONNECTORS.add(status_file)
        print(f"[USBC-DISPLAY] 🔒 Blocked external DisplayPort connector {name} (status -> off)")
        return True
    except PermissionError:
        print(f"[USBC-DISPLAY] [ERROR] Permission denied writing to {status_file}. Run with 'sudo'.")
    except Exception as e:
        print(f"[USBC-DISPLAY] [WARN] Could not force {name} off: {e}")
    return False


def _try_deactivate_typec_dp_altmode(sys_path: Path):
    """
    Best-effort attempt to deactivate DisplayPort Alternate Mode (SVID ff01)
    under /sys/class/typec/ when a new USB-C partner connects.
    """
    if not sys_path.exists():
        return

    # Search the device itself and its immediate altmode subdirectories for svid == ff01
    candidates = [sys_path] + [p for p in sys_path.iterdir() if p.is_dir()]
    for cand in candidates:
        svid_file = cand / "svid"
        active_file = cand / "active"
        if not (svid_file.exists() and active_file.exists()):
            continue

        try:
            svid = svid_file.read_text().strip().lower()
        except Exception:
            continue

        if svid != "ff01":
            continue

        try:
            current_active = active_file.read_text().strip().lower()
        except Exception:
            current_active = ""

        if current_active in ("0", "no"):
            continue

        print(f"[USBC-DISPLAY] Detected new USB-C DisplayPort Alt Mode (SVID=ff01) at {cand.name}")
        try:
            active_file.write_text("0")
            with _LOCK:
                _DEACTIVATED_TYPEC_ALTMODES.add(active_file)
            print(f"[USBC-DISPLAY] 🔒 Deactivated Type-C DP Alt Mode ({active_file} -> 0)")
        except OSError as e:
            print(
                f"[USBC-DISPLAY] [INFO] Type-C firmware rejected active=0 on {cand.name} ({e}) "
                "— DRM force-off still blocks all video output."
            )


def _handle_drm_event():
    """
    Re-scans external DisplayPort connectors on DRM udev changes:
    - Locks newly created external DP connectors (e.g. DP MST hubs on USB-C docks).
    - Locks previously connected external DP connectors once they are unplugged.
    """
    with _LOCK:
        for name, status_file in _iter_external_dp_connectors():
            if status_file in _BLOCKED_DRM_CONNECTORS:
                continue

            try:
                current_status = status_file.read_text().strip().lower()
            except Exception:
                continue

            if name in _INITIAL_CONNECTED_CONNECTORS:
                if current_status == "disconnected":
                    _INITIAL_CONNECTED_CONNECTORS.discard(name)
                    print(f"[USBC-DISPLAY] [INFO] Previously connected {name} was unplugged. Locking port off...")
                    _force_connector_off(name, status_file)
            else:
                # Brand-new external DP connector (e.g. DP MST) appeared after daemon start
                _force_connector_off(name, status_file)


def _monitor_loop():
    """Background udev monitor watching DRM and Type-C events while SafeSpaceUSB is active."""
    try:
        context = pyudev.Context()
        monitor = pyudev.Monitor.from_netlink(context)
        monitor.filter_by(subsystem="drm")
        monitor.filter_by(subsystem="typec")
        monitor.start()
    except Exception as e:
        print(f"[USBC-DISPLAY] [WARN] Could not start DRM/Type-C udev monitor: {e}")
        return

    fd = monitor.fileno()
    while not _STOP_EVENT.is_set():
        try:
            ready, _, _ = select.select([fd], [], [], 0.3)
        except Exception:
            break

        if not ready:
            continue

        device = monitor.poll(timeout=0)
        if device is None:
            continue

        if device.subsystem == "drm":
            _handle_drm_event()
        elif device.subsystem == "typec" and device.action in ("add", "change"):
            # Brief delay so altmode child directories (svid/active) populate after partner add
            time.sleep(0.1)
            _try_deactivate_typec_dp_altmode(Path(device.sys_path))


def enable_usbc_display_block():
    """
    Blocks video output on all currently disconnected external DisplayPort connectors
    (covering USB-C DP Alt Mode & USB4 DP tunneling) and starts the background guard.
    Already-connected external displays and internal panels (eDP) are left untouched.
    """
    global _MONITOR_THREAD

    print("[USBC-DISPLAY] Enabling USB-C / DisplayPort video output protection...")
    _STOP_EVENT.clear()

    blocked_count = 0
    skipped_count = 0

    with _LOCK:
        _INITIAL_CONNECTED_CONNECTORS.clear()

        for name, status_file in _iter_external_dp_connectors():
            try:
                current_status = status_file.read_text().strip().lower()
            except Exception as e:
                print(f"[USBC-DISPLAY] [WARN] Could not read {status_file}: {e}")
                continue

            if current_status == "connected":
                _INITIAL_CONNECTED_CONNECTORS.add(name)
                skipped_count += 1
                print(
                    f"[USBC-DISPLAY] [SKIP] {name} is already connected at startup — leaving active."
                )
            else:
                if _force_connector_off(name, status_file):
                    blocked_count += 1

    print(
        f"[USBC-DISPLAY] Done. Blocked {blocked_count} external DP connector(s) "
        f"(skipped {skipped_count} already-connected display(s))."
    )
    print("-" * 40)

    _MONITOR_THREAD = threading.Thread(target=_monitor_loop, name="usbc-display-guard", daemon=True)
    _MONITOR_THREAD.start()


def restore_usbc_display_state():
    """
    Stops the background guard and restores all blocked DRM DisplayPort connectors
    back to automatic detection ('detect') as well as any deactivated Type-C altmodes.
    """
    global _MONITOR_THREAD

    _STOP_EVENT.set()
    if _MONITOR_THREAD is not None and _MONITOR_THREAD.is_alive():
        _MONITOR_THREAD.join(timeout=1.5)
    _MONITOR_THREAD = None

    with _LOCK:
        drm_to_restore = sorted(_BLOCKED_DRM_CONNECTORS)
        _BLOCKED_DRM_CONNECTORS.clear()
        _INITIAL_CONNECTED_CONNECTORS.clear()

        typec_to_restore = sorted(_DEACTIVATED_TYPEC_ALTMODES)
        _DEACTIVATED_TYPEC_ALTMODES.clear()

    restored_drm = 0
    for status_file in drm_to_restore:
        if not status_file.exists():
            continue
        try:
            status_file.write_text("detect")
            restored_drm += 1
            print(f"[USBC-DISPLAY] ✅ Restored {status_file.parent.name} (status -> detect)")
        except Exception as e:
            print(f"[USBC-DISPLAY] [WARN] Could not restore {status_file}: {e}")

    for active_file in typec_to_restore:
        if not active_file.exists():
            continue
        try:
            active_file.write_text("1")
            print(f"[USBC-DISPLAY] ✅ Restored Type-C Alt Mode ({active_file} -> 1)")
        except Exception as e:
            print(f"[USBC-DISPLAY] [WARN] Could not restore {active_file}: {e}")

    if restored_drm > 0 or typec_to_restore:
        print(
            f"[USBC-DISPLAY] Restored {restored_drm} DisplayPort connector(s) "
            f"and {len(typec_to_restore)} Type-C altmode(s)."
        )
