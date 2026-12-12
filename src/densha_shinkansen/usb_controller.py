"""Cross-platform userspace USB reader for the Taito Shinkansen controller (0ae4:0005)."""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys
from pathlib import Path

from .protocol import (
    B_REQUEST_OUT,
    BM_REQUEST_TYPE_OUT,
    ENDPOINT_IN,
    OUTPUT_LENGTH,
    PACKET_LENGTH,
    PRODUCT_ID,
    VENDOR_ID,
    W_INDEX_OUT,
    W_VALUE_OUT,
    ShinkansenOutput,
    ShinkansenState,
    decode_packet,
)

LIBUSB_SUCCESS = 0
LIBUSB_ERROR_TIMEOUT = -7
LIBUSB_ERROR_NO_DEVICE = -4


class LibUSBError(RuntimeError):
    """Raised when a libusb call fails with a non-timeout error."""

    def __init__(self, operation: str, code: int) -> None:
        self.operation = operation
        self.code = code
        super().__init__(f"{operation} failed with libusb error {code}")


def is_android() -> bool:
    """Return True when running inside an Android / Termux userspace environment."""
    return bool(os.environ.get("TERMUX_VERSION") or os.environ.get("ANDROID_ROOT"))


def find_libusb_path() -> str:
    """Locate libusb-1.0 across macOS, Linux, Windows, and Android (Termux)."""
    candidates: list[str] = []
    if sys.platform == "darwin":
        candidates.extend([
            "/opt/homebrew/lib/libusb-1.0.dylib",
            "/usr/local/lib/libusb-1.0.dylib",
        ])
    elif sys.platform.startswith("win"):
        local_dir = Path(__file__).resolve().parent
        candidates.extend([
            str(local_dir / "libusb-1.0.dll"),
            str(Path.cwd() / "libusb-1.0.dll"),
            r"C:\Windows\System32\libusb-1.0.dll",
        ])
    else:
        termux_prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
        candidates.extend([
            f"{termux_prefix}/lib/libusb-1.0.so",
            "/usr/lib/libusb-1.0.so.0",
            "/usr/lib64/libusb-1.0.so.0",
            "/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0",
            "/usr/lib/aarch64-linux-gnu/libusb-1.0.so.0",
            "/lib/x86_64-linux-gnu/libusb-1.0.so.0",
        ])

    for candidate in candidates:
        if Path(candidate).exists():
            return candidate

    for lib_name in ("usb-1.0", "libusb-1.0"):
        found = ctypes.util.find_library(lib_name)
        if found:
            return found

    if sys.platform == "darwin":
        hint = "Install it with: brew install libusb"
    elif sys.platform.startswith("win"):
        hint = "Install libusb-1.0.dll (or place it next to the project) and bind 0ae4:0005 to WinUSB via Zadig."
    elif is_android():
        hint = "Install it in Termux with: pkg install libusb termux-api"
    else:
        hint = "Install libusb (e.g. `sudo pacman -S libusb` or `sudo apt install libusb-1.0-0`)."
    raise FileNotFoundError(f"Could not find libusb-1.0 shared library. {hint}")


def _load_libusb(path: str | None = None) -> ctypes.CDLL:
    lib = ctypes.CDLL(path or find_libusb_path())

    lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
    lib.libusb_init.restype = ctypes.c_int

    lib.libusb_exit.argtypes = [ctypes.c_void_p]
    lib.libusb_exit.restype = None

    lib.libusb_open_device_with_vid_pid.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint16,
        ctypes.c_uint16,
    ]
    lib.libusb_open_device_with_vid_pid.restype = ctypes.c_void_p

    if hasattr(lib, "libusb_wrap_sys_device"):
        lib.libusb_wrap_sys_device.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ssize_t,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        lib.libusb_wrap_sys_device.restype = ctypes.c_int

    if hasattr(lib, "libusb_set_auto_detach_kernel_driver"):
        lib.libusb_set_auto_detach_kernel_driver.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.libusb_set_auto_detach_kernel_driver.restype = ctypes.c_int

    lib.libusb_claim_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_claim_interface.restype = ctypes.c_int

    lib.libusb_release_interface.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.libusb_release_interface.restype = ctypes.c_int

    lib.libusb_interrupt_transfer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint8,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
        ctypes.c_uint,
    ]
    lib.libusb_interrupt_transfer.restype = ctypes.c_int

    lib.libusb_control_transfer.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint16,
        ctypes.c_uint16,
        ctypes.c_char_p,
        ctypes.c_uint16,
        ctypes.c_uint,
    ]
    lib.libusb_control_transfer.restype = ctypes.c_int

    lib.libusb_close.argtypes = [ctypes.c_void_p]
    lib.libusb_close.restype = None

    lib.libusb_strerror.argtypes = [ctypes.c_int]
    lib.libusb_strerror.restype = ctypes.c_char_p

    return lib


