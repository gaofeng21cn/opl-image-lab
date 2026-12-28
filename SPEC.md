# OPL Image Lab

OPL Image Lab owns the image-domain tools and a dedicated standard MCP App.
ComfyUI (`>= 0.37.0`) remains the owner of the execution queue, prompt IDs,
inference, and generated files. The Agent and UI call the same
`scripts/image_tasks.py` JSON owner; the app does not introduce another
execution queue.

Dual-profile native ComfyUI routing replaces the legacy Rapid-AIO single-file
checkpoint:
- `qwen21_turbo` (default): `Qwen-Image 2.1 Turbo` with native 2K output
  (up to `2048x2048`), multi-reference editing (`image_refs`, up to 4 images),
  and native RGBA transparent PNG output (`transparent=true`).
- `qwen2512_apache`: Apache-2.0 commercial track routing text-to-image to
  `Qwen-Image-2512` and reference edits (up to 3 images) to
  `Qwen-Image-Edit-2511`, both accelerated with LightX2V 8-step Lightning LoRAs.

The UI supports text-to-image, explicit image import (preserving PNG alpha),
multi-reference natural-language edits, comparison, continuation, downloads,
and this workbench's registered history. Each mutation is bound to its object.
Unknown dispatch outcomes are queried by the same ID, and cancellation targets
that ID. Closing a view does not cancel work. Model release and service stop
are global operations with queue guards; remote nodes disallow client stop.

The official MCP Apps SDK owns App/AppBridge protocol behavior. DSH theme and
control styles retain the OPL App visual source and MIT attribution. Installed
code resolves from its payload; personal state, model weights, and results live
in the user workspace. Local or LAN/Tailscale inference requires no cloud
credentials, Connect grant, or private knowledge sources.
