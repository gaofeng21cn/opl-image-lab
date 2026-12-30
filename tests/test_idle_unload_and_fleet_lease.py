import importlib.util
import json
from pathlib import Path
import struct
import sys
import tempfile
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


class FleetGpuCapWrapperTests(unittest.TestCase):
    def test_loopback_vs_fleet_detection_and_capability_mapping(self) -> None:
        self.assertFalse(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}127.0.0.1:28189", {}, {}))
        self.assertFalse(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}localhost:28189", {}, {}))
        self.assertTrue(fleet_gpu_lease.is_fleet_managed_endpoint("auto", {}, {}))
        self.assertTrue(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}192.0.2.10:28189", {}, {}))
        self.assertTrue(fleet_gpu_lease.is_fleet_managed_endpoint(f"{_HTTP}127.0.0.1:28189", {"fleet_node": "gpu-primary"}, {}))

        self.assertEqual(fleet_gpu_lease.select_image_capability({"image_refs": []}, {}, {}), "image.realistic_nsfw")
        self.assertEqual(fleet_gpu_lease.select_image_capability({"image_refs": ["input:abc"]}, {}, {}), "image.edit_nsfw")
        self.assertEqual(
            fleet_gpu_lease.select_image_capability({}, {"fleet_capability": "image.anime_nsfw"}, {}),
            "image.anime_nsfw",
        )
        # Default node resolution uses 'auto' for 4090 -> 3090 failover unless explicitly pinned
        self.assertEqual(fleet_gpu_lease.resolve_requested_node({"fleet_node": "gpu-primary"}, {}), "auto")
        self.assertEqual(
            fleet_gpu_lease.resolve_requested_node({"fleet_node": "gpu-primary", "fleet_pin_node": True}, {}),
            "gpu-primary",
        )

    def test_fail_closed_when_cli_missing_on_shared_gpu(self) -> None:
        with mock.patch.object(fleet_gpu_lease, "_find_opl_fleet_bin", return_value=None):
            # Local loopback does not require opl-fleet
            self.assertIsNone(
                fleet_gpu_lease.acquire_image_capability("task-local", comfy_url=f"{_HTTP}127.0.0.1:28189", settings={}, env={})
            )
            # Shared Fleet GPU mode MUST fail closed instead of running unleased
            with self.assertRaises(RuntimeError):
                fleet_gpu_lease.acquire_image_capability("task-remote", comfy_url="auto", settings={}, env={})

    def test_fail_closed_on_409_busy_conflict(self) -> None:
        busy_payload = {
            "ok": False,
            "status": "busy",
            "code": 409,
            "holder": "autocast-tts-job",
            "ttl_remaining_sec": 75,
        }
        with mock.patch.object(fleet_gpu_lease, "_run_fleet_native", return_value=(2, busy_payload, "busy")):
            with self.assertRaises(RuntimeError) as ctx:
                fleet_gpu_lease.acquire_image_capability("task-123", comfy_url="auto", settings={}, env={})
            self.assertIn("autocast-tts-job", str(ctx.exception))

    def test_native_json_contract_no_deprecated_flags_and_failover_endpoint(self) -> None:
        captured_cmds: list[list[str]] = []

        def _fake_subprocess_run(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            if "acquire" in cmd:
                body = {
                    "ok": True,
                    "status": "acquired",
                    "tier": "lan",
                    "node_id": "gpu-secondary",
                    "logical_node_id": "ws-secondary",
                    "endpoint": f"{_HTTP}198.51.100.20:28189",
                    "warm_hit": False,
                    "evicted_services": ["tts"],
                    "lease": {
                        "lease_id": "L-failover-2",
                        "generation": 4,
                        "nonce": "nonce-sec",
                        "owner_task": "opl-image-abcdef12-345",
                    },
                }
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(body), stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")

        import subprocess

        with (
            mock.patch.object(fleet_gpu_lease, "_find_opl_fleet_bin", return_value="/usr/local/bin/opl-fleet-core"),
            mock.patch.object(fleet_gpu_lease.subprocess, "run", side_effect=_fake_subprocess_run),
        ):
            doc = fleet_gpu_lease.acquire_image_capability(
                "abcdef12-3456",
                request={"image_refs": []},
                comfy_url="auto",
                settings={"fleet_node": "gpu-primary"},
                env={},
            )
            assert doc is not None
            self.assertEqual(doc["node_id"], "gpu-secondary")
            self.assertEqual(doc["endpoint"], f"{_HTTP}198.51.100.20:28189")
            self.assertEqual(doc["lease_id"], "L-failover-2")
            self.assertTrue(fleet_gpu_lease.release_gpu_lease(doc))

            for cmd in captured_cmds:
                self.assertNotIn("--json", cmd, "deprecated --json flag must never be passed")
                self.assertNotIn("--allow-interactive", cmd, "deprecated --allow-interactive flag must never be passed")
            import os

            self.assertEqual(captured_cmds[0][1:3], ["cap", "acquire"])
            self.assertIn("--on-busy", captured_cmds[0])
            self.assertEqual(captured_cmds[0][captured_cmds[0].index("--on-busy") + 1], "wait")
            self.assertEqual(captured_cmds[0][captured_cmds[0].index("--wait-timeout") + 1], "90")
            self.assertIn("--owner-pid", captured_cmds[0])
            self.assertEqual(captured_cmds[0][captured_cmds[0].index("--owner-pid") + 1], str(os.getpid()))
            self.assertIn("--allow-wake", captured_cmds[0])
            self.assertEqual(captured_cmds[1][1:3], ["cap", "release"])

    def test_p4_3_wait_timeout_falls_back_to_local_mps_only_when_allowed_else_human_error(self) -> None:
        calls: list[list[str]] = []

        def _fake_fleet_local_allowed(args, *, timeout=15.0):
            calls.append(list(args))
            if "--on-busy" in args and args[args.index("--on-busy") + 1] == "wait":
                self.assertGreaterEqual(timeout, 60.0)
                return (
                    2,
                    {
                        "ok": False,
                        "status": "busy",
                        "code": 409,
                        "holder": "autocast-tts-dual",
                        "ttl_remaining_sec": 28,
                        "local_fallback_allowed": True,
                    },
                    "busy",
                )
            return (
                0,
                {
                    "ok": True,
                    "tier": "local",
                    "node_id": "local-mac",
                    "endpoint": f"{_HTTP}127.0.0.1:28189",
                    "lease": None,
                },
                "",
            )

        with mock.patch.object(fleet_gpu_lease, "_run_fleet_native", side_effect=_fake_fleet_local_allowed):
            fb_doc = fleet_gpu_lease.acquire_image_capability(
                "task-mps-fb",
                comfy_url="auto",
                settings={"fleet_capability": "image.anime_nsfw"},
                env={},
            )
            assert fb_doc is not None
            self.assertEqual(fb_doc["tier"], "local")
            self.assertEqual(fb_doc["endpoint"], f"{_HTTP}127.0.0.1:28189")
            self.assertEqual(len(calls), 2)

        with mock.patch.object(
            fleet_gpu_lease,
            "_run_fleet_native",
            return_value=(
                2,
                {
                    "ok": False,
                    "status": "busy",
                    "code": 409,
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

    def test_submit_and_refresh_stick_to_failover_endpoint_and_release_lease(self) -> None:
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
            failover_ep = f"{_HTTP}198.51.100.20:28189"
            lease_stub = {
                "capability": "image.realistic_nsfw",
                "tier": "lan",
                "node_id": "gpu-secondary",
                "endpoint": failover_ep,
                "lease_id": "L-99",
                "generation": 2,
                "nonce": "abc",
                "owner_task": "opl-image-test",
            }
            api_endpoints: list[tuple[str, str, str | None]] = []

            def _fake_api(method, route, **kwargs):
                api_endpoints.append((method, route, kwargs.get("base_url")))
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
                self.assertEqual(submitted["comfy_endpoint"], failover_ep)

                updated = image_tasks.refresh(submitted)
                self.assertEqual(updated["status"], "completed")
                self.assertIn("released_at", updated["fleet_lease"])
                rel_mock.assert_called_once()

                for _m, _r, ep in api_endpoints:
                    self.assertEqual(ep, failover_ep)


if __name__ == "__main__":
    unittest.main()
