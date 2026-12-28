# SafeSpaceUSB
> **A 100% Linux User-Space BadUSB Defense & VM HID Inspection System**

**SafeSpaceUSB** combines the **GoodUSB** principle (enforcing USB interface permissions based on user expectations and restricting HID capabilities) with isolated **QEMU/KVM live HID inspection** from **USBeSafe** — implemented purely in Python in **Linux User Space** without requiring any custom kernel patches.

![SafeSpaceUSB Device Selection Prompt](docs/pictures/SafeSpaceUSBSelectionPrompt.png)
(All claimed USB interfaces are parsed directly from raw `sysfs` descriptors while `authorized = 0` and before any kernel driver is loaded)
---

## Overview

BadUSB attacks abuse the trust-by-default nature of the USB protocol by embedding malicious firmware in USB devices (e.g., a USB flash drive, USB-headset or any other USB capable device that secretly registers an HID keyboard interface to inject malicious keystrokes).

While **GoodUSB (2015)** required Linux kernel modifications (`khubd` patches, custom netlink socket, and a kernel-space Limited HID driver) to mediate USB enumeration, **SafeSpaceUSB** leverages modern Linux `sysfs`, `evdev`, and `uinput` mechanisms to achieve complete interface- and keystroke-level access control in user space:

- **Zero-Trust USB Interception** — Disables `authorized_default` (`0`) on all USB root hubs and sets `/sys/bus/usb/drivers_autoprobe` to `0` so newly connected USB devices cannot load any drivers automatically.
- **Pre-Driver Descriptor Parsing** — Reads raw binary USB descriptors directly from `/sys/bus/usb/devices/<dev>/descriptors` while the device is still unauthorized (`authorized = 0`), revealing every requested USB interface (`Mass Storage`, `HID`, `Audio`, `Video`, etc.) before any kernel driver is loaded.
- **User-Expectation Policy Engine (GoodUSB Principle)** — Prompts the user to classify the connected device (`USB Stick`, `Keyboard`, `Mouse`, `Headset`, `Microphone`, `Webcam`, or `Other Device (Allow All Interfaces)`) and compares the expected interfaces against the device's claimed interfaces.
- **Selective Per-Interface Enforcement (Composite Devices)** — Locks disallowed interfaces (such as a covert HID interface on a USB flash drive) at the kernel level via `<interface>/authorized = 0` and selectively triggers `/sys/bus/usb/drivers_probe` **only** for the permitted interfaces (e.g., `usb-storage` only).
- **User-Space Limited HID Filter** — For devices such as USB headsets or microphones that legitimately use an HID interface for volume/mute controls, SafeSpaceUSB exclusively grabs `/dev/input/eventX` (`EVIOCGRAB`) in user space and creates a restricted `/dev/uinput` proxy that forwards **only** `KEY_VOLUMEUP`, `KEY_VOLUMEDOWN`, `KEY_MUTE`, and `KEY_MICMUTE`. All other keys and shortcuts (`A-Z`, `ENTER`, `CTRL+ALT+T`, `WIN+R`, etc.) are blocked in user space and logged to `files/limited_hid_blocked.log`.
- **Isolated VM Live HID Inspection** — Passes suspicious or HID-capable devices into a disposable Alpine Linux QEMU/KVM VM (no network, ephemeral overlay) via QMP hotplug only **after** a VirtIO boot handshake (`VM_READY`), keeping the device at `authorized = 0` during VM boot so BadUSB payload timers cannot expire early. Inside the VM, `evdev.grab()` blocks shell execution and displays all keystrokes live on the VM console.
- **Optional USB-C DisplayPort Video Output Protection** — Because USB-C DisplayPort Alternate Mode (`SVID 0xff01`) and USB4/Thunderbolt DP tunneling bypass `/sys/bus/usb/` authorization (see *BADUSB-C*), SafeSpaceUSB includes an **optional** cross-layer module (`usbc_display_guard.py`, **disabled/commented out by default** in `host_daemon.py`) that forces unoccupied external DisplayPort DRM connectors (`/sys/class/drm/card*-DP-*/status`) to `off` (`DRM_FORCE_OFF`), monitors `drm`/`typec` `udev` events (including dynamically spawned DP MST hubs and newly unplugged external DP ports), and attempts best-effort Type-C altmode deactivation (`active = 0`). Built-in safety guards ensure internal laptop panels (`eDP-*`, `LVDS-*`, `DSI-*`), dedicated physical HDMI ports (`HDMI-A-*`), and displays **already connected before daemon startup** are never disrupted.
- **Policy-Based Device Recognition & Spoofing Detection** — Remembers approved device categories, allowed interface numbers, and Limited HID settings in `files/whitelist_policies.json`, asks for brief user confirmation on reconnect, and raises a spoofing warning if a known device suddenly requests different/new interfaces.
- **Automatic System Restoration** — Signal handlers (`SIGINT`, `SIGTERM`, `SIGHUP`) and `atexit` hooks guarantee that `authorized_default`, `interface_authorized_default`, and `drivers_autoprobe` are restored to `1`, all Limited HID grabs are released, and all blocked DRM DisplayPort connectors are restored to `detect` (with any deactivated Type-C altmodes reset to `1`) upon exit.

