#!/usr/bin/env python3

# ------------------------------------------------------------
# FIX SNAP/VSCODE ENV POLLUTION THAT BREAKS GTK/YAD
# ------------------------------------------------------------
import os

BAD_ENV_VARS = [
    "GTK_PATH",
    "LOCPATH",
    "GIO_MODULE_DIR",
    "GTK_IM_MODULE_FILE",
    "GTK_EXE_PREFIX",
    "XDG_DATA_DIRS",
    "XDG_DATA_HOME",
]

for var in BAD_ENV_VARS:
    if var in os.environ:
        os.environ.pop(var, None)

# ------------------------------------------------------------
# Normal imports AFTER cleanup
# ------------------------------------------------------------
import html
import subprocess
import threading
import time
from typing import List, Optional

import usb_policy
from usb_policy import (
    ALL_CATEGORIES,
    CASE_DISCREPANCY_HID,
    CASE_HEADSET_WITH_HID,
    CASE_KEYBOARD_HID,
    CASE_MOUSE_WITH_KB_HID,
    CASE_OTHER_ALL_INTERFACES,
    CAT_OTHER_ALL,
    CAT_USB_STICK,
    PolicyEvaluation,
    USBInterfaceInfo,
)

# Configuration
POPUP_TIMEOUT = 30  # Legacy timeout for old scan popup


def _esc(val) -> str:
    """Safely escapes strings for Pango markup in YAD dialogs."""
    if val is None:
        return "N/A"
    return html.escape(str(val))


def _format_interfaces_markup(interfaces: List[USBInterfaceInfo]) -> str:
    """Formats USB interfaces with Pango color highlights for HID interfaces."""
    if not interfaces:
        return "<i>No USB interfaces found in device descriptors</i>"

    lines = []
    for iface in interfaces:
        label = _esc(f"Interface #{iface.interface_number} [{iface.code_str}]: {iface.human_name}")
        if iface.is_hid:
            lines.append(f"  • <span foreground='#d9534f' weight='bold'>{label} ⚠️</span>")
        else:
            lines.append(f"  • <span foreground='#2b7a0b' weight='bold'>{label}</span>")
    return "\n".join(lines)


def _format_device_header_markup(device_info: dict, interfaces: Optional[List[USBInterfaceInfo]] = None) -> str:
    vid = _esc(device_info.get("vid", "Unknown"))
    pid = _esc(device_info.get("pid", "Unknown"))
    vendor_name = _esc(device_info.get("vendor_name", "Unknown"))
    product_name = _esc(device_info.get("product_name", "Unknown"))
    serial = _esc(device_info.get("serial", "N/A"))

    header = (
        f"<b>Manufacturer (VID):</b> {vendor_name} (<tt>{vid}</tt>)\n"
        f"<b>Product (PID):</b> {product_name} (<tt>{pid}</tt>)\n"
        f"<b>Serial Number:</b> <tt>{serial}</tt>\n"
    )
    if interfaces is not None:
        header += "\n<b>USB interfaces requested by device (read without loading drivers):</b>\n"
        header += _format_interfaces_markup(interfaces) + "\n"
    return header


# ============================================================
#       1. GOODUSB DEVICE CATEGORY SELECTION DIALOG
# ============================================================

