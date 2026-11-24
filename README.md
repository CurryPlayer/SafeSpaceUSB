# SafeSpaceUSB
> **A 100% Linux User-Space BadUSB Defense & VM HID Inspection System**

**SafeSpaceUSB** combines the **GoodUSB** principle (enforcing USB interface permissions based on user expectations) with isolated **QEMU/KVM live HID inspection** from **USBeSafe** — implemented purely in Python in **Linux User Space** without requiring any custom kernel patches.

---

## 🔒 Overview

BadUSB attacks abuse the trust-by-default nature of the USB protocol by embedding malicious firmware in USB devices (e.g., a USB flash drive that secretly registers an additional HID keyboard interface to inject keystrokes).

While **GoodUSB (2015)** required Linux kernel modifications to mediate USB enumeration, **SafeSpaceUSB** leverages modern Linux `sysfs` mechanisms to achieve interface-level access control completely in user space:

- **Zero-Trust USB Interception** — Disables `authorized_default` (`0`) on all USB root hubs and sets `/sys/bus/usb/drivers_autoprobe` to `0` so newly connected USB devices cannot load any drivers automatically.
- **Pre-Driver Descriptor Parsing** — Reads raw binary USB descriptors directly from `/sys/bus/usb/devices/<dev>/descriptors` while the device is still unauthorized (`authorized = 0`), revealing every requested USB interface (`Mass Storage`, `HID`, `Audio`, `Video`, etc.) before any kernel driver is loaded.
- **User-Expectation Policy Engine (GoodUSB Principle)** — Prompts the user to classify the connected device (`USB Stick`, `Keyboard`, `Mouse`, `Headset`, `Microphone`, `Webcam`) and compares the expected interfaces against the device's claimed interfaces.
- **Selective Per-Interface Enforcement (Composite Devices)** — Locks disallowed interfaces (such as a covert HID interface on a USB flash drive) at the kernel level via `<interface>/authorized = 0` and selectively triggers `/sys/bus/usb/drivers_probe` **only** for the permitted interfaces (e.g., `usb-storage` only).
- **Isolated VM Live HID Inspection** — Passes suspicious or HID-capable devices into a disposable Alpine Linux QEMU/KVM VM (no network, ephemeral overlay) via QMP hotplug after a VirtIO boot handshake. Inside the VM, `evdev.grab()` blocks shell execution and displays all keystrokes live on the VM console.
- **Policy-Based Device Recognition & Spoofing Detection** — Remembers approved device categories and allowed interface numbers in `files/whitelist_policies.json`, asks for brief user confirmation on reconnect, and raises a spoofing warning if a known device suddenly requests different/new interfaces.
- **Automatic System Restoration** — Signal handlers (`SIGINT`, `SIGTERM`, `SIGHUP`) and `atexit` hooks guarantee that `authorized_default`, `interface_authorized_default`, and `drivers_autoprobe` are restored to `1` upon exit.

---

## 🏗️ Architecture

SafeSpaceUSB consists of host-side user-space components and an isolated guest VM environment:

### 1. Host Components (`components/host/safespaceusbd/src/`)

- **`host_daemon.py`** — Main host daemon
  - Disables `authorized_default` and `drivers_autoprobe` on startup and restores them cleanly on exit
  - Listens for USB `add` events via `pyudev`
  - Enforces per-interface authorization (`authorize_selected_interfaces`)
  - Manages the disposable Alpine QEMU/KVM VM, VirtIO handshake (`VM_READY` → QMP `usb-host` hotplug), and cleanup
- **`usb_policy.py`** — User-space descriptor parser & GoodUSB policy engine
  - Parses `/sys/bus/usb/devices/<dev>/descriptors` while `authorized = 0`
  - Evaluates device interfaces against the 6 supported categories (`USB Stick`, `Keyboard`, `Mouse`, `Headset`, `Microphone`, `Webcam`)
