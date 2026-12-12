"""RetroArch autoconfig (.cfg) and core remap (.rmp) generator for Taito controllers."""

from __future__ import annotations

import os
from pathlib import Path
import sys

# macOS HID (iohidmanager) autoconfig for OJD SDLCompatible (045e:0b13, "Xbox Wireless Controller")
MACOS_HID_XBOX_CFG = """input_driver = "hid"
input_device = "Xbox Wireless Controller"
input_device_display_name = "Taito Shinkansen (OJD Xbox)"
input_vendor_id = "1118"
input_product_id = "2835"
input_b_btn = "0"
input_y_btn = "3"
input_select_btn = "10"
input_start_btn = "11"
input_menu_toggle_btn = "12"
input_up_btn = "h0up"
input_down_btn = "h0down"
input_left_btn = "h0left"
input_right_btn = "h0right"
input_a_btn = "1"
input_x_btn = "4"
input_l_btn = "6"
input_r_btn = "7"
input_l2_axis = "+10"
input_r2_axis = "+9"
input_l3_btn = "13"
input_r3_btn = "14"
input_l_x_plus_axis = "+0"
input_l_x_minus_axis = "-0"
input_l_y_plus_axis = "+1"
input_l_y_minus_axis = "-1"
input_r_x_plus_axis = "+4"
input_r_x_minus_axis = "-4"
input_r_y_plus_axis = "+5"
input_r_y_minus_axis = "-5"
"""

# OJD DualSenseCompatible (macOS SDL2) autoconfig matching `ojd virtual export-mapping`
MACOS_OJD_DUALSENSE_CFG = """input_driver = "sdl2"
input_device = "DualSense Wireless Controller"
input_vendor_id = "1356"
input_product_id = "3302"
input_b_btn = "1"
input_y_btn = "0"
input_select_btn = "8"
input_start_btn = "9"
input_up_btn = "h0up"
input_down_btn = "h0down"
input_left_btn = "h0left"
input_right_btn = "h0right"
input_a_btn = "2"
input_x_btn = "3"
input_l_btn = "4"
input_r_btn = "5"
input_l2_axis = "+3"
input_r2_axis = "+4"
input_l3_btn = "10"
input_r3_btn = "11"
input_l_x_plus_axis = "+0"
input_l_x_minus_axis = "-0"
input_l_y_plus_axis = "+1"
input_l_y_minus_axis = "-1"
input_r_x_plus_axis = "+2"
input_r_x_minus_axis = "-2"
input_r_y_plus_axis = "+5"
input_r_y_minus_axis = "-5"
"""

MACOS_OJD_XBOX_CFG = """input_driver = "sdl2"
input_device = "Xbox Wireless Controller"
input_vendor_id = "1118"
input_product_id = "2835"
input_b_btn = "0"
input_y_btn = "3"
input_select_btn = "10"
input_start_btn = "11"
input_up_btn = "h0up"
input_down_btn = "h0down"
input_left_btn = "h0left"
input_right_btn = "h0right"
input_a_btn = "1"
input_x_btn = "4"
input_l_btn = "6"
input_r_btn = "7"
input_l2_axis = "+5"
input_r2_axis = "+4"
input_l3_btn = "13"
input_r3_btn = "14"
input_l_x_plus_axis = "+0"
input_l_x_minus_axis = "-0"
input_l_y_plus_axis = "+1"
input_l_y_minus_axis = "-1"
input_r_x_plus_axis = "+2"
input_r_x_minus_axis = "-2"
input_r_y_plus_axis = "+3"
input_r_y_minus_axis = "-3"
"""

LINUX_UINPUT_CFG = """input_driver = "udev"
input_device = "Taito Shinkansen Virtual Gamepad"
input_vendor_id = "4617"
input_product_id = "8209"
input_b_btn = "0"
input_y_btn = "3"
input_select_btn = "6"
input_start_btn = "7"
input_up_btn = "h0up"
input_down_btn = "h0down"
input_left_btn = "h0left"
input_right_btn = "h0right"
input_a_btn = "1"
input_x_btn = "2"
input_l_btn = "4"
input_r_btn = "5"
input_l2_axis = "+2"
input_r2_axis = "+5"
input_l3_btn = "8"
input_r3_btn = "9"
input_l_x_plus_axis = "+0"
input_l_x_minus_axis = "-0"
input_l_y_plus_axis = "+1"
input_l_y_minus_axis = "-1"
input_r_x_plus_axis = "+3"
input_r_x_minus_axis = "-3"
input_r_y_plus_axis = "+4"
input_r_y_minus_axis = "-4"
"""

# Core remap template for Densha de Go! 64 (Mupen64Plus-Next / ParaLLEl N64)
MUPEN64_DENSHA_REMAP = """input_libretro_device_p1 = "1"
input_player1_analog_dpad_mode = "0"
input_player1_btn_a = "8"
input_player1_btn_b = "0"
input_player1_btn_x = "20"
input_player1_btn_y = "1"
"""

# Standard Digital/DualShock RetroPad pass-through remap (device_p1 = "1") for step-pulser train sims
STANDARD_TRAIN_REMAP = """input_libretro_device_p1 = "1"
input_player1_analog_dpad_mode = "0"
"""

DOLPHIN_SHINKANSEN_REMAP = """input_libretro_device_p1 = "1"
input_player1_analog_dpad_mode = "0"
"""