def show_device_selection_popup(
    device_info: dict,
    interfaces: List[USBInterfaceInfo],
) -> Optional[str]:
    """
    First dialog shown when a new USB device is plugged in.
    Displays metadata and claimed interfaces (read while authorized=0)
    and asks the user to select which type of device they connected.

    Returns:
        Selected category string (from ALL_CATEGORIES) or None if aborted/ejected.
    """
    header = _format_device_header_markup(device_info, interfaces)

    has_hid = any(i.is_hid for i in interfaces)
    hid_notice = ""
    if has_hid:
        hid_notice = (
            "\n<span foreground='#d9534f' weight='bold'>"
            "Notice: This device wants to load an HID driver (keyboard/mouse)!"
            "</span>\n"
        )

    message = (
        "<b>New USB Device Detected (Driver Loading Blocked)</b>\n\n"
        f"{header}"
        f"{hid_notice}\n"
        "<b>Which device did you just connect?</b>\n"
        "<i>(Only the interfaces required for the selected device type will be authorized)</i>"
    )

    # Build radiolist rows for YAD: [TRUE/FALSE, Category, Description]
    category_descriptions = {
        usb_policy.CAT_USB_STICK: "Allows Mass Storage (0x08) only – strictly blocks HID",
        usb_policy.CAT_KEYBOARD: "Allows HID Keyboard (0x03) – optional VM inspection",
        usb_policy.CAT_MOUSE: "Allows HID Mouse (03:01:02) – keyboard interfaces only after VM inspection",
        usb_policy.CAT_HEADSET: "Allows Audio (0x01) – for HID, choose between VM inspection or direct approval",
        usb_policy.CAT_MICROPHONE: "Allows Audio (0x01) – blocks unexpected HID",
        usb_policy.CAT_WEBCAM: "Allows Video (0x0e) and Audio (0x01) – strictly blocks HID",
        usb_policy.CAT_OTHER_ALL: "Allows ALL requested interfaces – High Risk (requires extra confirmation)",
    }

    cmd = [
        "yad",
        "--list",
        "--radiolist",
        "--title=SafeSpaceUSB - Device Selection (GoodUSB Principle)",
        f"--text={message}",
        "--width=900",
        "--height=700",
        "--on-top",
        "--column=Select:RD",
        "--column=Device Type:TEXT",
        "--column=Allowed Interfaces / Policy:TEXT",
        "--print-column=2",
        "--separator=",
        "--button=Block and Eject:1",
        "--button=Confirm Selection:0",
    ]

    for idx, cat in enumerate(ALL_CATEGORIES):
        is_default = "TRUE" if idx == 0 else "FALSE"
        cmd.extend([is_default, cat, category_descriptions.get(cat, "")])

    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            selected = result.stdout.strip().splitlines()
            if selected:
                chosen = selected[0].strip().rstrip("|")
                if chosen in ALL_CATEGORIES:
                    print(f"[INFO] User selected device category: {chosen}")
                    return chosen
        print("[INFO] User cancelled device selection or chose to eject.")
        return None
    except Exception as e:
        print(f"⚠️ Error showing device selection popup: {e}")
        return None


# ============================================================
#       2. KNOWN DEVICE CONFIRMATION DIALOG (GOODUSB)
# ============================================================

