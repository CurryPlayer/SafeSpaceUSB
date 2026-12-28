#!/usr/bin/env python3

import atexit
import os
import select
import shutil
import signal
import subprocess
import sys
import time
import socket
from pathlib import Path
from typing import List, Optional
import pyudev
from pyudev import Monitor, Context

import popup
from qmp_client import QMPClient
from popup import StatusWindow
import manage_usb_ids
import usb_policy
from usb_policy import PolicyEvaluation
import limited_hid
import usbc_display_guard

# ---------------- CONFIG ----------------
# Base image location (always correct regardless of where script is run)
SCRIPT_DIR = Path(__file__).resolve().parent
BASE_IMAGE = (SCRIPT_DIR / ".." / ".." / ".." / ".." / "images" / "alpine-base.qcow2").resolve()

# Overlay lives in the same directory as the base image
OVERLAY_IMAGE = BASE_IMAGE.parent / "overlay.qcow2"

QMP_SOCKET = "/tmp/securepass_qmp.sock"
VIRTIO_SOCKET = "/tmp/securepass_virtio.sock"

# Global state tracking for graceful cleanup
CURRENT_VM = None
_CLEANUP_DONE = False


# ============================================================
#                      Dependencies Checker
# ============================================================

def check_system_deps():
    """Check for required system tools"""
    missing = []
    tools = {
        "qemu-system-x86_64": "qemu-system-x86",
        "qemu-img": "qemu-utils",
        "yad": "yad",
    }

    for tool, package in tools.items():
        if shutil.which(tool) is None:
            missing.append(package)

    if missing:
        print("SafeSpaceUSB startup check:\n")
        print(f"Missing system packages detected: {missing}\n")
        print("To install on Fedora, run:")
        print("  sudo dnf install -y qemu-system-x86-core qemu-img qemu-kvm yad\n")
        print("To install on Debian/Ubuntu, run:")
        print("  sudo apt-get update")
        print("  sudo apt-get install -y qemu-system-x86 qemu-utils qemu-kvm yad\n")
        print("Then re-run the daemon.\n")
        return False

    return True


# ============================================================
#                   USB DEFAULT AUTHORIZATION
# ============================================================


def set_usb_default_authorization(enable: bool):
    """
    Iterates over all USB root hubs and sets the 'authorized_default' value
    (and restores 'interface_authorized_default' when re-enabling).

    Args:
        enable (bool):
            If True, sets authorized_default to '1' (Auto-authorize new devices).
            If False, sets authorized_default to '0' (Do not authorize new devices).
    """
    base_path = Path("/sys/bus/usb/devices")

    target_value = "1" if enable else "0"
    state_desc = "ENABLED" if enable else "DISABLED"

    print(f"[INFO] Auto-authorization will be {state_desc} ({target_value})...")

    if not base_path.exists():
        print(f"[ERROR]: Path {base_path} does not exist. Are you using a Linux OS :D ?")
        return

    changed_count = 0

    for device_dir in base_path.iterdir():
        if device_dir.name.startswith("usb") and device_dir.name[3:].isdigit():
            auth_file = device_dir / "authorized_default"

            if auth_file.exists():
                try:
                    current_val = auth_file.read_text().strip()

                    if current_val != target_value:
                        auth_file.write_text(target_value)
                        print(
                            f"[OK] {device_dir.name}: authorized_default changed from {current_val} to {target_value}."
                        )
                        changed_count += 1
                    else:
                        print(f"[INFO] {device_dir.name}: Already set to {target_value}.")

                except PermissionError:
                    print(f"[ERROR] Permission denied for {device_dir.name}. Please run with 'sudo'.")
                except Exception as e:
                    print(f"[ERROR] Failed to access {device_dir.name}: {e}")
            else:
                print(f"[SKIP] {device_dir.name}: File 'authorized_default' not found.")

            # When restoring host defaults, ensure interface_authorized_default is also 1
            if enable:
                if_auth_file = device_dir / "interface_authorized_default"
                if if_auth_file.exists():
                    try:
                        if if_auth_file.read_text().strip() != "1":
                            if_auth_file.write_text("1")
                    except Exception:
                        pass

    print("-" * 40)
    print(f"[INFO] Done. Updated {changed_count} USB buses to {target_value}.")


# ============================================================
#                     OVERLAY CREATION
# ============================================================

def create_overlay():
    """
    Creates a single ephemeral qcow2 copy-on-write overlay backed by alpine-base.qcow2.

    Why this overlay is intentionally kept (even though the VM is only used for HID inspection):
    1. Stability: kill_vm() terminates QEMU abruptly without a clean guest poweroff. Booting
       directly on alpine-base.qcow2 would risk corrupting the base image filesystem.
    2. Security / Isolation: A passed-through BadUSB or composite USB device could otherwise
       persistently modify or compromise the guest image. Using a disposable overlay ensures
       alpine-base.qcow2 remains untouched and every inspection starts from a clean state.
    """
    print("[INFO] Creating overlay…")

    if os.path.exists(OVERLAY_IMAGE):
        os.remove(OVERLAY_IMAGE)

    subprocess.run(
        [
            "qemu-img",
            "create",
            "-f",
            "qcow2",
            "-F",
            "qcow2",
            "-b",
            str(BASE_IMAGE),
            str(OVERLAY_IMAGE),
        ],
        check=True,
    )

    print("[INFO] Overlay created:", OVERLAY_IMAGE)


