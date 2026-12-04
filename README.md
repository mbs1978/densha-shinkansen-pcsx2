# densha-shinkansen-pcsx2 (macOS)

macOS `libusb` driver and virtual gamepad bridge for the **Taito *Densha de GO!* Shinkansen Controller (`TCPP-20011`, USB `0ae4:0005`)** with **PCSX2**.

## Why a bridge is needed on macOS

The PS2 Shinkansen USB controller (`0ae4:0005`) declares USB HID class `0x03` but stalls standard `GET_DESCRIPTOR(Report)` requests, so macOS IOKit HID and PCSX2's SDL3 backend do not enumerate it as a controller.

This tool:
1. Reads raw 6-byte interrupt IN packets directly from `0ae4:0005` using `libusb-1.0` (no kernel extension or `sudo` needed).
2. Filters out the hardware's `0xFF` between-detent optical encoder transition spikes so PCSX2 never triggers accidental Emergency Brakes while shifting notches.
3. Publishes an Apple-signed virtual SDL gamepad (`DualSense Wireless Controller` by default) via [OpenJoystickDriver (OJD)](https://github.com/OpenJoystickDriver/OpenJoystickDriver) over OJD's local SDK socket (SIP stays enabled).
4. Scales the 14 Power notches (`N`–`P13`, `0x12`–`0xFB`) and 9 Brake notches (`Release`–`B7`–`EB`, `0x1C`–`0xFB`) 1:1 to PCSX2's built-in **Train Controller → Shinkansen** emulation.
5. **Syncs the controller's LED panel & handle rumble** (speedometer 7-segment display, ATC limit display, 22-LED speed bar, 10-LED limit approach bar, door lamp, and left/right handle rumble) with PS2 games via PCSX2's built-in **PINE** IPC socket.

## Prerequisites

1. **Python 3.11+ and `libusb`**:
   ```bash
   brew install python libusb
   ```
2. **OpenJoystickDriver** (v0.6.2+, Apple-signed virtual HID gamepad for macOS):
   - Download `OpenJoystickDriver-*-macOS.dmg` from [OpenJoystickDriver Releases](https://github.com/OpenJoystickDriver/OpenJoystickDriver/releases) and drag `OpenJoystickDriver.app` into `/Applications`.
   - Launch **OpenJoystickDriver** and grant **Input Monitoring** / **Accessibility** permissions when prompted.
   - In OpenJoystickDriver **Settings**, switch to **All Controls** (if shown), open **Advanced**, and click **Install Command-Line Tool** (installs `/usr/local/bin/ojd`).
   - Enable the local SDK endpoint and create a `control` token:
     ```bash
     ojd access enable
     ojd access grant --token densha --scope control
     ```
   - Save the printed token:
     ```bash
     mkdir -p ~/.config/densha-shinkansen && chmod 700 ~/.config/densha-shinkansen
     printf '%s\n' 'PASTE_TOKEN_HERE' > ~/.config/densha-shinkansen/ojd_token
     chmod 600 ~/.config/densha-shinkansen/ojd_token
     ```

## Installation

Clone the repo and run directly with `PYTHONPATH=src` (zero third-party pip dependencies), or install editable:

```bash
git clone https://github.com/mbs1978/densha-shinkansen-pcsx2.git
cd densha-shinkansen-pcsx2
pip install -e .
```

## Quick Start

Verify dependencies, USB access, OpenJoystickDriver, and PCSX2:
```bash
PYTHONPATH=src python3 -m densha_shinkansen setup-check
```

Test live hardware input without OpenJoystickDriver:
```bash
PYTHONPATH=src python3 -m densha_shinkansen monitor --raw
```

Start the virtual gamepad bridge:
```bash
PYTHONPATH=src python3 -m densha_shinkansen bridge -v
```

Or double-click **`Start Shinkansen Bridge.command`** in Finder to launch OpenJoystickDriver (if needed) and start `bridge -v` in Terminal automatically.

## PCSX2 Configuration

In **PCSX2 → Settings → Controllers → USB Port 1**:
1. Set device type to **Train Controller** and subtype to **Shinkansen**.
2. Enable **Axes Passthrough** (recommended; raw `0x12`–`0xFB` / `0x1C`–`0xFB` values also match PCSX2's internal `dct02_power()` / `dct02_brake()` tables if disabled).
3. Bind controls while `bridge` is running:
   - Leave **Brake at Release** while binding **Power** (move Power to `P13` → `RightTrigger`).
   - Leave **Power at N** while binding **Brake** (move Brake to `EB` → `LeftTrigger`).
   - Bind **D-Pad Up/Down/Left/Right** and **A / B / C / D / Select / Start** (the foot pedal triggers `C` / Horn by default; pass `--no-pedal-c` to disable).

### Enabling LED Panel, 7-Segment Display & Handle Rumble (PINE)

1. In **PCSX2 → Settings → Advanced**, enable **Enable PINE** (leave **PINE Slot** at `28011`).
2. `bridge` automatically connects to PCSX2's PINE socket whenever a game is running and forwards the game's live `USBSHINC` output buffer directly to the controller.

Currently verified game profiles:
- **Densha de Go! Shinkansen: San'yō Shinkansen-hen** (`SLPM-65039`, v2.01)
- **Densha de Go! Final** (`SLPM-65590`)
- **Densha de Go! Professional 2** (`SLPM-65243`, v2.03)
- **Densha de Go! Ryojō-hen** (`SLPM-65148`)

You can test the physical display at any time with:
```bash
PYTHONPATH=src python3 -m densha_shinkansen led-test --rumble
```

## CLI Options

- `monitor`: `--raw`, `--show-transitions`, `--all`, `--count N`, `--duration SECONDS`
- `led-test`: `--rumble`, `--step-delay SECONDS`
- `bridge`:
  - `--axis-mode {triggers,sticks,combined-stick}` (default: `triggers`)
  - `--persona {DualSenseCompatible,SDLCompatible,Generic,GameControllerCompatible}` (default: `DualSenseCompatible`)
  - `--no-pedal-c` (do not map foot pedal to `C` / `East`)
  - `--no-leds` / `--no-rumble`
  - `--pine-slot SLOT` / `--pine-socket PATH` / `--pine-addr HEX_ADDR`
  - `--debounce-ms MS` / `--bounce-ms MS` (optional brake notch dwell & oscillation suppression; defaults `0`)
  - `--token TOKEN` / `--token-name NAME` / `--socket PATH`
  - `-v, --verbose`
- `setup-check`: checks `libusb`, `0ae4:0005`, OpenJoystickDriver, endpoint token, PCSX2, and PINE status

## USB Protocol Notes (`0ae4:0005`)

Input — 6-byte interrupt IN packets on endpoint `0x81`:
- `byte[0]` (**Brake**): `0x1C` (Release), `0x38` (B1), `0x54` (B2), `0x70` (B3), `0x8B` (B4), `0xA7` (B5), `0xC3` (B6), `0xDF` (B7), `0xFB` (EB), `0xFF` (between-notch transition)
- `byte[1]` (**Power**): `0x12` (N), `0x24` (P1) … `0xFB` (P13), `0xFF` (between-notch transition)
- `byte[2]` (**Pedal**): `0xFF` released, `0x00` pressed
- `byte[3]` (**D-Pad hat**): `0`–`7` directions, `8` neutral
- `byte[4]` (**Buttons**): `0x08` A, `0x04` B, `0x02` C, `0x01` D, `0x10` Select, `0x20` Start

Output — 8-byte vendor control transfer (`bmRequestType=0x40, bRequest=0x09, wValue=0x0301, wIndex=0x0000`):
- `byte[0..1]`: Left / Right handle rumble (`0x00` off, `0x01` on)
- `byte[2]`: Door lamp (`0x80` on) | Limit approach LEDs (`0x00`–`0x0A`)
- `byte[3]`: Speed gauge bar (`0x00`–`0x16`, 22 LEDs)
- `byte[4..5]`: Speedometer (`0x0000`–`0x0999`, little-endian BCD 8421)
- `byte[6..7]`: ATC limit (`0x0000`–`0x0999`, little-endian BCD 8421)

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
