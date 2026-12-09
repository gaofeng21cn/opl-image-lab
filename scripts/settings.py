"""Locate installed code and per-user data under OPLPaths without a checkout-specific path."""
import json
import os
from pathlib import Path
import shutil
import sys

CODE_ROOT = Path(__file__).resolve().parents[1]
SLUG = "opl-image-lab"
LEGACY_MACOS_NAME = "OPL Image Lab"


def _adopt_legacy_dir(canonical: Path, legacy: Path) -> Path:
    if canonical.exists():
        return canonical
    if legacy.exists() and not legacy.is_symlink():
        try:
            canonical.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(legacy), str(canonical))
            try:
                legacy.symlink_to(canonical, target_is_directory=True)
            except OSError:
                pass
            return canonical
        except OSError:
            return legacy
    return canonical


def resolve_default_workspace(
    home: Path | None = None,
    env: dict[str, str] | None = None,
    platform: str | None = None,
) -> Path:
    resolved_home = (home or Path.home()).expanduser()
    resolved_env = os.environ if env is None else env
    resolved_platform = sys.platform if platform is None else platform

    explicit = resolved_env.get("OPL_IMAGE_WORKSPACE", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    data_home = resolved_env.get("OPL_DATA_HOME", "").strip()
    if data_home:
        return Path(data_home).expanduser() / SLUG
    opl_home = resolved_env.get("OPL_HOME", "").strip()
    if opl_home:
        return Path(opl_home).expanduser() / "data" / SLUG

    if resolved_platform == "darwin":
        app_support = resolved_home / "Library" / "Application Support"
        canonical = app_support / "OPL" / "data" / SLUG
        legacy = app_support / LEGACY_MACOS_NAME
        return _adopt_legacy_dir(canonical, legacy)

    xdg_raw = resolved_env.get("XDG_DATA_HOME", "").strip()
    xdg_base = Path(xdg_raw).expanduser() if xdg_raw else (resolved_home / ".local" / "share")
    canonical = xdg_base / "opl" / SLUG
    legacy = xdg_base / SLUG
    return _adopt_legacy_dir(canonical, legacy)


def default_workspace() -> Path:
    return resolve_default_workspace()


WORKSPACE = resolve_default_workspace().resolve()
SETTINGS_FILE = WORKSPACE / "settings.json"
SETTINGS = json.loads(SETTINGS_FILE.read_text()) if SETTINGS_FILE.exists() else {}
PROFILE = json.loads((CODE_ROOT / "model-profile.json").read_text())


def port(name, default):
    value = SETTINGS.get(name, default)
    if type(value) is not int or not 1024 <= value <= 65535:
        raise ValueError(f"Invalid local port: {name}")
    return value


COMFY_PORT = port("comfy_port", 28189)
REDIRECT_PORT = port("redirect_port", 7861)
if COMFY_PORT == REDIRECT_PORT:
    raise ValueError("ComfyUI and redirect ports must be different.")
COMFY_URL = f"http://127.0.0.1:{COMFY_PORT}"
PYTHON = Path(os.environ.get("OPL_IMAGE_PYTHON") or SETTINGS.get("python_executable") or WORKSPACE / ".venv/bin/python")
COMFY_SOURCE = Path(SETTINGS.get("comfy_source") or WORKSPACE / "upstream/ComfyUI").expanduser().resolve()
