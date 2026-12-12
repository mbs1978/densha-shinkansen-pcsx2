"""Unit tests for multi-system profiles, notch/throttle steppers, Jet de Go! calibration, and RetroArch configs."""

from __future__ import annotations

from pathlib import Path
import socket
import tempfile
import unittest

from densha_shinkansen.cli import (
    _ShinkansenPacketReader,
    _resolve_filter_timings,
    _resolve_ojd_persona,
    build_parser,
    main,
)
from densha_shinkansen.dongle_reader import (
    RawDongleSample,
    is_excluded_auto_dongle,
    load_jet_calibration,
    parse_ojd_watch_line,
    save_jet_calibration,
)
from densha_shinkansen.gamepad_backend import RetroArchUDPBackend
from densha_shinkansen.profiles import (
    ALL_PROFILES,
    build_jet_snapshot,
    build_shinkansen_snapshot,
    resolve_profile,
)
from densha_shinkansen.protocol import (
    GamepadSnapshot,
    JetDongleCalibration,
    NotchStepper,
    StepperConfig,
    ThrottleStepper,
    decode_packet,
    rescale_notch,
    shinkansen_brake_to_type2_byte,
    shinkansen_power_to_type2_byte,
)
from densha_shinkansen.retroarch_config import TRAIN_CORE_REMAP_DIRS, generate_retroarch_files


