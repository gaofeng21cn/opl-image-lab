"""Thin OPL Fleet GPU capability adapter via the unified `:18945` HTTP gateway.

Routes all capability resolution, lease acquisition/heartbeat/release, and
ComfyUI media/inference requests through `OPL_FLEET_GATEWAY_URL` (default
`http://127.0.0.1:18945`) using Python stdlib `urllib.request`:
- Zero direct workstation IP routing or CLI subprocess calls
- Automatic primary -> secondary CUDA failover and optional Tier 0 local pin
- Strict fail-closed on shared CUDA nodes (never bare-runs a shared GPU without a lease)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11 fallback
    tomllib = None  # type: ignore[assignment]

DEFAULT_GATEWAY_URL = "http://127.0.0.1:18945"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
_FLEET_AUTO_TOKENS = {"auto", "fleet", "opl-fleet"}


def _read_node_toml_gateway_url() -> str:
    node_toml = Path.home() / ".config/opl/node.toml"
    if not node_toml.is_file():
        return ""
    try:
        raw = node_toml.read_text(encoding="utf-8")
        if tomllib is not None:
            parsed = tomllib.loads(raw)
            val = parsed.get("fleet_gateway_url") if isinstance(parsed, dict) else None
            if isinstance(val, str) and val.strip():
                return val.strip()
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("fleet_gateway_url") and "=" in stripped:
                rhs = stripped.split("=", 1)[1].strip().strip('"').strip("'")
                if rhs:
                    return rhs
    except (OSError, ValueError):
        return ""
    return ""


def resolve_gateway_url(
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    *,
    gateway_url: str | None = None,
) -> str:
    """Resolve the unified `:18945` OPL Fleet gateway base URL."""
    if gateway_url and str(gateway_url).strip():
        return str(gateway_url).strip().rstrip("/")
    resolved_env = os.environ if env is None else env
    cfg = settings or {}
    raw = (
        resolved_env.get("OPL_FLEET_GATEWAY_URL", "").strip()
        or str(cfg.get("fleet_gateway_url") or "").strip()
    )
    if not raw and env is None and not cfg:
        raw = _read_node_toml_gateway_url()
    return raw.rstrip("/") if raw else DEFAULT_GATEWAY_URL


def is_gateway_proxy_url(
    url: str | None,
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Return True when `url` targets an OPL Fleet `:18945` `/v1/cap/*` proxy endpoint."""
    raw = (url or "").strip()
    if not raw:
        return False
    parsed = urllib.parse.urlsplit(raw)
    if "/v1/cap/" in parsed.path:
        return True
    gw = urllib.parse.urlsplit(resolve_gateway_url(settings, env))
    return bool(parsed.scheme == gw.scheme and parsed.netloc and parsed.netloc == gw.netloc)


def is_fleet_managed_endpoint(
    comfy_url: str,
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    """Return True when inference targets OPL Fleet `:18945` gateway rather than local loopback."""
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
    if resolved_env.get("OPL_FLEET_GATEWAY_URL", "").strip() or cfg.get("fleet_gateway_url"):
        return True
    if resolved_env.get("OPL_IMAGE_FLEET_CAPABILITY", "").strip() or cfg.get("fleet_capability"):
        return True
    if resolved_env.get("OPL_IMAGE_FLEET_NODE", "").strip() or cfg.get("fleet_node"):
        return True
    parsed = urllib.parse.urlsplit(raw_url)
    if "/v1/cap/" in parsed.path:
        return True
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
    """Return `'auto'` for dynamic CUDA failover unless pinning is explicitly requested."""
    resolved_env = os.environ if env is None else env
    cfg = settings or {}
    env_node = resolved_env.get("OPL_IMAGE_FLEET_NODE", "").strip()
    if env_node:
        return env_node
    if cfg.get("fleet_pin_node") is True and isinstance(cfg.get("fleet_node"), str) and cfg["fleet_node"].strip():
        return cfg["fleet_node"].strip()
    return "auto"


def _gateway_post(
    path: str,
    payload: dict[str, Any],
    *,
    gateway_url: str,
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any], str]:
    url = f"{gateway_url.rstrip('/')}{path}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return int(getattr(resp, "status", 200)), (parsed if isinstance(parsed, dict) else {}), ""
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace").strip()
        except OSError:
            pass
        parsed: dict[str, Any] = {}
        if raw:
            try:
                cand = json.loads(raw)
                if isinstance(cand, dict):
                    parsed = cand
            except ValueError:
                pass
        err_msg = str(parsed.get("message") or raw[:400] or exc.reason or f"HTTP {exc.code}")
        return int(exc.code), parsed, err_msg
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        return 0, {}, str(exc)


