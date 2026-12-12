"""Cross-platform live emulator and running-game auto-detection."""

from __future__ import annotations

import csv
import io
import os
from pathlib import Path
import subprocess
import sys
from typing import Callable

from .pine_client import EMU_SHUTDOWN, PINEClient, PINEError, PINE_DEFAULT_SLOT, resolve_pine_socket_path
from .profiles import GameCatalogEntry, match_game_entry, resolve_profile
from .retroarch_mem import (
    DEFAULT_RETROARCH_CMD_HOST,
    DEFAULT_RETROARCH_CMD_PORT,
    RetroArchMemClient,
    RetroArchMemError,
)

# Ordered by priority when multiple apps happen to be open
_PROCESS_RULES: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("pcsx2", "pcsx2-qt", "pcsx2x64"), "PCSX2", "pcsx2-shinkansen", "jet-ps2"),
    (("retroarch",), "RetroArch", "retroarch-ps1", "jet-ps1"),
    (("duckstation",), "DuckStation", "duckstation-native", "jet-ps1"),
    (("dolphin",), "Dolphin", "retroarch-wii", "flight-sim"),
    (("ppsspp",), "PPSSPP", "retroarch-psp", "jet-psp"),
    (("flycast",), "Flycast", "retroarch-dreamcast", "flight-sim"),
    (("rpcs3",), "RPCS3", "rpcs3-railfan", "flight-sim"),
    (("ryujinx", "eden"), "Ryujinx / Switch", "switch-yamanote", "flight-sim"),
    (("mame",), "MAME", "retroarch-mame", "flight-sim"),
    (("openbve", "bve", "jreasttrainsimulator"), "PC Train Sim", "pc-trainsim", "flight-sim"),
)

_RETROARCH_SYSTEM_TO_PROFILE: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("playstation 2", "ps2", "lrps2", "armsx2"), "retroarch-lrps2", "jet-ps2"),
    (("playstation portable", "psp", "ppsspp"), "retroarch-psp", "jet-psp"),
    (("playstation", "ps1", "psx", "beetle psx", "swanstation", "pcsx"), "retroarch-ps1", "jet-ps1"),
    (("nintendo 64", "n64", "mupen64", "parallel"), "retroarch-n64", "flight-sim"),
    (("dreamcast", "flycast"), "retroarch-dreamcast", "flight-sim"),
    (("saturn", "kronos", "yabause", "yabasanshiro"), "retroarch-saturn", "flight-sim"),
    (("wii", "dolphin", "gamecube"), "retroarch-wii", "flight-sim"),
    (("nintendo ds", "nds", "melonds", "desmume"), "retroarch-ds", "flight-sim"),
    (("mame", "arcade", "fbneo"), "retroarch-mame", "flight-sim"),
)