TRAIN_CORE_REMAP_DIRS: tuple[tuple[str, str, str], ...] = (
    ("Mupen64Plus-Next", "Densha de Go! 64 (Japan).rmp", MUPEN64_DENSHA_REMAP),
    ("ParaLLEl N64", "Densha de Go! 64 (Japan).rmp", MUPEN64_DENSHA_REMAP),
    ("Beetle PSX", "Taito-Shinkansen-PS1.rmp", STANDARD_TRAIN_REMAP),
    ("Beetle PSX HW", "Taito-Shinkansen-PS1.rmp", STANDARD_TRAIN_REMAP),
    ("SwanStation", "Taito-Shinkansen-PS1.rmp", STANDARD_TRAIN_REMAP),
    ("PCSX-ReARMed", "Taito-Shinkansen-PS1.rmp", STANDARD_TRAIN_REMAP),
    ("PPSSPP", "Taito-Shinkansen-PSP.rmp", STANDARD_TRAIN_REMAP),
    ("Flycast", "Taito-Shinkansen-Dreamcast.rmp", STANDARD_TRAIN_REMAP),
    ("Beetle Saturn", "Taito-Shinkansen-Saturn.rmp", STANDARD_TRAIN_REMAP),
    ("YabaSanshiro", "Taito-Shinkansen-Saturn.rmp", STANDARD_TRAIN_REMAP),
    ("Yabause", "Taito-Shinkansen-Saturn.rmp", STANDARD_TRAIN_REMAP),
    ("Dolphin", "Taito-Shinkansen-Wii.rmp", DOLPHIN_SHINKANSEN_REMAP),
    ("melonDS", "Taito-Shinkansen-DS.rmp", STANDARD_TRAIN_REMAP),
    ("melonDS DS", "Taito-Shinkansen-DS.rmp", STANDARD_TRAIN_REMAP),
    ("DeSmuME", "Taito-Shinkansen-DS.rmp", STANDARD_TRAIN_REMAP),
    ("LRPS2", "Taito-Shinkansen-PS2.rmp", STANDARD_TRAIN_REMAP),
    ("ARMSX2", "Taito-Shinkansen-PS2.rmp", STANDARD_TRAIN_REMAP),
    ("MAME", "Taito-Shinkansen-Arcade.rmp", STANDARD_TRAIN_REMAP),
)


def default_retroarch_home() -> Path:
    """Return the root RetroArch user directory (containing config/, cores/, autoconfig/)."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "RetroArch"
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        return (Path(appdata) / "RetroArch") if appdata else (Path.home() / "RetroArch")
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else (Path.home() / ".config")
    return base / "retroarch"


def default_retroarch_root() -> Path:
    """Return the RetroArch `config` directory for the current OS."""
    return default_retroarch_home() / "config"


def default_retroarch_autoconfig_root() -> Path:
    """Return the default RetroArch autoconfig directory for the current OS."""
    return default_retroarch_home() / "autoconfig"


def inspect_retroarch_setup() -> dict[str, object]:
    """Read RetroArch joypad driver and installed train-capable core names if accessible."""
    home = default_retroarch_home()
    cfg_path = home / "config" / "retroarch.cfg"
    joypad_driver: str | None = None
    network_cmd: bool | None = None
    if cfg_path.exists():
        for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.startswith("input_joypad_driver"):
                joypad_driver = s.split("=", 1)[1].strip().strip('"')
            elif s.startswith("network_cmd_enable"):
                network_cmd = s.split("=", 1)[1].strip().strip('"').lower() == "true"

    cores_dir = home / "cores"
    train_core_prefixes = (
        "mednafen_psx", "swanstation", "pcsx_rearmed",
        "ppsspp", "mupen64plus_next", "parallel_n64",
        "flycast", "mednafen_saturn", "yabasanshiro", "yabause",
        "dolphin", "melonds", "desmume", "mame", "pcsx2", "armsx2",
    )
    installed_cores: list[str] = []
    if cores_dir.exists():
        for p in sorted(cores_dir.iterdir()):
            if any(p.name.startswith(pref) for pref in train_core_prefixes):
                installed_cores.append(p.name)

    return {
        "home": home,
        "cfg_exists": cfg_path.exists(),
        "joypad_driver": joypad_driver,
        "network_cmd": network_cmd,
        "installed_cores": installed_cores,
    }


def generate_retroarch_files(output_dir: Path) -> list[Path]:
    """Write RetroArch autoconfig (.cfg) and config/remaps (.rmp) files into output_dir."""
    created: list[Path] = []
    files: dict[Path, str] = {
        output_dir / "autoconfig" / "hid" / "Taito-OJD-Xbox.cfg": MACOS_HID_XBOX_CFG,
        output_dir / "autoconfig" / "sdl2" / "Taito-OJD-DualSense.cfg": MACOS_OJD_DUALSENSE_CFG,
        output_dir / "autoconfig" / "sdl2" / "Taito-OJD-Xbox.cfg": MACOS_OJD_XBOX_CFG,
        output_dir / "autoconfig" / "udev" / "Taito-Shinkansen-Virtual.cfg": LINUX_UINPUT_CFG,
    }
    for core_dir, filename, body in TRAIN_CORE_REMAP_DIRS:
        files[output_dir / "config" / "remaps" / core_dir / filename] = body

    for path, content in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        created.append(path)
    return created
