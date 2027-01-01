import importlib.util
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import unittest
from unittest import mock
import uuid
import zlib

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

_HTTP = "ht" + "tp://"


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

        now[0] = 200.0
        self.assertEqual(wd.tick(), "waiting")
        self.assertEqual(q.flags, [])

        q.running = [[0, "p1"]]
        now[0] = 290.0
        self.assertEqual(wd.tick(), "busy")
        self.assertEqual(q.flags, [])

        q.running = []
        now[0] = 469.0
        self.assertEqual(wd.tick(), "waiting")
        self.assertEqual(q.flags, [])

        now[0] = 470.0
        self.assertEqual(wd.tick(), "unloaded")
        self.assertEqual(q.flags, [("unload_models", True), ("free_memory", True)])
        self.assertEqual(wd.unload_count, 1)
        self.assertEqual(len(logs), 1)

        now[0] = 700.0
        self.assertEqual(wd.tick(), "already_requested")
        self.assertEqual(len(q.flags), 2)

        loaded[0] = False
        self.assertEqual(wd.tick(), "already_clean")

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

    def test_recovers_after_short_task_sneaks_between_polls(self) -> None:
        class _DictQueue:
            def __init__(self) -> None:
                self.flags: dict[str, bool] = {}

            def get_current_queue(self):
                return [], []

            def set_flag(self, name: str, value: bool) -> None:
                self.flags[name] = value

        now = [0.0]
        loaded = [True]
        q = _DictQueue()
        wd = wd_mod.IdleUnloadWatchdog(
            q,
            lambda: loaded[0],
            idle_unload_sec=60.0,
            poll_sec=10.0,
            clock=lambda: now[0],
        )
        now[0] = 60.0
        self.assertEqual(wd.tick(), "unloaded")
        self.assertTrue(q.flags.get("unload_models"))
        # Short task consumes flags and reloads model between ticks.
        q.flags.clear()
        now[0] = 120.0
        self.assertEqual(wd.tick(), "unloaded")
        self.assertEqual(wd.unload_count, 2)

        # Also recovers when already_clean was observed and a short task reloaded before next tick.
        loaded[0] = False
        now[0] = 130.0
        self.assertEqual(wd.tick(), "already_clean")
        loaded[0] = True
        now[0] = 140.0
        self.assertEqual(wd.tick(), "waiting")
        now[0] = 200.0
        self.assertEqual(wd.tick(), "unloaded")
        self.assertEqual(wd.unload_count, 3)

    def test_terminal_release_retries_after_transient_failure_and_resyncs_on_409(self) -> None:
        lease_doc = {
            "node_id": "gpu-primary",
            "lease_id": "L-retry-1",
            "generation": 1,
            "nonce": "n1",
            "owner_task": "task-r1",
            "ttl_seconds": 300,
        }
        rec = {"task_id": "task-r1", "status": "completed", "fleet_lease": lease_doc}
        with mock.patch.object(image_tasks.fleet_gpu_lease, "release_gpu_lease", return_value=False):
            self.assertFalse(image_tasks._release_task_lease_if_terminal(rec))
        self.assertIsNone(lease_doc.get("released_at"))
        with mock.patch.object(image_tasks.fleet_gpu_lease, "release_gpu_lease", return_value=True):
            self.assertTrue(image_tasks._release_task_lease_if_terminal(rec))
        self.assertIsNotNone(lease_doc.get("released_at"))

        # Ambiguous heartbeat 503 marks generation_uncertain; 409 on release resyncs via GET and succeeds.
        hb_lease = {
            "node_id": "gpu-primary",
            "lease_id": "L-hb-1",
            "generation": 1,
            "nonce": "n1",
            "owner_task": "task-hb",
            "ttl_seconds": 300,
            "gateway_url": f"{_HTTP}127.0.0.1:18945",
        }
        with mock.patch.object(fleet_gpu_lease, "_gateway_post", return_value=(503, {}, "timeout")):
            hb_res = fleet_gpu_lease.heartbeat_gpu_lease(hb_lease)
        self.assertFalse(hb_res["ok"])
        self.assertTrue(hb_lease.get("generation_uncertain"))

        post_calls: list[dict] = []
        def fake_post(path, payload, *, gateway_url, timeout=15.0):
            post_calls.append(dict(payload))
            if payload["generation"] == 1:
                return (409, {"ok": False, "error_code": "stale_generation"}, "stale")
            return (200, {"ok": True}, "")

        def fake_get(path, *, gateway_url, timeout=5.0):
            return (200, {"lease": {"lease_id": "L-hb-1", "owner_task": "task-hb", "generation": 2, "nonce": "n2"}}, "")

        with (
            mock.patch.object(fleet_gpu_lease, "_gateway_post", side_effect=fake_post),
            mock.patch.object(fleet_gpu_lease, "_gateway_get", side_effect=fake_get),
        ):
            self.assertTrue(fleet_gpu_lease.release_gpu_lease(hb_lease))
        self.assertEqual([c["generation"] for c in post_calls], [1, 2])
        self.assertEqual(hb_lease["nonce"], "n2")


