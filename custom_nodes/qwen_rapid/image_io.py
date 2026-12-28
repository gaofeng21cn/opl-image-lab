"""Shared public-image import for the ComfyUI extension and Agent App owner."""
import io
import ipaddress
from urllib.parse import urljoin, urlparse

try:
    import httpx
except ModuleNotFoundError:
    httpx = None  # type: ignore[assignment]

try:
    from PIL import Image, ImageOps
except ModuleNotFoundError:
    Image = None  # type: ignore[assignment]
    ImageOps = None  # type: ignore[assignment]

try:
    import safehttpx
except ModuleNotFoundError:
    safehttpx = None  # type: ignore[assignment]

MAX_BYTES = 25 * 1024 * 1024


def _validate_public_url(url: str):
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("请输入公开图片的 HTTP 或 HTTPS 地址。")
    if parsed.port not in {None, 80, 443}:
        raise ValueError("图片地址需要使用标准 HTTP/HTTPS 端口。")
    host = parsed.hostname.strip().lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise ValueError("禁止访问本机或内网图片地址。")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        addr = None
    if addr is not None and (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        raise ValueError("禁止访问本机或内网图片地址。")
    return parsed


async def download_public_image(url):
    _validate_public_url(url)
    if safehttpx is None or httpx is None:
        raise RuntimeError("下载公开图片需要安装 httpx 与 safehttpx 依赖。")
    for _ in range(6):
        parsed = _validate_public_url(url)
        ip = await safehttpx.async_validate_url(parsed.hostname)
        async with httpx.AsyncClient(transport=safehttpx.AsyncSecureTransport(ip), trust_env=False, timeout=20) as client:
            async with client.stream("GET", url, headers={"User-Agent": "QwenPhotoWorkbench/1.0"}) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                response.raise_for_status()
                if int(response.headers.get("content-length", "0")) > MAX_BYTES:
                    raise ValueError("图片超过 25 MB。")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ValueError("图片超过 25 MB。")
        return bytes(data)
    raise ValueError("图片链接重定向次数过多。")


def normalize_image(data):
    if Image is None or ImageOps is None:
        raise RuntimeError("处理图片需要安装 Pillow (PIL) 依赖。")
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 40_000_000:
            raise ValueError("图片超过 4000 万像素。")
        image = ImageOps.exif_transpose(image)
        has_alpha = "A" in image.getbands() or image.mode in {"RGBA", "LA", "PA"} or "transparency" in image.info
        image = image.convert("RGBA" if has_alpha else "RGB")
        out = io.BytesIO()
        image.save(out, format="PNG")
        return out.getvalue()
