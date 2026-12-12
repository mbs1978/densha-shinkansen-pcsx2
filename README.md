# Taito Controller Adapter

Cross-platform driver, Neo-Zen GUI, virtual gamepad bridge, RetroArch integration, and telemetry sync for:
1. **Taito *Densha de GO!* Shinkansen Controller (`TCPP-20011`, USB `0ae4:0005`)** — across **PCSX2**, **RetroArch**, and **every console/arcade/PC train simulator system**.
2. **Taito *Jet de GO!* PS1 Controller (`TCPP-20005` via PS1-to-USB Dongle)** — for the ***Jet de GO!* series** (PS1, PS2, PSP) and **flight simulator games** across RetroArch, PCSX2, PPSSPP, Dolphin, and PC/Mac flight sims.

Supported host platforms: **macOS**, **Windows**, **Linux**, and **Android** (with an installable **Neo-Zen Web/PWA GUI** accessible on **iPadOS & iOS** over LAN Wi-Fi).

---

## Neo-Zen Web/PWA GUI

Launch the zero-dependency Neo-Zen GUI dashboard (dark frosted glass UI with soft state-reactive mood colors, live SVG speedometer dial, 22-bar gauge, ATC limit & 10-LED approach bar, door lock lamp `戸閉`, L/R rumble indicators, Shinkansen 13-notch power & 8-notch brake meters, *Jet de Go!* yoke attitude & thrust view, live button/D-pad/pedal readout, controller/profile selector, and setup actions):

```bash
PYTHONPATH=src python3 -m densha_shinkansen gui
```

- **Windows / macOS / Linux:** Double-click `Start Taito Controller Adapter.command` (macOS) or `scripts\Start-Taito-Controller-Adapter.bat` (Windows), or run `gui` in terminal to open `http://127.0.0.1:8765`.
- **Android:** Run inside Termux with USB OTG (`./scripts/termux-shinkansen.sh gui`) and open `http://127.0.0.1:8765` in Chrome/Android browser (or install as PWA).
- **iPadOS & iOS:** Apple blocks direct non-MFi USB device claims (`0ae4:0005`) on iOS/iPadOS. Connect the controller to your Mac/PC/Linux/Android host, then open the printed LAN URL (`http://<HOST_IP>:8765`) in Safari on iPad/iPhone and tap **Share → Add to Home Screen** for a full-screen Neo-Zen companion dashboard and profile switcher (also works with RetroArch iOS via **Network Gamepad** UDP `55400`).
- **Tailscale (View from Another Machine Anywhere):** Because the GUI server binds to `0.0.0.0:8765` (or use `--gui-host tailscale` to bind only to your Tailscale IPv4), any machine on your Tailscale tailnet (Windows, macOS, Linux, Android, iPadOS, iOS) can open the **Tailscale IP** (`http://100.x.y.z:8765`) or **MagicDNS URL** (`http://<machine>.ts.net:8765`) printed on startup:
  - The built-in **Connection & Tailscale Interface** lists this host's Tailscale/MagicDNS/LAN options, active viewer count, and online Tailscale peers (with one-click buttons to switch which host the UI connects to or set a Tailscale device as your **RetroArch Target IP**).
  - Append `/?view=1` for a distraction-free **Cockpit View** (full-width speedometer, ATC bar, door lamp, and notch gauges).
  - Pass `--gui-read-only` to prevent remote browsers from changing profiles or stopping the bridge.
  - Optional HTTPS PWA access over Tailscale: run `tailscale serve --bg 8765` on the controller host and open `https://<machine>.ts.net`.

*(The classic terminal menu remains available via `PYTHONPATH=src python3 -m densha_shinkansen menu`.)*

---

## Architecture & Platform Backends

