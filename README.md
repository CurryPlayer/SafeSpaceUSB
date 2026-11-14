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

- **Operating System**: Linux (tested on Fedora 45 and Debian/Ubuntu)
- **Virtualization**: QEMU / KVM support (`/dev/kvm`)
- **Python**: 3.9 or higher
- **Privileges**: Root / sudo access (for USB sysfs management and QEMU hardware passthrough)

---

## 🚀 Quick Start & Installation

### 1. Install System Dependencies

#### On Fedora:
```bash
sudo dnf install -y qemu-system-x86-core qemu-img qemu-kvm libvirt-client yad guestfs-tools
```

#### On Debian / Ubuntu:
```bash
sudo apt-get update
sudo apt-get install -y qemu-system-x86 qemu-utils libvirt-clients qemu-kvm wget curl yad guestfs-tools
```

### 2. Python Virtual Environment (Host)

Create and activate a Python virtual environment on the host and install the required dependencies:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install pyudev requests
```

---

## 🏗️ Step-by-Step: Setting up the Alpine VM Image

The base VM image (`images/alpine-base.qcow2`) needs to be set up once:

### Step 1: Download Alpine ISO & Install Base Image

Run the setup script. It automatically downloads the official Alpine Linux standard ISO, creates the 4 GB virtual disk, and launches the QEMU installer window:

```bash
python3 components/host/safespaceusbd/src/create_base_image.py
```

In the opened QEMU installation window:
1. Login: Type `root` (no password, press Enter).
2. Start installer: Run `setup-alpine`
3. Answer the wizard prompts:
   - **Keyboard layout**: `de` -> `de` (or your preferred layout)
   - **Hostname**: Press Enter (`alpine`)
   - **Network**: Press Enter 3× (`eth0`, `dhcp`, no manual configuration)
   - **Root password**: Set a simple password (e.g. `root`)
   - **Timezone**: `Europe/Berlin` (or your local timezone)
   - **Proxy**: Press Enter (`none`)
   - **Mirror**: Press Enter (`1` for auto-detect)
   - **Setup user**: `no` (root only)
   - **SSH server**: `none` (not needed)
   - **Disk to use**: `sda`
   - **How to use it**: `sys`
   - **Erase disk confirmation**: `y`
4. As soon as `Installation is complete` appears, power off the VM:
   ```bash
   poweroff
   ```

### Step 2: Provision Guest Scripts & Dependencies into the Image

Using `virt-customize`, the guest scripts and OpenRC services are injected directly into the offline image. The interactive shell on `tty1` is permanently disabled to ensure no commands can ever be executed, and required Python input drivers are installed without ClamAV:

```bash
export LIBGUESTFS_BACKEND=direct

# Remove old overlay if present
rm -f images/overlay.qcow2

virt-customize -a images/alpine-base.qcow2 \
  --network \
  --run-command "sed -i 's|^tty1::respawn:.*|# tty1 shell disabled|' /etc/inittab" \
  --mkdir /usr/local/sbin \
  --upload components/guest/init-script/install.sh:/usr/local/sbin/securepass-init.sh \
  --chmod 0755:/usr/local/sbin/securepass-init.sh \
  --run-command '/usr/local/sbin/securepass-init.sh' \
  --mkdir /opt/scanner/badusb \
  --upload components/guest/usbesafed-vm/src/orchestrator.py:/opt/scanner/orchestrator.py \
  --upload components/guest/usbesafed-vm/src/badusb/bad_usb_check.py:/opt/scanner/badusb/bad_usb_check.py \
  --upload components/guest/usbesafed-vm/src/host_communication.py:/opt/scanner/host_communication.py \
  --upload components/guest/usbesafed-vm/src/orchestrator-vm:/etc/init.d/orchestrator-vm \
  --chmod 0755:/etc/init.d/orchestrator-vm \
  --chmod 0755:/opt/scanner/orchestrator.py \
  --run-command 'rc-update add udev sysinit' \
  --run-command 'rc-update add udev-trigger sysinit' \
  --run-command 'rc-update add orchestrator-vm default'
```

### Updating Guest Scripts in an Existing Image

Whenever you make changes to guest scripts and want to update the existing VM base image without re-installing:

```bash
export LIBGUESTFS_BACKEND=direct
rm -f images/overlay.qcow2

virt-customize -a images/alpine-base.qcow2 \
  --upload components/guest/usbesafed-vm/src/badusb/bad_usb_check.py:/opt/scanner/badusb/bad_usb_check.py \
  --upload components/guest/usbesafed-vm/src/host_communication.py:/opt/scanner/host_communication.py \
  --upload components/guest/usbesafed-vm/src/orchestrator.py:/opt/scanner/orchestrator.py
```

---

## 🎮 Usage & HID Inspection

### 1. Start the Daemon

If you are running on Wayland (default on Fedora Workstation / GNOME), grant root permission to access the display server:
```bash
xhost +si:localuser:root
```

Start the daemon with elevated privileges:
```bash
sudo -E DISPLAY=$DISPLAY XAUTHORITY=$XAUTHORITY .venv/bin/python components/host/safespaceusbd/src/host_daemon.py
```

### 2. Plug in a USB Device & Inspect

1. As soon as a USB device is plugged in, `host_daemon.py` automatically blocks host driver loading (`drivers_autoprobe = 0`) and sets `authorized_default = 0`.
2. A dialog prompt appears: **"Scan Device?"**.
3. When selecting **"Scan Device"**:
   - The VM starts with a native QEMU GTK window.
   - The USB device is forwarded into the VM via hardware passthrough.
   - **Safe HID Inspector:** The VM grabs the input device exclusively using `evdev.grab()`. Keystrokes (including key combinations like `CTRL+ALT+T`, `WIN+R`, strings, etc.) are **not** executed by the VM shell; instead, they are decoded and displayed in real time on the VM console screen.
   - A control popup on the host allows you to decide:
     - **"Stop Analysis & Eject"**: Shuts down the VM and safely disconnects/ejects the USB device.
     - **"Authorize Device on Host"**: Shuts down the VM, whitelists the device, and safely loads drivers on the host.
4. When stopping (`Ctrl+C` or termination), a signal handler automatically restores the host kernel's default USB configuration.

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

- **Host daemon**: [components/host/safespaceusbd/src/](components/host/safespaceusbd/src/)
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
