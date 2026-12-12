"""System and game profile definitions for Taito Shinkansen (train) and Jet de Go! (flight) controllers."""

from __future__ import annotations

from dataclasses import dataclass

from .protocol import (
    BUTTON_TO_OJD,
    GamepadSnapshot,
    JetControllerState,
    NotchStepper,
    ShinkansenState,
    StepperConfig,
    ThrottleStepper,
)


@dataclass(frozen=True, slots=True)
class ControllerProfile:
    """Describes how a physical controller maps onto a target emulator, core, or game."""

    id: str
    controller: str  # "shinkansen" | "jet"
    name: str
    system: str
    emulators: str
    games: str
    mode: str  # "native_analog" | "dual_stick" | "step_pulser" | "flight_analog" | "flight_step"
    axis_mode: str = "triggers"
    type2_rescale: bool = False
    enable_pine: bool = False
    enable_retroarch_leds: bool = False
    stepper: StepperConfig | None = None
    retroarch_core: str | None = None
    ojd_persona: str | None = None
    notes: str = ""


TRAIN_PROFILES: tuple[ControllerProfile, ...] = (
    ControllerProfile(
        id="pcsx2-shinkansen",
        controller="shinkansen",
        name="PS2 PCSX2 (Shinkansen Native + PINE LEDs)",
        system="PlayStation 2",
        emulators="PCSX2",
        games="Densha de Go! Shinkansen, Final, Professional 2, Ryojou-hen, Train Simulator: Kyushu Shinkansen",
        mode="native_analog",
        axis_mode="triggers",
        enable_pine=True,
        notes="Set PCSX2 USB Port 1 -> Train Controller -> Shinkansen (Axes Passthrough ON).",
    ),
    ControllerProfile(
        id="pcsx2-type2",
        controller="shinkansen",
        name="PS2 PCSX2 (Type 2 Train Controller)",
        system="PlayStation 2",
        emulators="PCSX2",
        games="Densha de Go! 3 Tsuukin-hen, Train Simulator + Densha de Go! Tokyo Kyukou",
        mode="native_analog",
        axis_mode="triggers",
        type2_rescale=True,
        enable_pine=False,
        notes="Set PCSX2 USB Port 1 -> Train Controller -> Type 2; rescales 14P/9B to 6P/10B.",
    ),
    ControllerProfile(
        id="retroarch-ps1",
        controller="shinkansen",
        name="PS1 RetroArch / DuckStation (Standard Pad Stepper)",
        system="PlayStation 1",
        emulators="RetroArch (Beetle PSX / SwanStation / PCSX ReARMed), DuckStation",
        games="Densha de Go! 1, 2, Nagoya Tetsudou, Pro, Kisha de Go!, The Train",
        mode="step_pulser",
        retroarch_core="Beetle PSX",
        ojd_persona="SDLCompatible",
        enable_retroarch_leds=True,
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",      # Square
            brake_down_control="South",   # Cross
            eb_control="North",           # Triangle
        ),
        notes="D-Pad Down/Up=Power +/-, Square/Cross=Brake +/-, Triangle=EB, Circle/Pedal=Horn.",
    ),
    ControllerProfile(
        id="duckstation-native",
        controller="shinkansen",
        name="PS1 DuckStation (Analog Axis Mode)",
        system="PlayStation 1",
        emulators="DuckStation (Standalone)",
        games="Densha de Go! 1, 2, Nagoya Tetsudou, Pro, Kisha de Go!",
        mode="native_analog",
        axis_mode="triggers",
        notes="Bind LeftTrigger (Brake) & RightTrigger (Power) in DuckStation Densha de Go! Controller.",
    ),
    ControllerProfile(
        id="retroarch-psp",
        controller="shinkansen",
        name="PSP RetroArch / PPSSPP (Train Stepper)",
        system="PlayStation Portable",
        emulators="RetroArch (PPSSPP), PPSSPP Standalone",
        games="Densha de Go! Pocket (Yamanote/Chuo/Osaka/Tokaido), Final, Tokyo Kyukou",
        mode="step_pulser",
        retroarch_core="PPSSPP",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",      # Square
            brake_down_control="South",   # Cross
            eb_control="North",           # Triangle
        ),
        notes="Rescales Shinkansen 14P/9B to PSP 5P/8B+EB. Pedal/C=Circle (Horn).",
    ),
    ControllerProfile(
        id="retroarch-n64",
        controller="shinkansen",
        name="N64 RetroArch (Mupen64Plus-Next / ParaLLEl N64)",
        system="Nintendo 64",
        emulators="RetroArch (Mupen64Plus-Next, ParaLLEl N64)",
        games="Densha de Go! 64",
        mode="step_pulser",
        retroarch_core="Mupen64Plus-Next",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="East",      # N64 A
            brake_down_control="South",   # N64 B
            eb_control="North",           # C-Up / EB remap
        ),
        notes="Use Port 1 Standard Controller in Densha de Go! 64; D-Pad=Power, A/B=Brake, C-Up=EB.",
    ),
    ControllerProfile(
        id="retroarch-dreamcast",
        controller="shinkansen",
        name="Dreamcast RetroArch / Flycast",
        system="Sega Dreamcast",
        emulators="RetroArch (Flycast), Flycast Standalone",
        games="Densha de Go! 2 Kousoku-hen 3000-bandai",
        mode="step_pulser",
        retroarch_core="Flycast",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            power_zero_control="LeftShoulder",
            brake_up_control="West",      # DC X
            brake_down_control="South",   # DC A
            eb_control="North",           # DC Y
        ),
        notes="Works in Dreamcast standard pad mode (L=Coast, X/A=Brake, Y=EB, B=Horn).",
    ),
    ControllerProfile(
        id="retroarch-saturn",
        controller="shinkansen",
        name="Sega Saturn RetroArch (Beetle Saturn / Kronos)",
        system="Sega Saturn",
        emulators="RetroArch (Beetle Saturn, YabaSanshiro, Yabause)",
        games="Densha de Go! EX",
        mode="step_pulser",
        retroarch_core="Beetle Saturn",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
        ),
        notes="Maps Saturn 6-button pad for Densha de Go! EX.",
    ),
    ControllerProfile(
        id="retroarch-wii",
        controller="shinkansen",
        name="Wii RetroArch / Dolphin (Shinkansen EX)",
        system="Nintendo Wii",
        emulators="RetroArch (Dolphin), Dolphin Standalone",
        games="Densha de Go! Shinkansen EX: Sanyou Shinkansen-hen",
        mode="step_pulser",
        retroarch_core="Dolphin",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=13,
            brake_max_service_notch=7,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
        ),
        notes="1:1 13P/7B+EB notch stepping for Wii Classic / Sideways Wiimote control scheme.",
    ),
    ControllerProfile(
        id="retroarch-ds",
        controller="shinkansen",
        name="Nintendo DS RetroArch (melonDS / DeSmuME)",
        system="Nintendo DS",
        emulators="RetroArch (melonDS, melonDS DS, DeSmuME)",
        games="Densha de Go! Tokubetsu-hen: Fukkatsu Shouwa no Yamanotesen",
        mode="step_pulser",
        retroarch_core="melonDS",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
        ),
        notes="Standard DS pad stepping (enable Button Controls in-game).",
    ),
    ControllerProfile(
        id="retroarch-mame",
        controller="shinkansen",
        name="Arcade MAME (Step Inc/Dec Mode)",
        system="Arcade (Taito JC)",
        emulators="RetroArch (MAME), MAME Standalone",
        games="Densha de Go! 1, EX, 2, 2 3000-bandai, 3 Tsuukin-hen",
        mode="step_pulser",
        retroarch_core="MAME",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
        ),
        notes="Bind MAME Tab -> Input (this machine) Throttle/Brake Inc & Dec to these buttons.",
    ),
    ControllerProfile(
        id="retroarch-mame-analog",
        controller="shinkansen",
        name="Arcade MAME (Analog Trigger Axes)",
        system="Arcade (Taito JC)",
        emulators="RetroArch (MAME), MAME Standalone",
        games="Densha de Go! 1, EX, 2, 3 (Analog Brake/Throttle)",
        mode="native_analog",
        axis_mode="triggers",
        retroarch_core="MAME",
        ojd_persona="SDLCompatible",
        notes="Bind LeftTrigger (Brake Analog) & RightTrigger (Throttle) in MAME Tab menu.",
    ),
    ControllerProfile(
        id="retroarch-lrps2",
        controller="shinkansen",
        name="PS2 RetroArch LRPS2 / ARMSX2 / Ongakukan Train Simulator",
        system="PlayStation 2",
        emulators="RetroArch (LRPS2, ARMSX2), PCSX2 DualShock 2 mode",
        games="Train Simulator (Yamanote/Midousuji/Kyushu), Densha de Go! DS2 mode",
        mode="step_pulser",
        retroarch_core="LRPS2",
        ojd_persona="SDLCompatible",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
        ),
        notes="For LRPS2 core or Ongakukan Train Simulator titles using DualShock 2 step controls.",
    ),
    ControllerProfile(
        id="rpcs3-railfan",
        controller="shinkansen",
        name="PS3 RPCS3 (Railfan)",
        system="PlayStation 3",
        emulators="RPCS3",
        games="Railfan (Chuo Line, Keihan, Taiwan High Speed Rail)",
        mode="step_pulser",
        stepper=StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadUp",
            power_down_control="DpadDown",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
        ),
        notes="Maps Railfan DualShock 3 step controls (D-Pad Up/Down=Power, Square/Cross=Brake).",
    ),
    ControllerProfile(
        id="switch-yamanote",
        controller="shinkansen",
        name="Switch / PS4 (Densha de Go!! Hashirou Yamanote Sen)",
        system="Nintendo Switch / PS4 / PC",
        emulators="Ryujinx, Eden, Switch/PS4 Adapters",
        games="Densha de Go!! Hashirou Yamanote Sen",
        mode="dual_stick",
        axis_mode="dual-stick-switch",
        notes="LeftStickY=Power, RightStickY=Brake; matches Standard Two-Handle stick mode.",
    ),
    ControllerProfile(
        id="pc-trainsim",
        controller="shinkansen",
        name="PC Train Simulators (OpenBVE / BVE / JR East / Train Sim World)",
        system="Windows / macOS / Linux PC",
        emulators="OpenBVE, JR East Train Simulator, Train Sim World, Densha de Go! PC",
        games="OpenBVE, BVE Trainsim, JR East Train Simulator, Train Sim World",
        mode="dual_stick",
        axis_mode="sticks",
        notes="Publishes LeftStickY (Power) and RightStickY (Brake) + Pedal=Horn.",
    ),
)

