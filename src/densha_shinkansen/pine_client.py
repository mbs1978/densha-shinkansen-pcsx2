"""PCSX2 PINE IPC client for reading live Shinkansen LED/7-segment/rumble state."""

from __future__ import annotations

import os
import re
import socket
import struct
from dataclasses import dataclass
from pathlib import Path

from .protocol import ShinkansenOutput

PINE_DEFAULT_SLOT = 28011

MSG_READ8 = 0
MSG_READ16 = 1
MSG_READ32 = 2
MSG_READ64 = 3
MSG_VERSION = 8
MSG_TITLE = 0xB
MSG_ID = 0xC
MSG_STATUS = 0xF

IPC_OK = 0
IPC_FAIL = 0xFF

EMU_RUNNING = 0
EMU_PAUSED = 1
EMU_SHUTDOWN = 2


@dataclass(frozen=True, slots=True)
class GameOutputProfile:
    """EE RAM address where a PS2 game stores its TCPP-20011 output packet or telemetry fields."""

    serial: str
    title: str
    output_addr: int
    kind: str = "usbshinc"  # "usbshinc" (8-byte raw USB packet) or "kyushu_fields"


# Verified from each game's EE ELF (USBSHINC SIF RPC 0x40000204 or USBSNCON 0x4000A004).
GAME_PROFILES: dict[str, GameOutputProfile] = {
    "SLPM65039": GameOutputProfile(
        serial="SLPM-65039",
        title="Densha de Go! Shinkansen - San'you Shinkansen-hen (v2.01)",
        output_addr=0x0028F590,
    ),
    "SLPM65590": GameOutputProfile(
        serial="SLPM-65590",
        title="Densha de Go! Final",
        output_addr=0x002C11B8,
    ),
    "SLPM65243": GameOutputProfile(
        serial="SLPM-65243",
        title="Densha de Go! Professional 2 (v2.03)",
        output_addr=0x002D3BB8,
    ),
    "SLPM65148": GameOutputProfile(
        serial="SLPM-65148",
        title="Densha de Go! Ryojou-hen",
        output_addr=0x0024B5B8,
    ),
    "SLPM67006": GameOutputProfile(
        serial="SLPM-67006",
        title="Train Simulator: Kyushu Shinkansen",
        output_addr=0x0019B1C4,
        kind="kyushu_fields",
    ),
}


def build_kyushu_output_bytes(raw: bytes) -> bytes:
    """Convert SLPM-67006 EE telemetry (0x0019B1C4: speed_i32, atc_i32, door_u8) to TCPP-20011 bytes."""
    if len(raw) < 9:
        raise ValueError(f"Expected at least 9 bytes for Kyushu Shinkansen telemetry, got {len(raw)}")
    speed_raw, atc_raw, door_raw = struct.unpack_from("<iiB", raw, 0)
    speed = max(0, min(999, speed_raw))
    atc = max(0, min(999, atc_raw))
    # Matches SLPM_670.06 @ 0x0016bd54..0x0016bde0:
    # speed_gauge = clamp((speed + 14) // 15, 0, 22), limit_approach = clamp(speed - (atc - 10), 0, 10)
    speed_gauge = 0 if speed <= 0 else min(22, (speed + 14) // 15)
    limit_approach = 0 if (speed <= 0 and atc <= 0) else max(0, min(10, speed - (atc - 10)))
    return ShinkansenOutput(
        left_rumble=False,
        right_rumble=False,
        door_lamp=bool(door_raw & 0x01),
        limit_approach=limit_approach,
        speed_gauge=speed_gauge,
        speedometer=speed,
        atc_limit=atc,
    ).to_bytes()


class PINEError(RuntimeError):
    """Raised when PCSX2 PINE communication fails or returns IPC_FAIL."""


def normalize_serial(serial: str) -> str:
    """Normalize a PS2 disc serial like 'SLPM-650.39' or 'SLPM_650.39' to 'SLPM65039'."""
    return re.sub(r"[^A-Z0-9]", "", serial.upper())


def find_game_profile(serial: str) -> GameOutputProfile | None:
    """Return the verified telemetry profile for a PS2 disc serial, if known."""
    return GAME_PROFILES.get(normalize_serial(serial))


def resolve_pine_socket_path(slot: int = PINE_DEFAULT_SLOT, explicit: str | None = None) -> Path:
    """Locate PCSX2's PINE Unix socket path matching PINEServer::Initialize."""
    if explicit:
        return Path(explicit)
    env_override = os.environ.get("PINE_SOCKET", "").strip()
    if env_override:
        return Path(env_override)

    runtime_dir = os.environ.get("TMPDIR") or os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    suffix = "" if slot == PINE_DEFAULT_SLOT else f".{slot}"
    primary = Path(runtime_dir) / f"pcsx2.sock{suffix}"
    if primary.exists():
        return primary
    fallback = Path("/tmp") / f"pcsx2.sock{suffix}"
    if fallback.exists():
        return fallback
    return primary


def read_pcsx2_pine_setting() -> tuple[bool | None, int]:
    """Read EnablePINE and PINESlot from PCSX2.ini across macOS, Linux, and Windows."""
    import sys

    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates.append(Path.home() / "Library" / "Application Support" / "PCSX2" / "inis" / "PCSX2.ini")
    elif sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / "PCSX2" / "inis" / "PCSX2.ini")
        candidates.append(Path.home() / "Documents" / "PCSX2" / "inis" / "PCSX2.ini")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME")
        cfg_root = Path(xdg) if xdg else (Path.home() / ".config")
        candidates.append(cfg_root / "PCSX2" / "inis" / "PCSX2.ini")
        candidates.append(
            Path.home() / ".var" / "app" / "net.pcsx2.PCSX2" / "config" / "PCSX2" / "inis" / "PCSX2.ini"
        )

    ini_path = next((p for p in candidates if p.exists()), None)
    if ini_path is None:
        return None, PINE_DEFAULT_SLOT
    enabled: bool | None = None
    slot = PINE_DEFAULT_SLOT
    for raw_line in ini_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if line.startswith("EnablePINE"):
            val = line.split("=", 1)[1].strip().lower()
            enabled = val == "true"
        elif line.startswith("PINESlot"):
            try:
                slot = int(line.split("=", 1)[1].strip())
            except ValueError:
                pass
    return enabled, slot


