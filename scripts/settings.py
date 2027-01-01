"""Locate installed code, per-user data under OPLPaths, and local or remote ComfyUI endpoints."""
import json
import os
from pathlib import Path
import shutil
import sys
import urllib.parse

CODE_ROOT = Path(__file__).resolve().parents[1]
SLUG = "opl-image-lab"
LEGACY_MACOS_NAME = "OPL Image Lab"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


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


def parse_port(settings: dict, name: str, default: int) -> int:
    value = settings.get(name, default)
    if type(value) is not int or not 1024 <= value <= 65535:
        raise ValueError(f"Invalid local port: {name}")
    return value


def resolve_comfy_endpoint(
    settings: dict,
    env: dict[str, str] | None = None,
    default_port: int = 28189,
) -> tuple[str, bool]:
    """Return `(comfy_base_url, is_local_managed)`.

    Precedence:
    1. `OPL_IMAGE_COMFY_URL` environment variable
    2. `comfy_url` in workspace `settings.json`
    3. Local managed loopback instance `http://127.0.0.1:<comfy_port>`
    """
    resolved_env = os.environ if env is None else env
    raw_override = resolved_env.get("OPL_IMAGE_COMFY_URL", "").strip()
    if not raw_override:
        cfg_url = settings.get("comfy_url")
        if cfg_url is not None:
            if not isinstance(cfg_url, str):
                raise ValueError("comfy_url must be a URL string.")
            raw_override = cfg_url.strip()

    if raw_override.lower() in {"auto", "fleet", "opl-fleet"}:
        return "auto", False
    if not raw_override:
        if (
            resolved_env.get("OPL_IMAGE_FLEET_CAPABILITY", "").strip()
            or resolved_env.get("OPL_IMAGE_FLEET_NODE", "").strip()
            or resolved_env.get("OPL_FLEET_GATEWAY_URL", "").strip()
            or settings.get("fleet_capability")
            or settings.get("fleet_node")
            or settings.get("fleet_gateway_url")
        ):
            return "auto", False
        return f"http://127.0.0.1:{default_port}", True

    parsed = urllib.parse.urlsplit(raw_override)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid ComfyUI URL: expected http or https endpoint with host.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("Invalid ComfyUI URL: credentials, query strings, and fragments are not allowed.")
    if parsed.port is not None and not (1 <= parsed.port <= 65535):
        raise ValueError("Invalid ComfyUI URL port.")

    clean_path = parsed.path.rstrip("/")
    normalized = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, clean_path, "", ""))
    # Any explicit comfy_url pointing to a non-loopback host (or explicitly marked remote) runs in remote node mode.
    is_local = (
        parsed.scheme == "http"
        and parsed.hostname.lower() in _LOOPBACK_HOSTS
        and not clean_path
        and (parsed.port or 80) == default_port
        and not settings.get("comfy_remote", False)
    )
    return normalized, is_local


WORKSPACE = resolve_default_workspace().resolve()
SETTINGS_FILE = WORKSPACE / "settings.json"
SETTINGS = json.loads(SETTINGS_FILE.read_text()) if SETTINGS_FILE.exists() else {}
PROFILE = json.loads((CODE_ROOT / "model-profile.json").read_text())


def port(name, default):
    return parse_port(SETTINGS, name, default)


COMFY_PORT = port("comfy_port", 28189)
REDIRECT_PORT = port("redirect_port", 7861)
if COMFY_PORT == REDIRECT_PORT:
    raise ValueError("ComfyUI and redirect ports must be different.")
COMFY_URL, COMFY_IS_LOCAL = resolve_comfy_endpoint(SETTINGS, default_port=COMFY_PORT)
PYTHON = Path(os.environ.get("OPL_IMAGE_PYTHON") or SETTINGS.get("python_executable") or WORKSPACE / ".venv/bin/python")
COMFY_SOURCE = Path(SETTINGS.get("comfy_source") or WORKSPACE / "upstream/ComfyUI").expanduser().resolve()
