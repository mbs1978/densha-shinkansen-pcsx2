"""Cross-platform virtual gamepad backends for macOS (OJD), Linux (/dev/uinput), Windows (ViGEm), and Android/RetroArch UDP."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import socket
import struct
import sys
import time
from typing import Callable, Protocol

from .ojd_client import OJDVirtualGamepad, resolve_token
from .protocol import GamepadSnapshot
from .usb_controller import is_android


class VirtualGamepadBackend(Protocol):
    """Unified context-managed virtual gamepad interface."""

    def open(self) -> None: ...
    def close(self) -> None: ...
    def send_snapshot(self, snapshot: GamepadSnapshot) -> None: ...
    def send_keepalive(self) -> None: ...
    def describe(self) -> str: ...
    def __enter__(self) -> VirtualGamepadBackend: ...
    def __exit__(self, *_: object) -> None: ...


# ---------------------------------------------------------------------------
# macOS OpenJoystickDriver backend
# ---------------------------------------------------------------------------

class OJDBackend:
    """macOS virtual gamepad via OpenJoystickDriver SDK Endpoint."""

    def __init__(
        self,
        token: str | None = None,
        token_name: str = "densha",
        persona: str = "DualSenseCompatible",
        socket_path: str | None = None,
    ) -> None:
        self._token = token
        self._token_name = token_name
        self._persona = persona
        self._socket_path = socket_path
        self._pad: OJDVirtualGamepad | None = None

    def open(self) -> None:
        resolved = resolve_token(self._token)
        self._pad = OJDVirtualGamepad(
            token=resolved,
            token_name=self._token_name,
            persona=self._persona,
            socket_path=self._socket_path,
        )
        self._pad.open()

    def close(self) -> None:
        if self._pad is not None:
            self._pad.close()
            self._pad = None

    def send_snapshot(self, snapshot: GamepadSnapshot) -> None:
        if self._pad is None:
            raise RuntimeError("OJD virtual gamepad is not open")
        self._pad.send_frame(snapshot.to_ojd_frame())

    def send_keepalive(self) -> None:
        if self._pad is not None:
            self._pad.send_keepalive()

    def describe(self) -> str:
        return f"OJD ({self._persona})"

    def __enter__(self) -> OJDBackend:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Linux / rooted Android /dev/uinput backend
# ---------------------------------------------------------------------------

_EV_SYN = 0x00
_EV_KEY = 0x01
_EV_ABS = 0x03
_SYN_REPORT = 0x00
_BUS_USB = 0x03
_BUS_VIRTUAL = 0x06

_ABS_X = 0x00
_ABS_Y = 0x01
_ABS_Z = 0x02
_ABS_RX = 0x03
_ABS_RY = 0x04
_ABS_RZ = 0x05
_ABS_HAT0X = 0x10
_ABS_HAT0Y = 0x11

_BTN_SOUTH = 0x130
_BTN_EAST = 0x131
_BTN_NORTH = 0x133
_BTN_WEST = 0x134
_BTN_TL = 0x136
_BTN_TR = 0x137
_BTN_SELECT = 0x13A
_BTN_START = 0x13B
_BTN_MODE = 0x13C
_BTN_THUMBL = 0x13D
_BTN_THUMBR = 0x13E

_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS


def _ioc(direction: int, type_char: str, nr: int, size: int) -> int:
    return (
        (direction << _IOC_DIRSHIFT)
        | (ord(type_char) << _IOC_TYPESHIFT)
        | (nr << _IOC_NRSHIFT)
        | (size << _IOC_SIZESHIFT)
    )


class _InputID(ctypes.Structure):
    _fields_ = [
        ("bustype", ctypes.c_uint16),
        ("vendor", ctypes.c_uint16),
        ("product", ctypes.c_uint16),
        ("version", ctypes.c_uint16),
    ]


class _UInputSetup(ctypes.Structure):
    _fields_ = [
        ("id", _InputID),
        ("name", ctypes.c_char * 80),
        ("ff_effects_max", ctypes.c_uint32),
    ]


class _InputAbsInfo(ctypes.Structure):
    _fields_ = [
        ("value", ctypes.c_int32),
        ("minimum", ctypes.c_int32),
        ("maximum", ctypes.c_int32),
        ("fuzz", ctypes.c_int32),
        ("flat", ctypes.c_int32),
        ("resolution", ctypes.c_int32),
    ]


class _UInputAbsSetup(ctypes.Structure):
    _fields_ = [
        ("code", ctypes.c_uint16),
        ("pad", ctypes.c_uint16),
        ("absinfo", _InputAbsInfo),
    ]


_UI_DEV_CREATE = _ioc(0, "U", 1, 0)
_UI_DEV_DESTROY = _ioc(0, "U", 2, 0)
_UI_DEV_SETUP = _ioc(1, "U", 3, ctypes.sizeof(_UInputSetup))
_UI_ABS_SETUP = _ioc(1, "U", 4, ctypes.sizeof(_UInputAbsSetup))
_UI_SET_EVBIT = _ioc(1, "U", 100, ctypes.sizeof(ctypes.c_int))
_UI_SET_KEYBIT = _ioc(1, "U", 101, ctypes.sizeof(ctypes.c_int))
_UI_SET_ABSBIT = _ioc(1, "U", 103, ctypes.sizeof(ctypes.c_int))

UINPUT_PERSONAS: dict[str, dict[str, object]] = {
    "linux-gamepad": {
        "name": b"Taito Shinkansen Virtual Gamepad",
        "bustype": _BUS_VIRTUAL,
        "vendor": 0x1209,
        "product": 0x2011,
        "version": 0x0001,
        "buttons": {
            "South": _BTN_SOUTH,
            "East": _BTN_EAST,
            "North": _BTN_NORTH,
            "West": _BTN_WEST,
            "LeftShoulder": _BTN_TL,
            "RightShoulder": _BTN_TR,
            "Back": _BTN_SELECT,
            "Start": _BTN_START,
            "LeftStick": _BTN_THUMBL,
            "RightStick": _BTN_THUMBR,
        },
    },
    "xbox360": {
        "name": b"Microsoft X-Box 360 pad",
        "bustype": _BUS_USB,
        "vendor": 0x045E,
        "product": 0x028E,
        "version": 0x0110,
        "buttons": {
            "South": _BTN_SOUTH,
            "East": _BTN_EAST,
            "West": _BTN_NORTH,
            "North": _BTN_WEST,
            "LeftShoulder": _BTN_TL,
            "RightShoulder": _BTN_TR,
            "Back": _BTN_SELECT,
            "Start": _BTN_START,
            "LeftStick": _BTN_THUMBL,
            "RightStick": _BTN_THUMBR,
        },
    },
}


class UInputError(RuntimeError):
    """Raised when Linux /dev/uinput cannot be opened or configured."""


def _scale_stick(val: float) -> int:
    return max(-32768, min(32767, round(max(-1.0, min(1.0, val)) * 32767)))


def _scale_trigger(val: float) -> int:
    return max(0, min(255, round(max(0.0, min(1.0, val)) * 255)))


class UInputBackend:
    """Pure-Python Linux /dev/uinput virtual gamepad backend."""

    def __init__(
        self,
        persona: str = "linux-gamepad",
        device_path: str = "/dev/uinput",
        settle_seconds: float = 0.15,
        ioctl_fn: Callable[..., object] | None = None,
    ) -> None:
        if persona not in UINPUT_PERSONAS:
            raise ValueError(f"Unsupported uinput persona: {persona!r}")
        self.persona = persona
        self.device_path = device_path
        self.settle_seconds = settle_seconds
        self._ioctl = ioctl_fn
        self._fd: int | None = None
        self._last_axes: dict[int, int] = {}
        self._last_buttons: frozenset[str] = frozenset()
        self._button_map: dict[str, int] = dict(UINPUT_PERSONAS[persona]["buttons"])  # type: ignore[arg-type]

    def open(self) -> None:
        if self._fd is not None:
            return
        if self._ioctl is None:
            import fcntl

            self._ioctl = fcntl.ioctl
        try:
            fd = os.open(self.device_path, os.O_WRONLY | os.O_NONBLOCK)
        except FileNotFoundError as exc:
            raise UInputError(f"{self.device_path} not found. Run: sudo modprobe uinput") from exc
        except PermissionError as exc:
            raise UInputError(
                f"Permission denied opening {self.device_path}. Install udev rules and add user to `input` group."
            ) from exc

        self._fd = fd
        try:
            self._ioctl(fd, _UI_SET_EVBIT, _EV_SYN)
            self._ioctl(fd, _UI_SET_EVBIT, _EV_KEY)
            self._ioctl(fd, _UI_SET_EVBIT, _EV_ABS)

            for key_code in (
                _BTN_SOUTH, _BTN_EAST, _BTN_NORTH, _BTN_WEST,
                _BTN_TL, _BTN_TR, _BTN_SELECT, _BTN_START, _BTN_MODE,
                _BTN_THUMBL, _BTN_THUMBR,
            ):
                self._ioctl(fd, _UI_SET_KEYBIT, key_code)

            axis_specs = (
                (_ABS_X, -32768, 32767),
                (_ABS_Y, -32768, 32767),
                (_ABS_RX, -32768, 32767),
                (_ABS_RY, -32768, 32767),
                (_ABS_Z, 0, 255),
                (_ABS_RZ, 0, 255),
                (_ABS_HAT0X, -1, 1),
                (_ABS_HAT0Y, -1, 1),
            )
            for axis_code, minimum, maximum in axis_specs:
                self._ioctl(fd, _UI_SET_ABSBIT, axis_code)
                abs_setup = _UInputAbsSetup()
                abs_setup.code = axis_code
                abs_setup.absinfo.minimum = minimum
                abs_setup.absinfo.maximum = maximum
                self._ioctl(fd, _UI_ABS_SETUP, abs_setup)

            preset = UINPUT_PERSONAS[self.persona]
            setup = _UInputSetup()
            setup.id.bustype = int(preset["bustype"])  # type: ignore[arg-type]
            setup.id.vendor = int(preset["vendor"])    # type: ignore[arg-type]
            setup.id.product = int(preset["product"])  # type: ignore[arg-type]
            setup.id.version = int(preset["version"])  # type: ignore[arg-type]
            setup.name = bytes(preset["name"])         # type: ignore[arg-type]
            self._ioctl(fd, _UI_DEV_SETUP, setup)
            self._ioctl(fd, _UI_DEV_CREATE)
        except OSError as exc:
            self.close()
            raise UInputError(f"Failed to configure uinput: {exc}") from exc

        if self.settle_seconds > 0:
            time.sleep(self.settle_seconds)

    def close(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        self._last_axes.clear()
        self._last_buttons = frozenset()
        try:
            if self._ioctl is not None:
                self._ioctl(fd, _UI_DEV_DESTROY)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def send_snapshot(self, snapshot: GamepadSnapshot) -> None:
        if self._fd is None:
            raise UInputError("uinput gamepad is not open")

        hat_x = (-1 if "DpadLeft" in snapshot.dpad else 0) + (1 if "DpadRight" in snapshot.dpad else 0)
        hat_y = (-1 if "DpadUp" in snapshot.dpad else 0) + (1 if "DpadDown" in snapshot.dpad else 0)
        axes_now = {
            _ABS_X: _scale_stick(snapshot.axes.get("LeftStickX", 0.0)),
            _ABS_Y: _scale_stick(snapshot.axes.get("LeftStickY", 0.0)),
            _ABS_RX: _scale_stick(snapshot.axes.get("RightStickX", 0.0)),
            _ABS_RY: _scale_stick(snapshot.axes.get("RightStickY", 0.0)),
            _ABS_Z: _scale_trigger(snapshot.axes.get("LeftTrigger", 0.0)),
            _ABS_RZ: _scale_trigger(snapshot.axes.get("RightTrigger", 0.0)),
            _ABS_HAT0X: hat_x,
            _ABS_HAT0Y: hat_y,
        }

        buf = bytearray()
        for code, val in axes_now.items():
            if self._last_axes.get(code) != val:
                buf.extend(struct.pack("<qqHHi", 0, 0, _EV_ABS, code, val))
                self._last_axes[code] = val

        for name, key_code in self._button_map.items():
            pressed = name in snapshot.buttons
            was_pressed = name in self._last_buttons
            if not self._last_axes or pressed != was_pressed:
                buf.extend(struct.pack("<qqHHi", 0, 0, _EV_KEY, key_code, 1 if pressed else 0))

        if not buf:
            return

        buf.extend(struct.pack("<qqHHi", 0, 0, _EV_SYN, _SYN_REPORT, 0))
        os.write(self._fd, bytes(buf))
        self._last_buttons = snapshot.buttons

    def send_keepalive(self) -> None:
        return None

    def describe(self) -> str:
        return f"/dev/uinput ({self.persona})"

    def __enter__(self) -> UInputBackend:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Windows ViGEmBus backend (via vgamepad)
# ---------------------------------------------------------------------------

class ViGEmBackend:
    """Windows virtual Xbox 360 / DualShock 4 gamepad via ViGEmBus (`pip install vgamepad`)."""

    def __init__(self, mode: str = "xbox360") -> None:
        self.mode = mode
        self._pad = None
        self._vg = None

    def open(self) -> None:
        try:
            import vgamepad as vg  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Windows virtual gamepad requires `vgamepad` (with ViGEmBus). Install with: pip install vgamepad"
            ) from exc
        self._vg = vg
        self._pad = vg.VDS4Gamepad() if self.mode == "ds4" else vg.VX360Gamepad()

    def close(self) -> None:
        if self._pad is not None:
            try:
                self._pad.reset()
                self._pad.update()
            except Exception:
                pass
            self._pad = None

    def send_snapshot(self, snapshot: GamepadSnapshot) -> None:
        if self._pad is None or self._vg is None:
            raise RuntimeError("ViGEm gamepad is not open")
        vg = self._vg
        self._pad.reset()

        if self.mode == "ds4":
            btn_map = {
                "South": vg.DS4_BUTTONS.DS4_BUTTON_CROSS,
                "East": vg.DS4_BUTTONS.DS4_BUTTON_CIRCLE,
                "West": vg.DS4_BUTTONS.DS4_BUTTON_SQUARE,
                "North": vg.DS4_BUTTONS.DS4_BUTTON_TRIANGLE,
                "LeftShoulder": vg.DS4_BUTTONS.DS4_BUTTON_SHOULDER_LEFT,
                "RightShoulder": vg.DS4_BUTTONS.DS4_BUTTON_SHOULDER_RIGHT,
                "Back": vg.DS4_BUTTONS.DS4_BUTTON_SHARE,
                "Start": vg.DS4_BUTTONS.DS4_BUTTON_OPTIONS,
                "LeftStick": vg.DS4_BUTTONS.DS4_BUTTON_THUMB_LEFT,
                "RightStick": vg.DS4_BUTTONS.DS4_BUTTON_THUMB_RIGHT,
            }
            for b in snapshot.buttons:
                if b in btn_map:
                    self._pad.press_button(btn_map[b])
            dpad_val = self._ds4_dpad(vg, snapshot.dpad)
            self._pad.directional_pad(dpad_val)
        else:
            btn_map = {
                "South": vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
                "East": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
                "West": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
                "North": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
                "LeftShoulder": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
                "RightShoulder": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
                "Back": vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
                "Start": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
                "LeftStick": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB,
                "RightStick": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB,
                "DpadUp": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
                "DpadDown": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
                "DpadLeft": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
                "DpadRight": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
            }
            for b in (*snapshot.buttons, *snapshot.dpad):
                if b in btn_map:
                    self._pad.press_button(btn_map[b])

        self._pad.left_trigger_float(max(0.0, min(1.0, snapshot.axes.get("LeftTrigger", 0.0))))
        self._pad.right_trigger_float(max(0.0, min(1.0, snapshot.axes.get("RightTrigger", 0.0))))
        self._pad.left_joystick_float(
            x_value_float=max(-1.0, min(1.0, snapshot.axes.get("LeftStickX", 0.0))),
            y_value_float=max(-1.0, min(1.0, -snapshot.axes.get("LeftStickY", 0.0))),
        )
        self._pad.right_joystick_float(
            x_value_float=max(-1.0, min(1.0, snapshot.axes.get("RightStickX", 0.0))),
            y_value_float=max(-1.0, min(1.0, -snapshot.axes.get("RightStickY", 0.0))),
        )
        self._pad.update()

    @staticmethod
    def _ds4_dpad(vg: object, dpad: tuple[str, ...]) -> object:
        dirs = vg.DS4_DPAD_DIRECTIONS  # type: ignore[attr-defined]
        up = "DpadUp" in dpad
        down = "DpadDown" in dpad
        left = "DpadLeft" in dpad
        right = "DpadRight" in dpad
        if up and right:
            return dirs.DS4_BUTTON_DPAD_NORTHEAST
        if up and left:
            return dirs.DS4_BUTTON_DPAD_NORTHWEST
        if down and right:
            return dirs.DS4_BUTTON_DPAD_SOUTHEAST
        if down and left:
            return dirs.DS4_BUTTON_DPAD_SOUTHWEST
        if up:
            return dirs.DS4_BUTTON_DPAD_NORTH
        if down:
            return dirs.DS4_BUTTON_DPAD_SOUTH
        if left:
            return dirs.DS4_BUTTON_DPAD_WEST
        if right:
            return dirs.DS4_BUTTON_DPAD_EAST
        return dirs.DS4_BUTTON_DPAD_NONE

    def send_keepalive(self) -> None:
        return None

    def describe(self) -> str:
        return f"ViGEmBus ({self.mode})"

    def __enter__(self) -> ViGEmBackend:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


# ---------------------------------------------------------------------------
# RetroArch Network Gamepad (Remote RetroPad) UDP backend (Android & LAN)
# ---------------------------------------------------------------------------

class RetroArchUDPBackend:
    """Streams RetroPad bitmasks over UDP (port 55400+) to RetroArch on Android or any OS."""

    def __init__(self, host: str = "127.0.0.1", port: int = 55400) -> None:
        self.host = host
        self.port = port
        self._sock: socket.socket | None = None
        self._last_snapshot = GamepadSnapshot()

    def open(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.sendto(b"0", (self.host, self.port))
            except OSError:
                pass
            finally:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def send_snapshot(self, snapshot: GamepadSnapshot) -> None:
        if self._sock is None:
            raise RuntimeError("RetroArch UDP socket is not open")
        self._last_snapshot = snapshot
        mask = snapshot.to_libretro_bitmask()
        self._sock.sendto(str(mask).encode("ascii"), (self.host, self.port))

    def send_keepalive(self) -> None:
        if self._sock is not None:
            mask = self._last_snapshot.to_libretro_bitmask()
            self._sock.sendto(str(mask).encode("ascii"), (self.host, self.port))

    def describe(self) -> str:
        return f"RetroArch UDP ({self.host}:{self.port})"

    def __enter__(self) -> RetroArchUDPBackend:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


def detect_default_backend() -> str:
    """Choose the default virtual gamepad backend for the current OS."""
    if sys.platform == "darwin":
        return "ojd"
    if sys.platform.startswith("win"):
        return "vigem"
    if is_android():
        return "uinput" if Path("/dev/uinput").exists() and os.access("/dev/uinput", os.W_OK) else "retroarch-udp"
    return "uinput"


def create_virtual_gamepad(
    backend: str = "auto",
    *,
    token: str | None = None,
    token_name: str = "densha",
    persona: str = "DualSenseCompatible",
    socket_path: str | None = None,
    uinput_persona: str = "linux-gamepad",
    uinput_device: str = "/dev/uinput",
    vigem_mode: str = "xbox360",
    retroarch_host: str = "127.0.0.1",
    retroarch_port: int = 55400,
) -> VirtualGamepadBackend:
    """Instantiate the requested virtual gamepad backend."""
    chosen = detect_default_backend() if backend == "auto" else backend
    if chosen == "ojd":
        return OJDBackend(token=token, token_name=token_name, persona=persona, socket_path=socket_path)
    if chosen == "uinput":
        return UInputBackend(persona=uinput_persona, device_path=uinput_device)
    if chosen == "vigem":
        return ViGEmBackend(mode=vigem_mode)
    if chosen == "retroarch-udp":
        return RetroArchUDPBackend(host=retroarch_host, port=retroarch_port)
    raise ValueError(f"Unsupported gamepad backend: {backend!r}")
