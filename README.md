<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-logo-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-logo.webp" />
    <img src="assets/branding/opl-image-lab-logo.webp" alt="OPL Image Lab logo" width="132" decoding="async" />
  </picture>
</p>

<p align="center"><strong>English</strong> | <a href="./README.zh-CN.md">中文</a></p>

<h1 align="center">OPL Image Lab</h1>

<p align="center"><strong>Generate, edit, and compare images with Qwen-Image 2.1 Turbo and 2512 + Edit-2511.</strong></p>

OPL Image Lab is a local-first and Fleet-ready image-generation and natural-language editing MiniApp for OPL. It provides a standard MCP App and Agent tools over the same task owner, delegating execution to ComfyUI (`>= 0.37.0`).

The public project contains the app, ComfyUI adapter, multi-profile model metadata, workflow templates, tests, and setup tools. Model files, prompts, source photos, generated images, task history, and runtime logs live in a user-selected workspace and are not added to the repository.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-overview-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-overview.webp" />
    <img src="assets/branding/opl-image-lab-overview.webp" alt="OPL Image Lab workflow overview" width="100%" decoding="async" loading="lazy" />
  </picture>
</p>

## Features

- **Dual-profile native ComfyUI routing** (legacy Rapid-AIO v23 removed):
  - **`qwen21_turbo` (default)**: `Qwen-Image 2.1 Turbo` (`8` steps, `CFG=1.0`, up to `2048×2048` native 2K, 1–4 reference images via `image_refs`, and native RGBA transparent PNG output via `transparent=true`). License: `Qwen-Research`.
  - **`qwen2512_apache` (commercial Apache-2.0)**: automatically routes text-to-image to `Qwen-Image-2512` and reference edits (1–3 images) to `Qwen-Image-Edit-2511`, both accelerated with LightX2V 8-step Lightning LoRAs.
- Import local files, paste images, drag from web pages, or fetch public image URLs while preserving PNG alpha channels.
- Compare original `<image1>` and result, reuse output as the next input, and download lossless PNGs.
- Agent tools for import, generate/edit, task readback, history, targeted cancellation, and service control.
- Reopen a task by its stable UUID without submitting it again. Unknown outcomes reconcile against the same ComfyUI `prompt_id`.

## Install

```sh
git clone https://github.com/gaofeng21cn/opl-image-lab.git
cd opl-image-lab
python3 scripts/setup.py --with-inference --download-model --profile qwen21_turbo
npm --prefix miniapp ci
npm --prefix miniapp run build
codex plugin marketplace add "$PWD"
codex plugin add opl-image@opl-image-lab
```

Pass `--profile qwen2512_apache` or `--profile all` to download the Apache-2.0 track as well. Build `miniapp/dist/` before adding the local marketplace; the gitignored `miniapp/dist/` directory is not prebuilt in GitHub. This is a source/development distribution, not a published OCI Package.

## Local development & Fleet GPU routing

Requirements: macOS or Linux, Python 3.12+, Node 22+, and ComfyUI `>= 0.37.0`. On macOS, default `--reserve-vram` scales with unified memory size; override `comfy_args` in workspace `settings.json` for custom tuning.

```sh
python3 -m pip install -r requirements.txt
python3 scripts/setup.py --comfy-source /path/to/ComfyUI
cd miniapp && npm ci && npm run build && npm test
```

`OPL_IMAGE_WORKSPACE` overrides the data directory; otherwise OPLPaths is used (`~/Library/Application Support/OPL/data/opl-image-lab` on macOS or `$XDG_DATA_HOME/opl/opl-image-lab` on Linux).

### Remote Fleet ComfyUI node

Set `OPL_IMAGE_COMFY_URL` (or `"comfy_url"` in workspace `settings.json`, e.g., `http://<gpu-node>:28189`) to route inference to a dedicated GPU host over LAN or Tailscale. Inputs are uploaded via ComfyUI `/upload/image`, outputs are downloaded back into local `results/` via `/view`, and remote start/stop actions are guarded against accidental shutdown of shared nodes.

- **Idle VRAM auto-unload (`custom_nodes/opl_idle_unload`)**: Set `OPL_COMFY_IDLE_UNLOAD_SEC=180` (default `180`, `<= 0` disables) on shared ComfyUI nodes so idle model weights automatically unload via `unload_models` + `free_memory` without stopping the server. Monitor via `GET /opl-idle-unload/status`.
- **Optional OPL Fleet GPU lease & peer cooperation**: When `fleet_node` is set in `settings.json` (or matched from `~/.config/opl-flow/fleet/routes.json`) and `opl-fleet` is installed, remote submissions acquire a short shared-node `gpu-exclusive` lease (fail-closed on capacity conflicts, fail-open if `opl-fleet` is absent), politely ask an idle peer `opl-tts-daemon` (`:18940`) to unload weights, and release the lease automatically when the task reaches a terminal state. Set `OPL_IMAGE_FLEET_LEASE_DISABLE=1` to bypass.

## Runtime behavior

All open MiniApp pages share one ComfyUI queue. Cancellation targets one task ID. Releasing model memory and stopping ComfyUI are global operations and are refused while any task is running or queued. Closing the MiniApp leaves the task running.

## Tests and licenses

Run `node scripts/sync-version.mjs --check`, `npm --prefix miniapp test`, and `python3 -m unittest discover -s tests -v`.

The application is Apache-2.0. ComfyUI and Qwen model weights are installed separately under their respective licenses (`Qwen-Research` for Qwen-Image 2.1, `Apache-2.0` for Qwen-Image 2512 and Edit-2511). See [NOTICE](NOTICE) and [validation scope](docs/validation.md).
