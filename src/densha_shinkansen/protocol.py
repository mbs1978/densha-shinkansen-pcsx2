"""USB packet decoding, notch mapping, step pulsing, and controller models for Taito controllers."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import time

VENDOR_ID = 0x0AE4
PRODUCT_ID = 0x0005
ENDPOINT_IN = 0x81
PACKET_LENGTH = 6

# Control transfer parameters for TCPP-20011 LED panel, 7-segment displays, and rumble
BM_REQUEST_TYPE_OUT = 0x40
B_REQUEST_OUT = 0x09
W_VALUE_OUT = 0x0301
W_INDEX_OUT = 0x0000
OUTPUT_LENGTH = 8

# Exact notch byte values emitted by TAITO_DENSYA_CON_T02 (TCPP-20011)
# and matched by PCSX2's dct02_power() / dct02_brake() tables.
POWER_NOTCHES: tuple[tuple[int, str], ...] = (
    (0x12, "N"),
    (0x24, "P1"),
    (0x36, "P2"),
    (0x48, "P3"),
    (0x5A, "P4"),
    (0x6C, "P5"),
    (0x7E, "P6"),
    (0x90, "P7"),
    (0xA2, "P8"),
    (0xB4, "P9"),
    (0xC6, "P10"),
    (0xD7, "P11"),
    (0xE9, "P12"),
    (0xFB, "P13"),
)

BRAKE_NOTCHES: tuple[tuple[int, str], ...] = (
    (0x1C, "Release"),
    (0x38, "B1"),
    (0x54, "B2"),
    (0x70, "B3"),
    (0x8B, "B4"),
    (0xA7, "B5"),
    (0xC3, "B6"),
    (0xDF, "B7"),
    (0xFB, "EB"),
)

# PCSX2 Type 2 (TCPP-20001 / dct01) notch byte targets: N..P5 (6), Release..B8..EB (10)
TYPE2_POWER_BYTES: tuple[int, ...] = (0x00, 0x33, 0x66, 0x99, 0xCC, 0xFF)
TYPE2_BRAKE_BYTES: tuple[int, ...] = (0x00, 0x1E, 0x3C, 0x5A, 0x78, 0x96, 0xB4, 0xD2, 0xE8, 0xFF)

TRANSITION_BYTE = 0xFF
SCAN_ZERO_BYTE = 0x00

# PCSX2 dct02_brake() upper thresholds (value >= threshold -> notch)
# Note: hardware emits 0xFF briefly between detents; filter_transitions() holds the prior notch.
_PCSX2_BRAKE_THRESHOLDS: tuple[tuple[int, int, str], ...] = (
    (0xF8, 8, "EB"),
    (0xCA, 7, "B7"),
    (0xAE, 6, "B6"),
    (0x92, 5, "B5"),
    (0x76, 4, "B4"),
    (0x5A, 3, "B3"),
    (0x3E, 2, "B2"),
    (0x22, 1, "B1"),
    (0x00, 0, "Release"),
)

# PCSX2 dct02_power() thresholds (value >= threshold -> notch)
_PCSX2_POWER_THRESHOLDS: tuple[tuple[int, int, str], ...] = (
    (0xF7, 13, "P13"),
    (0xE4, 12, "P12"),
    (0xD1, 11, "P11"),
    (0xBE, 10, "P10"),
    (0xAB, 9, "P9"),
    (0x98, 8, "P8"),
    (0x85, 7, "P7"),
    (0x72, 6, "P6"),
    (0x5F, 5, "P5"),
    (0x4C, 4, "P4"),
    (0x39, 3, "P3"),
    (0x26, 2, "P2"),
    (0x13, 1, "P1"),
    (0x00, 0, "N"),
)

# Hardware button bitmasks in byte[4] of TCPP-20011 reports
BUTTON_BITS: tuple[tuple[int, str], ...] = (
    (0x08, "A"),
    (0x04, "B"),
    (0x02, "C"),
    (0x01, "D"),
    (0x10, "Select"),
    (0x20, "Start"),
)

# Hat switch encoding (byte[3] low nibble) -> OJD D-pad controls
HAT_TO_DPAD: dict[int, tuple[str, ...]] = {
    0: ("DpadUp",),
    1: ("DpadUp", "DpadRight"),
    2: ("DpadRight",),
    3: ("DpadDown", "DpadRight"),
    4: ("DpadDown",),
    5: ("DpadDown", "DpadLeft"),
    6: ("DpadLeft",),
    7: ("DpadUp", "DpadLeft"),
    8: (),
}

# Mapping from hardware buttons to OJD standard gamepad buttons
# Matches PCSX2 TrainDevice GenericInputBinding (A=Square/West, B=Cross/South, C=Circle/East, D=Triangle/North).
BUTTON_TO_OJD: dict[str, str] = {
    "A": "West",
    "B": "South",
    "C": "East",
    "D": "North",
    "Select": "Back",
    "Start": "Start",
}


@dataclass(frozen=True, slots=True)
class GamepadSnapshot:
    """Platform-agnostic virtual gamepad state shared across OJD, uinput, ViGEm, and RetroArch UDP."""

    axes: dict[str, float] = field(default_factory=dict)
    buttons: frozenset[str] = field(default_factory=frozenset)
    dpad: tuple[str, ...] = ()

    def to_ojd_frame(self) -> dict[str, object]:
        """Convert to an OpenJoystickDriver SDK Frame payload."""
        frame: dict[str, object] = {"axes": dict(self.axes)}
        if self.buttons:
            frame["buttons"] = sorted(self.buttons)
        if self.dpad:
            frame["dpad"] = list(self.dpad)
        return frame

    def to_libretro_bitmask(self) -> int:
        """Convert digital controls (and >0.5 triggers) to a RetroArch Network Gamepad bitmask."""
        mask = 0
        button_bits = {
            "South": 1 << 0,         # RETRO_DEVICE_ID_JOYPAD_B
            "West": 1 << 1,          # RETRO_DEVICE_ID_JOYPAD_Y
            "Back": 1 << 2,          # RETRO_DEVICE_ID_JOYPAD_SELECT
            "Start": 1 << 3,         # RETRO_DEVICE_ID_JOYPAD_START
            "East": 1 << 8,          # RETRO_DEVICE_ID_JOYPAD_A
            "North": 1 << 9,         # RETRO_DEVICE_ID_JOYPAD_X
            "LeftShoulder": 1 << 10,
            "RightShoulder": 1 << 11,
            "LeftStick": 1 << 14,
            "RightStick": 1 << 15,
        }
        dpad_bits = {
            "DpadUp": 1 << 4,
            "DpadDown": 1 << 5,
            "DpadLeft": 1 << 6,
            "DpadRight": 1 << 7,
        }
        for btn in self.buttons:
            mask |= button_bits.get(btn, 0)
        for d in self.dpad:
            mask |= dpad_bits.get(d, 0)
        if self.axes.get("LeftTrigger", 0.0) >= 0.5:
            mask |= 1 << 12
        if self.axes.get("RightTrigger", 0.0) >= 0.5:
            mask |= 1 << 13
        return mask


def raw_byte_to_norm(raw_byte: int) -> float:
    """Bias slightly (+0.25/255) so 8-bit virtual controllers that truncate float*255 recover the exact byte."""
    return min(1.0, max(0.0, round((raw_byte + 0.25) / 255.0, 6)))


def rescale_notch(index: int, src_max: int, dst_max: int) -> int:
    """Proportionally rescale a 0..src_max notch index into 0..dst_max while preserving 0 and max."""
    if index <= 0 or src_max <= 0 or dst_max <= 0:
        return 0
    if index >= src_max:
        return dst_max
    scaled = round(index * dst_max / src_max)
    return max(1, min(dst_max, scaled))


def shinkansen_power_to_type2_byte(power_index: int) -> int:
    """Map Shinkansen power notch 0..13 onto PCSX2 Type 2 (0..5) byte thresholds."""
    idx = rescale_notch(max(0, power_index), 13, 5)
    return TYPE2_POWER_BYTES[idx]


def shinkansen_brake_to_type2_byte(brake_index: int) -> int:
    """Map Shinkansen brake notch 0..8 (0=Release, 1..7=B1..B7, 8=EB) onto Type 2 (0..9) byte thresholds."""
    if brake_index <= 0:
        return TYPE2_BRAKE_BYTES[0]
    if brake_index >= 8:
        return TYPE2_BRAKE_BYTES[9]
    idx = rescale_notch(brake_index, 7, 8)
    return TYPE2_BRAKE_BYTES[idx]


def _normalize_control(name: str | None) -> tuple[str | None, str | None]:
    if not name:
        return None, None
    if name.startswith("Dpad"):
        return "dpad", name
    return "button", name


@dataclass(frozen=True, slots=True)
class StepperConfig:
    """Configuration for converting absolute Shinkansen levers into step-up/step-down button taps."""

    power_max_notch: int = 5
    brake_max_service_notch: int = 8
    power_up_control: str = "DpadDown"
    power_down_control: str = "DpadUp"
    power_zero_control: str | None = None
    brake_up_control: str = "West"
    brake_down_control: str = "South"
    brake_release_control: str | None = None
    eb_control: str | None = "North"
    hold_eb: bool = False
    pulse_ms: float = 70.0
    gap_ms: float = 65.0


class _PulseQueue:
    """Timed button/D-pad tap queue with configurable pulse width and inter-tap gap."""

    def __init__(self, pulse_ms: float = 40.0, gap_ms: float = 35.0) -> None:
        self.pulse_ms = pulse_ms
        self.gap_ms = gap_ms
        self._queue: deque[str] = deque()
        self._active_control: str | None = None
        self._phase_until: float = 0.0
        self._in_gap: bool = False

    @property
    def has_pending(self) -> bool:
        return self._active_control is not None or self._in_gap or bool(self._queue)

    def append(self, control: str, count: int = 1) -> None:
        for _ in range(max(0, count)):
            self._queue.append(control)

    def cancel_or_append(self, control: str, opposite: str, count: int = 1) -> None:
        """Cancel queued opposite pulses before appending new pulses in the current direction."""
        remaining = max(0, count)
        while remaining > 0 and opposite in self._queue:
            # Remove the most recently queued opposite pulse
            for idx in range(len(self._queue) - 1, -1, -1):
                if self._queue[idx] == opposite:
                    del self._queue[idx]
                    remaining -= 1
                    break
        self.append(control, remaining)

    def clear_queued(self) -> None:
        self._queue.clear()

    def prepend(self, control: str) -> None:
        self._queue.appendleft(control)

    def advance(self, now: float, extra_controls: tuple[str | None, ...] = ()) -> tuple[set[str], set[str]]:
        pulse_s = max(0.01, self.pulse_ms / 1000.0)
        gap_s = max(0.01, self.gap_ms / 1000.0)
        while True:
            if self._active_control is not None:
                if now < self._phase_until:
                    break
                self._active_control = None
                self._in_gap = True
                self._phase_until = now + gap_s
                continue
            if self._in_gap:
                if now < self._phase_until:
                    break
                self._in_gap = False
                continue
            if self._queue:
                self._active_control = self._queue.popleft()
                self._phase_until = now + pulse_s
                continue
            break

        buttons: set[str] = set()
        dpad: set[str] = set()
        for ctrl in (self._active_control, *extra_controls):
            kind, name = _normalize_control(ctrl)
            if kind == "button" and name:
                buttons.add(name)
            elif kind == "dpad" and name:
                dpad.add(name)
        return buttons, dpad


class NotchStepper:
    """Tracks emulated train notches and emits timed button/D-pad pulses when Shinkansen levers move."""

    def __init__(self, config: StepperConfig) -> None:
        self.config = config
        self.current_power: int = 0
        self.current_brake: int = 0
        self.in_eb: bool = False
        self._initialized: bool = False
        self._power_pulses = _PulseQueue(pulse_ms=config.pulse_ms, gap_ms=config.gap_ms)
        self._brake_pulses = _PulseQueue(pulse_ms=config.pulse_ms, gap_ms=config.gap_ms)

    @property
    def has_pending(self) -> bool:
        return self._power_pulses.has_pending or self._brake_pulses.has_pending

    def update_target(self, state: ShinkansenState, now: float | None = None) -> None:
        """Compute notch delta from physical ShinkansenState and enqueue required step pulses."""
        ts = time.monotonic() if now is None else now
        target_power = rescale_notch(max(0, state.power_index), 13, self.config.power_max_notch)
        raw_brake = max(0, state.brake_index)
        target_eb = raw_brake >= 8
        if target_eb:
            target_brake = self.config.brake_max_service_notch
        elif self.config.brake_max_service_notch == 8:
            # Keep B1..B6 1:1 with the handle markings instead of rescale_notch(4, 7, 8) -> 5 skipping 4.
            target_brake = (0, 1, 2, 3, 4, 5, 6, 8)[min(7, raw_brake)]
        else:
            target_brake = rescale_notch(raw_brake, 7, self.config.brake_max_service_notch)

        if not self._initialized:
            self._initialized = True
            self.current_power = target_power
            self.current_brake = target_brake
            self.in_eb = target_eb
            return

        if target_power != self.current_power:
            if target_power == 0 and self.config.power_zero_control and self.current_power > 1:
                self._power_pulses.clear_queued()
                self._power_pulses.append(self.config.power_zero_control)
            elif target_power > self.current_power:
                self._power_pulses.cancel_or_append(
                    self.config.power_up_control,
                    self.config.power_down_control,
                    target_power - self.current_power,
                )
            else:
                self._power_pulses.cancel_or_append(
                    self.config.power_down_control,
                    self.config.power_up_control,
                    self.current_power - target_power,
                )
            self.current_power = target_power

        if target_eb and not self.in_eb:
            self._brake_pulses.clear_queued()
            if self.config.eb_control:
                if not self.config.hold_eb:
                    self._brake_pulses.prepend(self.config.eb_control)
            else:
                steps_needed = (self.config.brake_max_service_notch + 1) - self.current_brake
                self._brake_pulses.append(self.config.brake_up_control, max(1, steps_needed))
            self.current_brake = self.config.brake_max_service_notch
            self.in_eb = True
        elif not target_eb and self.in_eb:
            self.in_eb = False
            self._brake_pulses.clear_queued()
            if target_brake == 0 and self.config.brake_release_control:
                self._brake_pulses.append(self.config.brake_release_control)
            else:
                steps_down = (self.config.brake_max_service_notch + 1) - target_brake
                self._brake_pulses.append(self.config.brake_down_control, max(1, steps_down))
            self.current_brake = target_brake
        elif not target_eb and target_brake != self.current_brake:
            if target_brake == 0 and self.config.brake_release_control and self.current_brake > 1:
                self._brake_pulses.clear_queued()
                self._brake_pulses.append(self.config.brake_release_control)
            elif target_brake > self.current_brake:
                self._brake_pulses.cancel_or_append(
                    self.config.brake_up_control,
                    self.config.brake_down_control,
                    target_brake - self.current_brake,
                )
            else:
                self._brake_pulses.cancel_or_append(
                    self.config.brake_down_control,
                    self.config.brake_up_control,
                    self.current_brake - target_brake,
                )
            self.current_brake = target_brake

        self.advance(ts)

    def advance(self, now: float | None = None) -> tuple[set[str], set[str]]:
        """Advance pulse/gap timers for both levers and return currently pressed (buttons, dpad) sets."""
        ts = time.monotonic() if now is None else now
        p_btns, p_dpad = self._power_pulses.advance(ts)
        extra = (self.config.eb_control if (self.in_eb and self.config.hold_eb) else None,)
        b_btns, b_dpad = self._brake_pulses.advance(ts, extra_controls=extra)
        return p_btns | b_btns, p_dpad | b_dpad


@dataclass(frozen=True, slots=True)
class JetDongleCalibration:
    """Axis/button mapping and calibration for a PS1-to-USB dongle with Taito Jet de Go! (TCPP-20005)."""

    device_name: str = "PS1-to-USB Jet de Go! Dongle"
    vendor_id: int | None = None
    product_id: int | None = None
    roll_axis: str = "x"
    pitch_axis: str = "y"
    throttle_axis: str = "z"
    roll_min: float = -1.0
    roll_center: float = 0.0
    roll_max: float = 1.0
    pitch_min: float = -1.0
    pitch_center: float = 0.0
    pitch_max: float = 1.0
    throttle_min: float = -1.0
    throttle_max: float = 1.0
    invert_roll: bool = False
    invert_pitch: bool = False
    invert_throttle: bool = True
    deadzone: float = 0.06
    button_map: dict[int, str] = field(
        default_factory=lambda: {
            0: "North",         # Triangle (Seatbelts / View)
            1: "East",          # Circle (Throttle + / Confirm)
            2: "South",         # Cross (Brake / Throttle -)
            3: "West",          # Square (Landing Gear)
            4: "LeftShoulder",  # L1 (Flaps / Center)
            5: "RightShoulder", # R1 (Flaps / Center)
            6: "LeftTrigger",   # L2 (Wind indicator)
            7: "RightTrigger",  # R2
            8: "Back",          # Select (Camera)
            9: "Start",         # Start (Pause)
        }
    )

    def normalize_centered(self, value: float, vmin: float, vcenter: float, vmax: float, invert: bool) -> float:
        """Normalize a raw axis reading around center into [-1.0, 1.0] with deadzone."""
        if value >= vcenter:
            span = max(1e-6, vmax - vcenter)
            norm = (value - vcenter) / span
        else:
            span = max(1e-6, vcenter - vmin)
            norm = (value - vcenter) / span
        norm = max(-1.0, min(1.0, norm))
        if invert:
            norm = -norm
        if abs(norm) < self.deadzone:
            return 0.0
        return round(norm, 6)

    def normalize_throttle(self, value: float) -> float:
        """Normalize raw throttle axis into [0.0, 1.0]."""
        span = max(1e-6, self.throttle_max - self.throttle_min)
        norm = (value - self.throttle_min) / span
        norm = max(0.0, min(1.0, norm))
        if self.invert_throttle:
            norm = 1.0 - norm
        return round(norm, 6)


@dataclass(frozen=True, slots=True)
class JetControllerState:
    """Normalized snapshot from a Taito Jet de Go! PS1 controller via USB dongle."""

    roll: float       # -1.0 (left) .. +1.0 (right)
    pitch: float      # -1.0 (push/nose down) .. +1.0 (pull/nose up)
    throttle: float   # 0.0 (idle) .. 1.0 (max thrust)
    buttons: frozenset[str] = field(default_factory=frozenset)
    dpad: frozenset[str] = field(default_factory=frozenset)


class ThrottleStepper:
    """Converts continuous 0..1 Jet de Go! throttle lever into step pulses for PS1/PSP Jet de Go!."""

    def __init__(
        self,
        steps: int = 8,
        up_control: str = "East",
        down_control: str = "South",
        pulse_ms: float = 40.0,
        gap_ms: float = 35.0,
    ) -> None:
        self.steps = max(1, steps)
        self.up_control = up_control
        self.down_control = down_control
        self.current_step: int = 0
        self._initialized = False
        self._pulses = _PulseQueue(pulse_ms=pulse_ms, gap_ms=gap_ms)

    @property
    def has_pending(self) -> bool:
        return self._pulses.has_pending

    def update_target(self, throttle: float, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else now
        target = max(0, min(self.steps, round(max(0.0, min(1.0, throttle)) * self.steps)))
        if not self._initialized:
            self._initialized = True
            self.current_step = target
            return
        if target > self.current_step:
            self._pulses.append(self.up_control, target - self.current_step)
        elif target < self.current_step:
            self._pulses.append(self.down_control, self.current_step - target)
        self.current_step = target
        self.advance(ts)

    def advance(self, now: float | None = None) -> tuple[set[str], set[str]]:
        ts = time.monotonic() if now is None else now
        return self._pulses.advance(ts)


@dataclass(frozen=True, slots=True)
class ShinkansenState:
    """Decoded input snapshot from one 6-byte TCPP-20011 USB interrupt packet."""

    brake_raw: int
    power_raw: int
    pedal_raw: int
    hat_raw: int
    buttons_raw: int
    pad_raw: int
    brake_index: int
    brake_label: str
    power_index: int
    power_label: str
    pedal_pressed: bool
    dpad: tuple[str, ...]
    buttons: tuple[str, ...]

    def to_ojd_frame(
        self,
        axis_mode: str = "triggers",
        pedal_as_c: bool = True,
    ) -> dict[str, object]:
        """Convert this controller snapshot into an OpenJoystickDriver `Frame` payload."""
        snap = self.to_gamepad_snapshot(axis_mode=axis_mode, pedal_as_c=pedal_as_c)
        ordered_buttons = [BUTTON_TO_OJD[b] for b in self.buttons]
        if pedal_as_c and self.pedal_pressed and "East" not in ordered_buttons:
            ordered_buttons.append("East")
        frame: dict[str, object] = {"axes": dict(snap.axes)}
        if ordered_buttons:
            frame["buttons"] = ordered_buttons
        if self.dpad:
            frame["dpad"] = list(self.dpad)
        return frame

    def to_gamepad_snapshot(
        self,
        axis_mode: str = "triggers",
        pedal_as_c: bool = True,
        type2_rescale: bool = False,
    ) -> GamepadSnapshot:
        """Convert this snapshot into a platform-agnostic GamepadSnapshot for native/analog modes."""
        if type2_rescale:
            power_byte = shinkansen_power_to_type2_byte(self.power_index)
            brake_byte = shinkansen_brake_to_type2_byte(self.brake_index)
        else:
            power_byte = self.power_raw
            brake_byte = self.brake_raw

        power_norm = raw_byte_to_norm(power_byte)
        brake_norm = raw_byte_to_norm(brake_byte)

        if axis_mode == "triggers":
            axes = {
                "LeftTrigger": brake_norm,
                "RightTrigger": power_norm,
            }
        elif axis_mode == "sticks":
            axes = {
                "LeftStickY": power_norm,
                "RightStickY": -brake_norm,
            }
        elif axis_mode == "dual-stick-switch":
            # Densha de Go!! Hashirou Yamanote Sen: LeftStickY pulls down (+) for Power, RightStickY pushes up (-) for Brake
            axes = {
                "LeftStickY": round(self.power_index / 13.0, 6) if self.power_index > 0 else 0.0,
                "RightStickY": -round(min(8, self.brake_index) / 8.0, 6) if self.brake_index > 0 else 0.0,
            }
        elif axis_mode == "combined-stick":
            # Single-stick fallback: Power pushes LeftStickY down (+), Brake pushes LeftStickY up (-).
            # Brake takes priority if both levers are engaged simultaneously.
            if self.brake_index > 0:
                axes = {"LeftStickY": -brake_norm}
            elif self.power_index > 0:
                axes = {"LeftStickY": power_norm}
            else:
                axes = {"LeftStickY": 0.0}
        else:
            raise ValueError(f"Unsupported axis_mode: {axis_mode!r}")

        active_buttons = {BUTTON_TO_OJD[b] for b in self.buttons}
        if pedal_as_c and self.pedal_pressed:
            active_buttons.add("East")

        return GamepadSnapshot(
            axes=axes,
            buttons=frozenset(active_buttons),
            dpad=self.dpad,
        )


def decode_power(raw: int) -> tuple[int, str]:
    """Decode raw power byte into (notch_index, label)."""
    if raw == TRANSITION_BYTE:
        return -1, "Transition"
    for threshold, idx, label in _PCSX2_POWER_THRESHOLDS:
        if raw >= threshold:
            return idx, label
    return 0, "N"


def decode_brake(raw: int) -> tuple[int, str]:
    """Decode raw brake byte into (notch_index, label)."""
    if raw == TRANSITION_BYTE:
        return -1, "Transition"
    for threshold, idx, label in _PCSX2_BRAKE_THRESHOLDS:
        if raw >= threshold:
            return idx, label
    return 0, "Release"


class _NotchAxisFilter:
    """Filters 0xFF transition bytes and optional contact bounce for one lever axis."""

    def __init__(
        self,
        fallback_raw: int,
        debounce_ms: float = 0.0,
        bounce_ms: float = 0.0,
        bounce_window_ms: float = 500.0,
    ) -> None:
        self.fallback_raw = fallback_raw
        self.debounce_s = max(0.0, debounce_ms / 1000.0)
        self.bounce_s = max(self.debounce_s, bounce_ms / 1000.0)
        self.bounce_window_s = max(0.0, bounce_window_ms / 1000.0)
        self.committed_raw: int | None = None
        self.pending_raw: int | None = None
        self.pending_since: float = 0.0
        self._last_was_transition: bool = False
        self._bounce_pair: tuple[int, int] | None = None
        self._bounce_until: float = 0.0
        self._prev_committed_raw: int | None = None
        self._last_commit_time: float = float("-inf")

    @property
    def has_pending(self) -> bool:
        return self.pending_raw is not None and not self._last_was_transition

    def _required_dwell(self, candidate: int, now: float) -> float:
        assert self.committed_raw is not None
        pair = (min(self.committed_raw, candidate), max(self.committed_raw, candidate))
        recently_flipped_from_candidate = (
            candidate == self._prev_committed_raw
            and (now - self._last_commit_time) <= self.bounce_window_s
        )
        active_pair_bounce = pair == self._bounce_pair and now <= self._bounce_until
        if recently_flipped_from_candidate or active_pair_bounce:
            return self.bounce_s
        return self.debounce_s

    def _commit(self, raw: int, now: float) -> None:
        self._prev_committed_raw = self.committed_raw
        self.committed_raw = raw
        self._last_commit_time = now
        self.pending_raw = None

    def feed(self, raw: int, now: float) -> int:
        """Process a newly received raw notch byte and return the filtered byte."""
        if raw == TRANSITION_BYTE or raw == SCAN_ZERO_BYTE:
            self._last_was_transition = True
            if self.pending_raw is not None:
                self.pending_since = now
            return self.fallback_raw if self.committed_raw is None else self.committed_raw

        self._last_was_transition = False
        if self.committed_raw is None or self.debounce_s <= 0.0:
            self._commit(raw, now)
            return raw

        if raw == self.committed_raw:
            if self.pending_raw is not None:
                self._bounce_pair = (
                    min(self.committed_raw, self.pending_raw),
                    max(self.committed_raw, self.pending_raw),
                )
                self._bounce_until = now + self.bounce_window_s
                self.pending_raw = None
            return self.committed_raw

        required_s = self._required_dwell(raw, now)
        if required_s > self.debounce_s:
            self._bounce_pair = (min(self.committed_raw, raw), max(self.committed_raw, raw))
            self._bounce_until = now + self.bounce_window_s

        if raw != self.pending_raw:
            self.pending_raw = raw
            self.pending_since = now
        elif (now - self.pending_since) >= required_s:
            self._commit(raw, now)

        return self.committed_raw

    def flush(self, now: float) -> bool:
        """Commit a pending notch if it has stayed settled past its required dwell."""
        if self.committed_raw is None or self.pending_raw is None or self._last_was_transition:
            return False
        required_s = self._required_dwell(self.pending_raw, now)
        if (now - self.pending_since) >= required_s:
            self._commit(self.pending_raw, now)
            return True
        return False


class TransitionFilter:
    """Filters optical 0xFF transition spikes and optional brake/power contact chatter."""

    def __init__(
        self,
        brake_debounce_ms: float = 0.0,
        brake_bounce_ms: float = 0.0,
        power_debounce_ms: float = 0.0,
        bounce_window_ms: float = 500.0,
    ) -> None:
        self._brake = _NotchAxisFilter(
            fallback_raw=0xFB,  # EB
            debounce_ms=brake_debounce_ms,
            bounce_ms=brake_bounce_ms,
            bounce_window_ms=bounce_window_ms,
        )
        self._power = _NotchAxisFilter(
            fallback_raw=0x12,  # N
            debounce_ms=power_debounce_ms,
            bounce_ms=0.0,
            bounce_window_ms=bounce_window_ms,
        )
        self._last_state: ShinkansenState | None = None

    @property
    def has_pending(self) -> bool:
        """Return True if either axis has a pending notch waiting to settle."""
        return self._brake.has_pending or self._power.has_pending

    def _with_notches(self, state: ShinkansenState, brake_raw: int, power_raw: int) -> ShinkansenState:
        if brake_raw == state.brake_raw and power_raw == state.power_raw:
            return state
        brake_idx, brake_label = decode_brake(brake_raw)
        power_idx, power_label = decode_power(power_raw)
        return ShinkansenState(
            brake_raw=brake_raw,
            power_raw=power_raw,
            pedal_raw=state.pedal_raw,
            hat_raw=state.hat_raw,
            buttons_raw=state.buttons_raw,
            pad_raw=state.pad_raw,
            brake_index=brake_idx,
            brake_label=brake_label,
            power_index=power_idx,
            power_label=power_label,
            pedal_pressed=state.pedal_pressed,
            dpad=state.dpad,
            buttons=state.buttons,
        )

    def apply(self, state: ShinkansenState, now: float | None = None) -> ShinkansenState:
        """Filter transition spikes and contact chatter on a newly read ShinkansenState."""
        ts = time.monotonic() if now is None else now
        self._last_state = state
        brake_raw = self._brake.feed(state.brake_raw, ts)
        power_raw = self._power.feed(state.power_raw, ts)
        return self._with_notches(state, brake_raw, power_raw)

    def flush(self, now: float | None = None) -> ShinkansenState | None:
        """Return an updated ShinkansenState if a pending notch finished settling."""
        if self._last_state is None:
            return None
        ts = time.monotonic() if now is None else now
        brake_changed = self._brake.flush(ts)
        power_changed = self._power.flush(ts)
        if not (brake_changed or power_changed):
            return None
        assert self._brake.committed_raw is not None and self._power.committed_raw is not None
        return self._with_notches(
            self._last_state,
            self._brake.committed_raw,
            self._power.committed_raw,
        )


def int_to_bcd_le(value: int) -> bytes:
    """Encode an integer 0..999 as 2-byte little-endian BCD 8421 (e.g. 120 -> b'\\x20\\x01')."""
    clamped = max(0, min(999, int(value)))
    hundreds = clamped // 100
    tens = (clamped % 100) // 10
    ones = clamped % 10
    return bytes([(tens << 4) | ones, hundreds])


def bcd_le_to_int(raw: bytes) -> int:
    """Decode a 2-byte little-endian BCD 8421 value into an integer."""
    if len(raw) < 2:
        raise ValueError(f"Expected 2 bytes, got {len(raw)}")
    low, high = raw[0], raw[1]
    return (high & 0x0F) * 100 + ((low >> 4) & 0x0F) * 10 + (low & 0x0F)


@dataclass(frozen=True, slots=True)
class ShinkansenOutput:
    """8-byte output state for the TCPP-20011 LED panel, 7-segment displays, and handle rumble."""

    left_rumble: bool = False
    right_rumble: bool = False
    door_lamp: bool = False
    limit_approach: int = 0  # 0..10 LEDs above speedometer
    speed_gauge: int = 0     # 0..22 bar LEDs
    speedometer: int = 0     # 0..999 km/h (BCD)
    atc_limit: int = 0       # 0..999 km/h (BCD)

    def to_bytes(self) -> bytes:
        """Serialize to the 8-byte USB control transfer payload."""
        b0 = 0x01 if self.left_rumble else 0x00
        b1 = 0x01 if self.right_rumble else 0x00
        b2 = (0x80 if self.door_lamp else 0x00) | max(0, min(0x0A, self.limit_approach))
        b3 = max(0, min(0x16, self.speed_gauge))
        return bytes([b0, b1, b2, b3]) + int_to_bcd_le(self.speedometer) + int_to_bcd_le(self.atc_limit)

    @classmethod
    def from_bytes(cls, data: bytes) -> ShinkansenOutput:
        """Parse an 8-byte output buffer (such as the game's PS2 EE RAM USBSHINC packet)."""
        if len(data) < OUTPUT_LENGTH:
            raise ValueError(f"Expected at least {OUTPUT_LENGTH} bytes, got {len(data)}")
        b0, b1, b2, b3 = data[:4]
        return cls(
            left_rumble=bool(b0 & 0x01),
            right_rumble=bool(b1 & 0x01),
            door_lamp=bool(b2 & 0x80),
            limit_approach=min(0x0A, b2 & 0x0F),
            speed_gauge=min(0x16, b3),
            speedometer=bcd_le_to_int(data[4:6]),
            atc_limit=bcd_le_to_int(data[6:8]),
        )


def decode_packet(data: bytes) -> ShinkansenState | None:
    """Decode a 6-byte interrupt packet. Returns None for the initial all-zero dummy packet."""
    if len(data) < PACKET_LENGTH:
        raise ValueError(f"Expected at least {PACKET_LENGTH} bytes, got {len(data)}")

    brake_raw, power_raw, pedal_raw, hat_raw, buttons_raw, pad_raw = data[:PACKET_LENGTH]

    # Controller sometimes emits a zeroed packet immediately after interface claim before reporting state.
    if brake_raw == 0 and power_raw == 0 and pedal_raw == 0 and hat_raw == 0 and buttons_raw == 0:
        return None

    brake_idx, brake_label = decode_brake(brake_raw)
    power_idx, power_label = decode_power(power_raw)
    hat_nibble = hat_raw & 0x0F
    dpad = HAT_TO_DPAD.get(hat_nibble, ())
    buttons = tuple(name for mask, name in BUTTON_BITS if buttons_raw & mask)
    pedal_pressed = pedal_raw < 0x80

    return ShinkansenState(
        brake_raw=brake_raw,
        power_raw=power_raw,
        pedal_raw=pedal_raw,
        hat_raw=hat_raw,
        buttons_raw=buttons_raw,
        pad_raw=pad_raw,
        brake_index=brake_idx,
        brake_label=brake_label,
        power_index=power_idx,
        power_label=power_label,
        pedal_pressed=pedal_pressed,
        dpad=dpad,
        buttons=buttons,
    )
