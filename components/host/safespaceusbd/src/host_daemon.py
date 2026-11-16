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
import pyudev
from pyudev import Monitor, Context

import popup
from vusb import VirtualUSBStick, QMPClient
from popup import show_delete_vusb_popup, StatusWindow, BadUsbCheckWindow
import manage_usb_ids
import check_and_load_bad_usb_config

# ---------------- CONFIG ----------------
VM_NAME_PREFIX = "alpine-usb-"

# Base image location (always correct regardless of where script is run)
SCRIPT_DIR = Path(__file__).resolve().parent
BASE_IMAGE = (SCRIPT_DIR / ".." / ".." / ".." / ".." / "images" / "alpine-base.qcow2").resolve()

# Overlay lives in the same directory as the base image
OVERLAY_IMAGE = BASE_IMAGE.parent / "overlay.qcow2"

QMP_SOCKET = "/tmp/securepass_qmp.sock"
VIRTIO_SOCKET = "/tmp/securepass_virtio.sock"

VUSB_IMMAGE = Path("/tmp/vusb.img")  # temporary vUSB image location

# bad usb check virtio messages
BAD_USB_CHECK_GREEN = "BAD_USB_CHECK_GREEN"
BAD_USB_CHECK_RED = "BAD_USB_CHECK_RED"

# Global state tracking for graceful cleanup
CURRENT_VM = None
UDISKS2_WAS_DISABLED = False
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
        "wget": "wget",
        "virsh": "virsh",
        "yad": "yad"
    }

    for tool, package in tools.items():
        if shutil.which(tool) is None:
            missing.append(package)

    if missing:
        print("USBeSafe startup check:\n")
        print(f"Missing system packages detected: {missing}\n")
        print("To install on Fedora, run:")
        print("  sudo dnf install -y qemu-system-x86-core qemu-img libvirt-client qemu-kvm wget curl yad\n")
        print("To install on Debian/Ubuntu, run:")
        print("  sudo apt-get update")
        print("  sudo apt-get install -y qemu-system-x86 qemu-utils libvirt-clients qemu-kvm wget curl yad\n")
        print("Then re-run the daemon.\n")
        return False

    return True


# ============================================================
#                      Disable Auto-Mount
# ============================================================

def disable_udisks2_service():
    """
    Masks and stops udisks2.service to disable auto-mount.
    """
    global UDISKS2_WAS_DISABLED
    return  # todo remove return after development is finished to disable udisks2
    # 1. systemctl mask udisks2.service
    mask_command = ["systemctl", "mask", "udisks2.service"]
    try:
        subprocess.run(mask_command, check=True, capture_output=True, text=True)
        print("✅ udisks2 successfully masked.")
    except subprocess.CalledProcessError as e:
        print(f"❌ Error when trying to mask udisks2. Code {e.returncode}: {e.stderr.strip()}")
        return False

    # 2. systemctl stop udisks2.service
    stop_command = ["systemctl", "stop", "udisks2.service"]
    try:
        subprocess.run(stop_command, check=True, capture_output=True, text=True)
        print("✅ udisks2 sucessfully stopped.")
        UDISKS2_WAS_DISABLED = True
        return True
    except subprocess.CalledProcessError as e:
        print(f"❌ Error when trying to stop udisks2. Code {e.returncode}: {e.stderr.strip()}")
        return False


def restore_udisks2_service():
    """
    Unmasks and starts udisks2.service.
    """
    print("[CLEANUP] Restoring udisks2 service...")
    try:
        subprocess.run(["systemctl", "unmask", "udisks2.service"], check=True, capture_output=True, text=True)
        subprocess.run(["systemctl", "start", "udisks2.service"], check=True, capture_output=True, text=True)
        print("✅ udisks2 successfully unmasked and started.")
    except Exception as e:
        print(f"❌ Error restoring udisks2: {e}")



