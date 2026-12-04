"""CLI entrypoint for monitoring and bridging the Taito Shinkansen controller."""

from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

from .ojd_client import (
    DEFAULT_TOKEN_PATH,
    OJDError,
    OJDVirtualGamepad,
    find_ojd_binary,
    query_ojd_access_status,
    resolve_token,
)
from .pine_client import (
    EMU_PAUSED,
    EMU_RUNNING,
    PINE_DEFAULT_SLOT,
    PINEClient,
    PINEError,
    find_game_profile,
    read_pcsx2_pine_setting,
    resolve_pine_socket_path,
)
from .protocol import (
    PRODUCT_ID,
    VENDOR_ID,
    ShinkansenOutput,
    ShinkansenState,
    TransitionFilter,
)
from .usb_controller import LibUSBError, ShinkansenUSBDevice, find_libusb_path


def _format_state(state: ShinkansenState, raw: bytes | None = None) -> str:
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


def cmd_monitor(args: argparse.Namespace) -> int:
    """Read live USB packets from the Shinkansen controller and print decoded state."""
    start = time.monotonic()
    last_state: ShinkansenState | None = None
    packets_seen = 0
    notch_filter = None if args.show_transitions else TransitionFilter()

    try:
        with ShinkansenUSBDevice() as dev:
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
                print(prefix + _format_state(state, raw=raw if args.raw else None), flush=True)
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


class _PineLedSync:
    """Polls PCSX2 PINE telemetry and pushes changes to the Shinkansen LED/rumble hardware."""

    def __init__(
        self,
        slot: int = PINE_DEFAULT_SLOT,
        socket_path: str | None = None,
        addr_override: int | None = None,
        allow_rumble: bool = True,
        verbose: bool = False,
    ) -> None:
        self.client = PINEClient(
            socket_path=Path(socket_path) if socket_path else None,
            slot=slot,
        )
        self.addr_override = addr_override
        self.allow_rumble = allow_rumble
        self.verbose = verbose
        self._last_connect_try = 0.0
        self._last_poll = 0.0
        self._last_payload: bytes | None = None
        self._active_serial: str | None = None
        self._active_addr: int | None = addr_override
        self._warned_unsupported: str | None = None

    def _clear_hardware(self, dev: ShinkansenUSBDevice) -> None:
        zero = b"\x00" * 8
        if self._last_payload != zero:
            dev.write_raw_output(zero)
            self._last_payload = zero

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
                    # Silence rumble motors immediately while paused.
                    paused = b"\x00\x00" + self._last_payload[2:]
                    if paused != self._last_payload:
                        dev.write_raw_output(paused)
                        self._last_payload = paused
                else:
                    self._clear_hardware(dev)
                    self._active_serial = None
                return

            if self.addr_override is not None:
                addr = self.addr_override
            else:
                serial = self.client.game_id()
                if serial != self._active_serial:
                    self._active_serial = serial
                    profile = find_game_profile(serial)
                    if profile is None:
                        self._active_addr = None
                        if serial and serial != self._warned_unsupported:
                            self._warned_unsupported = serial
                            print(
                                f"[PINE] Game {serial} has no LED profile (use --pine-addr if known).",
                                flush=True,
                            )
                        return
                    self._active_addr = profile.output_addr
                    self._warned_unsupported = None
                    print(f"[PINE] Syncing LED panel for {profile.serial} ({profile.title}).", flush=True)
                addr = self._active_addr  # type: ignore[assignment]
                if addr is None:
                    return

            raw = self.client.read64(addr) if (addr % 8 == 0) else self.client.read_bytes(addr, 8)
            if not self.allow_rumble:
                raw = b"\x00\x00" + raw[2:]
            if raw != self._last_payload:
                dev.write_raw_output(raw)
                self._last_payload = raw
                if self.verbose:
                    out = ShinkansenOutput.from_bytes(raw)
                    speed_str = " ---" if out.speedometer > 999 else f"{out.speedometer:4d}"
                    atc_str = " ---" if out.atc_limit > 999 else f"{out.atc_limit:4d}"
                    print(
                        f"[LED] Speed={speed_str} ATC={atc_str} "
                        f"Gauge={out.speed_gauge:2d}/22 Appr={out.limit_approach:2d}/10 "
                        f"Door={'ON' if out.door_lamp else 'off'}",
                        flush=True,
                    )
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


