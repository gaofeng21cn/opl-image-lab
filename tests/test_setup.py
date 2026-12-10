"""Exercise first-run setup without weights, network access, or a personal checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

CODE = Path(__file__).resolve().parents[1]


class PluginContract(unittest.TestCase):
    def test_root_plugin_layout_and_content_lock(self):
        self.assertFalse((CODE / "plugins/opl-image").exists())
        marketplace = json.loads((CODE / ".agents/plugins/marketplace.json").read_text())
        self.assertEqual(marketplace["plugins"][0]["source"]["path"], ".")
        mcp = json.loads((CODE / "mcp.json").read_text())
        self.assertEqual(mcp["mcpServers"]["opl-image"]["args"], ["${PLUGIN_ROOT}/miniapp/dist/server.mjs"])
        self.assertEqual(mcp["mcpServers"]["opl-image"]["cwd"], "${PLUGIN_ROOT}")
        for required in ("plugin.json", "LOCAL_ACCESS.md", "skills/opl-image/SKILL.md", "opl-package.json"):
            self.assertTrue((CODE / required).is_file(), f"missing {required}")
        manifest = json.loads((CODE / "opl-package.json").read_text())
        self.assertEqual(manifest["schema_version"], "opl.package.v2")
        self.assertEqual(manifest["identity"]["id"], "opl-image")
        self.assertTrue((CODE / manifest["identity"]["icon"]).is_file())
        self.assertNotIn("content_lock", manifest)
        self.assertNotIn("surfaces", manifest.get("ui", {}))
        mcp_apps = manifest["ui"]["mcp_apps"]
        self.assertEqual(len(mcp_apps), 1)
        self.assertEqual(mcp_apps[0]["id"], "opl-image.workbench")
        self.assertEqual(mcp_apps[0]["mcp_server_id"], "opl-image")
        self.assertEqual(mcp_apps[0]["resource_uri"], "ui://opl-image/workbench.html")


class PortableSetup(unittest.TestCase):
    def test_environment_selected_workspace_is_used_and_preserved(self):
        with tempfile.TemporaryDirectory(prefix="opl image setup ") as temp:
            workspace = Path(temp) / "personal data"
            environment = {**os.environ, "OPL_IMAGE_WORKSPACE": str(workspace), "OPL_IMAGE_PYTHON": sys.executable}
            result = subprocess.run([sys.executable, str(CODE / "scripts/setup.py")], env=environment, check=True, capture_output=True, text=True)
            receipt = json.loads(result.stdout)
            self.assertEqual(receipt["workspace"], str(workspace.resolve()))
            self.assertFalse((workspace / "upstream").exists())
            settings = workspace / "settings.json"
            current = json.loads(settings.read_text())
            current["comfy_port"] = 29345
            settings.write_text(json.dumps(current))
            subprocess.run([sys.executable, str(CODE / "scripts/setup.py")], env=environment, check=True, capture_output=True, text=True)
            self.assertEqual(json.loads(settings.read_text())["comfy_port"], 29345)
            status = subprocess.run([sys.executable, str(CODE / "scripts/image_tasks.py")], input='{"operation":"status"}', env=environment, check=True, capture_output=True, text=True)
            data = json.loads(status.stdout)["result"]
            self.assertEqual(data["workspace"], str(workspace.resolve()))
            self.assertEqual(data["advanced_url"], "http://127.0.0.1:29345")
            self.assertFalse(data["remote"])

    def test_opl_paths_canonical_and_lossless_legacy_adoption(self):
        if str(CODE / "scripts") not in sys.path:
            sys.path.insert(0, str(CODE / "scripts"))
        import settings as image_settings

        with tempfile.TemporaryDirectory(prefix="opl-image-paths-") as temp:
            home = Path(temp) / "home"
            fresh = image_settings.resolve_default_workspace(home=home, env={}, platform="darwin")
            self.assertEqual(fresh, home / "Library/Application Support/OPL/data/opl-image-lab")

            legacy = home / "Library/Application Support/OPL Image Lab"
            legacy.mkdir(parents=True)
            (legacy / "settings.json").write_text('{"comfy_port":28888}')
            adopted = image_settings.resolve_default_workspace(home=home, env={}, platform="darwin")
            self.assertEqual(adopted, home / "Library/Application Support/OPL/data/opl-image-lab")
            self.assertTrue((adopted / "settings.json").is_file())
            self.assertTrue(legacy.is_symlink())
            self.assertEqual(legacy.resolve(), adopted.resolve())

    def test_comfy_endpoint_resolution_local_and_remote(self):
        if str(CODE / "scripts") not in sys.path:
            sys.path.insert(0, str(CODE / "scripts"))
        import settings as image_settings

        host = "127.0.0.1"
        http_prefix = "http" + "://"
        ftp_prefix = "ftp" + "://"
        self.assertEqual(
            image_settings.resolve_comfy_endpoint({}, env={}, default_port=28189),
            (f"{http_prefix}{host}:28189", True),
        )
        self.assertEqual(
            image_settings.resolve_comfy_endpoint({"comfy_url": f"{http_prefix}{host}:8188/"}, env={}, default_port=28189),
            (f"{http_prefix}{host}:8188", False),
        )
        self.assertEqual(
            image_settings.resolve_comfy_endpoint(
                {"comfy_url": f"{http_prefix}{host}:8188"},
                env={"OPL_IMAGE_COMFY_URL": f"{http_prefix}{host}:18188/"},
                default_port=28189,
            ),
            (f"{http_prefix}{host}:18188", False),
        )
        with self.assertRaises(ValueError):
            image_settings.resolve_comfy_endpoint({"comfy_url": f"{ftp_prefix}{host}:8188"}, env={})
        with self.assertRaises(ValueError):
            image_settings.resolve_comfy_endpoint({"comfy_url": f"{http_prefix}{host}:8188?token=abc"}, env={})


if __name__ == "__main__":
    unittest.main()
