"""Thin OPL Fleet GPU capability adapter (`opl-fleet cap acquire/release image.*`).

Eliminates private route parsing, peer TTS unload glue, and deprecated `--json` /
`--allow-interactive` flags in favor of the v2 SSOT (`opl-fleet cap`) contract:
- Native JSON output from `opl-fleet-core` / `opl-fleet`
- Automatic 4090 -> 3090 failover (`--on-busy failover`) and warm-model affinity
- Strict fail-closed on shared CUDA nodes (never bare-runs a shared GPU without a lease)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import urllib.parse
from typing import Any

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_FLEET_AUTO_TOKENS = {"auto", "fleet", "opl-fleet"}


def _find_opl_fleet_bin() -> str | None:
    for name in ("opl-fleet-core", "opl-fleet"):
        found = shutil.which(name)
        if found:
            return found
        candidate = Path.home() / ".local/bin" / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def is_fleet_managed_endpoint(
    comfy_url: str,
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Return True when inference targets OPL Fleet shared CUDA nodes rather than local loopback."""
    resolved_env = os.environ if env is None else env
    cfg = settings or {}
    if resolved_env.get("OPL_IMAGE_FLEET_LEASE_DISABLE", "").strip() == "1":
        return False
    raw_url = (
        resolved_env.get("OPL_IMAGE_COMFY_URL", "").strip()
        or str(cfg.get("comfy_url") or "").strip()
        or (comfy_url or "").strip()
    )
    if raw_url.lower() in _FLEET_AUTO_TOKENS:
        return True
    if resolved_env.get("OPL_IMAGE_FLEET_CAPABILITY", "").strip() or cfg.get("fleet_capability"):
        return True
    if resolved_env.get("OPL_IMAGE_FLEET_NODE", "").strip() or cfg.get("fleet_node"):
        return True
    parsed = urllib.parse.urlsplit(raw_url)
    host = (parsed.hostname or "").strip().lower()
    return bool(host and host not in _LOOPBACK_HOSTS)