JET_PROFILES: tuple[ControllerProfile, ...] = (
    ControllerProfile(
        id="jet-ps1",
        controller="jet",
        name="PS1 Jet de Go! (RetroArch / DuckStation)",
        system="PlayStation 1",
        emulators="RetroArch (Beetle PSX / SwanStation / PCSX ReARMed), DuckStation",
        games="Jet de Go! Let's Go By Airliner",
        mode="flight_step",
        retroarch_core="Beetle PSX",
        ojd_persona="SDLCompatible",
        notes="Yoke -> LeftStick, Throttle -> stepped Circle/Cross (or RightStickY with --jet-throttle-mode axis).",
    ),
    ControllerProfile(
        id="jet-ps2",
        controller="jet",
        name="PS2 Jet de Go! 2 (PCSX2 / LRPS2)",
        system="PlayStation 2",
        emulators="PCSX2, RetroArch (LRPS2)",
        games="Jet de Go! 2: Let's Go By Airliner",
        mode="flight_analog",
        retroarch_core="LRPS2",
        notes="Yoke -> LeftStickX/Y, Throttle -> RightStickY & Triggers, Gear/Flaps/Seatbelts mapped.",
    ),
    ControllerProfile(
        id="jet-psp",
        controller="jet",
        name="PSP Jet de Go! Pocket (RetroArch / PPSSPP)",
        system="PlayStation Portable",
        emulators="RetroArch (PPSSPP), PPSSPP Standalone",
        games="Jet de Go! Pocket",
        mode="flight_step",
        retroarch_core="PPSSPP",
        ojd_persona="SDLCompatible",
        notes="Yoke -> LeftStick, Throttle -> stepped Circle/Cross, Gear=Square, Seatbelts=Triangle.",
    ),
    ControllerProfile(
        id="flight-sim",
        controller="jet",
        name="Universal Flight Simulators (Pilotwings / Ace Combat / MSFS / X-Plane)",
        system="SNES / N64 / PS1 / PS2 / Dreamcast / PSP / PC / Mac",
        emulators="RetroArch (all flight cores), PCSX2, Dolphin, Flycast, PPSSPP, MSFS, X-Plane, FlightGear",
        games="Pilotwings, Ace Combat, Sky Odyssey, Aerowings, After Burner, FlightGear, X-Plane",
        mode="flight_analog",
        notes="Yoke -> LeftStickX/Y, Throttle -> RightTrigger (and RightStickY), Yaw/Flaps -> L1/R1.",
    ),
)

