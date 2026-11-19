#!/usr/bin/env python3
"""
usb_policy.py
-------------
User-space USB descriptor parser and GoodUSB-style policy engine for SafeSpaceUSB.

Reads raw binary USB descriptors directly from sysfs (/sys/bus/usb/devices/<dev>/descriptors)
while the device is still unauthorized (authorized=0) and before any kernel interface driver
is loaded. Maps user expectations (selected device category) to allowed USB interfaces.
"""

from dataclasses import dataclass, field
from pathlib import Path
import struct
from typing import List, Optional, Tuple


# ============================================================
#                    DEVICE CATEGORIES
# ============================================================

CAT_USB_STICK = "USB-Stick"
CAT_KEYBOARD = "Tastatur"
CAT_MOUSE = "Maus"
CAT_HEADSET = "Headset"
CAT_MICROPHONE = "Mikrofon"
CAT_WEBCAM = "Webcam"

ALL_CATEGORIES = [
    CAT_USB_STICK,
    CAT_KEYBOARD,
    CAT_MOUSE,
    CAT_HEADSET,
    CAT_MICROPHONE,
    CAT_WEBCAM,
]

# Policy evaluation case types
CASE_CLEAN_DIRECT = "CLEAN_DIRECT"
CASE_DISCREPANCY_HID = "DISCREPANCY_HID"          # Fall A: Unexpected HID interface or missing category interface
CASE_HEADSET_WITH_HID = "HEADSET_WITH_HID"        # Headset with additional HID interface
CASE_MOUSE_WITH_KB_HID = "MOUSE_WITH_KB_HID"      # Mouse with additional Keyboard/Generic HID interface
CASE_KEYBOARD_HID = "KEYBOARD_HID"                # Keyboard (HID device)


# ============================================================
#                  USB INTERFACE DESCRIPTOR
# ============================================================

USB_DT_CONFIG = 0x02
USB_DT_INTERFACE = 0x04

USB_CLASS_AUDIO = 0x01
USB_CLASS_COMM = 0x02
USB_CLASS_HID = 0x03
USB_CLASS_PHYSICAL = 0x05
USB_CLASS_IMAGE = 0x06
USB_CLASS_PRINTER = 0x07
USB_CLASS_MASS_STORAGE = 0x08
USB_CLASS_HUB = 0x09
USB_CLASS_CDC_DATA = 0x0A
USB_CLASS_CSCID = 0x0B
USB_CLASS_VIDEO = 0x0E
USB_CLASS_WIRELESS = 0xE0
USB_CLASS_MISC = 0xEF
USB_CLASS_APP_SPEC = 0xFE
USB_CLASS_VENDOR_SPEC = 0xFF


