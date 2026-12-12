"""RetroArch UDP network-command memory client and PS1 telemetry decoders for TCPP-20011 LEDs.

RetroArch's built-in Network Command Interface listens on UDP port 55355 when
``network_cmd_enable = "true"`` is enabled in ``retroarch.cfg``:

* ``GET_STATUS`` -> ``GET_STATUS PLAYING <system>,<game_name>,crc32=<crc>``
* ``READ_CORE_MEMORY <hex_addr> <len>`` -> ``READ_CORE_MEMORY <hex_addr> <bb>...``
* ``READ_CORE_RAM <hex_offset> <len>`` -> ``READ_CORE_RAM <hex_offset> <bb>...`` (fallback)

Note on PS1 cores: ``Beetle PSX`` / ``Beetle PSX HW`` (``mednafen_psx``) expose PS1
main RAM descriptors unconditionally for ``READ_CORE_MEMORY`` (physical
``0x00000000..0x001FFFFF`` offsets). ``SwanStation`` does not call
``RETRO_ENVIRONMENT_SET_MEMORY_MAPS`` so ``READ_CORE_MEMORY`` fails; on
``SwanStation`` (or ``PCSX ReARMed``), ``READ_CORE_RAM`` only works when
``cheevos_enable = "true"`` (Settings -> Achievements -> ON) in ``retroarch.cfg``.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import socket
import struct
from typing import Callable

from .protocol import ShinkansenOutput

DEFAULT_RETROARCH_CMD_HOST = "127.0.0.1"
DEFAULT_RETROARCH_CMD_PORT = 55355

_SERIAL_CLEAN_RE = re.compile(r"[^a-z0-9]+")


class RetroArchMemError(RuntimeError):
    """Base error raised for RetroArch network-command memory failures."""


class RetroArchMemTimeoutError(RetroArchMemError):
    """Raised when RetroArch does not answer UDP commands (disabled or not running)."""


class RetroArchMemMapError(RetroArchMemError):
    """Raised when the active RetroArch core does not expose core memory reads."""


@dataclass(frozen=True, slots=True)
class RetroArchStatus:
    """Parsed reply from RetroArch's ``GET_STATUS`` UDP command."""

    state: str
    system: str = ""
    game_name: str = ""
    crc32: str = ""

    @property
    def is_active(self) -> bool:
        return self.state in {"PLAYING", "PAUSED"}


@dataclass(frozen=True, slots=True)
class PS1TelemetryProfile:
    """Verified PS1 RAM layout and scaling for a train simulator title."""

    id: str
    title: str
    serials: tuple[str, ...]
    title_keywords: tuple[str, ...]
    speed_addr: int
    speed_kind: str  # "dms_i32" (0.1 m/s) or "q12_ms_i32" (4096 = 1 m/s)
    limit_addr: int | None = None
    limit_kind: str = "i16"
    flags_addr: int | None = None
    driving_mask: int = 0x0010
    doors_open_mask: int = 0x0040
    gauge_max_kmh: int = 130
    notes: str = ""