# ============================================================
#                     QEMU START
# ============================================================

def start_vm(vid, pid, kvm_available=True):
    """
    PRODUCTION VM:
    - GTK GUI display to observe VM console / HID live keystrokes
    - overlay as root disk
    - virtio-serial port for communication
    - QMP for control
    - pass through the real USB device via QMP once VM is ready
    """
    print("[INFO] Starting scanning VM with live display")

    for s in (QMP_SOCKET, VIRTIO_SOCKET):
        if os.path.exists(s):
            os.remove(s)
    try:
        qemu_cmd = [
            "qemu-system-x86_64",
            "-m",
            "1024",
            "-smp",
            "2",
            "-drive",
            f"file={OVERLAY_IMAGE},format=qcow2",
            "-display",
            "gtk",
            # --- Disable network access ---
            "-nic",
            "none",
            # --- Virtio communication channel ---
            "-chardev",
            f"socket,id=virtiocomm,path={VIRTIO_SOCKET},server=on,wait=off",
            "-device",
            "virtio-serial-pci",
            "-device",
            "virtserialport,chardev=virtiocomm,name=com.securepass.comm",
            # --- QMP channel ---
            "-qmp",
            f"unix:{QMP_SOCKET},server,nowait",
            "-usb",
            # --- USB controller (device will be hotplugged via QMP once VM is ready) ---
            "-device",
            "qemu-xhci,id=xhci",
        ]

        if kvm_available:
            qemu_cmd.insert(1, "-enable-kvm")
            print("[INFO] KVM acceleration enabled")
        else:
            print("[WARNING] KVM not available, using software emulation (slower)")

        print("[INFO] Launching QEMU with GTK live display:")
        print(" ".join(qemu_cmd))

        vm_process = subprocess.Popen(qemu_cmd)

        print(f"[+] VM started (PID: {vm_process.pid})")

        time.sleep(1)
        return vm_process

    except Exception as e:
        raise Exception(f"Failed to spawn QEMU: {e}")


# ============================================================
#                     VIRTIO MESSAGE RECV
# ============================================================

def wait_for_virtio(vm, timeout=600):
    print("[INFO] Waiting for VM daemon messages…")

    start_time = time.time()

    while not os.path.exists(VIRTIO_SOCKET):
        if vm.poll() is not None:
            raise Exception(f"VM died while booting (Exit Code: {vm.returncode})")

        if time.time() - start_time > timeout:
            raise Exception("Exception waiting for Virtio Socket creation")

        time.sleep(0.2)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        try:
            s.connect(VIRTIO_SOCKET)
            s.setblocking(False)

            while True:
                if vm.poll() is not None:
                    raise Exception(f"VM crashed unexpectedly during communication (Code: {vm.returncode})")

                if time.time() - start_time > timeout:
                    raise Exception("Timeout waiting for response from VM")

                ready_to_read, _, _ = select.select([s], [], [], 0.5)

                if ready_to_read:
                    data = s.recv(1024).decode().strip()
                    if data:
                        print(f"[VM → HOST] {data}")
                        return data
                    else:
                        raise Exception("Connection closed by VM")

        except Exception as e:
            raise Exception(f"Socket communication error: {e}")


def wait_for_virtio_handshake(vm, vid, pid, status_window, usb_device_sys_path=None, timeout=600):
    """
    Keeps a single VirtIO socket connection open during VM boot,
    safely configures and hotplugs the USB device upon receiving VM_READY,
    and waits for HID_INSPECTOR_READY.
    """
    print("[INFO] Waiting for VM handshake via VirtIO…")
    start_time = time.time()

    while not os.path.exists(VIRTIO_SOCKET):
        if vm.poll() is not None:
            raise Exception(f"VM died while booting (Exit Code: {vm.returncode})")
        if time.time() - start_time > timeout:
            raise Exception("Timeout waiting for Virtio Socket creation")
        time.sleep(0.1)

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.connect(VIRTIO_SOCKET)
        s.setblocking(False)
        buffer = ""

        while True:
            if vm.poll() is not None:
                raise Exception(f"VM crashed unexpectedly during communication (Code: {vm.returncode})")
            if time.time() - start_time > timeout:
                raise Exception("Timeout waiting for response from VM")

            ready_to_read, _, _ = select.select([s], [], [], 0.2)
            if ready_to_read:
                chunk = s.recv(1024).decode(errors="replace")
                if not chunk:
                    raise Exception("Connection closed by VM")
                buffer += chunk
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    msg = line.strip()
                    if not msg:
                        continue
                    print(f"[VM → HOST] {msg}")
                    if msg == "VM_READY":
                        status_window.update("VM ready! Attaching USB device safely...")
                        if usb_device_sys_path is not None:
                            if not safe_authorize_device(usb_device_sys_path):
                                raise Exception("Could not prepare USB device for VM passthrough")
                        attach_usb_host_via_qmp(vid, pid)
                        status_window.update("Waiting for HID Live Inspector inside VM...")
                    else:
                        return msg