def show_known_device_confirmation_popup(
    device_info: dict,
    policy_entry: dict,
    interfaces: List[USBInterfaceInfo],
) -> str:
    """
    GoodUSB-style confirmation dialog when a previously registered device is reconnected
    and its claimed interfaces match the stored policy.

    Returns:
        "ALLOW": Authorize only the stored allowed_interface_numbers on host.
        "INSPECT_VM": Inspect device in VM first.
        "EJECT": Block and eject device.
    """
    header = _format_device_header_markup(device_info, interfaces)
    saved_cat = _esc(policy_entry.get("category", "Unknown"))
    allowed_nums = policy_entry.get("allowed_interface_numbers", [])
    allowed_str = ", ".join(f"#{n}" for n in allowed_nums) if allowed_nums else "None"
    is_limited_hid = bool(policy_entry.get("limited_hid", False))
    limited_badge = " <b>(Limited HID: Volume/Mute Only)</b>" if is_limited_hid else ""

    message = (
        "<b>Known USB Device Recognized!</b>\n\n"
        f"{header}\n"
        f"<b>Saved Device Type:</b> <span foreground='#005cc5' weight='bold'>{saved_cat}</span>{limited_badge}\n"
        f"<b>Interfaces to Authorize:</b> <tt>{_esc(allowed_str)}</tt>\n\n"
        "Does this match the physical device you just connected?"
    )

    cmd = [
        "yad",
        "--question",
        "--title=SafeSpaceUSB - Confirm Known USB Device",
        f"--text={message}",
        "--width=620",
        "--on-top",
        "--buttons-layout=center",
        "--button=No / Eject:1",
        "--button=Inspect in VM:2",
        "--button=Yes, Authorize Device:0",
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return "ALLOW"
        elif result.returncode == 2:
            return "INSPECT_VM"
        else:
            return "EJECT"
    except Exception as e:
        print(f"⚠️ Error showing known device popup: {e}")
        return "EJECT"


def show_anomaly_warning_popup(
    device_info: dict,
    policy_entry: dict,
    interfaces: List[USBInterfaceInfo],
) -> str:
    """
    Shown when a known device (matching VID/PID/Serial hash) suddenly claims DIFFERENT
    interfaces than previously registered (e.g. BadUSB spoofing a known USB stick).

    Returns:
        "INSPECT_VM", "RECLASSIFY", or "EJECT"
    """
    header = _format_device_header_markup(device_info, interfaces)
    saved_cat = _esc(policy_entry.get("category", "Unknown"))
    old_ifaces = _esc(", ".join(policy_entry.get("claimed_interfaces", [])))
    new_ifaces = _esc(", ".join(i.code_str for i in interfaces))

    message = (
        "<span foreground='#d9534f' size='large' weight='bold'>"
        "⚠️ SECURITY WARNING: Interface Change on Known Device!"
        "</span>\n\n"
        f"{header}\n"
        f"This device was previously registered as <b>{saved_cat}</b>.\n"
        f"<b>Previous Interfaces:</b> <tt>{old_ifaces}</tt>\n"
        f"<b>Currently Requested Interfaces:</b> <tt>{new_ifaces}</tt>\n\n"
        "A BadUSB device may have spoofed the identity (VID/PID/Serial) of a known device "
        "to covertly load an HID driver!\n\n"
        "How would you like to proceed?"
    )

    cmd = [
        "yad",
        "--warning",
        "--title=SafeSpaceUSB - BadUSB Spoofing Warning!",
        f"--text={message}",
        "--width=650",
        "--on-top",
        "--buttons-layout=center",
        "--button=Eject Immediately:1",
        "--button=Reclassify Device:2",
        "--button=Inspect in VM:0",
    ]

    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0:
            return "INSPECT_VM"
        elif result.returncode == 2:
            return "RECLASSIFY"
        return "EJECT"
    except Exception as e:
        print(f"⚠️ Error showing anomaly popup: {e}")
        return "EJECT"


# ============================================================
#       3. POLICY ACTION & BADUSB WARNING DIALOGS
# ============================================================

def show_policy_action_popup(
    device_info: dict,
    evaluation: PolicyEvaluation,
) -> str:
    """
    Displays the appropriate follow-up dialog when an HID interface is involved,
    when there is a discrepancy between the user's chosen category and claimed interfaces,
    or when the user chose the high-risk "Allow All Interfaces" option.

    Returns one of:
        "INSPECT_VM"      -> Boot VM and inspect HID input live
        "ALLOW_BASE_ONLY" -> Authorize ONLY non-HID / pure-mouse interfaces on host, block HID
        "ALLOW_FULL"      -> Authorize category interfaces (or all interfaces for CAT_OTHER_ALL) on host
        "EJECT"           -> Do not authorize, eject device
    """
    header = _format_device_header_markup(device_info, evaluation.all_interfaces)
    cat_esc = _esc(evaluation.category)
    reason_esc = _esc(evaluation.reason_message)

    # --- Case 1: Discrepancy / Unexpected HID (e.g. USB Stick / Webcam / Microphone with HID) ---
    if evaluation.case_type == CASE_DISCREPANCY_HID:
        message = (
            "<span foreground='#d9534f' size='large' weight='bold'>"
            "⚠️ WARNING: Unexpected Interface / Suspected BadUSB!"
            "</span>\n\n"
            f"<b>Selected Category:</b> {cat_esc}\n\n"
            f"{header}\n"
            f"<span foreground='#d9534f' weight='bold'>{reason_esc}</span>\n\n"
            "A device requesting an HID driver can silently inject keystrokes "
            "and execute commands on the host system.\n\n"
            "What would you like to do?"
        )

        cmd = [
            "yad",
            "--warning",
            "--title=SafeSpaceUSB - BadUSB Warning (Unexpected Interface)",
            f"--text={message}",
            "--width=650",
            "--on-top",
            "--buttons-layout=center",
            "--button=Block and Eject:1",
        ]

        if evaluation.has_any_matching_base_interface:
            cmd.append(f"--button=Allow as {evaluation.category} Only (No HID):2")

        if evaluation.has_hid and evaluation.category == usb_policy.CAT_MICROPHONE:
            cmd.append("--button=Audio + Limited HID (Volume/Mute Only):4")

        if evaluation.has_hid:
            cmd.append("--button=Inspect in VM:0")

        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode == 0 and evaluation.has_hid:
                return "INSPECT_VM"
            elif result.returncode == 2 and evaluation.has_any_matching_base_interface:
                return "ALLOW_BASE_ONLY"
            elif result.returncode == 4 and evaluation.has_hid:
                return "ALLOW_LIMITED_HID"
            return "EJECT"
        except Exception as e:
            print(f"⚠️ Error in discrepancy popup: {e}")
            return "EJECT"

    # --- Case 2: Headset with HID interface ---
    elif evaluation.case_type == CASE_HEADSET_WITH_HID:
        message = (
            "<b>Headset with Additional HID Interface Detected</b>\n\n"
            f"{header}\n"
            f"{reason_esc}\n\n"
            "<b>Tip (GoodUSB Limited HID):</b> Choose <i>'Audio + Limited HID (Volume/Mute Only)'</i> "
            "to allow volume and mute buttons while blocking all keyboard letters and shortcuts in user space.\n\n"
            "How would you like to proceed?"
        )
        cmd = [
            "yad",
            "--question",
            "--title=SafeSpaceUSB - Headset with HID Interface",
            f"--text={message}",
            "--width=720",
            "--on-top",
            "--buttons-layout=center",
            "--button=Block and Eject:1",
            "--button=Audio Only (Block HID):2",
            "--button=Audio + Limited HID (Volume/Mute Only):4",
            "--button=Allow Full (Audio + HID):3",
            "--button=Inspect in VM:0",
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode == 0:
                return "INSPECT_VM"
            elif result.returncode == 2:
                return "ALLOW_BASE_ONLY"
            elif result.returncode == 3:
                return "ALLOW_FULL"
            elif result.returncode == 4:
                return "ALLOW_LIMITED_HID"
            return "EJECT"
        except Exception as e:
            print(f"⚠️ Error in headset popup: {e}")
            return "EJECT"

    # --- Case 3: Mouse with additional Keyboard / Generic HID interface ---
    elif evaluation.case_type == CASE_MOUSE_WITH_KB_HID:
        message = (
            "<span foreground='#e67e22' size='large' weight='bold'>"
            "Mouse with Additional Keyboard/HID Interface Detected"
            "</span>\n\n"
            f"{header}\n"
            f"<b>Policy:</b> {reason_esc}\n\n"
            "You can inspect the device in the virtual machine for suspicious keystrokes "
            "(or immediately authorize only the pure mouse interface without keyboard capabilities)."
        )
        cmd = [
            "yad",
            "--question",
            "--title=SafeSpaceUSB - Mouse with Keyboard Interface",
            f"--text={message}",
            "--width=650",
            "--on-top",
            "--buttons-layout=center",
            "--button=Block and Eject:1",
        ]
        if evaluation.has_any_matching_base_interface:
            cmd.append("--button=Mouse Interface Only (Block Keyboard):2")
        cmd.append("--button=Inspect in VM:0")

        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode == 0:
                return "INSPECT_VM"
            elif result.returncode == 2 and evaluation.has_any_matching_base_interface:
                return "ALLOW_BASE_ONLY"
            return "EJECT"
        except Exception as e:
            print(f"⚠️ Error in mouse popup: {e}")
            return "EJECT"

    # --- Case 4: Keyboard (HID device) ---
    elif evaluation.case_type == CASE_KEYBOARD_HID:
        message = (
            "<b>HID Keyboard Detected</b>\n\n"
            f"{header}\n"
            "This device wants to load the HID driver for keyboard input.\n"
            "Would you like to inspect the device safely in the virtual machine first "
            "to observe any automatic BadUSB keystrokes?"
        )
        cmd = [
            "yad",
            "--question",
            "--title=SafeSpaceUSB - Keyboard / HID Inspection",
            f"--text={message}",
            "--width=640",
            "--on-top",
            "--buttons-layout=center",
            "--button=Block and Eject:1",
            "--button=Authorize Directly on Host:3",
            "--button=Inspect in VM:0",
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode == 0:
                return "INSPECT_VM"
            elif result.returncode == 3:
                return "ALLOW_FULL"
            return "EJECT"
        except Exception as e:
            print(f"⚠️ Error in keyboard popup: {e}")
            return "EJECT"

    # --- Case 5: Other / Custom Device (Allow ALL interfaces - High Risk warning) ---
    elif evaluation.case_type == CASE_OTHER_ALL_INTERFACES:
        message = (
            "<span foreground='#d9534f' size='large' weight='bold'>"
            "⚠️ HIGH RISK WARNING: Authorize ALL Requested Interfaces?"
            "</span>\n\n"
            f"{header}\n"
            f"<span foreground='#d9534f' weight='bold'>{reason_esc}</span>\n\n"
            "Only accept this device directly on the host if you fully trust its hardware and firmware.\n"
            "Otherwise, inspect it safely inside the isolated VM first or block and eject it.\n\n"
            "How would you like to proceed?"
        )
        cmd = [
            "yad",
            "--warning",
            "--title=SafeSpaceUSB - High Risk Confirmation (All Interfaces)",
            f"--text={message}",
            "--width=660",
            "--on-top",
            "--buttons-layout=center",
            "--button=Block and Eject:1",
            "--button=Accept All Interfaces on Host:3",
            "--button=Inspect in VM:0",
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode == 0:
                return "INSPECT_VM"
            elif result.returncode == 3:
                return "ALLOW_FULL"
            return "EJECT"
        except Exception as e:
            print(f"⚠️ Error in high-risk confirmation popup: {e}")
            return "EJECT"

    return "EJECT"


# ============================================================
#       4. LIVE HID VM INSPECTION CONTROL POPUP
# ============================================================

def show_hid_inspection_popup(device_info: dict, evaluation: Optional[PolicyEvaluation] = None):
    """
    Shows a control popup while the VM is actively inspecting the HID device.
    Keeps running until the user decides how to proceed after observing the VM window.

    When called with `evaluation` (SafeSpaceUSB workflow), returns one of:
        "ALLOW_FULL"      -> Authorize full category interfaces (including HID, e.g. Keyboard/Headset/Mouse/Other)
        "ALLOW_BASE_ONLY" -> Authorize ONLY non-HID base interfaces (e.g. Mass Storage on a USB stick)
        "EJECT"           -> Do not authorize, eject device

    When called without `evaluation` (legacy compatibility), returns bool (True = authorize, False = eject).
    """
    vid = _esc(device_info.get("vid", "Unknown"))
    pid = _esc(device_info.get("pid", "Unknown"))
    vendor_name = _esc(device_info.get("vendor_name", "Unknown"))
    product_name = _esc(device_info.get("product_name", "Unknown"))

    if evaluation is None:
        # Legacy boolean behavior
        message = (
            "<b>HID Device Inspection Active in Virtual Machine!</b>\n\n"
            f"<b>Device:</b> {vendor_name} - {product_name}\n"
            f"<b>VID / PID:</b> {vid}:{pid}\n\n"
            "You can observe all keystrokes from the device live in the VM window.\n"
            "All keystrokes are safely isolated inside the VM.\n\n"
            "What would you like to do?\n"
        )
        try:
            result = subprocess.run(
                [
                    "yad",
                    "--question",
                    "--title=SafeSpaceUSB - HID Live Inspection",
                    "--text=" + message,
                    "--width=540",
                    "--on-top",
                    "--buttons-layout=center",
                    "--button=Stop Analysis and Eject:1",
                    "--button=Authorize Device on Host:0",
                ],
                capture_output=True,
            )
            return result.returncode == 0
        except Exception as e:
            print(f"⚠️ Error showing HID inspection popup: {e}")
            return False

    cat_esc = _esc(evaluation.category)
    header = _format_device_header_markup(device_info, evaluation.all_interfaces)

    message = (
        "<b>HID Live Inspection Active in Virtual Machine!</b>\n\n"
        f"<b>Selected Category:</b> {cat_esc}\n"
        f"{header}\n"
        "All keystrokes from the device are intercepted and displayed live in the QEMU VM window.\n"
        "Inputs are completely isolated inside the VM and will not execute any commands.\n\n"
        "How would you like to proceed after inspection?"
    )

    cmd = [
        "yad",
        "--question",
        "--title=SafeSpaceUSB - HID Live Inspection in VM",
        f"--text={message}",
        "--width=640",
        "--on-top",
        "--buttons-layout=center",
        "--button=Stop Analysis and Eject:1",
    ]

    # Determine which authorization buttons make sense for the chosen category
    can_allow_base = evaluation.has_any_matching_base_interface
    # A USB Stick, Webcam, or Microphone should NEVER have its HID interface unlocked,
    # even after VM inspection; only its non-HID base interfaces may be unlocked.
    can_allow_full_with_hid = (
        len(evaluation.full_allowed_if_nums) > 0
        and evaluation.category not in (CAT_USB_STICK, usb_policy.CAT_WEBCAM, usb_policy.CAT_MICROPHONE)
    )

    if can_allow_base:
        cmd.append(f"--button=Allow {evaluation.category} Only (NO HID):2")

    can_allow_limited_hid = evaluation.has_hid and evaluation.category in (
        usb_policy.CAT_HEADSET,
        usb_policy.CAT_MICROPHONE,
        usb_policy.CAT_KEYBOARD,
        CAT_OTHER_ALL,
    )
    if can_allow_limited_hid:
        cmd.append("--button=Allow with Limited HID (Volume/Mute Only):4")

    if can_allow_full_with_hid:
        if evaluation.category == CAT_OTHER_ALL:
            cmd.append("--button=Allow All Interfaces on Host:0")
        else:
            cmd.append(f"--button=Allow as {evaluation.category} (incl. HID):0")

    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and can_allow_full_with_hid:
            print("[INFO] User approved full category interfaces (including HID) after VM inspection.")
            return "ALLOW_FULL"
        elif result.returncode == 2 and can_allow_base:
            print("[INFO] User approved base category interfaces ONLY (HID remains blocked).")
            return "ALLOW_BASE_ONLY"
        elif result.returncode == 4 and can_allow_limited_hid:
            print("[INFO] User approved device with Limited HID (Volume/Mute Only) after VM inspection.")
            return "ALLOW_LIMITED_HID"
        else:
            print("[INFO] User chose to eject device after VM inspection.")
            return "EJECT"
    except Exception as e:
        print(f"⚠️ Error showing HID inspection popup: {e}")
        return "EJECT"


def show_delete_vusb_popup(mount_path):
    """
    Shows a popup asking if the temporary vUSB image should be deleted.
    Returns True if user accepts deletion.
    """

    message = (
        f"USB-Stick has been scanned!\n"
        f"All files are secure and you can access them safely.\n\n"
        f"<b>Mount Path:</b> {mount_path}\n\n"
        f"Do you want to delete the temporary vUSB image now?\n"
    )

    try:
        result = subprocess.run(
            [
                "yad",
                "--question",
                "--title=USBeSafe - USB Device Scanned",
                "--text=" + message,
                "--width=400",
                "--on-top",
                "--button=Delete vUSB Image:0",
            ],
            capture_output=True,
        )

        if result.returncode == 0:
            print("✅ User accepted deletion of vUSB image")
            return True
        else:
            print("❌ User declined deletion of vUSB image")
            return False

    except Exception as e:
        print(f"⚠️  Error showing popup: {e}, auto-accepting deletion")
        return True


def show_scan_popup(device_info):
    """
    Legacy popup asking if the USB device should be scanned.
    """
    vid = device_info.get("vid", "Unknown")
    pid = device_info.get("pid", "Unknown")
    vendor_name = device_info.get("vendor_name", "Unknown")
    product_name = device_info.get("product_name", "Unknown")
    serial = device_info.get("serial", "N/A")

    message = (
        f"USB Device Detected!\n\n"
        f"<b>VID:</b> {vid}, {vendor_name}\n"
        f"<b>PID:</b> {pid}, {product_name}\n"
        f"<b>Serial:</b> {serial}\n\n"
        f"Do you want to scan this device in a secure environment?\n"
        f"USB storage devices must be scanned each time before they can be accessed.\n\n"
        f"If declined, the device will remain unauthorized and cannot be used."
    )

    try:
        result = subprocess.run(
            [
                "yad",
                "--question",
                "--title=SafeSpaceUSB - USB Device Detected",
                "--text=" + message,
                "--width=550",
                "--on-top",
                "--button=Scan Device:0",
                "--button=Don't Scan:1",
                "--timeout=" + str(POPUP_TIMEOUT),
                "--timeout-indicator=bottom",
            ],
            capture_output=True,
        )

        if result.returncode in (0, 70):
            print("✅ User accepted scan (or timeout - auto-accepted)")
            return True
        else:
            print("❌ User declined scan")
            return False

    except Exception as e:
        print(f"⚠️  Error showing popup: {e}, auto-accepting scan")
        return True


class StatusWindow:
    """
    Manages a status window that shows the current scan progress.
    """

    def __init__(self, device_info):
        self.device_info = device_info
        self.process = None
        self.current_step = ""

    def start(self):
        """Start the status window in a separate thread."""
        thread = threading.Thread(target=self._run_status_window, daemon=True)
        thread.start()
        time.sleep(0.5)

    def update(self, step_message):
        """Update the status message."""
        self.current_step = step_message
        print(f"📊 Status: {step_message}")

        if self.process and self.process.poll() is None:
            try:
                self.process.stdin.write(f"# {step_message}\n".encode())
                self.process.stdin.flush()
            except Exception as e:
                print(f"⚠️  Could not update status window: {e}")

    def close(self):
        """Close the status window."""
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except Exception:
                self.process.kill()

    def _run_status_window(self):
        """Run the status window (internal method)."""
        try:
            self.process = subprocess.Popen(
                [
                    "yad",
                    "--progress",
                    "--title=SafeSpaceUSB - Preparing VM Inspection",
                    "--width=500",
                    "--height=150",
                    "--no-buttons",
                    "--pulsate",
                    "--auto-close",
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            print(f"⚠️  Could not start yad status window: {e}")


class BadUsbCheckWindow:
    """
    Legacy Popup for Bad USB checks.
    """

    static_message = [
        "Your device reports, that it is able to send keyboard inputs.\n",
        "<b>Be careful: Should it be able to do this?</b>\n\n",
        "If yes, follow the displayed instructions in green or red.\n",
    ]

    def __init__(self, total_steps=6):
        self.total_steps = total_steps
        self.current_step = 0
        self.process = None
        self.canceled = False

    def start(self):
        self.current_step = 0
        self._show_window()

    def next(self):
        self.current_step += 1
        self._show_window()

    def close(self):
        self._kill_current_process()
        self.process = None

    def _kill_current_process(self):
        if self.process:
            if self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
            self.process = None

    def _show_window(self):
        self._kill_current_process()

        percent = int((self.current_step / self.total_steps) * 100)
        if percent > 100:
            percent = 100

        if self.current_step % 2 != 0:
            status_text = "<span foreground='green' size='xx-large' weight='bold'>PRESS ONE BUTTON</span>"
        else:
            status_text = "<span foreground='red' size='xx-large' weight='bold'>DO NOT PRESS ANY BUTTONS</span>"

        additional_line = ""
        show_15_s_hint = self.current_step == 1
        if show_15_s_hint:
            additional_line = "\n\nThis window will close after 15 seconds and the device will be blocked if no buttons are pressed!\n"

        header = f"<b>BadUSB Security Check</b>\nStep {self.current_step} of {self.total_steps}\n"
        full_text = f"{header}\n\n{''.join(self.static_message)}{additional_line}\n\n\n{status_text}"

        cmd = [
            "yad",
            "--progress",
            "--title=SafeSpaceUSB - Security Alert: Keyboard detected!",
            "--width=600",
            "--on-top",
            "--no-buttons",
            "--markup",
            "--text-align=center",
            f"--text={full_text}",
            f"--percentage={percent}",
            "--auto-close",
        ]

        try:
            self.process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            print(f"Error opening yad window: {e}")
