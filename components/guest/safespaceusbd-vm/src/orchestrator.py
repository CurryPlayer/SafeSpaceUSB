import os
import termios
import time

import pyudev
from pyudev import Device

import host_communication
from badusb.bad_usb_check import start_hid_inspector, print_to_screens

# VID/PID combinations of standard devices on the VM (USB Controllers). Should not be scanned.
SKIP_DEVICES = [("1d6b", "0001"), ("1d6b", "0002"), ("1d6b", "0003")]


def disable_tty_echo():
    """Disables kernel TTY echo and canonical mode on tty1 so raw keystrokes never appear before grab()."""
    for tty_path in ("/dev/tty1", "/dev/console"):
        try:
            with open(tty_path, "rb+") as f:
                fd = f.fileno()
                attrs = termios.tcgetattr(fd)
                attrs[3] = attrs[3] & ~termios.ECHO & ~termios.ICANON
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
        except Exception:
            pass


def find_target_usb_device(context: pyudev.Context) -> tuple[Device | None, str | None, str | None]:
    """Finds the non-controller USB device passed into the VM."""
    for device in context.list_devices(subsystem="usb"):
        vid_bytes = device.attributes.get('idVendor')
        pid_bytes = device.attributes.get('idProduct')

        if vid_bytes is None or pid_bytes is None:
            continue

        vid = vid_bytes.decode('utf-8').strip()
        pid = pid_bytes.decode('utf-8').strip()

        if (vid, pid) in SKIP_DEVICES:
            continue

        return device, vid, pid

    return None, None, None


def get_device_drivers(device: Device) -> set[str]:
    """Collects bound drivers of the USB device and its child interfaces."""
    drivers = set()
    if device.driver:
        drivers.add(device.driver)
    for child in device.children:
        if child.driver:
            drivers.add(child.driver)
    return drivers


def main():
    # Immediately disable TTY echo before any USB device can be attached
    disable_tty_echo()

    context = pyudev.Context()

    # Ensure VirtIO port is ready before signaling host
    for _ in range(50):
        if os.path.exists(host_communication.VIRTIO_PORT_PATH):
            break
        time.sleep(0.1)

    print_to_screens(
        "\n"
        "\033[1;36m============================================================\033[0m\n"
        "\033[1;33m        SafeSpaceUSB - VM Booted & Console Secured          \033[0m\n"
        "\033[1;36m============================================================\033[0m\n"
        " Status : Waiting for Host to attach USB device...\n"
        " Please do NOT press any keys yet.\n"
    )

    # Tell host that VM has finished booting and is ready for USB hotplug
    host_communication.send_to_host("VM_READY")

    # Wait up to 30 seconds for host to attach the USB device via QMP
    device_to_scan = None
    vid, pid = None, None

    for _ in range(600):
        device_to_scan, vid, pid = find_target_usb_device(context)
        if device_to_scan is not None:
            break
        time.sleep(0.05)

    if device_to_scan is None:
        print_to_screens("[ERROR] Timeout waiting for USB device attachment from host.")
        host_communication.send_to_host("ERROR")
        return

    print_to_screens(f"[+] USB device attached to VM: VID={vid} PID={pid}")

    # Wait briefly (up to 5 seconds) for kernel to bind HID driver (do NOT break early on usb-storage for composite devices!)
    device_drivers = set()
    for _ in range(100):
        try:
            refreshed = pyudev.Devices.from_sys_path(context, device_to_scan.sys_path)
            device_drivers = get_device_drivers(refreshed)
            if "hid-generic" in device_drivers or "usbhid" in device_drivers:
                break
        except Exception:
            pass
        time.sleep(0.05)

    if "hid-generic" in device_drivers or "usbhid" in device_drivers:
        print_to_screens("[*] HID driver detected. Initializing secure keystroke grab...")
        start_hid_inspector(vid, pid)
        return

    # If device is not an HID device
    print_to_screens("[INFO] Device has no HID/keyboard drivers loaded.")
    host_communication.send_to_host("NO_HID_DRIVER")
    return


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print_to_screens(f"[ERROR] Orchestrator crashed: {e}")
        host_communication.send_to_host("ERROR")