---

## Architecture

SafeSpaceUSB consists of host-side user-space components and an isolated guest VM environment:

### 1. Host Components (`components/host/safespaceusbd/src/`)

- **`host_daemon.py`** — Main host daemon
  - Disables `authorized_default`, `drivers_autoprobe`, and unoccupied external USB-C/DisplayPort video outputs on startup and restores them cleanly on exit
  - Listens for USB `add` events via `pyudev`
  - Enforces per-interface authorization (`authorize_selected_interfaces`) and activates the Limited HID filter when selected
  - Manages the disposable Alpine QEMU/KVM VM, VirtIO handshake (`VM_READY` → `safe_authorize_device` + QMP `usb-host` hotplug), and cleanup
- **`usbc_display_guard.py`** — **Optional** user-space USB-C DisplayPort video output blocker (**commented out by default** in `host_daemon.py`; uncomment the startup and cleanup calls in `host_daemon.py` to activate)
  - **Primary Layer (Linux DRM):** Forces currently disconnected external DisplayPort connectors (`/sys/class/drm/card*-DP-*/status`) to `off` (`DRM_FORCE_OFF`), blocking video transmission to newly attached USB-C displays and USB-C-to-HDMI docks (which use DisplayPort Alt Mode)
  - **Secondary Layer (Best-Effort Type-C):** Monitors `/sys/class/typec/` for newly connected DisplayPort Alternate Mode partners (`svid == ff01`) and attempts to write `0` to `active` (cleanly logging firmware rejections such as `EOPNOTSUPP` on UCSI/EC platforms while DRM force-off keeps video blocked)
  - **Safety Safeguards:** Strictly excludes internal laptop displays (`eDP-*`, `LVDS-*`, `DSI-*`), dedicated physical HDMI ports (`HDMI-A-*`), and external monitors that were already connected prior to daemon startup; monitors `drm` events to lock dynamically added DP MST connectors or freed ports after unplugging; restores all blocked connectors to `detect` on shutdown
- **`usb_policy.py`** — User-space descriptor parser & GoodUSB policy engine
  - Parses `/sys/bus/usb/devices/<dev>/descriptors` while `authorized = 0`
  - Evaluates device interfaces against the 7 supported categories (`USB Stick`, `Keyboard`, `Mouse`, `Headset`, `Microphone`, `Webcam`, `Other Device (Allow All Interfaces)`)
- **`limited_hid.py`** — User-space Limited HID keystroke filter
  - Exclusively grabs `/dev/input/eventX` nodes via `ioctl(EVIOCGRAB)` and forwards only `KEY_VOLUMEUP`, `KEY_VOLUMEDOWN`, `KEY_MUTE`, and `KEY_MICMUTE` through `/dev/uinput`
  - Blocks all unauthorized keys and key combinations and logs them to console and `files/limited_hid_blocked.log`
- **`popup.py`** — English YAD GUI dialogs
  - Device category selection dialog (showing metadata and all claimed interfaces)
  - BadUSB discrepancy warnings, Headset/Mouse/Keyboard/High-Risk action dialogs, Limited HID options, and VM live inspection controls
  - Known-device confirmation and interface-anomaly/spoofing warning dialogs
- **`manage_usb_ids.py`** — `usb.ids` lookup & policy database manager
  - Resolves human-readable vendor/product names via `files/usb.ids`
  - Manages device hashes and saved interface/Limited-HID policies in `files/whitelist_policies.json`
