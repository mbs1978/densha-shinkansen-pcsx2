"""USB packet decoding and notch mapping for the Taito Shinkansen controller (0ae4:0005)."""

from __future__ import annotations

from dataclasses import dataclass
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
        # Bias slightly (+0.25/255) so 8-bit virtual controllers that truncate float*255 recover the exact byte.
        power_norm = min(1.0, round((self.power_raw + 0.25) / 255.0, 6))
        brake_norm = min(1.0, round((self.brake_raw + 0.25) / 255.0, 6))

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

        active_buttons = [BUTTON_TO_OJD[b] for b in self.buttons]
        if pedal_as_c and self.pedal_pressed and "East" not in active_buttons:
            active_buttons.append("East")

        frame: dict[str, object] = {"axes": axes}
        if active_buttons:
            frame["buttons"] = active_buttons
        if self.dpad:
            frame["dpad"] = list(self.dpad)
        return frame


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
