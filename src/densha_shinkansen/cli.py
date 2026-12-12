"""CLI and interactive menu entrypoint for Taito Shinkansen & Jet de Go! controllers."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import replace
import os
from pathlib import Path
import queue
import sys
import threading
import time

from .dongle_reader import (
    DEFAULT_JET_CALIBRATION_PATH,
    create_dongle_reader,
    load_jet_calibration,
    run_interactive_calibration,
)
from .emulator_detect import detect_active_emulator_and_game
from .gamepad_backend import (
    create_virtual_gamepad,
    detect_default_backend,
)
from .ojd_client import (
    DEFAULT_TOKEN_PATH,
    OJDError,
    find_ojd_binary,
    query_ojd_access_status,
    resolve_token,
)
from .pine_client import (
    EMU_PAUSED,
    EMU_RUNNING,
    PINE_DEFAULT_SLOT,
    GameOutputProfile,
    PINEClient,
    PINEError,
    find_game_profile,
    read_pcsx2_pine_setting,
    resolve_pine_socket_path,
)
from .profiles import (
    ALL_PROFILES,
    ControllerProfile,
    GAME_CATALOG_MAP,
    JET_PROFILES,
    TRAIN_PROFILES,
    build_jet_snapshot,
    build_shinkansen_snapshot,
    resolve_profile,
)
from .protocol import (
    PRODUCT_ID,
    VENDOR_ID,
    GamepadSnapshot,
    JetControllerState,
    NotchStepper,
    ShinkansenOutput,
    ShinkansenState,
    StepperConfig,
    ThrottleStepper,
    TransitionFilter,
)
from .retroarch_config import (
    default_retroarch_autoconfig_root,
    default_retroarch_home,
    generate_retroarch_files,
    inspect_retroarch_setup,
)
from .retroarch_mem import (
    DEFAULT_RETROARCH_CMD_HOST,
    DEFAULT_RETROARCH_CMD_PORT,
    PS1TelemetryProfile,
    RetroArchMemClient,
    RetroArchMemError,
    RetroArchMemMapError,
    RetroArchMemTimeoutError,
    match_ps1_game,
)
from .usb_controller import LibUSBError, ShinkansenUSBDevice, find_libusb_path, is_android

LAST_PROFILE_PATH = Path.home() / ".config" / "taito-shinkansen" / "last_profile.txt"

UDEV_RULES_CONTENT = """# Taito Densha de GO! Shinkansen USB Controller (TCPP-20011)
SUBSYSTEM=="usb", ATTR{idVendor}=="0ae4", ATTR{idProduct}=="0005", MODE="0666", TAG+="uaccess"
# Allow user-space virtual gamepad creation via /dev/uinput
KERNEL=="uinput", MODE="0660", GROUP="input", OPTIONS+="static_node=uinput"
"""


def _format_shinkansen_state(state: ShinkansenState, raw: bytes | None = None) -> str:
    dpad_str = "+".join(state.dpad) if state.dpad else "-"
    btns = list(state.buttons)
    if state.pedal_pressed:
        btns.append("Pedal")
    btn_str = "+".join(btns) if btns else "-"
    line = (
        f"Power: {state.power_label:<4} (0x{state.power_raw:02x}) | "
        f"Brake: {state.brake_label:<7} (0x{state.brake_raw:02x}) | "
        f"DPad: {dpad_str:<16} | Buttons: {btn_str}"
    )
    if raw is not None:
        line += f" | raw={raw.hex(' ')}"
    return line


def _format_jet_state(state: JetControllerState) -> str:
    btns = "+".join(sorted(state.buttons)) if state.buttons else "-"
    dpad = "+".join(sorted(state.dpad)) if state.dpad else "-"
    return (
        f"Roll: {state.roll:+6.3f} | Pitch: {state.pitch:+6.3f} | "
        f"Throttle: {state.throttle:5.3f} | DPad: {dpad:<14} | Buttons: {btns}"
    )


def _save_last_profile(profile_id: str) -> None:
    try:
        LAST_PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
        LAST_PROFILE_PATH.write_text(profile_id + "\n", encoding="utf-8")
    except OSError:
        pass


def _load_last_profile() -> str:
    try:
        if LAST_PROFILE_PATH.exists():
            val = LAST_PROFILE_PATH.read_text(encoding="utf-8").strip()
            if val:
                return resolve_profile(val).id
    except (OSError, ValueError):
        pass
    return "pcsx2-shinkansen"


def cmd_monitor(args: argparse.Namespace) -> int:
    """Read live inputs from the Taito Shinkansen USB controller or Jet de Go! PS1 dongle."""
    if args.controller == "jet":
        return _monitor_jet(args)
    return _monitor_shinkansen(args)


def _monitor_shinkansen(args: argparse.Namespace) -> int:
    start = time.monotonic()
    last_state: ShinkansenState | None = None
    packets_seen = 0
    notch_filter = None if args.show_transitions else TransitionFilter()

    try:
        with ShinkansenUSBDevice(usb_fd=args.usb_fd) as dev:
            print(
                f"Connected to {VENDOR_ID:04x}:{PRODUCT_ID:04x}. "
                "Move levers or press buttons (Ctrl+C to quit)..."
            )
            while True:
                if args.duration and (time.monotonic() - start) >= args.duration:
                    break
                result = dev.read_state(timeout_ms=100)
                if result is None:
                    continue
                state, raw = result
                if notch_filter is not None:
                    state = notch_filter.apply(state)
                if args.changes_only and state == last_state:
                    continue
                last_state = state
                packets_seen += 1
                prefix = f"[{time.monotonic() - start:7.3f}s] " if args.timestamps else ""
                print(prefix + _format_shinkansen_state(state, raw=raw if args.raw else None), flush=True)
                if args.count and packets_seen >= args.count:
                    break
    except KeyboardInterrupt:
        print("\nStopped.")
    except (FileNotFoundError, RuntimeError, LibUSBError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if packets_seen == 0:
        print("No state packets received (the controller only sends packets when a control changes).")
    return 0


def _open_calibrated_dongle(cal):
    """Open the calibrated dongle VID/PID if present, falling back to any detected PS1-to-USB dongle."""
    if cal.vendor_id is not None and cal.product_id is not None:
        reader = create_dongle_reader(vendor_id=cal.vendor_id, product_id=cal.product_id)
        try:
            reader.open()
            return reader
        except RuntimeError:
            reader.close()
    reader = create_dongle_reader()
    reader.open()
    return reader


def _monitor_jet(args: argparse.Namespace) -> int:
    start = time.monotonic()
    cal = load_jet_calibration(Path(args.jet_calibration) if args.jet_calibration else None)
    samples = 0
    last_state: JetControllerState | None = None
    last_raw = None
    reader = None
    try:
        reader = _open_calibrated_dongle(cal)
        info = reader.device_info
        print(f"Connected to Jet de Go! dongle: {info.name} ({info.identifier}). Ctrl+C to quit...")
        while True:
            if args.duration and (time.monotonic() - start) >= args.duration:
                break
            raw_sample = reader.poll()
            if raw_sample is not None:
                state = raw_sample.to_jet_state(cal)
                changed = (raw_sample != last_raw) if args.raw else (state != last_state)
                if not args.changes_only or changed:
                    last_state = state
                    last_raw = raw_sample
                    samples += 1
                    prefix = f"[{time.monotonic() - start:7.3f}s] " if args.timestamps else ""
                    extra = (
                        f" | raw_axes={raw_sample.axes} raw_btns={sorted(raw_sample.buttons)}"
                        if args.raw
                        else ""
                    )
                    print(prefix + _format_jet_state(state) + extra, flush=True)
                    if args.count and samples >= args.count:
                        break
            time.sleep(0.015)
    except KeyboardInterrupt:
        print("\nStopped.")
    except (RuntimeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    finally:
        if reader is not None:
            reader.close()
    return 0


def _emit_led_payload(
    dev: ShinkansenUSBDevice,
    raw: bytes,
    last_payload: bytes | None,
    *,
    verbose: bool,
    on_leds: Callable[[ShinkansenOutput], None] | None = None,
) -> bytes:
    """Write 8-byte LED/rumble payload if changed and optionally log decoded telemetry."""
    if raw == last_payload:
        return last_payload
    dev.write_raw_output(raw)
    out = ShinkansenOutput.from_bytes(raw)
    if on_leds is not None:
        on_leds(out)
    if verbose and raw != b"\x00" * 8:
        speed_str = " ---" if out.speedometer > 999 else f"{out.speedometer:4d}"
        atc_str = " ---" if out.atc_limit > 999 else f"{out.atc_limit:4d}"
        print(
            f"[LED] Speed={speed_str} ATC={atc_str} "
            f"Gauge={out.speed_gauge:2d}/22 Appr={out.limit_approach:2d}/10 "
            f"Door={'ON' if out.door_lamp else 'off'}",
            flush=True,
        )
    return raw


def _shinkansen_state_to_dict(state: ShinkansenState) -> dict[str, object]:
    return {
        "controller": "shinkansen",
        "power_index": state.power_index,
        "power_label": state.power_label,
        "power_raw": state.power_raw,
        "brake_index": state.brake_index,
        "brake_label": state.brake_label,
        "brake_raw": state.brake_raw,
        "pedal_pressed": state.pedal_pressed,
        "dpad": list(state.dpad),
        "buttons": list(state.buttons),
    }


def _jet_state_to_dict(state: JetControllerState) -> dict[str, object]:
    return {
        "controller": "jet",
        "roll": round(state.roll, 4),
        "pitch": round(state.pitch, 4),
        "throttle": round(state.throttle, 4),
        "dpad": sorted(state.dpad),
        "buttons": sorted(state.buttons),
    }


def _output_to_dict(out: ShinkansenOutput) -> dict[str, object]:
    return {
        "speedometer": out.speedometer,
        "atc_limit": out.atc_limit,
        "speed_gauge": out.speed_gauge,
        "limit_approach": out.limit_approach,
        "door_lamp": out.door_lamp,
        "left_rumble": out.left_rumble,
        "right_rumble": out.right_rumble,
    }


class _PineLedSync:
    """Polls PCSX2 PINE telemetry and pushes changes to the Shinkansen LED/rumble hardware."""

    def __init__(
        self,
        slot: int = PINE_DEFAULT_SLOT,
        socket_path: str | None = None,
        addr_override: int | None = None,
        allow_rumble: bool = True,
        verbose: bool = False,
        on_event: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        self.client = PINEClient(
            socket_path=Path(socket_path) if socket_path else None,
            slot=slot,
        )
        self.addr_override = addr_override
        self.allow_rumble = allow_rumble
        self.verbose = verbose
        self.on_event = on_event
        self._last_connect_try = 0.0
        self._last_poll = 0.0
        self._last_payload: bytes | None = None
        self._active_serial: str | None = None
        self._active_profile: GameOutputProfile | None = None
        self._warned_unsupported: str | None = None

    def _emit_led(self, dev: ShinkansenUSBDevice, raw: bytes, *, verbose: bool) -> bytes:
        return _emit_led_payload(
            dev,
            raw,
            self._last_payload,
            verbose=verbose,
            on_leds=(lambda out: self.on_event({"type": "leds", "leds": _output_to_dict(out)}))
            if self.on_event is not None
            else None,
        )

    def _clear_hardware(self, dev: ShinkansenUSBDevice) -> None:
        self._last_payload = self._emit_led(dev, b"\x00" * 8, verbose=False)

    def tick(self, dev: ShinkansenUSBDevice, now: float) -> None:
        if not self.client.is_connected:
            if (now - self._last_connect_try) < 2.0:
                return
            self._last_connect_try = now
            try:
                self.client.connect()
                if self.verbose:
                    print("[PINE] Connected to PCSX2.", flush=True)
            except (OSError, PINEError):
                return

        if (now - self._last_poll) < 0.033:
            return
        self._last_poll = now

        try:
            vm_status = self.client.status()
            if vm_status != EMU_RUNNING:
                if vm_status == EMU_PAUSED and self._last_payload is not None:
                    paused = b"\x00\x00" + self._last_payload[2:]
                    self._last_payload = self._emit_led(dev, paused, verbose=False)
                else:
                    self._clear_hardware(dev)
                    self._active_serial = None
                    if self.on_event is not None:
                        self.on_event({"type": "game", "source": "pcsx2", "serial": "", "title": ""})
                return

            if self.addr_override is not None:
                raw = (
                    self.client.read64(self.addr_override)
                    if (self.addr_override % 8 == 0)
                    else self.client.read_bytes(self.addr_override, 8)
                )
            else:
                serial = self.client.game_id()
                if serial != self._active_serial:
                    self._active_serial = serial
                    profile = find_game_profile(serial)
                    if profile is None:
                        self._active_profile = None
                        if serial and serial != self._warned_unsupported:
                            self._warned_unsupported = serial
                            print(
                                f"[PINE] Game {serial} has no LED profile (use --pine-addr if known).",
                                flush=True,
                            )
                        return
                    self._active_profile = profile
                    self._warned_unsupported = None
                    print(f"[PINE] Syncing LED panel for {profile.serial} ({profile.title}).", flush=True)
                    if self.on_event is not None:
                        self.on_event(
                            {"type": "game", "source": "pcsx2", "serial": profile.serial, "title": profile.title}
                        )
                if self._active_profile is None:
                    return
                raw = self.client.read_output_packet(self._active_profile)
            if not self.allow_rumble:
                raw = b"\x00\x00" + raw[2:]
            self._last_payload = self._emit_led(dev, raw, verbose=self.verbose)
        except (OSError, PINEError):
            self.client.close()
            self._active_serial = None
            try:
                self._clear_hardware(dev)
            except (RuntimeError, LibUSBError):
                pass

    def close(self, dev: ShinkansenUSBDevice) -> None:
        self.client.close()
        try:
            self._clear_hardware(dev)
        except (RuntimeError, LibUSBError):
            pass


class _RetroArchLedSync:
    """Thread-safe poller that mirrors PS1 RetroArch memory telemetry onto TCPP-20011 LEDs."""

    def __init__(
        self,
        host: str = DEFAULT_RETROARCH_CMD_HOST,
        port: int = DEFAULT_RETROARCH_CMD_PORT,
        verbose: bool = False,
        on_event: Callable[[dict[str, object]], None] | None = None,
    ) -> None:
        self.client = RetroArchMemClient(host=host, port=port)
        self.verbose = verbose
        self.on_event = on_event
        self._last_poll = 0.0
        self._backoff_until = 0.0
        self._last_payload: bytes | None = None
        self._active_key: tuple[str, str] | None = None
        self._active_profile: PS1TelemetryProfile | None = None
        self._warned_game: str | None = None
        self._warned_map_error: bool = False

    def _emit_led(self, dev: ShinkansenUSBDevice, raw: bytes, *, verbose: bool) -> bytes:
        return _emit_led_payload(
            dev,
            raw,
            self._last_payload,
            verbose=verbose,
            on_leds=(lambda out: self.on_event({"type": "leds", "leds": _output_to_dict(out)}))
            if self.on_event is not None
            else None,
        )

    def _clear_hardware(self, dev: ShinkansenUSBDevice) -> None:
        self._last_payload = self._emit_led(dev, b"\x00" * 8, verbose=False)

    def tick(self, dev: ShinkansenUSBDevice, now: float) -> None:
        if now < self._backoff_until or (now - self._last_poll) < 0.033:
            return
        self._last_poll = now

        try:
            status = self.client.get_status()
            if not status.is_active:
                if self._active_key is not None:
                    self._active_key = None
                    self._active_profile = None
                    self._warned_map_error = False
                    self.client.reset_strategy()
                    if self.on_event is not None:
                        self.on_event({"type": "game", "source": "retroarch", "serial": "", "title": ""})
                self._clear_hardware(dev)
                return

            if status.state == "PAUSED" and self._last_payload is not None:
                paused = b"\x00\x00" + self._last_payload[2:]
                self._last_payload = self._emit_led(dev, paused, verbose=False)
                return

            key = (status.system, status.game_name)
            if key != self._active_key:
                self._active_key = key
                self._warned_map_error = False
                self.client.reset_strategy()
                self._active_profile = match_ps1_game(status.game_name, system=status.system)
                if self._active_profile is None:
                    if status.game_name and status.game_name != self._warned_game:
                        self._warned_game = status.game_name
                        print(
                            f"[RetroArch LED] Content {status.game_name!r} ({status.system or 'unknown'}) has no PS1 LED profile.",
                            flush=True,
                        )
                    self._clear_hardware(dev)
                    return
                self._warned_game = None
                print(
                    f"[RetroArch LED] Syncing LED panel for {self._active_profile.title} "
                    f"[{status.game_name}].",
                    flush=True,
                )
                if self.on_event is not None:
                    self.on_event(
                        {
                            "type": "game",
                            "source": "retroarch",
                            "serial": self._active_profile.id,
                            "title": f"{self._active_profile.title} — {status.game_name}",
                        }
                    )

            if self._active_profile is None:
                return

            out = self.client.read_ps1_output(self._active_profile)
            raw = out.to_bytes()
            self._last_payload = self._emit_led(dev, raw, verbose=self.verbose)
        except RetroArchMemMapError as exc:
            if not self._warned_map_error:
                self._warned_map_error = True
                print(
                    f"[RetroArch LED] {exc}\n"
                    "[RetroArch LED] LED panel will stay at 0 Speed / 0 ATC / Door OFF until RetroArch exposes RAM:\n"
                    "[RetroArch LED]   1. Recommended: switch the game's core to Sony - PlayStation (Beetle PSX) or (Beetle PSX HW).\n"
                    "[RetroArch LED]   2. Or if keeping SwanStation: enable Settings -> Achievements (no login needed) and restart RetroArch.",
                    flush=True,
                )
            self._backoff_until = now + 2.0
            try:
                self._clear_hardware(dev)
            except (RuntimeError, LibUSBError):
                pass
        except RetroArchMemTimeoutError:
            self._backoff_until = now + 2.0
            if self._active_key is not None:
                self._active_key = None
                self._active_profile = None
                self.client.reset_strategy()
            try:
                self._clear_hardware(dev)
            except (RuntimeError, LibUSBError):
                pass
        except (OSError, RetroArchMemError):
            self._backoff_until = now + 2.0
            try:
                self._clear_hardware(dev)
            except (RuntimeError, LibUSBError):
                pass

    def close(self, dev: ShinkansenUSBDevice) -> None:
        self.client.close()
        try:
            self._clear_hardware(dev)
        except (RuntimeError, LibUSBError):
            pass


def _resolve_ojd_persona(args: argparse.Namespace, profile: ControllerProfile) -> str:
    requested = getattr(args, "persona", "auto")
    if requested and requested != "auto":
        return str(requested)
    return profile.ojd_persona or "DualSenseCompatible"


def _build_backend_from_args(args: argparse.Namespace, profile: ControllerProfile):
    return create_virtual_gamepad(
        backend=args.backend,
        token=args.token,
        token_name=args.token_name,
        persona=_resolve_ojd_persona(args, profile),
        socket_path=args.socket,
        uinput_persona=args.uinput_persona,
        uinput_device=args.uinput_device,
        vigem_mode=args.vigem_mode,
        retroarch_host=args.retroarch_host,
        retroarch_port=args.retroarch_port,
    )


def _resolve_filter_timings(
    args: argparse.Namespace,
    profile: ControllerProfile,
) -> tuple[float, float, float]:
    """Return (brake_debounce_ms, brake_bounce_ms, power_debounce_ms) with 0 ms default."""
    debounce = 0.0 if args.debounce_ms is None else args.debounce_ms
    bounce = 0.0 if args.bounce_ms is None else args.bounce_ms
    power_debounce = debounce if profile.mode == "step_pulser" else 0.0
    return (debounce, bounce, power_debounce)


class _ShinkansenPacketReader:
    """Continuously polls USB interrupt packets on a background thread without short-timeout aborts."""

    def __init__(self, dev: ShinkansenUSBDevice, read_timeout_ms: int = 250) -> None:
        self._dev = dev
        self._read_timeout_ms = read_timeout_ms
        self._queue: queue.SimpleQueue[tuple[float, ShinkansenState] | None] = queue.SimpleQueue()
        self._stop = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                res = self._dev.read_state(timeout_ms=self._read_timeout_ms)
                if res is not None:
                    self._queue.put((time.monotonic(), res[0]))
        except BaseException as exc:
            if not self._stop.is_set():
                self._error = exc
                self._queue.put(None)

    def _check_error(self) -> None:
        if self._error is not None:
            raise self._error

    def start(self) -> None:
        self._thread.start()

    def pop_all(self, timeout_s: float) -> list[tuple[float, ShinkansenState]]:
        """Wait up to timeout_s for the next packet, then drain all queued packets in order."""
        batch: list[tuple[float, ShinkansenState]] = []
        try:
            first = self._queue.get(timeout=max(0.0, timeout_s))
        except queue.Empty:
            self._check_error()
            return batch
        if first is None:
            self._check_error()
            return batch
        batch.append(first)
        while True:
            try:
                nxt = self._queue.get_nowait()
            except queue.Empty:
                break
            if nxt is None:
                self._queue.put(None)
                break
            batch.append(nxt)
        return batch

    def close(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=1.0)


def _bridge_shinkansen(
    args: argparse.Namespace,
    profile: ControllerProfile,
    *,
    stop_event: threading.Event | None = None,
    on_event: Callable[[dict[str, object]], None] | None = None,
) -> int:
    keepalive_interval = 0.05 if args.backend == "retroarch-udp" else 0.5
    last_tx = 0.0
    last_hw_state: ShinkansenState | None = None
    last_printed_state: ShinkansenState | None = None
    last_snapshot: GamepadSnapshot | None = None
    brake_debounce_ms, brake_bounce_ms, power_debounce_ms = _resolve_filter_timings(args, profile)
    notch_filter = TransitionFilter(
        brake_debounce_ms=brake_debounce_ms,
        brake_bounce_ms=brake_bounce_ms,
        power_debounce_ms=power_debounce_ms,
    )
    stepper: NotchStepper | None = None
    if profile.stepper is not None:
        cfg = replace(profile.stepper, pulse_ms=args.pulse_ms, gap_ms=args.gap_ms)
        stepper = NotchStepper(cfg)

    use_pine = args.leds and profile.enable_pine
    use_retroarch_leds = args.leds and profile.enable_retroarch_leds
    pine_addr = int(args.pine_addr, 0) if args.pine_addr else None
    led_sync: _PineLedSync | _RetroArchLedSync | None
    if use_pine:
        led_sync = _PineLedSync(
            slot=args.pine_slot,
            socket_path=args.pine_socket,
            addr_override=pine_addr,
            allow_rumble=not args.no_rumble,
            verbose=args.verbose,
            on_event=on_event,
        )
    elif use_retroarch_leds:
        led_sync = _RetroArchLedSync(
            host=getattr(args, "retroarch_cmd_host", DEFAULT_RETROARCH_CMD_HOST),
            port=getattr(args, "retroarch_cmd_port", DEFAULT_RETROARCH_CMD_PORT),
            verbose=args.verbose,
            on_event=on_event,
        )
    else:
        led_sync = None

    try:
        with ShinkansenUSBDevice(usb_fd=args.usb_fd) as dev, _build_backend_from_args(args, profile) as pad:
            print(
                f"Bridging Shinkansen {VENDOR_ID:04x}:{PRODUCT_ID:04x} -> {pad.describe()} "
                f"| Profile: {profile.id} ({profile.name}) | LEDs: {'on' if led_sync else 'off'}"
            )
            if profile.notes:
                print(f"Tip: {profile.notes}")
            print("Press Ctrl+C to stop.", flush=True)
            if on_event is not None:
                on_event(
                    {
                        "type": "status",
                        "running": True,
                        "controller": "shinkansen",
                        "profile_id": profile.id,
                        "profile_name": profile.name,
                        "backend": pad.describe(),
                    }
                )

            pad.send_snapshot(GamepadSnapshot())
            last_tx = time.monotonic()

            stop_led = threading.Event()
            led_thread: threading.Thread | None = None
            if led_sync is not None:
                def _led_worker() -> None:
                    while not stop_led.is_set() and (stop_event is None or not stop_event.is_set()):
                        led_sync.tick(dev, time.monotonic())
                        stop_led.wait(0.033)

                led_thread = threading.Thread(target=_led_worker, daemon=True)
                led_thread.start()

            pkt_reader = _ShinkansenPacketReader(dev)
            pkt_reader.start()

            def _apply_hw_state(state: ShinkansenState, ts: float) -> None:
                nonlocal last_hw_state, last_printed_state
                last_hw_state = state
                if state != last_printed_state:
                    if args.verbose:
                        print(_format_shinkansen_state(state), flush=True)
                    if on_event is not None:
                        on_event({"type": "input", "input": _shinkansen_state_to_dict(state)})
                    last_printed_state = state
                if stepper is not None:
                    stepper.update_target(state, now=ts)

            try:
                while stop_event is None or not stop_event.is_set():
                    has_pending = notch_filter.has_pending or (stepper is not None and stepper.has_pending)
                    wait_s = 0.008 if has_pending else (0.016 if keepalive_interval < 0.2 else 0.25)
                    packets = pkt_reader.pop_all(timeout_s=wait_s)
                    now = time.monotonic()

                    if packets:
                        for pkt_ts, raw_state in packets:
                            _apply_hw_state(notch_filter.apply(raw_state, now=pkt_ts), pkt_ts)
                        now = time.monotonic()
                    else:
                        flushed = notch_filter.flush(now=now)
                        if flushed is not None:
                            _apply_hw_state(flushed, now)

                    if last_hw_state is not None:
                        snapshot = build_shinkansen_snapshot(
                            last_hw_state,
                            profile,
                            stepper=stepper,
                            axis_mode_override=args.axis_mode,
                            pedal_as_c=not args.no_pedal_c,
                            now=now,
                        )
                        if snapshot != last_snapshot:
                            pad.send_snapshot(snapshot)
                            last_snapshot = snapshot
                            last_tx = now
                        elif (now - last_tx) >= keepalive_interval:
                            pad.send_keepalive()
                            last_tx = now
                    elif (now - last_tx) >= keepalive_interval:
                        pad.send_keepalive()
                        last_tx = now
            finally:
                pkt_reader.close()
                if led_sync is not None:
                    stop_led.set()
                    if led_thread is not None:
                        led_thread.join(timeout=1.0)
                    led_sync.close(dev)
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    except (FileNotFoundError, RuntimeError, LibUSBError, OJDError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if on_event is not None:
            on_event({"type": "error", "error": str(exc)})
        return 1
    return 0


def _bridge_jet(
    args: argparse.Namespace,
    profile: ControllerProfile,
    *,
    stop_event: threading.Event | None = None,
    on_event: Callable[[dict[str, object]], None] | None = None,
) -> int:
    cal = load_jet_calibration(Path(args.jet_calibration) if args.jet_calibration else None)
    throttle_stepper = (
        ThrottleStepper(pulse_ms=args.pulse_ms, gap_ms=args.gap_ms)
        if (args.jet_throttle_mode == "step" or (args.jet_throttle_mode == "auto" and profile.mode == "flight_step"))
        else None
    )
    keepalive_interval = 0.05 if args.backend == "retroarch-udp" else 0.5
    last_tx = 0.0
    last_snapshot: GamepadSnapshot | None = None
    reader = None

    try:
        reader = _open_calibrated_dongle(cal)
        with _build_backend_from_args(args, profile) as pad:
            info = reader.device_info
            print(
                f"Bridging Jet de Go! ({info.name}) -> {pad.describe()} "
                f"| Profile: {profile.id} ({profile.name})"
            )
            if profile.notes:
                print(f"Tip: {profile.notes}")
            print("Press Ctrl+C to stop.", flush=True)
            if on_event is not None:
                on_event(
                    {
                        "type": "status",
                        "running": True,
                        "controller": "jet",
                        "profile_id": profile.id,
                        "profile_name": profile.name,
                        "backend": pad.describe(),
                    }
                )

            pad.send_snapshot(GamepadSnapshot())
            last_tx = time.monotonic()

            while stop_event is None or not stop_event.is_set():
                now = time.monotonic()
                raw_sample = reader.poll()
                if raw_sample is not None:
                    jet_state = raw_sample.to_jet_state(cal)
                    if throttle_stepper is not None:
                        throttle_stepper.update_target(jet_state.throttle, now=now)
                    snapshot = build_jet_snapshot(
                        jet_state,
                        profile,
                        throttle_stepper=throttle_stepper,
                        throttle_mode=args.jet_throttle_mode,
                        now=now,
                    )
                    if snapshot != last_snapshot:
                        pad.send_snapshot(snapshot)
                        last_snapshot = snapshot
                        last_tx = now
                        if args.verbose:
                            print(_format_jet_state(jet_state), flush=True)
                        if on_event is not None:
                            on_event({"type": "input", "input": _jet_state_to_dict(jet_state)})
                    elif (now - last_tx) >= keepalive_interval:
                        pad.send_keepalive()
                        last_tx = now
                elif (now - last_tx) >= keepalive_interval:
                    pad.send_keepalive()
                    last_tx = now
                time.sleep(0.01)
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    except (RuntimeError, OJDError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if on_event is not None:
            on_event({"type": "error", "error": str(exc)})
        return 1
    finally:
        if reader is not None:
            reader.close()
    return 0


def cmd_bridge(
    args: argparse.Namespace,
    *,
    stop_event: threading.Event | None = None,
    on_event: Callable[[dict[str, object]], None] | None = None,
) -> int:
    """Bridge the Taito Shinkansen or Jet de Go! controller to the selected system profile."""
    raw_prof = str(getattr(args, "profile", "pcsx2-shinkansen")).strip().lower()
    try:
        if raw_prof == "auto":
            detected = detect_active_emulator_and_game(
                controller=getattr(args, "controller", "auto"),
                pine_slot=getattr(args, "pine_slot", PINE_DEFAULT_SLOT),
                pine_socket=getattr(args, "pine_socket", None),
                retroarch_cmd_host=getattr(args, "retroarch_cmd_host", DEFAULT_RETROARCH_CMD_HOST),
                retroarch_cmd_port=getattr(args, "retroarch_cmd_port", DEFAULT_RETROARCH_CMD_PORT),
            )
            matched_id = detected.get("matched_profile_id")
            if isinstance(matched_id, str) and matched_id:
                profile = resolve_profile(matched_id)
                print(
                    f"[AUTO] Detected {detected.get('emulator') or 'emulator'}"
                    + (f" ({detected.get('game_title')})" if detected.get("game_title") else "")
                    + f" -> {profile.id}",
                    flush=True,
                )
            else:
                profile = resolve_profile(_load_last_profile())
                print(f"[AUTO] No active emulator detected; using last profile {profile.id!r}.", flush=True)
        elif raw_prof in GAME_CATALOG_MAP:
            profile = resolve_profile(GAME_CATALOG_MAP[raw_prof].profile_id)
        else:
            profile = resolve_profile(raw_prof)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        if on_event is not None:
            on_event({"type": "error", "error": str(exc)})
        return 1

    if args.controller != "auto" and args.controller != profile.controller:
        print(
            f"Note: Profile {profile.id!r} targets controller={profile.controller!r}; "
            f"using controller={args.controller!r} as requested.",
            flush=True,
        )
    controller = profile.controller if args.controller == "auto" else args.controller
    _save_last_profile(profile.id)

    if controller == "jet":
        return _bridge_jet(args, profile, stop_event=stop_event, on_event=on_event)
    return _bridge_shinkansen(args, profile, stop_event=stop_event, on_event=on_event)


def cmd_led_test(args: argparse.Namespace) -> int:
    """Sweep the Shinkansen controller's 7-segment displays, LED bars, door lamp, and optional rumble."""
    try:
        with ShinkansenUSBDevice(usb_fd=args.usb_fd) as dev:
            print(f"Testing LED panel on {VENDOR_ID:04x}:{PRODUCT_ID:04x}...")
            try:
                for step in range(0, 23):
                    speed = round(step * (300 / 22))
                    out = ShinkansenOutput(
                        left_rumble=args.rumble and (step in (4, 5)),
                        right_rumble=args.rumble and (step in (12, 13)),
                        door_lamp=(step % 4 < 2),
                        limit_approach=min(10, step // 2),
                        speed_gauge=step,
                        speedometer=speed,
                        atc_limit=270,
                    )
                    dev.write_output(out)
                    time.sleep(args.step_delay)
                if getattr(args, "probe_all", False):
                    # Keep rumble bytes 0x00 while asserting all unused bits in bytes 2..7
                    print(
                        "Probing all non-rumble output bits (b2=0xFA, b3=0xFF, b4=0x88, b5=0xF8, b6=0x88, b7=0xF8) for 2.5s..."
                    )
                    dev.write_raw_output(bytes([0x00, 0x00, 0xFA, 0xFF, 0x88, 0xF8, 0x88, 0xF8]))
                    time.sleep(2.5)
            finally:
                dev.write_output(ShinkansenOutput())
            print("LED test complete.")
    except (FileNotFoundError, RuntimeError, LibUSBError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_profiles(_args: argparse.Namespace) -> int:
    """List all supported train simulator and flight simulator controller profiles."""
    print("Taito Shinkansen Controller (0ae4:0005) — Train Profiles:")
    for p in TRAIN_PROFILES:
        print(f"  {p.id:<22} | {p.system:<22} | {p.emulators}")
    print("\nTaito Jet de Go! PS1 Controller (TCPP-20005 via PS1-USB Dongle) — Flight Profiles:")
    for p in JET_PROFILES:
        print(f"  {p.id:<22} | {p.system:<22} | {p.emulators}")
    return 0


def cmd_calibrate_dongle(args: argparse.Namespace) -> int:
    """Run interactive calibration for a PS1-to-USB dongle with Jet de Go! controller."""
    try:
        out_path = Path(args.output) if args.output else None
        run_interactive_calibration(save_path=out_path)
        return 0
    except (RuntimeError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def cmd_retroarch_config(args: argparse.Namespace) -> int:
    """Export or install RetroArch autoconfig (.cfg) and core remap (.rmp) files."""
    if args.install:
        base = default_retroarch_home()
    else:
        base = Path(args.output_dir)
    created = generate_retroarch_files(base)
    print(f"Generated {len(created)} RetroArch config files under {base}:")
    for path in created:
        print(f"  - {path}")
    print("\nRetroArch Tips:")
    print(f"  - Autoconfig folder: {default_retroarch_autoconfig_root()}")
    print("  - macOS RetroArch uses `hid` by default; RetroArch profiles auto-select OJD `SDLCompatible` (045e:0b13).")
    print("  - For PS1 Shinkansen LEDs in RetroArch: enable Settings -> Network -> Network Commands (port 55355)")
    print("    and run Densha de Go! 1/2/Pro/Nagoya or Kisha de Go! under Beetle PSX (or SwanStation with Achievements ON).")
    print("  - For Android (unrooted) or LAN play: in RetroArch enable Settings -> Network -> Network Gamepad (port 55400)")
    print("    and run: taito-controller-adapter bridge --profile retroarch-ps1 --backend retroarch-udp --retroarch-host <IP>")
    return 0


def cmd_udev_rules(_args: argparse.Namespace) -> int:
    """Print Linux udev rules for 0ae4:0005 and /dev/uinput."""
    print(UDEV_RULES_CONTENT, end="")
    return 0


def cmd_setup_check(args: argparse.Namespace) -> int:
    """Check dependencies, hardware access, virtual gamepad backends, and emulators across platforms."""
    ok = True
    plat = sys.platform
    default_backend = detect_default_backend()
    print(f"Platform: {plat} | Default gamepad backend: {default_backend}")

    try:
        lib_path = find_libusb_path()
        print(f"[OK] libusb found: {lib_path}")
    except FileNotFoundError as exc:
        print(f"[MISSING] {exc}")
        ok = False

    try:
        with ShinkansenUSBDevice(usb_fd=args.usb_fd):
            print(f"[OK] Shinkansen controller {VENDOR_ID:04x}:{PRODUCT_ID:04x} opened and interface 0 claimed")
    except Exception as exc:
        print(f"[INFO] Shinkansen controller {VENDOR_ID:04x}:{PRODUCT_ID:04x}: {exc}")

    if plat == "darwin":
        ojd_app = Path("/Applications/OpenJoystickDriver.app")
        print(f"[{'OK' if ojd_app.exists() else 'MISSING'}] OpenJoystickDriver.app: {ojd_app}")
        if not ojd_app.exists():
            ok = False
        ojd_bin = find_ojd_binary()
        if ojd_bin:
            print(f"[OK] ojd CLI found: {ojd_bin}")
            try:
                status = query_ojd_access_status()
                enabled = status.get("enabled")
                print(f"[{'OK' if enabled else 'WARN'}] OJD endpoint enabled={enabled}, socket={status.get('socketPath')}")
                if not enabled:
                    ok = False
            except Exception as exc:
                print(f"[WARN] Could not query ojd access status: {exc}")
                ok = False
        else:
            print("[MISSING] `ojd` CLI not found")
            ok = False

        try:
            resolve_token()
            print("[OK] OJD token available")
        except OJDError:
            print(f"[WARN] No OJD token configured (run `ojd access grant --token densha --scope control` -> {DEFAULT_TOKEN_PATH})")
            ok = False

        for app_glob in ("RetroArch*.app", "PCSX2*.app", "DuckStation*.app", "Dolphin*.app", "PPSSPP*.app", "RPCS3*.app"):
            found = sorted(Path("/Applications").glob(app_glob))
            if found:
                print(f"[OK] Emulator installed: {found[0]}")

        ra_info = inspect_retroarch_setup()
        if ra_info["cfg_exists"]:
            cores = ra_info["installed_cores"]
            print(
                f"[OK] RetroArch joypad driver={ra_info['joypad_driver']!r}, "
                f"network_cmd={ra_info['network_cmd']}, train-capable cores={len(cores)}"
            )
            if not ra_info["network_cmd"]:
                print(
                    "[INFO] RetroArch Network Commands disabled (`network_cmd_enable = \"true\"` needed for PS1 LEDs; use Beetle PSX)"
                )

    elif plat.startswith("win"):
        try:
            import vgamepad  # type: ignore[import-not-found]  # noqa: F401
            print("[OK] vgamepad (ViGEmBus) installed")
        except ImportError:
            print("[MISSING] `vgamepad` not installed (run: pip install vgamepad)")
            ok = False
    else:
        if is_android():
            print("[OK] Android/Termux detected; use `termux-usb` + `--backend retroarch-udp` (port 55400) unless rooted.")
        uinput = Path("/dev/uinput")
        if uinput.exists():
            rw = os.access(uinput, os.W_OK)
            print(f"[{'OK' if rw else 'WARN'}] /dev/uinput exists (writable={rw})")
        else:
            print("[INFO] /dev/uinput not present (normal on unrooted Android; use --backend retroarch-udp)")

    cal_path = DEFAULT_JET_CALIBRATION_PATH
    if cal_path.exists():
        print(f"[OK] Jet de Go! dongle calibration found: {cal_path}")
    else:
        print(f"[INFO] Jet de Go! dongle calibration not yet saved (run `calibrate-dongle` if using PS1-to-USB dongle)")

    pine_enabled, pine_slot = read_pcsx2_pine_setting()
    pine_sock = resolve_pine_socket_path(slot=pine_slot)
    if pine_enabled is True:
        state_str = "listening" if pine_sock.exists() else "enabled (start PCSX2 to create socket)"
        print(f"[OK] PCSX2 PINE {state_str}: {pine_sock}")
    elif pine_enabled is False:
        print("[INFO] PCSX2 PINE disabled (enable Settings -> Advanced -> Enable PINE for LED panel sync)")
    else:
        print(f"[INFO] PCSX2 PINE socket path: {pine_sock}")

    return 0 if ok else 1


def cmd_gui(args: argparse.Namespace) -> int:
    """Launch the cross-platform Neo-Zen Web/PWA GUI server."""
    from .gui_server import run_gui_server

    return run_gui_server(args)


def cmd_menu(args: argparse.Namespace) -> int:
    """Interactive terminal menu for selecting controller, system profile, and tools."""
    last_id = _load_last_profile()

    while True:
        print("\n============================================================")
        print("  Taito Controller Adapter")
        print(f"  Platform: {sys.platform} | Default Backend: {detect_default_backend()}")
        print(f"  Last Profile: {last_id}")
        print("============================================================")
        print("  0) Quick Start Last Profile (" + last_id + ")")
        print("\n  --- Shinkansen Train Controller (0ae4:0005) ---")
        for idx, p in enumerate(TRAIN_PROFILES, start=1):
            print(f"  {idx:2d}) {p.name:<50} [{p.id}]")
        jet_start = len(TRAIN_PROFILES) + 1
        print("\n  --- Jet de Go! PS1 Controller (PS1-to-USB Dongle) ---")
        for offset, p in enumerate(JET_PROFILES):
            print(f"  {jet_start + offset:2d}) {p.name:<50} [{p.id}]")

        print("\n  --- Tools & Setup ---")
        print("  G) Launch Neo-Zen Web GUI (Windows / macOS / Linux / Android / iPadOS / iOS)")
        print("  C) Calibrate Jet de Go! PS1-to-USB Dongle")
        print("  R) Export/Install RetroArch Configs (.cfg & .rmp)")
        print("  A) Launch Bridge via RetroArch Network Gamepad (UDP 55400 / Android & LAN)")
        print("  M) Monitor Live Controller Inputs")
        print("  L) Test Shinkansen LEDs & Rumble")
        print("  S) Run Setup Check")
        print("  Q) Quit")

        try:
            choice = input("\nSelect option [0]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            return 0

        if not choice:
            choice = "0"
        upper = choice.upper()
        if upper == "Q":
            return 0
        if upper == "G":
            g_args = replace_bridge_args(
                args,
                gui_host=getattr(args, "gui_host", "0.0.0.0"),
                gui_port=getattr(args, "gui_port", 8765),
                gui_read_only=getattr(args, "gui_read_only", False),
                no_browser=getattr(args, "no_browser", False),
            )
            cmd_gui(g_args)
            continue
        if upper == "0":
            b_args = replace_bridge_args(args, profile=last_id)
            cmd_bridge(b_args)
            continue
        if upper == "C":
            cmd_calibrate_dongle(argparse.Namespace(output=None))
            continue
        if upper == "R":
            install_ans = input("Install directly into RetroArch user folder? [Y/n]: ").strip().lower()
            if install_ans in ("", "y", "yes"):
                cmd_retroarch_config(argparse.Namespace(install=True, output_dir="retroarch-configs"))
            else:
                cmd_retroarch_config(argparse.Namespace(install=False, output_dir="retroarch-configs"))
            continue
        if upper == "A":
            from .gui_server import DEFAULT_GUI_PORT, detect_tailscale_status

            ts = detect_tailscale_status(DEFAULT_GUI_PORT)
            if ts.get("ip"):
                print(f"  This Host Tailscale: {ts['ip']} ({ts.get('dns_name') or 'no MagicDNS'})")
            peers = [p for p in (ts.get("peers") or []) if isinstance(p, dict) and p.get("ip")]
            if peers:
                print("  Tailscale Peers:")
                for p in peers[:6]:
                    tag = "online" if p.get("online") else "offline"
                    print(f"    - {p.get('name')}: {p.get('ip')} ({tag})")
            host = input("RetroArch IP/host [127.0.0.1]: ").strip() or "127.0.0.1"
            port_str = input("RetroArch Network Gamepad port [55400]: ").strip() or "55400"
            prof_str = input(f"Profile ID [{last_id}]: ").strip() or last_id
            b_args = replace_bridge_args(
                args,
                profile=prof_str,
                backend="retroarch-udp",
                retroarch_host=host,
                retroarch_port=int(port_str),
            )
            cmd_bridge(b_args)
            continue
        if upper == "M":
            ctrl = input("Controller to monitor (shinkansen / jet) [shinkansen]: ").strip().lower() or "shinkansen"
            cmd_monitor(
                argparse.Namespace(
                    controller=ctrl,
                    raw=True,
                    show_transitions=False,
                    timestamps=True,
                    changes_only=True,
                    count=0,
                    duration=0.0,
                    usb_fd=args.usb_fd,
                    jet_calibration=args.jet_calibration,
                )
            )
            continue
        if upper == "L":
            cmd_led_test(argparse.Namespace(rumble=True, step_delay=0.08, usb_fd=args.usb_fd))
            continue
        if upper == "S":
            cmd_setup_check(argparse.Namespace(usb_fd=args.usb_fd))
            continue

        if choice.isdigit():
            num = int(choice)
            if 1 <= num <= len(ALL_PROFILES):
                selected = ALL_PROFILES[num - 1]
                last_id = selected.id
                b_args = replace_bridge_args(args, profile=selected.id)
                cmd_bridge(b_args)
                continue

        print(f"Invalid selection: {choice!r}")


def replace_bridge_args(base: argparse.Namespace, **overrides: object) -> argparse.Namespace:
    """Create a fresh Namespace for cmd_bridge from menu defaults plus overrides."""
    defaults: dict[str, object] = {
        "profile": "pcsx2-shinkansen",
        "controller": "auto",
        "backend": getattr(base, "backend", "auto"),
        "token": getattr(base, "token", None),
        "token_name": getattr(base, "token_name", "densha"),
        "persona": getattr(base, "persona", "auto"),
        "socket": getattr(base, "socket", None),
        "uinput_persona": getattr(base, "uinput_persona", "linux-gamepad"),
        "uinput_device": getattr(base, "uinput_device", "/dev/uinput"),
        "vigem_mode": getattr(base, "vigem_mode", "xbox360"),
        "retroarch_host": getattr(base, "retroarch_host", "127.0.0.1"),
        "retroarch_port": getattr(base, "retroarch_port", 55400),
        "retroarch_cmd_host": getattr(base, "retroarch_cmd_host", DEFAULT_RETROARCH_CMD_HOST),
        "retroarch_cmd_port": getattr(base, "retroarch_cmd_port", DEFAULT_RETROARCH_CMD_PORT),
        "usb_fd": getattr(base, "usb_fd", None),
        "axis_mode": getattr(base, "axis_mode", None),
        "no_pedal_c": getattr(base, "no_pedal_c", False),
        "leds": getattr(base, "leds", True),
        "no_rumble": getattr(base, "no_rumble", False),
        "pine_slot": getattr(base, "pine_slot", PINE_DEFAULT_SLOT),
        "pine_socket": getattr(base, "pine_socket", None),
        "pine_addr": getattr(base, "pine_addr", None),
        "debounce_ms": getattr(base, "debounce_ms", None),
        "bounce_ms": getattr(base, "bounce_ms", None),
        "pulse_ms": getattr(base, "pulse_ms", 70.0),
        "gap_ms": getattr(base, "gap_ms", 65.0),
        "jet_calibration": getattr(base, "jet_calibration", None),
        "jet_throttle_mode": getattr(base, "jet_throttle_mode", "auto"),
        "verbose": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _add_common_bridge_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--profile",
        default="pcsx2-shinkansen",
        help="Target system/game profile, game ID, or 'auto' (see `profiles`)",
    )
    parser.add_argument(
        "--controller",
        default="auto",
        choices=("auto", "shinkansen", "jet"),
        help="Physical controller input source (default: auto from profile)",
    )
    parser.add_argument(
        "--backend",
        default="auto",
        choices=("auto", "ojd", "uinput", "vigem", "retroarch-udp"),
        help="Virtual gamepad backend (default: auto for current OS)",
    )
    parser.add_argument("--token", help="OJD endpoint token (macOS)")
    parser.add_argument("--token-name", default="densha", help="OJD token name (macOS)")
    parser.add_argument(
        "--persona",
        default="auto",
        choices=("auto", "DualSenseCompatible", "SDLCompatible", "Generic", "GameControllerCompatible"),
        help="OJD virtual gamepad persona (macOS; default: auto per profile)",
    )
    parser.add_argument("--socket", help="Explicit OJD endpoint Unix socket path (macOS)")
    parser.add_argument("--uinput-persona", default="linux-gamepad", choices=("linux-gamepad", "xbox360"))
    parser.add_argument("--uinput-device", default="/dev/uinput", help="Linux uinput device path")
    parser.add_argument("--vigem-mode", default="xbox360", choices=("xbox360", "ds4"), help="Windows ViGEm gamepad type")
    parser.add_argument("--retroarch-host", default="127.0.0.1", help="RetroArch Network Gamepad target IP/host")
    parser.add_argument("--retroarch-port", type=int, default=55400, help="RetroArch Network Gamepad UDP port")
    parser.add_argument(
        "--retroarch-cmd-host",
        default=DEFAULT_RETROARCH_CMD_HOST,
        help="RetroArch Network Command UDP host for PS1 LED sync (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--retroarch-cmd-port",
        type=int,
        default=DEFAULT_RETROARCH_CMD_PORT,
        help="RetroArch Network Command UDP port for PS1 LED sync (default: 55355)",
    )
    parser.add_argument("--usb-fd", type=int, default=None, help="Android termux-usb file descriptor to wrap")
    parser.add_argument(
        "--axis-mode",
        default=None,
        choices=("triggers", "sticks", "combined-stick", "dual-stick-switch"),
        help="Override axis mapping for native/dual-stick profiles",
    )
    parser.add_argument("--no-pedal-c", action="store_true", help="Do not map foot pedal to C / East button")
    parser.add_argument("--no-leds", dest="leds", action="store_false", help="Disable PCSX2 PINE LED/7-segment sync")
    parser.add_argument("--no-rumble", action="store_true", help="Keep LEDs synced via PINE but disable handle rumble")
    parser.add_argument("--pine-slot", type=int, default=PINE_DEFAULT_SLOT, help="PCSX2 PINE slot (default: 28011)")
    parser.add_argument("--pine-socket", help="Explicit PCSX2 PINE Unix socket path")
    parser.add_argument("--pine-addr", help="Override 8-byte EE RAM output buffer address (hex)")
    parser.add_argument(
        "--debounce-ms",
        type=float,
        default=None,
        help="Optional notch settle time in ms (default: 0 ms)",
    )
    parser.add_argument(
        "--bounce-ms",
        type=float,
        default=None,
        help="Optional extra brake dwell in ms after oscillation (default: 0 ms)",
    )
    parser.add_argument("--pulse-ms", type=float, default=70.0, help="Step-pulser button hold duration in ms")
    parser.add_argument("--gap-ms", type=float, default=65.0, help="Step-pulser inter-tap gap in ms")
    parser.add_argument("--jet-calibration", help="Path to Jet de Go! PS1-to-USB dongle calibration JSON")
    parser.add_argument(
        "--jet-throttle-mode",
        default="auto",
        choices=("auto", "step", "axis"),
        help="Jet de Go! throttle translation mode",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Print decoded controller and LED changes")
    parser.set_defaults(leds=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taito-controller-adapter",
        description="Taito Controller Adapter: cross-platform Shinkansen & Jet de Go! bridge for PCSX2, RetroArch, and simulators",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    mon = sub.add_parser("monitor", help="Read and decode live packets from Shinkansen or Jet de Go! controller")
    mon.add_argument("--controller", default="shinkansen", choices=("shinkansen", "jet"))
    mon.add_argument("--raw", action="store_true", help="Include raw hex bytes or dongle axes")
    mon.add_argument("--show-transitions", action="store_true", help="Show raw 0xFF between-notch transitions")
    mon.add_argument("--timestamps", action="store_true", help="Prefix each line with elapsed seconds")
    mon.add_argument("--all", dest="changes_only", action="store_false", help="Print duplicate packets too")
    mon.add_argument("--count", type=int, default=0, help="Exit after N decoded packets")
    mon.add_argument("--duration", type=float, default=0.0, help="Exit after N seconds")
    mon.add_argument("--usb-fd", type=int, default=None, help="Android termux-usb file descriptor")
    mon.add_argument("--jet-calibration", help="Path to Jet de Go! dongle calibration JSON")
    mon.set_defaults(func=cmd_monitor, changes_only=True)

    br = sub.add_parser("bridge", help="Bridge controller inputs to a virtual gamepad or RetroArch UDP")
    _add_common_bridge_args(br)
    br.set_defaults(func=cmd_bridge)

    mn = sub.add_parser("menu", help="Interactive menu to pick controller, target system, or setup tools")
    _add_common_bridge_args(mn)
    mn.set_defaults(func=cmd_menu)

    gui = sub.add_parser("gui", help="Launch Neo-Zen Web/PWA GUI with live gauges, meters, and selection")
    _add_common_bridge_args(gui)
    gui.add_argument(
        "--gui-host",
        default="0.0.0.0",
        help="HTTP bind address: 0.0.0.0 (LAN+Tailscale), 'tailscale' (auto Tailscale IPv4), 127.0.0.1, or explicit IP",
    )
    gui.add_argument("--gui-port", type=int, default=8765, help="HTTP port for the GUI server (default: 8765)")
    gui.add_argument(
        "--gui-read-only",
        action="store_true",
        help="Serve telemetry gauges/meters in view-only mode (blocks remote start/stop/config changes)",
    )
    gui.add_argument("--no-browser", action="store_true", help="Do not automatically open the local web browser")
    gui.set_defaults(func=cmd_gui)

    profs = sub.add_parser("profiles", help="List all supported train and flight simulator profiles")
    profs.set_defaults(func=cmd_profiles)

    cal = sub.add_parser("calibrate-dongle", help="Interactive calibration wizard for PS1-to-USB Jet de Go! dongle")
    cal.add_argument("--output", help=f"Output path (default: {DEFAULT_JET_CALIBRATION_PATH})")
    cal.set_defaults(func=cmd_calibrate_dongle)

    ra = sub.add_parser("retroarch-config", help="Generate RetroArch autoconfig (.cfg) and remap (.rmp) files")
    ra.add_argument("--install", action="store_true", help="Install directly into RetroArch user config directory")
    ra.add_argument("--output-dir", default="retroarch-configs", help="Target directory when not using --install")
    ra.set_defaults(func=cmd_retroarch_config)

    udev = sub.add_parser("udev-rules", help="Print Linux udev rules for 0ae4:0005 and /dev/uinput")
    udev.set_defaults(func=cmd_udev_rules)

    led = sub.add_parser("led-test", help="Sweep Shinkansen LEDs, 7-segment displays, and door lamp")
    led.add_argument("--rumble", action="store_true", help="Also pulse left and right handle rumble motors")
    led.add_argument("--probe-all", action="store_true", help="Also assert all unused non-rumble output bits for 2.5s")
    led.add_argument("--step-delay", type=float, default=0.08, help="Delay between sweep steps in seconds")
    led.add_argument("--usb-fd", type=int, default=None, help="Android termux-usb file descriptor")
    led.set_defaults(func=cmd_led_test)

    chk = sub.add_parser("setup-check", help="Check platform dependencies, controller hardware, and emulators")
    chk.add_argument("--usb-fd", type=int, default=None, help="Android termux-usb file descriptor")
    chk.set_defaults(func=cmd_setup_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
