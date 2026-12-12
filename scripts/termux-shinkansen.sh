#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail

# Android (Termux) launcher for Taito Shinkansen -> RetroArch Network Gamepad (UDP 55400)
# Prerequisites in Termux:
#   pkg install python libusb termux-api
# In RetroArch Android:
#   Settings -> Network -> Network Gamepad = ON (Port 55400)

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
PROFILE="${1:-retroarch-ps1}"
HOST="${2:-127.0.0.1}"

USB_DEV="$(termux-usb -l | python3 -c 'import json,sys; devs=json.load(sys.stdin); print(devs[0] if devs else "")')"
if [ -z "$USB_DEV" ]; then
  echo "No USB OTG device found. Plug in the Taito Shinkansen controller via USB-C OTG first."
  exit 1
fi

echo "Requesting Android USB permission for $USB_DEV..."
if [ "$PROFILE" = "gui" ]; then
  exec termux-usb -r -E -e "PYTHONPATH=$PROJECT_DIR/src python3 -m densha_shinkansen gui --backend retroarch-udp --retroarch-host $HOST --usb-fd \$TERMUX_USB_FD -v" "$USB_DEV"
fi
exec termux-usb -r -E -e "PYTHONPATH=$PROJECT_DIR/src python3 -m densha_shinkansen bridge --profile $PROFILE --backend retroarch-udp --retroarch-host $HOST --usb-fd \$TERMUX_USB_FD -v" "$USB_DEV"