ALL_PROFILES: tuple[ControllerProfile, ...] = (*TRAIN_PROFILES, *JET_PROFILES)
PROFILE_MAP: dict[str, ControllerProfile] = {p.id: p for p in ALL_PROFILES}

PROFILE_ALIASES: dict[str, str] = {
    "pcsx2": "pcsx2-shinkansen",
    "shinkansen": "pcsx2-shinkansen",
    "type2": "pcsx2-type2",
    "ps1": "retroarch-ps1",
    "retroarch": "retroarch-ps1",
    "beetle-psx": "retroarch-ps1",
    "swanstation": "retroarch-ps1",
    "duckstation": "duckstation-native",
    "psp": "retroarch-psp",
    "ppsspp": "retroarch-psp",
    "n64": "retroarch-n64",
    "mupen64": "retroarch-n64",
    "dreamcast": "retroarch-dreamcast",
    "flycast": "retroarch-dreamcast",
    "saturn": "retroarch-saturn",
    "wii": "retroarch-wii",
    "dolphin": "retroarch-wii",
    "ds": "retroarch-ds",
    "melonds": "retroarch-ds",
    "mame": "retroarch-mame",
    "mame-analog": "retroarch-mame-analog",
    "lrps2": "retroarch-lrps2",
    "railfan": "rpcs3-railfan",
    "ps3": "rpcs3-railfan",
    "switch": "switch-yamanote",
    "yamanote": "switch-yamanote",
    "pc": "pc-trainsim",
    "jet": "jet-ps1",
    "jet1": "jet-ps1",
    "jet2": "jet-ps2",
    "jet-pocket": "jet-psp",
    "flight": "flight-sim",
}