@dataclass
class USBInterfaceInfo:
    """Represents a single USB interface parsed from raw descriptors or sysfs."""
    interface_number: int
    alternate_setting: int
    num_endpoints: int
    interface_class: int
    interface_subclass: int
    interface_protocol: int
    configuration_value: int = 1

    @property
    def code_str(self) -> str:
        """Returns hex triplet string e.g. '08:06:50' or '03:01:01'."""
        return f"{self.interface_class:02x}:{self.interface_subclass:02x}:{self.interface_protocol:02x}"

    @property
    def is_hid(self) -> bool:
        return self.interface_class == USB_CLASS_HID

    @property
    def is_pure_mouse_hid(self) -> bool:
        """True if this is an HID interface explicitly using the Mouse protocol (Protocol 0x02)."""
        return self.interface_class == USB_CLASS_HID and self.interface_protocol == 0x02

    @property
    def is_keyboard_or_generic_hid(self) -> bool:
        """
        True if this is an HID interface capable of keyboard/arbitrary key injection
        (Protocol 0x01 = Boot Keyboard, Protocol 0x00 = Generic HID / Consumer / BadUSB).
        """
        return self.interface_class == USB_CLASS_HID and self.interface_protocol != 0x02

    @property
    def human_name(self) -> str:
        """Returns a human-readable German description of the interface class/protocol."""
        cls = self.interface_class
        sub = self.interface_subclass
        prot = self.interface_protocol

        if cls == USB_CLASS_MASS_STORAGE:
            return "Mass Storage (USB-Speicher)"
        elif cls == USB_CLASS_HID:
            if prot == 0x01:
                return "HID - Tastatur (Keyboard)"
            elif prot == 0x02:
                return "HID - Maus (Mouse)"
            else:
                return "HID - Eingabegerät (Generisch / Tasten-fähig)"
        elif cls == USB_CLASS_AUDIO:
            if sub == 0x01:
                return "Audio - Steuerung (Audio Control)"
            elif sub == 0x02:
                return "Audio - Streaming (Ton Ein-/Ausgabe)"
            elif sub == 0x03:
                return "Audio - MIDI"
            return "Audio"
        elif cls == USB_CLASS_VIDEO:
            if sub == 0x01:
                return "Video - Steuerung (Video Control)"
            elif sub == 0x02:
                return "Video - Streaming (Webcam)"
            return "Video / Webcam"
        elif cls == USB_CLASS_COMM:
            return "Kommunikation / Netzwerk / Seriell (CDC Control)"
        elif cls == USB_CLASS_CDC_DATA:
            return "Kommunikations-Daten (CDC Data)"
        elif cls == USB_CLASS_HUB:
            return "USB-Hub"
        elif cls == USB_CLASS_PRINTER:
            return "Drucker"
        elif cls == USB_CLASS_IMAGE:
            return "Kamera / Bildgerät (PTP/MTP)"
        elif cls == USB_CLASS_CSCID:
            return "Smartcard / Security Token (CCID)"
        elif cls == USB_CLASS_WIRELESS:
            return "Funk / Bluetooth Controller"
        elif cls == USB_CLASS_VENDOR_SPEC:
            return "Herstellerspezifisch (Vendor Specific)"
        else:
            return f"USB-Klasse 0x{cls:02x}"


# ============================================================
#            USER-SPACE SYSFS DESCRIPTOR PARSER
# ============================================================

def parse_raw_descriptors_bytes(data: bytes) -> List[USBInterfaceInfo]:
    """
    Parses raw binary USB descriptors from /sys/bus/usb/devices/<dev>/descriptors.
    Extracts all unique interfaces (by bInterfaceNumber) of the primary configuration.
    Works while the device is still unauthorized (authorized = 0)!
    """
    interfaces_by_num = {}
    current_cfg_value = 1
    primary_cfg_value: Optional[int] = None

    i = 0
    total_len = len(data)

    while i + 2 <= total_len:
        b_length = data[i]
        b_descriptor_type = data[i + 1]

        if b_length <= 0 or i + b_length > total_len:
            break

        if b_descriptor_type == USB_DT_CONFIG and b_length >= 9:
            # Configuration descriptor: byte 5 is bConfigurationValue
            current_cfg_value = data[i + 5] or 1
            if primary_cfg_value is None:
                primary_cfg_value = current_cfg_value

        elif b_descriptor_type == USB_DT_INTERFACE and b_length >= 9:
            # Only collect interfaces for the primary configuration (usually Config 1)
            if primary_cfg_value is None or current_cfg_value == primary_cfg_value:
                (
                    _len,
                    _type,
                    if_num,
                    alt_setting,
                    num_ep,
                    if_cls,
                    if_sub,
                    if_prot,
                    _i_if,
                ) = struct.unpack_from("9B", data, i)

                info = USBInterfaceInfo(
                    interface_number=if_num,
                    alternate_setting=alt_setting,
                    num_endpoints=num_ep,
                    interface_class=if_cls,
                    interface_subclass=if_sub,
                    interface_protocol=if_prot,
                    configuration_value=current_cfg_value,
                )

                # Prefer bAlternateSetting == 0; only keep one entry per bInterfaceNumber
                if if_num not in interfaces_by_num or alt_setting == 0:
                    if if_num not in interfaces_by_num:
                        interfaces_by_num[if_num] = info
                    elif alt_setting == 0 and interfaces_by_num[if_num].alternate_setting != 0:
                        interfaces_by_num[if_num] = info

        i += b_length

    return [interfaces_by_num[k] for k in sorted(interfaces_by_num.keys())]


