"""
create_base_image.py
--------------------
This script checks whether the base VM image already exists. If not, it automatically
downloads the Alpine ISO, creates the alpine-base.qcow2 file, and stores it under
images/. Used only for initial setup or re-creation of the base image.
"""


#!/usr/bin/env python3
import subprocess
from pathlib import Path
import urllib.request

SCRIPT_DIR = Path(__file__).resolve().parent
BASE_DIR = SCRIPT_DIR / ".." / ".." / ".." / ".." / "images"
BASE_DIR = BASE_DIR.resolve()

BASE_IMAGE = BASE_DIR / "alpine-base.qcow2"
ISO_PATH   = BASE_DIR / "alpine.iso"

ALPINE_ISO_URL = "https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/alpine-standard-3.24.4-x86_64.iso"

def download_iso():
    print("[INFO] Downloading Alpine ISO...")
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    urllib.request.urlretrieve(ALPINE_ISO_URL, ISO_PATH)
    print("[INFO] ISO saved to:", ISO_PATH)

def create_qcow():
    print("[INFO] Creating new qcow2 image...")
    subprocess.run([
        "qemu-img", "create",
        "-f", "qcow2",
        str(BASE_IMAGE),
        "4G"
    ], check=True)
    print("[INFO] qcow2 image created:", BASE_IMAGE)

def start_installation_vm():
    print("[INFO] Starting installation VM...")
    cmd = [
        "qemu-system-x86_64",
        "-enable-kvm",
        "-m", "2048",
        "-smp", "2",
        "-drive", f"file={BASE_IMAGE},format=qcow2",
        "-cdrom", str(ISO_PATH),
        "-boot", "d",
        "-net", "nic",
        "-net", "user",
        "-display", "gtk",
    ]
    print("[INFO] VM started with installation ISO.")
    subprocess.run(cmd)

def main():
    if BASE_IMAGE.exists():
        print("[INFO] Base image already exists:", BASE_IMAGE)
        return

    print("[INFO] Base image not found – creating a new one.")

    if not ISO_PATH.exists():
        download_iso()

    create_qcow()
    start_installation_vm()

    print("\n[INFO] Setup complete.")
    print("[INFO] Please power off the VM after installation finishes.")
    print("[INFO] The base image will then be ready.")

if __name__ == "__main__":
    main()