| Host OS | Hardware Input | Virtual Gamepad Output |
|---|---|---|
| **macOS** | `libusb-1.0` (`0ae4:0005`) + `IOKit` HID (PS1-USB dongle) | [OpenJoystickDriver (OJD)](https://github.com/OpenJoystickDriver/OpenJoystickDriver) |
| **Linux** | `libusb-1.0` (`0ae4:0005`) + `/dev/input/event*` (PS1-USB dongle) | `/dev/uinput` (pure Python, zero pip deps) |
| **Windows** | `libusb-1.0.dll` (`0ae4:0005` via Zadig WinUSB) + `winmm` (PS1-USB dongle) | `ViGEmBus` via `vgamepad` (Xbox 360 / DualShock 4) |
| **Android** | Termux `termux-usb` (`--usb-fd` + `libusb_wrap_sys_device`), or LAN bridge from Mac/PC | RetroArch Network Gamepad (`--backend retroarch-udp`, UDP port `55400`, no root), or `/dev/uinput` if rooted |

---

## Supported Systems & Profiles

Run `PYTHONPATH=src python3 -m densha_shinkansen profiles` or use the launcher (`Start Taito Controller Adapter.command` on macOS).

### Train Simulator Profiles (Shinkansen `0ae4:0005`)
- **`pcsx2-shinkansen`** *(default)* — PS2 PCSX2 **Train Controller → Shinkansen** (`N..P13`, `Release..B7..EB`) + **PINE** 7-segment speedometer, ATC limit, 22-LED speed bar, 10-LED limit approach bar, door lamp, and left/right handle rumble.
- **`pcsx2-type2`** — PS2 PCSX2 **Train Controller → Type 2** (*Densha de Go! 3*, *Train Simulator + Densha de Go! Tokyo Kyukou*; rescales 14P/9B → 6P/10B).
- **`retroarch-ps1`** — PS1 RetroArch (`Beetle PSX`, `SwanStation`, `PCSX ReARMed`) & DuckStation standard pad (*Densha de Go! 1, 2, Nagoya, Pro*, *Kisha de Go!*, *The Train*).
- **`duckstation-native`** — DuckStation standalone `Densha de Go!` analog axis mode.
- **`retroarch-psp`** — PSP RetroArch (`PPSSPP`) & PPSSPP standalone (*Densha de Go! Pocket* series, *Final*, *Tokyo Kyukou*).
- **`retroarch-n64`** — N64 RetroArch (`Mupen64Plus-Next`, `ParaLLEl N64`) (*Densha de Go! 64*).
- **`retroarch-dreamcast`** — Dreamcast RetroArch / Standalone (`Flycast`) (*Densha de Go! 2 Kousoku-hen 3000-bandai*).
- **`retroarch-saturn`** — Sega Saturn RetroArch (`Beetle Saturn`, `Kronos`, `Yabause`) (*Densha de Go! EX*).
- **`retroarch-wii`** — Wii RetroArch / Standalone (`Dolphin`) (*Densha de Go! Shinkansen EX*).
- **`retroarch-ds`** — Nintendo DS RetroArch (`melonDS`, `DeSmuME`) (*Showa Yamanote*).
- **`retroarch-mame`** / **`retroarch-mame-analog`** — Arcade MAME (*Densha de Go! 1, EX, 2, 3* via step Inc/Dec or analog axes).
- **`retroarch-lrps2`** — RetroArch `LRPS2` & Ongakukan *Train Simulator* DualShock 2 step mode.
- **`rpcs3-railfan`** — PS3 `RPCS3` (*Railfan*).
- **`switch-yamanote`** — Switch / Ryujinx / Eden (*Densha de Go!! Hashirou Yamanote Sen* dual-stick mode).
- **`pc-trainsim`** — *OpenBVE*, *BVE Trainsim*, *JR East Train Simulator*, *Train Sim World*.

### Flight Simulator Profiles (*Jet de GO!* PS1 Controller via PS1-to-USB Dongle)
- **`jet-ps1`** — PS1 *Jet de Go! Let's Go By Airliner* (RetroArch `Beetle PSX` / `SwanStation`, DuckStation).
- **`jet-ps2`** — PS2 *Jet de Go! 2* (PCSX2, RetroArch `LRPS2`).
- **`jet-psp`** — PSP *Jet de Go! Pocket* (RetroArch / Standalone `PPSSPP`).
- **`flight-sim`** — Universal Flight Simulator profile (*Pilotwings*, *Ace Combat*, *Sky Odyssey*, *Aerowings*, *After Burner*, *FlightGear*, *X-Plane*, *MSFS*).

---

## Quick Start

### 1. macOS
1. Install dependencies:
   ```bash
   brew install python libusb
   ```
2. Install [OpenJoystickDriver](https://github.com/OpenJoystickDriver/OpenJoystickDriver/releases) into `/Applications`, install the `ojd` CLI (**Settings → Advanced → Install Command-Line Tool**), and enable the local endpoint:
   ```bash
   ojd access enable
   ojd access grant --token densha --scope control
   mkdir -p ~/.config/taito-shinkansen && chmod 700 ~/.config/taito-shinkansen
   printf '%s\n' 'PASTE_TOKEN_HERE' > ~/.config/taito-shinkansen/ojd_token
   chmod 600 ~/.config/taito-shinkansen/ojd_token
   ```
3. Double-click **`Start Taito Controller Adapter.command`** in Finder to open the Neo-Zen GUI (or run from Terminal):
   ```bash
   PYTHONPATH=src python3 -m densha_shinkansen gui
   ```
   *(Or use `menu` instead of `gui` for the terminal-only menu.)*
4. Export/install RetroArch autoconfig & remap files:
   ```bash
   PYTHONPATH=src python3 -m densha_shinkansen retroarch-config --install
   ```

### 2. Linux
```bash
./scripts/install-linux.sh
PYTHONPATH=src python3 -m densha_shinkansen gui
```

### 3. Windows
1. Install Python 3.11+ and `vgamepad` (which installs ViGEmBus):
   ```powershell
   pip install vgamepad
   ```
2. Use [Zadig](https://zadig.akeo.ie/) to bind `TAITO_DENSYA_CON_T02` (`0ae4:0005`) to **WinUSB**, and place `libusb-1.0.dll` in `src\densha_shinkansen\` or `C:\Windows\System32\`.
3. Run `scripts\Start-Taito-Controller-Adapter.bat` (or `python -m densha_shinkansen gui`).

### 4. Android (RetroArch)
Two options (no root required):
- **Direct USB OTG in Termux:**
  1. In RetroArch Android, enable **Settings → Network → Network Gamepad** (port `55400`).
  2. In Termux: `pkg install python libusb termux-api`
  3. Run:
     ```bash
     ./scripts/termux-shinkansen.sh retroarch-ps1 127.0.0.1
     ```
- **LAN Bridge from macOS / Windows / Linux:**
  Run on your computer pointing at your Android device's IP:
  ```bash
  PYTHONPATH=src python3 -m densha_shinkansen bridge --profile retroarch-ps1 --backend retroarch-udp --retroarch-host <ANDROID_IP> -v
  ```

---

## Calibrating the *Jet de GO!* PS1-to-USB Dongle

PS1-to-USB adapters map the *Jet de GO!* yoke and throttle lever to different HID axis indices (`x`, `y`, `z`, `rz`). Run the built-in calibration wizard once:
```bash
PYTHONPATH=src python3 -m densha_shinkansen calibrate-dongle
```
This saves `~/.config/taito-shinkansen/jet_dongle.json` and works across macOS (`IOKit`), Linux (`evdev`), and Windows (`winmm`).

---

## Development & Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