def parse_device_descriptors(device_sys_path: str) -> List[USBInterfaceInfo]:
    """
    Reads the requested USB interfaces of a device directly from sysfs without loading drivers.
    1. Primary method: Binary /sys/bus/usb/devices/<dev>/descriptors (available even when authorized=0).
    2. Fallback method: Child interface directories in sysfs if descriptors file is not readable.
    """
    sys_dir = Path(device_sys_path)
    desc_file = sys_dir / "descriptors"

    if desc_file.exists():
        try:
            raw_bytes = desc_file.read_bytes()
            parsed = parse_raw_descriptors_bytes(raw_bytes)
            if parsed:
                return parsed
        except Exception as e:
            print(f"[WARN] Could not parse raw descriptors from {desc_file}: {e}")

    # Fallback: check sysfs interface child directories if present
    interfaces = []
    dev_name = sys_dir.name
    for child in sorted(sys_dir.iterdir()):
        if child.is_dir() and child.name.startswith(f"{dev_name}:"):
            try:
                if_num = int((child / "bInterfaceNumber").read_text().strip(), 16)
                alt = int((child / "bAlternateSetting").read_text().strip(), 16)
                num_ep = int((child / "bNumEndpoints").read_text().strip(), 16)
                cls = int((child / "bInterfaceClass").read_text().strip(), 16)
                sub = int((child / "bInterfaceSubClass").read_text().strip(), 16)
                prot = int((child / "bInterfaceProtocol").read_text().strip(), 16)
                interfaces.append(
                    USBInterfaceInfo(
                        interface_number=if_num,
                        alternate_setting=alt,
                        num_endpoints=num_ep,
                        interface_class=cls,
                        interface_subclass=sub,
                        interface_protocol=prot,
                    )
                )
            except Exception:
                continue

    return interfaces


# ============================================================
#                   GOODUSB POLICY ENGINE
# ============================================================

@dataclass
class PolicyEvaluation:
    """Result of evaluating a device's claimed interfaces against the user's selected category."""
    category: str
    case_type: str
    all_interfaces: List[USBInterfaceInfo] = field(default_factory=list)
    # Interfaces allowed WITHOUT extra HID/Keyboard permissions
    base_allowed_if_nums: List[int] = field(default_factory=list)
    # Interfaces allowed IF the user also approves HID (e.g. for Keyboard, Headset, Mouse after VM check)
    full_allowed_if_nums: List[int] = field(default_factory=list)
    # Interfaces that do not match the category at all and must always be blocked
    blocked_if_nums: List[int] = field(default_factory=list)
    # Specific HID interfaces that triggered a warning or VM inspection prompt
    suspicious_hid_interfaces: List[USBInterfaceInfo] = field(default_factory=list)
    reason_message: str = ""

    @property
    def has_any_matching_base_interface(self) -> bool:
        return len(self.base_allowed_if_nums) > 0

    @property
    def has_hid(self) -> bool:
        return any(iface.is_hid for iface in self.all_interfaces)