class ShinkansenUSBDevice:
    """Context-managed libusb reader for TAITO_DENSYA_CON_T02 (0ae4:0005)."""

    def __init__(
        self,
        vendor_id: int = VENDOR_ID,
        product_id: int = PRODUCT_ID,
        libusb_path: str | None = None,
        usb_fd: int | None = None,
    ) -> None:
        self.vendor_id = vendor_id
        self.product_id = product_id
        self.usb_fd = usb_fd
        self._lib = _load_libusb(libusb_path)
        self._ctx = ctypes.c_void_p()
        self._handle: int | None = None
        self._claimed = False
        self._buf = ctypes.create_string_buffer(64)
        self._transferred = ctypes.c_int()

    def open(self) -> None:
        """Initialize libusb, open the controller (or wrap an Android USB fd), and claim interface 0."""
        rc = self._lib.libusb_init(ctypes.byref(self._ctx))
        if rc != LIBUSB_SUCCESS:
            raise LibUSBError("libusb_init", rc)

        env_fd = os.environ.get("TERMUX_USB_FD", "").strip()
        fd_to_wrap = self.usb_fd if self.usb_fd is not None else (int(env_fd) if env_fd.isdigit() else None)

        if fd_to_wrap is not None:
            if not hasattr(self._lib, "libusb_wrap_sys_device"):
                self.close()
                raise RuntimeError("This libusb build does not support libusb_wrap_sys_device for --usb-fd.")
            wrapped = ctypes.c_void_p()
            rc = self._lib.libusb_wrap_sys_device(self._ctx, ctypes.c_ssize_t(fd_to_wrap), ctypes.byref(wrapped))
            if rc != LIBUSB_SUCCESS or not wrapped.value:
                self.close()
                raise LibUSBError("libusb_wrap_sys_device", rc)
            self._handle = wrapped.value
        else:
            handle = self._lib.libusb_open_device_with_vid_pid(
                self._ctx, self.vendor_id, self.product_id
            )
            if not handle:
                self.close()
                raise RuntimeError(
                    f"Taito Shinkansen controller ({self.vendor_id:04x}:{self.product_id:04x}) not found. "
                    "Verify it is plugged in and USB permissions are available."
                )
            self._handle = handle

        if hasattr(self._lib, "libusb_set_auto_detach_kernel_driver"):
            self._lib.libusb_set_auto_detach_kernel_driver(self._handle, 1)

        rc = self._lib.libusb_claim_interface(self._handle, 0)
        if rc != LIBUSB_SUCCESS:
            err_msg = self._lib.libusb_strerror(rc).decode("utf-8", "replace")
            self.close()
            raise LibUSBError(f"libusb_claim_interface ({err_msg})", rc)
        self._claimed = True

    def close(self) -> None:
        """Release interface 0, close the device handle, and shut down libusb."""
        if self._handle:
            if self._claimed:
                self._lib.libusb_release_interface(self._handle, 0)
                self._claimed = False
            self._lib.libusb_close(self._handle)
            self._handle = None
        if self._ctx:
            self._lib.libusb_exit(self._ctx)
            self._ctx = ctypes.c_void_p()

    def __enter__(self) -> ShinkansenUSBDevice:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read_raw(self, timeout_ms: int = 100) -> bytes | None:
        """Read one interrupt IN packet. Returns None on timeout."""
        if not self._handle:
            raise RuntimeError("Device is not open")

        rc = self._lib.libusb_interrupt_transfer(
            self._handle,
            ENDPOINT_IN,
            self._buf,
            8,
            ctypes.byref(self._transferred),
            timeout_ms,
        )
        if rc == LIBUSB_ERROR_TIMEOUT:
            return None
        if rc != LIBUSB_SUCCESS:
            err_msg = self._lib.libusb_strerror(rc).decode("utf-8", "replace")
            raise LibUSBError(f"libusb_interrupt_transfer ({err_msg})", rc)

        length = self._transferred.value
        if length < PACKET_LENGTH:
            return None
        return self._buf.raw[:length]

    def read_state(self, timeout_ms: int = 100) -> tuple[ShinkansenState, bytes] | None:
        """Read and decode one controller state packet, skipping timeouts and dummy zero packets."""
        raw = self.read_raw(timeout_ms=timeout_ms)
        if raw is None:
            return None
        state = decode_packet(raw)
        if state is None:
            return None
        return state, raw

    def write_raw_output(self, payload: bytes, timeout_ms: int = 100) -> None:
        """Send an 8-byte output control transfer to update LEDs, 7-seg displays, and rumble."""
        if not self._handle:
            raise RuntimeError("Device is not open")
        if len(payload) != OUTPUT_LENGTH:
            raise ValueError(f"Expected {OUTPUT_LENGTH} bytes, got {len(payload)}")

        buf = ctypes.create_string_buffer(payload, OUTPUT_LENGTH)
        rc = self._lib.libusb_control_transfer(
            self._handle,
            BM_REQUEST_TYPE_OUT,
            B_REQUEST_OUT,
            W_VALUE_OUT,
            W_INDEX_OUT,
            buf,
            OUTPUT_LENGTH,
            timeout_ms,
        )
        if rc < 0:
            err_msg = self._lib.libusb_strerror(rc).decode("utf-8", "replace")
            raise LibUSBError(f"libusb_control_transfer ({err_msg})", rc)

    def write_output(self, output: ShinkansenOutput, timeout_ms: int = 100) -> None:
        """Serialize a ShinkansenOutput state and send it to the controller."""
        self.write_raw_output(output.to_bytes(), timeout_ms=timeout_ms)
