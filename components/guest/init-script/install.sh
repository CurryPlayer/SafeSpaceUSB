#!/bin/sh
set -e

echo "[*] Base VM initialization started"

# --------------------------------------------------
# 1. Install required packages (Python & Input drivers)
# --------------------------------------------------
echo "[*] Installing required packages..."

# Enable Alpine community repository (v3.22)
APK_REPO_FILE="/etc/apk/repositories"
COMMUNITY_REPO="http://dl-cdn.alpinelinux.org/alpine/v3.22/community"

if grep -qE "^\s*#\s*${COMMUNITY_REPO}$" "$APK_REPO_FILE"; then
    sed -i "s|^\s*#\s*${COMMUNITY_REPO}$|${COMMUNITY_REPO}|" "$APK_REPO_FILE"
fi

apk update
apk add --no-cache python3 eudev py3-evdev py3-udev

# Optional: do NOT enable clamd unless you really want it
# rc-update del clamd default || true

# --------------------------------------------------
# 2. Disable interactive shell on tty1 (Security: No shell access from VM window)
# --------------------------------------------------
INITTAB="/etc/inittab"

echo "[*] Securing console: Disabling interactive login on tty1..."

# Backup once
if [ ! -f /etc/inittab.bak ]; then
    cp "$INITTAB" /etc/inittab.bak
fi

# Disable login shell on tty1 (display window) completely
sed -i \
  's|^tty1::respawn:.*|# tty1 shell disabled for security|' \
  "$INITTAB"

# Serial console ttyS0 remains available for headless debugging if needed
if grep -q '^ttyS0::respawn:' "$INITTAB"; then
    sed -i \
      's|^ttyS0::respawn:.*|ttyS0::respawn:/bin/ash --login|' \
      "$INITTAB"
else
    echo 'ttyS0::respawn:/bin/ash --login' >> "$INITTAB"
fi

# --------------------------------------------------
# 3. Apply changes
# --------------------------------------------------
echo "[*] Reloading init configuration..."
kill -HUP 1

echo "[✓] Initialization complete"