def cmd_bridge(args: argparse.Namespace) -> int:
    """Bridge the Shinkansen controller via libusb into an OpenJoystickDriver virtual gamepad."""
    try:
        token = resolve_token(args.token)
    except OJDError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    keepalive_interval = 0.5
    last_tx = 0.0
    last_state: ShinkansenState | None = None
    notch_filter = TransitionFilter(
        brake_debounce_ms=args.debounce_ms,
        brake_bounce_ms=args.bounce_ms,
    )
    pine_addr = int(args.pine_addr, 0) if args.pine_addr else None
    led_sync = (
        _PineLedSync(
            slot=args.pine_slot,
            socket_path=args.pine_socket,
            addr_override=pine_addr,
            allow_rumble=not args.no_rumble,
            verbose=args.verbose,
        )
        if args.leds
        else None
    )

    try:
        with ShinkansenUSBDevice() as dev, OJDVirtualGamepad(
            token=token,
            token_name=args.token_name,
            persona=args.persona,
            socket_path=args.socket,
        ) as pad:
            print(
                f"Bridging {VENDOR_ID:04x}:{PRODUCT_ID:04x} -> OJD ({args.persona}, "
                f"axis_mode={args.axis_mode}, leds={'on' if led_sync else 'off'}). "
                "Press Ctrl+C to stop."
            )
            # Send an initial neutral frame so PCSX2 sees the gamepad immediately.
            pad.send_frame({"axes": {"LeftTrigger": 0.0, "RightTrigger": 0.0}} if args.axis_mode == "triggers" else {})
            last_tx = time.monotonic()

            stop_led = threading.Event()
            led_thread: threading.Thread | None = None
            if led_sync is not None:
                def _led_worker() -> None:
                    while not stop_led.is_set():
                        led_sync.tick(dev, time.monotonic())
                        stop_led.wait(0.033)

                led_thread = threading.Thread(target=_led_worker, daemon=True)
                led_thread.start()

            try:
                while True:
                    timeout_ms = 10 if notch_filter.has_pending else 250
                    result = dev.read_state(timeout_ms=timeout_ms)
                    now = time.monotonic()
                    if result is not None:
                        raw_state, _ = result
                        state: ShinkansenState | None = notch_filter.apply(raw_state, now=now)
                    else:
                        state = notch_filter.flush(now=now)

                    if state is not None and state != last_state:
                        frame = state.to_ojd_frame(
                            axis_mode=args.axis_mode,
                            pedal_as_c=not args.no_pedal_c,
                        )
                        pad.send_frame(frame)
                        last_state = state
                        last_tx = now
                        if args.verbose:
                            print(_format_state(state), flush=True)
                    elif (now - last_tx) >= keepalive_interval:
                        pad.send_keepalive()
                        last_tx = now
            finally:
                if led_sync is not None:
                    stop_led.set()
                    if led_thread is not None:
                        led_thread.join(timeout=1.0)
                    led_sync.close(dev)
    except KeyboardInterrupt:
        print("\nBridge stopped.")
    except (FileNotFoundError, RuntimeError, LibUSBError, OJDError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_led_test(args: argparse.Namespace) -> int:
    """Sweep the Shinkansen controller's 7-segment displays, LED bars, door lamp, and optional rumble."""
    try:
        with ShinkansenUSBDevice() as dev:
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
            finally:
                dev.write_output(ShinkansenOutput())
            print("LED test complete.")
    except (FileNotFoundError, RuntimeError, LibUSBError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_setup_check(_args: argparse.Namespace) -> int:
    """Check macOS dependencies, USB hardware access, OpenJoystickDriver, and PCSX2."""
    ok = True

    try:
        lib_path = find_libusb_path()
        print(f"[OK] libusb found: {lib_path}")
    except FileNotFoundError as exc:
        print(f"[MISSING] {exc}")
        ok = False

    try:
        with ShinkansenUSBDevice():
            print(f"[OK] Controller {VENDOR_ID:04x}:{PRODUCT_ID:04x} opened and interface 0 claimed")
    except Exception as exc:
        print(f"[FAIL] Controller {VENDOR_ID:04x}:{PRODUCT_ID:04x}: {exc}")
        ok = False

    ojd_app = Path("/Applications/OpenJoystickDriver.app")
    if ojd_app.exists():
        print(f"[OK] OpenJoystickDriver installed: {ojd_app}")
    else:
        print("[MISSING] /Applications/OpenJoystickDriver.app not found")
        ok = False

    ojd_bin = find_ojd_binary()
    if ojd_bin:
        print(f"[OK] ojd CLI found: {ojd_bin}")
        try:
            status = query_ojd_access_status()
            enabled = status.get("enabled")
            sock = status.get("socketPath")
            print(f"[{'OK' if enabled else 'WARN'}] OJD endpoint enabled={enabled}, socket={sock}")
            if not enabled:
                print("      Run: ojd access enable")
                ok = False
        except Exception as exc:
            print(f"[WARN] Could not query ojd access status: {exc}")
            ok = False
    else:
        print("[MISSING] `ojd` CLI not found (in OpenJoystickDriver: Settings -> Advanced -> Install Command-Line Tool)")
        ok = False

    try:
        resolve_token()
        print("[OK] OJD token available (OJD_TOKEN or saved config)")
    except OJDError:
        print(f"[WARN] No OJD token configured (run `ojd access grant --token densha --scope control` and save to {DEFAULT_TOKEN_PATH})")
        ok = False

    pcsx2_candidates = sorted(Path("/Applications").glob("PCSX2*.app"))
    if pcsx2_candidates:
        print(f"[OK] PCSX2 found: {pcsx2_candidates[0]}")
    else:
        print("[WARN] PCSX2 app not found in /Applications")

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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="densha-shinkansen",
        description="macOS libusb bridge for the Taito Densha de GO! Shinkansen controller (TCPP-20011) and PCSX2",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    mon = sub.add_parser("monitor", help="Read and decode live USB packets from the controller")
    mon.add_argument("--raw", action="store_true", help="Include raw hex bytes")
    mon.add_argument("--show-transitions", action="store_true", help="Show raw 0xFF between-notch transitions")
    mon.add_argument("--timestamps", action="store_true", help="Prefix each line with elapsed seconds")
    mon.add_argument("--all", dest="changes_only", action="store_false", help="Print duplicate packets too")
    mon.add_argument("--count", type=int, default=0, help="Exit after N decoded packets")
    mon.add_argument("--duration", type=float, default=0.0, help="Exit after N seconds")
    mon.set_defaults(func=cmd_monitor, changes_only=True)

    br = sub.add_parser("bridge", help="Bridge controller inputs to OpenJoystickDriver virtual gamepad")
    br.add_argument("--token", help="OJD endpoint token (defaults to OJD_TOKEN or ~/.config/densha-shinkansen/ojd_token)")
    br.add_argument("--token-name", default="densha", help="OJD token name passed to `ojd access grant --token`")
    br.add_argument(
        "--persona",
        default="DualSenseCompatible",
        choices=("DualSenseCompatible", "SDLCompatible", "Generic", "GameControllerCompatible"),
        help="OJD virtual gamepad persona (default: DualSenseCompatible)",
    )
    br.add_argument(
        "--axis-mode",
        default="triggers",
        choices=("triggers", "sticks", "combined-stick"),
        help="Virtual gamepad axis mapping (default: triggers -> LeftTrigger=Brake, RightTrigger=Power)",
    )
    br.add_argument("--socket", help="Explicit OJD endpoint Unix socket path")
    br.add_argument("--no-pedal-c", action="store_true", help="Do not map foot pedal to C / East button")
    br.add_argument("--no-leds", dest="leds", action="store_false", help="Disable PCSX2 PINE LED/7-segment sync")
    br.add_argument("--no-rumble", action="store_true", help="Keep LEDs synced via PINE but disable handle rumble")
    br.add_argument("--pine-slot", type=int, default=PINE_DEFAULT_SLOT, help="PCSX2 PINE slot (default: 28011)")
    br.add_argument("--pine-socket", help="Explicit PCSX2 PINE Unix socket path")
    br.add_argument("--pine-addr", help="Override 8-byte EE RAM output buffer address (hex, e.g. 0x0028F590)")
    br.add_argument("--debounce-ms", type=float, default=0.0, help="Optional brake notch settle time in ms (default: 0)")
    br.add_argument("--bounce-ms", type=float, default=0.0, help="Optional extra brake dwell in ms after oscillation (default: 0)")
    br.add_argument("-v", "--verbose", action="store_true", help="Print decoded controller and LED changes")
    br.set_defaults(func=cmd_bridge, leds=True)

    led = sub.add_parser("led-test", help="Sweep controller LEDs, 7-segment displays, and door lamp")
    led.add_argument("--rumble", action="store_true", help="Also pulse left and right handle rumble motors")
    led.add_argument("--step-delay", type=float, default=0.08, help="Delay between sweep steps in seconds")
    led.set_defaults(func=cmd_led_test)

    chk = sub.add_parser("setup-check", help="Check libusb, controller hardware, OpenJoystickDriver, and PCSX2")
    chk.set_defaults(func=cmd_setup_check)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
