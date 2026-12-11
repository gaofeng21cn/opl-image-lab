import copy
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
        (self.root / "workflows").mkdir()
        (self.root / "workflows/edit-api.json").write_bytes((SOURCE / "workflows/edit-api.json").read_bytes())
        self.pending, self.running, self.history, self.calls = [], [], {}, []
        self.remote_files = {}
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
                    test.calls.append(("/upload/image", {"bytes": len(raw_body)}))
                    result = {"name": "uploaded_remote.png", "subfolder": "agent-app", "type": "input"}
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

    def request(self):
        return {"task_id": str(uuid.uuid4()), "prompt": "一只黄色陶瓷杯", "width": 768, "height": 768}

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

    def test_output_readback_and_edit_reuse(self):
        if Image is None:
            self.skipTest("Pillow required for image fixture")
        request = self.request()
        self.execute("submit", **request)
        path = self.root / "results/agent-app/result.png"
        path.parent.mkdir(parents=True)
        Image.new("RGB", (768, 768), "yellow").save(path)
        self.history = {
            request["task_id"]: {
                "status": {"status_str": "success"},
                "outputs": {"8": {"images": [{"type": "output", "filename": "result.png", "subfolder": "agent-app"}]}},
            }
        }
        done = self.execute("get", task_id=request["task_id"])
        self.assertEqual(done["status"], "completed")
        next_request = self.request()
        next_request["image_ref"] = done["output"]["asset_ref"]
        self.execute("submit", **next_request)
        graph = self.calls[-1][1]["prompt"]
        self.assertTrue(graph["2"]["inputs"]["image"].startswith("agent-app/"))
        self.assertEqual(len(self.execute("list")["tasks"]), 2)
        self.assertTrue(self.execute("asset", asset_ref=done["output"]["asset_ref"])["data_uri"].startswith("data:image/jpeg"))

    def test_remote_comfy_node_uploads_input_fetches_output_and_guards_lifecycle(self):
        if Image is None:
            self.skipTest("Pillow required for image fixture")
        owner.IS_LOCAL = False
        status = self.execute("status")
        self.assertTrue(status["remote"])
        self.assertTrue(status["service"]["ready"])
        self.assertEqual(self.execute("control", action="start"), {"status": "ready", "remote": True})
        with self.assertRaises(ValueError):
            self.execute("control", action="stop")

        source_png = self.root / "source.png"
        Image.new("RGB", (512, 512), "teal").save(source_png)
        imported = self.execute("import", path=str(source_png))

        request = self.request()
        request["image_ref"] = imported["asset_ref"]
        self.execute("submit", **request)
        self.assertTrue(any(route == "/upload/image" for route, _ in self.calls))
        prompt_call = [payload for route, payload in self.calls if route == "/prompt"][-1]
        self.assertEqual(prompt_call["prompt"]["2"]["inputs"]["image"], "agent-app/uploaded_remote.png")

        buf = io.BytesIO()
        Image.new("RGB", (768, 768), "coral").save(buf, format="PNG")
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
        # 1. Task in unknown state (absent from queue and history) can be cancelled cleanly
        req_unknown = self.request()
        self.execute("submit", **req_unknown)
        self.pending.clear()
        self.assertEqual(self.execute("get", task_id=req_unknown["task_id"])["status"], "unknown")
        cancelled = self.execute("cancel", task_id=req_unknown["task_id"])
        self.assertEqual(cancelled["status"], "cancelled")

        # 2. Task in cancel_requested that exits queue_running without history converges to cancelled
        req_cancel = self.request()
        self.execute("submit", **req_cancel)
        self.running = list(self.pending)
        self.pending.clear()
        self.assertEqual(self.execute("cancel", task_id=req_cancel["task_id"])["status"], "cancel_requested")
        self.running.clear()
        self.assertEqual(self.execute("get", task_id=req_cancel["task_id"])["status"], "cancelled")

        # 3. History reporting success with missing output file converges to failed instead of crashing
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


if __name__ == "__main__":
    unittest.main()