# Addresses below were verified by static MIPS R3000 disassembly of the boot PS-X EXEs:
# - SLPS_011.50 (Densha de Go!)
# - SLPM_861.42 (Densha de Go! 2)
# - SLPM_863.78 (Densha de Go! Professional Shiyou)
# - SLPM_864.24 (Densha de Go! Nagoya Tetsudou-hen)
# - SLPM_864.49 (Kisha de Go!)
PS1_TELEMETRY_PROFILES: tuple[PS1TelemetryProfile, ...] = (
    PS1TelemetryProfile(
        id="ps1-nagoya",
        title="Densha de Go! Nagoya Tetsudou-hen (Meitetsu)",
        serials=("SLPM-86424",),
        title_keywords=("nagoya", "meitetsu"),
        speed_addr=0x8008C768,
        speed_kind="q12_ms_i32",
        limit_addr=0x800846D8,
        limit_kind="q12_kmh_i32",
        flags_addr=0x8008C774,
        driving_mask=0x0010,
        doors_open_mask=0x0040,
        gauge_max_kmh=130,
        notes="SLPM-86424 (Taito): speed Q12 m/s, ATC limit Q12 km/h (999=off), driving/pause flags.",
    ),
    PS1TelemetryProfile(
        id="ps1-ddgpro",
        title="Densha de Go! Professional Shiyou",
        serials=("SLPM-86378", "SLPM-86705"),
        title_keywords=("professional",),
        speed_addr=0x8005A038,
        speed_kind="q12_ms_i32",
        limit_addr=0x8005A2B8,
        limit_kind="q12_kmh_i32",
        flags_addr=0x8005A03C,
        driving_mask=0x0010,
        doors_open_mask=0x0040,
        gauge_max_kmh=130,
        notes="SLPM-86378 (Taito): speed Q12 m/s, ATC limit Q12 km/h (999=off), driving/pause flags.",
    ),
    PS1TelemetryProfile(
        id="ps1-ddg2",
        title="Densha de Go! 2",
        serials=("SLPM-86142", "SLPM-86141"),
        title_keywords=("densha de go! 2", "densha de go 2", "de go! 2", "de go 2"),
        speed_addr=0x8005DF28,
        speed_kind="q12_ms_i32",
        limit_addr=0x8005E190,
        limit_kind="q12_kmh_i32",
        flags_addr=0x8005DF2C,
        driving_mask=0x0010,
        doors_open_mask=0x0040,
        gauge_max_kmh=160,
        notes="SLPM-86142 (Taito): speed Q12 m/s, ATC limit Q12 km/h (999=off), driving/pause flags.",
    ),
    PS1TelemetryProfile(
        id="ps1-kisha",
        title="Kisha de Go!",
        serials=("SLPM-86449",),
        title_keywords=("kisha de go",),
        speed_addr=0x8005CD28,
        speed_kind="q12_ms_i32",
        limit_addr=0x8005CF8C,
        limit_kind="q12_kmh_i32",
        flags_addr=0x8005CD2C,
        driving_mask=0x0010,
        doors_open_mask=0x0040,
        gauge_max_kmh=130,
        notes="SLPM-86449 (Taito): speed Q12 m/s, ATC limit Q12 km/h (999=off), driving/pause flags.",
    ),
    PS1TelemetryProfile(
        id="ps1-ddg1",
        title="Densha de Go! (PS1)",
        serials=("SLPS-01150", "SLPM-86263", "SLPM-87212"),
        title_keywords=("densha de go",),
        speed_addr=0x800531D0,
        speed_kind="dms_i32",
        limit_addr=0x8005344C,
        limit_kind="dms_i32",
        flags_addr=0x80053604,
        driving_mask=0x0010,
        doors_open_mask=0x0004,
        gauge_max_kmh=130,
        notes="SLPS-01150 (Taito): speed & active limit in 0.1 m/s (388=unrestricted), driving/pause flags.",
    ),
)


def _normalize_match_text(text: str) -> str:
    return _SERIAL_CLEAN_RE.sub("", text.strip().lower())


def match_ps1_game(game_name: str, *, system: str = "") -> PS1TelemetryProfile | None:
    """Match a RetroArch content basename or PS1 disc serial to a telemetry profile.

    Matching checks serials first, then specific sequel/edition keywords before
    falling back to the original ``Densha de Go!`` profile.
    """
    raw = (game_name or "").strip()
    if not raw:
        return None
    norm = _normalize_match_text(raw)
    lowered = raw.lower()

    # Reject obviously non-PlayStation cores when RetroArch tells us the system name.
    sys_norm = _normalize_match_text(system)
    if sys_norm and not any(tok in sys_norm for tok in ("playstation", "psx", "ps1", "duckstation", "swanstation", "pcsx", "mednafen")):
        return None

    for profile in PS1_TELEMETRY_PROFILES:
        for serial in profile.serials:
            if _normalize_match_text(serial) in norm:
                return profile

    for profile in PS1_TELEMETRY_PROFILES:
        for kw in profile.title_keywords:
            if kw in lowered or _normalize_match_text(kw) in norm:
                return profile

    return None


def parse_retroarch_status(reply: str) -> RetroArchStatus:
    """Parse a ``GET_STATUS`` UDP reply string from RetroArch."""
    line = reply.strip()
    if not line.startswith("GET_STATUS"):
        raise RetroArchMemError(f"Unexpected GET_STATUS reply: {reply!r}")
    rest = line[len("GET_STATUS") :].strip()
    if not rest:
        return RetroArchStatus(state="UNKNOWN")
    parts = rest.split(None, 1)
    state = parts[0].upper()
    if len(parts) == 1:
        return RetroArchStatus(state=state)
    payload = parts[1].strip()
    fields = payload.split(",")
    system = fields[0].strip() if len(fields) >= 1 else ""
    crc32 = ""
    if len(fields) >= 2 and fields[-1].strip().lower().startswith("crc32="):
        crc32 = fields[-1].strip().split("=", 1)[1]
        game_name = ",".join(fields[1:-1]).strip()
    else:
        game_name = ",".join(fields[1:]).strip()
    return RetroArchStatus(state=state, system=system, game_name=game_name, crc32=crc32)