- **`popup.py`** — English YAD GUI dialogs
  - Device category selection dialog (showing metadata and all claimed interfaces)
  - BadUSB discrepancy warnings, Headset/Mouse/Keyboard HID action dialogs, and VM live inspection controls
  - Known-device confirmation and interface-anomaly/spoofing warning dialogs
- **`manage_usb_ids.py`** — `usb.ids` lookup & policy database manager
  - Resolves human-readable vendor/product names via `files/usb.ids`
  - Manages device hashes and saved interface policies in `files/whitelist_policies.json` (and `files/whitelist.txt`)
- **`create_base_image.py` / `edit_base_image.py`** — Helpers to create and customize the Alpine Linux base VM image

### 2. Guest Components (`components/guest/usbesafed-vm/src/`)

- **`orchestrator.py`** — Guest daemon started via OpenRC
  - Disables TTY echo on `tty1`/`console`
  - Sends `VM_READY` over VirtIO serial (`com.securepass.comm`) so the host safely hotplugs the USB device via QMP
  - Detects bound HID drivers and starts the live HID inspector
- **`badusb/bad_usb_check.py`** — Safe HID Live Inspector
  - Detects all `EV_KEY`-capable input devices matching the passed `VID:PID` and reports whether full keyboard capabilities (`A-Z`, `ENTER`, modifiers) or only media/mouse buttons are present
  - Exclusively grabs input devices with `evdev.grab()` and prints all keystrokes and key combinations (`CTRL+ALT+T`, `WIN+R`, etc.) live on the VM console
- **`host_communication.py`** — VirtIO serial communication helper

---

## 📋 Requirements

- **Operating System**: Linux (tested on Fedora and Debian/Ubuntu, Kernel 4.4+ for per-interface `authorized` support)
- **Virtualization**: QEMU / KVM support (`/dev/kvm`)
- **Python**: 3.9 or higher
- **Privileges**: Root / `sudo` access (for USB `sysfs` management and QEMU hardware passthrough)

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

Using `virt-customize`, the guest scripts and OpenRC services are injected directly into the offline image. The interactive shell on `tty1` is permanently disabled to ensure no commands can ever be executed:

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

## 🎮 Usage & Workflow

### 1. Start the Daemon

If you are running on Wayland (default on Fedora Workstation / GNOME), grant root permission to access the display server:
```bash
xhost +si:localuser:root
```

Start the daemon with elevated privileges:
```bash
sudo -E DISPLAY=$DISPLAY XAUTHORITY=$XAUTHORITY .venv/bin/python components/host/safespaceusbd/src/host_daemon.py
```

### 2. Plug in a USB Device

1. **Interception & Descriptor Inspection**: `host_daemon.py` intercepts the device while `authorized = 0` and `drivers_autoprobe = 0` and parses all requested USB interfaces from `/sys/bus/usb/devices/<dev>/descriptors`.
2. **Device Selection (New Device)**: A dialog displays the device metadata and requested interfaces (highlighting HID interfaces) and asks you to select what you plugged in:
   - **USB Stick**: Allows only Mass Storage (`0x08`). If an HID interface (`0x03`) is also present, a BadUSB warning appears allowing you to **Inspect in VM**, **Allow as USB Stick Only (No HID)** (binds `usb-storage` on host while keeping HID locked at `authorized = 0`), or **Block and Eject**.
   - **Keyboard**: Offers to **Inspect in VM** first or **Authorize Directly on Host**.
   - **Mouse**: Pure Boot-Mouse (`03:01:02`) is allowed directly; if an additional Keyboard/Generic HID interface is present, it can only be enabled **after VM inspection** (or you can immediately allow the pure mouse interface only).
   - **Headset**: Pure Audio (`0x01`) is allowed directly; if an HID interface (`0x03`) is present, you can choose between **Inspect in VM**, **Allow Directly (Audio + HID)**, **Audio Only (Block HID)**, or **Block and Eject**.
   - **Microphone / Webcam**: Allows Audio (`0x01`) / Video (`0x0e`) and warns on unexpected HID interfaces.