def resolve_active_comfy_endpoint(
    fallback_url: str,
    settings: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    """Resolve the gateway capability proxy endpoint via `POST /v1/route` without holding a lease."""
    if not is_fleet_managed_endpoint(fallback_url, settings, env):
        return fallback_url
    gateway = resolve_gateway_url(settings, env)
    cap = select_image_capability(None, settings, env)
    node = resolve_requested_node(settings, env)
    status_code, payload, _ = _gateway_post(
        "/v1/route",
        {"capability": cap, "node": node, "track": "realtime", "priority": 850},
        gateway_url=gateway,
        timeout=5.0,
    )
    if status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
        endpoints = payload.get("endpoints")
        if isinstance(endpoints, list) and endpoints:
            return f"{gateway}/v1/cap/{cap}"
    return None


def lease_headers(lease_doc: dict[str, Any] | None) -> dict[str, str]:
    """Build `X-Opl-Lease-Id` and `X-Opl-Node` pinning headers for `:18945` proxy calls."""
    if not isinstance(lease_doc, dict):
        return {}
    headers: dict[str, str] = {}
    lease_id = str(lease_doc.get("lease_id") or "").strip()
    tier = str(lease_doc.get("tier") or "").strip()
    node_id = str(lease_doc.get("node_id") or "").strip()
    if lease_id:
        headers["X-Opl-Lease-Id"] = lease_id
    if tier == "local":
        headers["X-Opl-Node"] = "local"
        if lease_doc.get("port"):
            headers["X-Opl-Local-Port"] = str(lease_doc["port"])
    elif node_id:
        headers["X-Opl-Node"] = node_id
    return headers


def _parse_acquired_lease_payload(
    payload: dict[str, Any],
    *,
    cap: str,
    owner_task: str,
    gateway: str,
    ttl_seconds: int,
) -> dict[str, Any]:
    tier = str(payload.get("tier") or "lan")
    lease_obj = payload.get("lease") if isinstance(payload.get("lease"), dict) else None
    if tier != "local" and (not isinstance(lease_obj, dict) or not lease_obj.get("lease_id")):
        raise RuntimeError("OPL Fleet 网关未返回有效 GPU 租约，拒绝裸跑共享节点。")
    now = time.time()
    doc: dict[str, Any] = {
        "capability": cap,
        "tier": tier,
        "node_id": str(payload.get("node_id") or (lease_obj or {}).get("node_id") or ""),
        "logical_node_id": str(payload.get("logical_node_id") or ""),
        "endpoint": f"{gateway}/v1/cap/{cap}",
        "gateway_url": gateway,
        "warm_hit": bool(payload.get("warm_hit", False)),
        "evicted_services": list(payload.get("evicted_services") or []),
        "lease_id": str(lease_obj["lease_id"]) if isinstance(lease_obj, dict) and lease_obj.get("lease_id") else "",
        "generation": int(lease_obj.get("generation") or 1) if isinstance(lease_obj, dict) else 0,
        "nonce": str(lease_obj.get("nonce") or "") if isinstance(lease_obj, dict) else "",
        "owner_task": str((lease_obj or {}).get("owner_task") or owner_task),
        "ttl_seconds": int((lease_obj or {}).get("ttl_seconds") or ttl_seconds),
        "acquired_at": now,
        "last_renewed_at": now,
    }
    if isinstance(lease_obj, dict):
        if lease_obj.get("expires_at"):
            doc["expires_at"] = str(lease_obj["expires_at"])
        if lease_obj.get("port"):
            doc["port"] = int(lease_obj["port"])
    return doc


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
    gateway_url: str | None = None,
) -> dict[str, Any] | None:
    """Acquire an `image.*` capability lease via `POST /v1/leases/acquire` on `:18945`.

    Returns a `lease_doc` whose `endpoint` always points to `{gateway}/v1/cap/{cap}`.
    """
    if not is_fleet_managed_endpoint(comfy_url, settings, env):
        return None

    cfg = settings or {}
    resolved_env = os.environ if env is None else env
    gateway = resolve_gateway_url(cfg, resolved_env, gateway_url=gateway_url)
    cap = select_image_capability(request, cfg, resolved_env)
    target_node = resolve_requested_node(cfg, resolved_env)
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

    if eff_on_busy == "wait":
        call_timeout = float(max(eff_wait + 25, 115 if eff_wake else 65))
    elif eff_wake:
        call_timeout = 115.0
    else:
        call_timeout = 25.0

    req_body = {
        "capability": cap,
        "node": target_node,
        "on_busy": eff_on_busy,
        "wait_timeout_sec": eff_wait,
        "priority": int(priority),
        "ttl_seconds": int(ttl_seconds),
        "owner_task": owner_task,
        "owner_pid": os.getpid(),
        "track": "realtime",
        "include_on_demand": True,
        "allow_wake": eff_wake,
    }
    status_code, payload, err_txt = _gateway_post(
        "/v1/leases/acquire",
        req_body,
        gateway_url=gateway,
        timeout=call_timeout,
    )
    if status_code == 0:
        raise RuntimeError(f"无法连接 OPL Fleet 网关（{gateway}），已按安全红线拒绝无租约直连共享 GPU 节点。")

    if status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
        return _parse_acquired_lease_payload(
            payload,
            cap=cap,
            owner_task=owner_task,
            gateway=gateway,
            ttl_seconds=ttl_seconds,
        )

    if eff_on_busy == "wait" and isinstance(payload, dict) and payload.get("local_fallback_allowed") is True:
        fb_body = dict(req_body, on_busy="failover", allow_wake=False)
        fb_code, fb_pay, _ = _gateway_post(
            "/v1/leases/acquire",
            fb_body,
            gateway_url=gateway,
            timeout=25.0,
        )
        if fb_code == 200 and isinstance(fb_pay, dict) and fb_pay.get("ok") is True:
            return _parse_acquired_lease_payload(
                fb_pay,
                cap=cap,
                owner_task=owner_task,
                gateway=gateway,
                ttl_seconds=ttl_seconds,
            )

    status = str(payload.get("status") or "") if isinstance(payload, dict) else ""
    error_code = str(payload.get("error_code") or "") if isinstance(payload, dict) else ""
    holder = str(payload.get("holder") or "") if isinstance(payload, dict) else ""
    ttl_rem = payload.get("ttl_remaining_sec") if isinstance(payload, dict) else None
    if (
        status_code == 409
        or status == "busy"
        or error_code in {"gpu_busy", "balance_zone_reserved"}
        or (isinstance(payload, dict) and payload.get("code") == 409)
    ):
        detail = f"（占用者：{holder}，预计剩余 {ttl_rem}s）" if holder else ""
        wait_note = f"在等待 {eff_wait}s 自动避让后仍正忙" if eff_on_busy == "wait" else "当前正忙且无法容灾切换"
        raise RuntimeError(f"共享 GPU 池{wait_note}{detail}，请稍后再试。")
    raise RuntimeError(
        f"无法获取 Fleet GPU 算力租约（{cap}）："
        f"{(payload.get('message') if isinstance(payload, dict) else None) or err_txt or 'unavailable'}"
    )