def select_image_capability(
    request: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Map an OPL Image Lab request to a logical `image.*` Fleet capability."""
    resolved_env = os.environ if env is None else env
    cfg = settings or {}
    explicit = (
        resolved_env.get("OPL_IMAGE_FLEET_CAPABILITY", "").strip()
        or str(cfg.get("fleet_capability") or "").strip()
    )
    if explicit:
        return explicit
    req = request or {}
    if req.get("image_refs") or req.get("image_ref"):
        return "image.edit_nsfw"
    return "image.realistic_nsfw"


def resolve_requested_node(
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Return `'auto'` for dynamic 4090 -> 3090 failover unless pinning is explicitly requested."""
    resolved_env = os.environ if env is None else env
    cfg = settings or {}
    env_node = resolved_env.get("OPL_IMAGE_FLEET_NODE", "").strip()
    if env_node:
        return env_node
    if cfg.get("fleet_pin_node") is True and isinstance(cfg.get("fleet_node"), str) and cfg["fleet_node"].strip():
        return cfg["fleet_node"].strip()
    return "auto"


def _run_fleet_native(args: list[str], *, timeout: float = 15.0) -> tuple[int, dict[str, Any], str]:
    for token in args:
        flag = token.split("=", 1)[0]
        if flag in {"--json", "--allow-interactive"}:
            raise ValueError(f"Deprecated opl-fleet option is forbidden: {flag}")
    fleet_bin = _find_opl_fleet_bin()
    if not fleet_bin:
        return 127, {}, "opl_fleet_missing"
    cmd = [fleet_bin, *args]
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


def resolve_active_comfy_endpoint(
    fallback_url: str,
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    """Resolve the best currently online ComfyUI endpoint from `opl-fleet cap resolve` without holding a lease."""
    if not is_fleet_managed_endpoint(fallback_url, settings, env):
        return fallback_url
    cap = select_image_capability(None, settings, env)
    node = resolve_requested_node(settings, env)
    rc, payload, _ = _run_fleet_native(["cap", "resolve", cap, "--node", node], timeout=5.0)
    ep = payload.get("endpoint") if isinstance(payload, dict) else None
    if rc == 0 and isinstance(ep, str) and ep.strip():
        return ep.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(fallback_url or "")
    if parsed.scheme in ("http", "https") and parsed.hostname and parsed.hostname.lower() not in _LOOPBACK_HOSTS:
        return fallback_url.rstrip("/")
    return None


def _parse_acquired_lease_payload(
    payload: dict[str, Any],
    *,
    cap: str,
    owner_task: str,
) -> dict[str, Any]:
    endpoint = str(payload.get("endpoint") or "").strip().rstrip("/")
    if not endpoint:
        raise RuntimeError("opl-fleet cap acquire 未返回有效 ComfyUI 端点。")
    tier = str(payload.get("tier") or "lan")
    lease_obj = payload.get("lease") if isinstance(payload.get("lease"), dict) else None
    if tier != "local" and (not isinstance(lease_obj, dict) or not lease_obj.get("lease_id")):
        raise RuntimeError("opl-fleet cap acquire 未返回有效 GPU 租约，拒绝裸跑共享节点。")
    return {
        "capability": cap,
        "tier": tier,
        "node_id": str(payload.get("node_id") or (lease_obj or {}).get("node_id") or ""),
        "logical_node_id": str(payload.get("logical_node_id") or ""),
        "endpoint": endpoint,
        "warm_hit": bool(payload.get("warm_hit", False)),
        "evicted_services": list(payload.get("evicted_services") or []),
        "lease_id": str(lease_obj["lease_id"]) if isinstance(lease_obj, dict) and lease_obj.get("lease_id") else "",
        "generation": int(lease_obj.get("generation") or 1) if isinstance(lease_obj, dict) else 0,
        "nonce": str(lease_obj.get("nonce") or "") if isinstance(lease_obj, dict) else "",
        "owner_task": str((lease_obj or {}).get("owner_task") or owner_task),
        "acquired_at": time.time(),
    }


def acquire_image_capability(
    task_id: str,
    *,
    request: dict[str, Any] | None = None,
    comfy_url: str = "",
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    ttl_seconds: int = 300,
    priority: int = 850,
    on_busy: str = "wait",
    wait_timeout_sec: int | None = None,
    allow_wake: bool | None = None,
) -> dict[str, Any] | None:
    """Acquire an `image.*` capability lease & dynamic ComfyUI endpoint via `opl-fleet cap acquire`.

    SSOT v2.3 (`P5-4`): Defaults to `on_busy="wait"` (`--wait-timeout 90 --allow-wake` when wake is active,
    `45s` when wake is disabled; clamped up to `180s`) and passes `--owner-pid <os.getpid()>` for crash-safe
    same-host dead-PID reaping.
    """
    if not is_fleet_managed_endpoint(comfy_url, settings, env):
        return None

    cfg = settings or {}
    resolved_env = os.environ if env is None else env
    cap = select_image_capability(request, settings, env)
    target_node = resolve_requested_node(settings, env)
    owner_task = f"opl-image-{str(task_id)[:12]}"

    eff_on_busy = (
        resolved_env.get("OPL_IMAGE_FLEET_ON_BUSY", "").strip()
        or str(cfg.get("on_busy") or on_busy or "wait").strip()
    )
    if eff_on_busy not in {"wait", "failover", "reject"}:
        eff_on_busy = "wait"

    if allow_wake is not None:
        eff_wake = bool(allow_wake)
    elif resolved_env.get("OPL_IMAGE_ALLOW_WAKE", "").strip() in {"0", "false", "no"}:
        eff_wake = False
    elif cfg.get("allow_wake") is False:
        eff_wake = False
    else:
        eff_wake = True

    default_wait = 90 if eff_wake else 45
    raw_wait = resolved_env.get("OPL_IMAGE_WAIT_TIMEOUT_SEC", "").strip() or cfg.get("wait_timeout_sec")
    chosen_wait = raw_wait if (raw_wait is not None and str(raw_wait).strip()) else (
        wait_timeout_sec if wait_timeout_sec is not None else default_wait
    )
    eff_wait = max(1, min(180, int(chosen_wait)))

    cmd = [
        "cap",
        "acquire",
        cap,
        "--node",
        target_node,
        "--on-busy",
        eff_on_busy,
        "--priority",
        str(int(priority)),
        "--ttl",
        str(int(ttl_seconds)),
        "--owner-task",
        owner_task,
        "--owner-pid",
        str(os.getpid()),
        "--include-on-demand",
    ]
    if eff_on_busy == "wait":
        cmd.extend(["--wait-timeout", str(eff_wait)])
    if eff_wake:
        cmd.append("--allow-wake")

    if eff_on_busy == "wait":
        call_timeout = float(max(eff_wait + 20, 110 if eff_wake else 65))
    elif eff_wake:
        call_timeout = 110.0
    else:
        call_timeout = 15.0

    rc, payload, err_txt = _run_fleet_native(cmd, timeout=call_timeout)
    if rc == 127:
        raise RuntimeError("未找到 opl-fleet 仲裁器，已按安全红线拒绝无租约直连共享 GPU 节点。")

    if rc == 0 and isinstance(payload, dict) and payload.get("ok") is True:
        return _parse_acquired_lease_payload(payload, cap=cap, owner_task=owner_task)

    # If bounded wait timed out and the capability manifest explicitly allows Tier 0 local Mac MPS fallback,
    # probe Tier 0 once via `--on-busy failover` before surfacing a fail-closed busy message.
    if eff_on_busy == "wait" and isinstance(payload, dict) and payload.get("local_fallback_allowed") is True:
        fb_cmd = [
            "cap",
            "acquire",
            cap,
            "--node",
            target_node,
            "--on-busy",
            "failover",
            "--priority",
            str(int(priority)),
            "--ttl",
            str(int(ttl_seconds)),
            "--owner-task",
            owner_task,
            "--owner-pid",
            str(os.getpid()),
            "--include-on-demand",
        ]
        fb_rc, fb_pay, _ = _run_fleet_native(fb_cmd, timeout=6.0)
        if fb_rc == 0 and isinstance(fb_pay, dict) and fb_pay.get("ok") is True:
            return _parse_acquired_lease_payload(fb_pay, cap=cap, owner_task=owner_task)

    status = str(payload.get("status") or "") if isinstance(payload, dict) else ""
    holder = str(payload.get("holder") or "") if isinstance(payload, dict) else ""
    ttl_rem = payload.get("ttl_remaining_sec") if isinstance(payload, dict) else None
    if status == "busy" or (isinstance(payload, dict) and payload.get("code") == 409):
        detail = f"（占用者：{holder}，预计剩余 {ttl_rem}s）" if holder else ""
        wait_note = f"在等待 {eff_wait}s 自动避让后仍正忙" if eff_on_busy == "wait" else "当前正忙且无法容灾切换"
        raise RuntimeError(f"共享 GPU 池{wait_note}{detail}，请稍后再试。")
    raise RuntimeError(f"无法获取 Fleet GPU 算力租约（{cap}）：{(payload.get('message') if isinstance(payload, dict) else None) or err_txt or 'unavailable'}")


def release_gpu_lease(lease_doc: dict[str, Any] | None, *, unload_self: bool = False) -> bool:
    """Idempotently release an `opl-fleet cap` lease (sticky warm by default; L1 `180s` TTL handles idle unload)."""
    if not isinstance(lease_doc, dict):
        return False
    if lease_doc.get("released_at"):
        return True
    if lease_doc.get("tier") == "local" and not lease_doc.get("lease_id"):
        return True
    node_id = str(lease_doc.get("node_id") or "").strip()
    lease_id = str(lease_doc.get("lease_id") or "").strip()
    nonce = str(lease_doc.get("nonce") or "").strip()
    owner_task = str(lease_doc.get("owner_task") or "").strip()
    generation = lease_doc.get("generation")
    if not (node_id and lease_id and nonce and owner_task and generation):
        return False
    cmd = [
        "cap",
        "release",
        "--node",
        node_id,
        "--lease-id",
        lease_id,
        "--generation",
        str(int(generation)),
        "--nonce",
        nonce,
        "--owner-task",
        owner_task,
    ]
    if unload_self:
        cmd.append("--unload-self")
    rc, _, err_txt = _run_fleet_native(cmd, timeout=10.0)
    if rc != 0:
        print(f"[opl-image] fleet cap release warn ({node_id}/{lease_id}): {err_txt[:160]}", file=sys.stderr, flush=True)
        return False
    return True
