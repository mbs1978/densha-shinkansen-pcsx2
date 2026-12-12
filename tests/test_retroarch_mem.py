"""Tests for RetroArch UDP memory telemetry and PS1 Shinkansen LED sync."""

from __future__ import annotations

import struct
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from densha_shinkansen.cli import _RetroArchLedSync, build_parser  # noqa: E402
from densha_shinkansen.profiles import resolve_profile  # noqa: E402
from densha_shinkansen.protocol import ShinkansenOutput  # noqa: E402
from densha_shinkansen.retroarch_mem import (  # noqa: E402
    PS1_TELEMETRY_PROFILES,
    RetroArchMemClient,
    RetroArchMemMapError,
    RetroArchMemTimeoutError,
    build_ps1_shinkansen_output,
    match_ps1_game,
    parse_retroarch_status,
    raw_limit_to_kmh,
    raw_speed_to_kmh,
)


def _fmt_mem_reply(cmd: str, addr: int, data: bytes) -> bytes:
    hex_bytes = " ".join(f"{b:02X}" for b in data)
    return f"{cmd} {addr:x} {hex_bytes}\n".encode("ascii")


class RetroArchMemTests(unittest.TestCase):
    def test_match_all_five_ps1_titles_and_reject_others(self) -> None:
        cases = [
            ("Densha de Go! (Japan)", "ps1-ddg1"),
            ("Densha de Go! 2 (Japan)", "ps1-ddg2"),
            ("Densha de Go! Professional Shiyou (Japan)", "ps1-ddgpro"),
            ("Densha de Go! Nagoya Tetsudou-hen (Japan)", "ps1-nagoya"),
            ("Kisha de Go! (Japan)", "ps1-kisha"),
            ("SLPS-01150", "ps1-ddg1"),
            ("SLPM-86142", "ps1-ddg2"),
            ("SLPM-86378", "ps1-ddgpro"),
            ("SLPM-86424", "ps1-nagoya"),
            ("SLPM-86449", "ps1-kisha"),
        ]
        for content, expected_id in cases:
            prof = match_ps1_game(content, system="Sony - PlayStation")
            self.assertIsNotNone(prof, msg=f"Failed to match {content!r}")
            assert prof is not None
            self.assertEqual(prof.id, expected_id)

        self.assertIsNone(match_ps1_game("N Gauge Unten Kibun Game - Gatan Goton (Japan)", system="Sony - PlayStation"))
        self.assertIsNone(match_ps1_game("Densha de Go! 64 (Japan)", system="Nintendo - Nintendo 64"))
        self.assertEqual(len(PS1_TELEMETRY_PROFILES), 5)

    def test_parse_retroarch_status(self) -> None:
        playing = parse_retroarch_status("GET_STATUS PLAYING Sony - PlayStation,Densha de Go! 2 (Japan),crc32=deadbeef\n")
        self.assertEqual(playing.state, "PLAYING")
        self.assertTrue(playing.is_active)
        self.assertEqual(playing.system, "Sony - PlayStation")
        self.assertEqual(playing.game_name, "Densha de Go! 2 (Japan)")
        self.assertEqual(playing.crc32, "deadbeef")

        paused = parse_retroarch_status("GET_STATUS PAUSED Sony - PlayStation,Kisha de Go! (Japan),crc32=00000000\n")
        self.assertTrue(paused.is_active)
        self.assertEqual(paused.state, "PAUSED")

        idle = parse_retroarch_status("GET_STATUS CONTENTLESS\n")
        self.assertFalse(idle.is_active)

    def test_speed_conversions_and_led_scaling(self) -> None:
        # SLPS-01150: 0.1 m/s -> 250 * 0.36 = 90 km/h
        self.assertEqual(raw_speed_to_kmh(250, "dms_i32"), 90)
        # Q12 m/s (DDG2 / Pro / Nagoya / Kisha): 25 m/s -> 25 * 4096 = 102400 -> 90 km/h
        self.assertEqual(raw_speed_to_kmh(25 * 4096, "q12_ms_i32"), 90)
        self.assertEqual(raw_speed_to_kmh(-50, "q12_ms_i32"), 0)

        # Speed limit conversions (including unrestricted sentinels 388 dms and 999<<12 Q12 km/h)
        self.assertEqual(raw_limit_to_kmh(125, "dms_i32"), 45)
        self.assertEqual(raw_limit_to_kmh(388, "dms_i32"), 0)
        self.assertEqual(raw_limit_to_kmh(60 * 4096, "q12_kmh_i32"), 60)
        self.assertEqual(raw_limit_to_kmh(999 * 4096, "q12_kmh_i32"), 0)

        ddg1 = match_ps1_game("SLPS-01150")
        assert ddg1 is not None
        out = build_ps1_shinkansen_output(
            ddg1,
            raw_speed=250,      # 90 km/h
            raw_limit=278,      # 100 km/h (0.1 m/s)
            raw_flags=0x0010,   # driving, doors closed
        )
        self.assertEqual(out.speedometer, 90)
        self.assertEqual(out.atc_limit, 100)
        self.assertTrue(out.door_lamp)
        self.assertEqual(out.limit_approach, 9)
        self.assertEqual(out.speed_gauge, round((90 / 330) * 22))

        # Doors open at station on DDG2 with unrestricted limit (999<<12) -> ATC shows line/gauge max, door lamp OFF
        ddg2 = match_ps1_game("SLPM-86142")
        assert ddg2 is not None
        stopped = build_ps1_shinkansen_output(
            ddg2,
            raw_speed=0,
            raw_limit=999 * 4096,
            raw_flags=0x0050,  # driving | doors_open (0x0040)
        )
        self.assertEqual(stopped.speedometer, 0)
        self.assertEqual(stopped.atc_limit, ddg2.gauge_max_kmh)
        self.assertEqual(stopped.limit_approach, 0)
        self.assertEqual(stopped.speed_gauge, 0)
        self.assertFalse(stopped.door_lamp)

        # Unrestricted sentinel (388 dms) on DDG1 while cruising shows gauge_max_kmh + proportional approach bar
        ddg1_unrestricted = build_ps1_shinkansen_output(
            ddg1,
            raw_speed=181,      # 65 km/h
            raw_limit=388,      # unrestricted sentinel (0x0184)
            raw_flags=0x0010,   # driving, doors closed
        )
        self.assertEqual(ddg1_unrestricted.speedometer, 65)
        self.assertEqual(ddg1_unrestricted.atc_limit, ddg1.gauge_max_kmh)
        self.assertEqual(ddg1_unrestricted.limit_approach, 5)
        self.assertEqual(ddg1_unrestricted.speed_gauge, 4)
        self.assertTrue(ddg1_unrestricted.door_lamp)

        # 75 km/h aligns with 5/22 segments on the 330 km/h (15 km/h per LED) hardware scale
        ddg1_75 = build_ps1_shinkansen_output(ddg1, raw_speed=209, raw_limit=388, raw_flags=0x0010)
        self.assertEqual(ddg1_75.speedometer, 75)
        self.assertEqual(ddg1_75.speed_gauge, 5)

        # Active Red stop / zero limit -> ATC stays 0
        ddg2_stop_signal = build_ps1_shinkansen_output(
            ddg2,
            raw_speed=0,
            raw_limit=0,
            raw_flags=0x0010,
        )
        self.assertEqual(ddg2_stop_signal.atc_limit, 0)

    def test_memory_client_probing_and_read_ram_fallback(self) -> None:
        ddgpro = match_ps1_game("SLPM-86378")
        assert ddgpro is not None

        mem_map = {
            ddgpro.speed_addr & 0x001FFFFF: struct.pack("<i", 20 * 4096),  # 72 km/h
            ddgpro.limit_addr & 0x001FFFFF: struct.pack("<i", 60 * 4096),
            ddgpro.flags_addr & 0x001FFFFF: struct.pack("<I", 0x0010),
        }

        calls: list[str] = []

        def fake_physical_only_transport(payload: bytes) -> bytes:
            cmd = payload.decode("ascii")
            calls.append(cmd)
            parts = cmd.split()
            op, addr_hex, size_s = parts[0], parts[1], parts[2]
            addr = int(addr_hex, 16)
            size = int(size_s)
            if op == "READ_CORE_MEMORY" and addr >= 0x80000000:
                return f"READ_CORE_MEMORY {addr:x} -1 no descriptor for address\n".encode("ascii")
            if op == "READ_CORE_MEMORY" and addr in mem_map:
                return _fmt_mem_reply(op, addr, mem_map[addr][:size])
            return f"{op} {addr:x} -1 unsupported\n".encode("ascii")

        client = RetroArchMemClient(transport=fake_physical_only_transport)
        out = client.read_ps1_output(ddgpro)
        self.assertEqual(out.speedometer, 72)
        self.assertEqual(out.atc_limit, 60)
        self.assertEqual(out.limit_approach, 10)  # 72 >= 60 overspeed full bar
        self.assertTrue(out.door_lamp)
        # First probe failed on virtual 0x80xxxxxx, second succeeded on 0x00xxxxxx and cached strategy
        self.assertEqual(calls[0], f"READ_CORE_MEMORY {ddgpro.speed_addr:x} 4")
        self.assertEqual(calls[1], f"READ_CORE_MEMORY {ddgpro.speed_addr & 0x001fffff:x} 4")
        self.assertEqual(len(calls), 4)

        # Next read uses cached strategy directly without extra virtual probe
        calls.clear()
        client.read_ps1_output(ddgpro)
        self.assertEqual(len(calls), 3)

        # Verify READ_CORE_RAM fallback when READ_CORE_MEMORY has no memory map
        def fake_core_ram_transport(payload: bytes) -> bytes:
            op, addr_hex, size_s = payload.decode("ascii").split()
            addr = int(addr_hex, 16)
            size = int(size_s)
            if op == "READ_CORE_MEMORY":
                return f"READ_CORE_MEMORY {addr:x} -1 no memory map defined\n".encode("ascii")
            if op == "READ_CORE_RAM" and addr in mem_map:
                return _fmt_mem_reply(op, addr, mem_map[addr][:size])
            return f"{op} {addr:x} -1 no memory map defined\n".encode("ascii")

        client_ram = RetroArchMemClient(transport=fake_core_ram_transport)
        out_ram = client_ram.read_ps1_output(ddgpro)
        self.assertEqual(out_ram.speedometer, 72)

        # Verify clean error when core exposes neither READ_CORE_MEMORY nor READ_CORE_RAM
        client_none = RetroArchMemClient(
            transport=lambda p: f"{p.decode('ascii').split()[0]} 0 -1 no memory map defined\n".encode("ascii")
        )
        with self.assertRaises(RetroArchMemMapError):
            client_none.read_i32(ddgpro.speed_addr)

    def test_timeout_error_class(self) -> None:
        class _TimeoutSock:
            def settimeout(self, _t: float) -> None:
                return None

            def sendto(self, _d: bytes, _addr: tuple[str, int]) -> int:
                return 0

            def recvfrom(self, _n: int) -> tuple[bytes, tuple[str, int]]:
                raise TimeoutError("timed out")

            def close(self) -> None:
                return None

        client = RetroArchMemClient()
        client._sock = _TimeoutSock()  # type: ignore[assignment]
        with self.assertRaises(RetroArchMemTimeoutError):
            client.get_status()
        client.close()

    def test_cli_profile_wiring_and_led_sync_loop(self) -> None:
        ps1_profile = resolve_profile("retroarch-ps1")
        self.assertTrue(ps1_profile.enable_retroarch_leds)

        args = build_parser().parse_args(
            ["bridge", "--profile", "retroarch-ps1", "--retroarch-cmd-host", "10.0.0.5", "--retroarch-cmd-port", "55356"]
        )
        self.assertEqual(args.retroarch_cmd_host, "10.0.0.5")
        self.assertEqual(args.retroarch_cmd_port, 55356)

        writes: list[bytes] = []

        class _FakeDev:
            def write_raw_output(self, payload: bytes) -> None:
                writes.append(payload)

        kisha = match_ps1_game("Kisha de Go! (Japan)", system="Sony - PlayStation")
        assert kisha is not None
        mem = {
            kisha.speed_addr: struct.pack("<i", 15 * 4096),  # 54 km/h
            kisha.limit_addr: struct.pack("<i", 75 * 4096),
            kisha.flags_addr: struct.pack("<I", 0x0010),
        }

        state_str = "PLAYING"

        def transport(payload: bytes) -> bytes:
            cmd = payload.decode("ascii")
            if cmd == "GET_STATUS":
                return f"GET_STATUS {state_str} Sony - PlayStation,Kisha de Go! (Japan),crc32=12345678\n".encode("ascii")
            op, addr_hex, size_s = cmd.split()
            addr = int(addr_hex, 16)
            return _fmt_mem_reply(op, addr, mem[addr][: int(size_s)])

        sync = _RetroArchLedSync(verbose=False)
        sync.client = RetroArchMemClient(transport=transport)
        dev = _FakeDev()

        with patch("builtins.print"):
            sync.tick(dev, 1.0)  # type: ignore[arg-type]
            self.assertEqual(len(writes), 1)
            out = ShinkansenOutput.from_bytes(writes[-1])
            self.assertEqual(out.speedometer, 54)
            self.assertEqual(out.atc_limit, 75)
            self.assertTrue(out.door_lamp)

            state_str = "CONTENTLESS"
            sync.tick(dev, 1.1)  # type: ignore[arg-type]
            self.assertEqual(writes[-1], b"\x00" * 8)

            sync.close(dev)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
