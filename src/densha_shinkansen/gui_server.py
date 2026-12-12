"""Cross-platform Neo-Zen Web/PWA GUI server for Taito Controller Adapter."""

from __future__ import annotations

import argparse
import contextlib
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser

from .emulator_detect import detect_active_emulator_and_game
from .gamepad_backend import detect_default_backend, is_android
from .pine_client import PINE_DEFAULT_SLOT, read_pcsx2_pine_setting, resolve_pine_socket_path
from .profiles import (
    ALL_PROFILES,
    GAME_CATALOG,
    GAME_CATALOG_MAP,
    JET_PROFILES,
    TRAIN_PROFILES,
    resolve_profile,
)
from .retroarch_config import default_retroarch_home, generate_retroarch_files, inspect_retroarch_setup

DEFAULT_GUI_HOST = "0.0.0.0"
DEFAULT_GUI_PORT = 8765


def detect_lan_urls(port: int) -> list[str]:
    """Return local and LAN HTTP URLs usable from desktop, Android, iPadOS, and iOS browsers."""
    urls = [f"http://127.0.0.1:{port}"]
    ips: set[str] = set()
    for target in (("10.255.255.255", 1), ("8.8.8.8", 80)):
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.15)
            try:
                sock.connect(target)
                ip = sock.getsockname()[0]
                if ip and not ip.startswith("127.") and ip != "0.0.0.0":
                    ips.add(ip)
            finally:
                sock.close()
        except OSError:
            pass
    for ip in sorted(ips):
        urls.append(f"http://{ip}:{port}")
    return urls


def _is_tailscale_ipv4(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network("100.64.0.0/10")
    except ValueError:
        return False


def _find_tailscale_cli() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    for candidate in (
        "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
        r"C:\Program Files\Tailscale\tailscale.exe",
    ):
        if os.path.exists(candidate):
            return candidate
    return None


def detect_tailscale_status(
    port: int,
    *,
    cli_path: str | None = None,
    status_runner=None,
) -> dict[str, object]:
    """Detect local Tailscale IPv4, MagicDNS, and tailnet peers without blocking."""
    ts_ip: str | None = None
    dns_name: str | None = None
    host_name: str | None = None
    backend_state = "NotDetected"
    available = False
    peers: list[dict[str, object]] = []

    bin_path = cli_path or _find_tailscale_cli()
    if bin_path is not None or status_runner is not None:
        available = True
        try:
            if status_runner is not None:
                raw_json = status_runner()
            else:
                proc = subprocess.run(
                    [bin_path, "status", "--json"],  # type: ignore[list-item]
                    capture_output=True,
                    text=True,
                    timeout=0.8,
                    check=False,
                )
                raw_json = proc.stdout if proc.returncode == 0 else ""
            if raw_json:
                data = json.loads(raw_json)
                backend_state = str(data.get("BackendState") or "Unknown")
                self_node = data.get("Self") or {}
                for ip in self_node.get("TailscaleIPs") or []:
                    if isinstance(ip, str) and "." in ip and _is_tailscale_ipv4(ip):
                        ts_ip = ip
                        break
                raw_dns = str(self_node.get("DNSName") or "").strip().rstrip(".")
                if raw_dns:
                    dns_name = raw_dns
                raw_host = str(self_node.get("HostName") or "").strip()
                if raw_host:
                    host_name = raw_host

                peer_map = data.get("Peer") or {}
                if isinstance(peer_map, dict):
                    for node in peer_map.values():
                        if not isinstance(node, dict):
                            continue
                        p_ip = None
                        for ip in node.get("TailscaleIPs") or []:
                            if isinstance(ip, str) and "." in ip and _is_tailscale_ipv4(ip):
                                p_ip = ip
                                break
                        if not p_ip:
                            continue
                        p_dns = str(node.get("DNSName") or "").strip().rstrip(".")
                        p_name = str(node.get("HostName") or "").strip()
                        if not p_name or p_name.lower() == "localhost":
                            p_name = p_dns.split(".", 1)[0] if p_dns else p_ip
                        peers.append(
                            {
                                "name": p_name,
                                "ip": p_ip,
                                "dns_name": p_dns or None,
                                "os": str(node.get("OS") or ""),
                                "online": bool(node.get("Online", False)),
                            }
                        )
                    peers.sort(key=lambda p: (not bool(p["online"]), str(p["name"]).lower()))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass

    if ts_ip is None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.15)
            try:
                sock.connect(("100.100.100.100", 80))
                cand = sock.getsockname()[0]
                if cand and _is_tailscale_ipv4(cand):
                    ts_ip = cand
                    available = True
                    if backend_state == "NotDetected":
                        backend_state = "Running"
            finally:
                sock.close()
        except OSError:
            pass

    running = backend_state == "Running" or ts_ip is not None
    urls: list[str] = []
    if ts_ip:
        urls.append(f"http://{ts_ip}:{port}")
    if dns_name:
        urls.append(f"http://{dns_name}:{port}")
    view_urls = [f"{u}/?view=1" for u in urls]
    return {
        "available": available,
        "running": running,
        "backend_state": backend_state,
        "hostname": host_name,
        "ip": ts_ip,
        "dns_name": dns_name,
        "peers": peers,
        "urls": urls,
        "view_urls": view_urls,
        "https_url": f"https://{dns_name}" if dns_name else None,
        "serve_cmd": f"tailscale serve --bg {port}",
    }


def resolve_gui_bind_host(host_arg: str) -> tuple[str, str | None]:
    """Resolve CLI/GUI listen host; 'tailscale' resolves to the local Tailscale IPv4 address."""
    cleaned = host_arg.strip()
    if cleaned.lower() != "tailscale":
        return cleaned, None
    ts = detect_tailscale_status(DEFAULT_GUI_PORT)
    ts_ip = ts.get("ip")
    if isinstance(ts_ip, str) and ts_ip:
        return ts_ip, f"Resolved --gui-host=tailscale -> {ts_ip}"
    return DEFAULT_GUI_HOST, "Tailscale IP not detected; falling back to 0.0.0.0"


CONNECTION_HOSTS_PATH = Path.home() / ".config" / "taito-shinkansen" / "connection_hosts.json"


def _profile_to_dict(p) -> dict[str, object]:
    return {
        "id": p.id,
        "controller": p.controller,
        "name": p.name,
        "system": p.system,
        "emulators": p.emulators,
        "games": p.games,
        "mode": p.mode,
        "enable_pine": p.enable_pine,
        "enable_retroarch_leds": p.enable_retroarch_leds,
        "notes": p.notes,
    }


def _game_to_dict(g) -> dict[str, object]:
    return {
        "id": g.id,
        "title": g.title,
        "system": g.system,
        "emulator": g.emulator,
        "profile_id": g.profile_id,
        "controller": g.controller,
        "leds_supported": g.leds_supported,
        "serials": list(g.serials),
        "notes": g.notes,
    }


def compute_panel_indicators(state: dict[str, object], *, lamp_test: bool = False) -> dict[str, object]:
    """Compute the 8 Shinkansen lower indicator lamps and 16-car unit bar states."""
    running = bool(state.get("running"))
    error = bool(state.get("error"))
    inp = state.get("input") or {}
    leds = state.get("leds") or {}

    if not isinstance(inp, dict):
        inp = {}
    if not isinstance(leds, dict):
        leds = {}

    power_idx = int(inp.get("power_index") or 0)
    brake_idx = int(inp.get("brake_index") or 0)
    speed = int(leds.get("speedometer") or 0)
    atc = int(leds.get("atc_limit") or 0)
    appr = int(leds.get("limit_approach") or 0)
    door_closed = bool(leds.get("door_lamp"))

    overspeed = atc > 0 and speed > atc
    severe_overspeed = atc > 0 and speed > atc + 10
    eb_active = brake_idx >= 8

    if lamp_test:
        lamps = {
            "kiki_kaihou": "amber",
            "junbi_miryou": "amber",
            "daisha": "amber",
            "atc": "green",
            "vcb": "amber",
            "denki_kiki": "amber",
            "densei_shikkou": "amber",
            "kinkyuu_brake": "red",
        }
        unit_mode = "power"
        lit_cars = 16
        diamonds = [True, True]
    else:
        lamps = {
            "kiki_kaihou": "amber" if error else "off",
            "junbi_miryou": "blink-amber"
            if (not running) or (running and not door_closed and speed == 0)
            else "off",
            "daisha": "amber" if (atc > 0 and speed > atc + 5) else "off",
            "atc": (
                "blink-red"
                if (atc > 0 and (overspeed or appr >= 8))
                else ("green" if atc > 0 else "off")
            ),
            "vcb": "amber" if (not running or eb_active) else "off",
            "denki_kiki": "amber" if (error or (power_idx > 0 and brake_idx > 0)) else "off",
            "densei_shikkou": "amber"
            if (eb_active or (1 <= brake_idx <= 7 and 0 < speed < 15))
            else "off",
            "kinkyuu_brake": "blink-red" if (eb_active or severe_overspeed) else "off",
        }

        if eb_active or severe_overspeed:
            unit_mode = "eb"
            lit_cars = 16
        elif power_idx > 0:
            unit_mode = "power"
            lit_cars = max(1, min(16, round(power_idx * 16 / 13)))
        elif brake_idx > 0:
            unit_mode = "brake"
            # Dynamic electric brake tapers off below 15 km/h
            if 0 < speed < 15:
                lit_cars = 0
            else:
                lit_cars = max(1, min(16, round(brake_idx * 16 / 7)))
        else:
            unit_mode = "idle"
            lit_cars = 0
        diamonds = [running and not eb_active, running and not eb_active]

    units: list[str] = []
    for u_idx in range(4):
        start_car = u_idx * 4 + 1
        units.append(unit_mode if lit_cars >= start_car and unit_mode != "idle" else "off")

    return {
        "lamp_test": lamp_test,
        "lamps": lamps,
        "unit_mode": unit_mode,
        "lit_cars": lit_cars,
        "units": units,
        "diamonds": diamonds,
    }


