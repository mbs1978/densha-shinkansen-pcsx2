"""Cross-platform PS1-to-USB dongle reader and calibration for the Taito Jet de Go! controller (TCPP-20005)."""

from __future__ import annotations

import ctypes
import ctypes.util
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import threading
import time
from typing import Protocol

from .ojd_client import find_ojd_binary
from .protocol import JetControllerState, JetDongleCalibration

DEFAULT_JET_CALIBRATION_PATH = Path.home() / ".config" / "taito-shinkansen" / "jet_dongle.json"
LEGACY_JET_CALIBRATION_PATH = Path.home() / ".config" / "densha-shinkansen" / "jet_dongle.json"

# HID usages for Generic Desktop (page 0x01)
_HID_PAGE_GENERIC_DESKTOP = 0x01
_HID_PAGE_BUTTON = 0x09
_HID_USAGE_JOYSTICK = 0x04
_HID_USAGE_GAMEPAD = 0x05
_HID_USAGE_MULTI_AXIS = 0x08
_HID_USAGE_X = 0x30
_HID_USAGE_Y = 0x31
_HID_USAGE_Z = 0x32
_HID_USAGE_RX = 0x33
_HID_USAGE_RY = 0x34
_HID_USAGE_RZ = 0x35
_HID_USAGE_SLIDER = 0x36
_HID_USAGE_HAT = 0x39

_USAGE_TO_AXIS = {
    _HID_USAGE_X: "x",
    _HID_USAGE_Y: "y",
    _HID_USAGE_Z: "z",
    _HID_USAGE_RX: "rx",
    _HID_USAGE_RY: "ry",
    _HID_USAGE_RZ: "rz",
    _HID_USAGE_SLIDER: "slider",
}

_HAT_TO_DPAD: dict[int, tuple[str, ...]] = {
    0: ("DpadUp",),
    1: ("DpadUp", "DpadRight"),
    2: ("DpadRight",),
    3: ("DpadDown", "DpadRight"),
    4: ("DpadDown",),
    5: ("DpadDown", "DpadLeft"),
    6: ("DpadLeft",),
    7: ("DpadUp", "DpadLeft"),
}


@dataclass(frozen=True, slots=True)
class DongleDeviceInfo:
    """Metadata describing a detected USB HID / gamepad dongle."""

    identifier: str
    name: str
    vendor_id: int | None = None
    product_id: int | None = None


@dataclass(frozen=True, slots=True)
class RawDongleSample:
    """Normalized raw axes [-1..1], pressed button indices, and D-pad directions from a dongle."""

    axes: dict[str, float] = field(default_factory=dict)
    buttons: frozenset[int] = field(default_factory=frozenset)
    dpad: frozenset[str] = field(default_factory=frozenset)

    def to_jet_state(self, cal: JetDongleCalibration) -> JetControllerState:
        """Apply calibration and button mapping to produce a JetControllerState."""
        raw_roll = self.axes.get(cal.roll_axis, 0.0)
        raw_pitch = self.axes.get(cal.pitch_axis, 0.0)
        raw_throttle = self.axes.get(cal.throttle_axis, 0.0)

        roll = cal.normalize_centered(raw_roll, cal.roll_min, cal.roll_center, cal.roll_max, cal.invert_roll)
        pitch = cal.normalize_centered(raw_pitch, cal.pitch_min, cal.pitch_center, cal.pitch_max, cal.invert_pitch)
        throttle = cal.normalize_throttle(raw_throttle)

        mapped_buttons = {cal.button_map[idx] for idx in self.buttons if idx in cal.button_map}
        return JetControllerState(
            roll=roll,
            pitch=pitch,
            throttle=throttle,
            buttons=frozenset(mapped_buttons),
            dpad=self.dpad,
        )


class DongleReader(Protocol):
    """Protocol implemented by OS-specific PS1-to-USB dongle readers."""

    def open(self) -> None: ...
    def close(self) -> None: ...
    def poll(self) -> RawDongleSample | None: ...
    @property
    def device_info(self) -> DongleDeviceInfo: ...


def save_jet_calibration(cal: JetDongleCalibration, path: Path | None = None) -> Path:
    """Save Jet de Go! dongle calibration JSON to disk."""
    target = path or DEFAULT_JET_CALIBRATION_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(cal)
    payload["button_map"] = {str(k): v for k, v in cal.button_map.items()}
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return target


