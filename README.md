<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-logo-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-logo.webp" />
    <img src="assets/branding/opl-image-lab-logo.webp" alt="OPL Image Lab logo" width="132" decoding="async" />
  </picture>
</p>

<p align="center"><strong>English</strong> | <a href="./README.zh-CN.md">中文</a></p>

<h1 align="center">OPL Image Lab</h1>

<p align="center"><strong>Generate, edit, and compare images locally.</strong></p>

OPL Image Lab is a local-first image-generation and natural-language editing MiniApp for OPL. It provides a standard MCP App and Agent tools over the same task owner, and uses a separately installed ComfyUI checkout for inference.

The public project contains the app, ComfyUI adapter, model-profile metadata, tests, and setup tools. Model files, prompts, source photos, generated images, task history, and runtime logs live in a user-selected local workspace and are not added to the repository.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-overview-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-overview.webp" />
    <img src="assets/branding/opl-image-lab-overview.webp" alt="OPL Image Lab local workflow overview" width="100%" decoding="async" loading="lazy" />
  </picture>
</p>

## Features

- Text-to-image and image editing through the local Qwen Image Edit Rapid AIO workflow.
- Import a local image, paste one, drop an image from a web page, or fetch a public image URL.
- Compare original and output, continue editing the selected result, and download PNGs.
- Agent tools for import, generate, task readback, task history, targeted cancellation, and service control.
- Reopen a task by its stable ID without submitting it again. Unknown outcomes are reconciled against the same ComfyUI `prompt_id`.
- Per-user runtime data, a local-only ComfyUI listener, and busy-queue guards for release and shutdown.

## Install

The current source carrier is a development installation. Start with a checkout
so you can configure the inference runtime before enabling the plugin:

```sh
git clone https://github.com/gaofeng21cn/opl-image-lab.git
cd opl-image-lab
python3 scripts/setup.py --with-inference --download-model
npm --prefix miniapp ci
npm --prefix miniapp run build
codex plugin marketplace add "$PWD"
codex plugin add opl-image@opl-image-lab
```

Open the current OPL conversation's App workbench, refresh the catalog, and open **OPL Image Lab**. Click **启动推理服务** to start inference. The default model download is about 28.4 GB; `--with-inference` installs dependencies, and `--download-model` separately opts into the download.

Build the MiniApp bundle into `miniapp/dist/` before adding the local marketplace; the gitignored `miniapp/dist/` directory is not prebuilt in GitHub. This is source/development distribution. An official OPL OCI Package release has not been published.

## Local development

Requirements: macOS or Linux, Python 3.12+, Node 22+, and a ComfyUI checkout. The reference hardware is an M4 Max with 128 GB unified memory. MPS optimizations are enabled on macOS; for other platforms or memory sizes set `comfy_args` in the workspace `settings.json`. Linux contract tests do not establish GPU inference support. Windows is not supported by the current POSIX file locking and process manager.

```sh
# Use a Python environment with the existing ComfyUI dependencies.
python3 -m pip install -r requirements.txt
python3 scripts/setup.py --comfy-source /path/to/ComfyUI
cd miniapp
npm ci
npm run build
npm test
```

When `OPL_IMAGE_WORKSPACE` is set, it selects the per-user data directory. Otherwise the default follows OPLPaths (`~/Library/Application Support/OPL/data/opl-image-lab` on macOS or `$XDG_DATA_HOME/opl/opl-image-lab` on Linux, losslessly adopting any existing `~/Library/Application Support/OPL Image Lab` or `$XDG_DATA_HOME/opl-image-lab` directory via compatibility symlink). Code checkout and personal data remain separate. `OPL_IMAGE_PYTHON` can select the runtime Python explicitly.

To install inference dependencies and the model into the selected workspace, run `python3 scripts/setup.py --with-inference --download-model`. Setup checks out the pinned ComfyUI revision. Its Python dependencies are resolved by pip; this is not a full reproducible environment lock. The weight's exact Hugging Face revision, size and SHA-256 are recorded in [model-profile.json](model-profile.json); the downloader verifies these before accepting the file. Set `OPL_IMAGE_WORKSPACE` before both setup and plugin use when choosing a nondefault workspace.

### Remote Fleet ComfyUI node

Thin clients (such as a MacBook Air without the 28.4 GB local weight checkout) can route generation and editing jobs to an existing ComfyUI GPU node over LAN or Tailscale by setting `OPL_IMAGE_COMFY_URL` (or `"comfy_url"` in the workspace `settings.json` pointing to the remote host and port, such as port `8188`). In remote node mode, input images are staged via ComfyUI's multipart `/upload/image` endpoint, completed PNGs are pulled back into the local workspace `results/` directory via `/view`, and remote process start/shutdown controls are disabled on the client while model memory release (`/free`) remains available when the queue is idle.

## Runtime behavior

The default model configuration is Qwen Rapid AIO NSFW v23, 768 px, 4 steps, CFG 1. It supports both text-to-image and image editing. Models and user images stay on the configured local machine. Image URL import accepts public HTTP(S) sources only, validates every redirect target, and enforces byte and pixel limits.

All open MiniApp pages share one ComfyUI queue. Cancellation targets one task ID. Releasing model memory and stopping ComfyUI are global operations and are refused while any task is running or queued. Closing the MiniApp leaves the task running.

For advanced node graphs, use the existing ComfyUI interface. The MiniApp does not yet provide PhotoCraft's full layer, selection, or PSD editor.

## Tests and licenses

Run the owner contract tests and MCP Apps SDK test with `npm --prefix miniapp test` and `python3 -m unittest discover -s tests -v`. The MiniApp bundle and dependency notices are built into `miniapp/dist/` by `npm --prefix miniapp run build`.

The application is Apache-2.0. The OPL DSH theme and SDK dependency notices retain their upstream licenses. ComfyUI and Qwen model weights are separately installed under their own licenses. See [NOTICE](NOTICE) and [validation scope](docs/validation.md). The current UI is Chinese; tools expose structured results to other clients.