class BridgeController:
    """Thread-safe lifecycle and live SSE telemetry hub for the GUI."""

    def __init__(
        self,
        base_args: argparse.Namespace | None = None,
        *,
        read_only: bool = False,
        listen_host: str = DEFAULT_GUI_HOST,
    ) -> None:
        from .cli import _load_last_profile

        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[str]] = set()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._base_args = base_args or argparse.Namespace()
        self._read_only = read_only
        self._listen_host = listen_host

        last_id = _load_last_profile()
        try:
            default_prof = resolve_profile(last_id)
        except ValueError:
            default_prof = TRAIN_PROFILES[0]

        self._state: dict[str, object] = {
            "running": False,
            "controller": default_prof.controller,
            "profile_id": default_prof.id,
            "profile_name": default_prof.name,
            "game_id": "",
            "auto_follow": False,
            "backend": getattr(self._base_args, "backend", "auto"),
            "backend_desc": "",
            "error": "",
            "detection": {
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
                "notes": "Scanning for active emulator...",
            },
            "game": {"source": "", "serial": "", "title": ""},
            "leds": {
                "speedometer": 0,
                "atc_limit": 0,
                "speed_gauge": 0,
                "limit_approach": 0,
                "door_lamp": False,
                "left_rumble": False,
                "right_rumble": False,
            },
            "input": {
                "controller": default_prof.controller,
                "power_index": 0,
                "power_label": "N",
                "power_raw": 0x12,
                "brake_index": 0,
                "brake_label": "Release",
                "brake_raw": 0x1C,
                "pedal_pressed": False,
                "dpad": [],
                "buttons": [],
                "roll": 0.0,
                "pitch": 0.0,
                "throttle": 0.0,
            },
            "updated_at": time.time(),
        }
        self._state["panel"] = compute_panel_indicators(self._state)

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return json.loads(json.dumps(self._state))

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
            initial = json.dumps({"type": "snapshot", "state": self._state})
        q.put(initial)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def _broadcast(self, payload: dict[str, object]) -> None:
        encoded = json.dumps(payload)
        dead: list[queue.Queue[str]] = []
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(encoded)
            except queue.Full:
                try:
                    q.get_nowait()
                    q.put_nowait(encoded)
                except Exception:
                    dead.append(q)
        if dead:
            with self._lock:
                for q in dead:
                    self._subscribers.discard(q)

    def _handle_bridge_event(self, ev: dict[str, object]) -> None:
        kind = ev.get("type")
        with self._lock:
            self._state["updated_at"] = time.time()
            if kind == "status":
                self._state["running"] = bool(ev.get("running", True))
                self._state["controller"] = ev.get("controller", self._state["controller"])
                self._state["profile_id"] = ev.get("profile_id", self._state["profile_id"])
                self._state["profile_name"] = ev.get("profile_name", self._state["profile_name"])
                self._state["backend_desc"] = ev.get("backend", "")
                self._state["error"] = ""
            elif kind == "input":
                inp = ev.get("input")
                if isinstance(inp, dict):
                    cur_inp = dict(self._state["input"])  # type: ignore[arg-type]
                    cur_inp.update(inp)
                    self._state["input"] = cur_inp
            elif kind == "leds":
                leds = ev.get("leds")
                if isinstance(leds, dict):
                    self._state["leds"] = leds
            elif kind == "game":
                self._state["game"] = {
                    "source": ev.get("source", ""),
                    "serial": ev.get("serial", ""),
                    "title": ev.get("title", ""),
                }
            elif kind == "error":
                self._state["error"] = str(ev.get("error", "Unknown error"))
                self._state["running"] = False
            self._state["panel"] = compute_panel_indicators(self._state)
            snap = json.loads(json.dumps(self._state))
        self._broadcast({"type": "snapshot", "state": snap})

    def stop_bridge(self) -> dict[str, object]:
        with self._lock:
            thread = self._thread
            stop_ev = self._stop_event
        if stop_ev is not None:
            stop_ev.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.5)
        with self._lock:
            self._thread = None
            self._stop_event = None
            self._state["running"] = False
            self._state["backend_desc"] = ""
            self._state["game"] = {"source": "", "serial": "", "title": ""}
            self._state["leds"] = {
                "speedometer": 0,
                "atc_limit": 0,
                "speed_gauge": 0,
                "limit_approach": 0,
                "door_lamp": False,
                "left_rumble": False,
                "right_rumble": False,
            }
            self._state["panel"] = compute_panel_indicators(self._state)
            snap = json.loads(json.dumps(self._state))
        self._broadcast({"type": "snapshot", "state": snap})
        return snap

    def detect_now(
        self,
        *,
        controller: str | None = None,
        retroarch_cmd_host: str | None = None,
        pine_socket: str | None = None,
    ) -> dict[str, object]:
        ctrl = controller or "auto"
        cmd_host = retroarch_cmd_host or getattr(self._base_args, "retroarch_cmd_host", "127.0.0.1")
        cmd_port = int(getattr(self._base_args, "retroarch_cmd_port", 55355))
        pine_slot = int(getattr(self._base_args, "pine_slot", PINE_DEFAULT_SLOT))
        p_sock = pine_socket if pine_socket is not None else getattr(self._base_args, "pine_socket", None)
        detected = detect_active_emulator_and_game(
            controller=ctrl,
            pine_slot=pine_slot,
            pine_socket=p_sock,
            retroarch_cmd_host=str(cmd_host),
            retroarch_cmd_port=cmd_port,
        )
        with self._lock:
            changed = self._state.get("detection") != detected
            self._state["detection"] = detected
            snap = json.loads(json.dumps(self._state)) if changed else None
        if snap is not None:
            self._broadcast({"type": "snapshot", "state": snap})
        return detected

    def start_bridge(self, params: dict[str, object]) -> dict[str, object]:
        from .cli import cmd_bridge, replace_bridge_args

        self.stop_bridge()

        controller_sel = str(params.get("controller") or "auto")
        if controller_sel not in ("auto", "shinkansen", "jet"):
            controller_sel = "auto"

        auto_follow = bool(params.get("auto_follow", False))
        raw_game_id = str(params.get("game_id") or "").strip().lower()
        raw_profile_id = str(params.get("profile_id") or self._state["profile_id"]).strip().lower()

        if raw_game_id in GAME_CATALOG_MAP and raw_profile_id in ("", "auto"):
            raw_profile_id = GAME_CATALOG_MAP[raw_game_id].profile_id

        if raw_profile_id == "auto" or raw_game_id == "__auto__":
            auto_follow = True
            det = self.detect_now(
                controller=controller_sel,
                retroarch_cmd_host=str(params.get("retroarch_cmd_host") or "127.0.0.1"),
            )
            matched_prof = det.get("matched_profile_id")
            if isinstance(matched_prof, str) and matched_prof:
                raw_profile_id = matched_prof
            else:
                raw_profile_id = str(self._state["profile_id"] or "pcsx2-shinkansen")
            if isinstance(det.get("matched_game_id"), str):
                raw_game_id = str(det["matched_game_id"])

        profile = resolve_profile(raw_profile_id)
        backend = str(params.get("backend") or "auto")
        if backend not in ("auto", "ojd", "uinput", "vigem", "retroarch-udp"):
            backend = "auto"

        debounce_raw = params.get("debounce_ms")
        bounce_raw = params.get("bounce_ms")
        overrides: dict[str, object] = {
            "profile": profile.id,
            "controller": controller_sel,
            "backend": backend,
            "retroarch_host": str(params.get("retroarch_host") or "127.0.0.1"),
            "retroarch_port": int(params.get("retroarch_port") or 55400),
            "retroarch_cmd_host": str(params.get("retroarch_cmd_host") or "127.0.0.1"),
            "retroarch_cmd_port": int(params.get("retroarch_cmd_port") or 55355),
            "leds": bool(params.get("leds", True)),
            "no_rumble": not bool(params.get("rumble", True)),
            "no_pedal_c": not bool(params.get("pedal_as_c", True)),
            "pulse_ms": float(params.get("pulse_ms") or 70.0),
            "gap_ms": float(params.get("gap_ms") or 65.0),
            "debounce_ms": float(debounce_raw) if debounce_raw not in (None, "") else None,
            "bounce_ms": float(bounce_raw) if bounce_raw not in (None, "") else None,
            "usb_fd": getattr(self._base_args, "usb_fd", None),
            "verbose": bool(getattr(self._base_args, "verbose", False)),
        }
        b_args = replace_bridge_args(self._base_args, **overrides)
        stop_ev = threading.Event()
        active_controller = profile.controller if controller_sel == "auto" else controller_sel

        with self._lock:
            self._stop_event = stop_ev
            self._state["running"] = True
            self._state["controller"] = active_controller
            self._state["profile_id"] = profile.id
            self._state["profile_name"] = profile.name
            self._state["game_id"] = raw_game_id if raw_game_id in GAME_CATALOG_MAP else ""
            self._state["auto_follow"] = auto_follow
            self._state["backend"] = backend
            self._state["error"] = ""
            self._state["panel"] = compute_panel_indicators(self._state)
            snap = json.loads(json.dumps(self._state))
        self._broadcast({"type": "snapshot", "state": snap})

        def _worker() -> None:
            rc = cmd_bridge(b_args, stop_event=stop_ev, on_event=self._handle_bridge_event)
            with self._lock:
                if self._stop_event is stop_ev:
                    self._state["running"] = False
                    if rc != 0 and not self._state.get("error"):
                        self._state["error"] = f"Bridge exited with status {rc}"
                final_snap = json.loads(json.dumps(self._state))
            self._broadcast({"type": "snapshot", "state": final_snap})

        def _auto_follow_loop() -> None:
            while not stop_ev.wait(2.5):
                det = self.detect_now(
                    controller=controller_sel,
                    retroarch_cmd_host=str(overrides["retroarch_cmd_host"]),
                )
                if det.get("confidence") not in ("ipc", "retroarch_udp"):
                    continue
                new_prof = det.get("matched_profile_id")
                if not isinstance(new_prof, str) or not new_prof or new_prof == profile.id:
                    continue
                with self._lock:
                    if self._stop_event is not stop_ev or not self._state.get("running"):
                        return
                next_params = dict(params)
                next_params["profile_id"] = new_prof
                next_params["game_id"] = det.get("matched_game_id") or ""
                next_params["auto_follow"] = True
                threading.Thread(target=self.start_bridge, args=(next_params,), daemon=True).start()
                return

        thread = threading.Thread(target=_worker, daemon=True)
        with self._lock:
            self._thread = thread
        thread.start()
        if auto_follow:
            threading.Thread(target=_auto_follow_loop, daemon=True).start()
        return snap

    def run_led_test(self, *, probe_all: bool = False) -> dict[str, object]:
        from .cli import cmd_led_test

        with self._lock:
            if self._state["running"]:
                return {"ok": False, "message": "Stop the active bridge before running hardware LED test."}
            test_snap = json.loads(json.dumps(self._state))
            test_snap["leds"] = {
                "speedometer": 300,
                "atc_limit": 270,
                "speed_gauge": 22,
                "limit_approach": 10,
                "door_lamp": True,
                "left_rumble": False,
                "right_rumble": False,
            }
            test_snap["panel"] = compute_panel_indicators(test_snap, lamp_test=True)
        self._broadcast({"type": "snapshot", "state": test_snap})

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = cmd_led_test(
                argparse.Namespace(
                    rumble=not probe_all,
                    probe_all=probe_all,
                    step_delay=0.05,
                    usb_fd=getattr(self._base_args, "usb_fd", None),
                )
            )
        with self._lock:
            self._state["panel"] = compute_panel_indicators(self._state)
            restored_snap = json.loads(json.dumps(self._state))
        self._broadcast({"type": "snapshot", "state": restored_snap})
        msg = buf.getvalue().strip() or ("LED sweep completed." if rc == 0 else "LED test failed.")
        return {"ok": rc == 0, "message": msg}

    def run_setup_check(self) -> dict[str, object]:
        from .cli import cmd_setup_check

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = cmd_setup_check(argparse.Namespace(usb_fd=getattr(self._base_args, "usb_fd", None)))
        return {"ok": rc == 0, "output": buf.getvalue().strip()}

    def install_retroarch_configs(self) -> dict[str, object]:
        home = default_retroarch_home()
        created = generate_retroarch_files(home)
        return {"ok": True, "count": len(created), "path": str(home), "files": [str(p) for p in created]}

    def _load_saved_hosts(self) -> list[dict[str, str]]:
        try:
            if CONNECTION_HOSTS_PATH.exists():
                raw = json.loads(CONNECTION_HOSTS_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    return [item for item in raw if isinstance(item, dict) and item.get("url")]
        except (OSError, ValueError):
            pass
        return []

    def save_custom_host(self, label: str, url: str) -> list[dict[str, str]]:
        clean_url = url.strip().rstrip("/")
        if not clean_url:
            raise ValueError("Host URL cannot be empty.")
        if not clean_url.startswith(("http://", "https://")):
            clean_url = f"http://{clean_url}"
        clean_label = label.strip() or clean_url
        saved = [item for item in self._load_saved_hosts() if item.get("url") != clean_url]
        saved.insert(0, {"label": clean_label, "url": clean_url})
        saved = saved[:12]
        try:
            CONNECTION_HOSTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            CONNECTION_HOSTS_PATH.write_text(json.dumps(saved, indent=2), encoding="utf-8")
        except OSError:
            pass
        return saved

    def connection_summary(self, port: int) -> dict[str, object]:
        lan_urls = detect_lan_urls(port)
        ts = detect_tailscale_status(port)
        ts_urls = list(ts.get("urls") or [])
        ts_ip = ts.get("ip")
        ts_dns = ts.get("dns_name")
        ts_host = ts.get("hostname") or "This Host"

        # Seed saved Tailscale host record on default port so it stays listed even if Tailscale idles
        if port == DEFAULT_GUI_PORT and isinstance(ts_ip, str) and ts_ip:
            saved = self._load_saved_hosts()
            ts_url = f"http://{ts_ip}:{port}"
            if not any(item.get("url") == ts_url for item in saved):
                self.save_custom_host(f"{ts_host} (Tailscale)", ts_url)

        combined_urls: list[str] = []
        for u in [*lan_urls, *ts_urls]:
            if u not in combined_urls:
                combined_urls.append(u)

        host_options: list[dict[str, object]] = [
            {
                "id": "this-origin",
                "label": f"This Browser Origin (:{port})",
                "host": self._listen_host,
                "url": "",
                "kind": "local",
            }
        ]
        if isinstance(ts_ip, str) and ts_ip:
            host_options.append(
                {
                    "id": "host-tailscale-ip",
                    "label": f"{ts_host} Tailscale ({ts_ip}:{port})",
                    "host": ts_ip,
                    "url": f"http://{ts_ip}:{port}",
                    "view_url": f"http://{ts_ip}:{port}/?view=1",
                    "kind": "tailscale",
                }
            )
        if isinstance(ts_dns, str) and ts_dns:
            host_options.append(
                {
                    "id": "host-tailscale-dns",
                    "label": f"Tailscale MagicDNS ({ts_dns}:{port})",
                    "host": ts_dns,
                    "url": f"http://{ts_dns}:{port}",
                    "view_url": f"http://{ts_dns}:{port}/?view=1",
                    "kind": "tailscale",
                }
            )
        for lu in lan_urls:
            kind = "local" if "127.0.0.1" in lu else "lan"
            tag = "Local Loopback" if kind == "local" else "Host LAN Wi-Fi"
            host_options.append(
                {
                    "id": f"lan-{lu}",
                    "label": f"{tag} ({lu.removeprefix('http://')})",
                    "host": lu.removeprefix("http://").split(":", 1)[0],
                    "url": lu,
                    "view_url": f"{lu}/?view=1",
                    "kind": kind,
                }
            )
        for item in self._load_saved_hosts():
            u = str(item.get("url") or "")
            if u and not any(opt.get("url") == u for opt in host_options):
                host_options.append(
                    {
                        "id": f"saved-{u}",
                        "label": f"{item.get('label', u)} ({u.removeprefix('http://')})",
                        "host": u.removeprefix("http://").removeprefix("https://").split(":", 1)[0],
                        "url": u,
                        "view_url": f"{u}/?view=1",
                        "kind": "saved",
                    }
                )

        retroarch_options: list[dict[str, str]] = [
            {"label": "This Machine (127.0.0.1)", "host": "127.0.0.1"},
        ]
        if isinstance(ts_ip, str) and ts_ip:
            retroarch_options.append({"label": f"This Host Tailscale ({ts_ip})", "host": ts_ip})
        for lu in lan_urls[1:]:
            ip_only = lu.removeprefix("http://").split(":", 1)[0]
            retroarch_options.append({"label": f"This Host LAN ({ip_only})", "host": ip_only})
        for peer in ts.get("peers") or []:
            if isinstance(peer, dict) and peer.get("ip"):
                status_tag = "Online" if peer.get("online") else "Offline"
                retroarch_options.append(
                    {
                        "label": f"Tailscale: {peer.get('name')} ({peer.get('ip')} · {status_tag})",
                        "host": str(peer["ip"]),
                    }
                )

        with self._lock:
            viewers = len(self._subscribers)

        return {
            "listen_host": self._listen_host,
            "listen_port": port,
            "viewer_count": viewers,
            "urls": combined_urls,
            "lan_urls": lan_urls,
            "tailscale": ts,
            "host_options": host_options,
            "retroarch_options": retroarch_options,
        }

    def metadata(self, port: int) -> dict[str, object]:
        pine_enabled, pine_slot = read_pcsx2_pine_setting()
        pine_sock = resolve_pine_socket_path(slot=pine_slot)
        ra = dict(inspect_retroarch_setup())
        ra["home"] = str(ra.get("home", ""))
        conn = self.connection_summary(port)
        return {
            "platform": sys.platform,
            "is_android": is_android(),
            "read_only": self._read_only,
            "default_backend": detect_default_backend(),
            **conn,
            "games": [_game_to_dict(g) for g in GAME_CATALOG],
            "train_profiles": [_profile_to_dict(p) for p in TRAIN_PROFILES],
            "jet_profiles": [_profile_to_dict(p) for p in JET_PROFILES],
            "all_profiles": [_profile_to_dict(p) for p in ALL_PROFILES],
            "pine": {
                "enabled": pine_enabled,
                "slot": pine_slot,
                "socket_exists": pine_sock.exists(),
            },
            "retroarch": ra,
        }


_MANIFEST_JSON = json.dumps(
    {
        "name": "Taito Controller Adapter",
        "short_name": "Taito Adapter",
        "description": "Neo-Zen controller adapter, speedometer, ATC gauges, and telemetry dashboard",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#0b1015",
        "theme_color": "#0b1015",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
    },
    indent=2,
)

_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <defs>
    <linearGradient id="g" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#13222b"/>
      <stop offset="100%" stop-color="#0b1015"/>
    </linearGradient>
    <linearGradient id="a" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#6cc7aa"/>
      <stop offset="100%" stop-color="#66b3e6"/>
    </linearGradient>
  </defs>
  <rect width="128" height="128" rx="28" fill="url(#g)"/>
  <circle cx="64" cy="64" r="42" fill="none" stroke="rgba(255,255,255,0.12)" stroke-width="8"/>
  <path d="M 32 88 A 42 42 0 1 1 96 88" fill="none" stroke="url(#a)" stroke-width="8" stroke-linecap="round"/>
  <circle cx="64" cy="64" r="7" fill="#d9ece5"/>
  <line x1="64" y1="64" x2="88" y2="42" stroke="#6cc7aa" stroke-width="5" stroke-linecap="round"/>
</svg>
"""

_INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
  <meta name="theme-color" content="#0b1015" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="Taito Adapter" />
  <link rel="manifest" href="/manifest.webmanifest" />
  <link rel="icon" type="image/svg+xml" href="/icon.svg" />
  <link rel="apple-touch-icon" href="/icon.svg" />
  <title>Taito Controller Adapter — Neo-Zen Bridge</title>
  <style>
    :root {
      --bg-0: #0a0f14;
      --bg-1: #10171f;
      --card: rgba(20, 29, 38, 0.74);
      --card-border: rgba(154, 194, 186, 0.14);
      --text: #e6efec;
      --muted: #8ea3a6;
      --accent: #68c5a8;
      --accent-2: #64b2df;
      --glow: rgba(104, 197, 168, 0.22);
      --amber: #e6ac56;
      --red: #e36e65;
      --radius: 18px;
      --ease: cubic-bezier(0.22, 1, 0.36, 1);
    }

    body[data-mood="coast"] {
      --accent: #68c5a8;
      --accent-2: #64b2df;
      --glow: rgba(104, 197, 168, 0.24);
    }
    body[data-mood="power"] {
      --accent: #5cd6b5;
      --accent-2: #58b8e8;
      --glow: rgba(92, 214, 181, 0.28);
    }
    body[data-mood="brake"] {
      --accent: #e6ac56;
      --accent-2: #d68b54;
      --glow: rgba(230, 172, 86, 0.24);
    }
    body[data-mood="alert"] {
      --accent: #e36e65;
      --accent-2: #e6955a;
      --glow: rgba(227, 110, 101, 0.30);
    }
    body[data-mood="flight"] {
      --accent: #69b8eb;
      --accent-2: #8a96eb;
      --glow: rgba(105, 184, 235, 0.25);
    }

    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      min-height: 100%;
      background: var(--bg-0);
      color: var(--text);
      font-family: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans", sans-serif;
      -webkit-font-smoothing: antialiased;
    }

    body::before, body::after {
      content: "";
      position: fixed;
      inset: 0;
      pointer-events: none;
      transition: opacity 0.9s var(--ease), background 0.9s var(--ease);
      z-index: 0;
    }
    body::before {
      background:
        radial-gradient(62vw 52vh at 12% 10%, var(--glow), transparent 65%),
        radial-gradient(56vw 48vh at 88% 82%, rgba(100, 178, 223, 0.14), transparent 65%),
        linear-gradient(160deg, var(--bg-0) 0%, var(--bg-1) 100%);
    }

    .app {
      position: relative;
      z-index: 1;
      max-width: 1240px;
      margin: 0 auto;
      padding: max(16px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right)) max(28px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
      display: grid;
      gap: 16px;
    }

    .topbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 14px 18px;
      border-radius: var(--radius);
      background: var(--card);
      border: 1px solid var(--card-border);
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      transition: border-color 0.6s var(--ease), box-shadow 0.6s var(--ease);
      box-shadow: 0 12px 36px rgba(0, 0, 0, 0.25);
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .brand-dot {
      width: 12px;
      height: 12px;
      border-radius: 999px;
      background: var(--accent);
      box-shadow: 0 0 14px var(--accent);
      transition: background 0.55s var(--ease), box-shadow 0.55s var(--ease);
    }
    .brand h1 {
      margin: 0;
      font-size: 1.05rem;
      font-weight: 600;
      letter-spacing: 0.04em;
    }
    .brand-sub {
      font-size: 0.78rem;
      color: var(--muted);
    }

    .status-strip {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 11px;
      border-radius: 999px;
      font-size: 0.76rem;
      letter-spacing: 0.03em;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid rgba(255, 255, 255, 0.09);
      color: var(--muted);
      transition: all 0.45s var(--ease);
    }
    .pill.on {
      color: var(--text);
      border-color: var(--accent);
      background: rgba(104, 197, 168, 0.12);
      box-shadow: 0 0 16px var(--glow);
    }
    .pill.warn {
      color: #ffd3cf;
      border-color: var(--red);
      background: rgba(227, 110, 101, 0.16);
    }

    .grid {
      display: grid;
      grid-template-columns: 1.15fr 0.85fr;
      gap: 16px;
    }
    @media (max-width: 960px) {
      .grid { grid-template-columns: 1fr; }
    }

    .card {
      background: var(--card);
      border: 1px solid var(--card-border);
      border-radius: var(--radius);
      padding: 18px;
      backdrop-filter: blur(16px);
      -webkit-backdrop-filter: blur(16px);
      transition: border-color 0.6s var(--ease), box-shadow 0.6s var(--ease);
    }

    .card-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 14px;
    }
    .card-title {
      font-size: 0.78rem;
      text-transform: uppercase;
      letter-spacing: 0.14em;
      color: var(--muted);
    }

    /* Gauges */
    .gauges-wrap {
      display: grid;
      grid-template-columns: minmax(220px, 280px) 1fr;
      gap: 18px;
      align-items: center;
    }
    @media (max-width: 640px) {
      .gauges-wrap { grid-template-columns: 1fr; justify-items: center; }
    }

    .dial-box {
      position: relative;
      width: 256px;
      height: 230px;
      display: grid;
      place-items: center;
    }
    .dial-center {
      position: absolute;
      text-align: center;
      margin-top: 20px;
    }
    .speed-num {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 3.1rem;
      font-weight: 700;
      line-height: 1;
      letter-spacing: -0.02em;
      transition: color 0.45s var(--ease);
    }
    .speed-unit {
      font-size: 0.75rem;
      letter-spacing: 0.18em;
      color: var(--muted);
      margin-top: 4px;
    }
    .notch-badge {
      display: inline-block;
      margin-top: 10px;
      padding: 4px 12px;
      border-radius: 999px;
      font-family: ui-monospace, monospace;
      font-size: 0.85rem;
      font-weight: 600;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid var(--accent);
      color: var(--accent);
      transition: all 0.4s var(--ease);
    }

    .cab-telemetry {
      display: grid;
      gap: 14px;
      width: 100%;
    }
    .atc-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    .stat-tile {
      padding: 12px 14px;
      border-radius: 14px;
      background: rgba(8, 12, 17, 0.55);
      border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .stat-label {
      font-size: 0.72rem;
      letter-spacing: 0.1em;
      text-transform: uppercase;
      color: var(--muted);
    }
    .stat-val {
      font-family: ui-monospace, monospace;
      font-size: 1.75rem;
      font-weight: 700;
      margin-top: 4px;
      color: var(--accent-2);
      transition: color 0.45s var(--ease);
    }

    .door-lamp {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 12px 14px;
      border-radius: 14px;
      background: rgba(8, 12, 17, 0.55);
      border: 1px solid rgba(255, 255, 255, 0.07);
      transition: all 0.45s var(--ease);
    }
    .door-lamp.closed {
      border-color: rgba(104, 197, 168, 0.55);
      background: rgba(104, 197, 168, 0.12);
      box-shadow: 0 0 22px rgba(104, 197, 168, 0.16);
    }
    .door-bulb {
      width: 14px;
      height: 14px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.12);
      transition: all 0.45s var(--ease);
    }
    .door-lamp.closed .door-bulb {
      background: #77e0be;
      box-shadow: 0 0 14px #77e0be;
    }

    .approach-bar {
      display: grid;
      grid-template-columns: repeat(10, 1fr);
      gap: 6px;
      margin-top: 8px;
    }
    .appr-seg {
      height: 12px;
      border-radius: 4px;
      background: rgba(255, 255, 255, 0.07);
      transition: background 0.28s var(--ease), box-shadow 0.28s var(--ease);
    }
    .appr-seg.lit-low { background: #6cc7aa; box-shadow: 0 0 8px rgba(108, 199, 170, 0.45); }
    .appr-seg.lit-mid { background: #e6ac56; box-shadow: 0 0 8px rgba(230, 172, 86, 0.45); }
    .appr-seg.lit-hi  { background: #e36e65; box-shadow: 0 0 10px rgba(227, 110, 101, 0.55); }

    /* Handle meters */
    .meters-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 14px;
      margin-top: 16px;
    }
    @media (max-width: 600px) {
      .meters-grid { grid-template-columns: 1fr; }
    }
    .meter-box {
      padding: 14px;
      border-radius: 14px;
      background: rgba(8, 12, 17, 0.55);
      border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .meter-head {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      margin-bottom: 10px;
    }
    .meter-name { font-size: 0.78rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em; }
    .meter-val { font-family: ui-monospace, monospace; font-size: 1rem; font-weight: 600; color: var(--text); }
    .seg-row {
      display: flex;
      gap: 4px;
    }
    .seg {
      flex: 1;
      height: 20px;
      border-radius: 4px;
      background: rgba(255, 255, 255, 0.06);
      transition: background 0.2s var(--ease), transform 0.2s var(--ease);
    }
    .seg.on-power { background: #64d2b4; }
    .seg.on-brake { background: #e6ac56; }
    .seg.on-eb    { background: #e36e65; }

    .btn-matrix {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 14px;
    }
    .keycap {
      padding: 6px 11px;
      border-radius: 9px;
      font-family: ui-monospace, monospace;
      font-size: 0.78rem;
      background: rgba(255, 255, 255, 0.04);
      border: 1px solid rgba(255, 255, 255, 0.08);
      color: var(--muted);
      transition: all 0.2s var(--ease);
    }
    .keycap.active {
      color: #091216;
      font-weight: 700;
      background: var(--accent);
      border-color: var(--accent);
      box-shadow: 0 0 14px var(--glow);
    }

    /* Flight reticle */
    .flight-wrap {
      display: none;
      grid-template-columns: 180px 1fr;
      gap: 16px;
      align-items: center;
      margin-top: 14px;
    }
    .flight-wrap.visible { display: grid; }
    .reticle {
      width: 170px;
      height: 170px;
      border-radius: 16px;
      background: rgba(8, 12, 17, 0.65);
      border: 1px solid rgba(255, 255, 255, 0.09);
      position: relative;
    }
    .reticle-dot {
      position: absolute;
      width: 14px;
      height: 14px;
      border-radius: 999px;
      background: var(--accent);
      box-shadow: 0 0 12px var(--accent);
      transform: translate(-50%, -50%);
      transition: left 0.06s linear, top 0.06s linear;
    }

    /* Controls panel */
    .ctrl-group {
      display: grid;
      gap: 12px;
    }
    label.field-label {
      display: block;
      font-size: 0.74rem;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      color: var(--muted);
      margin-bottom: 6px;
    }
    .seg-tabs {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 6px;
      padding: 4px;
      border-radius: 12px;
      background: rgba(8, 12, 17, 0.65);
      border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .seg-tab {
      border: 0;
      border-radius: 9px;
      padding: 9px 10px;
      background: transparent;
      color: var(--muted);
      font-size: 0.84rem;
      font-weight: 500;
      cursor: pointer;
      transition: all 0.35s var(--ease);
    }
    .seg-tab.active {
      background: rgba(104, 197, 168, 0.16);
      color: var(--text);
      box-shadow: inset 0 0 0 1px var(--accent);
    }

    select, input[type="text"], input[type="number"] {
      width: 100%;
      padding: 10px 12px;
      border-radius: 11px;
      border: 1px solid rgba(255, 255, 255, 0.11);
      background: rgba(8, 12, 17, 0.72);
      color: var(--text);
      font-size: 0.9rem;
      outline: none;
      transition: border-color 0.35s var(--ease);
    }
    select:focus, input:focus { border-color: var(--accent); }

    .two-col {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }
    .profile-meta {
      padding: 11px 13px;
      border-radius: 12px;
      background: rgba(8, 12, 17, 0.5);
      border: 1px solid rgba(255, 255, 255, 0.07);
      font-size: 0.82rem;
      line-height: 1.45;
      color: var(--muted);
    }
    .profile-meta strong { color: var(--text); font-weight: 600; }

    .toggles {
      display: flex;
      flex-wrap: wrap;
      gap: 14px;
      font-size: 0.85rem;
      color: var(--text);
    }
    .toggles label { display: inline-flex; align-items: center; gap: 7px; cursor: pointer; }

    .actions {
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin-top: 4px;
    }
    .btn {
      border: 1px solid rgba(255, 255, 255, 0.12);
      border-radius: 12px;
      padding: 11px 16px;
      font-size: 0.88rem;
      font-weight: 600;
      cursor: pointer;
      color: var(--text);
      background: rgba(255, 255, 255, 0.06);
      transition: all 0.35s var(--ease);
    }
    .btn:hover { transform: translateY(-1px); border-color: rgba(255, 255, 255, 0.25); }
    .btn.primary {
      background: linear-gradient(135deg, var(--accent), var(--accent-2));
      color: #071216;
      border-color: transparent;
      box-shadow: 0 8px 24px var(--glow);
    }
    .btn.danger {
      background: rgba(227, 110, 101, 0.18);
      border-color: rgba(227, 110, 101, 0.55);
      color: #ffd8d4;
    }

    details.drawer {
      border-radius: 12px;
      background: rgba(8, 12, 17, 0.45);
      border: 1px solid rgba(255, 255, 255, 0.07);
      padding: 10px 12px;
    }
    details.drawer summary {
      cursor: pointer;
      font-size: 0.8rem;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--muted);
    }
    .diag-log {
      margin-top: 10px;
      font-family: ui-monospace, monospace;
      font-size: 0.76rem;
      white-space: pre-wrap;
      color: #b7cdca;
      max-height: 180px;
      overflow-y: auto;
    }
    .lan-strip {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
      font-size: 0.78rem;
      color: var(--muted);
      margin-top: 6px;
    }
    code.url-chip {
      padding: 4px 9px;
      border-radius: 7px;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid rgba(255, 255, 255, 0.09);
      color: var(--accent-2);
      font-family: ui-monospace, monospace;
      cursor: pointer;
      transition: all 0.2s var(--ease);
    }
    code.url-chip:hover {
      background: rgba(100, 178, 223, 0.14);
      border-color: var(--accent-2);
    }
    code.url-chip.ts {
      color: var(--accent);
      border-color: rgba(104, 197, 168, 0.25);
    }
    .pill-btn {
      cursor: pointer;
      font-family: inherit;
    }
    .conn-card {
      display: grid;
      gap: 14px;
    }
    .conn-grid {
      display: grid;
      grid-template-columns: 1.05fr 0.95fr;
      gap: 16px;
    }
    @media (max-width: 960px) {
      .conn-grid { grid-template-columns: 1fr; }
    }
    .conn-inline {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    .conn-inline > input, .conn-inline > select {
      flex: 1 1 200px;
    }
    .btn.sm {
      padding: 8px 12px;
      font-size: 0.78rem;
      border-radius: 10px;
    }
    .peer-list {
      display: grid;
      gap: 8px;
      max-height: 220px;
      overflow-y: auto;
    }
    .peer-item {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px;
      border-radius: 12px;
      background: rgba(8, 12, 17, 0.56);
      border: 1px solid rgba(255, 255, 255, 0.08);
      font-size: 0.82rem;
    }
    .peer-meta {
      display: flex;
      align-items: center;
      gap: 9px;
      min-width: 180px;
    }
    .peer-dot {
      width: 9px;
      height: 9px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.25);
      flex: 0 0 auto;
    }
    .peer-dot.online {
      background: var(--accent);
      box-shadow: 0 0 10px var(--accent);
    }
    .conn-status {
      font-family: ui-monospace, monospace;
      font-size: 0.76rem;
      color: var(--muted);
    }
    .app.view-only .grid { grid-template-columns: 1fr; }
    .app.view-only .ctrl-card,
    .app.view-only .conn-card { display: none; }

    /* Shinkansen lower indicator panel (matching TCPP-20011 panel layout) */
    .subpanel {
      margin-top: 14px;
      padding: 12px;
      border-radius: 14px;
      background: rgba(8, 12, 17, 0.72);
      border: 1px solid rgba(255, 255, 255, 0.08);
      display: grid;
      gap: 10px;
    }
    .subpanel-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .lamp-strip {
      display: grid;
      grid-template-columns: repeat(8, minmax(0, 1fr));
      gap: 6px;
    }
    @media (max-width: 640px) {
      .lamp-strip { grid-template-columns: repeat(4, minmax(0, 1fr)); }
    }
    .lamp-tile {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      text-align: center;
      min-height: 54px;
      padding: 6px 4px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid rgba(255, 255, 255, 0.12);
      color: #6b7d80;
      transition: all 0.28s var(--ease);
    }
    .lamp-kanji {
      font-size: 0.74rem;
      font-weight: 700;
      line-height: 1.15;
      letter-spacing: 0.02em;
    }
    .lamp-sub {
      font-size: 0.58rem;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      margin-top: 3px;
      opacity: 0.8;
    }
    .lamp-tile.lit-amber {
      background: rgba(230, 172, 86, 0.24);
      border-color: var(--amber);
      color: #ffe2ad;
      box-shadow: 0 0 14px rgba(230, 172, 86, 0.34);
    }
    .lamp-tile.lit-green {
      background: rgba(104, 197, 168, 0.22);
      border-color: var(--accent);
      color: #ccfaea;
      box-shadow: 0 0 14px rgba(104, 197, 168, 0.32);
    }
    .lamp-tile.lit-red {
      background: rgba(227, 110, 101, 0.28);
      border-color: var(--red);
      color: #ffd5d2;
      box-shadow: 0 0 16px rgba(227, 110, 101, 0.44);
    }
    @keyframes lampPulse {
      0%, 100% { opacity: 1; }
      50% { opacity: 0.42; }
    }
    .lamp-tile.blink-amber {
      background: rgba(230, 172, 86, 0.24);
      border-color: var(--amber);
      color: #ffe2ad;
      box-shadow: 0 0 14px rgba(230, 172, 86, 0.34);
      animation: lampPulse 1.15s ease-in-out infinite;
    }
    .lamp-tile.blink-red {
      background: rgba(227, 110, 101, 0.30);
      border-color: var(--red);
      color: #ffd5d2;
      box-shadow: 0 0 18px rgba(227, 110, 101, 0.5);
      animation: lampPulse 0.72s ease-in-out infinite;
    }
    .unit-bar {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 6px;
      padding: 8px 10px;
      border-radius: 10px;
      background: rgba(14, 21, 28, 0.85);
      border: 1px solid rgba(255, 255, 255, 0.08);
      position: relative;
    }
    .unit-group {
      display: grid;
      gap: 4px;
      position: relative;
    }
    .unit-hdr {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 0.66rem;
      font-family: ui-monospace, monospace;
      color: var(--muted);
    }
    .unit-badge {
      padding: 1px 5px;
      border-radius: 4px;
      background: rgba(255, 255, 255, 0.08);
      color: var(--text);
      font-weight: 700;
    }
    .car-cells {
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 3px;
    }
    .car-cell {
      height: 16px;
      border-radius: 4px;
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 0.6rem;
      font-family: ui-monospace, monospace;
      background: rgba(255, 255, 255, 0.06);
      color: #6b7d80;
      border: 1px solid rgba(255, 255, 255, 0.08);
      transition: all 0.2s var(--ease);
    }
    .car-cell.on-power {
      background: rgba(100, 210, 180, 0.85);
      border-color: #7ee3c7;
      color: #091317;
      font-weight: 700;
      box-shadow: 0 0 8px rgba(100, 210, 180, 0.35);
    }
    .car-cell.on-brake {
      background: rgba(230, 172, 86, 0.85);
      border-color: #f3c478;
      color: #161006;
      font-weight: 700;
      box-shadow: 0 0 8px rgba(230, 172, 86, 0.35);
    }
    .car-cell.on-eb {
      background: rgba(227, 110, 101, 0.92);
      border-color: #ff9891;
      color: #1c0807;
      font-weight: 700;
      box-shadow: 0 0 10px rgba(227, 110, 101, 0.5);
    }
    .diamond-row {
      display: flex;
      justify-content: space-around;
      font-size: 0.68rem;
      color: #4f6064;
      letter-spacing: 0.14em;
    }
    .diamond-dot.lit {
      color: var(--accent);
      text-shadow: 0 0 8px var(--glow);
    }
  </style>
</head>
<body data-mood="coast">
  <div class="app">
    <header class="topbar">
      <div class="brand">
        <div class="brand-dot" id="statusDot"></div>
        <div>
          <h1>Taito Controller Adapter</h1>
          <div class="brand-sub" id="gameBanner">Standby — Select controller &amp; game profile</div>
        </div>
      </div>
      <div class="status-strip">
        <span class="pill" id="bridgePill">Bridge Idle</span>
        <span class="pill" id="emuPill">Emulator: Scanning</span>
        <span class="pill" id="backendPill">Backend: auto</span>
        <span class="pill" id="pinePill">PCSX2 PINE: —</span>
        <span class="pill" id="tailscalePill">Tailscale: Checking</span>
        <button class="pill pill-btn" id="btnViewMode" type="button" title="Toggle full-width cockpit viewer">Cockpit View</button>
      </div>
    </header>

    <div class="grid">
      <!-- Left: Neo-Zen Readouts, Gauges & Meters -->
      <section class="card">
        <div class="card-head">
          <span class="card-title">Cab Readout &amp; Gauges</span>
          <span class="pill" id="controllerPill">Shinkansen TCPP-20011</span>
        </div>

        <div class="gauges-wrap">
          <div class="dial-box">
            <svg viewBox="0 0 240 215" width="240" height="215" aria-label="Speedometer Gauge">
              <g id="gaugeTicks"></g>
              <path id="gaugeArcBg" d="" fill="none" stroke="rgba(255,255,255,0.08)" stroke-width="10" stroke-linecap="round" />
              <path id="gaugeArcVal" d="" fill="none" stroke="var(--accent)" stroke-width="10" stroke-linecap="round" style="transition: stroke-dashoffset 0.16s ease-out, stroke 0.5s ease" />
              <line id="gaugeNeedle" x1="120" y1="124" x2="120" y2="42" stroke="#e6efec" stroke-width="3" stroke-linecap="round" style="transform-origin: 120px 124px; transition: transform 0.14s ease-out" />
              <circle cx="120" cy="124" r="7" fill="var(--accent)" />
            </svg>
            <div class="dial-center">
              <div class="speed-num" id="speedReadout">000</div>
              <div class="speed-unit">KM / H</div>
              <div class="notch-badge" id="masterNotchBadge">N · RELEASE</div>
            </div>
          </div>

          <div class="cab-telemetry">
            <div class="atc-row">
              <div class="stat-tile">
                <div class="stat-label">ATC / Limit</div>
                <div class="stat-val" id="atcReadout">---</div>
              </div>
              <div class="stat-tile">
                <div class="stat-label">Speed Bar</div>
                <div class="stat-val" id="gaugeStepsReadout">00 / 22</div>
              </div>
            </div>

            <div class="stat-tile">
              <div class="card-head" style="margin-bottom:4px">
                <span class="stat-label">Limit Approach Meter</span>
                <span class="stat-label" id="apprReadout">0 / 10</span>
              </div>
              <div class="approach-bar" id="approachBar"></div>
            </div>

            <div class="door-lamp" id="doorLampTile">
              <div>
                <div class="stat-label">Door Interlock (戸閉)</div>
                <div style="font-size:0.9rem;font-weight:600;margin-top:2px" id="doorText">Open / Standby</div>
              </div>
              <div style="display:flex;align-items:center;gap:10px">
                <span class="pill" id="rumbleLeftPill">L</span>
                <span class="pill" id="rumbleRightPill">R</span>
                <div class="door-bulb"></div>
              </div>
            </div>
          </div>
        </div>

        <!-- Train Sub-Panel Indicators & 16-Car Unit Bar (TCPP-20011 Lower Panel) -->
        <div class="subpanel" id="trainSubPanel">
          <div class="subpanel-head">
            <span class="stat-label">Fault &amp; Cab Indicators · 16-Car Formation (1U–4U)</span>
            <button class="pill pill-btn" id="btnLampTest" type="button" title="Preview all GUI panel indicators">Lamp Test</button>
          </div>
          <div class="lamp-strip" id="lampStrip">
            <div class="lamp-tile" id="lamp-kiki_kaihou"><span class="lamp-kanji">機器開放</span><span class="lamp-sub">Cutout</span></div>
            <div class="lamp-tile" id="lamp-junbi_miryou"><span class="lamp-kanji">準備未了</span><span class="lamp-sub">Not Ready</span></div>
            <div class="lamp-tile" id="lamp-daisha"><span class="lamp-kanji">台車</span><span class="lamp-sub">Bogie</span></div>
            <div class="lamp-tile" id="lamp-atc"><span class="lamp-kanji">ATC</span><span class="lamp-sub">Signal</span></div>
            <div class="lamp-tile" id="lamp-vcb"><span class="lamp-kanji">VCB</span><span class="lamp-sub">Breaker</span></div>
            <div class="lamp-tile" id="lamp-denki_kiki"><span class="lamp-kanji">電気機器</span><span class="lamp-sub">Elec Eq.</span></div>
            <div class="lamp-tile" id="lamp-densei_shikkou"><span class="lamp-kanji">電制失効</span><span class="lamp-sub">Regen Off</span></div>
            <div class="lamp-tile" id="lamp-kinkyuu_brake"><span class="lamp-kanji">緊急ブレーキ</span><span class="lamp-sub">Emergency</span></div>
          </div>
          <div class="unit-bar" id="unitBar"></div>
          <div class="diamond-row">
            <span class="diamond-dot" id="dia-0">◆ 1U–2U</span>
            <span class="diamond-dot" id="dia-1">◆ 3U–4U</span>
          </div>
        </div>

        <!-- Train Notches -->
        <div class="meters-grid" id="trainMeters">
          <div class="meter-box">
            <div class="meter-head">
              <span class="meter-name">Power Handle (N..P13)</span>
              <span class="meter-val" id="powerLabel">N (0x12)</span>
            </div>
            <div class="seg-row" id="powerMeter"></div>
          </div>
          <div class="meter-box">
            <div class="meter-head">
              <span class="meter-name">Brake Handle (Rel..B7..EB)</span>
              <span class="meter-val" id="brakeLabel">Release (0x1c)</span>
            </div>
            <div class="seg-row" id="brakeMeter"></div>
          </div>
        </div>

        <!-- Flight Yoke & Throttle (Jet de Go!) -->
        <div class="flight-wrap" id="flightMeters">
          <div class="reticle">
            <div style="position:absolute;left:50%;top:0;bottom:0;width:1px;background:rgba(255,255,255,0.08)"></div>
            <div style="position:absolute;top:50%;left:0;right:0;height:1px;background:rgba(255,255,255,0.08)"></div>
            <div class="reticle-dot" id="yokeDot" style="left:50%;top:50%"></div>
          </div>
          <div class="meter-box">
            <div class="meter-head">
              <span class="meter-name">Thrust Lever</span>
              <span class="meter-val" id="thrustLabel">0%</span>
            </div>
            <div class="seg-row" id="thrustMeter"></div>
            <div style="margin-top:10px;font-size:0.82rem;color:var(--muted)" id="yokeCoords">Roll: 0.00 | Pitch: 0.00</div>
          </div>
        </div>

        <div class="btn-matrix" id="buttonMatrix"></div>
      </section>

      <!-- Right: Controller, Game Selection & Tools -->
      <section class="card ctrl-group ctrl-card">
        <div class="card-head" style="margin-bottom:2px">
          <span class="card-title">Controller &amp; Game Selection</span>
          <span class="pill" id="platformBadge">—</span>
        </div>

        <div>
          <label class="field-label">Controller Hardware</label>
          <div class="seg-tabs" id="controllerTabs">
            <button class="seg-tab active" data-ctrl="auto">Auto</button>
            <button class="seg-tab" data-ctrl="shinkansen">Shinkansen</button>
            <button class="seg-tab" data-ctrl="jet">Jet de Go!</button>
          </div>
        </div>

        <div class="profile-meta" id="detectBanner" style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px">
          <div id="detectSummary">Scanning for running emulator or game...</div>
          <button class="btn sm" id="btnAutoDetect" type="button">Detect Running Game</button>
        </div>

        <div>
          <label class="field-label" for="gameSelect">Select By Game Title</label>
          <select id="gameSelect"></select>
        </div>

        <div>
          <label class="field-label" for="profileSelect">Emulator / Mapping Profile</label>
          <select id="profileSelect"></select>
        </div>

        <div class="toggles" style="margin-top:-4px">
          <label><input type="checkbox" id="chkAutoFollow" checked /> Auto-Detect &amp; Follow Running Emulator / Game</label>
        </div>

        <div class="profile-meta" id="profileMeta">Loading profiles...</div>

        <div class="two-col">
          <div>
            <label class="field-label" for="backendSelect">Gamepad Backend</label>
            <select id="backendSelect">
              <option value="auto">Auto (OS Default)</option>
              <option value="ojd">OJD Virtual Pad (macOS)</option>
              <option value="uinput">Linux /dev/uinput</option>
              <option value="vigem">Windows ViGEmBus</option>
              <option value="retroarch-udp">RetroArch UDP 55400 (Android/LAN)</option>
            </select>
          </div>
          <div>
            <label class="field-label" for="retroarchPreset">RetroArch Target Host</label>
            <select id="retroarchPreset" style="margin-bottom:6px"></select>
            <input type="text" id="retroarchHost" value="127.0.0.1" placeholder="127.0.0.1 or Tailscale IP" />
          </div>
        </div>

        <div class="toggles">
          <label><input type="checkbox" id="chkLeds" checked /> Live LED &amp; Gauge Sync</label>
          <label><input type="checkbox" id="chkRumble" checked /> Handle Rumble</label>
          <label><input type="checkbox" id="chkPedal" checked /> Pedal = Horn (C)</label>
        </div>

        <div class="actions">
          <button class="btn primary" id="btnStart">Start Bridge</button>
          <button class="btn danger" id="btnStop" disabled>Stop</button>
          <button class="btn" id="btnLedTest">Test LEDs</button>
          <button class="btn" id="btnRaInstall">Install RetroArch Configs</button>
        </div>

        <details class="drawer">
          <summary>Advanced Timings &amp; Platform Diagnostics</summary>
          <div class="two-col" style="margin-top:10px">
            <div>
              <label class="field-label" for="pulseMs">Step Pulse (ms)</label>
              <input type="number" id="pulseMs" value="70" min="15" max="250" />
            </div>
            <div>
              <label class="field-label" for="gapMs">Step Gap (ms)</label>
              <input type="number" id="gapMs" value="65" min="15" max="250" />
            </div>
          </div>
          <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
            <button class="btn" id="btnSetupCheck" style="padding:8px 12px;font-size:0.8rem">Run Setup Check</button>
            <button class="btn" id="btnProbeHwBits" style="padding:8px 12px;font-size:0.8rem" title="Assert all non-rumble output bits on USB controller to check hardware LEDs">Probe HW LED Bits</button>
          </div>
          <div class="diag-log" id="diagLog">Ready.</div>
        </details>

        <div class="lan-strip" id="lanStrip"></div>
      </section>
    </div>

    <!-- Bottom: Connection & Tailscale Interface -->
    <section class="card conn-card" id="connectionCard">
      <div class="card-head" style="margin-bottom:0">
        <span class="card-title">Connection &amp; Tailscale Interface</span>
        <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center">
          <span class="pill" id="listenBadge">Listen: 0.0.0.0:8765</span>
          <span class="pill" id="viewerBadge">Viewers: 1</span>
          <span class="pill" id="linkLatencyPill">SSE Connected</span>
        </div>
      </div>

      <div class="conn-grid">
        <div class="ctrl-group">
          <div>
            <label class="field-label" for="hostConnSelect">Controller Host Options (This Machine / Tailscale / LAN)</label>
            <select id="hostConnSelect"></select>
          </div>
          <div>
            <label class="field-label" for="hostConnInput">Active Host URL (View or Control Any Machine Running This GUI)</label>
            <div class="conn-inline">
              <input type="text" id="hostConnInput" value="" placeholder="http://100.x.y.z:8765 or leave blank for this browser origin" />
              <button class="btn sm primary" id="btnConnectHost" type="button">Connect</button>
              <button class="btn sm" id="btnTestConn" type="button">Test</button>
              <button class="btn sm" id="btnSaveHost" type="button">Save</button>
              <button class="btn sm" id="btnRefreshConn" type="button">Refresh Net</button>
            </div>
          </div>
          <div class="conn-status" id="connStatusText">Connected to local browser origin.</div>
        </div>

        <div>
          <div class="card-head" style="margin-bottom:8px">
            <span class="field-label" style="margin:0">Tailnet Devices (Set RetroArch Target or Connect Host)</span>
          </div>
          <div class="peer-list" id="peerList">
            <div class="profile-meta">Probing Tailscale network...</div>
          </div>
        </div>
      </div>
    </section>
  </div>

  <script>
    const $ = (id) => document.getElementById(id);
    const CX = 120, CY = 124, R = 92;
    const START_DEG = 140, SWEEP_DEG = 260;

    function polar(cx, cy, r, deg) {
      const rad = (deg - 90) * Math.PI / 180;
      return [cx + r * Math.cos(rad), cy + r * Math.sin(rad)];
    }

    function arcPath(cx, cy, r, a0, a1) {
      const [x0, y0] = polar(cx, cy, r, a0);
      const [x1, y1] = polar(cx, cy, r, a1);
      const large = (a1 - a0) > 180 ? 1 : 0;
      return `M ${x0.toFixed(1)} ${y0.toFixed(1)} A ${r} ${r} 0 ${large} 1 ${x1.toFixed(1)} ${y1.toFixed(1)}`;
    }

    function initGaugeSvg() {
      const d = arcPath(CX, CY, R, -130, 130);
      $("gaugeArcBg").setAttribute("d", d);
      const valArc = $("gaugeArcVal");
      valArc.setAttribute("d", d);
      const len = valArc.getTotalLength();
      valArc.dataset.len = String(len);
      valArc.style.strokeDasharray = `${len} ${len}`;
      valArc.style.strokeDashoffset = String(len);

      const ticks = $("gaugeTicks");
      let html = "";
      for (let i = 1; i <= 22; i++) {
        const ang = -130 + (i / 22) * 260;
        const [x0, y0] = polar(CX, CY, R - 13, ang);
        const [x1, y1] = polar(CX, CY, R - 5, ang);
        html += `<line id="gseg-${i}" x1="${x0.toFixed(1)}" y1="${y0.toFixed(1)}" x2="${x1.toFixed(1)}" y2="${y1.toFixed(1)}" stroke="rgba(255,255,255,0.1)" stroke-width="4" stroke-linecap="round" />`;
      }
      ticks.innerHTML = html;

      $("approachBar").innerHTML = Array.from({ length: 10 }, (_, i) => `<div class="appr-seg" id="appr-${i}"></div>`).join("");
      $("powerMeter").innerHTML = Array.from({ length: 13 }, (_, i) => `<div class="seg" id="pwr-${i}"></div>`).join("");
      $("brakeMeter").innerHTML = Array.from({ length: 8 }, (_, i) => `<div class="seg" id="brk-${i}"></div>`).join("");
      $("thrustMeter").innerHTML = Array.from({ length: 10 }, (_, i) => `<div class="seg" id="thr-${i}"></div>`).join("");
      $("unitBar").innerHTML = [1, 2, 3, 4].map((u) => {
        const start = (u - 1) * 4 + 1;
        const cells = [0, 1, 2, 3].map((k) => {
          const car = start + k;
          return `<div class="car-cell" id="car-${car}">${car}</div>`;
        }).join("");
        return `<div class="unit-group"><div class="unit-hdr"><span class="unit-badge">${u}U</span><span>${start}–${start + 3}</span></div><div class="car-cells">${cells}</div></div>`;
      }).join("");
    }

    let UI_LAMP_TEST = false;

    let META = null;
    let selectedController = "auto";

    function renderGameOptions(currentGameId) {
      if (!META) return;
      const sel = $("gameSelect");
      const allGames = META.games || [];
      const filtered = allGames.filter((g) => selectedController === "auto" || g.controller === selectedController);
      const ledTrains = filtered.filter((g) => g.controller === "shinkansen" && g.leds_supported);
      const otherTrains = filtered.filter((g) => g.controller === "shinkansen" && !g.leds_supported);
      const flights = filtered.filter((g) => g.controller === "jet");

      let html = `<option value="__auto__">Auto-Detect Running Game / Emulator</option>`;
      if (ledTrains.length) {
        html += `<optgroup label="Train Titles — Live Controller LEDs Supported">${ledTrains.map((g) => `<option value="${g.id}">${g.title} (${g.system} · ${g.emulator})</option>`).join("")}</optgroup>`;
      }
      if (otherTrains.length) {
        html += `<optgroup label="Train Titles — Controls Only (No Hardware LEDs)">${otherTrains.map((g) => `<option value="${g.id}">${g.title} (${g.system})</option>`).join("")}</optgroup>`;
      }
      if (flights.length) {
        html += `<optgroup label="Jet de Go! &amp; Flight Titles">${flights.map((g) => `<option value="${g.id}">${g.title} (${g.system})</option>`).join("")}</optgroup>`;
      }
      html += `<option value="__custom__">Custom / Manual Profile Selection</option>`;
      sel.innerHTML = html;
      if (currentGameId && [...sel.options].some((o) => o.value === currentGameId)) {
        sel.value = currentGameId;
      } else {
        sel.value = "__custom__";
      }
    }

    function syncGameFromProfile(profileId) {
      if (!META) return;
      const gSel = $("gameSelect");
      if (gSel.value === "__auto__" && profileId === "auto") return;
      const currentGame = (META.games || []).find((g) => g.id === gSel.value);
      if (currentGame && currentGame.profile_id === profileId) return;
      const firstMatch = (META.games || []).find((g) => g.profile_id === profileId && (selectedController === "auto" || g.controller === selectedController));
      gSel.value = firstMatch ? firstMatch.id : "__custom__";
    }

    function renderProfileOptions(currentId) {
      if (!META) return;
      const sel = $("profileSelect");
      const groups = [
        { label: "Train Simulators (Shinkansen TCPP-20011)", items: META.train_profiles },
        { label: "Flight Simulators (Jet de Go! TCPP-20005)", items: META.jet_profiles },
      ];
      sel.innerHTML = `<option value="auto">Auto-Detect from Running Emulator / Game [auto]</option>` + groups
        .filter((g) => selectedController === "auto" || (selectedController === "shinkansen" && g.items[0].controller === "shinkansen") || (selectedController === "jet" && g.items[0].controller === "jet"))
        .map((g) => `<optgroup label="${g.label}">${g.items.map((p) => `<option value="${p.id}">${p.name} [${p.id}]</option>`).join("")}</optgroup>`)
        .join("");
      if ([...sel.options].some((o) => o.value === currentId)) {
        sel.value = currentId;
      }
      syncGameFromProfile(sel.value);
      updateProfileMeta();
    }

    function updateProfileMeta() {
      if (!META) return;
      const gSel = $("gameSelect");
      const gEntry = (META.games || []).find((x) => x.id === gSel.value);
      const id = $("profileSelect").value;
      if (id === "auto") {
        $("profileMeta").innerHTML = `<strong>Auto-Detect Mode</strong> · Probes PCSX2 PINE, RetroArch UDP 55355, DuckStation, Dolphin, PPSSPP, RPCS3 &amp; Ryujinx automatically.`;
        return;
      }
      const p = META.all_profiles.find((x) => x.id === id);
      if (!p) return;
      const ledBadge = (gEntry ? gEntry.leds_supported : (p.enable_pine || p.enable_retroarch_leds))
        ? `<span style="color:var(--accent)">● Hardware LEDs Supported</span>`
        : `<span style="color:var(--muted)">○ Controls Only (No Hardware LEDs)</span>`;
      const titleLine = gEntry ? `<strong>${gEntry.title}</strong> · ${ledBadge}<br/>` : `${ledBadge}<br/>`;
      const noteText = gEntry && gEntry.notes ? gEntry.notes : p.notes;
      $("profileMeta").innerHTML = `${titleLine}<strong>${p.system}</strong> · ${p.emulators}<br/><span style="color:var(--accent)">${noteText}</span>`;
    }

    let LAST_DETECT_KEY = "";

    function applyDetectionBanner(det, running, forceSync = false) {
      if (!det) return;
      const emuPill = $("emuPill");
      if (det.detected) {
        emuPill.textContent = `Emulator: ${det.emulator}`;
        emuPill.className = "pill on";
        const gLabel = det.matched_game_title || det.game_title || det.matched_profile_id || "Ready";
        const ledTag = det.leds_supported ? "HW LEDs ON" : "Controls Only";
        $("detectSummary").innerHTML = `<strong>${det.emulator}</strong> (${det.source}) · ${gLabel}<br/><span style="color:var(--accent)">${ledTag}</span> · Profile: <code>${det.matched_profile_id || "—"}</code>`;
        const detKey = `${det.emulator}|${det.game_id}|${det.matched_profile_id}`;
        const changed = detKey !== LAST_DETECT_KEY;
        LAST_DETECT_KEY = detKey;
        if ((forceSync || changed) && $("chkAutoFollow") && $("chkAutoFollow").checked && !running && det.matched_profile_id) {
          const pSel = $("profileSelect");
          if ([...pSel.options].some((o) => o.value === det.matched_profile_id) && pSel.value !== "auto") {
            pSel.value = det.matched_profile_id;
          }
          if (det.matched_game_id && [...$("gameSelect").options].some((o) => o.value === det.matched_game_id)) {
            $("gameSelect").value = det.matched_game_id;
          } else if (det.matched_profile_id) {
            syncGameFromProfile(det.matched_profile_id);
          }
          updateProfileMeta();
        }
      } else {
        LAST_DETECT_KEY = "";
        emuPill.textContent = "Emulator: None";
        emuPill.className = "pill";
        $("detectSummary").textContent = det.notes || "No emulator detected running.";
      }
    }

    function updateUI(st) {
      const running = Boolean(st.running);
      const isJet = st.controller === "jet";
      const leds = st.leds || {};
      const inp = st.input || {};
      const game = st.game || {};

      $("bridgePill").textContent = running ? "Bridge Active" : "Bridge Idle";
      $("bridgePill").className = running ? "pill on" : (st.error ? "pill warn" : "pill");
      $("backendPill").textContent = st.backend_desc ? st.backend_desc : `Backend: ${st.backend}`;
      if (st.detection) applyDetectionBanner(st.detection, running);
      $("controllerPill").textContent = isJet ? "Jet de Go! TCPP-20005" : "Shinkansen TCPP-20011";
      $("btnStart").disabled = false;
      $("btnStart").textContent = running ? "Restart / Apply" : "Start Bridge";
      $("btnStop").disabled = !running;

      if (st.error) {
        $("gameBanner").textContent = `Error: ${st.error}`;
      } else if (game.title) {
        $("gameBanner").textContent = `${game.serial} · ${game.title}`;
      } else if (running) {
        $("gameBanner").textContent = `Bridging ${st.profile_name || st.profile_id}`;
      } else {
        $("gameBanner").textContent = "Standby — Select controller & game profile";
      }

      // Mood palette
      let mood = "coast";
      if (isJet) mood = "flight";
      else if ((inp.brake_index || 0) >= 8 || (leds.limit_approach || 0) >= 10) mood = "alert";
      else if ((inp.brake_index || 0) > 0) mood = "brake";
      else if ((inp.power_index || 0) > 0) mood = "power";
      document.body.setAttribute("data-mood", mood);

      // Gauges
      const spd = Math.max(0, Math.min(330, Number(leds.speedometer || 0)));
      const frac = spd / 330;
      const valArc = $("gaugeArcVal");
      const len = Number(valArc.dataset.len || 1);
      valArc.style.strokeDashoffset = String(len * (1 - frac));
      $("gaugeNeedle").style.transform = `rotate(${(-130 + frac * 260).toFixed(1)}deg)`;
      $("speedReadout").textContent = String(Math.round(leds.speedometer || 0)).padStart(3, "0");

      const gaugeSteps = Math.max(0, Math.min(22, Number(leds.speed_gauge || 0)));
      $("gaugeStepsReadout").textContent = `${String(gaugeSteps).padStart(2, "0")} / 22`;
      for (let i = 1; i <= 22; i++) {
        const el = $(`gseg-${i}`);
        if (el) el.setAttribute("stroke", i <= gaugeSteps ? "var(--accent)" : "rgba(255,255,255,0.1)");
      }

      const atc = Number(leds.atc_limit || 0);
      $("atcReadout").textContent = atc > 0 ? String(atc).padStart(3, "0") : "---";
      const appr = Math.max(0, Math.min(10, Number(leds.limit_approach || 0)));
      $("apprReadout").textContent = `${appr} / 10`;
      for (let i = 0; i < 10; i++) {
        const el = $(`appr-${i}`);
        el.className = "appr-seg";
        if (i < appr) el.classList.add(i >= 8 ? "lit-hi" : (i >= 5 ? "lit-mid" : "lit-low"));
      }

      const closed = Boolean(leds.door_lamp);
      $("doorLampTile").className = closed ? "door-lamp closed" : "door-lamp";
      $("doorText").textContent = closed ? "Locked · Clear to Depart" : "Open / Standby";
      $("rumbleLeftPill").className = leds.left_rumble ? "pill on" : "pill";
      $("rumbleRightPill").className = leds.right_rumble ? "pill on" : "pill";

      $("trainSubPanel").style.display = isJet ? "none" : "grid";
      $("trainMeters").style.display = isJet ? "none" : "grid";
      $("flightMeters").className = isJet ? "flight-wrap visible" : "flight-wrap";

      if (!isJet) {
        const pIdx = Number(inp.power_index || 0);
        const bIdx = Number(inp.brake_index || 0);
        $("masterNotchBadge").textContent = `${inp.power_label || "N"} · ${inp.brake_label || "Release"}`;
        $("powerLabel").textContent = `${inp.power_label || "N"} (0x${Number(inp.power_raw || 0x12).toString(16).padStart(2, "0")})`;
        $("brakeLabel").textContent = `${inp.brake_label || "Release"} (0x${Number(inp.brake_raw || 0x1c).toString(16).padStart(2, "0")})`;
        for (let i = 0; i < 13; i++) $(`pwr-${i}`).className = i < pIdx ? "seg on-power" : "seg";
        for (let i = 0; i < 8; i++) $(`brk-${i}`).className = i < bIdx ? (bIdx >= 8 ? "seg on-eb" : "seg on-brake") : "seg";

        const panel = st.panel || {};
        const lamps = UI_LAMP_TEST ? {
          kiki_kaihou: "amber",
          junbi_miryou: "amber",
          daisha: "amber",
          atc: "green",
          vcb: "amber",
          denki_kiki: "amber",
          densei_shikkou: "amber",
          kinkyuu_brake: "red",
        } : (panel.lamps || {});
        for (const [key, val] of Object.entries(lamps)) {
          const el = $(`lamp-${key}`);
          if (!el) continue;
          let cls = "lamp-tile";
          if (val === "amber") cls += " lit-amber";
          else if (val === "green") cls += " lit-green";
          else if (val === "red") cls += " lit-red";
          else if (val === "blink-amber") cls += " blink-amber";
          else if (val === "blink-red") cls += " blink-red";
          el.className = cls;
        }
        const unitMode = UI_LAMP_TEST ? "power" : (panel.unit_mode || "idle");
        const litCars = UI_LAMP_TEST ? 16 : Number(panel.lit_cars || 0);
        for (let c = 1; c <= 16; c++) {
          const cel = $(`car-${c}`);
          if (!cel) continue;
          let ccls = "car-cell";
          if (c <= litCars && unitMode !== "idle") {
            if (unitMode === "eb") ccls += " on-eb";
            else if (unitMode === "brake") ccls += " on-brake";
            else ccls += " on-power";
          }
          cel.className = ccls;
        }
        const dias = UI_LAMP_TEST ? [true, true] : (panel.diamonds || [false, false]);
        for (let d = 0; d < 2; d++) {
          const del = $(`dia-${d}`);
          if (del) del.className = dias[d] ? "diamond-dot lit" : "diamond-dot";
        }
      } else {
        const roll = Number(inp.roll || 0), pitch = Number(inp.pitch || 0), thr = Number(inp.throttle || 0);
        $("masterNotchBadge").textContent = `THR ${Math.round(thr * 100)}%`;
        $("yokeDot").style.left = `${50 + roll * 42}%`;
        $("yokeDot").style.top = `${50 - pitch * 42}%`;
        $("thrustLabel").textContent = `${Math.round(thr * 100)}%`;
        $("yokeCoords").textContent = `Roll: ${roll.toFixed(2)} | Pitch: ${pitch.toFixed(2)}`;
        const thrLit = Math.round(thr * 10);
        for (let i = 0; i < 10; i++) $(`thr-${i}`).className = i < thrLit ? "seg on-power" : "seg";
      }

      const activeBtns = new Set([...(inp.buttons || []), ...(inp.dpad || []), ...(inp.pedal_pressed ? ["Pedal"] : [])]);
      const keys = isJet
        ? ["A", "B", "C", "D", "Start", "Select", "DpadUp", "DpadDown", "DpadLeft", "DpadRight"]
        : ["Pedal", "A", "B", "C", "D", "Select", "Start", "DpadUp", "DpadDown", "DpadLeft", "DpadRight"];
      $("buttonMatrix").innerHTML = keys.map((k) => `<span class="keycap ${activeBtns.has(k) ? "active" : ""}">${k}</span>`).join("");
    }

    let API_BASE = "";
    let EVENT_SOURCE = null;

    function apiUrl(path) {
      return API_BASE ? `${API_BASE}${path}` : path;
    }

    async function api(path, body = null, baseOverride = null) {
      const target = baseOverride !== null ? `${baseOverride}${path}` : apiUrl(path);
      const opts = body === null
        ? { method: "GET" }
        : { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
      const res = await fetch(target, opts);
      return await res.json();
    }

    function copyChip(el, text) {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).catch(() => {});
      }
      const prev = el.textContent;
      el.textContent = "Copied!";
      setTimeout(() => { el.textContent = prev; }, 1100);
    }

    function setViewOnly(enabled) {
      const app = document.querySelector(".app");
      app.classList.toggle("view-only", enabled);
      $("btnViewMode").textContent = enabled ? "Show Controls" : "Cockpit View";
      $("btnViewMode").className = enabled ? "pill pill-btn on" : "pill pill-btn";
    }

    function applyConnectionMeta(meta) {
      if (!meta) return;
      const ts = meta.tailscale || {};
      if (ts.running && (ts.ip || ts.dns_name)) {
        $("tailscalePill").textContent = `Tailscale: ${ts.ip || ts.dns_name}`;
        $("tailscalePill").className = "pill on";
      } else if (ts.available) {
        $("tailscalePill").textContent = "Tailscale: Idle";
        $("tailscalePill").className = "pill";
      } else {
        $("tailscalePill").textContent = "Tailscale: LAN Ready";
        $("tailscalePill").className = "pill";
      }

      $("listenBadge").textContent = `Listen: ${meta.listen_host || "0.0.0.0"}:${meta.listen_port || 8765}`;
      const vc = Number(meta.viewer_count || 0);
      $("viewerBadge").textContent = `Viewers: ${vc}`;
      $("viewerBadge").className = vc > 1 ? "pill on" : "pill";

      // Populate RetroArch host presets including this machine's Tailscale IP and peers
      const raSel = $("retroarchPreset");
      const currentRa = $("retroarchHost").value.trim() || "127.0.0.1";
      const raOpts = meta.retroarch_options || [{ label: "This Machine (127.0.0.1)", host: "127.0.0.1" }];
      raSel.innerHTML = raOpts.map((o) => `<option value="${o.host}">${o.label}</option>`).join("") + `<option value="__custom__">Custom IP / Hostname...</option>`;
      raSel.value = raOpts.some((o) => o.host === currentRa) ? currentRa : "__custom__";

      // Populate Host Connection Options (This host's Tailscale IP, MagicDNS, LAN, saved hosts)
      const hostSel = $("hostConnSelect");
      const hOpts = meta.host_options || [];
      hostSel.innerHTML = hOpts.map((o) => `<option value="${o.url || ""}">${o.label}</option>`).join("");
      hostSel.value = API_BASE;

      // Render Share URL chips
      const strip = $("lanStrip");
      const chips = [];
      for (const u of (meta.lan_urls || meta.urls || [])) {
        chips.push(`<code class="url-chip" data-copy="${u}" title="Copy LAN / Local URL">${u}</code>`);
      }
      for (const u of (ts.urls || [])) {
        chips.push(`<code class="url-chip ts" data-copy="${u}" title="Copy Tailscale Remote URL">Tailscale: ${u}</code>`);
      }
      for (const vu of (ts.view_urls || [])) {
        chips.push(`<code class="url-chip ts" data-copy="${vu}" title="Copy Tailscale Cockpit View URL">Cockpit: ${vu}</code>`);
        break;
      }
      const serveHint = ts.serve_cmd ? `<div style="width:100%;font-size:0.74rem;color:var(--muted)">HTTPS PWA over Tailscale: <code style="color:var(--text)">${ts.serve_cmd}</code></div>` : "";
      strip.innerHTML = `<span>Share / Open on Another Device (click to copy):</span>${chips.join("")}${serveHint}`;
      strip.querySelectorAll("[data-copy]").forEach((el) => {
        el.addEventListener("click", () => copyChip(el, el.dataset.copy));
      });

      // Render Tailscale Peers
      const peerList = $("peerList");
      const peers = ts.peers || [];
      if (!peers.length) {
        const selfSummary = ts.ip ? `This host is active on Tailscale at <strong>${ts.ip}</strong>${ts.dns_name ? ` (${ts.dns_name})` : ""}. No other peers returned.` : "No Tailscale peers detected. Ensure Tailscale is signed in on both machines.";
        peerList.innerHTML = `<div class="profile-meta">${selfSummary}</div>`;
      } else {
        peerList.innerHTML = peers.map((p) => `
          <div class="peer-item">
            <div class="peer-meta">
              <span class="peer-dot ${p.online ? "online" : ""}"></span>
              <div>
                <div style="font-weight:600;color:var(--text)">${p.name}</div>
                <div style="font-size:0.75rem;color:var(--muted)">${p.ip}${p.os ? " · " + p.os : ""}${p.online ? " · Online" : " · Offline"}</div>
              </div>
            </div>
            <div style="display:flex;gap:6px">
              <button class="btn sm" type="button" data-ra-ip="${p.ip}">RetroArch Target</button>
              <button class="btn sm" type="button" data-host-url="http://${p.ip}:${meta.listen_port || 8765}">Connect UI</button>
            </div>
          </div>
        `).join("");
        peerList.querySelectorAll("[data-ra-ip]").forEach((btn) => {
          btn.addEventListener("click", () => {
            $("retroarchHost").value = btn.dataset.raIp;
            raSel.value = raOpts.some((o) => o.host === btn.dataset.raIp) ? btn.dataset.raIp : "__custom__";
            $("connStatusText").textContent = `RetroArch Target IP set to ${btn.dataset.raIp}`;
          });
        });
        peerList.querySelectorAll("[data-host-url]").forEach((btn) => {
          btn.addEventListener("click", () => {
            $("hostConnInput").value = btn.dataset.hostUrl;
            connectToHost(btn.dataset.hostUrl);
          });
        });
      }
    }

    function connectEvents() {
      if (EVENT_SOURCE) {
        EVENT_SOURCE.close();
        EVENT_SOURCE = null;
      }
      const es = new EventSource(apiUrl("/api/events"));
      EVENT_SOURCE = es;
      es.onopen = () => {
        $("linkLatencyPill").textContent = API_BASE ? `Live: ${API_BASE.replace(/^https?:\/\//, "")}` : "SSE Connected";
        $("linkLatencyPill").className = "pill on";
        api("/api/state").then((d) => {
          if (d && d.meta) { META = d.meta; applyConnectionMeta(META); }
          if (d && d.state) updateUI(d.state);
        }).catch(() => {});
      };
      es.onerror = () => {
        $("linkLatencyPill").textContent = "Reconnecting...";
        $("linkLatencyPill").className = "pill warn";
      };
      es.onmessage = (e) => {
        try {
          const msg = JSON.parse(e.data);
          if (msg.type === "snapshot" && msg.state) updateUI(msg.state);
        } catch (_err) {}
      };
    }

    async function connectToHost(rawUrl) {
      let clean = (rawUrl || "").trim().replace(/\/+$/, "");
      if (clean && !/^https?:\/\//i.test(clean)) clean = `http://${clean}`;
      const t0 = performance.now();
      $("connStatusText").textContent = `Connecting to ${clean || window.location.origin}...`;
      try {
        const data = await api("/api/state", null, clean);
        const ms = Math.round(performance.now() - t0);
        API_BASE = clean;
        META = data.meta;
        renderProfileOptions(data.state.profile_id);
        applyConnectionMeta(META);
        updateUI(data.state);
        connectEvents();
        $("connStatusText").textContent = `Connected to ${clean || window.location.origin} (${ms} ms)`;
      } catch (err) {
        $("connStatusText").textContent = `Connection failed for ${clean || "local origin"}: ${err.message || err}`;
      }
    }

    async function boot() {
      initGaugeSvg();
      const qs = new URLSearchParams(window.location.search);
      const urlViewOnly = qs.get("view") === "1" || qs.get("readonly") === "1";
      const qsHost = (qs.get("host") || "").trim().replace(/\/+$/, "");
      if (qsHost) {
        API_BASE = /^https?:\/\//i.test(qsHost) ? qsHost : `http://${qsHost}`;
        $("hostConnInput").value = API_BASE;
      }

      const data = await api("/api/state");
      META = data.meta;
      $("platformBadge").textContent = `${META.platform} · ${META.default_backend}`;
      if (META.pine && META.pine.enabled === true) {
        $("pinePill").textContent = META.pine.socket_exists ? "PCSX2 PINE: Ready" : "PCSX2 PINE: Enabled";
        $("pinePill").className = META.pine.socket_exists ? "pill on" : "pill";
      } else {
        $("pinePill").textContent = "PCSX2 PINE: Off";
      }

      const lockControls = Boolean(META.read_only);
      setViewOnly(urlViewOnly || lockControls);
      if (lockControls) {
        $("btnViewMode").style.display = "none";
      } else {
        $("btnViewMode").addEventListener("click", () => {
          const isView = document.querySelector(".app").classList.contains("view-only");
          setViewOnly(!isView);
        });
      }

      selectedController = "auto";
      renderGameOptions(data.state.game_id || "");
      renderProfileOptions(data.state.profile_id);
      applyConnectionMeta(META);
      updateUI(data.state);

      async function runDetect(silent = false) {
        if (!silent) $("detectSummary").textContent = "Probing PCSX2, RetroArch & emulator processes...";
        try {
          const res = await api(`/api/detect?controller=${encodeURIComponent(selectedController)}`);
          if (res && res.detection) applyDetectionBanner(res.detection, Boolean(res.state && res.state.running), !silent);
        } catch (_err) {}
      }
      $("btnAutoDetect").addEventListener("click", () => runDetect(false));
      runDetect(true);
      setInterval(() => {
        if ($("chkAutoFollow").checked) runDetect(true);
      }, 3000);

      $("retroarchPreset").addEventListener("change", (e) => {
        if (e.target.value && e.target.value !== "__custom__") {
          $("retroarchHost").value = e.target.value;
        }
      });
      $("retroarchHost").addEventListener("input", () => {
        const val = $("retroarchHost").value.trim();
        const raSel = $("retroarchPreset");
        raSel.value = [...raSel.options].some((o) => o.value === val) ? val : "__custom__";
      });

      $("hostConnSelect").addEventListener("change", (e) => {
        $("hostConnInput").value = e.target.value;
      });
      $("btnConnectHost").addEventListener("click", () => connectToHost($("hostConnInput").value));
      $("btnTestConn").addEventListener("click", async () => {
        let clean = ($("hostConnInput").value || "").trim().replace(/\/+$/, "");
        if (clean && !/^https?:\/\//i.test(clean)) clean = `http://${clean}`;
        const t0 = performance.now();
        try {
          const info = await api("/api/connection", null, clean);
          const ms = Math.round(performance.now() - t0);
          $("connStatusText").textContent = `Reachable: ${clean || window.location.origin} (${ms} ms · ${info.viewer_count || 0} viewer(s))`;
        } catch (err) {
          $("connStatusText").textContent = `Unreachable (${clean || "local"}): ${err.message || err}`;
        }
      });
      $("btnSaveHost").addEventListener("click", async () => {
        const url = $("hostConnInput").value.trim();
        if (!url) return;
        const res = await api("/api/connection/save", { label: url.replace(/^https?:\/\//, ""), url });
        if (res.connection && META) {
          Object.assign(META, res.connection);
          applyConnectionMeta(META);
          $("connStatusText").textContent = `Saved host ${url}`;
        }
      });
      $("btnRefreshConn").addEventListener("click", async () => {
        const conn = await api("/api/connection");
        if (META) {
          Object.assign(META, conn);
          applyConnectionMeta(META);
          $("connStatusText").textContent = "Refreshed network interfaces & Tailscale peers.";
        }
      });

      document.querySelectorAll("#controllerTabs .seg-tab").forEach((btn) => {
        btn.addEventListener("click", () => {
          document.querySelectorAll("#controllerTabs .seg-tab").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
          selectedController = btn.dataset.ctrl;
          renderGameOptions($("gameSelect").value);
          renderProfileOptions($("profileSelect").value);
        });
      });

      $("gameSelect").addEventListener("change", () => {
        const gid = $("gameSelect").value;
        if (gid === "__auto__") {
          $("profileSelect").value = "auto";
          runDetect(false);
        } else {
          const g = (META.games || []).find((x) => x.id === gid);
          if (g && [...$("profileSelect").options].some((o) => o.value === g.profile_id)) {
            $("profileSelect").value = g.profile_id;
          }
        }
        updateProfileMeta();
      });

      $("profileSelect").addEventListener("change", () => {
        syncGameFromProfile($("profileSelect").value);
        updateProfileMeta();
      });

      $("btnStart").addEventListener("click", async () => {
        const res = await api("/api/start", {
          profile_id: $("profileSelect").value,
          game_id: $("gameSelect").value,
          auto_follow: $("chkAutoFollow").checked,
          controller: selectedController,
          backend: $("backendSelect").value,
          retroarch_host: $("retroarchHost").value.trim() || "127.0.0.1",
          leds: $("chkLeds").checked,
          rumble: $("chkRumble").checked,
          pedal_as_c: $("chkPedal").checked,
          pulse_ms: Number($("pulseMs").value || 70),
          gap_ms: Number($("gapMs").value || 65),
        });
        if (res.state) updateUI(res.state);
      });

      $("btnStop").addEventListener("click", async () => {
        const res = await api("/api/stop", {});
        if (res.state) updateUI(res.state);
      });

      $("btnLampTest").addEventListener("click", () => {
        UI_LAMP_TEST = !UI_LAMP_TEST;
        $("btnLampTest").textContent = UI_LAMP_TEST ? "Exit Lamp Test" : "Lamp Test";
        $("btnLampTest").className = UI_LAMP_TEST ? "pill pill-btn on" : "pill pill-btn";
        api("/api/state").then((d) => { if (d && d.state) updateUI(d.state); }).catch(() => {});
      });

      $("btnLedTest").addEventListener("click", async () => {
        $("diagLog").textContent = "Running hardware LED & rumble sweep...";
        const res = await api("/api/led-test", {});
        $("diagLog").textContent = res.message || JSON.stringify(res);
      });

      $("btnProbeHwBits").addEventListener("click", async () => {
        $("diagLog").textContent = "Probing all non-rumble output bits on hardware for 2.5s...";
        const res = await api("/api/led-test", { probe_all: true });
        $("diagLog").textContent = res.message || JSON.stringify(res);
      });

      $("btnRaInstall").addEventListener("click", async () => {
        const res = await api("/api/retroarch-install", {});
        $("diagLog").textContent = `Installed ${res.count} RetroArch config files into:\n${res.path}`;
      });

      $("btnSetupCheck").addEventListener("click", async () => {
        $("diagLog").textContent = "Checking platform drivers, USB, and emulators...";
        const res = await api("/api/setup-check", {});
        $("diagLog").textContent = res.output || "Done.";
      });

      connectEvents();
    }

    boot();
  </script>
</body>
</html>
"""


def make_gui_handler(controller: BridgeController, port: int):
    class GuiRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send_bytes(self, status: int, content_type: str, data: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()
            self.wfile.write(data)

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def _send_json(self, status: int, payload: object) -> None:
            self._send_bytes(status, "application/json; charset=utf-8", json.dumps(payload, default=str).encode("utf-8"))

        def _read_json(self) -> dict[str, object]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            if not raw:
                return {}
            parsed = json.loads(raw.decode("utf-8"))
            return parsed if isinstance(parsed, dict) else {}

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", _INDEX_HTML.encode("utf-8"))
                return
            if path == "/manifest.webmanifest":
                self._send_bytes(HTTPStatus.OK, "application/manifest+json; charset=utf-8", _MANIFEST_JSON.encode("utf-8"))
                return
            if path == "/icon.svg":
                self._send_bytes(HTTPStatus.OK, "image/svg+xml; charset=utf-8", _ICON_SVG.encode("utf-8"))
                return
            if path == "/api/state":
                actual_port = port or int(self.server.server_address[1])
                self._send_json(
                    HTTPStatus.OK,
                    {"state": controller.snapshot(), "meta": controller.metadata(actual_port)},
                )
                return
            if path == "/api/connection":
                actual_port = port or int(self.server.server_address[1])
                self._send_json(HTTPStatus.OK, controller.connection_summary(actual_port))
                return
            if path == "/api/detect":
                from urllib.parse import parse_qs

                qs = parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
                ctrl = (qs.get("controller") or ["auto"])[0]
                det = controller.detect_now(controller=ctrl)
                self._send_json(HTTPStatus.OK, {"ok": True, "detection": det, "state": controller.snapshot()})
                return
            if path == "/api/setup-check":
                self._send_json(HTTPStatus.OK, controller.run_setup_check())
                return
            if path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                q = controller.subscribe()
                idle_ticks = 0
                try:
                    while True:
                        try:
                            msg = q.get(timeout=1.0)
                            idle_ticks = 0
                            self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            idle_ticks += 1
                            if idle_ticks >= 10:
                                idle_ticks = 0
                                self.wfile.write(b": keepalive\n\n")
                                self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    controller.unsubscribe(q)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown path: {path}"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            try:
                body = self._read_json()
                if controller._read_only and path in (
                    "/api/start",
                    "/api/stop",
                    "/api/led-test",
                    "/api/retroarch-install",
                ):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "GUI server is locked in view-only mode (--gui-read-only)."},
                    )
                    return
                if path == "/api/start":
                    self._send_json(HTTPStatus.OK, {"ok": True, "state": controller.start_bridge(body)})
                    return
                if path == "/api/stop":
                    self._send_json(HTTPStatus.OK, {"ok": True, "state": controller.stop_bridge()})
                    return
                if path == "/api/led-test":
                    self._send_json(
                        HTTPStatus.OK,
                        controller.run_led_test(probe_all=bool(body.get("probe_all", False))),
                    )
                    return
                if path == "/api/retroarch-install":
                    self._send_json(HTTPStatus.OK, controller.install_retroarch_configs())
                    return
                if path == "/api/connection/save":
                    if controller._read_only:
                        self._send_json(
                            HTTPStatus.FORBIDDEN,
                            {"ok": False, "error": "GUI server is locked in view-only mode (--gui-read-only)."},
                        )
                        return
                    actual_port = port or int(self.server.server_address[1])
                    controller.save_custom_host(
                        str(body.get("label") or ""),
                        str(body.get("url") or ""),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "connection": controller.connection_summary(actual_port)})
                    return
                if path == "/api/detect":
                    det = controller.detect_now(
                        controller=str(body.get("controller") or "auto"),
                        retroarch_cmd_host=body.get("retroarch_cmd_host"),  # type: ignore[arg-type]
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "detection": det, "state": controller.snapshot()})
                    return
                if path == "/api/setup-check":
                    self._send_json(HTTPStatus.OK, controller.run_setup_check())
                    return
                self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown endpoint: {path}"})
            except (ValueError, KeyError, OSError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})

    return GuiRequestHandler


