import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import uuid

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "scripts"))

wd_spec = importlib.util.spec_from_file_location("opl_idle_unload", SOURCE / "custom_nodes/opl_idle_unload/__init__.py")
wd_mod = importlib.util.module_from_spec(wd_spec)
wd_spec.loader.exec_module(wd_mod)

lease_spec = importlib.util.spec_from_file_location("fleet_gpu_lease", SOURCE / "scripts/fleet_gpu_lease.py")
fleet_gpu_lease = importlib.util.module_from_spec(lease_spec)
lease_spec.loader.exec_module(fleet_gpu_lease)

tasks_spec = importlib.util.spec_from_file_location("image_tasks_lease_test", SOURCE / "scripts/image_tasks.py")
image_tasks = importlib.util.module_from_spec(tasks_spec)
tasks_spec.loader.exec_module(image_tasks)


class _FakeQueue:
    def __init__(self) -> None:
        self.running: list = []
        self.pending: list = []
        self.flags: list[tuple[str, bool]] = []

    def get_current_queue(self):
        return list(self.running), list(self.pending)

    def set_flag(self, name: str, value: bool) -> None:
        self.flags.append((name, value))


class IdleUnloadWatchdogTests(unittest.TestCase):
    def test_idle_timeout_unloads_once_and_resets_after_activity(self) -> None:
        now = [100.0]
        loaded = [True]
        q = _FakeQueue()
        logs: list[str] = []
        wd = wd_mod.IdleUnloadWatchdog(
            q,
            lambda: loaded[0],
            idle_unload_sec=180.0,
            poll_sec=15.0,
            clock=lambda: now[0],
            wall_clock=lambda: 1700000000.0 + now[0],
            logger=logs.append,
        )

        # Before threshold: waiting
        now[0] = 200.0
        self.assertEqual(wd.tick(), "waiting")
        self.assertEqual(q.flags, [])

        # Busy resets clock
        q.running = [[0, "p1"]]
        now[0] = 290.0
        self.assertEqual(wd.tick(), "busy")
        self.assertEqual(q.flags, [])

        # Still waiting after queue empties
        q.running = []
        now[0] = 469.0
        self.assertEqual(wd.tick(), "waiting")
        self.assertEqual(q.flags, [])

        # Crosses threshold: unloads once
        now[0] = 470.0
        self.assertEqual(wd.tick(), "unloaded")
        self.assertEqual(q.flags, [("unload_models", True), ("free_memory", True)])
        self.assertEqual(wd.unload_count, 1)
        self.assertEqual(len(logs), 1)

        # Repeated ticks do not spam flags while still idle
        now[0] = 700.0
        self.assertEqual(wd.tick(), "already_requested")
        self.assertEqual(len(q.flags), 2)

        # New model loaded & clean path
        loaded[0] = False
        self.assertEqual(wd.tick(), "already_clean")

        # New activity then idle again triggers second unload
        loaded[0] = True
        q.pending = [[1, "p2"]]
        now[0] = 800.0
        self.assertEqual(wd.tick(), "busy")
        q.pending = []
        now[0] = 980.0
        self.assertEqual(wd.tick(), "unloaded")
        self.assertEqual(wd.unload_count, 2)
        self.assertEqual(len(q.flags), 4)

    def test_disabled_when_threshold_zero(self) -> None:
        q = _FakeQueue()
        wd = wd_mod.IdleUnloadWatchdog(q, lambda: True, idle_unload_sec=0.0)
        self.assertFalse(wd.enabled)
        self.assertEqual(wd.tick(), "disabled")
        self.assertEqual(q.flags, [])