- **`qmp_client.py`** — Lightweight QEMU Machine Protocol (QMP) client for dynamic USB hotplugging
- **`create_base_image.py` / `edit_base_image.py`** — Helpers to create and customize the Alpine Linux base VM image

### 2. Guest Components (`components/guest/safespaceusbd-vm/src/`)

- **`orchestrator.py`** — Guest daemon started via OpenRC
  - Disables TTY echo on `tty1`/`console`
  - Sends `VM_READY` over VirtIO serial (`com.securepass.comm`) so the host safely hotplugs the USB device via QMP
  - Waits for `usbhid` / `hid-generic` to bind (even on composite devices that bind `usb-storage` first) and starts the live HID inspector
- **`badusb/bad_usb_check.py`** — Safe HID Live Inspector
  - Detects all `EV_KEY`-capable input devices matching the passed `VID:PID` and reports whether full keyboard capabilities (`A-Z`, `ENTER`, modifiers) or only media/mouse buttons are present
  - Exclusively grabs input devices with `evdev.grab()` and prints all keystrokes and key combinations (`CTRL+ALT+T`, `WIN+R`, etc.) live on the VM console
- **`host_communication.py`** — VirtIO serial communication helper

---

## Requirements

- **Operating System**: Linux — primarily targeting **Ubuntu 26.04 LTS** (tested with Linux Kernel 7.0) and also verified on **Fedora 45**; minimum requirement is **Linux Kernel 4.4+** (for per-interface `authorized` support and `/dev/uinput`)
- **Virtualization**: QEMU / KVM support (`/dev/kvm`)
- **Python**: 3.9 or higher
- **Privileges**: Root / `sudo` access (for USB `sysfs` management, `evdev`/`uinput`, and QEMU hardware passthrough)

---

## Quick Start & Installation

### 1. Install System Dependencies

#### On Fedora:
```bash
sudo dnf install -y qemu-system-x86-core qemu-img qemu-kvm yad guestfs-tools
```

#### On Debian / Ubuntu:
```bash
sudo apt-get update
sudo apt-get install -y qemu-system-x86 qemu-utils qemu-kvm yad guestfs-tools
```

### 2. Python Virtual Environment (Host)

Create and activate a Python virtual environment on the host and install the required dependencies:
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install pyudev requests
```

---

## Step-by-Step: Setting up the Alpine VM Image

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
sudo rm -f images/overlay.qcow2

sudo -E virt-customize -a images/alpine-base.qcow2 \
  --network \
  --run-command "sed -i 's|^tty1::respawn:.*|# tty1 shell disabled|' /etc/inittab" \
  --mkdir /usr/local/sbin \
  --upload components/guest/init-script/install.sh:/usr/local/sbin/securepass-init.sh \
  --chmod 0755:/usr/local/sbin/securepass-init.sh \
  --run-command '/usr/local/sbin/securepass-init.sh' \
  --mkdir /opt/scanner/badusb \
  --upload components/guest/safespaceusbd-vm/src/orchestrator.py:/opt/scanner/orchestrator.py \
  --upload components/guest/safespaceusbd-vm/src/badusb/bad_usb_check.py:/opt/scanner/badusb/bad_usb_check.py \
  --upload components/guest/safespaceusbd-vm/src/host_communication.py:/opt/scanner/host_communication.py \
  --upload components/guest/safespaceusbd-vm/src/orchestrator-vm:/etc/init.d/orchestrator-vm \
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
sudo rm -f images/overlay.qcow2

sudo -E virt-customize -a images/alpine-base.qcow2 \
  --upload components/guest/safespaceusbd-vm/src/badusb/bad_usb_check.py:/opt/scanner/badusb/bad_usb_check.py \
  --upload components/guest/safespaceusbd-vm/src/host_communication.py:/opt/scanner/host_communication.py \
  --upload components/guest/safespaceusbd-vm/src/orchestrator.py:/opt/scanner/orchestrator.py
```

---