# ============================================================
#                      QMP CONTROL
# ============================================================

def qmp_send(cmd):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(QMP_SOCKET)
            time.sleep(0.2)
            s.recv(4096)  # QMP greeting
            s.send((cmd + "\n").encode())
            return s.recv(4096).decode()
    except Exception as e:
        print(f"Socket communication error: {e}")
        return None


def attach_usb_host_via_qmp(vid: str, pid: str):
    """Dynamically attaches the real USB device to the running VM via QMP."""
    print(f"[INFO] Hotplugging USB device {vid}:{pid} into running VM via QMP...")
    qmp = QMPClient(QMP_SOCKET)
    qmp.connect()
    try:
        qmp.execute(
            "device_add",
            driver="usb-host",
            bus="xhci.0",
            id="target_usb",
            vendorid=int(vid, 16),
            productid=int(pid, 16),
        )
        print(f"[+] USB device {vid}:{pid} attached to VM.")
    finally:
        qmp.disconnect()


def kill_vm(vm):
    print("[INFO] Stopping VM…")
    try:
        qmp_send('{ "execute": "system_powerdown" }')
        vm.wait(timeout=5)
    except Exception as e:
        print(f"[WARN] Hard kill: {e}")
        vm.kill()


def cleanup_overlay():
    if os.path.exists(OVERLAY_IMAGE):
        print("[INFO] Removing overlay:", OVERLAY_IMAGE)
        os.remove(OVERLAY_IMAGE)


# ============================================================
#             USB AUTHORIZATION & INTERFACE ENFORCER
# ============================================================

def set_usb_autoprobe(enabled: bool):
    """Activates or deactivates /sys/bus/usb/drivers_autoprobe"""
    try:
        val = "1" if enabled else "0"
        with open("/sys/bus/usb/drivers_autoprobe", "w") as f:
            f.write(val)
        if enabled:
            print("[INFO] USB autoprobe enabled")
        else:
            print("[INFO] USB autoprobe disabled")
    except Exception as e:
        print(f"[ERROR] Could not set driver_autoprobe: {e}")


def set_authorize_device(device_sys_path, enable: bool) -> bool:
    """
    Activates or deactivates authorization of a USB device or interface.
    """
    try:
        val = "1" if enable else "0"
        auth_path = os.path.join(device_sys_path, "authorized")
        with open(auth_path, "w") as f:
            f.write(val)
        if enable:
            print(f"[INFO] Successfully authorized {device_sys_path}")
        else:
            print(f"[INFO] Successfully de-authorized {device_sys_path}")
        return True
    except Exception as e:
        print(f"[Error] An error occurred during authorization of {device_sys_path}: {e}")
        return False


def safe_authorize_device(device_sys_path) -> bool:
    """
    Authorizes the USB device while keeping drivers_autoprobe=0 so NO interface drivers
    are loaded on the host. Also selects configuration 1 (bConfigurationValue=1) so the
    kernel populates the interface subdirectories in sysfs.
    """
    print(f"[INFO] Deactivating driver_autoprobe globally and authorizing device: {device_sys_path}")
    set_usb_autoprobe(False)
    if set_authorize_device(device_sys_path, True):
        time.sleep(0.3) # suggested 0.05
    else:
        return False

    try:
        config_path = os.path.join(device_sys_path, "bConfigurationValue")
        current_cfg = ""
        if os.path.exists(config_path):
            try:
                with open(config_path, "r") as f:
                    current_cfg = f.read().strip()
            except Exception:
                pass

        if current_cfg != "1":
            with open(config_path, "w") as f:
                f.write("1")

        print(f"[INFO] Device {device_sys_path} bConfigurationValue configured (Active Config=1)")
        time.sleep(0.3) # suggested 0.05
    except Exception as e:
        print(f"[ERROR] Could not set bConfigurationValue: {e}")
        return False

    return True