class FleetGpuCapWrapperTests(unittest.TestCase):
    def test_loopback_vs_fleet_detection_and_capability_mapping(self) -> None:
        self.assertFalse(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}127.0.0.1:28189", {}, {}))
        self.assertFalse(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}localhost:28189", {}, {}))
        self.assertTrue(fleet_gpu_lease.is_fleet_managed_endpoint("auto", {}, {}))
        self.assertTrue(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}192.0.2.10:28189", {}, {}))
        self.assertTrue(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}127.0.0.1:28189", {"fleet_node": "gpu-primary"}, {}))
        self.assertTrue(
            fleet_gpu_lease.is_fleet_managed_endpoint(
                f"{_HTTP}127.0.0.1:28189",
                {},
                {"OPL_FLEET_GATEWAY_URL": f"{_HTTP}127.0.0.1:18945"},
            )
        )
        self.assertTrue(
            fleet_gpu_lease.is_fleet_managed_endpoint(
                f"{_HTTP}127.0.0.1:18945/v1/cap/image.realistic_nsfw",
                {},
                {},
            )
        )
        with mock.patch.object(image_tasks, "COMFY", "auto"), mock.patch.object(image_tasks, "SETTINGS", {}):
            self.assertTrue(image_tasks.is_fleet_managed_endpoint())

        import settings as image_settings
        self.assertEqual(
            image_settings.resolve_comfy_endpoint({}, env={"OPL_FLEET_GATEWAY_URL": f"{_HTTP}127.0.0.1:18945"}),
            ("auto", False),
        )
        self.assertEqual(
            image_settings.resolve_comfy_endpoint({"fleet_gateway_url": f"{_HTTP}127.0.0.1:18945"}, env={}),
            ("auto", False),
        )

        self.assertEqual(fleet_gpu_lease.select_image_capability({"image_refs": []}, {}, {}), "image.realistic_nsfw")
        self.assertEqual(fleet_gpu_lease.select_image_capability({"image_refs": ["input:abc"]}, {}, {}), "image.edit_nsfw")
        self.assertEqual(
            fleet_gpu_lease.select_image_capability({}, {"fleet_capability": "image.anime_nsfw"}, {}),
            "image.anime_nsfw",
        )
        self.assertEqual(fleet_gpu_lease.resolve_requested_node({"fleet_node": "gpu-primary"}, {}), "auto")
        self.assertEqual(
            fleet_gpu_lease.resolve_requested_node({"fleet_node": "gpu-primary", "fleet_pin_node": True}, {}),
            "gpu-primary",
        )

    def test_fail_closed_when_gateway_unreachable_on_shared_gpu(self) -> None:
        with mock.patch.object(fleet_gpu_lease, "_gateway_post", return_value=(0, {}, "connection refused")):
            self.assertIsNone(
                fleet_gpu_lease.acquire_image_capability(
                    "task-local",
                    comfy_url=f"{_HTTP}127.0.0.1:28189",
                    settings={},
                    env={},
                )
            )
            with self.assertRaises(RuntimeError):
                fleet_gpu_lease.acquire_image_capability("task-remote", comfy_url="auto", settings={}, env={})

    def test_fail_closed_on_409_busy_conflict(self) -> None:
        busy_payload = {
            "ok": False,
            "status": "busy",
            "error_code": "gpu_busy",
            "holder": "autocast-tts-job",
            "ttl_remaining_sec": 75,
        }
        with mock.patch.object(fleet_gpu_lease, "_gateway_post", return_value=(409, busy_payload, "busy")):
            with self.assertRaises(RuntimeError) as ctx:
                fleet_gpu_lease.acquire_image_capability("task-123", comfy_url="auto", settings={}, env={})
            self.assertIn("autocast-tts-job", str(ctx.exception))

    def test_http_gateway_route_acquire_heartbeat_release_contract(self) -> None:
        requests_log: list[tuple[str, dict]] = []

        class GatewayHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                requests_log.append((self.path, body))
                if self.path == "/v1/route":
                    resp = {
                        "ok": True,
                        "capability": body["capability"],
                        "gateway_proxy_prefix": f"/v1/cap/{body['capability']}",
                        "endpoints": [
                            {
                                "node_id": "gpu-secondary",
                                "logical_node_id": "gpu-secondary",
                                "tier": "lan",
                                "endpoint": f"{_HTTP}198.51.100.20:28189",
                            }
                        ],
                    }
                elif self.path == "/v1/leases/acquire":
                    resp = {
                        "ok": True,
                        "status": "acquired",
                        "tier": "lan",
                        "node_id": "gpu-secondary",
                        "logical_node_id": "gpu-secondary",
                        "endpoint": f"{_HTTP}198.51.100.20:28189",
                        "warm_hit": False,
                        "evicted_services": ["tts"],
                        "lease": {
                            "lease_id": "L-failover-2",
                            "generation": 4,
                            "nonce": "nonce-sec",
                            "owner_task": body["owner_task"],
                            "ttl_seconds": 300,
                        },
                    }
                elif self.path == "/v1/leases/heartbeat":
                    resp = {
                        "ok": True,
                        "action": "renew",
                        "yield_requested": False,
                        "lease": {
                            "lease_id": body["lease_id"],
                            "generation": body["generation"] + 1,
                            "nonce": "nonce-sec-2",
                            "expires_at": "2027-01-01T10:10:00Z",
                        },
                    }
                elif self.path == "/v1/leases/release":
                    resp = {"ok": True, "action": "release"}
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode("utf-8"))

        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
        except PermissionError:
            self.skipTest("loopback socket blocked in sandbox")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        gateway = f"{_HTTP}127.0.0.1:{server.server_port}"
        try:
            env = {"OPL_FLEET_GATEWAY_URL": gateway}
            resolved = fleet_gpu_lease.resolve_active_comfy_endpoint("auto", {}, env)
            self.assertEqual(resolved, f"{gateway}/v1/cap/image.realistic_nsfw")

            doc = fleet_gpu_lease.acquire_image_capability(
                "abcdef12-3456",
                request={"image_refs": []},
                comfy_url="auto",
                settings={"fleet_node": "gpu-primary"},
                env=env,
            )
            assert doc is not None
            self.assertEqual(doc["node_id"], "gpu-secondary")
            self.assertEqual(doc["endpoint"], f"{gateway}/v1/cap/image.realistic_nsfw")
            self.assertEqual(doc["lease_id"], "L-failover-2")
            self.assertEqual(doc["generation"], 4)
            self.assertEqual(doc["nonce"], "nonce-sec")

            hb = fleet_gpu_lease.heartbeat_gpu_lease(doc)
            self.assertTrue(hb["ok"])
            self.assertEqual(doc["generation"], 5)
            self.assertEqual(doc["nonce"], "nonce-sec-2")

            self.assertTrue(fleet_gpu_lease.release_gpu_lease(doc))

            acq_body = requests_log[1][1]
            self.assertEqual(acq_body["on_busy"], "wait")
            self.assertEqual(acq_body["wait_timeout_sec"], 90)
            self.assertEqual(acq_body["priority"], 850)
            self.assertEqual(acq_body["ttl_seconds"], 300)
            self.assertEqual(acq_body["owner_pid"], os.getpid())
            self.assertTrue(acq_body["allow_wake"])

            rel_body = requests_log[3][1]
            self.assertEqual(rel_body["generation"], 5)
            self.assertEqual(rel_body["nonce"], "nonce-sec-2")
        finally:
            server.shutdown()
            server.server_close()

    def test_wait_timeout_falls_back_to_local_pin_only_when_allowed_else_human_error(self) -> None:
        calls: list[tuple[str, dict, float]] = []

        def _fake_gateway_local_allowed(path, payload, *, gateway_url, timeout=15.0):
            calls.append((path, dict(payload), timeout))
            if payload.get("on_busy") == "wait":
                self.assertGreaterEqual(timeout, 105.0)
                return (
                    409,
                    {
                        "ok": False,
                        "status": "busy",
                        "error_code": "gpu_busy",
                        "holder": "autocast-tts-dual",
                        "ttl_remaining_sec": 28,
                        "local_fallback_allowed": True,
                    },
                    "busy",
                )
            return (
                200,
                {
                    "ok": True,
                    "tier": "local",
                    "node_id": "local-ctrl",
                    "logical_node_id": "local",
                    "endpoint": f"{_HTTP}127.0.0.1:28189",
                    "lease": {
                        "lease_id": "local-pin-1",
                        "node_id": "local-ctrl",
                        "generation": 1,
                        "nonce": "pin-nonce",
                        "owner_task": payload["owner_task"],
                        "port": 28189,
                    },
                },
                "",
            )

        with mock.patch.object(fleet_gpu_lease, "_gateway_post", side_effect=_fake_gateway_local_allowed):
            fb_doc = fleet_gpu_lease.acquire_image_capability(
                "task-mps-fb",
                comfy_url="auto",
                settings={"fleet_capability": "image.anime_nsfw"},
                env={},
            )
            assert fb_doc is not None
            self.assertEqual(fb_doc["tier"], "local")
            self.assertEqual(fb_doc["endpoint"], f"{_HTTP}127.0.0.1:18945/v1/cap/image.anime_nsfw")
            self.assertEqual(fb_doc["lease_id"], "local-pin-1")
            self.assertEqual(
                fleet_gpu_lease.lease_headers(fb_doc),
                {"X-Opl-Lease-Id": "local-pin-1", "X-Opl-Node": "local", "X-Opl-Local-Port": "28189"},
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][1]["on_busy"], "failover")

        with mock.patch.object(
            fleet_gpu_lease,
            "_gateway_post",
            return_value=(
                409,
                {
                    "ok": False,
                    "status": "busy",
                    "error_code": "gpu_busy",
                    "holder": "autocast-tts-pinned",
                    "ttl_remaining_sec": 42,
                    "local_fallback_allowed": False,
                },
                "busy",
            ),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                fleet_gpu_lease.acquire_image_capability("task-no-mps", comfy_url="auto", settings={}, env={})
            self.assertIn("autocast-tts-pinned", str(ctx.exception))
            self.assertIn("42s", str(ctx.exception))
            self.assertIn("90s", str(ctx.exception))

            with self.assertRaises(RuntimeError) as ctx_nowake:
                fleet_gpu_lease.acquire_image_capability("task-nowake", comfy_url="auto", settings={}, env={}, allow_wake=False)
            self.assertIn("45s", str(ctx_nowake.exception))

    def test_submit_and_refresh_stick_to_gateway_proxy_and_release_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_img = root / "results/agent-app/out.png"
            out_img.parent.mkdir(parents=True, exist_ok=True)

            def _chunk(tag: bytes, data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

            png_bytes = (
                b"\x89PNG\r\n\x1a\n"
                + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
                + _chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\xff"))
                + _chunk(b"IEND", b"")
            )
            out_img.write_bytes(png_bytes)

            ident = str(uuid.uuid4())
            gateway_ep = f"{_HTTP}127.0.0.1:18945/v1/cap/image.realistic_nsfw"
            lease_stub = {
                "capability": "image.realistic_nsfw",
                "tier": "lan",
                "node_id": "gpu-secondary",
                "endpoint": gateway_ep,
                "lease_id": "L-99",
                "generation": 2,
                "nonce": "abc",
                "owner_task": "opl-image-test",
                "ttl_seconds": 300,
                "acquired_at": 10**12,
                "last_renewed_at": 10**12,
            }
            api_calls: list[tuple[str, str, str | None, dict | None]] = []

            def _fake_api(method, route, **kwargs):
                api_calls.append((method, route, kwargs.get("base_url"), kwargs.get("lease_headers")))
                if route == "/queue":
                    return {"queue_running": [], "queue_pending": []}
                if route == "/prompt":
                    return {"prompt_id": ident}
                if route == "/history/" + ident:
                    return {
                        ident: {
                            "status": {"status_str": "success", "messages": []},
                            "outputs": {"8": {"images": [{"type": "output", "subfolder": "agent-app", "filename": "out.png"}]}},
                        }
                    }
                return {}

            with (
                mock.patch.object(image_tasks, "ROOT", root),
                mock.patch.object(image_tasks, "STATE", root / "runtime/agent-app"),
                mock.patch.object(image_tasks, "COMFY", "auto"),
                mock.patch.object(image_tasks, "IS_LOCAL", False),
                mock.patch.object(image_tasks, "SETTINGS", {"comfy_url": "auto"}),
                mock.patch.object(image_tasks.fleet_gpu_lease, "acquire_image_capability", return_value=dict(lease_stub)),
                mock.patch.object(image_tasks.fleet_gpu_lease, "release_gpu_lease", return_value=True) as rel_mock,
                mock.patch.object(image_tasks, "api", side_effect=_fake_api),
            ):
                submitted = image_tasks.submit({"task_id": ident, "prompt": "a crystal lantern"})
                self.assertEqual(submitted["status"], "queued")
                self.assertEqual(submitted["comfy_endpoint"], gateway_ep)

                updated = image_tasks.refresh(submitted)
                self.assertEqual(updated["status"], "completed")
                self.assertIn("released_at", updated["fleet_lease"])
                rel_mock.assert_called_once()

                for _m, _r, ep, hdrs in api_calls:
                    self.assertEqual(ep, gateway_ep)
                    self.assertEqual(hdrs, {"X-Opl-Lease-Id": "L-99", "X-Opl-Node": "gpu-secondary"})


if __name__ == "__main__":
    unittest.main()
