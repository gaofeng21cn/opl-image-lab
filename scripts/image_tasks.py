"""JSON owner for the OPL Image Lab App; local or configured LAN/Fleet ComfyUI remains execution authority."""
import asyncio
import base64
import copy
import fcntl
import hashlib
import io
import json
import math
from pathlib import Path
import re
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

try:
    import httpx
except ModuleNotFoundError:
    httpx = None  # type: ignore[assignment]

try:
    from PIL import Image
except ModuleNotFoundError:
    Image = None  # type: ignore[assignment]

_HTTP_STATUS_ERRORS = (httpx.HTTPStatusError, urllib.error.HTTPError) if httpx is not None else (urllib.error.HTTPError,)
_HTTP_TRANSPORT_ERRORS = (httpx.HTTPError, OSError, urllib.error.URLError) if httpx is not None else (OSError, urllib.error.URLError)

TRANSPARENT_PROMPT_SUFFIX = ", isolated on a fully transparent background, PNG with transparent alpha channel, no backdrop, no floor shadow."
MAX_CANVAS_PIXELS = 2048 * 2048


def _image_dimensions(path: Path) -> tuple[int, int]:
    if Image is not None:
        with Image.open(path) as image:
            return image.size
    header = path.read_bytes()[:24]
    if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n" and header[12:16] == b"IHDR":
        return struct.unpack(">II", header[16:24])
    raise RuntimeError("缺少 Pillow 图像依赖，请先运行 scripts/setup.py 初始化环境。")


sys.path.insert(0, str(Path(__file__).resolve().parent))
from settings import CODE_ROOT, WORKSPACE, COMFY_URL, COMFY_IS_LOCAL, PROFILE, PYTHON, SETTINGS  # noqa: E402
import fleet_gpu_lease  # noqa: E402

ROOT = WORKSPACE
sys.path.insert(0, str(CODE_ROOT / "custom_nodes/qwen_rapid"))
from image_io import MAX_BYTES, download_public_image, normalize_image  # noqa: E402