def load_jet_calibration(path: Path | None = None) -> JetDongleCalibration:
    """Load saved Jet de Go! dongle calibration, falling back to sensible defaults."""
    candidates = [path] if path else [DEFAULT_JET_CALIBRATION_PATH, LEGACY_JET_CALIBRATION_PATH]
    for candidate in candidates:
        if candidate and candidate.exists():
            data = json.loads(candidate.read_text(encoding="utf-8"))
            raw_bmap = data.get("button_map", {})
            bmap = {int(k): str(v) for k, v in raw_bmap.items()} if raw_bmap else JetDongleCalibration().button_map
            return JetDongleCalibration(
                device_name=str(data.get("device_name", "PS1-to-USB Jet de Go! Dongle")),
                vendor_id=data.get("vendor_id"),
                product_id=data.get("product_id"),
                roll_axis=str(data.get("roll_axis", "x")),
                pitch_axis=str(data.get("pitch_axis", "y")),
                throttle_axis=str(data.get("throttle_axis", "z")),
                roll_min=float(data.get("roll_min", -1.0)),
                roll_center=float(data.get("roll_center", 0.0)),
                roll_max=float(data.get("roll_max", 1.0)),
                pitch_min=float(data.get("pitch_min", -1.0)),
                pitch_center=float(data.get("pitch_center", 0.0)),
                pitch_max=float(data.get("pitch_max", 1.0)),
                throttle_min=float(data.get("throttle_min", -1.0)),
                throttle_max=float(data.get("throttle_max", 1.0)),
                invert_roll=bool(data.get("invert_roll", False)),
                invert_pitch=bool(data.get("invert_pitch", False)),
                invert_throttle=bool(data.get("invert_throttle", True)),
                deadzone=float(data.get("deadzone", 0.06)),
                button_map=bmap,
            )
    return JetDongleCalibration()


# ---------------------------------------------------------------------------
# macOS IOKit HID reader (pure ctypes, zero pip dependencies)
# ---------------------------------------------------------------------------

_OJD_BUTTON_INDEX: dict[str, int] = {
    "North": 0,
    "East": 1,
    "South": 2,
    "West": 3,
    "LeftShoulder": 4,
    "RightShoulder": 5,
    "LeftTrigger": 6,
    "RightTrigger": 7,
    "Back": 8,
    "Start": 9,
    "LeftStickClick": 10,
    "RightStickClick": 11,
    "Guide": 12,
}

_OJD_HAT_MAP: dict[str, tuple[str, ...]] = {
    "Neutral": (),
    "Up": ("DpadUp",),
    "North": ("DpadUp",),
    "UpRight": ("DpadUp", "DpadRight"),
    "NorthEast": ("DpadUp", "DpadRight"),
    "Right": ("DpadRight",),
    "East": ("DpadRight",),
    "DownRight": ("DpadDown", "DpadRight"),
    "SouthEast": ("DpadDown", "DpadRight"),
    "Down": ("DpadDown",),
    "South": ("DpadDown",),
    "DownLeft": ("DpadDown", "DpadLeft"),
    "SouthWest": ("DpadDown", "DpadLeft"),
    "Left": ("DpadLeft",),
    "West": ("DpadLeft",),
    "UpLeft": ("DpadUp", "DpadLeft"),
    "NorthWest": ("DpadUp", "DpadLeft"),
}


def parse_ojd_watch_line(line: str) -> RawDongleSample | None:
    """Parse one `ojd --json controller watch` JSON line into a RawDongleSample."""
    line = line.strip()
    if not line:
        return None
    msg = json.loads(line)
    if msg.get("kind") != "ControllerState":
        return None
    inp = msg.get("input") or {}
    ls = inp.get("leftStick") or {}
    rs = inp.get("rightStick") or {}

    def norm_i16(v: object) -> float:
        val = int(v or 0)
        return round(max(-1.0, min(1.0, val / 32767.0)), 6)

    axes: dict[str, float] = {
        "x": norm_i16(ls.get("x")),
        "y": norm_i16(ls.get("y")),
        "z": norm_i16(rs.get("x")),
        "rz": norm_i16(rs.get("y")),
    }
    if "leftTrigger" in inp:
        axes["lt"] = round(max(0.0, min(1.0, int(inp.get("leftTrigger") or 0) / 255.0)), 6)
    if "rightTrigger" in inp:
        axes["rt"] = round(max(0.0, min(1.0, int(inp.get("rightTrigger") or 0) / 255.0)), 6)

    buttons = frozenset(_OJD_BUTTON_INDEX[b] for b in (inp.get("pressed") or []) if b in _OJD_BUTTON_INDEX)
    hat_str = str(inp.get("hat", "Neutral"))
    dpad = frozenset(_OJD_HAT_MAP.get(hat_str, ()))
    return RawDongleSample(axes=axes, buttons=buttons, dpad=dpad)