def authorize_selected_interfaces(
    device: pyudev.Device,
    allowed_if_nums: List[int],
    enable_limited_hid: bool = False,
    device_info: Optional[dict] = None,
) -> bool:
    """
    User-space interface enforcer:
    1. Safely authorizes the parent USB device with drivers_autoprobe=0 and bConfigurationValue=1.
    2. Locks down all disallowed USB interfaces by unbinding any driver and writing '0'
       to <interface>/authorized (preventing the kernel from ever binding a driver like usbhid).
    3. Explicitly authorizes ('1' -> <interface>/authorized) and probes (/sys/bus/usb/drivers_probe)
       ONLY the interface numbers listed in `allowed_if_nums`.
    4. If `enable_limited_hid` is True, starts the User-Space Limited HID Filter (EVIOCGRAB + uinput)
       so only Volume Up, Volume Down, and Mute keys are permitted while all other keys are blocked and logged.
    """
    probing_path = "/sys/bus/usb/drivers_probe"
    sys_dir = Path(device.sys_path)
    dev_name = sys_dir.name

    if not sys_dir.exists():
        print(f"[ERROR] Device {device.sys_path} is no longer connected.")
        return False

    if not safe_authorize_device(device.sys_path):
        print(f"[ERROR] Could not prepare device {device.sys_path} for selective interface binding.")
        return False

    # Ensure the generic 'usb' device driver is bound to the parent device if not already bound
    if not (sys_dir / "driver").exists():
        try:
            with open(probing_path, "w") as f:
                f.write(device.sys_name)
            time.sleep(0.2)
        except Exception as e:
            print(f"[WARN] Could not probe parent USB device {device.sys_name}: {e}")

    # Collect all interface directories (<dev_name>:<cfg>.<if_num>)
    interface_dirs = []
    for child in sorted(sys_dir.iterdir()):
        if child.is_dir() and child.name.startswith(f"{dev_name}:") and (child / "bInterfaceNumber").exists():
            interface_dirs.append(child)

    if not interface_dirs:
        print(f"[WARN] No sysfs interface subdirectories found under {device.sys_path}.")
        return False

    allowed_set = set(allowed_if_nums)

    print("\n" + "-" * 60)
    print(f"[POLICY ENFORCER] Applying interface permissions for {dev_name}")
    print(f"  Allowed Interface Numbers : {sorted(list(allowed_set))}")
    print("-" * 60)

    # PASS 1: Explicitly disable and lock down all disallowed interfaces FIRST
    for if_dir in interface_dirs:
        try:
            if_num = int((if_dir / "bInterfaceNumber").read_text().strip(), 16)
            if_cls = int((if_dir / "bInterfaceClass").read_text().strip(), 16)
        except Exception as e:
            print(f"[WARN] Could not read interface attributes of {if_dir.name}: {e}")
            continue

        if if_num not in allowed_set:
            # If any driver was somehow bound, unbind it immediately
            driver_link = if_dir / "driver"
            if driver_link.exists():
                try:
                    with open(driver_link / "unbind", "w") as f:
                        f.write(if_dir.name)
                    print(f"[SECURITY] Unbound driver from disallowed interface {if_dir.name}")
                except Exception as e:
                    print(f"[WARN] Could not unbind driver from {if_dir.name}: {e}")

            # Set interface authorized = 0 so the Linux kernel blocks all future driver probes
            if_auth_file = if_dir / "authorized"
            if if_auth_file.exists():
                try:
                    if_auth_file.write_text("0")
                except Exception as e:
                    print(f"[WARN] Could not set authorized=0 on {if_dir.name}: {e}")

            print(
                f"  🔒 [BLOCKED] Interface #{if_num} ({if_dir.name}, Class 0x{if_cls:02x}) -> authorized=0, Driver=(none)"
            )

    # PASS 2: Authorize and trigger drivers_probe ONLY for allowed interfaces
    probed_count = 0
    probed_hid_dirs: List[Path] = []
    for if_dir in interface_dirs:
        try:
            if_num = int((if_dir / "bInterfaceNumber").read_text().strip(), 16)
            if_cls = int((if_dir / "bInterfaceClass").read_text().strip(), 16)
        except Exception:
            continue

        if if_num in allowed_set:
            if_auth_file = if_dir / "authorized"
            if if_auth_file.exists():
                try:
                    if_auth_file.write_text("1")
                except Exception as e:
                    print(f"[WARN] Could not set authorized=1 on {if_dir.name}: {e}")

            try:
                with open(probing_path, "w") as f:
                    f.write(if_dir.name)
                probed_count += 1
                if if_cls == usb_policy.USB_CLASS_HID:
                    probed_hid_dirs.append(if_dir)
                bound_driver = (if_dir / "driver").resolve().name if (if_dir / "driver").exists() else "probed"
                print(
                    f"  ✅ [ALLOWED] Interface #{if_num} ({if_dir.name}, Class 0x{if_cls:02x}) -> Driver={bound_driver}"
                )
            except Exception as e:
                print(f"[ERROR] Could not probe allowed interface {if_dir.name}: {e}")

    print("-" * 60 + "\n")

    if enable_limited_hid and probed_count > 0:
        print(f"[LIMITED-HID] Activating User-Space Limited HID Filter for {dev_name} (Volume/Mute Only)...")
        filter_started = False
        try:
            filter_started = limited_hid.start_limited_hid_for_device(device.sys_path, device_info or {})
        except Exception as e:
            print(f"[LIMITED-HID] [ERROR] Exception while starting Limited HID filter for {dev_name}: {e}")
            filter_started = False

        if not filter_started:
            print(
                f"[SECURITY] [ERROR] Limited HID filter failed to start for {dev_name}! "
                "Fail-safe rollback: revoking HID interface(s) and de-authorizing device."
            )
            for hid_dir in probed_hid_dirs:
                driver_link = hid_dir / "driver"
                if driver_link.exists():
                    try:
                        with open(driver_link / "unbind", "w") as f:
                            f.write(hid_dir.name)
                    except Exception as e:
                        print(f"[WARN] Could not unbind HID driver from {hid_dir.name}: {e}")
                hid_auth_file = hid_dir / "authorized"
                if hid_auth_file.exists():
                    try:
                        hid_auth_file.write_text("0")
                    except Exception as e:
                        print(f"[WARN] Could not set authorized=0 on {hid_dir.name}: {e}")

            set_authorize_device(device.sys_path, False)
            return False

    return probed_count > 0


