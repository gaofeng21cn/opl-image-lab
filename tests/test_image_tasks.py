import importlib.util
import io
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.parse
import uuid
import sys

try:
    from PIL import Image
except ModuleNotFoundError:
    Image = None

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE / "scripts"))
spec = importlib.util.spec_from_file_location("image_tasks", SOURCE / "scripts/image_tasks.py")
owner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(owner)


class OwnerContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        owner.ROOT = self.root
        owner.CODE_ROOT = SOURCE
        owner.STATE = self.root / "runtime/agent-app"
        owner.IS_LOCAL = True
        self.pending, self.running, self.history, self.calls = [], [], {}, []
        self.remote_files = {}
        self.upload_counter = 0
        test = self

        class API(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/queue":
                    data = {"queue_running": test.running, "queue_pending": test.pending}
                elif parsed.path.startswith("/history/"):
                    data = test.history
                elif parsed.path == "/view":
                    params = dict(urllib.parse.parse_qsl(parsed.query))
                    key = (params.get("subfolder", ""), params.get("filename", ""))
                    blob = test.remote_files.get(key)
                    if blob is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(blob)
                    return
                else:
                    data = {}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())

            def do_POST(self):
                raw_body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                content_type = self.headers.get("Content-Type", "")
                if self.path == "/upload/image" and content_type.startswith("multipart/form-data"):
                    test.upload_counter += 1
                    name = f"uploaded_remote_{test.upload_counter}.png"
                    test.calls.append(("/upload/image", {"bytes": len(raw_body), "name": name}))
                    result = {"name": name, "subfolder": "agent-app", "type": "input"}
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(json.dumps(result).encode())
                    return
                data = json.loads(raw_body) if raw_body else {}
                test.calls.append((self.path, data))
                if self.path == "/prompt":
                    test.pending.append([0, data["prompt_id"], data["prompt"], {}, []])
                    result = {"prompt_id": data["prompt_id"]}
                else:
                    result = {}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(result).encode())

        self.server = None
        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), API)
        except PermissionError:
            self.temp.cleanup()
            self.skipTest("loopback socket blocked in sandbox")
        owner.COMFY = "http://127.0.0.1:" + str(self.server.server_port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        owner.IS_LOCAL = True
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        self.temp.cleanup()

    def execute(self, operation, **data):
        return owner.execute({"operation": operation, **data})

    def request(self, **overrides):
        base = {"task_id": str(uuid.uuid4()), "prompt": "一只黄色陶瓷杯", "width": 1024, "height": 1024}
        base.update(overrides)
        return base

    def test_status_exposes_dual_profiles(self):
        status = self.execute("status")
        self.assertEqual(status["default_profile"], "qwen21_turbo")
        self.assertIn("qwen21_turbo", status["profiles"])
        self.assertIn("qwen2512_apache", status["profiles"])
        self.assertTrue(status["profiles"]["qwen21_turbo"]["supports_transparent"])
        self.assertFalse(status["profiles"]["qwen2512_apache"]["supports_transparent"])

    def test_same_identity_does_not_generate_twice_and_changed_input_rejected(self):
        request = self.request()
        self.execute("submit", **request)
        self.execute("submit", **request)
        self.assertEqual(len([x for x in self.calls if x[0] == "/prompt"]), 1)
        with self.assertRaises(ValueError):
            self.execute("submit", **{**request, "prompt": "另一只杯子"})

    def test_unknown_result_is_reconciled_without_resubmission(self):
        request = self.request()
        self.execute("submit", **request)
        self.pending.clear()
        self.assertEqual(self.execute("submit", **request)["status"], "unknown")
        self.assertEqual(len(self.calls), 1)

    def test_running_cancel_targets_one_prompt_and_busy_release_is_rejected(self):
        request = self.request()
        self.execute("submit", **request)
        self.running = self.pending
        self.pending = []
        self.running.append([1, str(uuid.uuid4()), {}, {}, []])
        with self.assertRaises(ValueError):
            self.execute("control", action="release")
        self.execute("cancel", task_id=request["task_id"])
        self.assertEqual(self.calls[-1], ("/interrupt", {"prompt_id": request["task_id"]}))
        self.assertFalse(any(route == "/free" for route, _ in self.calls))

    def test_queue_cancel_deletes_only_selected_task(self):
        request = self.request()
        self.execute("submit", **request)
        self.execute("cancel", task_id=request["task_id"])
        self.assertEqual(self.calls[-1], ("/queue", {"delete": [request["task_id"]]}))

    def test_qwen21_turbo_2k_transparent_and_custom_steps_shift(self):
        req = self.request(width=2048, height=1152, transparent=True, steps=12, cfg=1.5, shift=2.2)
        self.execute("submit", **req)
        graph = self.calls[-1][1]["prompt"]
        self.assertEqual(graph["1"]["inputs"]["unet_name"], "qwen_image_2.1_turbo_int8_convrot.safetensors")
        self.assertEqual(graph["3"]["class_type"], "TextEncodeQwenImage21")
        self.assertIn("transparent", graph["3"]["inputs"]["prompt"].lower())
        self.assertEqual(graph["5"]["inputs"]["width"], 2048)
        self.assertEqual(graph["5"]["inputs"]["height"], 1152)
        self.assertEqual(graph["16"]["class_type"], "BasicScheduler")
        self.assertEqual(graph["16"]["inputs"]["steps"], 12)
        self.assertEqual(graph["18"]["class_type"], "ModelSamplingAuraFlow")
        self.assertEqual(graph["18"]["inputs"]["shift"], 2.2)
        self.assertEqual(graph["14"]["inputs"]["model"], ["18", 0])
        self.assertEqual(graph["14"]["inputs"]["cfg"], 1.5)

        zh_req = self.request(prompt="小绵羊图标，透明背景。", transparent=True)
        self.execute("submit", **zh_req)
        zh_graph = self.calls[-1][1]["prompt"]
        self.assertIn("transparent alpha channel", zh_graph["3"]["inputs"]["prompt"].lower())

    def test_qwen2512_apache_routes_t2i_and_edit_and_rejects_transparent(self):
        if Image is None:
            self.skipTest("Pillow required for image fixture")
        with self.assertRaises(ValueError):
            self.execute("submit", **self.request(profile="qwen2512_apache", transparent=True))

        # No ref -> Qwen-Image-2512 T2I
        t2i = self.request(profile="qwen2512_apache", prompt="阳光下的红砖图书馆")
        self.execute("submit", **t2i)
        g_t2i = self.calls[-1][1]["prompt"]
        self.assertEqual(g_t2i["1"]["inputs"]["unet_name"], "qwen_image_2512_fp8_e4m3fn.safetensors")
        self.assertEqual(g_t2i["10"]["inputs"]["lora_name"], "Qwen-Image-2512-Lightning-8steps-V1.0-bf16.safetensors")
        self.assertEqual(g_t2i["3"]["class_type"], "CLIPTextEncode")

        # With ref -> Qwen-Image-Edit-2511
        src = self.root / "src.png"
        Image.new("RGB", (512, 512), "teal").save(src)
        ref = self.execute("import", path=str(src))["asset_ref"]
        edit = self.request(profile="qwen2512_apache", prompt="改成黄昏氛围", image_refs=[ref])
        self.execute("submit", **edit)
        g_edit = self.calls[-1][1]["prompt"]
        self.assertEqual(g_edit["1"]["inputs"]["unet_name"], "qwen_image_edit_2511_fp8mixed.safetensors")
        self.assertEqual(g_edit["10"]["inputs"]["lora_name"], "Qwen-Image-Edit-2511-Lightning-8steps-V1.0-bf16.safetensors")
        self.assertEqual(g_edit["3"]["class_type"], "TextEncodeQwenImageEditPlus")
        self.assertEqual(g_edit["3"]["inputs"]["image1"], ["21", 0])
        self.assertEqual(g_edit["4"]["inputs"]["image1"], ["21", 0])

    def test_output_readback_alpha_preservation_and_edit_reuse(self):
        if Image is None:
            self.skipTest("Pillow required for image fixture")
        # Import RGBA image and verify alpha is preserved
        rgba_src = self.root / "rgba_src.png"
        img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
        img.paste((255, 100, 50, 255), (64, 64, 192, 192))
        img.save(rgba_src)
        imported = self.execute("import", path=str(rgba_src))
        with Image.open(imported["path"]) as loaded:
            self.assertEqual(loaded.mode, "RGBA")
            self.assertEqual(loaded.getchannel("A").getextrema(), (0, 255))
        preview = self.execute("asset", asset_ref=imported["asset_ref"])
        self.assertTrue(preview["data_uri"].startswith("data:image/png;base64,"))

        request = self.request()
        self.execute("submit", **request)
        path = self.root / "results/agent-app/result.png"
        path.parent.mkdir(parents=True)
        Image.new("RGB", (1024, 1024), "yellow").save(path)
        self.history = {
            request["task_id"]: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "filename": "result.png", "subfolder": "agent-app"}]}},
            }
        }
        done = self.execute("get", task_id=request["task_id"])
        self.assertEqual(done["status"], "completed")
        next_request = self.request(image_ref=done["output"]["asset_ref"])
        self.execute("submit", **next_request)
        graph = self.calls[-1][1]["prompt"]
        self.assertEqual(graph["3"]["inputs"]["images.image_1"], ["21", 0])
        self.assertEqual(graph["6"]["inputs"]["latent_image"], ["3", 2])
        self.assertTrue(graph["21"]["inputs"]["image"].startswith("agent-app/"))
        self.assertEqual(len(self.execute("list")["tasks"]), 2)
        self.assertTrue(self.execute("asset", asset_ref=done["output"]["asset_ref"])["data_uri"].startswith("data:image/jpeg"))

    def test_transparent_output_cleans_faint_alpha_noise_only_when_requested(self):
        if Image is None:
            self.skipTest("Pillow required for image fixture")
        # 1. transparent=True cleans alpha 1..5 to 0 and clears RGB, preserves soft edge (120) and opaque (255)
        req_t = self.request(transparent=True)
        self.execute("submit", **req_t)
        path_t = self.root / "results/agent-app/noisy_rgba.png"
        path_t.parent.mkdir(parents=True, exist_ok=True)
        img = Image.new("RGBA", (4, 1), (0, 0, 0, 0))
        img.putpixel((0, 0), (200, 100, 50, 3))    # faint background noise -> (0,0,0,0)
        img.putpixel((1, 0), (200, 100, 50, 5))    # boundary noise -> (0,0,0,0)
        img.putpixel((2, 0), (200, 100, 50, 120))  # soft edge -> preserved
        img.putpixel((3, 0), (200, 100, 50, 255))  # opaque subject -> preserved
        img.save(path_t)
        self.history = {
            req_t["task_id"]: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "filename": "noisy_rgba.png", "subfolder": "agent-app"}]}},
            }
        }
        done_t = self.execute("get", task_id=req_t["task_id"])
        self.assertEqual(done_t["status"], "completed")
        with Image.open(path_t) as cleaned:
            self.assertEqual(cleaned.getpixel((0, 0)), (0, 0, 0, 0))
            self.assertEqual(cleaned.getpixel((1, 0)), (0, 0, 0, 0))
            self.assertEqual(cleaned.getpixel((2, 0)), (200, 100, 50, 120))
            self.assertEqual(cleaned.getpixel((3, 0)), (200, 100, 50, 255))

        # 2. transparent=False leaves faint alpha pixels untouched
        req_o = self.request(transparent=False)
        self.execute("submit", **req_o)
        path_o = self.root / "results/agent-app/untouched_rgba.png"
        img.save(path_o)
        self.history = {
            req_o["task_id"]: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "filename": "untouched_rgba.png", "subfolder": "agent-app"}]}},
            }
        }
        done_o = self.execute("get", task_id=req_o["task_id"])
        self.assertEqual(done_o["status"], "completed")
        with Image.open(path_o) as raw:
            self.assertEqual(raw.getpixel((0, 0)), (200, 100, 50, 3))

    def test_remote_comfy_node_uploads_multiple_refs_and_fetches_output(self):
        if Image is None:
            self.skipTest("Pillow required for image fixture")
        owner.IS_LOCAL = False
        status = self.execute("status")
        self.assertTrue(status["remote"])
        self.assertTrue(status["service"]["ready"])
        self.assertEqual(self.execute("control", action="start"), {"status": "ready", "remote": True})
        with self.assertRaises(ValueError):
            self.execute("control", action="stop")

        refs = []
        for idx, color in enumerate(("teal", "orange")):
            p = self.root / f"source_{idx}.png"
            Image.new("RGB", (512, 512), color).save(p)
            refs.append(self.execute("import", path=str(p))["asset_ref"])

        request = self.request(image_refs=refs, prompt="把 <image2> 的主体放到 <image1> 里")
        self.execute("submit", **request)
        upload_calls = [c for c in self.calls if c[0] == "/upload/image"]
        self.assertEqual(len(upload_calls), 2)
        prompt_call = [payload for route, payload in self.calls if route == "/prompt"][-1]
        self.assertEqual(prompt_call["prompt"]["21"]["inputs"]["image"], "agent-app/uploaded_remote_1.png")
        self.assertEqual(prompt_call["prompt"]["22"]["inputs"]["image"], "agent-app/uploaded_remote_2.png")
        self.assertEqual(prompt_call["prompt"]["3"]["inputs"]["images.image_1"], ["21", 0])
        self.assertEqual(prompt_call["prompt"]["3"]["inputs"]["images.image_2"], ["22", 0])

        buf = io.BytesIO()
        Image.new("RGBA", (1024, 1024), (200, 80, 60, 128)).save(buf, format="PNG")
        self.remote_files[("agent-app", "remote_out.png")] = buf.getvalue()
        self.history = {
            request["task_id"]: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "filename": "remote_out.png", "subfolder": "agent-app"}]}},
            }
        }
        done = self.execute("get", task_id=request["task_id"])
        self.assertEqual(done["status"], "completed")
        self.assertTrue((self.root / "results/agent-app/remote_out.png").is_file())

    def test_unregistered_assets_and_network_private_targets_rejected(self):
        with self.assertRaises(ValueError):
            self.execute("asset", asset_ref="../../private.png")
        with self.assertRaises(ValueError):
            self.execute("import", url="file:///etc/passwd")
        with self.assertRaises(ValueError):
            self.execute("import", url="http://127.0.0.1/secret")
        with self.assertRaises(ValueError):
            self.execute("get", task_id=str(uuid.uuid4()))

    def test_unknown_and_missing_output_tasks_converge_to_terminal_states(self):
        req_unknown = self.request()
        self.execute("submit", **req_unknown)
        self.pending.clear()
        self.assertEqual(self.execute("get", task_id=req_unknown["task_id"])["status"], "unknown")
        cancelled = self.execute("cancel", task_id=req_unknown["task_id"])
        self.assertEqual(cancelled["status"], "cancelled")

        req_cancel = self.request()
        self.execute("submit", **req_cancel)
        self.running = list(self.pending)
        self.pending.clear()
        self.assertEqual(self.execute("cancel", task_id=req_cancel["task_id"])["status"], "cancel_requested")
        self.running.clear()
        self.assertEqual(self.execute("get", task_id=req_cancel["task_id"])["status"], "cancelled")

        req_missing = self.request()
        self.execute("submit", **req_missing)
        self.pending.clear()
        self.history = {
            req_missing["task_id"]: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "filename": "missing.png", "subfolder": "agent-app"}]}},
            }
        }
        failed = self.execute("get", task_id=req_missing["task_id"])
        self.assertEqual(failed["status"], "failed")