class _DarwinOJDWatchReader:
    """Reads a controller via `ojd --json controller watch` when OJD already owns it exclusively."""

    def __init__(self, vid: int, pid: int, name: str, controller_id: str | None = None) -> None:
        self.vid = vid
        self.pid = pid
        self.controller_id = controller_id
        self._info = DongleDeviceInfo(
            identifier=f"ojd:{vid:04x}:{pid:04x}",
            name=name,
            vendor_id=vid,
            product_id=pid,
        )
        self._proc: subprocess.Popen[str] | None = None
        self._thread: threading.Thread | None = None
        self._latest: RawDongleSample | None = None
        self._lock = threading.Lock()

    @property
    def device_info(self) -> DongleDeviceInfo:
        return self._info

    def open(self) -> None:
        ojd = find_ojd_binary()
        if not ojd:
            raise RuntimeError("`ojd` CLI not found for reading OJD-owned controller.")
        target = self.controller_id or f"{self.vid:04x}:{self.pid:04x}"
        self._proc = subprocess.Popen(
            [ojd, "--json", "controller", "watch", target],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._thread.start()
        # Wait briefly for initial ControllerState line
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            with self._lock:
                if self._latest is not None:
                    return
            if self._proc.poll() is not None:
                err = self._proc.stderr.read().strip() if self._proc.stderr else ""
                raise RuntimeError(f"ojd controller watch exited early: {err or self._proc.returncode}")
            time.sleep(0.02)

    def _reader_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            try:
                sample = parse_ojd_watch_line(line)
            except ValueError:
                sample = None
            if sample is not None:
                with self._lock:
                    self._latest = sample

    def poll(self) -> RawDongleSample | None:
        with self._lock:
            return self._latest

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


# Standard console controllers and OJD virtual personas excluded from automatic PS1-to-USB dongle discovery
# unless explicitly selected via --dongle-vid / --dongle-pid or saved in calibration.
_EXCLUDED_AUTO_DONGLE_IDS: frozenset[tuple[int, int]] = frozenset({
    (0x0AE4, 0x0005),  # Taito Shinkansen controller
    (0x1209, 0x4A4F),  # OpenJoystickDriver Generic virtual gamepad
    (0x045E, 0x028E),  # Xbox 360 wired / virtual
    (0x045E, 0x02D1),  # Xbox One wired
    (0x045E, 0x02DD),  # Xbox One 2015
    (0x045E, 0x02E0),  # Xbox One S Bluetooth
    (0x045E, 0x02EA),  # Xbox One S USB
    (0x045E, 0x02FD),  # Xbox One S Bluetooth (newer FW)
    (0x045E, 0x0B12),  # Xbox Series X|S USB
    (0x045E, 0x0B13),  # Xbox Series X|S Bluetooth / OJD SDLCompatible
    (0x054C, 0x05C4),  # DualShock 4 v1
    (0x054C, 0x09CC),  # DualShock 4 v2 / OJD InControlCompatible
    (0x054C, 0x0CE6),  # DualSense / OJD DualSenseCompatible
    (0x054C, 0x0DF2),  # DualSense Edge
    (0x057E, 0x2009),  # Nintendo Switch Pro Controller
})


def is_excluded_auto_dongle(vid: int | None, pid: int | None, name: str) -> bool:
    """Return True if this device should not be auto-selected as a PS1-to-USB dongle."""
    lower = name.lower()
    if "openjoystickdriver" in lower or "xbox" in lower or "dualsense" in lower or "dualshock" in lower:
        return True
    if vid is not None and pid is not None and (vid, pid) in _EXCLUDED_AUTO_DONGLE_IDS:
        return True
    return False


class _DarwinIOKitReader:
    """Reads any USB HID Joystick/Gamepad on macOS via IOKit, falling back to `ojd controller watch` if OJD holds it."""

    def __init__(self, vendor_id: int | None = None, product_id: int | None = None) -> None:
        self.filter_vid = vendor_id
        self.filter_pid = product_id
        self._iokit = None
        self._cf = None
        self._mgr: int | None = None
        self._device: int | None = None
        self._device_opened: bool = False
        self._ojd_fallback: _DarwinOJDWatchReader | None = None
        self._elements: list[tuple[int, int, int, int, int]] = []
        self._info = DongleDeviceInfo(identifier="darwin:hid", name="macOS HID Gamepad")

    @property
    def device_info(self) -> DongleDeviceInfo:
        return self._info

    def _load_libs(self) -> tuple[ctypes.CDLL, ctypes.CDLL]:
        iokit_path = ctypes.util.find_library("IOKit")
        cf_path = ctypes.util.find_library("CoreFoundation")
        if not iokit_path or not cf_path:
            raise RuntimeError("macOS IOKit / CoreFoundation frameworks not found.")
        iokit = ctypes.CDLL(iokit_path)
        cf = ctypes.CDLL(cf_path)

        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFSetGetCount.argtypes = [ctypes.c_void_p]
        cf.CFSetGetCount.restype = ctypes.c_long
        cf.CFSetGetValues.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        cf.CFSetGetValues.restype = None
        cf.CFArrayCreate.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_long, ctypes.c_void_p]
        cf.CFArrayCreate.restype = ctypes.c_void_p
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFDictionaryCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFNumberCreate.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p]
        cf.CFNumberCreate.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFNumberGetValue.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p]
        cf.CFNumberGetValue.restype = ctypes.c_bool

        iokit.IOHIDManagerCreate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        iokit.IOHIDManagerCreate.restype = ctypes.c_void_p
        iokit.IOHIDManagerSetDeviceMatchingMultiple.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        iokit.IOHIDManagerSetDeviceMatchingMultiple.restype = None
        iokit.IOHIDManagerCopyDevices.argtypes = [ctypes.c_void_p]
        iokit.IOHIDManagerCopyDevices.restype = ctypes.c_void_p

        iokit.IOHIDDeviceOpen.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        iokit.IOHIDDeviceOpen.restype = ctypes.c_int32
        iokit.IOHIDDeviceClose.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        iokit.IOHIDDeviceClose.restype = ctypes.c_int32
        iokit.IOHIDDeviceGetProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        iokit.IOHIDDeviceGetProperty.restype = ctypes.c_void_p
        iokit.IOHIDDeviceCopyMatchingElements.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
        iokit.IOHIDDeviceCopyMatchingElements.restype = ctypes.c_void_p
        iokit.IOHIDDeviceGetValue.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        iokit.IOHIDDeviceGetValue.restype = ctypes.c_int32

        iokit.IOHIDElementGetUsagePage.argtypes = [ctypes.c_void_p]
        iokit.IOHIDElementGetUsagePage.restype = ctypes.c_uint32
        iokit.IOHIDElementGetUsage.argtypes = [ctypes.c_void_p]
        iokit.IOHIDElementGetUsage.restype = ctypes.c_uint32
        iokit.IOHIDElementGetLogicalMin.argtypes = [ctypes.c_void_p]
        iokit.IOHIDElementGetLogicalMin.restype = ctypes.c_long
        iokit.IOHIDElementGetLogicalMax.argtypes = [ctypes.c_void_p]
        iokit.IOHIDElementGetLogicalMax.restype = ctypes.c_long
        iokit.IOHIDValueGetIntegerValue.argtypes = [ctypes.c_void_p]
        iokit.IOHIDValueGetIntegerValue.restype = ctypes.c_long

        return iokit, cf

    def _cf_str(self, cf: ctypes.CDLL, text: str) -> int:
        return int(cf.CFStringCreateWithCString(None, text.encode("utf-8"), 0x08000100))

    def _build_gamepad_matching_array(self, cf: ctypes.CDLL) -> int:
        k_page = self._cf_str(cf, "DeviceUsagePage")
        k_usage = self._cf_str(cf, "DeviceUsage")
        v_page = int(cf.CFNumberCreate(None, 3, ctypes.byref(ctypes.c_int32(_HID_PAGE_GENERIC_DESKTOP))))
        key_cb = ctypes.addressof(ctypes.c_void_p.in_dll(cf, "kCFTypeDictionaryKeyCallBacks"))
        val_cb = ctypes.addressof(ctypes.c_void_p.in_dll(cf, "kCFTypeDictionaryValueCallBacks"))
        arr_cb = ctypes.addressof(ctypes.c_void_p.in_dll(cf, "kCFTypeArrayCallBacks"))
        dicts: list[int] = []
        v_usages: list[int] = []
        try:
            for u in (_HID_USAGE_JOYSTICK, _HID_USAGE_GAMEPAD, _HID_USAGE_MULTI_AXIS):
                v_u = int(cf.CFNumberCreate(None, 3, ctypes.byref(ctypes.c_int32(u))))
                v_usages.append(v_u)
                keys = (ctypes.c_void_p * 2)(k_page, k_usage)
                vals = (ctypes.c_void_p * 2)(v_page, v_u)
                dicts.append(int(cf.CFDictionaryCreate(None, keys, vals, 2, key_cb, val_cb)))
            arr = (ctypes.c_void_p * len(dicts))(*dicts)
            return int(cf.CFArrayCreate(None, arr, len(dicts), arr_cb))
        finally:
            cf.CFRelease(k_page)
            cf.CFRelease(k_usage)
            cf.CFRelease(v_page)
            for v_u in v_usages:
                cf.CFRelease(v_u)
            for d in dicts:
                cf.CFRelease(d)

    def _get_prop_int(self, iokit: ctypes.CDLL, cf: ctypes.CDLL, dev: int, key: str) -> int | None:
        k = self._cf_str(cf, key)
        try:
            ref = iokit.IOHIDDeviceGetProperty(dev, k)
            if not ref:
                return None
            out = ctypes.c_int64()
            if cf.CFNumberGetValue(ref, 4, ctypes.byref(out)):  # kCFNumberSInt64Type = 4
                return int(out.value)
            return None
        finally:
            cf.CFRelease(k)

    def _get_prop_str(self, iokit: ctypes.CDLL, cf: ctypes.CDLL, dev: int, key: str) -> str | None:
        k = self._cf_str(cf, key)
        try:
            ref = iokit.IOHIDDeviceGetProperty(dev, k)
            if not ref:
                return None
            buf = ctypes.create_string_buffer(256)
            if cf.CFStringGetCString(ref, buf, 256, 0x08000100):
                return buf.value.decode("utf-8", "replace")
            return None
        finally:
            cf.CFRelease(k)

    def open(self) -> None:
        iokit, cf = self._load_libs()
        self._iokit, self._cf = iokit, cf
        mgr = iokit.IOHIDManagerCreate(None, 0)
        if not mgr:
            raise RuntimeError("Failed to create IOHIDManager")
        match_arr = self._build_gamepad_matching_array(cf)
        try:
            iokit.IOHIDManagerSetDeviceMatchingMultiple(mgr, match_arr)
        finally:
            cf.CFRelease(match_arr)
        self._mgr = mgr

        dev_set = iokit.IOHIDManagerCopyDevices(mgr)
        if not dev_set:
            self.close()
            raise RuntimeError("No HID gamepad/dongle devices detected on macOS.")
        try:
            count = cf.CFSetGetCount(dev_set)
            if count <= 0:
                raise RuntimeError("No HID gamepad/dongle devices detected on macOS.")
            arr = (ctypes.c_void_p * count)()
            cf.CFSetGetValues(dev_set, arr)

            candidates: list[tuple[int, int | None, int | None, str]] = []
            for raw_ptr in arr:
                dev = int(raw_ptr)
                vid = self._get_prop_int(iokit, cf, dev, "VendorID")
                pid = self._get_prop_int(iokit, cf, dev, "ProductID")
                name = self._get_prop_str(iokit, cf, dev, "Product") or "USB Gamepad"
                if self.filter_vid is not None and vid != self.filter_vid:
                    continue
                if self.filter_pid is not None and pid != self.filter_pid:
                    continue
                if self.filter_vid is None and self.filter_pid is None and is_excluded_auto_dongle(vid, pid, name):
                    continue
                candidates.append((dev, vid, pid, name))

            if not candidates:
                raise RuntimeError(
                    "No PS1-to-USB gamepad dongle found on macOS (standard Xbox/PlayStation/Switch controllers are ignored). "
                    "Plug in your PS1-to-USB adapter or pass --dongle-vid / --dongle-pid explicitly."
                )

            dev, vid, pid, name = candidates[0]

            rc = iokit.IOHIDDeviceOpen(dev, 0)
            if rc != 0:
                ojd_id = (
                    self._find_ojd_exclusive_id(vid, pid)
                    if (rc == -536870203 and vid is not None and pid is not None)
                    else None
                )
                if ojd_id is not None:
                    self.close()
                    fallback = _DarwinOJDWatchReader(vid, pid, name, controller_id=ojd_id)
                    fallback.open()
                    self._ojd_fallback = fallback
                    self._info = fallback.device_info
                    return
                self.close()
                if rc == -536870203:
                    raise RuntimeError(
                        f"'{name}' ({vid or 0:04x}:{pid or 0:04x}) is open exclusively by another app or blocked by macOS [-536870203]. "
                        "Close other game/emulator apps using it, or grant Input Monitoring in System Settings -> Privacy & Security."
                    )
                raise RuntimeError(f"IOHIDDeviceOpen failed ({rc}) for '{name}'.")

            self._device = dev
            self._device_opened = True
            self._info = DongleDeviceInfo(
                identifier=f"darwin:{vid or 0:04x}:{pid or 0:04x}",
                name=name,
                vendor_id=vid,
                product_id=pid,
            )

            elems_ref = iokit.IOHIDDeviceCopyMatchingElements(dev, None, 0)
            if elems_ref:
                try:
                    ecount = cf.CFArrayGetCount(elems_ref)
                    for idx in range(ecount):
                        el = int(cf.CFArrayGetValueAtIndex(elems_ref, idx))
                        up = int(iokit.IOHIDElementGetUsagePage(el))
                        u = int(iokit.IOHIDElementGetUsage(el))
                        lmin = int(iokit.IOHIDElementGetLogicalMin(el))
                        lmax = int(iokit.IOHIDElementGetLogicalMax(el))
                        if (up == _HID_PAGE_GENERIC_DESKTOP and (u in _USAGE_TO_AXIS or u == _HID_USAGE_HAT)) or (
                            up == _HID_PAGE_BUTTON and u >= 1
                        ):
                            self._elements.append((el, up, u, lmin, lmax))
                finally:
                    cf.CFRelease(elems_ref)
        finally:
            cf.CFRelease(dev_set)

    @staticmethod
    def _find_ojd_exclusive_id(vid: int, pid: int) -> str | None:
        ojd = find_ojd_binary()
        if not ojd:
            return None
        try:
            out = subprocess.check_output([ojd, "--json", "controller", "list"], text=True, stderr=subprocess.DEVNULL)
            data = json.loads(out)
            for item in data.get("items", []):
                if item.get("vendorID") == vid and item.get("productID") == pid and item.get("holdsExclusively"):
                    cid = item.get("id")
                    if isinstance(cid, str) and cid:
                        return cid
        except Exception:
            return None
        return None

    def poll(self) -> RawDongleSample | None:
        if self._ojd_fallback is not None:
            return self._ojd_fallback.poll()
        if not self._device or not self._iokit:
            return None
        axes: dict[str, float] = {}
        buttons: set[int] = set()
        dpad: set[str] = set()
        val_ref = ctypes.c_void_p()
        for el, up, u, lmin, lmax in self._elements:
            rc = self._iokit.IOHIDDeviceGetValue(self._device, el, ctypes.byref(val_ref))
            if rc != 0 or not val_ref.value:
                continue
            raw_val = int(self._iokit.IOHIDValueGetIntegerValue(val_ref.value))
            if up == _HID_PAGE_BUTTON:
                if raw_val != 0:
                    buttons.add(u - 1)
            elif up == _HID_PAGE_GENERIC_DESKTOP:
                if u == _HID_USAGE_HAT:
                    hat = raw_val - lmin if lmin != 0 else raw_val
                    dpad.update(_HAT_TO_DPAD.get(hat, ()))
                elif u in _USAGE_TO_AXIS:
                    span = max(1, lmax - lmin)
                    norm = ((raw_val - lmin) / span) * 2.0 - 1.0
                    axes[_USAGE_TO_AXIS[u]] = round(max(-1.0, min(1.0, norm)), 6)
        return RawDongleSample(axes=axes, buttons=frozenset(buttons), dpad=frozenset(dpad))

    def close(self) -> None:
        if self._ojd_fallback is not None:
            self._ojd_fallback.close()
            self._ojd_fallback = None
        if self._device and self._device_opened and self._iokit:
            try:
                self._iokit.IOHIDDeviceClose(self._device, 0)
            except Exception:
                pass
        if self._mgr and self._cf:
            self._cf.CFRelease(self._mgr)
        self._mgr = None
        self._device = None
        self._device_opened = False
        self._elements.clear()