def authorize_and_trigger_usb_probe(device: pyudev.Device):
    """
    Legacy helper that authorizes and probes all interfaces of a device.
    """
    interfaces = usb_policy.parse_device_descriptors(device.sys_path)
    all_nums = [i.interface_number for i in interfaces]
    if all_nums:
        authorize_selected_interfaces(device, all_nums)
        return

    probing_path = "/sys/bus/usb/drivers_probe"
    set_authorize_device(device.sys_path, True)
    try:
        with open(probing_path, "w") as f:
            f.write(device.sys_name)
    except Exception as e:
        print(f"[ERROR] Could not set driver_probe: {e}")

    for child in device.children:
        if child.device_type == "usb_interface":
            try:
                with open(probing_path, "w") as f:
                    f.write(child.sys_name)
            except Exception as e:
                print(f"[ERROR] Could not set driver_probe: {e}")


# ============================================================
#              MAIN USB ADD LISTENER & WORKFLOW
# ============================================================

def handle_add_usb():
    """
    Listens to ADD udev events for USB devices, reads raw USB interface descriptors
    from sysfs while authorized=0 (no drivers loaded), and runs the SafeSpaceUSB
    policy & VM HID inspection workflow.
    """
    context: Context = pyudev.Context()
    monitor: Monitor = pyudev.Monitor.from_netlink(context)
    monitor.filter_by(subsystem="usb")

    print("=" * 60)
    print("SafeSpaceUSB active: Waiting for new USB Devices... (Event type ADD)")
    print("=" * 60)

    for device in iter(monitor.poll, None):
        device: pyudev.Device = device

        if device is None or device.action != "add":
            continue

        if device.get("DEVTYPE") != "usb_device":
            continue

        print(f"\n[INFO] USB Device connected at {device.sys_path}")

        # Ensure device remains unauthorized and no drivers are autoprobed
        set_usb_autoprobe(False)
        set_authorize_device(device.sys_path, False)

        # Extract VID, PID, Serial
        vid = device.get("ID_VENDOR_ID", None)
        pid = device.get("ID_MODEL_ID", None)
        serial = device.get("ID_SERIAL_SHORT", device.get("ID_SERIAL", None))

        if vid is None or pid is None:
            # Fallback: try reading idVendor and idProduct directly from sysfs
            try:
                sys_p = Path(device.sys_path)
                vid = (sys_p / "idVendor").read_text().strip()
                pid = (sys_p / "idProduct").read_text().strip()
            except Exception:
                print("[Warning] Cannot identify USB device (missing VID/PID). Skipping.")
                continue

        vendor_name, product_name = manage_usb_ids.get_vendor_and_product_names(device)

        # Read requested USB interfaces from /sys/bus/usb/devices/<dev>/descriptors while authorized=0!
        interfaces = usb_policy.parse_device_descriptors(device.sys_path)
        if not interfaces:
            time.sleep(0.3)
            interfaces = usb_policy.parse_device_descriptors(device.sys_path)

        claimed_codes = [i.code_str for i in interfaces]

        print("\n✅ New USB Device detected (authorized=0, drivers blocked)!")
        print("-" * 60)
        print(f"  VID               : {vid} ({vendor_name})")
        print(f"  PID               : {pid} ({product_name})")
        print(f"  Serial Number     : {serial}")
        print(f"  Sysfs Path        : {device.sys_path}")
        print("  Requested USB-Interfaces (from descriptors without drivers):")
        for line in usb_policy.format_interfaces_for_display(interfaces).splitlines():
            print(f"    - {line}")
        print("-" * 60 + "\n")

        device_info = {
            "vid": vid,
            "vendor_name": vendor_name,
            "pid": pid,
            "product_name": product_name,
            "serial": serial,
        }

        device_hash = manage_usb_ids.get_hashed_device_attributes(device)
        policy_entry = manage_usb_ids.get_device_policy(device_hash)

        # ------------------------------------------------------------
        # 1. KNOWN DEVICE WORKFLOW
        # ------------------------------------------------------------
        if policy_entry is not None:
            saved_claimed = policy_entry.get("claimed_interfaces", [])
            saved_category = policy_entry.get("category", usb_policy.CAT_USB_STICK)
            saved_allowed_nums = policy_entry.get("allowed_interface_numbers", [])

            if saved_claimed == claimed_codes:
                saved_limited_hid = bool(policy_entry.get("limited_hid", False))
                print(
                    f"[INFO] Device found in Policy DB (Category: {saved_category}, "
                    f"Limited HID: {saved_limited_hid}). Asking user for confirmation..."
                )
                decision = popup.show_known_device_confirmation_popup(device_info, policy_entry, interfaces)

                if decision == "ALLOW":
                    if authorize_selected_interfaces(
                        device,
                        saved_allowed_nums,
                        enable_limited_hid=saved_limited_hid,
                        device_info=device_info,
                    ):
                        print("[OK] Known device authorized with saved interface policy.")
                    else:
                        print("[ERROR] Failed to safely authorize known device; device remains de-authorized.")
                    continue
                elif decision == "INSPECT_VM":
                    evaluation = usb_policy.evaluate_policy(saved_category, interfaces)
                    run_vm_hid_inspection(vid, pid, device, device_hash, device_info, evaluation)
                    continue
                else:
                    print("[INFO] Known device rejected by user. Ejecting...")
                    eject_usb_device(device.sys_path)
                    continue
            else:
                print("[ALERT] Known device hash claims DIFFERENT USB interfaces than previously registered!")
                anomaly_action = popup.show_anomaly_warning_popup(device_info, policy_entry, interfaces)
                if anomaly_action == "INSPECT_VM":
                    evaluation = usb_policy.evaluate_policy(saved_category, interfaces)
                    run_vm_hid_inspection(vid, pid, device, device_hash, device_info, evaluation)
                    continue
                elif anomaly_action == "RECLASSIFY":
                    manage_usb_ids.remove_device_policy(device_hash)
                    # Fall through to new device classification below
                else:
                    eject_usb_device(device.sys_path)
                    continue

        # ------------------------------------------------------------
        # 2. NEW DEVICE WORKFLOW: Always show Category Selection first
        # ------------------------------------------------------------
        selected_category = popup.show_device_selection_popup(device_info, interfaces)
        if selected_category is None:
            print("🚫 Canceled device selection. Device will be ejected...")
            eject_usb_device(device.sys_path)
            continue

        evaluation = usb_policy.evaluate_policy(selected_category, interfaces)
        print(f"[POLICY] Category='{selected_category}' -> Case='{evaluation.case_type}' ({evaluation.reason_message})")

        # Case A: Clean device matching expectation without risky HID interfaces
        if evaluation.case_type == usb_policy.CASE_CLEAN_DIRECT:
            print(f"[OK] Interfaces match category '{selected_category}' without unexpected HID.")
            if authorize_selected_interfaces(device, evaluation.base_allowed_if_nums):
                manage_usb_ids.save_device_policy(
                    device_hash,
                    device_info,
                    selected_category,
                    evaluation.base_allowed_if_nums,
                    claimed_codes,
                )
            continue

        # Case B: HID interface present or discrepancy detected -> Show Policy Action / Warning Dialog
        action = popup.show_policy_action_popup(device_info, evaluation)
        print(f"[INFO] User selected policy action: {action}")

        if action == "ALLOW_BASE_ONLY":
            if authorize_selected_interfaces(device, evaluation.base_allowed_if_nums):
                manage_usb_ids.save_device_policy(
                    device_hash,
                    device_info,
                    selected_category,
                    evaluation.base_allowed_if_nums,
                    claimed_codes,
                )
        elif action == "ALLOW_FULL":
            if authorize_selected_interfaces(device, evaluation.full_allowed_if_nums):
                manage_usb_ids.save_device_policy(
                    device_hash,
                    device_info,
                    selected_category,
                    evaluation.full_allowed_if_nums,
                    claimed_codes,
                    limited_hid=False,
                )
        elif action == "ALLOW_LIMITED_HID":
            allowed_nums = evaluation.limited_hid_if_nums
            if authorize_selected_interfaces(
                device,
                allowed_nums,
                enable_limited_hid=True,
                device_info=device_info,
            ):
                manage_usb_ids.save_device_policy(
                    device_hash,
                    device_info,
                    selected_category,
                    allowed_nums,
                    claimed_codes,
                    limited_hid=True,
                )
            else:
                print("[ERROR] Limited HID filter failed to start; device de-authorized fail-safe.")
        elif action == "INSPECT_VM":
            run_vm_hid_inspection(vid, pid, device, device_hash, device_info, evaluation)
        else:
            print("🚫 Blocking and ejecting device...")
            eject_usb_device(device.sys_path)