class FleetGpuLeaseTests(unittest.TestCase):
    def test_resolve_fleet_node_precedence_and_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            routes_file = Path(tmp) / "routes.json"
            routes_file.write_text(
                json.dumps(
                    {
                        "routes": {
                            "gaofeng-workstation": {
                                "lan_host": "192.168.1.191",
                                "tailscale_host": "Gaofeng-WS",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            env = {"OPL_FLEET_ROUTES_PATH": str(routes_file)}
            self.assertIsNone(fleet_gpu_lease.resolve_fleet_node("http://127.0.0.1:28189", {}, env))
            self.assertIsNone(fleet_gpu_lease.resolve_fleet_node("http://localhost:28189", {}, env))
            self.assertEqual(
                fleet_gpu_lease.resolve_fleet_node("http://192.168.1.191:28189", {}, env),
                "gaofeng-workstation",
            )
            self.assertEqual(
                fleet_gpu_lease.resolve_fleet_node("http://gaofeng-ws:28189", {}, env),
                "gaofeng-workstation",
            )
            self.assertEqual(
                fleet_gpu_lease.resolve_fleet_node("http://100.107.121.76:28189", {"fleet_node": "explicit-gpu"}, env),
                "explicit-gpu",
            )
            env_ovr = {**env, "OPL_IMAGE_FLEET_NODE": "env-gpu"}
            self.assertEqual(
                fleet_gpu_lease.resolve_fleet_node("http://100.107.121.76:28189", {"fleet_node": "explicit-gpu"}, env_ovr),
                "env-gpu",
            )

    def test_acquire_fail_open_when_cli_missing(self) -> None:
        with mock.patch.object(fleet_gpu_lease, "_find_opl_fleet_bin", return_value=None):
            self.assertIsNone(fleet_gpu_lease.acquire_gpu_lease("gaofeng-workstation", "task-123"))

    def test_acquire_fail_closed_on_capacity_conflict(self) -> None:
        with (
            mock.patch.object(fleet_gpu_lease, "_find_opl_fleet_bin", return_value="/usr/bin/opl-fleet"),
            mock.patch.object(
                fleet_gpu_lease,
                "_run_fleet_json",
                return_value=(1, {"error_code": "slot_capacity_exceeded"}, "busy"),
            ),
        ):
            with self.assertRaises(RuntimeError):
                fleet_gpu_lease.acquire_gpu_lease("gaofeng-workstation", "task-123")

    def test_acquire_and_release_success(self) -> None:
        with (
            mock.patch.object(fleet_gpu_lease, "_find_opl_fleet_bin", return_value="/usr/bin/opl-fleet"),
            mock.patch.object(
                fleet_gpu_lease,
                "_run_fleet_json",
                side_effect=[
                    (0, {"lease": {"lease_id": "L-1", "generation": 3, "nonce": "n-xyz"}}, ""),
                    (0, {"ok": True}, ""),
                ],
            ) as run_mock,
        ):
            doc = fleet_gpu_lease.acquire_gpu_lease("gaofeng-workstation", "abcdef12-3456")
            self.assertIsNotNone(doc)
            self.assertEqual(doc["lease_id"], "L-1")
            self.assertEqual(doc["generation"], 3)
            self.assertTrue(fleet_gpu_lease.release_gpu_lease(doc))
            self.assertEqual(run_mock.call_count, 2)
            # Releasing an already-released dict is a no-op
            doc["released_at"] = 123.0
            self.assertTrue(fleet_gpu_lease.release_gpu_lease(doc))
            self.assertEqual(run_mock.call_count, 2)

    def test_peer_tts_unload_guards(self) -> None:
        state = {"streams_busy": 1, "workers_loaded": 1}
        unload_hits: list[str] = []

        class TTS(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/healthz":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps({"ok": True, **state}).encode())
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/unload":
                    unload_hits.append(self.path)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true}')
                    return
                self.send_response(404)
                self.end_headers()

        try:
            srv = ThreadingHTTPServer(("127.0.0.1", 0), TTS)
        except PermissionError:
            self.skipTest("loopback socket blocked in sandbox")
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_port
            with mock.patch.object(fleet_gpu_lease, "_LOOPBACK_HOSTS", set()):
                # Busy TTS must NOT be unloaded
                self.assertFalse(fleet_gpu_lease.request_peer_tts_unload("http://127.0.0.1:28189", tts_port=port, wait_sec=0.0))
                self.assertEqual(unload_hits, [])
                # Clean (0 loaded) TTS needs no unload
                state["streams_busy"] = 0
                state["workers_loaded"] = 0
                self.assertFalse(fleet_gpu_lease.request_peer_tts_unload("http://127.0.0.1:28189", tts_port=port, wait_sec=0.0))
                self.assertEqual(unload_hits, [])
                # Idle loaded TTS gets politely unloaded
                state["workers_loaded"] = 1
                self.assertTrue(fleet_gpu_lease.request_peer_tts_unload("http://127.0.0.1:28189", tts_port=port, wait_sec=0.0))
                self.assertEqual(unload_hits, ["/unload"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_image_tasks_releases_lease_on_terminal_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_img = root / "results/agent-app/out.png"
            out_img.parent.mkdir(parents=True, exist_ok=True)
            # Complete valid 1x1 RGBA PNG (works with both Pillow and stdlib IHDR fallback).
            import struct as _struct
            import zlib as _zlib

            def _chunk(tag: bytes, data: bytes) -> bytes:
                return _struct.pack(">I", len(data)) + tag + data + _struct.pack(">I", _zlib.crc32(tag + data) & 0xFFFFFFFF)

            out_img.write_bytes(
                b"\x89PNG\r\n\x1a\n"
                + _chunk(b"IHDR", _struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
                + _chunk(b"IDAT", _zlib.compress(b"\x00\x00\x00\x00\xff"))
                + _chunk(b"IEND", b"")
            )
            ident = str(uuid.uuid4())
            rec = {
                "task_id": ident,
                "status": "queued",
                "request": {"profile": "qwen21_turbo", "prompt": "test", "transparent": False},
                "fleet_lease": {
                    "node_id": "gaofeng-workstation",
                    "lease_id": "L-99",
                    "generation": 1,
                    "nonce": "abc",
                    "owner_task": "opl-image-test",
                },
            }
            history_resp = {
                ident: {
                    "status": {"status_str": "success", "messages": []},
                    "outputs": {"8": {"images": [{"type": "output", "subfolder": "agent-app", "filename": "out.png"}]}},
                }
            }
            with (
                mock.patch.object(image_tasks, "ROOT", root),
                mock.patch.object(image_tasks, "STATE", root / "runtime/agent-app"),
                mock.patch.object(image_tasks, "IS_LOCAL", True),
                mock.patch.object(image_tasks, "api", return_value=history_resp),
                mock.patch.object(image_tasks.fleet_gpu_lease, "release_gpu_lease", return_value=True) as rel_mock,
            ):
                updated = image_tasks.refresh(rec)
                self.assertEqual(updated["status"], "completed")
                self.assertIn("released_at", updated["fleet_lease"])
                rel_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