def set_usb_default_authorization(enable: bool):
    """
    Iterates over all USB root hubs and sets the 'authorized_default' value.

    Args:
        enable (bool):
            If True, sets authorized_default to '1' (Auto-authorize new devices).
            If False, sets authorized_default to '0' (Do not authorize new devices).
    """
    base_path = Path("/sys/bus/usb/devices")

    # Determine the string value to write based on the boolean input
    target_value = "1" if enable else "0"
    state_desc = "ENABLED" if enable else "DISABLED"

    print(f"[INFO] Auto-authorization will be {state_desc} ({target_value})...")

    if not base_path.exists():
        print(f"[ERROR]: Path {base_path} does not exist. Are you using a Linux OS :D ?")
        return

    changed_count = 0

    # Iterate over all items in the directory
    for device_dir in base_path.iterdir():
        # Filter: We only want Root Hubs (e.g., usb1, usb2, usb10)
        # We ignore sub-devices like '1-1'
        if device_dir.name.startswith("usb") and device_dir.name[3:].isdigit():

            auth_file = device_dir / "authorized_default"

            if auth_file.exists():
                try:
                    # Read current value to check if an update is actually needed
                    current_val = auth_file.read_text().strip()

                    if current_val != target_value:
                        # Write the new value
                        auth_file.write_text(target_value)
                        print(
                            f"[OK] {device_dir.name}: authorized_default changed from {current_val} to {target_value}.")
                        changed_count += 1
                    else:
                        print(f"[INFO] {device_dir.name}: Already set to {target_value}.")

                except PermissionError:
                    print(f"[ERROR] Permission denied for {device_dir.name}. Please run with 'sudo'.")
                except Exception as e:
                    print(f"[ERROR] Failed to access {device_dir.name}: {e}")
            else:
                # Some controllers might not support this attribute
                print(f"[SKIP] {device_dir.name}: File 'authorized_default' not found.")

    print("-" * 40)
    print(f"[INFO] Done. Updated {changed_count} USB buses to {target_value}.")


# ============================================================
#                     OVERLAY CREATION
# ============================================================

def create_overlay():
    print("[INFO] Creating overlay…")

    if os.path.exists(OVERLAY_IMAGE):
        os.remove(OVERLAY_IMAGE)

    subprocess.run([
        "qemu-img", "create",
        "-f", "qcow2",  # <--- format of the new image
        "-F", "qcow2",  # <--- tell QEMU the backing image format
        "-b", str(BASE_IMAGE),
        str(OVERLAY_IMAGE)
    ], check=True)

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
    - pass through the real USB device
    """

    print("[INFO] Starting scanning VM with live display")

    # Remove old sockets
    for s in (QMP_SOCKET, VIRTIO_SOCKET):
        if os.path.exists(s):
            os.remove(s)
    try:
        qemu_cmd = [
            "qemu-system-x86_64",
            "-m", "1024",
            "-smp", "2",

            "-drive", f"file={OVERLAY_IMAGE},format=qcow2",

            "-display", "gtk",

            # --- Disable network access ---
            "-nic", "none",
            # --- Virtio communication channel ---
            "-chardev", f"socket,id=virtiocomm,path={VIRTIO_SOCKET},server=on,wait=off",
            "-device", "virtio-serial-pci",
            "-device", "virtserialport,chardev=virtiocomm,name=com.securepass.comm",

            # --- QMP channel ---
            "-qmp", f"unix:{QMP_SOCKET},server,nowait",
            "-usb",  # Enable USB
            # --- USB controller (device will be hotplugged via QMP once VM is ready) ---
            "-device", "qemu-xhci,id=xhci"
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

    # Wait for virtio socket
    while not os.path.exists(VIRTIO_SOCKET):
        if vm.poll() is not None:
            raise Exception(f"VVM died while booting (Exit Code: {vm.returncode})")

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


def wait_for_virtio_handshake(vm, vid, pid, status_window, timeout=600):
    """
    Keeps a single VirtIO socket connection open during VM boot,
    hotplugs the USB device upon receiving VM_READY, and waits for HID_INSPECTOR_READY.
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
                        attach_usb_host_via_qmp(vid, pid)
                        status_window.update("Waiting for HID Inspector...")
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
#                       BAD USB CHECK
# ============================================================
def bad_usb_check(first_message: str, vm, timeout) -> str:
    window = BadUsbCheckWindow()
    window.start()

    try:
        message = first_message
        while True:
            # Wenn wir keine Nachricht haben, warten wir auf die nächste
            if message is None:
                # wait_for_virtio blockiert, bis was kommt
                message = wait_for_virtio(vm, timeout).strip()

            # Prüfen, ob es ein Status-Update ist
            if message in [BAD_USB_CHECK_GREEN, BAD_USB_CHECK_RED]:
                window.next()
                message = None  # Wichtig: Auf None setzen, damit wir im nächsten Loop neu lesen
            else:
                # Es ist keine Farbe, also ist es das Endergebnis (oder Fehler)
                return message

    finally:
        # WICHTIG: Das Fenster wird geschlossen, egal ob return oder Crash
        window.close()


