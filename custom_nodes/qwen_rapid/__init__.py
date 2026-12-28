"""Local workbench HTTP routes extension (legacy QwenRapidTextEncode removed in favor of native ComfyUI >= 0.37.0 Qwen nodes)."""
from typing_extensions import override
from comfy_api.latest import ComfyExtension, io
from . import workbench_http  # noqa: F401

WEB_DIRECTORY = "./web"


class OplWorkbenchExtension(ComfyExtension):
    @override
    async def get_node_list(self) -> list[type[io.ComfyNode]]:
        return []


async def comfy_entrypoint() -> OplWorkbenchExtension:
    return OplWorkbenchExtension()