# ============================================================
#                 VM HID LIVE INSPECTION PIPELINE
# ============================================================

def run_vm_hid_inspection(
    vid: str,
    pid: str,
    usb_device: pyudev.Device,
    device_hash: str,
    device_info: dict,
    evaluation: Optional[PolicyEvaluation] = None,
):
    """
    Passes the USB device safely into the disposable Alpine Linux VM for live HID keystroke
    inspection. The host never loads any interface driver during this process.
    After observing the VM console, the user can decide whether to eject the device,
    unlock only non-HID base interfaces (e.g. Mass Storage on a Composite USB stick),
    or unlock the category's full interfaces.
    """
    global CURRENT_VM
    vm = None
    kvm_available = os.path.exists("/dev/kvm")
    timeout = 600 if kvm_available else 1200

    status_window = StatusWindow(device_info)
    status_window.start()

    try:
        status_window.update("Creating VM overlay...")
        create_overlay()

        status_window.update("Starting VM with live display...")
        vm = start_vm(vid, pid, kvm_available)
        CURRENT_VM = vm

        status_window.update("Waiting for VM to finish booting...")
        # Keep device at authorized=0 while VM boots so BadUSB payload timers do not start early!
        message = wait_for_virtio_handshake(
            vm, vid, pid, status_window, usb_device_sys_path=usb_device.sys_path, timeout=timeout
        ).strip()
        print(f"[INFO] VM Handshake finished with message: {message}")

        # Fail-safe handling if the VM reported an error
        if message == "ERROR":
            print(f"[ERROR] VM reported an error during device inspection ({message}). Ejecting device...")
            status_window.update("VM inspection failed! Safely ejecting USB device...")
            time.sleep(2)
            status_window.close()
            kill_vm_and_cleanup_overlay(vm, usb_device)
            eject_usb_device(usb_device.sys_path)
            return

        if message == "NO_HID_DRIVER":
            print("[INFO] VM confirmed that the device did not load any HID/keyboard drivers.")
            status_window.update("VM confirmed: No HID driver loaded. Waiting for user decision...")
        elif message == "HID_INSPECTOR_READY":
            status_window.update("HID Live Inspection active in VM window...")
        else:
            print(f"[WARN] Unexpected VirtIO message from VM: '{message}'. Proceeding with caution...")
            status_window.update(f"VM status: {message}")

        time.sleep(0.5)
        status_window.close()

        # Present host control dialog while user observes the live VM console
        vm_decision = popup.show_hid_inspection_popup(device_info, evaluation)

        # Always de-authorize device on host BEFORE shutting down VM so returning device triggers no host drivers
        kill_vm_and_cleanup_overlay(vm, usb_device)

        claimed_codes = [i.code_str for i in evaluation.all_interfaces] if evaluation else []

        if vm_decision is True or vm_decision == "ALLOW_FULL":
            allowed_nums = (
                evaluation.full_allowed_if_nums
                if evaluation
                else [i.interface_number for i in usb_policy.parse_device_descriptors(usb_device.sys_path)]
            )
            cat_name = evaluation.category if evaluation else usb_policy.CAT_KEYBOARD
            print(f"[INFO] User approved device (Interfaces: {allowed_nums}). Binding allowed interfaces on host...")
            if authorize_selected_interfaces(usb_device, allowed_nums):
                manage_usb_ids.save_device_policy(
                    device_hash,
                    device_info,
                    cat_name,
                    allowed_nums,
                    claimed_codes,
                )
                print("[OK] Device selectively authorized and available on host.")
        elif vm_decision == "ALLOW_BASE_ONLY" and evaluation is not None:
            allowed_nums = evaluation.base_allowed_if_nums
            print(
                f"[INFO] User approved ONLY non-HID base interfaces {allowed_nums} for {evaluation.category}. "
                "HID interfaces remain strictly blocked!"
            )
            if authorize_selected_interfaces(usb_device, allowed_nums):
                manage_usb_ids.save_device_policy(
                    device_hash,
                    device_info,
                    evaluation.category,
                    allowed_nums,
                    claimed_codes,
                    limited_hid=False,
                )
                print(f"[OK] Device available on host as {evaluation.category} (HID blocked).")
        elif vm_decision == "ALLOW_LIMITED_HID" and evaluation is not None:
            allowed_nums = evaluation.limited_hid_if_nums
            print(
                f"[INFO] User approved {evaluation.category} with User-Space Limited HID "
                f"(Interfaces: {allowed_nums}, Volume/Mute Only)."
            )
            if authorize_selected_interfaces(
                usb_device,
                allowed_nums,
                enable_limited_hid=True,
                device_info=device_info,
            ):
                manage_usb_ids.save_device_policy(
                    device_hash,
                    device_info,
                    evaluation.category,
                    allowed_nums,
                    claimed_codes,
                    limited_hid=True,
                )
                print(f"[OK] Device available on host as {evaluation.category} with Limited HID filter active.")
            else:
                print("[ERROR] Limited HID filter failed to start; device de-authorized fail-safe.")
        else:
            print("[INFO] User declined device or closed inspection. Ejecting USB device...")
            eject_usb_device(usb_device.sys_path)

    except Exception as e:
        print(f"[ERROR] Exception during VM HID inspection: {e}")
        status_window.update(f"Exception during VM HID inspection: {e}")
        time.sleep(2)
        status_window.close()
        kill_vm_and_cleanup_overlay(vm, usb_device)
        eject_usb_device(usb_device.sys_path)