def list_running_processes() -> list[str]:
    """Return lowercased running process executable/command names on macOS, Linux, or Windows."""
    names: list[str] = []
    try:
        if sys.platform.startswith("win"):
            proc = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=0.7,
                check=False,
            )
            if proc.returncode == 0:
                for row in csv.reader(io.StringIO(proc.stdout)):
                    if row and row[0]:
                        names.append(row[0].strip().lower())
        else:
            proc = subprocess.run(
                ["ps", "-axo", "comm="],
                capture_output=True,
                text=True,
                timeout=0.5,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    item = line.strip()
                    if item:
                        names.append(os.path.basename(item).lower())
    except (OSError, subprocess.SubprocessError):
        pass
    return names


def detect_running_emulators(
    processes: list[str] | None = None,
    *,
    controller: str = "auto",
) -> list[dict[str, str]]:
    """Identify known train/flight emulators from running OS process names."""
    procs = [p.lower() for p in (list_running_processes() if processes is None else processes)]
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for needles, label, train_prof, jet_prof in _PROCESS_RULES:
        for pname in procs:
            if any(n in pname for n in needles):
                if label not in seen:
                    seen.add(label)
                    found.append(
                        {
                            "emulator": label,
                            "process": pname,
                            "profile_id": jet_prof if controller == "jet" else train_prof,
                        }
                    )
                break
    return found


def infer_retroarch_profile_by_system(system: str, *, controller: str = "auto") -> str | None:
    """Infer RetroArch profile ID from `GET_STATUS` system string."""
    low = (system or "").strip().lower()
    if not low:
        return None
    for tokens, train_prof, jet_prof in _RETROARCH_SYSTEM_TO_PROFILE:
        if any(tok in low for tok in tokens):
            return jet_prof if controller == "jet" else train_prof
    return None


def _result_from_catalog(
    entry: GameCatalogEntry,
    *,
    emulator: str,
    source: str,
    game_id: str,
    game_title: str,
    running_emulators: list[str],
    confidence: str,
) -> dict[str, object]:
    prof = resolve_profile(entry.profile_id)
    return {
        "detected": True,
        "emulator": emulator,
        "source": source,
        "confidence": confidence,
        "running_emulators": running_emulators,
        "game_id": game_id,
        "game_title": game_title or entry.title,
        "matched_game_id": entry.id,
        "matched_game_title": entry.title,
        "matched_profile_id": prof.id,
        "matched_profile_name": prof.name,
        "matched_controller": prof.controller,
        "leds_supported": entry.leds_supported,
        "notes": entry.notes or prof.notes,
    }


def detect_active_emulator_and_game(
    *,
    controller: str = "auto",
    pine_slot: int = PINE_DEFAULT_SLOT,
    pine_socket: str | None = None,
    retroarch_cmd_host: str = DEFAULT_RETROARCH_CMD_HOST,
    retroarch_cmd_port: int = DEFAULT_RETROARCH_CMD_PORT,
    processes: list[str] | None = None,
    pine_client_factory: Callable[..., PINEClient] | None = None,
    retroarch_client_factory: Callable[..., RetroArchMemClient] | None = None,
) -> dict[str, object]:
    """Probe PCSX2 PINE, RetroArch UDP Network Commands, and OS processes to identify game & emulator."""
    proc_matches = detect_running_emulators(processes, controller=controller)
    running_emulators = [m["emulator"] for m in proc_matches]

    # 1. Probe PCSX2 PINE IPC
    try:
        sock_path = resolve_pine_socket_path(slot=pine_slot, explicit=pine_socket)
        should_probe_pine = pine_client_factory is not None or Path(sock_path).exists()
        if should_probe_pine:
            factory = pine_client_factory or (
                lambda: PINEClient(slot=pine_slot, socket_path=pine_socket, timeout=0.35)
            )
            with factory() as pine:
                if pine.status() != EMU_SHUTDOWN:
                    gid = pine.game_id().strip()
                    gtitle = pine.game_title().strip()
                    entry = match_game_entry(
                        gtitle,
                        serial=gid,
                        system="PlayStation 2",
                        emulator="PCSX2",
                        controller=controller,
                    )
                    if "PCSX2" not in running_emulators:
                        running_emulators.insert(0, "PCSX2")
                    if entry is not None:
                        return _result_from_catalog(
                            entry,
                            emulator="PCSX2",
                            source="PCSX2 PINE",
                            game_id=gid,
                            game_title=gtitle,
                            running_emulators=running_emulators,
                            confidence="ipc",
                        )
                    fallback_id = "jet-ps2" if controller == "jet" else "pcsx2-shinkansen"
                    prof = resolve_profile(fallback_id)
                    return {
                        "detected": True,
                        "emulator": "PCSX2",
                        "source": "PCSX2 PINE",
                        "confidence": "ipc",
                        "running_emulators": running_emulators,
                        "game_id": gid,
                        "game_title": gtitle or "Running PS2 Title",
                        "matched_game_id": None,
                        "matched_game_title": None,
                        "matched_profile_id": prof.id,
                        "matched_profile_name": prof.name,
                        "matched_controller": prof.controller,
                        "leds_supported": False,
                        "notes": "PCSX2 active; unrecognized PS2 serial, defaulting to PCSX2 Shinkansen profile.",
                    }
    except (PINEError, OSError):
        pass

    # 2. Probe RetroArch Network Command UDP (GET_STATUS)
    try:
        ra_factory = retroarch_client_factory or (
            lambda: RetroArchMemClient(host=retroarch_cmd_host, port=retroarch_cmd_port, timeout=0.25)
        )
        ra = ra_factory()
        try:
            st = ra.get_status()
        finally:
            ra.close()
        if st.is_active:
            if "RetroArch" not in running_emulators:
                running_emulators.insert(0, "RetroArch")
            entry = match_game_entry(
                st.game_name,
                system=st.system,
                emulator="RetroArch",
                controller=controller,
            )
            if entry is not None:
                return _result_from_catalog(
                    entry,
                    emulator=f"RetroArch ({st.system})" if st.system else "RetroArch",
                    source="RetroArch UDP",
                    game_id=st.crc32,
                    game_title=st.game_name,
                    running_emulators=running_emulators,
                    confidence="retroarch_udp",
                )
            inferred_id = infer_retroarch_profile_by_system(st.system, controller=controller) or (
                "jet-ps1" if controller == "jet" else "retroarch-ps1"
            )
            prof = resolve_profile(inferred_id)
            return {
                "detected": True,
                "emulator": f"RetroArch ({st.system})" if st.system else "RetroArch",
                "source": "RetroArch UDP",
                "confidence": "retroarch_udp",
                "running_emulators": running_emulators,
                "game_id": st.crc32,
                "game_title": st.game_name or "Active RetroArch Content",
                "matched_game_id": None,
                "matched_game_title": None,
                "matched_profile_id": prof.id,
                "matched_profile_name": prof.name,
                "matched_controller": prof.controller,
                "leds_supported": prof.enable_retroarch_leds,
                "notes": prof.notes,
            }
    except (RetroArchMemError, OSError):
        pass

    # 3. Process fallback (standalone emulators or emulators with IPC disabled)
    if proc_matches:
        top = proc_matches[0]
        prof = resolve_profile(top["profile_id"])
        hint = prof.notes
        if top["emulator"] == "PCSX2":
            hint = "PCSX2 detected (enable Settings -> Advanced -> Enable PINE to auto-detect game title & LEDs)."
        elif top["emulator"] == "RetroArch":
            hint = "RetroArch detected (enable Network Commands UDP 55355 to auto-detect core & game title)."
        return {
            "detected": True,
            "emulator": top["emulator"],
            "source": "Process",
            "confidence": "process",
            "running_emulators": running_emulators,
            "game_id": "",
            "game_title": "",
            "matched_game_id": None,
            "matched_game_title": None,
            "matched_profile_id": prof.id,
            "matched_profile_name": prof.name,
            "matched_controller": prof.controller,
            "leds_supported": prof.enable_pine or prof.enable_retroarch_leds,
            "notes": hint,
        }

    return {
        "detected": False,
        "emulator": "",
        "source": "",
        "confidence": "none",
        "running_emulators": [],
        "game_id": "",
        "game_title": "",
        "matched_game_id": None,
        "matched_game_title": None,
        "matched_profile_id": None,
        "matched_profile_name": None,
        "matched_controller": None,
        "leds_supported": False,
        "notes": "No active emulator detected. Start PCSX2, RetroArch, Dolphin, DuckStation, or PPSSPP.",
    }