# ---------------------------------------------------------------------------
# Linux / Android evdev reader (/dev/input/event*)
# ---------------------------------------------------------------------------

_EV_KEY = 0x01
_EV_ABS = 0x03
_EVIOCGABS_BASE = 0x80184540  # _IOR('E', 0x40 + axis, struct input_absinfo[24 bytes])
_EVIOCGNAME_256 = 0x81004506
_EVIOCGID = 0x80084502

_LINUX_ABS_NAMES = {
    0x00: "x",
    0x01: "y",
    0x02: "z",
    0x03: "rx",
    0x04: "ry",
    0x05: "rz",
}


class _LinuxEvdevReader:
    """Reads a PS1-to-USB gamepad dongle via Linux /dev/input/event* (zero external deps)."""

    def __init__(self, vendor_id: int | None = None, product_id: int | None = None) -> None:
        self.filter_vid = vendor_id
        self.filter_pid = product_id
        self._fd: int | None = None
        self._abs_ranges: dict[int, tuple[int, int]] = {}
        self._axes: dict[str, float] = {}
        self._buttons: set[int] = set()
        self._hat_x = 0
        self._hat_y = 0
        self._info = DongleDeviceInfo(identifier="linux:evdev", name="Linux Gamepad")

    @property
    def device_info(self) -> DongleDeviceInfo:
        return self._info

    def open(self) -> None:
        import fcntl

        event_paths = sorted(Path("/dev/input").glob("event*"))
        for path in event_paths:
            try:
                fd = os.open(str(path), os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                continue
            try:
                id_buf = bytearray(8)
                fcntl.ioctl(fd, _EVIOCGID, id_buf)
                _bustype, vid, pid, _ver = struct.unpack("<HHHH", id_buf)
                if vid == 0x0AE4 and pid == 0x0005:
                    os.close(fd)
                    continue
                if self.filter_vid is not None and vid != self.filter_vid:
                    os.close(fd)
                    continue
                if self.filter_pid is not None and pid != self.filter_pid:
                    os.close(fd)
                    continue
                name_buf = bytearray(256)
                try:
                    fcntl.ioctl(fd, _EVIOCGNAME_256, name_buf)
                    name = name_buf.split(b"\x00", 1)[0].decode("utf-8", "replace")
                except OSError:
                    name = path.name
                if "Shinkansen Virtual" in name or (
                    self.filter_vid is None and self.filter_pid is None and is_excluded_auto_dongle(vid, pid, name)
                ):
                    os.close(fd)
                    continue

                abs_ranges: dict[int, tuple[int, int]] = {}
                for code in (*_LINUX_ABS_NAMES.keys(), 0x10, 0x11):
                    buf = bytearray(24)
                    try:
                        fcntl.ioctl(fd, _EVIOCGABS_BASE + code, buf)
                        val, vmin, vmax, _fuzz, _flat, _res = struct.unpack("<6i", buf)
                        if vmax > vmin:
                            abs_ranges[code] = (vmin, vmax)
                            if code in _LINUX_ABS_NAMES:
                                self._axes[_LINUX_ABS_NAMES[code]] = round(((val - vmin) / (vmax - vmin)) * 2.0 - 1.0, 6)
                    except OSError:
                        pass
                if not abs_ranges:
                    os.close(fd)
                    continue

                self._fd = fd
                self._abs_ranges = abs_ranges
                self._info = DongleDeviceInfo(identifier=str(path), name=name, vendor_id=vid, product_id=pid)
                return
            except OSError:
                os.close(fd)
        raise RuntimeError("No PS1-to-USB gamepad dongle found in /dev/input/event*.")

    def poll(self) -> RawDongleSample | None:
        if self._fd is None:
            return None
        ev_fmt = "<qqHHi"
        ev_size = struct.calcsize(ev_fmt)
        while True:
            try:
                data = os.read(self._fd, ev_size * 32)
            except BlockingIOError:
                break
            if not data:
                break
            for i in range(0, len(data) - ev_size + 1, ev_size):
                _sec, _usec, ev_type, code, value = struct.unpack_from(ev_fmt, data, i)
                if ev_type == _EV_ABS:
                    if code == 0x10:
                        self._hat_x = value
                    elif code == 0x11:
                        self._hat_y = value
                    elif code in _LINUX_ABS_NAMES and code in self._abs_ranges:
                        vmin, vmax = self._abs_ranges[code]
                        norm = ((value - vmin) / max(1, vmax - vmin)) * 2.0 - 1.0
                        self._axes[_LINUX_ABS_NAMES[code]] = round(max(-1.0, min(1.0, norm)), 6)
                elif ev_type == _EV_KEY and 0x120 <= code <= 0x13F:
                    idx = code - 0x130 if code >= 0x130 else code - 0x120
                    if value:
                        self._buttons.add(idx)
                    else:
                        self._buttons.discard(idx)

        dpad: set[str] = set()
        if self._hat_y < 0:
            dpad.add("DpadUp")
        elif self._hat_y > 0:
            dpad.add("DpadDown")
        if self._hat_x < 0:
            dpad.add("DpadLeft")
        elif self._hat_x > 0:
            dpad.add("DpadRight")
        return RawDongleSample(axes=dict(self._axes), buttons=frozenset(self._buttons), dpad=frozenset(dpad))

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


# ---------------------------------------------------------------------------
# Windows winmm joyGetPosEx reader (built into every Windows OS)
# ---------------------------------------------------------------------------

class _JOYINFOEX(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("dwXpos", ctypes.c_uint32),
        ("dwYpos", ctypes.c_uint32),
        ("dwZpos", ctypes.c_uint32),
        ("dwRpos", ctypes.c_uint32),
        ("dwUpos", ctypes.c_uint32),
        ("dwVpos", ctypes.c_uint32),
        ("dwButtons", ctypes.c_uint32),
        ("dwButtonNumber", ctypes.c_uint32),
        ("dwPOV", ctypes.c_uint32),
        ("dwReserved1", ctypes.c_uint32),
        ("dwReserved2", ctypes.c_uint32),
    ]


class _WindowsWinMMReader:
    """Reads a PS1-to-USB gamepad dongle on Windows using winmm.dll joyGetPosEx."""

    def __init__(self, joy_id: int = 0) -> None:
        self.joy_id = joy_id
        self._winmm = None
        self._info = DongleDeviceInfo(identifier=f"winmm:joy{joy_id}", name=f"Windows Joystick #{joy_id}")

    @property
    def device_info(self) -> DongleDeviceInfo:
        return self._info

    def open(self) -> None:
        winmm = ctypes.WinDLL("winmm")  # type: ignore[attr-defined]
        winmm.joyGetNumDevs.restype = ctypes.c_uint32
        winmm.joyGetPosEx.argtypes = [ctypes.c_uint32, ctypes.POINTER(_JOYINFOEX)]
        winmm.joyGetPosEx.restype = ctypes.c_uint32
        self._winmm = winmm
        num = winmm.joyGetNumDevs()
        for jid in range(min(16, int(num))):
            info = _JOYINFOEX()
            info.dwSize = ctypes.sizeof(_JOYINFOEX)
            info.dwFlags = 0xFF
            if winmm.joyGetPosEx(jid, ctypes.byref(info)) == 0:
                self.joy_id = jid
                self._info = DongleDeviceInfo(identifier=f"winmm:joy{jid}", name=f"Windows Joystick #{jid}")
                return
        raise RuntimeError("No active Windows joystick / PS1-to-USB dongle detected via winmm.")

    def poll(self) -> RawDongleSample | None:
        if not self._winmm:
            return None
        info = _JOYINFOEX()
        info.dwSize = ctypes.sizeof(_JOYINFOEX)
        info.dwFlags = 0xFF
        if self._winmm.joyGetPosEx(self.joy_id, ctypes.byref(info)) != 0:
            return None

        def norm16(v: int) -> float:
            return round(max(-1.0, min(1.0, (v / 32767.5) - 1.0)), 6)

        axes = {
            "x": norm16(info.dwXpos),
            "y": norm16(info.dwYpos),
            "z": norm16(info.dwZpos),
            "rz": norm16(info.dwRpos),
            "rx": norm16(info.dwUpos),
            "ry": norm16(info.dwVpos),
        }
        buttons = {bit for bit in range(32) if info.dwButtons & (1 << bit)}
        dpad: set[str] = set()
        if info.dwPOV != 0xFFFF:
            deg = (info.dwPOV // 100) % 360
            idx = round(deg / 45.0) % 8
            dpad.update(_HAT_TO_DPAD.get(idx, ()))
        return RawDongleSample(axes=axes, buttons=frozenset(buttons), dpad=frozenset(dpad))

    def close(self) -> None:
        self._winmm = None


def create_dongle_reader(vendor_id: int | None = None, product_id: int | None = None) -> DongleReader:
    """Create the appropriate OS-native PS1-to-USB dongle reader."""
    if sys.platform == "darwin":
        return _DarwinIOKitReader(vendor_id=vendor_id, product_id=product_id)
    if sys.platform.startswith("win"):
        return _WindowsWinMMReader()
    return _LinuxEvdevReader(vendor_id=vendor_id, product_id=product_id)


def run_interactive_calibration(save_path: Path | None = None) -> JetDongleCalibration:
    """Interactive CLI calibration wizard for any PS1-to-USB Jet de Go! dongle."""
    reader = create_dongle_reader()
    reader.open()
    try:
        info = reader.device_info
        print(f"Detected dongle: {info.name} ({info.identifier})")

        def sample_axes(seconds: float) -> list[dict[str, float]]:
            samples: list[dict[str, float]] = []
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                s = reader.poll()
                if s and s.axes:
                    samples.append(s.axes)
                time.sleep(0.02)
            return samples

        input("\n1/4 Leave the Yoke CENTERED and Throttle at IDLE, then press Enter...")
        center_samples = sample_axes(0.6)
        if not center_samples:
            raise RuntimeError("No axis readings received from dongle.")
        center = {k: sum(s.get(k, 0.0) for s in center_samples) / len(center_samples) for k in center_samples[0]}

        input("2/4 Move the Yoke LEFT & RIGHT repeatedly for 3 seconds after pressing Enter...")
        roll_samples = sample_axes(3.0)
        roll_axis = max(center.keys(), key=lambda k: max(s[k] for s in roll_samples) - min(s[k] for s in roll_samples))
        roll_min = min(s[roll_axis] for s in roll_samples)
        roll_max = max(s[roll_axis] for s in roll_samples)

        input("3/4 Pull and push the Yoke UP & DOWN repeatedly for 3 seconds after pressing Enter...")
        pitch_samples = sample_axes(3.0)
        pitch_candidates = [k for k in center.keys() if k != roll_axis] or list(center.keys())
        pitch_axis = max(pitch_candidates, key=lambda k: max(s[k] for s in pitch_samples) - min(s[k] for s in pitch_samples))
        pitch_min = min(s[pitch_axis] for s in pitch_samples)
        pitch_max = max(s[pitch_axis] for s in pitch_samples)

        input("4/4 Move the Throttle lever from IDLE to FULL and back for 3 seconds after pressing Enter...")
        thr_samples = sample_axes(3.0)
        thr_candidates = [k for k in center.keys() if k not in (roll_axis, pitch_axis)] or list(center.keys())
        throttle_axis = max(thr_candidates, key=lambda k: max(s[k] for s in thr_samples) - min(s[k] for s in thr_samples))
        throttle_min = min(s[throttle_axis] for s in thr_samples)
        throttle_max = max(s[throttle_axis] for s in thr_samples)

        cal = JetDongleCalibration(
            device_name=info.name,
            vendor_id=info.vendor_id,
            product_id=info.product_id,
            roll_axis=roll_axis,
            pitch_axis=pitch_axis,
            throttle_axis=throttle_axis,
            roll_min=round(roll_min, 4),
            roll_center=round(center[roll_axis], 4),
            roll_max=round(roll_max, 4),
            pitch_min=round(pitch_min, 4),
            pitch_center=round(center[pitch_axis], 4),
            pitch_max=round(pitch_max, 4),
            throttle_min=round(throttle_min, 4),
            throttle_max=round(throttle_max, 4),
        )
        out_path = save_jet_calibration(cal, path=save_path)
        print(f"\nSaved Jet de Go! dongle calibration to {out_path}")
        print(f"  Roll: {cal.roll_axis} [{cal.roll_min} .. {cal.roll_center} .. {cal.roll_max}]")
        print(f"  Pitch: {cal.pitch_axis} [{cal.pitch_min} .. {cal.pitch_center} .. {cal.pitch_max}]")
        print(f"  Throttle: {cal.throttle_axis} [{cal.throttle_min} .. {cal.throttle_max}]")
        return cal
    finally:
        reader.close()