def eject_usb_device(device_path):
    """
    De-authorizes and ejects a USB device from the host system.
    :param device_path: The device's system path.
    """
    try:
        set_authorize_device(device_path, False)
    except Exception:
        pass

    try:
        usb_bus_id = os.path.basename(device_path)
        print(f"[INFO] Ejecting USB device from bus {usb_bus_id}...")
        remove_file = f"/sys/bus/usb/devices/{usb_bus_id}/remove"
        if os.path.exists(remove_file):
            with open(remove_file, "w") as f:
                f.write("1")
            print(f"[INFO] USB device {device_path} ejected successfully")
        else:
            print(f"[WARN] Could not eject USB device at {remove_file}. Is the device still plugged in?")

    except PermissionError:
        print("[ERROR] You need sudo rights to eject USB device.")
    except Exception as e:
        print(f"[ERROR] Could not eject USB device {e}")


def kill_vm_and_cleanup_overlay(vm, device: pyudev.Device):
    global CURRENT_VM
    CURRENT_VM = None
    set_authorize_device(device.sys_path, False)

    if vm:
        kill_vm(vm)
        print("[INFO] Success, cleaning up...")
    cleanup_overlay()
    print("[INFO] Done")
    time.sleep(2)


# ============================================================
#                 CLEANUP & SIGNAL HANDLERS
# ============================================================