class PINEClient:
    """Binary client for PCSX2's PINE IPC Unix socket."""

    def __init__(self, socket_path: Path | None = None, slot: int = PINE_DEFAULT_SLOT, timeout: float = 0.25) -> None:
        self.socket_path = socket_path or resolve_pine_socket_path(slot=slot)
        self.slot = slot
        self.timeout = timeout
        self._sock: socket.socket | None = None

    @property
    def is_connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        if self._sock is not None:
            return
        path = resolve_pine_socket_path(slot=self.slot, explicit=str(self.socket_path) if self.socket_path else None)
        if not path.exists():
            raise PINEError(f"PCSX2 PINE socket not found at {path}")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(str(path))
        self._sock = sock

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> PINEClient:
        self.connect()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        chunks: list[bytes] = []
        remaining = n
        while remaining > 0:
            chunk = self._sock.recv(remaining)
            if not chunk:
                raise PINEError("PCSX2 closed the PINE connection")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _exchange(self, payload: bytes) -> bytes:
        if self._sock is None:
            raise PINEError("PINE client is not connected")
        frame = struct.pack("<I", 4 + len(payload)) + payload
        self._sock.sendall(frame)
        header = self._recv_exact(4)
        (reply_size,) = struct.unpack("<I", header)
        if reply_size < 5:
            raise PINEError(f"Invalid PINE reply size: {reply_size}")
        body = self._recv_exact(reply_size - 4)
        status = body[0]
        if status != IPC_OK:
            raise PINEError(f"PCSX2 PINE returned status 0x{status:02x}")
        return body[1:]

    def status(self) -> int:
        """Return EMU_RUNNING (0), EMU_PAUSED (1), or EMU_SHUTDOWN (2)."""
        res = self._exchange(bytes([MSG_STATUS]))
        return struct.unpack("<I", res[:4])[0]

    def game_id(self) -> str:
        """Return the active PS2 disc serial (e.g. 'SLPM-65039')."""
        res = self._exchange(bytes([MSG_ID]))
        (slen,) = struct.unpack("<I", res[:4])
        return res[4 : 4 + slen].rstrip(b"\x00").decode("ascii", "replace")

    def game_title(self) -> str:
        """Return the active PS2 game title."""
        res = self._exchange(bytes([MSG_TITLE]))
        (slen,) = struct.unpack("<I", res[:4])
        return res[4 : 4 + slen].rstrip(b"\x00").decode("utf-8", "replace")

    def read64(self, addr: int) -> bytes:
        """Read 8 raw bytes from PS2 EE RAM in a single PINE call."""
        return self._exchange(struct.pack("<BI", MSG_READ64, addr))[:8]

    def read_bytes(self, addr: int, length: int) -> bytes:
        """Read arbitrary byte lengths by batching MsgRead64 and MsgRead8 in one round-trip."""
        if length <= 0:
            return b""
        cmds = bytearray()
        offset = 0
        while offset + 8 <= length:
            cmds.extend(struct.pack("<BI", MSG_READ64, addr + offset))
            offset += 8
        while offset < length:
            cmds.extend(struct.pack("<BI", MSG_READ8, addr + offset))
            offset += 1
        return self._exchange(bytes(cmds))[:length]

    def read_output_packet(self, profile: GameOutputProfile) -> bytes:
        """Read and return an 8-byte TCPP-20011 output packet for ``profile``."""
        if profile.kind == "kyushu_fields":
            return build_kyushu_output_bytes(self.read_bytes(profile.output_addr, 9))
        addr = profile.output_addr
        return self.read64(addr) if (addr % 8 == 0) else self.read_bytes(addr, 8)
