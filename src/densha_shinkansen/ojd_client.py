"""OpenJoystickDriver SDK Endpoint client for publishing a virtual gamepad on macOS."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import socket
import subprocess
import threading
from pathlib import Path
from typing import TextIO, cast

DEFAULT_API_VERSION = "openjoystickdriver/v1alpha4"
DEFAULT_TOKEN_PATH = Path.home() / ".config" / "densha-shinkansen" / "ojd_token"
TAITO_TOKEN_PATH = Path.home() / ".config" / "taito-shinkansen" / "ojd_token"


class OJDError(RuntimeError):
    """Raised when OpenJoystickDriver returns an error Status or closes unexpectedly."""


def compute_proof(token: str, nonce: str) -> str:
    """Return the HMAC-SHA256 hex proof required by the OJD endpoint Hello handshake."""
    lines = ["OpenJoystickDriver endpoint hello 1", nonce, "", ""]
    message = "".join(line + "\n" for line in lines)
    key = hashlib.sha256(token.encode("utf-8")).digest()
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()


def resolve_token(cli_token: str | None = None, token_file: Path | None = None) -> str:
    """Resolve an OJD endpoint token from CLI argument, OJD_TOKEN env var, or saved config file."""
    if cli_token:
        return cli_token.strip()
    env_token = os.environ.get("OJD_TOKEN", "").strip()
    if env_token:
        return env_token
    candidates = [token_file] if token_file is not None else [TAITO_TOKEN_PATH, DEFAULT_TOKEN_PATH]
    for candidate in candidates:
        if candidate and candidate.exists():
            saved = candidate.read_text(encoding="utf-8").strip()
            if saved:
                return saved
    raise OJDError(
        "No OpenJoystickDriver token found. Set OJD_TOKEN, pass --token, or save it to "
        f"{DEFAULT_TOKEN_PATH} after running: ojd access grant --token densha --scope control"
    )


def find_ojd_binary() -> str | None:
    """Locate the `ojd` CLI binary on PATH or standard install locations."""
    found = shutil.which("ojd")
    if found:
        return found
    for candidate in (
        "/usr/local/bin/ojd",
        "/opt/homebrew/bin/ojd",
        "/Applications/OpenJoystickDriver.app/Contents/MacOS/ojd",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def query_ojd_access_status() -> dict[str, object]:
    """Run `ojd --json access status` and return the parsed JSON dictionary."""
    ojd = find_ojd_binary()
    if not ojd:
        raise OJDError(
            "Could not find `ojd` CLI. Install OpenJoystickDriver and choose "
            "Settings -> Advanced -> Install Command-Line Tool."
        )
    out = subprocess.check_output([ojd, "--json", "access", "status"], text=True)
    return cast("dict[str, object]", json.loads(out))


def resolve_socket_path(explicit_socket: str | None = None) -> str:
    """Return the OJD endpoint Unix socket path."""
    if explicit_socket:
        return explicit_socket
    status = query_ojd_access_status()
    socket_path = status.get("socketPath")
    if not isinstance(socket_path, str) or not socket_path:
        raise OJDError(
            "OpenJoystickDriver endpoint socket is unavailable. Run `ojd access enable` first."
        )
    return socket_path


class OJDVirtualGamepad:
    """Maintains a live FeedSession on OpenJoystickDriver's SDK Endpoint."""

    def __init__(
        self,
        token: str,
        token_name: str = "densha",
        persona: str = "DualSenseCompatible",
        socket_path: str | None = None,
    ) -> None:
        self.token = token
        self.token_name = token_name
        self.persona = persona
        self.socket_path = socket_path
        self.api_version = DEFAULT_API_VERSION
        self._sock: socket.socket | None = None
        self._reader: TextIO | None = None
        self._send_lock = threading.Lock()
        self._closed = threading.Event()
        self._drained = threading.Event()
        self._error: str | None = None

    def open(self) -> None:
        """Connect to the OJD endpoint, authenticate, and start a virtual gamepad feed."""
        path = resolve_socket_path(self.socket_path)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(path)
        reader = sock.makefile("r", encoding="utf-8")
        self._sock = sock
        self._reader = reader

        challenge = self._read_sync_message(reader)
        server_version = challenge.get("apiVersion")
        if isinstance(server_version, str) and server_version:
            self.api_version = server_version
        nonce = challenge.get("nonce")
        if not isinstance(nonce, str):
            raise OJDError(f"Expected Challenge nonce from OJD endpoint, got: {challenge}")

        self._write_line(
            {
                "apiVersion": self.api_version,
                "kind": "Hello",
                "scopes": ["Control"],
                "tokenName": self.token_name,
                "proof": compute_proof(self.token, nonce),
            }
        )
        welcome = self._read_sync_message(reader)
        if welcome.get("kind") != "Welcome":
            raise OJDError(f"Expected Welcome from OJD endpoint, got: {welcome}")

        self._write_line(
            {
                "apiVersion": self.api_version,
                "kind": "FeedRequest",
                "as": self.persona,
            }
        )
        session = self._read_sync_message(reader)
        if session.get("kind") != "FeedSession":
            raise OJDError(f"Expected FeedSession from OJD endpoint, got: {session}")

        threading.Thread(target=self._reader_loop, args=(reader,), daemon=True).start()

    def _read_sync_message(self, reader: TextIO) -> dict[str, object]:
        line = reader.readline()
        if not line:
            raise OJDError("OJD endpoint closed the connection during handshake.")
        msg = cast("dict[str, object]", json.loads(line))
        if msg.get("kind") == "Status":
            details = msg.get("details")
            extra = f" ({details})" if details else ""
            raise OJDError(f"OJD endpoint error {msg.get('code')}: {msg.get('message')}{extra}")
        return msg

    def _reader_loop(self, reader: TextIO) -> None:
        try:
            for line in reader:
                msg = cast("dict[str, object]", json.loads(line))
                kind = msg.get("kind")
                if kind == "Status":
                    self._error = f"{msg.get('code')}: {msg.get('message')}"
                    break
                if kind == "Drained":
                    self._drained.set()
                    break
        except (OSError, ValueError) as exc:
            self._error = str(exc)
        finally:
            self._closed.set()

    def _write_line(self, payload: dict[str, object]) -> None:
        if not self._sock:
            raise OJDError("OJD socket is not open")
        if self._closed.is_set():
            raise OJDError(f"OJD endpoint closed: {self._error or 'disconnected'}")
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._send_lock:
            self._sock.sendall(raw)

    def send_frame(self, frame_fields: dict[str, object]) -> None:
        """Send a Frame update to the virtual gamepad."""
        self._write_line({"apiVersion": self.api_version, "kind": "Frame", **frame_fields})

    def send_keepalive(self) -> None:
        """Reset OJD's 2-second idle timeout without changing controller state."""
        self._write_line({"apiVersion": self.api_version, "kind": "KeepAlive"})

    def close(self) -> None:
        """Drain pending frames and close the endpoint connection."""
        if self._sock and not self._closed.is_set():
            try:
                self._write_line({"apiVersion": self.api_version, "kind": "Drain"})
                self._drained.wait(timeout=1.0)
            except OSError:
                pass
        if self._reader:
            try:
                self._reader.close()
            except OSError:
                pass
            self._reader = None
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def __enter__(self) -> OJDVirtualGamepad:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