## Usage & Workflow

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
   - **Headset**: Pure Audio (`0x01`) is allowed directly; if an HID interface (`0x03`) is present, you can choose between **Inspect in VM**, **Audio + Limited HID (Volume/Mute Only)**, **Allow Full (Audio + HID)**, **Audio Only (Block HID)**, or **Block and Eject**.
   - **Microphone / Webcam**: Allows Audio (`0x01`) / Video (`0x0e`) and warns on unexpected HID interfaces (with Limited HID support for microphones).
   - **Other Device (Allow All Interfaces)**: High-risk fallback for custom devices; triggers an explicit security warning dialog offering **Inspect in VM**, **Accept All Interfaces on Host**, or **Block and Eject**.
3. **VM Live HID Inspection**: When inspecting in the VM, QEMU launches with a GTK window, waits for `VM_READY`, configures and hotplugs the USB device via QMP, and displays all keystrokes safely in real time via `evdev.grab()`. A host control popup lets you decide whether to eject, allow without HID, allow with Limited HID, or allow full interfaces afterwards.
4. **Known Devices**: On subsequent connections, a brief GoodUSB confirmation popup asks you to confirm the device before binding only its saved allowed interfaces (and re-activating Limited HID if configured). If the device suddenly claims different interfaces, a spoofing warning is raised.
5. **USB-C Display Output Protection (Optional):** The `usbc_display_guard.py` module is **commented out by default** in `host_daemon.py` (`main()` and `restore_system_state()`). To enable it, uncomment the corresponding lines in `components/host/safespaceusbd/src/host_daemon.py`. Once enabled, any newly connected USB-C display or USB-C video dock receives **no video signal** (`DRM_FORCE_OFF` on `/sys/class/drm/card*-DP-*/status`). Safety safeguards prevent locking the built-in laptop panel (`eDP-*`), physical HDMI ports (`HDMI-A-*`), or monitors already plugged in before starting the daemon. Note that USB Power Delivery (PD) negotiation occurs in the platform's EC/PD controller firmware below the OS and cannot be intercepted from Linux user space on standard x86 hardware.
6. **Graceful Exit**: Pressing `Ctrl+C` (or sending `SIGTERM`) automatically stops any running VM, releases all Limited HID grabs and `uinput` devices, removes the temporary overlay, restores any blocked USB-C/DisplayPort connectors to `detect` (if `usbc_display_guard` was enabled), and restores `drivers_autoprobe = 1`, `authorized_default = 1`, and `interface_authorized_default = 1`.

---

## Visualisation and Demo

### Selective Per-Interface Enforcement (Composite BadUSB Example)
**Without SafeSpaceUSB** (all interfaces of the Raspberry Pi Pico BadUSB bind automatically, including `usbhid`):

![All Drivers Loaded Without SafeSpaceUSB](docs/pictures/All_Drivers_Loaded.png)

**With SafeSpaceUSB** (*Allow USB Stick Only (NO HID)* — only `usb-storage` on Interface `#2` is bound, while all other interfaces remain unbound at `Driver=(none)`):

![Only USB Storage Driver Loaded](docs/pictures/Only_USB_Storage_Loaded.png)

### User-Space Limited HID Audit Log (Example)
Example illustrating how `files/limited_hid_blocked.log` records exclusive grabs, permitted media keys forwarded via `/dev/uinput`, and blocked unauthorized keystrokes/shortcuts:

```text
[2026-12-09 20:15:25.689] [LIMITED-HID] Exclusively grabbed /dev/input/event23 for Jabra_EVOLVE_LINK (0b0e:0308 @ 3-2) (Permitted keys: KEY_MUTE, KEY_VOLUMEDOWN, KEY_VOLUMEUP, KEY_MICMUTE)
[2026-12-09 20:16:07.554] [LIMITED-HID] [ALLOWED] Jabra_EVOLVE_LINK (0b0e:0308 @ 3-2): Forwarded permitted key 'KEY_VOLUMEUP' (code=115)
[2026-12-09 20:16:11.226] [LIMITED-HID] [ALLOWED] Jabra_EVOLVE_LINK (0b0e:0308 @ 3-2): Forwarded permitted key 'KEY_VOLUMEDOWN' (code=114)
[2026-12-28 16:35:28.427] [LIMITED-HID] Exclusively grabbed /dev/input/event22 for SHARK ZONE K30 Illuminated Gaming Keyboard (1ea7:2007 @ 3-2) (Permitted keys: KEY_MUTE, KEY_VOLUMEDOWN, KEY_VOLUMEUP, KEY_MICMUTE)
[2026-12-28 16:35:32.350] [LIMITED-HID] [BLOCKED] SHARK ZONE K30 Illuminated Gaming Keyboard (1ea7:2007 @ 3-2): Blocked unauthorized keystroke 'A' (code=30)
[2026-12-28 16:35:40.540] [LIMITED-HID] [BLOCKED] SHARK ZONE K30 Illuminated Gaming Keyboard (1ea7:2007 @ 3-2): Blocked unauthorized keystroke 'F5' (code=63)
[2026-12-28 16:35:53.448] [LIMITED-HID] [ALLOWED] SHARK ZONE K30 Illuminated Gaming Keyboard (1ea7:2007 @ 3-2): Forwarded permitted key 'KEY_MUTE' (code=113)
[2026-12-28 16:36:00.274] [LIMITED-HID] [ALLOWED] SHARK ZONE K30 Illuminated Gaming Keyboard (1ea7:2007 @ 3-2): Forwarded permitted key 'KEY_VOLUMEDOWN' (code=114)
[2026-12-28 16:36:00.778] [LIMITED-HID] [ALLOWED] SHARK ZONE K30 Illuminated Gaming Keyboard (1ea7:2007 @ 3-2): Forwarded permitted key 'KEY_VOLUMEUP' (code=115)
[2026-12-28 16:36:16.485] [LIMITED-HID] [BLOCKED] SHARK ZONE K30 Illuminated Gaming Keyboard (1ea7:2007 @ 3-2): Blocked unauthorized key combination '[CTRL + C]' (code=46)
```

---

## Configuration & Data Files

Located in `files/`:

- **`whitelist_policies.json`** — Structured GoodUSB device policy database (stores device hash, category, claimed interfaces, allowed interface numbers, and `limited_hid` flag)
- **`limited_hid_blocked.log`** — Security audit log of permitted volume/mute keys and blocked unauthorized keystrokes/combinations from devices running in Limited HID mode
- **`usb.ids`** — Local USB vendor/product ID database (auto-updated every 7 days)

---

## Directory Structure

```
SafeSpaceUSB/
├── components/
│   ├── host/
│   │   └── safespaceusbd/src/
│   │       ├── host_daemon.py          # Main user-space daemon & selective interface enforcer
│   │       ├── usb_policy.py           # Raw sysfs descriptor parser & GoodUSB policy engine
│   │       ├── limited_hid.py          # User-space Limited HID keystroke filter (EVIOCGRAB + uinput)
│   │       ├── usbc_display_guard.py   # USB-C / DisplayPort video output blocker (DRM + Type-C)
│   │       ├── popup.py                # English YAD GUI dialogs
│   │       ├── manage_usb_ids.py       # usb.ids lookup & policy database
│   │       ├── qmp_client.py           # QMP client for dynamic USB hotplug into VM
│   │       ├── create_base_image.py    # Alpine Linux base VM installer
│   │       └── edit_base_image.py      # Interactive base VM editor
│   └── guest/
│       ├── safespaceusbd-vm/src/
│       │   ├── orchestrator.py         # Guest OpenRC daemon & VirtIO handshake
│       │   ├── host_communication.py   # VirtIO serial helper
│       │   └── badusb/bad_usb_check.py # Safe evdev.grab() HID live inspector
│       └── init-script/                # VM provisioning script
├── docs/                               # Pictures for documentation
├── files/                              # usb.ids, whitelist_policies.json, limited_hid_blocked.log (ignored by version control)
└── images/                             # downloaded alpine.iso & alpine-base.qcow2 images (both ignored by version control)
```

---

## AI Assistance Disclosure

This project was developed with the assistance of artificial intelligence tools to support research, design exploration, debugging, and documentation drafting. The following AI models were consulted during the development process:

- **Gemini 3.8 Flash**
- **4 Neon**
- **4 Argon**

> [!NOTE]
> AI technologies were used strictly in an assistive and supportive capacity. The project's overall architecture, security model, implementation logic, testing, and final review were directed, authored, and verified by human contributors. The project was not autonomously or fully generated by AI.

---

## Disclaimer

This software is provided as-is for educational and research purposes. While SafeSpaceUSB provides strong user-space protection against common BadUSB attacks by enforcing least-privilege USB interface binding, user-space HID keystroke filtering, and VM isolation, no security solution is 100% effective. Always exercise caution when connecting unknown USB devices to your system.