class FleetGatewayProxyTests(unittest.TestCase):
    @staticmethod
    def _minimal_png() -> bytes:
        import struct
        import zlib

        def _chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        return (
            b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + _chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\xff"))
            + _chunk(b"IEND", b"")
        )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.orig_root = owner.ROOT
        self.orig_state = owner.STATE
        self.orig_comfy = owner.COMFY
        self.orig_is_local = owner.IS_LOCAL
        self.orig_settings = owner.SETTINGS
        self.orig_comfy_url = owner.COMFY_URL
        self.heartbeat_mode = "ok"
        self.proxy_calls = []
        self.lease_calls = []
        self.history = {}
        self.remote_files = {}
        self.server = None

        test = self

        class GatewayProxy(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                hdrs = {
                    "X-Opl-Lease-Id": self.headers.get("X-Opl-Lease-Id"),
                    "X-Opl-Node": self.headers.get("X-Opl-Node"),
                }
                test.proxy_calls.append(("GET", parsed.path, hdrs))
                if parsed.path.endswith("/queue"):
                    data = {"queue_running": [], "queue_pending": []}
                elif "/history/" in parsed.path:
                    data = test.history
                elif parsed.path.endswith("/view"):
                    params = dict(urllib.parse.parse_qsl(parsed.query))
                    blob = test.remote_files.get((params.get("subfolder", ""), params.get("filename", "")))
                    if blob is None:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.end_headers()
                    self.wfile.write(blob)
                    return
                else:
                    data = {}
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode("utf-8"))

            def do_POST(self):
                parsed = urllib.parse.urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length else b""
                if parsed.path == "/v1/route":
                    body = json.loads(raw_body.decode("utf-8"))
                    test.lease_calls.append((parsed.path, body))
                    cap = body["capability"]
                    resp = {
                        "ok": True,
                        "capability": cap,
                        "gateway_proxy_prefix": f"/v1/cap/{cap}",
                        "endpoints": [{"node_id": "gpu-primary", "tier": "lan", "endpoint": "http://198.51.100.10:28189"}],
                    }
                    code = 200
                elif parsed.path == "/v1/leases/acquire":
                    body = json.loads(raw_body.decode("utf-8"))
                    test.lease_calls.append((parsed.path, body))
                    resp = {
                        "ok": True,
                        "tier": "lan",
                        "node_id": "gpu-primary",
                        "logical_node_id": "gpu-primary",
                        "endpoint": "http://198.51.100.10:28189",
                        "lease": {
                            "lease_id": "L-gw-1",
                            "generation": 1,
                            "nonce": "nonce-1",
                            "owner_task": body["owner_task"],
                            "ttl_seconds": 300,
                        },
                    }
                    code = 200
                elif parsed.path == "/v1/leases/heartbeat":
                    body = json.loads(raw_body.decode("utf-8"))
                    test.lease_calls.append((parsed.path, body))
                    if test.heartbeat_mode == "expired":
                        code = 409
                        resp = {"ok": False, "error_code": "lease_expired", "message": "lease expired"}
                    else:
                        code = 200
                        resp = {
                            "ok": True,
                            "action": "renew",
                            "lease": {
                                "lease_id": body["lease_id"],
                                "generation": body["generation"] + 1,
                                "nonce": f"nonce-{body['generation'] + 1}",
                                "expires_at": "2027-01-01T10:15:00Z",
                            },
                        }
                elif parsed.path == "/v1/leases/release":
                    body = json.loads(raw_body.decode("utf-8"))
                    test.lease_calls.append((parsed.path, body))
                    code = 200
                    resp = {"ok": True, "action": "release"}
                else:
                    hdrs = {
                        "X-Opl-Lease-Id": self.headers.get("X-Opl-Lease-Id"),
                        "X-Opl-Node": self.headers.get("X-Opl-Node"),
                    }
                    test.proxy_calls.append(("POST", parsed.path, hdrs))
                    if parsed.path.endswith("/upload/image"):
                        resp = {"name": "uploaded_gw.png", "subfolder": "agent-app", "type": "input"}
                        code = 200
                    elif parsed.path.endswith("/prompt"):
                        data = json.loads(raw_body.decode("utf-8"))
                        resp = {"prompt_id": data["prompt_id"]}
                        code = 200
                    else:
                        resp = {}
                        code = 200
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(resp).encode("utf-8"))

        try:
            self.server = ThreadingHTTPServer(("127.0.0.1", 0), GatewayProxy)
        except PermissionError:
            self.temp.cleanup()
            self.skipTest("loopback socket blocked in sandbox")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.gateway_url = f"http://127.0.0.1:{self.server.server_port}"

        owner.ROOT = self.root
        owner.STATE = self.root / "runtime/agent-app"
        owner.COMFY = "auto"
        owner.COMFY_URL = "auto"
        owner.IS_LOCAL = False
        owner.SETTINGS = {"comfy_url": "auto", "fleet_gateway_url": self.gateway_url}

    def tearDown(self):
        owner.ROOT = self.orig_root
        owner.STATE = self.orig_state
        owner.COMFY = self.orig_comfy
        owner.IS_LOCAL = self.orig_is_local
        owner.SETTINGS = self.orig_settings
        owner.COMFY_URL = self.orig_comfy_url
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        self.temp.cleanup()

    def test_gateway_proxy_headers_heartbeat_renewal_and_no_free_control(self):
        png = self._minimal_png()
        in_dir = self.root / "inputs/agent-app"
        in_dir.mkdir(parents=True, exist_ok=True)
        import hashlib
        digest = hashlib.sha256(png).hexdigest()
        (in_dir / f"{digest}.png").write_bytes(png)

        ident = str(uuid.uuid4())
        submitted = owner.execute({
            "operation": "submit",
            "task_id": ident,
            "prompt": "editorial ink lantern",
            "image_refs": [f"input:{digest}"],
        })
        self.assertEqual(submitted["status"], "queued")
        self.assertEqual(submitted["comfy_endpoint"], f"{self.gateway_url}/v1/cap/image.edit_nsfw")

        # Simulate elapsed time > ttl * 0.4 (120s) while still queued/running
        submitted["fleet_lease"]["last_renewed_at"] = 0.0
        owner.save(submitted)
        polled = owner.execute({"operation": "get", "task_id": ident})
        self.assertEqual(polled["fleet_lease"]["generation"], 2)
        self.assertEqual(polled["fleet_lease"]["nonce"], "nonce-2")
        persisted = owner.load(ident)
        self.assertEqual(persisted["fleet_lease"]["generation"], 2)
        self.assertEqual(persisted["fleet_lease"]["nonce"], "nonce-2")

        # Now complete via gateway /history and /view
        self.remote_files[("agent-app", "gw_out.png")] = png
        self.history = {
            ident: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "subfolder": "agent-app", "filename": "gw_out.png"}]}},
            }
        }
        done = owner.execute({"operation": "get", "task_id": ident})
        self.assertEqual(done["status"], "completed")
        self.assertTrue((self.root / "results/agent-app/gw_out.png").is_file())

        # Verify lease headers were propagated to all proxy calls and updated gen/nonce used on release
        for _method, path, hdrs in self.proxy_calls:
            self.assertTrue(path.startswith("/v1/cap/image.edit_nsfw/"))
            self.assertEqual(hdrs["X-Opl-Lease-Id"], "L-gw-1")
            self.assertEqual(hdrs["X-Opl-Node"], "gpu-primary")
        release_calls = [body for path, body in self.lease_calls if path == "/v1/leases/release"]
        self.assertEqual(len(release_calls), 1)
        self.assertEqual(release_calls[0]["generation"], 2)
        self.assertEqual(release_calls[0]["nonce"], "nonce-2")

        # control("release") must NOT send /free to gateway/node
        ctrl = owner.execute({"operation": "control", "action": "release"})
        self.assertEqual(ctrl["status"], "managed_by_fleet")
        self.assertFalse(any(path.endswith("/free") for _m, path, _h in self.proxy_calls))

    def test_refresh_continues_fetch_when_heartbeat_returns_409_lease_expired(self):
        png = self._minimal_png()
        ident = str(uuid.uuid4())
        submitted = owner.execute({
            "operation": "submit",
            "task_id": ident,
            "prompt": "paper boat on calm water",
        })
        self.assertEqual(submitted["status"], "queued")

        submitted["fleet_lease"]["last_renewed_at"] = 0.0
        owner.save(submitted)
        self.heartbeat_mode = "expired"
        self.remote_files[("agent-app", "expired_ok.png")] = png
        self.history = {
            ident: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "subfolder": "agent-app", "filename": "expired_ok.png"}]}},
            }
        }
        stderr_buf = io.StringIO()
        original_stderr = sys.stderr
        sys.stderr = stderr_buf
        try:
            done = owner.execute({"operation": "get", "task_id": ident})
        finally:
            sys.stderr = original_stderr
        self.assertEqual(done["status"], "completed")
        self.assertTrue((self.root / "results/agent-app/expired_ok.png").is_file())
        self.assertIn("lease_expired", stderr_buf.getvalue())


if __name__ == "__main__":
    unittest.main()