3. **VM Live HID Inspection**: When inspecting in the VM, QEMU launches with a GTK window, waits for `VM_READY`, hotplugs the USB device via QMP, and displays all keystrokes safely in real time via `evdev.grab()`. A host control popup lets you decide whether to eject or selectively authorize the device afterwards.
4. **Known Devices**: On subsequent connections, a brief GoodUSB confirmation popup asks you to confirm the device before binding only its saved allowed interfaces. If the device suddenly claims different interfaces, a spoofing warning is raised.
5. **Graceful Exit**: Pressing `Ctrl+C` (or sending `SIGTERM`) automatically stops any running VM, removes the temporary overlay, and restores `drivers_autoprobe = 1`, `authorized_default = 1`, and `interface_authorized_default = 1`.

---

## 📖 Documentation & References

- [USBeSafe Seminar Paper](docs/USBeSafe.pdf) — Original seminar paper on VM-based USB isolation
- [BadUSB Protection Findings](docs/findings/badusb/Bad_usb_protection.md) — Technical notes on `authorized_default`, `drivers_autoprobe`, and `bConfigurationValue`
- [USB Device Class Findings](docs/findings/badusb/Identify-USB-Device-Type.md) — Interface descriptor logs of real keyboards, mice, headsets, flash drives, and Pi Pico BadUSB

---

## 🔧 Configuration & Data Files

Located in `files/`:

- **`whitelist_policies.json`** — Structured GoodUSB device policy database (stores device hash, category, claimed interfaces, and allowed interface numbers)
- **`whitelist.txt`** — Legacy hash whitelist (kept synchronized)
- **`usb.ids`** — Local USB vendor/product ID database (auto-updated every 7 days)

---

## 📁 Directory Structure

```
SafeSpaceUSB/
├── components/
│   ├── host/
│   │   └── safespaceusbd/src/
│   │       ├── host_daemon.py          # Main user-space daemon & selective interface enforcer
│   │       ├── usb_policy.py           # Raw sysfs descriptor parser & GoodUSB policy engine
│   │       ├── popup.py                # English YAD GUI dialogs
│   │       ├── manage_usb_ids.py       # usb.ids lookup & policy database
│   │       ├── qmp_client.py           # QMP client for dynamic USB hotplug into VM
│   │       ├── create_base_image.py    # Alpine Linux base VM installer
│   │       └── edit_base_image.py      # Interactive base VM editor
│   └── guest/
│       ├── usbesafed-vm/src/
│       │   ├── orchestrator.py         # Guest OpenRC daemon & VirtIO handshake
│       │   ├── host_communication.py   # VirtIO serial helper
│       │   └── badusb/bad_usb_check.py # Safe evdev.grab() HID live inspector
│       └── init-script/                # VM provisioning script
├── docs/                               # Papers & technical findings
├── files/                              # usb.ids, whitelist_policies.json, whitelist.txt
└── images/                             # alpine-base.qcow2 & temporary overlay.qcow2
```

---

## 🤖 AI Assistance Disclosure

This project was developed with the assistance of artificial intelligence tools to support research, design exploration, debugging, and documentation drafting. The following AI models were consulted during the development process:

- **Gemini 3.8 Flash**
- **4 Neon**
- **4 Argon**

> [!NOTE]
> AI technologies were used strictly in an assistive and supportive capacity. The project's overall architecture, security model, implementation logic, testing, and final review were directed, authored, and verified by human contributors. The project was not autonomously or fully generated by AI.

---

## ⚠️ Disclaimer

This software is provided as-is for educational and research purposes. While SafeSpaceUSB provides strong user-space protection against common BadUSB attacks by enforcing least-privilege USB interface binding and VM isolation, no security solution is 100% effective. Always exercise caution when connecting unknown USB devices to your system.