# ============================================================
#                    EXISTING USB LISTENER
# ============================================================

def set_usb_autoprobe(enabled: bool):
    """Activates or deactivates driver_autoprobe"""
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


def authorize_and_trigger_usb_probe(device: pyudev.Device):
    """Send usb interface to drivers_probe"""
    probing_path = "/sys/bus/usb/drivers_probe"

    set_authorize_device(device.sys_path, True)

    try:
        with open(probing_path, "w") as f:
            f.write(device.sys_name)

        print(f"[INFO] USB probe initialized for {device.sys_name}")
    except Exception as e:
        print(f"[ERROR] Could not set driver_probe: {e}")

    for child in device.children:
        print(child.device_type)
        if child.device_type == 'usb_interface':
            sys_name = child.sys_name
            print(f"Interface gefunden: {child.sys_name}")

            try:
                with open(probing_path, "w") as f:
                    f.write(sys_name)

                print(f"[INFO] USB probe initialized for {sys_name}")
            except Exception as e:
                print(f"[ERROR] Could not set driver_probe: {e}")


def set_authorize_device(device_sys_path, enable: bool) -> bool:
    """
    Activates or deactivates authorization
    :param device_sys_path: The path to the device
    :param enable: Whether to enable or disable authorization
    :returns: True or False if setting the authorization value was successful
    """
    try:
        val = "1" if enable else "0"
        auth_path = os.path.join(device_sys_path, "authorized")
        with open(auth_path, "w") as f:
            f.write(val)
        if enable:
            print(f"[INFO] Successfully authorized device {device_sys_path}")
        else:
            print(f"[INFO] Successfully unauthorized device {device_sys_path}")
        return True
    except Exception as e:
        print(f"[Error] An error occurred during authorization: {e}")
        return False


def safe_authorize_device(device_sys_path):
    """
    Authorizes the device but deactivates driver_autoprobe before, so no drivers are loaded on the host.
    Also sets bConfigurationValue of this device to 1.
    """
    print(f"[INFO] Deactivating driver_autoprobe globally and authorizing device: {device_sys_path}")
    set_usb_autoprobe(False)
    if set_authorize_device(device_sys_path, True):
        time.sleep(0.5)  # wait a little
    else:
        print("Reactivating driver_autoprobe...")
        set_usb_autoprobe(True)
        return False

    try:
        config_path = os.path.join(device_sys_path, "bConfigurationValue")

        with open(config_path, "w") as f:
            f.write("1")

        print(f"[INFO] Device {device_sys_path} bConfigurationValue configured (Active Config=1)")
        time.sleep(0.5)  # wait a little
    except Exception as e:
        print(f"ERROR: Could not set configuration: {e}")
        return False

    return True