def parse_retroarch_memory_reply(reply: str, expected_cmd: str) -> bytes:
    """Parse ``READ_CORE_MEMORY <addr> <bb>...`` (or ``READ_CORE_RAM``) into bytes."""
    line = reply.strip()
    if not line.startswith(expected_cmd):
        raise RetroArchMemError(f"Unexpected {expected_cmd} reply: {reply!r}")
    tokens = line.split()
    if len(tokens) < 3:
        raise RetroArchMemError(f"Truncated {expected_cmd} reply: {reply!r}")
    if tokens[2] == "-1":
        reason = " ".join(tokens[3:]) if len(tokens) > 3 else "read failed"
        raise RetroArchMemMapError(f"{expected_cmd} failed: {reason}")
    try:
        return bytes(int(tok, 16) for tok in tokens[2:])
    except ValueError as exc:
        raise RetroArchMemError(f"Malformed hex bytes in {expected_cmd} reply: {reply!r}") from exc


def raw_speed_to_kmh(raw: int, kind: str) -> int:
    """Convert an extracted raw PS1 speed integer into clamped integer km/h."""
    if raw <= 0:
        return 0
    if kind == "dms_i32":
        # Verified in SLPS-01150 @ 0x8002dd30: (raw * 360) // 1000
        return max(0, min(999, (raw * 360) // 1000))
    if kind == "q12_ms_i32":
        # Verified in SLPM-86142/86378/86424/86449: raw is Q12 m/s (4096 = 1 m/s).
        # raw * 3.6 / 4096 == (raw * 9) / 10240.
        return max(0, min(999, round((raw * 9) / 10240)))
    raise ValueError(f"Unknown PS1 speed kind: {kind!r}")


def raw_limit_to_kmh(raw: int, kind: str) -> int:
    """Convert an extracted raw PS1 speed-limit value into km/h (0 = unrestricted)."""
    if raw <= 0:
        return 0
    if kind in ("i16", "i32"):
        return 0 if raw >= 999 else min(999, int(raw))
    if kind == "dms_i32":
        # SLPS-01150 sets 0x0184 (388 = 139 km/h) when no speed restriction is active.
        if raw >= 380:
            return 0
        return raw_speed_to_kmh(raw, "dms_i32")
    if kind == "q12_kmh_i32":
        kmh = round(raw / 4096)
        return 0 if kmh <= 0 or kmh >= 999 else min(999, kmh)
    raise ValueError(f"Unknown PS1 limit kind: {kind!r}")


def build_ps1_shinkansen_output(
    profile: PS1TelemetryProfile,
    *,
    raw_speed: int,
    raw_limit: int = -1,
    raw_flags: int = 0,
) -> ShinkansenOutput:
    """Map decoded PS1 RAM telemetry values onto ``ShinkansenOutput`` LEDs."""
    speed_kmh = raw_speed_to_kmh(raw_speed, profile.speed_kind)

    decoded_limit = raw_limit_to_kmh(raw_limit, profile.limit_kind) if raw_limit >= 0 else 0
    if decoded_limit > 0:
        atc_limit = decoded_limit
    elif profile.limit_addr is not None and raw_limit > 0:
        # Show the profile's top line/gauge speed when unrestricted (388 dms or 999<<12)
        # so ATC Speed and the approach bar stay active instead of reading 0.
        atc_limit = profile.gauge_max_kmh
    else:
        atc_limit = 0

    # The physical TCPP-20011 22-LED speed bar is printed on a 0..330 km/h scale (15 km/h/LED).
    if speed_kmh <= 0:
        speed_gauge = 0
    else:
        speed_gauge = max(1, min(22, round((speed_kmh / 330) * 22)))

    if atc_limit > 0:
        if speed_kmh >= atc_limit:
            limit_approach = 10
        elif speed_kmh <= 0:
            limit_approach = 0
        else:
            limit_approach = max(1, min(10, round((speed_kmh / atc_limit) * 10)))
    else:
        limit_approach = 0

    if profile.flags_addr is not None:
        driving = bool(raw_flags & profile.driving_mask)
        doors_open = bool(raw_flags & profile.doors_open_mask)
        door_lamp = driving and not doors_open
    else:
        door_lamp = False

    return ShinkansenOutput(
        left_rumble=False,
        right_rumble=False,
        door_lamp=door_lamp,
        limit_approach=limit_approach,
        speed_gauge=speed_gauge,
        speedometer=speed_kmh,
        atc_limit=atc_limit,
    )


class RetroArchMemClient:
    """UDP client for RetroArch's Network Command memory & status interface."""

    def __init__(
        self,
        host: str = DEFAULT_RETROARCH_CMD_HOST,
        port: int = DEFAULT_RETROARCH_CMD_PORT,
        timeout: float = 0.25,
        *,
        transport: Callable[[bytes], bytes] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._transport = transport
        self._sock: socket.socket | None = None
        # Resolved per running core session:
        # ("READ_CORE_MEMORY", 0) -> 0x80xxxxxx directly
        # ("READ_CORE_MEMORY", 0x001FFFFF) -> masked physical PS1 RAM (0x00xxxxxx)
        # ("READ_CORE_RAM", 0x001FFFFF) -> READ_CORE_RAM fallback
        self._mem_strategy: tuple[str, int] | None = None

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def reset_strategy(self) -> None:
        """Forget cached address-mapping mode (e.g. when a new game/core starts)."""
        self._mem_strategy = None

    def __enter__(self) -> RetroArchMemClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _send_command(self, command: str) -> str:
        payload = command.encode("ascii")
        if self._transport is not None:
            raw = self._transport(payload)
            return raw.decode("utf-8", errors="replace")

        if self._sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(self.timeout)
            self._sock = sock
        try:
            self._sock.sendto(payload, (self.host, self.port))
            data, _ = self._sock.recvfrom(4096)
        except TimeoutError as exc:
            raise RetroArchMemTimeoutError(
                f"RetroArch UDP command port {self.host}:{self.port} timed out; "
                "enable network_cmd_enable = \"true\" in retroarch.cfg."
            ) from exc
        except OSError as exc:
            raise RetroArchMemError(f"RetroArch UDP communication failed: {exc}") from exc
        return data.decode("utf-8", errors="replace")

    def get_status(self) -> RetroArchStatus:
        """Query RetroArch status and currently loaded game."""
        return parse_retroarch_status(self._send_command("GET_STATUS"))

    def _try_read(self, cmd: str, addr: int, size: int) -> bytes:
        reply = self._send_command(f"{cmd} {addr:x} {size}")
        data = parse_retroarch_memory_reply(reply, cmd)
        if len(data) < size:
            raise RetroArchMemMapError(f"{cmd} returned {len(data)} bytes for {size}-byte read at 0x{addr:x}")
        return data[:size]

    def read_memory(self, addr: int, size: int) -> bytes:
        """Read ``size`` bytes from PS1 RAM, auto-detecting virtual vs physical mapping."""
        if size <= 0:
            raise ValueError(f"Read size must be positive, got {size}")

        if self._mem_strategy is not None:
            cmd, mask = self._mem_strategy
            effective = addr & mask if mask else addr
            return self._try_read(cmd, effective, size)

        candidates: tuple[tuple[str, int], ...] = (
            ("READ_CORE_MEMORY", 0),
            ("READ_CORE_MEMORY", 0x001FFFFF),
            ("READ_CORE_RAM", 0x001FFFFF),
        )
        last_err: RetroArchMemMapError | None = None
        for cmd, mask in candidates:
            effective = addr & mask if mask else addr
            try:
                data = self._try_read(cmd, effective, size)
            except RetroArchMemMapError as exc:
                last_err = exc
                continue
            self._mem_strategy = (cmd, mask)
            return data

        assert last_err is not None
        raise RetroArchMemMapError(
            f"{last_err}. Active PS1 core does not expose memory maps over RetroArch UDP; "
            "use Beetle PSX / Beetle PSX HW (or turn on Settings -> Achievements if using SwanStation)."
        ) from last_err

    def read_i32(self, addr: int) -> int:
        return struct.unpack("<i", self.read_memory(addr, 4))[0]

    def read_u32(self, addr: int) -> int:
        return struct.unpack("<I", self.read_memory(addr, 4))[0]

    def read_i16(self, addr: int) -> int:
        return struct.unpack("<h", self.read_memory(addr, 2))[0]

    def read_ps1_output(self, profile: PS1TelemetryProfile) -> ShinkansenOutput:
        """Read all telemetry fields for ``profile`` and build ``ShinkansenOutput``."""
        raw_speed = self.read_i32(profile.speed_addr)
        raw_limit = -1
        if profile.limit_addr is not None:
            raw_limit = (
                self.read_i16(profile.limit_addr)
                if profile.limit_kind == "i16"
                else self.read_i32(profile.limit_addr)
            )
        raw_flags = 0
        if profile.flags_addr is not None:
            raw_flags = self.read_u32(profile.flags_addr)
        return build_ps1_shinkansen_output(
            profile,
            raw_speed=raw_speed,
            raw_limit=raw_limit,
            raw_flags=raw_flags,
        )
