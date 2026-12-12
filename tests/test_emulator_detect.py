"""Tests for game title catalog matching and live emulator/game auto-detection."""

from __future__ import annotations

import unittest
from unittest import mock

import densha_shinkansen.cli as cli_mod
from densha_shinkansen.emulator_detect import (
    detect_active_emulator_and_game,
    detect_running_emulators,
    infer_retroarch_profile_by_system,
)
from densha_shinkansen.pine_client import EMU_RUNNING, EMU_SHUTDOWN, PINEError
from densha_shinkansen.profiles import GAME_CATALOG, match_game_entry, resolve_game_entry
from densha_shinkansen.retroarch_mem import RetroArchMemTimeoutError, RetroArchStatus


class _FakePine:
    def __init__(self, status: int, gid: str, title: str) -> None:
        self._status = status
        self._gid = gid
        self._title = title

    def __enter__(self):
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def status(self) -> int:
        return self._status

    def game_id(self) -> str:
        return self._gid

    def game_title(self) -> str:
        return self._title


class _FakeRetroArch:
    def __init__(self, status: RetroArchStatus | Exception) -> None:
        self._status = status

    def get_status(self) -> RetroArchStatus:
        if isinstance(self._status, Exception):
            raise self._status
        return self._status

    def close(self) -> None:
        return None


class EmulatorDetectTests(unittest.TestCase):
    def test_game_catalog_and_matching(self) -> None:
        self.assertGreaterEqual(len(GAME_CATALOG), 20)
        final = resolve_game_entry("ps2-final")
        self.assertEqual(final.profile_id, "pcsx2-shinkansen")
        self.assertTrue(final.leds_supported)

        ddg3 = match_game_entry("Densha de Go! 3 Tsuukin-hen", serial="SLPM-62052")
        self.assertIsNotNone(ddg3)
        assert ddg3 is not None
        self.assertEqual(ddg3.profile_id, "pcsx2-type2")
        self.assertFalse(ddg3.leds_supported)

        nagoya = match_game_entry("Densha de Go! Nagoya Tetsudou-hen (Japan)", system="PlayStation")
        self.assertIsNotNone(nagoya)
        assert nagoya is not None
        self.assertEqual(nagoya.id, "ps1-nagoya")
        self.assertEqual(nagoya.profile_id, "retroarch-ps1")
        self.assertTrue(nagoya.leds_supported)

        n64 = match_game_entry("Densha de Go! 64 (Japan)", system="Nintendo 64")
        self.assertIsNotNone(n64)
        assert n64 is not None
        self.assertEqual(n64.profile_id, "retroarch-n64")

    def test_detect_pcsx2_pine_final_and_ddg3(self) -> None:
        det_final = detect_active_emulator_and_game(
            processes=["pcsx2-qt"],
            pine_client_factory=lambda: _FakePine(EMU_RUNNING, "SLPM-65590", "Densha de Go! Final"),
            retroarch_client_factory=lambda: _FakeRetroArch(RetroArchMemTimeoutError("no ra")),
        )
        self.assertTrue(det_final["detected"])
        self.assertEqual(det_final["emulator"], "PCSX2")
        self.assertEqual(det_final["source"], "PCSX2 PINE")
        self.assertEqual(det_final["matched_game_id"], "ps2-final")
        self.assertEqual(det_final["matched_profile_id"], "pcsx2-shinkansen")
        self.assertTrue(det_final["leds_supported"])

        det_type2 = detect_active_emulator_and_game(
            processes=["pcsx2-qt"],
            pine_client_factory=lambda: _FakePine(EMU_RUNNING, "SLPM-62052", "Densha de Go! 3"),
            retroarch_client_factory=lambda: _FakeRetroArch(RetroArchMemTimeoutError("no ra")),
        )
        self.assertTrue(det_type2["detected"])
        self.assertEqual(det_type2["matched_game_id"], "ps2-ddg3")
        self.assertEqual(det_type2["matched_profile_id"], "pcsx2-type2")
        self.assertFalse(det_type2["leds_supported"])

    def test_detect_retroarch_udp_falls_back_cleanly(self) -> None:
        det_ra = detect_active_emulator_and_game(
            processes=["RetroArch"],
            pine_client_factory=lambda: _FakePine(EMU_SHUTDOWN, "", ""),
            retroarch_client_factory=lambda: _FakeRetroArch(
                RetroArchStatus(state="PLAYING", system="PlayStation", game_name="Densha de Go! 2 (Japan)")
            ),
        )
        self.assertTrue(det_ra["detected"])
        self.assertEqual(det_ra["source"], "RetroArch UDP")
        self.assertEqual(det_ra["matched_game_id"], "ps1-ddg2")
        self.assertEqual(det_ra["matched_profile_id"], "retroarch-ps1")
        self.assertTrue(det_ra["leds_supported"])

        det_wii = detect_active_emulator_and_game(
            processes=["RetroArch"],
            pine_client_factory=lambda: (_ for _ in ()).throw(PINEError("off")),
            retroarch_client_factory=lambda: _FakeRetroArch(
                RetroArchStatus(state="PLAYING", system="Nintendo Wii", game_name="Unknown Wii Title")
            ),
        )
        self.assertTrue(det_wii["detected"])
        self.assertEqual(det_wii["matched_profile_id"], "retroarch-wii")

    def test_detect_process_fallback_and_system_inference(self) -> None:
        procs = detect_running_emulators(["Finder", "Dolphin", "PPSSPP"], controller="shinkansen")
        self.assertEqual([p["emulator"] for p in procs], ["Dolphin", "PPSSPP"])
        self.assertEqual(procs[0]["profile_id"], "retroarch-wii")

        det_proc = detect_active_emulator_and_game(
            processes=["RPCS3"],
            pine_client_factory=lambda: (_ for _ in ()).throw(PINEError("no pine")),
            retroarch_client_factory=lambda: _FakeRetroArch(RetroArchMemTimeoutError("no ra")),
        )
        self.assertTrue(det_proc["detected"])
        self.assertEqual(det_proc["source"], "Process")
        self.assertEqual(det_proc["emulator"], "RPCS3")
        self.assertEqual(det_proc["matched_profile_id"], "rpcs3-railfan")

        self.assertEqual(infer_retroarch_profile_by_system("Nintendo 64"), "retroarch-n64")
        self.assertEqual(infer_retroarch_profile_by_system("PlayStation Portable", controller="jet"), "jet-psp")

    def test_cli_auto_and_game_id_dispatch(self) -> None:
        parser = cli_mod.build_parser()
        args_auto = parser.parse_args(["bridge", "--profile", "auto"])
        args_game = parser.parse_args(["bridge", "--profile", "ps2-ddg3"])

        with (
            mock.patch.object(
                cli_mod,
                "detect_active_emulator_and_game",
                return_value={
                    "detected": True,
                    "emulator": "PCSX2",
                    "game_title": "Densha de Go! Final",
                    "matched_profile_id": "pcsx2-shinkansen",
                },
            ),
            mock.patch.object(cli_mod, "_save_last_profile"),
            mock.patch.object(cli_mod, "_bridge_shinkansen", return_value=0) as mock_bridge,
        ):
            self.assertEqual(cli_mod.cmd_bridge(args_auto), 0)
            self.assertEqual(mock_bridge.call_args.args[1].id, "pcsx2-shinkansen")
            self.assertEqual(cli_mod.cmd_bridge(args_game), 0)
            self.assertEqual(mock_bridge.call_args.args[1].id, "pcsx2-type2")


if __name__ == "__main__":
    unittest.main()