def _gateway_get(
    path: str,
    *,
    gateway_url: str,
    timeout: float = 5.0,
) -> tuple[int, dict[str, Any], str]:
    url = f"{gateway_url.rstrip('/')}{path}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"}, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            parsed = json.loads(raw) if raw else {}
            return int(getattr(resp, "status", 200)), (parsed if isinstance(parsed, dict) else {}), ""
    except urllib.error.HTTPError as exc:
        return int(exc.code), {}, str(exc.reason or f"HTTP {exc.code}")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return 0, {}, str(exc)


def resync_gpu_lease_state(
    lease_doc: dict[str, Any] | None,
    *,
    gateway_url: str | None = None,
) -> bool:
    """Best-effort resync of generation/nonce after an ambiguous heartbeat timeout."""
    if not isinstance(lease_doc, dict):
        return False
    lease_id = str(lease_doc.get("lease_id") or "").strip()
    owner_task = str(lease_doc.get("owner_task") or "").strip()
    if not lease_id or not owner_task:
        return False
    gateway = resolve_gateway_url(
        gateway_url=gateway_url or str(lease_doc.get("gateway_url") or "").strip() or None
    )
    status_code, payload, _ = _gateway_get(
        f"/v1/leases/{urllib.parse.quote(lease_id, safe='')}",
        gateway_url=gateway,
        timeout=5.0,
    )
    if status_code != 200 or not isinstance(payload, dict):
        return False
    lease_obj = payload.get("lease") if isinstance(payload.get("lease"), dict) else payload
    if str(lease_obj.get("lease_id") or "") != lease_id:
        return False
    if str(lease_obj.get("owner_task") or "") != owner_task:
        return False
    new_gen = lease_obj.get("generation")
    new_nonce = lease_obj.get("nonce")
    updated = False
    if isinstance(new_gen, int) and new_gen > int(lease_doc.get("generation") or 0):
        lease_doc["generation"] = new_gen
        updated = True
    if new_nonce:
        lease_doc["nonce"] = str(new_nonce)
        updated = True
    if updated:
        lease_doc.pop("generation_uncertain", None)
    return updated


