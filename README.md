# USBeSafe
> **A VM-based USB Security System for Linux**

*Most of this README was automatically generated using Claude Sonnet 4.5 and was manually reviewed for correctness by the Project Team*

**Authors:** Rode L., Schreyer C., Kats R., Everke T., Debebe A., Ilitz P.

---

## 🔒 Overview

USBeSafe is a security tool that protects Linux systems from malicious USB devices by intercepting USB connections and analyzing them in an isolated virtual machine environment. It provides protection against:

- **Malware on USB storage devices** - Files are scanned for viruses before being made accessible to the host
- **Bad USB attacks** - Unauthorized HID devices (keyboards, mice) are detected and blocked
- **Data exfiltration** - All USB interactions are isolated in a VM before reaching your system

### How It Works

1. **Automatic Interception**: When you plug in a USB device, USBeSafe's daemon (`usbesafed`) intercepts it before the host system can interact with it
2. **VM Isolation**: The device is passed to a fresh, isolated virtual machine for analysis
3. **Malware Scanning**: All files on storage devices are scanned for malicious content
4. **Bad USB Detection**: The system identifies and blocks devices that attempt to pose as unauthorized input devices (keyboards, mice)
5. **Safe Access**: Only if all content are marked safe, the files are made available to the host via a virtual USB device

---

## 🏗️ Architecture

USBeSafe consists of three main components:

### 1. Host Components

- **`usbesafed`** - Main daemon running on the host system
  - Intercepts USB devices on insertion
  - Manages USB authorization and device enumeration
  - Creates and manages VMs for device analysis
  - Handles virtual USB device creation
  
- **`usbesafe-cli`** - Command-line interface
  - Start/stop the daemon
  - View device status and scan results
  - Configure system behavior
  
- **`usbesafe-gui`** - Graphical user interface (_not yet implemented_)
  - User-friendly controls for the system
  - Visual feedback on device status

### 2. Guest Components (VM)

- **`usbesafed-vm`** - Guest daemon running inside the VM
  - Receives USB devices from host
  - Coordinates scanning operations
  - Communicates scan results back to host
  
- **`scanner.py`** - Virus scanning engine
  - Performs malware detection on files
  - Returns detailed scan reports
  
- **`bad_usb_check.py`** - Bad USB detection
  - Identifies unauthorized HID devices
  - Prevents keyboard/mouse emulation attacks

### 3. Shared Components

- **Configuration files** - Device whitelists, USB IDs

---

## 📋 Requirements

- **Operating System**: Linux
- **Virtualization**: QEMU/(KVM) support
- **Python**: 3.8 or higher
- **Privileges**: Root access (for USB device management and VM creation)

---

## 🚀 Quick Start

### Installation

1. **Clone the repository**:
   ```bash
   git clone <repository-url>
   ```

2. **Install packages**
  ```bash
  sudo apt-get update
  sudo apt-get install -y qemu-system-x86 qemu-utils libvirt-clients qemu-kvm wget curl yad xterm
  ```

3. **Install the CLI** (optional):
   ```bash
   cd components/host/usbesafe-cli
   uv venv
   uv pip install -e .
   ```

### Basic Usage

1. **Start USBeSafe**:
   ```bash
   usbesafe start
   ```

2. **Plug in a USB device** - USBeSafe will automatically:
   - Show a notification
   - Launch a VM
   - Scan the device
   - Provide safe access if clean, or block if malicious

---

## 📖 Documentation

Detailed documentation is available in the `docs/` directory:

- [Requirements Specification](docs/Requirements_Specification.md) - Complete system requirements and workflow _deprecated_
- [Setup Guides](components/host/safespaceusbd/SETUP.md) - Detailed setup instructions
- [Bad USB Protection](docs/findings/badusb/Bad_usb_protection.md) - Technical details on Bad USB detection
- [Seminar Paper](docs/USBeSafe.pdf): Detailed Documentation as a seminar paper

---

## 🔧 Configuration

Configuration files are located in `files/`:

- **`usbesafe.conf`** - Main configuration file (no longer in use)
- **`whitelist.txt`** - Authorized device IDs
- **`usb.ids`** - USB device database

Example configuration options:
- Enable/disable Bad USB protection
- Set default authorization mode
- Configure scanning sensitivity
- Customize notification behavior

---

## 📁 Directory Structure

```
securepass/
├── components/
│   ├── host/                    # Host-side components
│   │   ├── usbesafed/          # Main host daemon
│   │   ├── usbesafe-cli/       # Command-line interface
│   │   └── usbesafe-gui/       # Graphical user interface
│   ├── guest/                   # VM-side components
│   │   ├── badusb/             # BadUSB scanner
│   │   ├── usbesafed-vm/       # Guest daemon
│   │   ├── scanner/            # Malware scanner
│   │   └── init-script/        # VM initialization
│   └── shared/                  # Shared schemas and protocols
├── docs/                        # Documentation
│   ├── Requirements_Specification.md
│   ├── Journal.md
│   └── findings/               # Research and technical findings
├── files/                      # Configuration files
│   ├── usbesafe.conf           # (no longer in use)
│   ├── whitelist.txt
│   └── usb.ids
└── images/                      # VM base images
    └── alpine-base.qcow2
```

---

## 🛠️ Development

### Project Structure

- **Host daemon**: [components/host/usbesafed/src/](components/host/safespaceusbd/src/)
- **Guest daemon**: [components/guest/usbesafed-vm/src/](components/guest/usbesafed-vm/src/)
- **Scanner**: [components/guest/scanner/](components/guest/scanner/)

### Building the VM Image

The base VM image can be created using:
```bash
cd components/host/safespaceusbd/src
python create_base_image.py
```

To customize the base image:
```bash
python edit_base_image.py
```

---

## 🔐 Security Considerations

- USBeSafe adds a security layer but should be part of a defense-in-depth strategy
- The VM isolation protects against most attacks, but sophisticated exploits targeting the hypervisor could bypass protection
- Keep your system and QEMU/KVM updated to ensure VM isolation integrity
- Regularly update virus signatures and scanner definitions

---

## ⚠️ Disclaimer

This software is provided as-is for educational and research purposes. While USBeSafe provides protection against common USB-based threats, no security solution is 100% effective. Always exercise caution when connecting unknown USB devices to your system.