def evaluate_policy(category: str, interfaces: List[USBInterfaceInfo]) -> PolicyEvaluation:
    """
    Evaluates the claimed USB interfaces against the user-selected device category
    according to SafeSpaceUSB / GoodUSB rules.
    """
    hid_ifaces = [i for i in interfaces if i.is_hid]

    # 1. USB-Stick (Mass Storage only, NEVER HID)
    if category == CAT_USB_STICK:
        storage_nums = [i.interface_number for i in interfaces if i.interface_class == USB_CLASS_MASS_STORAGE]
        blocked_nums = [i.interface_number for i in interfaces if i.interface_number not in storage_nums]

        if hid_ifaces or not storage_nums:
            if hid_ifaces and storage_nums:
                msg = (
                    "Achtung (Composite-Gerät / BadUSB-Verdacht): Du hast 'USB-Stick' ausgewählt, "
                    "aber das Gerät fordert zusätzlich zum Speicher-Interface auch ein HID-Interface "
                    "(Tastatur/Maus) an!"
                )
            elif hid_ifaces and not storage_nums:
                msg = (
                    "Akute BadUSB-Warnung: Du hast 'USB-Stick' ausgewählt, aber das Gerät besitzt "
                    "gar kein Speicher-Interface (0x08), sondern gibt sich als HID-Eingabegerät (0x03) aus!"
                )
            else:
                msg = (
                    "Das Gerät besitzt kein Mass-Storage-Interface (0x08), das zu einem USB-Stick passt."
                )

            return PolicyEvaluation(
                category=category,
                case_type=CASE_DISCREPANCY_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=storage_nums,
                # Even after VM inspection, a USB stick may NEVER load an HID driver on the host!
                full_allowed_if_nums=storage_nums,
                blocked_if_nums=blocked_nums,
                suspicious_hid_interfaces=hid_ifaces,
                reason_message=msg,
            )

        return PolicyEvaluation(
            category=category,
            case_type=CASE_CLEAN_DIRECT,
            all_interfaces=interfaces,
            base_allowed_if_nums=storage_nums,
            full_allowed_if_nums=storage_nums,
            blocked_if_nums=blocked_nums,
            suspicious_hid_interfaces=[],
            reason_message="Reines Mass-Storage-Gerät erkannt.",
        )

    # 2. Tastatur (HID allowed, non-HID blocked)
    elif category == CAT_KEYBOARD:
        hid_nums = [i.interface_number for i in interfaces if i.is_hid]
        blocked_nums = [i.interface_number for i in interfaces if not i.is_hid]

        if not hid_nums:
            return PolicyEvaluation(
                category=category,
                case_type=CASE_DISCREPANCY_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=[],
                full_allowed_if_nums=[],
                blocked_if_nums=blocked_nums,
                suspicious_hid_interfaces=[],
                reason_message="Du hast 'Tastatur' gewählt, aber das Gerät besitzt kein HID-Interface (0x03).",
            )

        return PolicyEvaluation(
            category=category,
            case_type=CASE_KEYBOARD_HID,
            all_interfaces=interfaces,
            base_allowed_if_nums=[],
            full_allowed_if_nums=hid_nums,
            blocked_if_nums=blocked_nums,
            suspicious_hid_interfaces=hid_ifaces,
            reason_message="Das Gerät möchte den HID-Treiber (Tastatur) laden.",
        )

    # 3. Maus (Boot-Mouse 03:xx:02 allowed; Keyboard/Generic HID only after VM inspection!)
    elif category == CAT_MOUSE:
        pure_mouse_nums = [i.interface_number for i in interfaces if i.is_pure_mouse_hid]
        kb_or_generic_hid = [i for i in interfaces if i.is_keyboard_or_generic_hid]
        all_hid_nums = [i.interface_number for i in interfaces if i.is_hid]
        blocked_non_hid = [i.interface_number for i in interfaces if not i.is_hid]

        if not all_hid_nums:
            return PolicyEvaluation(
                category=category,
                case_type=CASE_DISCREPANCY_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=[],
                full_allowed_if_nums=[],
                blocked_if_nums=blocked_non_hid,
                suspicious_hid_interfaces=[],
                reason_message="Du hast 'Maus' gewählt, aber das Gerät besitzt kein HID-Interface (0x03).",
            )

        if kb_or_generic_hid:
            msg = (
                "Die angeschlossene Maus fordert zusätzlich ein Keyboard-/Generisches HID-Interface an "
                "(z. B. für Seitentasten/Makros oder als BadUSB). Dieses Interface darf erst nach "
                "einer Überprüfung in der VM freigegeben werden."
            )
            return PolicyEvaluation(
                category=category,
                case_type=CASE_MOUSE_WITH_KB_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=pure_mouse_nums,
                full_allowed_if_nums=all_hid_nums,
                blocked_if_nums=[i.interface_number for i in interfaces if i.interface_number not in pure_mouse_nums],
                suspicious_hid_interfaces=kb_or_generic_hid,
                reason_message=msg,
            )

        return PolicyEvaluation(
            category=category,
            case_type=CASE_CLEAN_DIRECT,
            all_interfaces=interfaces,
            base_allowed_if_nums=pure_mouse_nums,
            full_allowed_if_nums=pure_mouse_nums,
            blocked_if_nums=blocked_non_hid,
            suspicious_hid_interfaces=[],
            reason_message="Reines Maus-Interface (03:01:02) erkannt.",
        )

    # 4. Headset (Audio 0x01; if HID 0x03 present -> ask user whether to inspect in VM or allow)
    elif category == CAT_HEADSET:
        audio_nums = [i.interface_number for i in interfaces if i.interface_class == USB_CLASS_AUDIO]
        hid_nums = [i.interface_number for i in interfaces if i.is_hid]
        blocked_nums = [i.interface_number for i in interfaces if i.interface_number not in audio_nums]

        if not audio_nums:
            return PolicyEvaluation(
                category=category,
                case_type=CASE_DISCREPANCY_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=[],
                full_allowed_if_nums=[],
                blocked_if_nums=[i.interface_number for i in interfaces],
                suspicious_hid_interfaces=hid_ifaces,
                reason_message="Du hast 'Headset' gewählt, aber das Gerät besitzt kein Audio-Interface (0x01)!",
            )

        if hid_ifaces:
            msg = (
                "Das Headset fordert neben Audio-Interfaces auch ein HID-Interface (z. B. für "
                "Lautstärketasten oder als potenzielles BadUSB) an. Möchtest du das Gerät wegen "
                "des HID-Interfaces in der VM überprüfen oder direkt freigeben?"
            )
            return PolicyEvaluation(
                category=category,
                case_type=CASE_HEADSET_WITH_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=audio_nums,
                full_allowed_if_nums=sorted(audio_nums + hid_nums),
                blocked_if_nums=blocked_nums,
                suspicious_hid_interfaces=hid_ifaces,
                reason_message=msg,
            )

        return PolicyEvaluation(
            category=category,
            case_type=CASE_CLEAN_DIRECT,
            all_interfaces=interfaces,
            base_allowed_if_nums=audio_nums,
            full_allowed_if_nums=audio_nums,
            blocked_if_nums=blocked_nums,
            suspicious_hid_interfaces=[],
            reason_message="Reines Audio-Headset ohne HID erkannt.",
        )

    # 5. Mikrofon (Audio 0x01; warn on HID 0x03)
    elif category == CAT_MICROPHONE:
        audio_nums = [i.interface_number for i in interfaces if i.interface_class == USB_CLASS_AUDIO]
        hid_nums = [i.interface_number for i in interfaces if i.is_hid]
        blocked_nums = [i.interface_number for i in interfaces if i.interface_number not in audio_nums]

        if hid_ifaces or not audio_nums:
            if hid_ifaces and audio_nums:
                msg = (
                    "Achtung: Du hast 'Mikrofon' gewählt, aber das Gerät fordert zusätzlich zum "
                    "Audio-Interface auch ein HID-Interface (0x03) an!"
                )
            elif hid_ifaces and not audio_nums:
                msg = (
                    "Akute BadUSB-Warnung: Du hast 'Mikrofon' gewählt, aber das Gerät besitzt "
                    "kein Audio-Interface (0x01), sondern fordert ein HID-Interface (0x03) an!"
                )
            else:
                msg = "Das Gerät besitzt kein Audio-Interface (0x01) für ein Mikrofon."

            return PolicyEvaluation(
                category=category,
                case_type=CASE_DISCREPANCY_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=audio_nums,
                full_allowed_if_nums=audio_nums,
                blocked_if_nums=blocked_nums,
                suspicious_hid_interfaces=hid_ifaces,
                reason_message=msg,
            )

        return PolicyEvaluation(
            category=category,
            case_type=CASE_CLEAN_DIRECT,
            all_interfaces=interfaces,
            base_allowed_if_nums=audio_nums,
            full_allowed_if_nums=audio_nums,
            blocked_if_nums=blocked_nums,
            suspicious_hid_interfaces=[],
            reason_message="Reines Audio-Mikrofon ohne HID erkannt.",
        )

    # 6. Webcam (Video 0x0e + optional Audio 0x01; warn on HID 0x03)
    elif category == CAT_WEBCAM:
        video_nums = [i.interface_number for i in interfaces if i.interface_class == USB_CLASS_VIDEO]
        cam_allowed_nums = [
            i.interface_number
            for i in interfaces
            if i.interface_class in (USB_CLASS_VIDEO, USB_CLASS_AUDIO)
        ]
        blocked_nums = [i.interface_number for i in interfaces if i.interface_number not in cam_allowed_nums]

        if hid_ifaces or not video_nums:
            if hid_ifaces and video_nums:
                msg = (
                    "Achtung: Du hast 'Webcam' gewählt, aber das Gerät fordert zusätzlich ein "
                    "HID-Interface (Tastatur/Maus) an!"
                )
            elif hid_ifaces and not video_nums:
                msg = (
                    "Akute BadUSB-Warnung: Du hast 'Webcam' gewählt, aber das Gerät besitzt "
                    "kein Video-Interface (0x0e), sondern fordert ein HID-Interface (0x03) an!"
                )
            else:
                msg = "Das Gerät besitzt kein Video-Interface (0x0e) für eine Webcam."

            return PolicyEvaluation(
                category=category,
                case_type=CASE_DISCREPANCY_HID,
                all_interfaces=interfaces,
                base_allowed_if_nums=cam_allowed_nums if video_nums else [],
                full_allowed_if_nums=cam_allowed_nums if video_nums else [],
                blocked_if_nums=blocked_nums if video_nums else [i.interface_number for i in interfaces],
                suspicious_hid_interfaces=hid_ifaces,
                reason_message=msg,
            )

        return PolicyEvaluation(
            category=category,
            case_type=CASE_CLEAN_DIRECT,
            all_interfaces=interfaces,
            base_allowed_if_nums=cam_allowed_nums,
            full_allowed_if_nums=cam_allowed_nums,
            blocked_if_nums=blocked_nums,
            suspicious_hid_interfaces=[],
            reason_message="Webcam ohne HID-Interfaces erkannt.",
        )

    # Unknown category fallback
    return PolicyEvaluation(
        category=category,
        case_type=CASE_DISCREPANCY_HID,
        all_interfaces=interfaces,
        base_allowed_if_nums=[],
        full_allowed_if_nums=[],
        blocked_if_nums=[i.interface_number for i in interfaces],
        suspicious_hid_interfaces=hid_ifaces,
        reason_message=f"Unbekannte Gerätekategorie: {category}",
    )


def format_interfaces_for_display(interfaces: List[USBInterfaceInfo]) -> str:
    """Formats a list of USBInterfaceInfo objects for console or YAD markup display."""
    if not interfaces:
        return "Keine Interfaces erkannt"
    lines = []
    for iface in interfaces:
        lines.append(f"Interface #{iface.interface_number} [{iface.code_str}]: {iface.human_name}")
    return "\n".join(lines)