def heartbeat_gpu_lease(
    lease_doc: dict[str, Any] | None,
    *,
    ttl_seconds: int | None = None,
    gateway_url: str | None = None,
) -> dict[str, Any]:
    """Renew an active GPU or local-pin lease via `POST /v1/leases/heartbeat`."""
    if not isinstance(lease_doc, dict):
        return {"ok": False, "status_code": 400, "error_code": "invalid_lease", "message": "missing lease"}
    if lease_doc.get("released_at"):
        return {"ok": False, "status_code": 409, "error_code": "lease_already_released", "message": "already released"}
    node_id = str(lease_doc.get("node_id") or "").strip()
    lease_id = str(lease_doc.get("lease_id") or "").strip()
    nonce = str(lease_doc.get("nonce") or "").strip()
    owner_task = str(lease_doc.get("owner_task") or "").strip()
    generation = lease_doc.get("generation")
    if not (node_id and lease_id and nonce and owner_task and generation):
        return {"ok": False, "status_code": 400, "error_code": "invalid_lease", "message": "incomplete lease fields"}

    gateway = resolve_gateway_url(
        gateway_url=gateway_url or str(lease_doc.get("gateway_url") or "").strip() or None
    )
    eff_ttl = int(ttl_seconds or lease_doc.get("ttl_seconds") or 300)
    status_code, payload, err_txt = _gateway_post(
        "/v1/leases/heartbeat",
        {
            "node_id": node_id,
            "lease_id": lease_id,
            "generation": int(generation),
            "nonce": nonce,
            "owner_task": owner_task,
            "ttl_seconds": eff_ttl,
        },
        gateway_url=gateway,
        timeout=5.0,
    )
    if status_code == 200 and isinstance(payload, dict) and payload.get("ok") is True:
        lease_obj = payload.get("lease") if isinstance(payload.get("lease"), dict) else {}
        new_gen = int(lease_obj.get("generation") or payload.get("generation") or int(generation) + 1)
        new_nonce = str(lease_obj.get("nonce") or payload.get("nonce") or nonce)
        new_exp = lease_obj.get("expires_at") or payload.get("expires_at")
        lease_doc["generation"] = new_gen
        lease_doc["nonce"] = new_nonce
        lease_doc.pop("generation_uncertain", None)
        lease_doc["last_renewed_at"] = time.time()
        if new_exp:
            lease_doc["expires_at"] = str(new_exp)
        return {
            "ok": True,
            "status_code": 200,
            "lease": lease_obj,
            "generation": new_gen,
            "nonce": new_nonce,
            "expires_at": new_exp,
            "yield_requested": bool(payload.get("yield_requested", False)),
        }
    eff_status = status_code or 503
    if eff_status in {0, 502, 503, 504}:
        lease_doc["generation_uncertain"] = True
    return {
        "ok": False,
        "status_code": eff_status,
        "error_code": str(payload.get("error_code") or ("lease_expired" if status_code == 409 else "heartbeat_failed")),
        "message": str(payload.get("message") or err_txt or "heartbeat failed"),
    }


def release_gpu_lease(
    lease_doc: dict[str, Any] | None,
    *,
    unload_self: bool = False,
    gateway_url: str | None = None,
) -> bool:
    """Idempotently release a lease via `POST /v1/leases/release` (sticky warm by default)."""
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
    gateway = resolve_gateway_url(
        gateway_url=gateway_url or str(lease_doc.get("gateway_url") or "").strip() or None
    )

    def _send_release() -> tuple[int, dict[str, Any], str]:
        return _gateway_post(
            "/v1/leases/release",
            {
                "node_id": node_id,
                "lease_id": lease_id,
                "generation": int(lease_doc.get("generation") or generation),
                "nonce": str(lease_doc.get("nonce") or nonce),
                "owner_task": owner_task,
                "unload_self": bool(unload_self),
            },
            gateway_url=gateway,
            timeout=10.0,
        )

    status_code, payload, err_txt = _send_release()
    if status_code == 409 and (
        lease_doc.get("generation_uncertain")
        or str(payload.get("error_code") or "") in {"stale_generation", "generation_mismatch", "invalid_nonce"}
    ):
        if resync_gpu_lease_state(lease_doc, gateway_url=gateway):
            status_code, payload, err_txt = _send_release()
    if status_code == 404 or (
        status_code == 409 and str(payload.get("error_code") or "") in {"lease_expired", "lease_not_found"}
    ):
        return True
    if status_code != 200 or not (isinstance(payload, dict) and payload.get("ok") is True):
        print(
            f"[opl-image] fleet lease release warn ({node_id}/{lease_id}): {err_txt[:160]}",
            file=sys.stderr,
            flush=True,
        )
        return False
    return True
