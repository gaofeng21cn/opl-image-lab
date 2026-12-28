"""Optional OPL Fleet GPU lease & peer TTS cooperative unload helper (stdlib-only, fail-open)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_CAPACITY_CONFLICT_TOKENS = (
    "slot_capacity_exceeded",
    "active_lease",
    "exclusive_tag_conflict",
)


def _find_opl_fleet_bin() -> str | None:
    found = shutil.which("opl-fleet")
    if found:
        return found
    candidate = Path.home() / ".local/bin/opl-fleet"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _routes_path(env: dict[str, str]) -> Path:
    explicit = env.get("OPL_FLEET_ROUTES_PATH", "").strip() or env.get("OPL_FLEET_ROUTES", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".config/opl-flow/fleet/routes.json"


def resolve_fleet_node(
    comfy_url: str,
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    """Resolve the OPL Fleet node_id corresponding to `comfy_url` (None for loopback or unmapped hosts)."""
    resolved_env = os.environ if env is None else env
    cfg = settings or {}

    explicit = resolved_env.get("OPL_IMAGE_FLEET_NODE", "").strip()
    if not explicit:
        raw_cfg = cfg.get("fleet_node")
        if isinstance(raw_cfg, str):
            explicit = raw_cfg.strip()
    if explicit:
        return explicit

    parsed = urllib.parse.urlsplit(comfy_url or "")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in _LOOPBACK_HOSTS:
        return None

    rpath = _routes_path(resolved_env)
    if not rpath.is_file():
        return None
    try:
        doc = json.loads(rpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None

    routes = doc.get("routes") if isinstance(doc, dict) else None
    if not isinstance(routes, dict):
        return None
    for node_id, meta in routes.items():
        if not isinstance(meta, dict):
            continue
        for key in ("lan_host", "tailscale_host", "ssh", "lan_ssh"):
            val = meta.get(key)
            if isinstance(val, str) and val.strip().lower() == host:
                return str(node_id)
    return None


def _run_fleet_json(args: list[str], *, timeout: float = 12.0) -> tuple[int, dict[str, Any], str]:
    fleet_bin = _find_opl_fleet_bin()
    if not fleet_bin:
        return 127, {}, "opl_fleet_missing"
    cmd = [fleet_bin, *args, "--json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, {}, str(exc)

    payload: dict[str, Any] = {}
    out_txt = (proc.stdout or "").strip()
    if out_txt:
        try:
            parsed = json.loads(out_txt)
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            pass
    err_txt = (proc.stderr or "").strip() or out_txt[:400]
    return proc.returncode, payload, err_txt


def acquire_gpu_lease(
    node_id: str | None,
    task_id: str,
    *,
    ttl_seconds: int = 900,
    priority: int = 850,
    env: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Acquire a short shared-node GPU lease via `opl-fleet` (Fail-Closed on capacity conflict, Fail-Open if CLI absent)."""
    resolved_env = os.environ if env is None else env
    if resolved_env.get("OPL_IMAGE_FLEET_LEASE_DISABLE", "").strip() == "1":
        return None
    if not node_id or not _find_opl_fleet_bin():
        return None

    owner_task = f"opl-image-{str(task_id)[:12]}"
    rc, payload, err_txt = _run_fleet_json(
        [
            "lease",
            "acquire",
            node_id,
            "--owner-task",
            owner_task,
            "--workload-class",
            "foreground",
            "--priority",
            str(int(priority)),
            "--ttl-seconds",
            str(int(ttl_seconds)),
            "--slots",
            "1",
            "--shared-node",
            "--exclusive-tags",
            "gpu-exclusive",
            "--allow-drifted",
            "--allow-interactive",
        ],
        timeout=12.0,
    )
    lease_obj = payload.get("lease") if isinstance(payload, dict) else None
    if rc == 0 and isinstance(lease_obj, dict) and lease_obj.get("lease_id"):
        return {
            "node_id": node_id,
            "lease_id": str(lease_obj["lease_id"]),
            "generation": int(lease_obj.get("generation") or 1),
            "nonce": str(lease_obj.get("nonce") or ""),
            "owner_task": owner_task,
            "acquired_at": time.time(),
        }

    err_blob = f"{payload.get('error_code') if isinstance(payload, dict) else ''} {err_txt}".lower()
    if any(tok in err_blob for tok in _CAPACITY_CONFLICT_TOKENS):
        raise RuntimeError("远端 GPU 节点当前被其他高优任务租用中，请稍后再试。")

    print(f"[opl-image] fleet lease acquire skipped ({node_id}): {err_txt[:160]}", file=sys.stderr, flush=True)
    return None


def release_gpu_lease(lease_doc: dict[str, Any] | None) -> bool:
    """Idempotently release a previously acquired OPL Fleet GPU lease (Fail-Open)."""
    if not isinstance(lease_doc, dict):
        return False
    if lease_doc.get("released_at"):
        return True
    node_id = str(lease_doc.get("node_id") or "").strip()
    lease_id = str(lease_doc.get("lease_id") or "").strip()
    nonce = str(lease_doc.get("nonce") or "").strip()
    owner_task = str(lease_doc.get("owner_task") or "").strip()
    generation = lease_doc.get("generation")
    if not (node_id and lease_id and nonce and owner_task and generation is not None):
        return False
    if not _find_opl_fleet_bin():
        return False
    rc, _pay, err_txt = _run_fleet_json(
        [
            "lease",
            "release",
            node_id,
            "--lease-id",
            lease_id,
            "--generation",
            str(int(generation)),
            "--nonce",
            nonce,
            "--owner-task",
            owner_task,
        ],
        timeout=10.0,
    )
    if rc != 0:
        print(f"[opl-image] fleet lease release warn ({node_id}/{lease_id}): {err_txt[:160]}", file=sys.stderr, flush=True)
        return False
    return True


def request_peer_tts_unload(
    comfy_url: str,
    *,
    tts_port: int = 18940,
    wait_sec: float = 1.5,
) -> bool:
    """Politely ask an idle peer `opl-tts-daemon` on the same GPU host to unload CUDA weights (no force=1)."""
    parsed = urllib.parse.urlsplit(comfy_url or "")
    host = (parsed.hostname or "").strip()
    if not host or host.lower() in _LOOPBACK_HOSTS:
        return False

    base = f"http://{host}:{int(tts_port)}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{base}/healthz", timeout=1.5) as resp:
            if resp.status != 200:
                return False
            snap = json.loads(resp.read().decode("utf-8"))
        if not isinstance(snap, dict) or not snap.get("ok"):
            return False
        if int(snap.get("streams_busy") or 0) != 0:
            return False
        if int(snap.get("workers_loaded") or 0) <= 0:
            return False
        req = urllib.request.Request(f"{base}/unload", data=b"", method="POST")
        with opener.open(req, timeout=3.0) as uresp:
            if uresp.status != 200:
                return False
            uresp.read()
        if wait_sec > 0:
            time.sleep(wait_sec)
        return True
    except (OSError, ValueError, urllib.error.URLError):
        return False