def handle_add_usb():
    """
    Listens to ADD udev events and reads the following properties:
    - VID
    - PID
    - Serial Number (if present)
    - Path
    - Is mass storage device

    Shows popup, creates status window, then runs the full
    production scanning pipeline (overlay, virtio, QMP, OK/FAIL, copy_done).
    """

    context: Context = pyudev.Context()
    monitor: Monitor = pyudev.Monitor.from_netlink(context)
    monitor.filter_by(subsystem='usb')

    print("=" * 60)
    print("Waiting for new USB Devices... (Event type ADD)")
    print("=" * 60)

    for device in iter(monitor.poll, None):
        device: pyudev.Device = device

        # --- Check correct event type ---
        if device is None or device.action != 'add':
            continue

        ############### SEE DEVICE ATTRIBUTES ###############
        # for key, value in device.items():
        #    print(f"  {key:<20}: {value}")

        print(f"[INFO] {device} connected")

        # --- Only parent USB device ---
        if device.get('DEVTYPE') != 'usb_device':
            print(f"Device type is {device.get('DEVTYPE')}. Skipping.")
            continue

        set_authorize_device(device.sys_path, False)

        print(f"[INFO] Safe wakeup of {device.device_path}...")

        # --- VID/PID extraction ---
        vid = device.get('ID_VENDOR_ID', None)
        pid = device.get('ID_MODEL_ID', None)
        serial = device.get('ID_SERIAL_SHORT', device.get('ID_SERIAL', None))

        if vid is None or pid is None:
            print("[Warning] Cannot identify usb device")
            print("[Warning] Device does not provide a vendor id and / or a product id. Skipping.")
            continue

        # Extract human-readable vendor and product names from vid and pid
        vendor_name, product_name = manage_usb_ids.get_vendor_and_product_names(device)

        # Wait briefly for kernel to finish setting up children
        time.sleep(2)

        print("\n✅ New USB Device detected!")
        print("-" * 40)
        print(f"  VID               : {vid}, {vendor_name}")
        print(f"  PID               : {pid}, {product_name}")
        print(f"  Serial Number     : {serial}")
        print(f"  Path              : {device.device_path}")
        print("-" * 40)
        print("\n")

        device_info = {"vid": vid, "vendor_name": vendor_name, "pid": pid, "product_name": product_name,
                       "serial": serial}

        # check if usb device is already on the whitelist
        device_hash_for_whitelisting = manage_usb_ids.get_hashed_device_attributes(device)
        is_on_whitelist = manage_usb_ids.is_device_whitelisted(device_hash_for_whitelisting)
        if is_on_whitelist:
            print("[Info] Device is present on the whitelist.")
            authorize_and_trigger_usb_probe(device)
            print("[OK] Check complete. Device can now be used on the host system")
            continue

        else:
            print("[Warning] Device is NOT present on the whitelist and needs to be scanned.")

            if not popup.show_scan_popup(device_info):
                print("🚫 Scan cancelled by user")
                continue

            print("[Info] Scan accepted by user (or auto-timeout). Device will be passed to VM for secure scanning...")

            # deactivate device_autoprobe and then authorize this device
            safe_authorize_device(device.sys_path)

            status_window = StatusWindow(device_info)
            status_window.start()
            status_window.update("Building VM configuration...")
            try:
                status_window.update("Preparing VM overlay and starting VM with live display...")

                # --- Full Scan & HID Inspection Logic ---
                run_prod_scan(vid, pid, status_window, device, device_hash_for_whitelisting, device_info)

            except Exception as e:
                status_window.update(f"Error: {str(e)}")
                print(f"[ERROR] Exception during VM scan: {e}")
                time.sleep(3)
                status_window.close()
                raise


# ============================================================
#                       USB LOGIC
# ============================================================

