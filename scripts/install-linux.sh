#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"

echo "Installing udev rules for Taito Shinkansen (0ae4:0005) and /dev/uinput..."
sudo cp "$PROJECT_DIR/udev/99-taito-shinkansen.rules" /etc/udev/rules.d/99-taito-shinkansen.rules
echo uinput | sudo tee /etc/modules-load.d/uinput.conf >/dev/null
sudo modprobe uinput
sudo udevadm control --reload-rules
sudo udevadm trigger

if ! id -nG "$USER" | grep -qw input; then
  sudo usermod -aG input "$USER"
  echo "Added $USER to the 'input' group (re-login required if /dev/uinput permission fails)."
fi

echo "Done! Launch Taito Controller Adapter GUI with:"
echo "  PYTHONPATH=\"$PROJECT_DIR/src\" python3 -m densha_shinkansen gui"
