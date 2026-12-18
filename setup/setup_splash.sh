#!/bin/bash
# Boot splash screen setup for StoneTimer (Plymouth)
# Run on the Pi 4 (or any Debian-based system using Plymouth).
#
# This installs Plymouth, renders setup/splash.svg into a StoneTimer theme, enables "splash"
# on the kernel cmdline, and sets the default Plymouth theme.

set -euo pipefail

echo "==================================="
echo "StoneTimer Boot Splash (Plymouth)"
echo "==================================="

if [ "${EUID}" -ne 0 ]; then
  echo "Run as root (sudo)"
  exit 1
fi

echo "[1/5] Installing Plymouth (and SVG renderer)..."
apt-get update
apt-get install -y plymouth plymouth-themes librsvg2-bin

THEME_DIR="/usr/share/plymouth/themes/stonetimer"
mkdir -p "${THEME_DIR}"

echo "[2/5] Writing StoneTimer Plymouth theme..."
cat > "${THEME_DIR}/stonetimer.plymouth" <<'EOF'
[Plymouth Theme]
Name=StoneTimer
Description=StoneTimer boot splash
ModuleName=script

[script]
ImageDir=/usr/share/plymouth/themes/stonetimer
ScriptFile=/usr/share/plymouth/themes/stonetimer/stonetimer.script
EOF

echo "[3/5] Rendering splash image..."

# The design lives in setup/splash.svg (1600x900 viewBox, 16:9). It is scaled to the
# detected framebuffer size, keeping its aspect ratio; Plymouth centres it on black.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
install -m 0644 "${SCRIPT_DIR}/splash.svg" "${THEME_DIR}/splash.svg"

# Default is the Pi 7" touchscreen (800x480).
SPLASH_W=800
SPLASH_H=480
if command -v fbset >/dev/null 2>&1; then
  GEOM="$(fbset -s 2>/dev/null | awk '/geometry/ {print $2" "$3; exit}')"
  if [ -n "${GEOM}" ]; then
    SPLASH_W="$(echo "${GEOM}" | awk '{print $1}')"
    SPLASH_H="$(echo "${GEOM}" | awk '{print $2}')"
  fi
fi

if command -v rsvg-convert >/dev/null 2>&1; then
  rsvg-convert --keep-aspect-ratio -b black -w "${SPLASH_W}" -h "${SPLASH_H}" \
    "${THEME_DIR}/splash.svg" -o "${THEME_DIR}/splash.png"
else
  echo "WARNING: rsvg-convert not found; splash image will not be generated."
fi

echo "[4/5] Writing Plymouth script (shows splash.png)..."
cat > "${THEME_DIR}/stonetimer.script" <<'EOF'
# StoneTimer Plymouth script theme (image-based)

Plymouth.SetBackgroundTopColor(0.0, 0.0, 0.0);
Plymouth.SetBackgroundBottomColor(0.0, 0.0, 0.0);

sw = Window.GetWidth();
sh = Window.GetHeight();

img = Image("splash.png");
sprite = Sprite();
sprite.SetImage(img);

x = (sw - img.GetWidth()) / 2;
y = (sh - img.GetHeight()) / 2;
sprite.SetX(x);
sprite.SetY(y);

fun status_callback(status) {
  # no-op
}

Plymouth.SetUpdateStatusFunction(status_callback);
EOF

chmod 0644 "${THEME_DIR}/stonetimer.plymouth" "${THEME_DIR}/stonetimer.script"

echo "[5/5] Enabling 'splash' in kernel cmdline (if missing)..."
CMDLINE_FILE=""
if [ -f /boot/firmware/cmdline.txt ]; then
  CMDLINE_FILE="/boot/firmware/cmdline.txt"
elif [ -f /boot/cmdline.txt ]; then
  CMDLINE_FILE="/boot/cmdline.txt"
else
  echo "WARNING: Could not find cmdline.txt in /boot/firmware/ or /boot/"
  echo "         You may need to add 'quiet splash' manually."
fi

if [ -n "${CMDLINE_FILE}" ]; then
  # cmdline.txt must be a single line
  CURRENT="$(cat "${CMDLINE_FILE}")"
  UPDATED="${CURRENT}"

  if ! echo "${CURRENT}" | grep -qE '(^| )quiet( |$)'; then
    UPDATED="${UPDATED} quiet"
  fi
  if ! echo "${CURRENT}" | grep -qE '(^| )splash( |$)'; then
    UPDATED="${UPDATED} splash"
  fi
  if ! echo "${CURRENT}" | grep -qE '(^| )plymouth\.ignore-serial-consoles( |$)'; then
    UPDATED="${UPDATED} plymouth.ignore-serial-consoles"
  fi

  if [ "${UPDATED}" != "${CURRENT}" ]; then
    echo "${UPDATED}" > "${CMDLINE_FILE}"
    echo "Updated: ${CMDLINE_FILE}"
  else
    echo "cmdline already contains splash settings."
  fi
fi

echo "Setting default Plymouth theme to 'stonetimer'..."
if command -v plymouth-set-default-theme >/dev/null 2>&1; then
  # -R rebuilds initramfs when applicable
  plymouth-set-default-theme -R stonetimer || true
else
  mkdir -p /etc/plymouth
  cat > /etc/plymouth/plymouthd.conf <<EOF
[Daemon]
Theme=stonetimer
EOF
  if command -v update-initramfs >/dev/null 2>&1; then
    update-initramfs -u || true
  fi
fi

echo "Done."
echo ""
echo "Reboot to see the splash screen:"
echo "  sudo reboot"