def run_prod_scan(vid, pid, status_window, usb_device, device_hash: str, device_info: dict = None):
    """
    Runs VM with HID live inspection:
    - Overlay creation
    - Start VM with live GTK display
    - Virtio messaging
    - Live HID inspection (inspect keystrokes safely)
    - User decision (Authorize on host or Eject)
    - Shutdown & Cleanup
    """

    global CURRENT_VM
    result = ""
    is_mass_storage = None
    vm = None

    # Check if KVM is available
    kvm_available = os.path.exists("/dev/kvm")
    timeout = 600 if kvm_available else 1200  # more time if no kvm

    try:
        status_window.update("Creating VM overlay...")
        create_overlay()
        status_window.update("Starting VM with live display...")
        vm = start_vm(vid, pid, kvm_available)
        CURRENT_VM = vm

        status_window.update("Waiting for VM to finish booting...")
        message = wait_for_virtio_handshake(vm, vid, pid, status_window, timeout).strip()

        # Handle HID Live Inspector
        if message == "HID_INSPECTOR_READY" or message.startswith("BAD_USB_CHECK") or message == "ok,False":
            status_window.update("HID Live-Inspektion aktiv im VM-Fenster...")
            time.sleep(1)
            status_window.close()

            info = device_info or {"vid": vid, "pid": pid, "vendor_name": "USB", "product_name": "Device"}
            should_authorize = popup.show_hid_inspection_popup(info)

            if should_authorize:
                print("[INFO] User approved device. Adding to whitelist and authorizing on host...")
                kill_vm_and_cleanup_overlay(vm, usb_device)
                manage_usb_ids.add_to_whitelist_file(device_hash)
                authorize_and_trigger_usb_probe(usb_device)
                print("[OK] Device authorized and available on host.")
            else:
                print("[INFO] User declined device or closed inspection. Ejecting USB device...")
                kill_vm_and_cleanup_overlay(vm, usb_device)
                eject_usb_device(usb_device.sys_path)
            return

        status_window.update("Processing scan results...")

        if "," in message:
            result, is_mass_storage = message.split(',', 1)
        else:
            result = message
            is_mass_storage = "False"

    except Exception as e:
        print(f"[ERROR] Exception during VM creation: {e}")
        kill_vm_and_cleanup_overlay(vm, usb_device)
        eject_usb_device(usb_device.sys_path)
        status_window.update("An exception occurred during scan. Closing application...")
        time.sleep(3)
        status_window.close()
        return

    finally:
        time.sleep(1)

    if result == "fail":
        status_window.update("Scan FAILED! Ejecting usb device...")
        kill_vm_and_cleanup_overlay(vm, usb_device)
        eject_usb_device(usb_device.sys_path)
        time.sleep(3)
        status_window.close()
        return

    if result == "ok":
        if is_mass_storage == "False":
            print("[Info] Device will be added to whitelist...")
            status_window.update("Device is safe! Shutting down VM...")
            kill_vm_and_cleanup_overlay(vm, usb_device)
            status_window.update("Adding device to whitelist...")
            manage_usb_ids.add_to_whitelist_file(device_hash)
            status_window.update("Authorizing device on host...")
            authorize_and_trigger_usb_probe(usb_device)
            status_window.update("Device was successfully authorized and added to the whitelist!")
            time.sleep(3)
            status_window.close()
            return

        elif is_mass_storage == "True":
            print("[Info] Device was marked as a mass storage device and will not be added to the whitelist")

            status_window.update("Device is safe! Preparing for file copy...")
            # ---------------- SECOND MESSAGE (USB SIZE) ----------------
            status_window.update("Waiting for USB size information...")
            real_usb_size_gb = wait_for_virtio(vm, timeout)
            if not real_usb_size_gb.isdigit():
                status_window.update("Error: Invalid USB size received from VM.")
                kill_vm_and_cleanup_overlay(vm, usb_device)
                eject_usb_device(usb_device.sys_path)
                time.sleep(3)
                status_window.close()
                return

            status_window.update(f"Preparing vUSB of size {real_usb_size_gb} GB...")
            v_usb = VirtualUSBStick(image_path=VUSB_IMMAGE, size_mb=int(real_usb_size_gb) * 1024, qmp_socket=QMP_SOCKET,
                                    device_id="vusb")
            try:
                v_usb.create(filesystem='vfat', label='USBeSafe')
                v_usb.attach_to_vm()
                status_window.update("vUSB attached to VM, waiting for copy…")
            except Exception as e:
                status_window.update(f"Error setting up vUSB: {e}")
                kill_vm_and_cleanup_overlay(vm, usb_device)
                eject_usb_device(usb_device.sys_path)
                status_window.close()
                return

            # ---------------- WAIT FOR "copy_done" ----------------
            status_window.update("Copying files to vUSB...")
            msg = wait_for_virtio(vm, timeout)
            if msg == "copy_done":
                #time.sleep(100000) #debug sleep
                status_window.update("Copy completed.")
                time.sleep(2)
                status_window.update("Detaching vUSB from VM...")
                v_usb.detach_from_vm()
                status_window.update("Shutting down VM…")
                kill_vm_and_cleanup_overlay(vm, usb_device)
                status_window.update("Mounting vUSB on host...")
                v_usb.mount_on_host()
                status_window.update(f"vUSB mounted on host at {v_usb.host_mount}")

                if show_delete_vusb_popup(v_usb.host_mount):
                    status_window.update("Cleaning up vUSB...")
                    v_usb.unmount_from_host()
                    os.remove(v_usb.image_path)
                    status_window.update("Temporary vUSB image deleted.")
                else:
                    status_window.update("Temporary vUSB image kept.")

                time.sleep(3)
                status_window.close()
                return
            else:
                status_window.update("Error: Unexpected message from VM.")
                print("[ERROR] Unknown message while trying to wait for 'copy_done'")
                time.sleep(3)
                status_window.close()
                kill_vm_and_cleanup_overlay(vm, usb_device)
                eject_usb_device(usb_device.sys_path)
                return

        else:
            print("[ERROR] Variable is_mass_storage is unknown")
            status_window.update("Error: Invalid device type response from VM.")
            time.sleep(2)
            status_window.update("Shutting down VM...")
            kill_vm_and_cleanup_overlay(vm, usb_device)
            status_window.update("Ejecting USB device...")
            eject_usb_device(usb_device.sys_path)
            time.sleep(2)
            status_window.close()
            return


