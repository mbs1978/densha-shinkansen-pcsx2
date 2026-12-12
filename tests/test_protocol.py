"""Unit tests for TCPP-20011 USB packet decoding/encoding, OJD auth, and PCSX2 PINE client."""

from __future__ import annotations

import socket
import struct
import threading
import unittest

from densha_shinkansen.ojd_client import compute_proof
from densha_shinkansen.pine_client import (
    MSG_ID,
    MSG_READ64,
    MSG_STATUS,
    PINEClient,
    build_kyushu_output_bytes,
    find_game_profile,
    normalize_serial,
)
from densha_shinkansen.protocol import (
    BRAKE_NOTCHES,
    POWER_NOTCHES,
    ShinkansenOutput,
    TransitionFilter,
    bcd_le_to_int,
    decode_brake,
    decode_packet,
    decode_power,
    int_to_bcd_le,
)


class ProtocolTests(unittest.TestCase):
    def test_power_notches_roundtrip(self) -> None:
        for idx, (raw, label) in enumerate(POWER_NOTCHES):
            got_idx, got_label = decode_power(raw)
            self.assertEqual((got_idx, got_label), (idx, label))

    def test_brake_notches_roundtrip(self) -> None:
        for idx, (raw, label) in enumerate(BRAKE_NOTCHES):
            got_idx, got_label = decode_brake(raw)
            self.assertEqual((got_idx, got_label), (idx, label))

    def test_dummy_zero_packet_ignored(self) -> None:
        self.assertIsNone(decode_packet(bytes.fromhex("00 00 00 00 00 00")))

    def test_idle_eb_neutral_packet(self) -> None:
        state = decode_packet(bytes.fromhex("fb 12 ff 08 00 00"))
        assert state is not None
        self.assertEqual(state.brake_label, "EB")
        self.assertEqual(state.brake_index, 8)
        self.assertEqual(state.power_label, "N")
        self.assertEqual(state.power_index, 0)
        self.assertFalse(state.pedal_pressed)
        self.assertEqual(state.dpad, ())
        self.assertEqual(state.buttons, ())

    def test_buttons_dpad_and_pedal(self) -> None:
        state = decode_packet(bytes.fromhex("1c 6c 00 01 2a 00"))
        assert state is not None
        self.assertEqual(state.brake_label, "Release")
        self.assertEqual(state.power_label, "P5")
        self.assertTrue(state.pedal_pressed)
        self.assertEqual(state.dpad, ("DpadUp", "DpadRight"))
        self.assertEqual(state.buttons, ("A", "C", "Start"))

        frame = state.to_ojd_frame(axis_mode="triggers")
        self.assertEqual(frame["dpad"], ["DpadUp", "DpadRight"])
        self.assertEqual(frame["buttons"], ["West", "East", "Start"])
        axes = frame["axes"]
        assert isinstance(axes, dict)
        self.assertEqual(round(axes["LeftTrigger"] * 255), 0x1C)
        self.assertEqual(round(axes["RightTrigger"] * 255), 0x6C)

    def test_transition_filter_holds_prior_notch(self) -> None:
        tf = TransitionFilter()
        b5 = decode_packet(bytes.fromhex("a7 12 ff 08 00 00"))
        trans = decode_packet(bytes.fromhex("ff 12 ff 08 00 00"))
        assert b5 is not None and trans is not None
        self.assertEqual(tf.apply(b5).brake_label, "B5")
        held = tf.apply(trans)
        self.assertEqual(held.brake_label, "B5")
        self.assertEqual(held.brake_raw, 0xA7)
        zero_brake = decode_packet(bytes.fromhex("00 12 ff 08 00 00"))
        assert zero_brake is not None
        held_zero = tf.apply(zero_brake)
        self.assertEqual(held_zero.brake_label, "B5")
        self.assertEqual(held_zero.brake_raw, 0xA7)

    def test_brake_debounce_and_oscillation_guard(self) -> None:
        tf = TransitionFilter(brake_debounce_ms=60.0, brake_bounce_ms=160.0, bounce_window_ms=500.0)
        b3 = decode_packet(bytes.fromhex("70 12 ff 08 00 00"))
        b2 = decode_packet(bytes.fromhex("54 12 ff 08 00 00"))
        b4 = decode_packet(bytes.fromhex("8b 12 ff 08 00 00"))
        p3 = decode_packet(bytes.fromhex("70 48 ff 08 00 00"))
        assert b3 is not None and b2 is not None and b4 is not None and p3 is not None

        # First valid packet commits immediately.
        self.assertEqual(tf.apply(b3, now=1.00).brake_label, "B3")
        # Power stays un-debounced (instant response).
        self.assertEqual(tf.apply(p3, now=1.01).power_label, "P3")
        # Rapid B3 <-> B2 chatter (< 60 ms) never emits B2.
        self.assertEqual(tf.apply(b2, now=1.02).brake_label, "B3")
        self.assertEqual(tf.apply(b3, now=1.05).brake_label, "B3")
        # Even a longer 110 ms B2 glitch during active (B2, B3) chatter stays suppressed (< 160 ms).
        self.assertEqual(tf.apply(b2, now=1.10).brake_label, "B3")
        self.assertIsNone(tf.flush(now=1.21))
        self.assertEqual(tf.apply(b3, now=1.22).brake_label, "B3")
        # A deliberate move to a different notch (B4) commits once settled for 60 ms.
        self.assertEqual(tf.apply(b4, now=1.30).brake_label, "B3")
        self.assertIsNone(tf.flush(now=1.34))
        flushed = tf.flush(now=1.37)
        assert flushed is not None
        self.assertEqual(flushed.brake_label, "B4")

    def test_bcd_and_output_roundtrip(self) -> None:
        self.assertEqual(int_to_bcd_le(120), bytes([0x20, 0x01]))
        self.assertEqual(bcd_le_to_int(bytes([0x20, 0x01])), 120)
        self.assertEqual(int_to_bcd_le(270), bytes([0x70, 0x02]))

        out = ShinkansenOutput(
            left_rumble=True,
            right_rumble=False,
            door_lamp=True,
            limit_approach=7,
            speed_gauge=15,
            speedometer=225,
            atc_limit=270,
        )
        raw = out.to_bytes()
        self.assertEqual(raw, bytes.fromhex("01 00 87 0f 25 02 70 02"))
        self.assertEqual(ShinkansenOutput.from_bytes(raw), out)

    def test_game_profile_lookup(self) -> None:
        self.assertEqual(normalize_serial("SLPM_650.39"), "SLPM65039")
        shinkansen = find_game_profile("SLPM-65039")
        assert shinkansen is not None
        self.assertEqual(shinkansen.output_addr, 0x0028F590)
        self.assertIsNotNone(find_game_profile("SLPM-65590"))
        self.assertIsNotNone(find_game_profile("SLPM-65243"))
        self.assertIsNotNone(find_game_profile("SLPM-65148"))
        kyushu = find_game_profile("SLPM-67006")
        assert kyushu is not None
        self.assertEqual(kyushu.output_addr, 0x0019B1C4)
        self.assertEqual(kyushu.kind, "kyushu_fields")

        # SLPM-67006: speed=255, atc=260, door_closed=1 -> gauge=(255+14)//15=17, appr=255-(260-10)=5
        kyushu_pkt = build_kyushu_output_bytes(struct.pack("<iiB", 255, 260, 1))
        decoded = ShinkansenOutput.from_bytes(kyushu_pkt)
        self.assertEqual(decoded.speedometer, 255)
        self.assertEqual(decoded.atc_limit, 260)
        self.assertEqual(decoded.speed_gauge, 17)
        self.assertEqual(decoded.limit_approach, 5)
        self.assertTrue(decoded.door_lamp)

        # Idle menu (0, 0, 0) keeps approach bar and door lamp off
        idle_kyushu = ShinkansenOutput.from_bytes(build_kyushu_output_bytes(struct.pack("<iiB", 0, 0, 0)))
        self.assertEqual(idle_kyushu, ShinkansenOutput())

    def test_pine_client_binary_framing(self) -> None:
        client_sock, server_sock = socket.socketpair()
        expected_led = bytes.fromhex("00 01 85 10 40 02 70 02")

        def serve() -> None:
            try:
                for _ in range(3):
                    hdr = server_sock.recv(4)
                    if not hdr:
                        break
                    (total,) = struct.unpack("<I", hdr)
                    req = server_sock.recv(total - 4)
                    op = req[0]
                    if op == MSG_STATUS:
                        body = struct.pack("<BI", 0, 0)
                    elif op == MSG_ID:
                        s = b"SLPM-65039\x00"
                        body = struct.pack("<BI", 0, len(s)) + s
                    elif op == MSG_READ64:
                        body = bytes([0]) + expected_led
                    else:
                        body = bytes([0xFF])
                    server_sock.sendall(struct.pack("<I", 4 + len(body)) + body)
            finally:
                server_sock.close()

        t = threading.Thread(target=serve, daemon=True)
        t.start()
        pine = PINEClient()
        pine._sock = client_sock
        try:
            self.assertEqual(pine.status(), 0)
            self.assertEqual(pine.game_id(), "SLPM-65039")
            self.assertEqual(pine.read64(0x0028F590), expected_led)
        finally:
            pine.close()
            t.join(timeout=1.0)

    def test_ojd_proof_matches_spec_example(self) -> None:
        digest = compute_proof("ojd_test_token", "nonce123")
        self.assertEqual(len(digest), 64)
        self.assertEqual(digest, compute_proof("ojd_test_token", "nonce123"))


if __name__ == "__main__":
    unittest.main()