def create_gui_server(
    host: str = DEFAULT_GUI_HOST,
    port: int = DEFAULT_GUI_PORT,
    base_args: argparse.Namespace | None = None,
    *,
    read_only: bool = False,
) -> tuple[ThreadingHTTPServer, BridgeController]:
    """Create the Neo-Zen Web/PWA GUI HTTP server and controller."""
    controller = BridgeController(base_args=base_args, read_only=read_only, listen_host=host)
    server = ThreadingHTTPServer((host, port), make_gui_handler(controller, port))
    server.daemon_threads = True
    return server, controller


def run_gui_server(args: argparse.Namespace) -> int:
    """Start the Neo-Zen Web/PWA GUI server and optionally open the default browser."""
    raw_host = str(getattr(args, "gui_host", DEFAULT_GUI_HOST))
    host, host_note = resolve_gui_bind_host(raw_host)
    port = int(getattr(args, "gui_port", DEFAULT_GUI_PORT))
    read_only = bool(getattr(args, "gui_read_only", False))
    open_browser = not bool(getattr(args, "no_browser", False))

    server, controller = create_gui_server(host=host, port=port, base_args=args, read_only=read_only)
    actual_port = server.server_address[1]
    urls = detect_lan_urls(actual_port)
    ts = detect_tailscale_status(actual_port)
    ts_urls = list(ts.get("urls") or [])

    print("============================================================")
    print("  Taito Controller Adapter — Neo-Zen Cross-Platform GUI")
    if host_note:
        print(f"  Bind Note:       {host_note}")
    print(f"  Listening On:    {host}:{actual_port}")
    print(f"  Local URL:       {urls[0]}")
    for lan in urls[1:]:
        print(f"  LAN / Mobile:    {lan}  (Android / iPadOS / iOS)")
    if ts_urls:
        for tsu in ts_urls:
            print(f"  Tailscale URL:   {tsu}")
        print(f"  Tailscale View:  {ts_urls[0]}/?view=1  (Telemetry cockpit)")
        print(f"  Tailscale HTTPS: {ts.get('serve_cmd')}  (optional PWA HTTPS)")
    else:
        print("  Tailscale:       Bind 0.0.0.0 ready (enable Tailscale for 100.x / *.ts.net)")
    if read_only:
        print("  Access Mode:     View-only (--gui-read-only; remote edits disabled)")
    print("  Press Ctrl+C to stop.")
    print("============================================================", flush=True)

    if open_browser and os.environ.get("SSH_CONNECTION") is None:
        threading.Timer(0.25, lambda: webbrowser.open(urls[0])).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping GUI...")
    finally:
        controller.stop_bridge()
        server.server_close()
    return 0
