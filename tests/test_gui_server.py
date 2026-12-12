"""Tests for the Neo-Zen cross-platform Web/PWA GUI server, Tailscale URLs, and CLI wiring."""

from __future__ import annotations

from http import client as http_client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import densha_shinkansen.gui_server as gui_server
from densha_shinkansen.cli import build_parser
from densha_shinkansen.gui_server import (
    compute_panel_indicators,
    create_gui_server,
    detect_tailscale_status,
    resolve_gui_bind_host,
)


class GuiServerTests(unittest.TestCase):
    def _request(
        self,
        port: int,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, bytes]:
        conn = http_client.HTTPConnection("127.0.0.1", port, timeout=3.0)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_cli_gui_subcommand_parses_flags(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "gui",
                "--gui-host",
                "tailscale",
                "--gui-port",
                "9000",
                "--gui-read-only",
                "--no-browser",
                "--profile",
                "pcsx2-shinkansen",
            ]
        )
        self.assertEqual(args.command, "gui")
        self.assertEqual(args.gui_host, "tailscale")
        self.assertEqual(args.gui_port, 9000)
        self.assertTrue(args.gui_read_only)
        self.assertTrue(args.no_browser)
        self.assertEqual(args.profile, "pcsx2-shinkansen")

        led_args = parser.parse_args(["led-test", "--probe-all"])
        self.assertTrue(led_args.probe_all)

    def test_compute_panel_indicators_transitions(self) -> None:
        idle = compute_panel_indicators({"running": False, "error": "", "input": {}, "leds": {}})
        self.assertEqual(idle["lamps"]["junbi_miryou"], "blink-amber")
        self.assertEqual(idle["lamps"]["vcb"], "amber")
        self.assertEqual(idle["unit_mode"], "idle")

        power_run = compute_panel_indicators(
            {
                "running": True,
                "error": "",
                "input": {"power_index": 7, "brake_index": 0},
                "leds": {"speedometer": 185, "atc_limit": 210, "limit_approach": 3, "door_lamp": True},
            }
        )
        self.assertEqual(power_run["lamps"]["junbi_miryou"], "off")
        self.assertEqual(power_run["lamps"]["atc"], "green")
        self.assertEqual(power_run["lamps"]["vcb"], "off")
        self.assertEqual(power_run["unit_mode"], "power")
        self.assertGreaterEqual(power_run["lit_cars"], 8)

        low_regen = compute_panel_indicators(
            {
                "running": True,
                "error": "",
                "input": {"power_index": 0, "brake_index": 4},
                "leds": {"speedometer": 8, "atc_limit": 30, "limit_approach": 2, "door_lamp": True},
            }
        )
        self.assertEqual(low_regen["lamps"]["densei_shikkou"], "amber")
        self.assertEqual(low_regen["lit_cars"], 0)

        eb_state = compute_panel_indicators(
            {
                "running": True,
                "error": "",
                "input": {"power_index": 0, "brake_index": 8},
                "leds": {"speedometer": 90, "atc_limit": 75, "limit_approach": 10, "door_lamp": True},
            }
        )
        self.assertEqual(eb_state["lamps"]["kinkyuu_brake"], "blink-red")
        self.assertEqual(eb_state["lamps"]["atc"], "blink-red")
        self.assertEqual(eb_state["lamps"]["vcb"], "amber")
        self.assertEqual(eb_state["lamps"]["densei_shikkou"], "amber")
        self.assertEqual(eb_state["unit_mode"], "eb")
        self.assertEqual(eb_state["lit_cars"], 16)

        test_mode = compute_panel_indicators({"running": False}, lamp_test=True)
        self.assertEqual(test_mode["lit_cars"], 16)
        self.assertEqual(test_mode["diamonds"], [True, True])
        self.assertEqual(test_mode["lamps"]["kinkyuu_brake"], "red")

    def test_detect_tailscale_status_parses_magicdns_ipv4_and_peers(self) -> None:
        sample = json.dumps(
            {
                "BackendState": "Running",
                "Self": {
                    "HostName": "sim-mac",
                    "TailscaleIPs": ["100.88.12.34", "fd7a:115c:a1e0::1"],
                    "DNSName": "sim-mac.tail1234.ts.net.",
                },
                "Peer": {
                    "p1": {
                        "HostName": "linux-rig",
                        "DNSName": "linux-rig.tail1234.ts.net.",
                        "TailscaleIPs": ["100.88.12.55"],
                        "OS": "linux",
                        "Online": False,
                    },
                    "p2": {
                        "HostName": "localhost",
                        "DNSName": "ipad-pro.tail1234.ts.net.",
                        "TailscaleIPs": ["100.88.12.99"],
                        "OS": "iOS",
                        "Online": True,
                    },
                },
            }
        )
        info = detect_tailscale_status(8765, cli_path="tailscale", status_runner=lambda: sample)
        self.assertTrue(info["available"])
        self.assertTrue(info["running"])
        self.assertEqual(info["hostname"], "sim-mac")
        self.assertEqual(info["ip"], "100.88.12.34")
        self.assertEqual(info["dns_name"], "sim-mac.tail1234.ts.net")
        self.assertEqual(
            info["urls"],
            ["http://100.88.12.34:8765", "http://sim-mac.tail1234.ts.net:8765"],
        )
        self.assertEqual(
            info["view_urls"],
            ["http://100.88.12.34:8765/?view=1", "http://sim-mac.tail1234.ts.net:8765/?view=1"],
        )
        self.assertEqual(info["https_url"], "https://sim-mac.tail1234.ts.net")
        self.assertEqual(info["serve_cmd"], "tailscale serve --bg 8765")
        peers = info["peers"]
        self.assertEqual(len(peers), 2)
        self.assertEqual(peers[0]["name"], "ipad-pro")
        self.assertTrue(peers[0]["online"])

        with mock.patch.object(gui_server, "detect_tailscale_status", return_value=info):
            resolved, note = resolve_gui_bind_host("tailscale")
            self.assertEqual(resolved, "100.88.12.34")
            self.assertIn("100.88.12.34", note or "")

    def test_gui_server_serves_pages_state_sse_and_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hosts_file = Path(tmpdir) / "connection_hosts.json"
            with mock.patch.object(gui_server, "CONNECTION_HOSTS_PATH", hosts_file):
                server, controller = create_gui_server(host="127.0.0.1", port=0)
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    status, html_bytes = self._request(port, "GET", "/")
                    self.assertEqual(status, 200)
                    html = html_bytes.decode("utf-8")
                    self.assertIn("Taito Controller Adapter", html)
                    self.assertIn("manifest.webmanifest", html)
                    self.assertIn("Cockpit View", html)
                    self.assertIn("connectionCard", html)
                    self.assertIn("hostConnSelect", html)
                    self.assertIn("retroarchPreset", html)
                    self.assertIn("peerList", html)
                    for lid in (
                        "lamp-kiki_kaihou",
                        "lamp-junbi_miryou",
                        "lamp-daisha",
                        "lamp-atc",
                        "lamp-vcb",
                        "lamp-denki_kiki",
                        "lamp-densei_shikkou",
                        "lamp-kinkyuu_brake",
                        "unitBar",
                        "btnLampTest",
                        "btnProbeHwBits",
                        "gameSelect",
                        "btnAutoDetect",
                        "chkAutoFollow",
                        "emuPill",
                    ):
                        self.assertIn(lid, html)

                    status, manifest_bytes = self._request(port, "GET", "/manifest.webmanifest")
                    self.assertEqual(status, 200)
                    manifest = json.loads(manifest_bytes.decode("utf-8"))
                    self.assertEqual(manifest["display"], "standalone")

                    status, svg_bytes = self._request(port, "GET", "/icon.svg")
                    self.assertEqual(status, 200)
                    self.assertIn("<svg", svg_bytes.decode("utf-8"))

                    controller._handle_bridge_event(
                        {
                            "type": "status",
                            "running": True,
                            "controller": "shinkansen",
                            "profile_id": "pcsx2-shinkansen",
                            "profile_name": "PS2 PCSX2 Shinkansen",
                            "backend": "ojd",
                        }
                    )
                    controller._handle_bridge_event(
                        {
                            "type": "input",
                            "input": {
                                "power_index": 7,
                                "power_label": "P7",
                                "power_raw": 0x90,
                                "brake_index": 0,
                                "brake_label": "Release",
                                "brake_raw": 0x1C,
                                "pedal_pressed": True,
                                "dpad": ["Up"],
                                "buttons": ["A", "C"],
                            },
                        }
                    )
                    controller._handle_bridge_event(
                        {
                            "type": "leds",
                            "leds": {
                                "speedometer": 185,
                                "atc_limit": 210,
                                "speed_gauge": 14,
                                "limit_approach": 3,
                                "door_lamp": True,
                                "left_rumble": False,
                                "right_rumble": True,
                            },
                        }
                    )
                    controller._handle_bridge_event(
                        {
                            "type": "game",
                            "source": "PCSX2 PINE",
                            "serial": "SLPM-67006",
                            "title": "Train Simulator: Kyushu Shinkansen",
                        }
                    )

                    status, state_bytes = self._request(port, "GET", "/api/state")
                    self.assertEqual(status, 200)
                    payload = json.loads(state_bytes.decode("utf-8"))
                    state = payload["state"]
                    meta = payload["meta"]
                    self.assertTrue(state["running"])
                    self.assertEqual(state["input"]["power_label"], "P7")
                    self.assertEqual(state["input"]["brake_label"], "Release")
                    self.assertTrue(state["input"]["pedal_pressed"])
                    self.assertEqual(state["panel"]["lamps"]["atc"], "green")
                    self.assertEqual(state["panel"]["unit_mode"], "power")
                    self.assertEqual(state["leds"]["speedometer"], 185)
                    self.assertEqual(state["leds"]["atc_limit"], 210)
                    self.assertEqual(state["leds"]["speed_gauge"], 14)
                    self.assertEqual(state["leds"]["limit_approach"], 3)
                    self.assertTrue(state["leds"]["door_lamp"])
                    self.assertEqual(state["game"]["serial"], "SLPM-67006")
                    self.assertFalse(meta["read_only"])
                    self.assertIn("tailscale", meta)
                    self.assertIn("host_options", meta)
                    self.assertIn("retroarch_options", meta)
                    self.assertGreaterEqual(len(meta["games"]), 20)
                    self.assertGreaterEqual(len(meta["all_profiles"]), 18)
                    self.assertTrue(any(f":{port}" in u for u in meta["urls"]))

                    with mock.patch(
                        "densha_shinkansen.gui_server.detect_active_emulator_and_game",
                        return_value={
                            "detected": True,
                            "emulator": "PCSX2",
                            "source": "PCSX2 PINE",
                            "confidence": "ipc",
                            "running_emulators": ["PCSX2"],
                            "game_id": "SLPM-65590",
                            "game_title": "Densha de Go! Final",
                            "matched_game_id": "ps2-final",
                            "matched_game_title": "Densha de Go! Final",
                            "matched_profile_id": "pcsx2-shinkansen",
                            "matched_profile_name": "PS2 PCSX2 (Shinkansen Native + PINE LEDs)",
                            "matched_controller": "shinkansen",
                            "leds_supported": True,
                            "notes": "Native Shinkansen",
                        },
                    ):
                        status, det_bytes = self._request(port, "GET", "/api/detect?controller=auto")
                        self.assertEqual(status, 200)
                        det_payload = json.loads(det_bytes.decode("utf-8"))
                        self.assertTrue(det_payload["ok"])
                        self.assertEqual(det_payload["detection"]["matched_game_id"], "ps2-final")
                        self.assertEqual(det_payload["state"]["detection"]["emulator"], "PCSX2")

                    status, save_bytes = self._request(
                        port,
                        "POST",
                        "/api/connection/save",
                        body=json.dumps({"label": "Remote Mac", "url": "100.126.189.111:8765"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                    )
                    self.assertEqual(status, 200)
                    save_payload = json.loads(save_bytes.decode("utf-8"))
                    self.assertTrue(save_payload["ok"])
                    self.assertTrue(
                        any(
                            o.get("url") == "http://100.126.189.111:8765"
                            for o in save_payload["connection"]["host_options"]
                        )
                    )

                    status, conn_bytes = self._request(port, "GET", "/api/connection")
                    self.assertEqual(status, 200)
                    conn_payload = json.loads(conn_bytes.decode("utf-8"))
                    self.assertEqual(conn_payload["listen_host"], "127.0.0.1")
                    self.assertEqual(conn_payload["listen_port"], port)

                    # Verify Jet de Go! flight input updates cleanly
                    controller._handle_bridge_event(
                        {
                            "type": "status",
                            "running": True,
                            "controller": "jet",
                            "profile_id": "jet-ps1",
                            "profile_name": "Jet de Go! (PS1)",
                            "backend": "ojd",
                        }
                    )
                    controller._handle_bridge_event(
                        {
                            "type": "input",
                            "input": {
                                "roll": -0.35,
                                "pitch": 0.42,
                                "throttle": 0.78,
                                "dpad": [],
                                "buttons": ["Trigger"],
                            },
                        }
                    )
                    snap = controller.snapshot()
                    self.assertEqual(snap["controller"], "jet")
                    self.assertAlmostEqual(float(snap["input"]["roll"]), -0.35, places=2)
                    self.assertAlmostEqual(float(snap["input"]["pitch"]), 0.42, places=2)
                    self.assertAlmostEqual(float(snap["input"]["throttle"]), 0.78, places=2)

                    conn = http_client.HTTPConnection("127.0.0.1", port, timeout=3.0)
                    try:
                        conn.request("GET", "/api/events")
                        sse_resp = conn.getresponse()
                        self.assertEqual(sse_resp.status, 200)
                        line = sse_resp.readline().decode("utf-8").strip()
                        self.assertTrue(line.startswith("data: "))
                        event_payload = json.loads(line[len("data: ") :])
                        self.assertEqual(event_payload["type"], "snapshot")
                        self.assertEqual(event_payload["state"]["leds"]["speedometer"], 185)
                    finally:
                        conn.close()

                    status, stop_bytes = self._request(
                        port,
                        "POST",
                        "/api/stop",
                        body=b"{}",
                        headers={"Content-Type": "application/json"},
                    )
                    self.assertEqual(status, 200)
                    stopped = json.loads(stop_bytes.decode("utf-8"))
                    self.assertTrue(stopped["ok"])
                    self.assertFalse(stopped["state"]["running"])
                finally:
                    controller.stop_bridge()
                    server.shutdown()
                    server.server_close()

    def test_gui_server_read_only_blocks_remote_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            hosts_file = Path(tmpdir) / "connection_hosts.json"
            with mock.patch.object(gui_server, "CONNECTION_HOSTS_PATH", hosts_file):
                server, controller = create_gui_server(host="127.0.0.1", port=0, read_only=True)
                port = server.server_address[1]
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    status, state_bytes = self._request(port, "GET", "/api/state")
                    self.assertEqual(status, 200)
                    payload = json.loads(state_bytes.decode("utf-8"))
                    self.assertTrue(payload["meta"]["read_only"])

                    for endpoint in (
                        "/api/start",
                        "/api/stop",
                        "/api/led-test",
                        "/api/retroarch-install",
                        "/api/connection/save",
                    ):
                        status, err_bytes = self._request(
                            port,
                            "POST",
                            endpoint,
                            body=b"{}",
                            headers={"Content-Type": "application/json"},
                        )
                        self.assertEqual(status, 403)
                        self.assertFalse(json.loads(err_bytes.decode("utf-8"))["ok"])
                finally:
                    controller.stop_bridge()
                    server.shutdown()
                    server.server_close()


if __name__ == "__main__":
    unittest.main()