def eject_usb_device(device_path):
    """
    Eject an usb device from the host system.
    :param device_path: The device's system path.
    """
    try:
        usb_bus_id = os.path.basename(device_path)
        print(f"[INFO] Ejecting USB device from bus {usb_bus_id}...")
        remove_file = f"/sys/bus/usb/devices/{usb_bus_id}/remove"
        if os.path.exists(remove_file):
            with open(remove_file, 'w') as f:
                f.write('1')
            print(f"[INFO] USB device {device_path} ejected successfully")
        else:
            print(f"[ERROR] Could not eject USB device at {remove_file}. Is the device still plugged in?")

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
    time.sleep(3)  # <-- IS IMPORTANT


def is_bad_usb_protection_active() -> bool:
    # load usbesafe config file and extract necessary keys
    usbesafe_config = check_and_load_bad_usb_config.load_usbesafe_config()
    is_active: bool = usbesafe_config.get(check_and_load_bad_usb_config.BAD_USB_PROTECTION, 0)
    return is_active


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

    # 3. Re-enable USB authorized_default for all root hubs
    try:
        set_usb_default_authorization(True)
    except Exception as e:
        print(f"[CLEANUP] Error restoring authorized_default: {e}")

    # 4. Restore udisks2 if it was disabled during daemon run
    if UDISKS2_WAS_DISABLED:
        try:
            restore_udisks2_service()
        except Exception as e:
            print(f"[CLEANUP] Error restoring udisks2 service: {e}")

    # 5. Clean up overlay image
    try:
        cleanup_overlay()
    except Exception:
        pass

    # 6. Clean up temporary sockets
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
    print("=== USBeSafe Daemon, Production Mode ===")

    # Setup cleanup hooks on exit and signals (SIGINT, SIGTERM, etc.)
    setup_signal_handlers()

    # Check dependencies
    if not check_system_deps():
        return

    try:
        # Disable 'authorized_default' values on all usb bus systems
        set_usb_default_authorization(False)
        set_usb_autoprobe(False)
        disable_udisks2_service()  # disable and mask udisks2 to disable automount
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
