"""PCSX2 PINE IPC client for reading live Shinkansen LED/7-segment/rumble state."""

from __future__ import annotations

import os
import re
import socket
import struct
from dataclasses import dataclass
from pathlib import Path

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
    """EE RAM address where a PS2 game stores its 8-byte TCPP-20011 output packet."""

    serial: str
    title: str
    output_addr: int


# Verified from each game's EE ELF (USBSHINC SIF RPC 0x40000204 output buffer).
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
}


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
    """Read EnablePINE and PINESlot from macOS PCSX2.ini if accessible."""
    ini_path = Path.home() / "Library" / "Application Support" / "PCSX2" / "inis" / "PCSX2.ini"
    if not ini_path.exists():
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