class MultiSystemTests(unittest.TestCase):
    def test_rescale_notch_preserves_endpoints(self) -> None:
        self.assertEqual(rescale_notch(0, 13, 5), 0)
        self.assertEqual(rescale_notch(13, 13, 5), 5)
        self.assertEqual(rescale_notch(1, 13, 5), 1)
        self.assertEqual(rescale_notch(7, 7, 8), 8)

    def test_type2_rescaling(self) -> None:
        self.assertEqual(shinkansen_power_to_type2_byte(0), 0x00)
        self.assertEqual(shinkansen_power_to_type2_byte(13), 0xFF)
        self.assertEqual(shinkansen_brake_to_type2_byte(0), 0x00)
        self.assertEqual(shinkansen_brake_to_type2_byte(7), 0xE8)
        self.assertEqual(shinkansen_brake_to_type2_byte(8), 0xFF)

    def test_notch_stepper_queues_power_and_brake_pulses(self) -> None:
        cfg = StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
            pulse_ms=20.0,
            gap_ms=10.0,
        )
        stepper = NotchStepper(cfg)

        idle = decode_packet(bytes([0x1C, 0x12, 0xFF, 0x08, 0x00, 0x00]))
        assert idle is not None
        stepper.update_target(idle, now=0.0)
        self.assertFalse(stepper.has_pending)

        # Jump from N -> P5 (5 taps of DpadDown)
        p5 = decode_packet(bytes([0x1C, 0xFB, 0xFF, 0x08, 0x00, 0x00]))
        assert p5 is not None
        stepper.update_target(p5, now=1.0)
        self.assertTrue(stepper.has_pending)

        seen_taps = 0
        t = 1.0
        was_down = False
        while stepper.has_pending and t < 3.0:
            _btns, dpad = stepper.advance(now=t)
            is_down = "DpadDown" in dpad
            if is_down and not was_down:
                seen_taps += 1
            was_down = is_down
            t += 0.005
        self.assertEqual(seen_taps, 5)

        # Pull Brake straight to EB -> North pulse
        eb = decode_packet(bytes([0xFB, 0x12, 0xFF, 0x08, 0x00, 0x00]))
        assert eb is not None
        stepper.update_target(eb, now=5.0)
        btns, _dpad = stepper.advance(now=5.0)
        self.assertIn("North", btns)

        # Verify 8-notch PS1/console brake mapping keeps B1..B6 1:1 without skipping 4 or shifting 5->6
        brake_check = NotchStepper(cfg)
        brake_check.update_target(idle, now=0.0)
        seen_brakes: list[int] = []
        for raw_b in (0x38, 0x54, 0x70, 0x8B, 0xA7, 0xC3, 0xDF):
            st = decode_packet(bytes([raw_b, 0x12, 0xFF, 0x08, 0x00, 0x00]))
            assert st is not None
            brake_check.update_target(st, now=1.0)
            seen_brakes.append(brake_check.current_brake)
        self.assertEqual(seen_brakes, [1, 2, 3, 4, 5, 6, 8])

    def test_notch_stepper_independent_queues_and_reversal_cancellation(self) -> None:
        cfg = StepperConfig(
            power_max_notch=5,
            brake_max_service_notch=8,
            power_up_control="DpadDown",
            power_down_control="DpadUp",
            brake_up_control="West",
            brake_down_control="South",
            eb_control="North",
            pulse_ms=20.0,
            gap_ms=10.0,
        )
        stepper = NotchStepper(cfg)

        idle = decode_packet(bytes([0x1C, 0x12, 0xFF, 0x08, 0x00, 0x00]))
        p13 = decode_packet(bytes([0x1C, 0xFB, 0xFF, 0x08, 0x00, 0x00]))
        p8 = decode_packet(bytes([0x1C, 0xA2, 0xFF, 0x08, 0x00, 0x00]))
        b1_p13 = decode_packet(bytes([0x38, 0xFB, 0xFF, 0x08, 0x00, 0x00]))
        assert idle is not None and p13 is not None and p8 is not None and b1_p13 is not None

        # Start at idle, then simultaneously jump Power -> P13 and Brake -> B1:
        # both queues should emit immediately on the same tick without blocking each other.
        stepper.update_target(idle, now=0.0)
        stepper.update_target(b1_p13, now=1.0)
        btns, dpad = stepper.advance(now=1.0)
        self.assertIn("DpadDown", dpad)
        self.assertIn("West", btns)

        # Reset to idle, jump to P13 (+5 taps: 1 active + 4 queued), then rapidly reverse to P8 (-2).
        # The queued DpadDown taps should cancel instead of queuing extra up/down bounces.
        stepper = NotchStepper(cfg)
        stepper.update_target(idle, now=0.0)
        stepper.update_target(p13, now=1.0)
        _btns, dpad = stepper.advance(now=1.0)
        self.assertEqual(dpad, {"DpadDown"})
        stepper.update_target(p8, now=1.005)

        t = 1.005
        up_taps = 0
        down_taps = 1  # initial tap at t=1.0
        was_down = True
        was_up = False
        while stepper.has_pending and t < 2.0:
            _btns, dpad = stepper.advance(now=t)
            is_down = "DpadDown" in dpad
            is_up = "DpadUp" in dpad
            if is_down and not was_down:
                down_taps += 1
            if is_up and not was_up:
                up_taps += 1
            was_down = is_down
            was_up = is_up
            t += 0.005
        self.assertEqual(down_taps - up_taps, 3)
        self.assertEqual(up_taps, 0)

    def test_cli_step_pulser_filter_and_pulse_defaults(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["bridge", "--profile", "retroarch-ps1"])
        self.assertEqual(args.pulse_ms, 70.0)
        self.assertEqual(args.gap_ms, 65.0)
        self.assertEqual(_resolve_filter_timings(args, resolve_profile("retroarch-ps1")), (0.0, 0.0, 0.0))
        self.assertEqual(_resolve_filter_timings(args, resolve_profile("pcsx2-shinkansen")), (0.0, 0.0, 0.0))

        explicit = parser.parse_args(
            ["bridge", "--profile", "retroarch-ps1", "--debounce-ms", "12", "--bounce-ms", "30"]
        )
        self.assertEqual(
            _resolve_filter_timings(explicit, resolve_profile("retroarch-ps1")),
            (12.0, 30.0, 12.0),
        )
        self.assertEqual(
            _resolve_filter_timings(explicit, resolve_profile("pcsx2-shinkansen")),
            (12.0, 30.0, 0.0),
        )

    def test_packet_reader_preserves_burst_order_and_errors(self) -> None:
        raw_p1 = bytes([0x1C, 0x24, 0xFF, 0x08, 0x00, 0x00])
        raw_p2 = bytes([0x1C, 0x36, 0xFF, 0x08, 0x00, 0x00])
        raw_p3 = bytes([0x1C, 0x48, 0xFF, 0x08, 0x00, 0x00])
        s1 = decode_packet(raw_p1)
        s2 = decode_packet(raw_p2)
        s3 = decode_packet(raw_p3)
        assert s1 is not None and s2 is not None and s3 is not None

        items: list[tuple[object, bytes] | None | Exception] = [
            (s1, raw_p1),
            (s2, raw_p2),
            (s3, raw_p3),
            RuntimeError("USB detached"),
        ]

        class _FakeDev:
            def __init__(self) -> None:
                self.idx = 0

            def read_state(self, timeout_ms: int = 250):
                if self.idx >= len(items):
                    return None
                val = items[self.idx]
                self.idx += 1
                if isinstance(val, Exception):
                    raise val
                return val

        reader = _ShinkansenPacketReader(_FakeDev(), read_timeout_ms=250)  # type: ignore[arg-type]
        reader.start()
        collected: list[str] = []
        saw_error = False
        try:
            for _ in range(20):
                try:
                    batch = reader.pop_all(timeout_s=0.05)
                except RuntimeError as exc:
                    self.assertIn("USB detached", str(exc))
                    saw_error = True
                    break
                collected.extend(state.power_label for _ts, state in batch)
        finally:
            reader.close()

        self.assertEqual(collected, ["P1", "P2", "P3"])
        self.assertTrue(saw_error)

    def test_libretro_bitmask_encoding(self) -> None:
        snap = GamepadSnapshot(
            axes={"LeftTrigger": 0.9, "RightTrigger": 0.1},
            buttons=frozenset({"South", "East", "Start"}),
            dpad=frozenset({"DpadDown"}),
        )
        expected = (1 << 0) | (1 << 8) | (1 << 3) | (1 << 5) | (1 << 12)
        self.assertEqual(snap.to_libretro_bitmask(), expected)

    def test_all_profiles_resolve_and_produce_snapshots(self) -> None:
        shink_state = decode_packet(bytes([0x38, 0x48, 0x00, 0x08, 0x04, 0x00]))
        assert shink_state is not None
        jet_sample = RawDongleSample(axes={"x": 0.5, "y": -0.25, "z": 0.0}, buttons=frozenset({3}))
        jet_state = jet_sample.to_jet_state(JetDongleCalibration())

        for prof in ALL_PROFILES:
            resolved = resolve_profile(prof.id)
            self.assertEqual(resolved.id, prof.id)
            if prof.controller == "shinkansen":
                stepper = NotchStepper(prof.stepper) if prof.stepper else None
                snap = build_shinkansen_snapshot(shink_state, prof, stepper=stepper)
                self.assertIn("East", snap.buttons)  # Pedal -> East
            else:
                t_step = ThrottleStepper() if prof.mode == "flight_step" else None
                snap = build_jet_snapshot(jet_state, prof, throttle_stepper=t_step)
                self.assertIn("West", snap.buttons)  # button 3 -> West (Square)
                self.assertAlmostEqual(snap.axes["LeftStickX"], 0.5, places=4)

    def test_jet_calibration_roundtrip_and_throttle_stepper(self) -> None:
        cal = JetDongleCalibration(
            device_name="Test PS1 Dongle",
            roll_axis="x",
            pitch_axis="y",
            throttle_axis="rz",
            invert_throttle=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jet.json"
            save_jet_calibration(cal, path=path)
            loaded = load_jet_calibration(path=path)
            self.assertEqual(loaded.device_name, "Test PS1 Dongle")
            self.assertEqual(loaded.throttle_axis, "rz")
            self.assertFalse(loaded.invert_throttle)

        sample = RawDongleSample(axes={"x": 0.02, "y": -0.5, "rz": 1.0})
        state = sample.to_jet_state(cal)
        self.assertEqual(state.roll, 0.0)  # Inside deadzone
        self.assertAlmostEqual(state.pitch, -0.5, places=4)
        self.assertEqual(state.throttle, 1.0)

        t_step = ThrottleStepper(steps=4, pulse_ms=20.0, gap_ms=10.0)
        t_step.update_target(0.0, now=0.0)
        t_step.update_target(1.0, now=1.0)
        taps = 0
        was_pressed = False
        t = 1.0
        while t_step.has_pending and t < 3.0:
            btns, _ = t_step.advance(now=t)
            pressed = "East" in btns
            if pressed and not was_pressed:
                taps += 1
            was_pressed = pressed
            t += 0.005
        self.assertEqual(taps, 4)

    def test_parse_ojd_watch_line(self) -> None:
        sample = parse_ojd_watch_line(
            '{"apiVersion":"openjoystickdriver/v1alpha4","kind":"ControllerState",'
            '"input":{"hat":"UpRight","leftStick":{"x":16384,"y":-32767},"rightStick":{"x":0,"y":32767},'
            '"leftTrigger":128,"rightTrigger":255,"pressed":["East","LeftShoulder"]}}'
        )
        assert sample is not None
        self.assertAlmostEqual(sample.axes["x"], 0.500015, places=4)
        self.assertAlmostEqual(sample.axes["y"], -1.0, places=4)
        self.assertAlmostEqual(sample.axes["rz"], 1.0, places=4)
        self.assertAlmostEqual(sample.axes["rt"], 1.0, places=4)
        self.assertEqual(sample.buttons, frozenset({1, 4}))
        self.assertEqual(sample.dpad, frozenset({"DpadUp", "DpadRight"}))

    def test_excluded_auto_dongles(self) -> None:
        self.assertTrue(is_excluded_auto_dongle(0x045E, 0x0B13, "Xbox Wireless Controller"))
        self.assertTrue(is_excluded_auto_dongle(0x054C, 0x0CE6, "DualSense Wireless Controller"))
        self.assertTrue(is_excluded_auto_dongle(0x0AE4, 0x0005, "TAITO_DENSYA_CON_T02"))
        self.assertFalse(is_excluded_auto_dongle(0x2563, 0x0575, "USB WirelessGamepad"))

    def test_retroarch_udp_backend_sends_bitmask(self) -> None:
        sent: list[tuple[bytes, tuple[str, int]]] = []

        class _FakeSocket:
            def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
                sent.append((data, addr))
                return len(data)

            def close(self) -> None:
                return None

        backend = RetroArchUDPBackend(host="192.168.1.50", port=55400)
        backend._sock = _FakeSocket()  # type: ignore[assignment]
        backend.send_snapshot(GamepadSnapshot(buttons=frozenset({"South"}), dpad=("DpadUp",)))
        backend.close()
        self.assertEqual(sent, [(str((1 << 0) | (1 << 4)).encode("ascii"), ("192.168.1.50", 55400)), (b"0", ("192.168.1.50", 55400))])

    def test_retroarch_config_generation_and_cli_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            created = generate_retroarch_files(Path(tmp))
            self.assertEqual(len(created), 4 + len(TRAIN_CORE_REMAP_DIRS))
            self.assertTrue((Path(tmp) / "autoconfig" / "hid" / "Taito-OJD-Xbox.cfg").exists())
            self.assertTrue((Path(tmp) / "config" / "remaps" / "Mupen64Plus-Next" / "Densha de Go! 64 (Japan).rmp").exists())
            for p in created:
                self.assertTrue(p.exists())

            rc = main(["retroarch-config", "--output-dir", tmp])
            self.assertEqual(rc, 0)

        self.assertEqual(_resolve_ojd_persona(build_parser().parse_args(["bridge", "--profile", "retroarch-ps1"]), resolve_profile("retroarch-ps1")), "SDLCompatible")
        self.assertEqual(_resolve_ojd_persona(build_parser().parse_args(["bridge", "--profile", "pcsx2-shinkansen"]), resolve_profile("pcsx2-shinkansen")), "DualSenseCompatible")
        self.assertEqual(
            _resolve_ojd_persona(
                build_parser().parse_args(["bridge", "--profile", "retroarch-ps1", "--persona", "DualSenseCompatible"]),
                resolve_profile("retroarch-ps1"),
            ),
            "DualSenseCompatible",
        )

        self.assertEqual(main(["profiles"]), 0)
        self.assertEqual(main(["udev-rules"]), 0)
        parser = build_parser()
        ns = parser.parse_args(["bridge", "--profile", "ps1", "--backend", "retroarch-udp"])
        self.assertEqual(ns.profile, "ps1")
        self.assertEqual(ns.backend, "retroarch-udp")


if __name__ == "__main__":
    unittest.main()