def restore_system_state():
    """
    Restores normal host USB settings, stops running VMs, and cleans up sockets/files.
    Ensures that auto-probe and auto-authorization are re-enabled so the host
    can use USB devices normally after the daemon exits.
    """
    global _CLEANUP_DONE, CURRENT_VM
    if _CLEANUP_DONE:
        return
    _CLEANUP_DONE = True

    print("\n" + "=" * 60)
    print("[CLEANUP] Restoring host system state...")
    print("=" * 60)

    # 0. Stop any active User-Space Limited HID filter sessions (releases EVIOCGRAB & destroys uinput devices)
    try:
        limited_hid.stop_all_limited_hid()
    except Exception as e:
        print(f"[CLEANUP] Error stopping Limited HID sessions: {e}")

    # 1. Stop active VM if any is still running
    if CURRENT_VM is not None and CURRENT_VM.poll() is None:
        print("[CLEANUP] Active VM detected. Shutting it down...")
        try:
            kill_vm(CURRENT_VM)
        except Exception as e:
            print(f"[CLEANUP] Could not stop VM cleanly: {e}")
        CURRENT_VM = None

    # 2. Re-enable USB drivers_autoprobe
    try:
        set_usb_autoprobe(True)
    except Exception as e:
        print(f"[CLEANUP] Error restoring driver_autoprobe: {e}")

    # 3. Re-enable USB authorized_default (and interface_authorized_default) for all root hubs
    try:
        set_usb_default_authorization(True)
    except Exception as e:
        print(f"[CLEANUP] Error restoring authorized_default: {e}")

    # 3b. Restore blocked USB-C / DisplayPort video connectors back to automatic detection (remove comment to execute)
    # try:
    #     usbc_display_guard.restore_usbc_display_state()
    # except Exception as e:
    #     print(f"[CLEANUP] Error restoring USB-C display connectors: {e}")

    # 4. Clean up overlay image
    try:
        cleanup_overlay()
    except Exception:
        pass

    # 5. Clean up temporary sockets
    for s in (QMP_SOCKET, VIRTIO_SOCKET):
        try:
            if os.path.exists(s):
                os.remove(s)
        except Exception:
            pass

    print("[CLEANUP] Host system state restored successfully.")
    print("=" * 60)


def setup_signal_handlers():
    """
    Registers signal handlers (SIGINT, SIGTERM, SIGHUP) and atexit
    to guarantee restoration of the host USB configuration upon exit.
    """
    def _signal_handler(signum, frame):
        sig_name = signal.Signals(signum).name if hasattr(signal, "Signals") else str(signum)
        print(f"\n[INFO] Signal {sig_name} caught. Initiating graceful shutdown...")
        restore_system_state()
        sys.exit(0)

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, _signal_handler)

    atexit.register(restore_system_state)


# ============================================================
#                       MAIN
# ============================================================

def main():
    print("=== SafeSpaceUSB Daemon & VM HID Inspector ===")

    # Setup cleanup hooks on exit and signals (SIGINT, SIGTERM, etc.)
    setup_signal_handlers()

    # Check dependencies
    if not check_system_deps():
        return

    try:
        # Disable 'authorized_default' values on all usb bus systems and disable drivers_autoprobe
        set_usb_default_authorization(False)
        set_usb_autoprobe(False)

        # Block video output on newly attached USB-C / DisplayPort displays (remove comment to execute)
        # usbc_display_guard.enable_usbc_display_block()

        handle_add_usb()
    except KeyboardInterrupt:
        print("\n[INFO] Interrupted by user (KeyboardInterrupt).")
    except Exception as e:
        print(f"\n[ERROR] Daemon terminated with error: {e}")
        raise
    finally:
        restore_system_state()


if __name__ == "__main__":
    main()