def resolve_profile(name: str) -> ControllerProfile:
    """Resolve a profile ID or short alias to a ControllerProfile."""
    key = name.strip().lower()
    canonical = PROFILE_ALIASES.get(key, key)
    if canonical not in PROFILE_MAP:
        valid = ", ".join(p.id for p in ALL_PROFILES)
        raise ValueError(f"Unknown profile {name!r}. Valid profiles: {valid}")
    return PROFILE_MAP[canonical]


def build_shinkansen_snapshot(
    state: ShinkansenState,
    profile: ControllerProfile,
    *,
    stepper: NotchStepper | None = None,
    axis_mode_override: str | None = None,
    pedal_as_c: bool = True,
    now: float | None = None,
) -> GamepadSnapshot:
    """Convert a ShinkansenState into a GamepadSnapshot according to the selected profile."""
    if profile.mode in ("native_analog", "dual_stick"):
        return state.to_gamepad_snapshot(
            axis_mode=axis_mode_override or profile.axis_mode,
            pedal_as_c=pedal_as_c,
            type2_rescale=profile.type2_rescale,
        )

    if profile.mode == "step_pulser":
        buttons = {BUTTON_TO_OJD[b] for b in state.buttons}
        if pedal_as_c and state.pedal_pressed:
            buttons.add("East")
        dpad = set(state.dpad)
        if stepper is not None:
            step_btns, step_dpad = stepper.advance(now)
            buttons.update(step_btns)
            dpad.update(step_dpad)
        return GamepadSnapshot(axes={}, buttons=frozenset(buttons), dpad=tuple(sorted(dpad)))

    raise ValueError(f"Profile {profile.id!r} is not a Shinkansen train profile.")


def build_jet_snapshot(
    state: JetControllerState,
    profile: ControllerProfile,
    *,
    throttle_stepper: ThrottleStepper | None = None,
    throttle_mode: str = "auto",
    now: float | None = None,
) -> GamepadSnapshot:
    """Convert a JetControllerState into a GamepadSnapshot according to the selected flight profile."""
    effective_mode = throttle_mode
    if effective_mode == "auto":
        effective_mode = "step" if profile.mode == "flight_step" else "axis"

    axes: dict[str, float] = {
        "LeftStickX": state.roll,
        "LeftStickY": state.pitch,
    }
    buttons = set(state.buttons)
    dpad = set(state.dpad)

    if effective_mode == "step" and throttle_stepper is not None:
        step_btns, step_dpad = throttle_stepper.advance(now)
        buttons.update(step_btns)
        dpad.update(step_dpad)
    else:
        axes["RightTrigger"] = state.throttle
        axes["RightStickY"] = round(1.0 - (state.throttle * 2.0), 6)

    return GamepadSnapshot(axes=axes, buttons=frozenset(buttons), dpad=tuple(sorted(dpad)))