STATE = ROOT / "runtime/agent-app"
COMFY = COMFY_URL
IS_LOCAL = COMFY_IS_LOCAL
TERMINAL = {"completed", "failed", "cancelled"}
ACTIVE = {"submitting", "queued", "running", "unknown", "cancel_requested"}
ALLOWED_TASK_TRANSITIONS = {
    "submitting": {"submitting", "queued", "running", "completed", "failed", "cancelled", "cancel_requested", "unknown"},
    "queued": {"queued", "running", "completed", "failed", "cancelled", "cancel_requested", "unknown"},
    "running": {"running", "completed", "failed", "cancelled", "cancel_requested", "unknown"},
    "cancel_requested": {"cancel_requested", "running", "completed", "failed", "cancelled"},
    "unknown": {"unknown", "queued", "running", "completed", "failed", "cancelled", "cancel_requested"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}


def _transition(record: dict, target: str, **fields) -> dict:
    current = record.get("status")
    if current in TERMINAL:
        return record
    allowed = ALLOWED_TASK_TRANSITIONS.get(current, set())
    if target != current and target not in allowed:
        raise RuntimeError(f"非法任务状态转移：{current} -> {target}")
    record["status"] = target
    if fields:
        record.update(fields)
    return record


def _profiles_summary() -> dict:
    out = {}
    for pid, meta in PROFILE.get("profiles", {}).items():
        out[pid] = {
            "id": pid,
            "display_name": meta["display_name"],
            "license": meta.get("license", ""),
            "default_width": meta.get("default_width", 1024),
            "default_height": meta.get("default_height", 1024),
            "default_steps": meta.get("default_steps", 8),
            "default_cfg": meta.get("default_cfg", 1.0),
            "max_refs": meta.get("max_refs", 4),
            "supports_transparent": bool(meta.get("supports_transparent", False)),
        }
    return out


def task_id(value):
    if not isinstance(value, str) or str(uuid.UUID(value)) != value:
        raise ValueError("任务编号无效。")
    return value


def record_path(value):
    return STATE / "tasks" / (task_id(value) + ".json")


def save(record):
    path = record_path(record["task_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    temporary.write_text(json.dumps(record, ensure_ascii=False))
    temporary.chmod(0o600)
    temporary.replace(path)


def load(value):
    path = record_path(value)
    if not path.exists():
        raise ValueError("本工作台没有登记该任务。")
    return json.loads(path.read_text())


def _runtime_settings() -> dict:
    return SETTINGS if COMFY == COMFY_URL else {}


def is_fleet_managed_endpoint(
    comfy_url: str | None = None,
    settings: dict | None = None,
    env: dict[str, str] | None = None,
) -> bool:
    return fleet_gpu_lease.is_fleet_managed_endpoint(
        COMFY if comfy_url is None else comfy_url,
        _runtime_settings() if settings is None else settings,
        env,
    )


def _effective_comfy_url(base_url: str | None = None) -> str:
    if isinstance(base_url, str) and base_url.strip() and base_url.strip().lower() not in {"auto", "fleet", "opl-fleet"}:
        return base_url.strip().rstrip("/")
    cfg = _runtime_settings()
    if fleet_gpu_lease.is_fleet_managed_endpoint(COMFY, cfg):
        resolved = fleet_gpu_lease.resolve_active_comfy_endpoint(COMFY, cfg)
        if resolved:
            return resolved
        raise urllib.error.URLError("no online Fleet ComfyUI endpoint resolved")
    return COMFY.rstrip("/")


def _request_bytes(
    method: str,
    route: str,
    *,
    data_bytes: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: int = 30,
    base_url: str | None = None,
    lease_headers: dict[str, str] | None = None,
) -> bytes:
    target_base = _effective_comfy_url(base_url)
    req_headers = dict(headers or {})
    if lease_headers and (
        fleet_gpu_lease.is_gateway_proxy_url(target_base, _runtime_settings())
        or is_fleet_managed_endpoint()
    ):
        for k, v in lease_headers.items():
            if v:
                req_headers.setdefault(k, v)
    if httpx is not None:
        with httpx.Client(base_url=target_base, timeout=timeout, trust_env=False) as client:
            response = client.request(method, route, content=data_bytes, headers=req_headers)
            response.raise_for_status()
            return response.content
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(target_base.rstrip("/") + route, data=data_bytes, headers=req_headers, method=method)
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def api(method, route, **kwargs):
    base_url = kwargs.pop("base_url", None)
    lease_headers = kwargs.pop("lease_headers", None)
    lease_doc = kwargs.pop("lease_doc", None)
    if lease_headers is None and isinstance(lease_doc, dict):
        lease_headers = fleet_gpu_lease.lease_headers(lease_doc)
    data_bytes = None
    headers = {}
    if "json" in kwargs and kwargs["json"] is not None:
        data_bytes = json.dumps(kwargs["json"]).encode("utf-8")
        headers["Content-Type"] = "application/json"
    raw = _request_bytes(
        method,
        route,
        data_bytes=data_bytes,
        headers=headers,
        timeout=20,
        base_url=base_url,
        lease_headers=lease_headers,
    )
    return json.loads(raw.decode("utf-8")) if raw else {}


def upload_remote_input(
    local_png: Path,
    *,
    base_url: str | None = None,
    lease_headers: dict[str, str] | None = None,
) -> str:
    """Stage an input PNG onto a remote ComfyUI node via standard `POST /upload/image`."""
    boundary = "----OplImageLabBoundary" + uuid.uuid4().hex
    png_bytes = local_png.read_bytes()
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"subfolder\"\r\n\r\nagent-app\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n".encode("utf-8"),
        (
            f"--{boundary}\r\n"
            f"Content-Disposition: form-data; name=\"image\"; filename=\"{local_png.name}\"\r\n"
            f"Content-Type: image/png\r\n\r\n"
        ).encode("utf-8")
        + png_bytes
        + f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    raw = _request_bytes(
        "POST",
        "/upload/image",
        data_bytes=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        timeout=45,
        base_url=base_url,
        lease_headers=lease_headers,
    )
    meta = json.loads(raw.decode("utf-8")) if raw else {}
    uploaded_name = Path(str(meta.get("name") or local_png.name)).name
    subfolder = str(meta.get("subfolder") if meta.get("subfolder") is not None else "agent-app").strip("/")
    return f"{subfolder}/{uploaded_name}" if subfolder else uploaded_name


def fetch_remote_output(
    image_meta: dict,
    *,
    base_url: str | None = None,
    lease_headers: dict[str, str] | None = None,
) -> Path:
    """Download a completed output PNG from a remote ComfyUI node (`GET /view`) into local `results/`."""
    filename = Path(str(image_meta["filename"])).name
    raw_subfolder = str(image_meta.get("subfolder") or "").strip("/")
    results_root = (ROOT / "results").resolve()
    dest = (results_root / raw_subfolder / filename).resolve() if raw_subfolder else (results_root / filename).resolve()
    if not dest.is_relative_to(results_root):
        raise ValueError("远端生成文件路径无效。")
    query = urllib.parse.urlencode({
        "filename": filename,
        "subfolder": raw_subfolder,
        "type": str(image_meta.get("type") or "output"),
    })
    raw_bytes = _request_bytes(
        "GET",
        f"/view?{query}",
        timeout=60,
        base_url=base_url,
        lease_headers=lease_headers,
    )
    if not raw_bytes or len(raw_bytes) > 64 * 1024 * 1024:
        raise ValueError("远端生成图片读取失败或超出大小上限。")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp")
    tmp.write_bytes(raw_bytes)
    tmp.chmod(0o600)
    tmp.replace(dest)
    return dest


def queue(*, base_url: str | None = None, lease_headers: dict[str, str] | None = None):
    return api("GET", "/queue", base_url=base_url, lease_headers=lease_headers)


def service_status(*, base_url: str | None = None, lease_headers: dict[str, str] | None = None):
    try:
        resolved_ep = _effective_comfy_url(base_url)
        data = queue(base_url=resolved_ep, lease_headers=lease_headers)
        return {
            "ready": True,
            "running": len(data.get("queue_running", [])),
            "pending": len(data.get("queue_pending", [])),
            "endpoint": resolved_ep,
        }
    except _HTTP_TRANSPORT_ERRORS:
        return {"ready": False, "running": 0, "pending": 0}


def resolve_asset(reference):
    if not isinstance(reference, str):
        raise ValueError("缺少图片引用。")
    if re.fullmatch(r"input:[a-f0-9]{64}", reference):
        path = ROOT / "inputs/agent-app" / (reference.split(":")[1] + ".png")
    elif reference.startswith("result:"):
        record = load(reference[7:])
        if record.get("status") != "completed" or not record.get("output"):
            raise ValueError("该任务还没有可用图片。")
        path = ROOT / "results" / record["output"]["relative_path"]
    else:
        raise ValueError("图片引用无效，请先导入图片。")
    allowed = ROOT / ("inputs/agent-app" if reference.startswith("input:") else "results")
    if not path.resolve().is_relative_to(allowed.resolve()) or not path.is_file():
        raise ValueError("图片不存在或已移出工作目录。")
    return path


def describe_asset(reference):
    path = resolve_asset(reference)
    width, height = _image_dimensions(path)
    return {"asset_ref": reference, "width": width, "height": height, "path": str(path)}


def import_image(data):
    sources = [key for key in ("url", "path", "base64") if data.get(key)]
    if len(sources) != 1:
        raise ValueError("请选择一个图片来源：文件、链接或图片数据。")
    source = sources[0]
    if source == "url":
        raw = asyncio.run(asyncio.wait_for(download_public_image(data["url"]), timeout=45))
    elif source == "path":
        path = Path(data["path"])
        if not path.is_absolute() or not path.is_file() or path.stat().st_size > MAX_BYTES:
            raise ValueError("请选择不超过 25 MB 的本机图片文件。")
        with path.open("rb") as file:
            raw = file.read(MAX_BYTES + 1)
    else:
        encoded = data["base64"]
        if not isinstance(encoded, str) or len(encoded) > (MAX_BYTES * 4 // 3 + 4):
            raise ValueError("图片超过 25 MB。")
        raw = base64.b64decode(encoded, validate=True)
    if len(raw) > MAX_BYTES:
        raise ValueError("图片超过 25 MB。")
    normalized = normalize_image(raw)
    digest = hashlib.sha256(normalized).hexdigest()
    path = ROOT / "inputs/agent-app" / (digest + ".png")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        tmp = path.with_name(f".{digest}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_bytes(normalized)
        tmp.chmod(0o600)
        tmp.replace(path)
    return describe_asset("input:" + digest)


def _stage_input_ref(
    ref: str,
    *,
    base_url: str | None = None,
    is_local: bool | None = None,
    lease_headers: dict[str, str] | None = None,
) -> str:
    path = resolve_asset(ref)
    if ref.startswith("result:"):
        imported = import_image({"path": str(path)})
        path = resolve_asset(imported["asset_ref"])
    use_local = IS_LOCAL if is_local is None else bool(is_local)
    if use_local:
        return path.relative_to(ROOT / "inputs").as_posix()
    return upload_remote_input(path, base_url=base_url, lease_headers=lease_headers)


def _load_workflow(filename: str) -> dict:
    return copy.deepcopy(json.loads((CODE_ROOT / "workflows" / filename).read_text()))


def _prompt_with_transparency(prompt: str, transparent: bool) -> str:
    if not transparent:
        return prompt
    lower = prompt.lower()
    if "transparent background" in lower or "alpha channel" in lower or "transparent alpha" in lower:
        return prompt
    return prompt.rstrip(" .。") + TRANSPARENT_PROMPT_SUFFIX


def build_workflow(
    request,
    ident,
    *,
    base_url: str | None = None,
    is_local: bool | None = None,
    lease_headers: dict[str, str] | None = None,
):
    profile_id = request["profile"]
    refs = list(request.get("image_refs") or ([request["image_ref"]] if request.get("image_ref") else []))
    staged_refs = [
        _stage_input_ref(ref, base_url=base_url, is_local=is_local, lease_headers=lease_headers)
        for ref in refs
    ]
    prefix = "agent-app/" + ident

    if profile_id == "qwen21_turbo":
        graph = _load_workflow("qwen21-turbo-api.json")
        graph["3"]["inputs"]["prompt"] = _prompt_with_transparency(request["prompt"], bool(request.get("transparent")))
        graph["5"]["inputs"].update(width=request["width"], height=request["height"])
        graph["14"]["inputs"]["cfg"] = request["cfg"]
        graph["17"]["inputs"]["noise_seed"] = request["seed"]
        graph["8"]["inputs"]["filename_prefix"] = prefix

        model_ref = ["12", 0]
        if request.get("shift") is not None:
            graph["18"] = {
                "class_type": "ModelSamplingAuraFlow",
                "inputs": {"model": ["12", 0], "shift": request["shift"]},
            }
            model_ref = ["18", 0]
        graph["14"]["inputs"]["model"] = model_ref

        if request["steps"] != 8:
            graph["16"] = {
                "class_type": "BasicScheduler",
                "inputs": {"model": model_ref, "scheduler": "simple", "steps": request["steps"], "denoise": 1.0},
            }

        if staged_refs:
            res = max(32, round(math.sqrt(request["width"] * request["height"]) / 32) * 32)
            graph["3"]["inputs"]["resolution"] = res
            for idx, image_name in enumerate(staged_refs, start=1):
                node_id = str(20 + idx)
                graph[node_id] = {"class_type": "LoadImage", "inputs": {"image": image_name}}
                graph["3"]["inputs"][f"images.image_{idx}"] = [node_id, 0]
            # Use TextEncodeQwenImage21's reference-aligned latent output to prevent edit drift.
            graph["6"]["inputs"]["latent_image"] = ["3", 2]
        else:
            graph["6"]["inputs"]["latent_image"] = ["5", 0]
        return graph

    if profile_id == "qwen2512_apache":
        if staged_refs:
            graph = _load_workflow("qwen2511-edit-api.json")
            graph["3"]["inputs"]["prompt"] = request["prompt"]
            graph["4"]["inputs"]["prompt"] = ""
            for idx, image_name in enumerate(staged_refs, start=1):
                node_id = str(20 + idx)
                graph[node_id] = {"class_type": "LoadImage", "inputs": {"image": image_name}}
                graph["3"]["inputs"][f"image{idx}"] = [node_id, 0]
                graph["4"]["inputs"][f"image{idx}"] = [node_id, 0]
        else:
            graph = _load_workflow("qwen2512-t2i-api.json")
            graph["3"]["inputs"]["text"] = request["prompt"]
        if request.get("shift") is not None:
            graph["11"]["inputs"]["shift"] = request["shift"]
        graph["5"]["inputs"].update(width=request["width"], height=request["height"])
        graph["6"]["inputs"].update(seed=request["seed"], steps=request["steps"], cfg=request["cfg"])
        graph["8"]["inputs"]["filename_prefix"] = prefix
        return graph

    raise ValueError(f"不支持的模型预设：{profile_id}")


def canonical_request(data):
    prompt = data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
        raise ValueError("请输入不超过 8000 字的图片描述。")

    default_profile = PROFILE.get("default_profile", "qwen21_turbo")
    profile_id = data.get("profile") or default_profile
    profiles = PROFILE.get("profiles", {})
    if profile_id not in profiles:
        raise ValueError(f"不支持的模型预设：{profile_id}")
    prof = profiles[profile_id]

    raw_refs = data.get("image_refs")
    if raw_refs is not None:
        if not isinstance(raw_refs, list) or not all(isinstance(item, str) and item for item in raw_refs):
            raise ValueError("image_refs 需为非空图片引用字符串数组。")
        refs = list(dict.fromkeys(raw_refs))
    elif data.get("image_ref"):
        refs = [data["image_ref"]]
    else:
        refs = []

    max_refs = int(prof.get("max_refs", 4))
    if len(refs) > max_refs:
        raise ValueError(f"模型预设 {profile_id} 最多支持 {max_refs} 张参考图。")
    for ref in refs:
        resolve_asset(ref)

    transparent = bool(data.get("transparent", False))
    if transparent and not prof.get("supports_transparent", False):
        raise ValueError("当前模型预设不支持原生透明通道，请切换至 qwen21_turbo。")

    width = data.get("width", prof.get("default_width", 1024))
    height = data.get("height", prof.get("default_height", 1024))
    steps = data.get("steps", prof.get("default_steps", 8))
    cfg = data.get("cfg", prof.get("default_cfg", 1.0))
    seed = data.get("seed", 42)
    shift = data.get("shift")

    for val, name in ((width, "宽度"), (height, "高度")):
        if type(val) is not int or not 256 <= val <= 2048 or val % 16:
            raise ValueError(f"{name}需为 256–2048 的 16 倍数。")
    if width * height > MAX_CANVAS_PIXELS:
        raise ValueError("最大画布总像素不得超过 2048×2048。")
    if type(steps) is not int or not 1 <= steps <= 40:
        raise ValueError("步数需为 1–40 的整数。")
    if type(seed) is not int or not 0 <= seed <= 2**53 - 1:
        raise ValueError("种子需为非负整数。")
    if isinstance(cfg, bool) or not isinstance(cfg, (int, float)) or not math.isfinite(cfg) or not 0.5 <= float(cfg) <= 6.0:
        raise ValueError("CFG 需为 0.5–6.0 之间的数值。")
    if shift is not None:
        if isinstance(shift, bool) or not isinstance(shift, (int, float)) or not math.isfinite(shift) or not 0.1 <= float(shift) <= 5.0:
            raise ValueError("Shift 需为 0.1–5.0 之间的数值。")
        shift = round(float(shift), 4)

    return {
        "profile": profile_id,
        "prompt": prompt.strip(),
        "image_ref": refs[0] if refs else None,
        "image_refs": refs,
        "transparent": transparent,
        "width": width,
        "height": height,
        "steps": steps,
        "cfg": round(float(cfg), 4),
        "shift": shift,
        "seed": seed,
    }


def _release_task_lease_if_terminal(record: dict) -> bool:
    """Release `record['fleet_lease']` once the task reaches a terminal state."""
    if record.get("status") not in TERMINAL:
        return False
    lease_doc = record.get("fleet_lease")
    if not isinstance(lease_doc, dict) or lease_doc.get("released_at"):
        return False
    if not fleet_gpu_lease.release_gpu_lease(lease_doc):
        return False
    lease_doc.pop("generation_uncertain", None)
    lease_doc["released_at"] = time.time()
    return True


def _reap_terminal_task_leases() -> int:
    released = 0
    tasks_dir = STATE / "tasks"
    if not tasks_dir.is_dir():
        return 0
    for path in tasks_dir.glob("*.json"):
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if _release_task_lease_if_terminal(rec):
            save(rec)
            released += 1
    return released


def _renew_task_lease(record: dict, lease_doc: dict) -> None:
    """Renew an active Fleet lease during long-running poll cycles; 409/expired logs a warning and continues."""
    try:
        res = fleet_gpu_lease.heartbeat_gpu_lease(lease_doc)
    except (*_HTTP_STATUS_ERRORS, RuntimeError, OSError) as exc:
        code = getattr(getattr(exc, "response", None), "status_code", None) or getattr(exc, "code", None)
        print(
            f"[opl-image] fleet lease heartbeat warning ({code or 'error'}): {exc}; continuing task poll/fetch",
            file=sys.stderr,
            flush=True,
        )
        if code is None or code in {0, 502, 503, 504}:
            lease_doc["generation_uncertain"] = True
            save(record)
        return
    if not isinstance(res, dict):
        return
    if res.get("ok") is True:
        lease_obj = res.get("lease") if isinstance(res.get("lease"), dict) else {}
        new_gen = lease_obj.get("generation") or res.get("generation")
        new_nonce = lease_obj.get("nonce") or res.get("nonce")
        new_exp = lease_obj.get("expires_at") or res.get("expires_at")
        if new_gen:
            lease_doc["generation"] = int(new_gen)
        if new_nonce:
            lease_doc["nonce"] = str(new_nonce)
        if new_exp:
            lease_doc["expires_at"] = str(new_exp)
        lease_doc.pop("generation_uncertain", None)
        lease_doc["last_renewed_at"] = time.time()
        save(record)
        return
    status_code = res.get("status_code") or res.get("code")
    err_code = str(res.get("error_code") or "")
    print(
        f"[opl-image] fleet lease heartbeat warning ({status_code}/{err_code}): "
        f"{res.get('message') or 'renewal failed'}; continuing task poll/fetch",
        file=sys.stderr,
        flush=True,
    )
    if status_code in {0, 502, 503, 504}:
        lease_doc["generation_uncertain"] = True
        save(record)
    elif status_code == 409 and err_code == "lease_expired":
        lease_doc["lease_expired"] = True
        save(record)


def refresh(record):
    if record["status"] in TERMINAL:
        if _release_task_lease_if_terminal(record):
            save(record)
        return record
    ident = record["task_id"]
    rec_base_url = record.get("comfy_endpoint") or None
    rec_is_local = record.get("comfy_is_local", IS_LOCAL)
    lease_doc = record.get("fleet_lease")
    if (
        record.get("status") in {"queued", "running"}
        and isinstance(lease_doc, dict)
        and lease_doc.get("lease_id")
        and not lease_doc.get("released_at")
        and not lease_doc.get("lease_expired")
    ):
        ttl = float(lease_doc.get("ttl_seconds") or 300)
        last_raw = lease_doc.get("last_renewed_at")
        if last_raw is None:
            last_raw = lease_doc.get("acquired_at")
        if last_raw is None:
            last_raw = record.get("created_at")
        last_ts = float(0.0 if last_raw is None else last_raw)
        if (time.time() - last_ts) >= ttl * 0.4:
            _renew_task_lease(record, lease_doc)
    lease_hdrs = fleet_gpu_lease.lease_headers(lease_doc)
    try:
        history = api(
            "GET",
            "/history/" + ident,
            base_url=rec_base_url,
            lease_headers=lease_hdrs,
        ).get(ident)
        if history:
            outputs = history.get("outputs", {})
            images = [image for node in outputs.values() for image in node.get("images", []) if image.get("type") == "output"]
            status = history.get("status", {})
            if images and status.get("status_str") == "success":
                try:
                    image = images[0]
                    path = ROOT / "results" / image.get("subfolder", "") / image["filename"]
                    results_root = (ROOT / "results").resolve()
                    if not path.resolve().is_relative_to(results_root):
                        raise ValueError("生成文件不可用，请检查结果目录。")
                    if not path.is_file() and not rec_is_local:
                        path = fetch_remote_output(
                            image,
                            base_url=rec_base_url,
                            lease_headers=lease_hdrs,
                        )
                    if not path.is_file():
                        raise ValueError("生成文件不可用，请检查结果目录。")
                    if record.get("request", {}).get("transparent"):
                        _clean_transparent_alpha(path, threshold=5)
                    dimensions = _image_dimensions(path)
                    _transition(
                        record,
                        "completed",
                        output={
                            "asset_ref": "result:" + ident,
                            "relative_path": path.resolve().relative_to(results_root).as_posix(),
                            "path": str(path),
                            "width": dimensions[0],
                            "height": dimensions[1],
                            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                        },
                    )
                    record.pop("message", None)
                except (ValueError, RuntimeError) as error:
                    _transition(record, "failed", message=str(error))
            else:
                interrupted = any(event[0] == "execution_interrupted" for event in status.get("messages", []))
                _transition(
                    record,
                    "cancelled" if interrupted else "failed",
                    message="任务已取消。" if interrupted else "生成失败，请检查 ComfyUI 日志。",
                )
        else:
            data = queue(base_url=rec_base_url, lease_headers=lease_hdrs)
            if any(item[1] == ident for item in data.get("queue_running", [])):
                if record["status"] != "cancel_requested":
                    _transition(record, "running")
            elif any(item[1] == ident for item in data.get("queue_pending", [])):
                _transition(record, "queued")
            elif record["status"] == "cancel_requested":
                _transition(record, "cancelled", message="任务已结束并确认取消。")
            else:
                _transition(record, "unknown", message="后台未找到此任务；保留原编号，未重复提交。")
    except _HTTP_TRANSPORT_ERRORS:
        record["backend_offline"] = True
        return record
    record.pop("backend_offline", None)
    _release_task_lease_if_terminal(record)
    save(record)
    return record


def submit(data):
    ident = task_id(data["task_id"])
    request = canonical_request(data)
    if record_path(ident).exists():
        record = load(ident)
        if record["request"] != request:
            raise ValueError("这个任务编号已经用于另一组参数，请新建任务。")
        return refresh(record)

    cfg = _runtime_settings()
    fleet_managed = is_fleet_managed_endpoint()
    lease_doc = None
    target_comfy = COMFY
    target_is_local = IS_LOCAL

    if fleet_managed:
        lease_doc = fleet_gpu_lease.acquire_image_capability(
            ident,
            request=request,
            comfy_url=COMFY,
            settings=cfg,
        )
        if lease_doc is not None:
            target_comfy = lease_doc["endpoint"]
            target_is_local = False

    lease_hdrs = fleet_gpu_lease.lease_headers(lease_doc)
    if not service_status(base_url=target_comfy, lease_headers=lease_hdrs)["ready"]:
        if lease_doc is not None:
            fleet_gpu_lease.release_gpu_lease(lease_doc)
        if target_is_local:
            raise ValueError("本机推理服务尚未启动，请点击「启动推理服务」。")
        raise ValueError(f"远端推理节点（{target_comfy}）尚未就绪，请确认目标节点 ComfyUI 已启动并可达。")

    try:
        graph = build_workflow(
            request,
            ident,
            base_url=target_comfy,
            is_local=target_is_local,
            lease_headers=lease_hdrs,
        )
    except Exception:
        if lease_doc is not None:
            fleet_gpu_lease.release_gpu_lease(lease_doc)
        raise
    record = {
        "task_id": ident,
        "status": "submitting",
        "request": request,
        "created_at": time.time(),
        "comfy_endpoint": target_comfy,
        "comfy_is_local": target_is_local,
    }
    if lease_doc is not None:
        record["fleet_lease"] = lease_doc
    save(record)
    try:
        result = api(
            "POST",
            "/prompt",
            json={"prompt_id": ident, "client_id": "opl-image-" + ident, "prompt": graph},
            base_url=target_comfy,
            lease_headers=lease_hdrs,
        )
        if result.get("prompt_id") != ident:
            _transition(record, "unknown", message="后台返回的任务编号不一致，请核对原任务。")
        else:
            _transition(record, "queued")
    except _HTTP_STATUS_ERRORS as error:
        status_code = getattr(getattr(error, "response", None), "status_code", None) or getattr(error, "code", 500)
        _transition(
            record,
            "failed" if status_code < 500 else "unknown",
            message="后台拒绝此工作流。" if status_code < 500 else "提交结果待核对，未重复发送。",
        )
    except _HTTP_TRANSPORT_ERRORS:
        _transition(record, "unknown", message="提交结果待核对，未重复发送。")
    _release_task_lease_if_terminal(record)
    save(record)
    return record


def cancel(data):
    record = refresh(load(data["task_id"]))
    if record["status"] not in ACTIVE:
        return record
    rec_base_url = record.get("comfy_endpoint") or None
    lease_hdrs = fleet_gpu_lease.lease_headers(record.get("fleet_lease"))
    q = queue(base_url=rec_base_url, lease_headers=lease_hdrs)
    ident = record["task_id"]
    if any(item[1] == ident for item in q.get("queue_pending", [])):
        api("POST", "/queue", json={"delete": [ident]}, base_url=rec_base_url, lease_headers=lease_hdrs)
        _transition(record, "cancelled", message="已移除选中排队任务。")
    elif any(item[1] == ident for item in q.get("queue_running", [])):
        api("POST", "/interrupt", json={"prompt_id": ident}, base_url=rec_base_url, lease_headers=lease_hdrs)
        _transition(record, "cancel_requested", message="已请求取消选中任务。")
    else:
        _transition(record, "cancelled", message="后台队列无此运行任务，已标记为取消。")
    _release_task_lease_if_terminal(record)
    save(record)
    return record


def control(action):
    fleet_managed = is_fleet_managed_endpoint()
    if action == "release" and (fleet_managed or not IS_LOCAL):
        _reap_terminal_task_leases()
        return {
            "status": "managed_by_fleet",
            "remote": True,
            "message": "GPU 显存由 OPL Fleet 网关与 L1 180s 空闲 TTL 统一托管。",
        }
    status = service_status()
    if action == "start":
        if not IS_LOCAL or fleet_managed:
            if status["ready"]:
                return {"status": "ready", "remote": True}
            raise ValueError(f"当前已配置远端推理节点（{COMFY}），无法从本机拉起进程；请确认远端节点已启动。")
        if not status["ready"]:
            with (ROOT / "runtime/agent-app-start.log").open("a") as log:
                subprocess.Popen([str(PYTHON), str(CODE_ROOT / "scripts/manage.py"), "start", "--no-browser"], stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        return {"status": "ready" if status["ready"] else "starting"}
    if not status["ready"]:
        return {"status": "stopped"}
    if status["running"] or status["pending"]:
        raise ValueError("还有正在运行或排队的任务，请完成或取消后再操作。")
    if action == "release":
        api("POST", "/free", json={"unload_models": True, "free_memory": True})
        _reap_terminal_task_leases()
        return {"status": "release_requested", "message": "已请求卸载模型；下次生成会重新加载。"}
    if action == "stop":
        if not IS_LOCAL or fleet_managed:
            raise ValueError("当前连接的是远端推理节点，禁止从客户端远程停机；如需释放显存可使用「释放模型内存」。")
        api("POST", "/qwen-workbench/stop", json={})
        return {"status": "stopping"}
    raise ValueError("未知服务操作。")


def _clean_transparent_alpha(path: Path, threshold: int = 5) -> None:
    """Zero faint background alpha noise (1..threshold) and clear RGB on fully transparent pixels."""
    if Image is None:
        return
    with Image.open(path) as image:
        if "A" not in image.getbands():
            return
        extrema = image.getchannel("A").getextrema()
        if not extrema or extrema[0] >= 255:
            return
        rgba = image.convert("RGBA")
        r, g, b, a = rgba.split()
        cleaned_a = a.point(lambda p: 0 if p <= threshold else p)
        nonzero_mask = cleaned_a.point(lambda p: 255 if p > 0 else 0)
        zero = Image.new("L", rgba.size, 0)
        cleaned = Image.merge(
            "RGBA",
            (
                Image.composite(r, zero, nonzero_mask),
                Image.composite(g, zero, nonzero_mask),
                Image.composite(b, zero, nonzero_mask),
                cleaned_a,
            ),
        )
        # Preserve ComfyUI PNG metadata if present while saving atomically.
        pnginfo = None
        if image.info:
            try:
                from PIL import PngImagePlugin
                pnginfo = PngImagePlugin.PngInfo()
                for k, v in image.info.items():
                    if isinstance(k, str) and isinstance(v, str):
                        pnginfo.add_text(k, v)
            except Exception:
                pnginfo = None
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        cleaned.save(tmp, format="PNG", pnginfo=pnginfo)
        tmp.chmod(0o600)
        tmp.replace(path)


def _has_effective_alpha(image) -> bool:
    if "A" not in image.getbands():
        return False
    extrema = image.getchannel("A").getextrema()
    return bool(extrema and extrema[0] < 255)


def execute(data):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / "tasks").mkdir(exist_ok=True)
    operation = data.get("operation")
    if operation == "status":
        default_profile = PROFILE.get("default_profile", "qwen21_turbo")
        profiles = _profiles_summary()
        svc = service_status()
        adv_url = svc.get("endpoint") or (COMFY if COMFY != "auto" else "")
        return {
            "service": svc,
            "workspace": str(ROOT),
            "model": profiles.get(default_profile, {}).get("display_name", PROFILE["display_name"]),
            "default_profile": default_profile,
            "profiles": profiles,
            "advanced_url": adv_url,
            "remote": (not IS_LOCAL) or is_fleet_managed_endpoint(),
        }
    if operation == "import":
        return import_image(data)
    if operation == "list":
        paths = sorted((STATE / "tasks").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:40]
        return {"tasks": [json.loads(path.read_text()) for path in paths]}
    if operation == "asset":
        reference = data["asset_ref"]
        path = resolve_asset(reference)
        if data.get("download") or Image is None:
            if path.stat().st_size > 64 * 1024 * 1024:
                raise ValueError("文件过大，请从结果目录读取。")
            return {**describe_asset(reference), "data_uri": "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode()}
        with Image.open(path) as image:
            image.thumbnail((1024, 1024))
            preview = io.BytesIO()
            if _has_effective_alpha(image):
                image.convert("RGBA").save(preview, format="PNG")
                mime = "image/png"
            else:
                image.convert("RGB").save(preview, format="JPEG", quality=84)
                mime = "image/jpeg"
        return {**describe_asset(reference), "data_uri": f"data:{mime};base64," + base64.b64encode(preview.getvalue()).decode()}
    with (STATE / "owner.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if operation == "submit":
            return submit(data)
        if operation == "get":
            return refresh(load(data["task_id"]))
        if operation == "cancel":
            return cancel(data)
        if operation == "control":
            return control(data["action"])
        raise ValueError("未知图片操作。")


if __name__ == "__main__":
    try:
        raw = sys.stdin.buffer.read(36 * 1024 * 1024 + 1)
        if len(raw) > 36 * 1024 * 1024:
            raise ValueError("请求过大。")
        result = execute(json.loads(raw))
        print(json.dumps({"ok": True, "result": result}, ensure_ascii=False))
    except Exception as error:
        message = str(error) if isinstance(error, (ValueError, FileNotFoundError, RuntimeError)) else "操作未完成，请检查推理服务与输入。"
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
        sys.exit(1)
