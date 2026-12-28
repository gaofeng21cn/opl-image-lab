<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-logo-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-logo.webp" />
    <img src="assets/branding/opl-image-lab-logo.webp" alt="OPL Image Lab logo" width="132" decoding="async" />
  </picture>
</p>

<p align="center"><a href="./README.md">English</a> | <strong>中文</strong></p>

<h1 align="center">OPL Image Lab</h1>

<p align="center"><strong>基于 Qwen-Image 2.1 Turbo 与 2512 + Edit-2511 的本地与集群图像工坊。</strong></p>

OPL Image Lab 是一款本地优先、支持 Fleet 远端 GPU 节点的 OPL 图像 MiniApp，提供文生图、多图参考编辑与透明底 PNG 生成。标准 MCP App 与 Agent 工具共用同一任务 owner，推理委托给原生 ComfyUI（`>= 0.37.0`）。

公开仓库仅包含应用、ComfyUI 适配器、多模型预设清单、工作流模板、测试与安装工具。模型权重、提示词、参考图、生成结果、任务历史与日志保存在用户工作区，不纳入仓库。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-overview-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-overview.webp" />
    <img src="assets/branding/opl-image-lab-overview.webp" alt="OPL Image Lab 工作流总览" width="100%" decoding="async" loading="lazy" />
  </picture>
</p>

## 功能

- **双轨原生 ComfyUI 路由**（已彻底移除过时的 Rapid-AIO v23）：
  - **`qwen21_turbo`（默认）**：`Qwen-Image 2.1 Turbo`（默认 `8` 步、`CFG=1.0`、最高 `2048×2048` 原生 2K、支持 `1–4` 张参考图 `image_refs`、支持原生 RGBA 透明底 PNG `transparent=true`），协议 `Qwen-Research`。
  - **`qwen2512_apache`（严格 Apache-2.0 商用）**：文生图自动路由至 `Qwen-Image-2512`，带参考图（`1–3` 张）自动路由至 `Qwen-Image-Edit-2511`，均搭配 LightX2V 8 步 Lightning LoRA。
- 支持本机文件、粘贴、网页拖放或公开图片 URL 导入，全程保留 PNG 透明通道。
- 并排比较主参考图 `<image1>` 与结果，支持继续编辑与无损 PNG 下载。
- Agent 工具支持导入、生成/编辑、任务回读、历史、定向取消与服务控制。
- 未知结果按原 `prompt_id` 对账，不自动重复提交。

## 安装

```sh
git clone https://github.com/gaofeng21cn/opl-image-lab.git
cd opl-image-lab
python3 scripts/setup.py --with-inference --download-model --profile qwen21_turbo
npm --prefix miniapp ci
npm --prefix miniapp run build
codex plugin marketplace add "$PWD"
codex plugin add opl-image@opl-image-lab
```

需要同时下载 Apache-2.0 商用轨道时传 `--profile qwen2512_apache` 或 `--profile all`。添加本地插件市场前需先构建 `miniapp/dist/`。

## 本机开发与 Fleet 集群路由

需要 macOS 或 Linux、Python 3.12+、Node 22+ 与 ComfyUI `>= 0.37.0`。macOS 上默认 `--reserve-vram` 根据统一内存容量动态调整；其他硬件可在工作区 `settings.json` 中自定义 `comfy_args`。

```sh
python3 -m pip install -r requirements.txt
python3 scripts/setup.py --comfy-source /path/to/ComfyUI
cd miniapp && npm ci && npm run build && npm test
```

可通过 `OPL_IMAGE_WORKSPACE` 指定数据目录，否则默认遵循 OPLPaths（macOS 为 `~/Library/Application Support/OPL/data/opl-image-lab`，Linux 为 `$XDG_DATA_HOME/opl/opl-image-lab`）。

### 连接远端 Fleet GPU ComfyUI 节点

通过环境变量 `OPL_IMAGE_COMFY_URL` 或工作区 `settings.json` 中的 `"comfy_url"`（例如 `http://<gpu-node>:28189`）直接路由至局域网或 Tailscale 上的 GPU 节点。参考图通过 `/upload/image` 自动上传，成图通过 `/view` 拉回本机 `results/`；远端节点模式禁止客户端误停共享服务，队列空闲时仍可释放显存。

- **空闲显存自动卸载（`custom_nodes/opl_idle_unload`）**：在共享 ComfyUI 节点设置 `OPL_COMFY_IDLE_UNLOAD_SEC=180`（默认 `180` 秒，`<= 0` 关闭），队列连续空闲后自动触发 `unload_models` + `free_memory` 释放显存与模型内存，不中断服务端口；可通过 `GET /opl-idle-unload/status` 查看状态。
- **可选 OPL Fleet GPU 租约与对等协作**：在 `settings.json` 配置 `fleet_node`（或自动匹配 `~/.config/opl-flow/fleet/routes.json`）且本机装有 `opl-fleet` 时，远端生图提交前申领短时 `gpu-exclusive` 共享租约（容量冲突直接拦截，无 `opl-fleet` 时静默降级），若同机 `opl-tts-daemon`（`:18940`）空转则礼貌请求卸载显存，任务进入终态自动释放租约。设 `OPL_IMAGE_FLEET_LEASE_DISABLE=1` 可跳过。

## 运行行为

所有打开的 MiniApp 共用一个 ComfyUI 队列。取消只针对指定任务 ID。释放显存与停止服务在有运行或排队任务时拒绝执行。关闭界面不会中断后台任务。

## 测试与许可

运行 `node scripts/sync-version.mjs --check`、`npm --prefix miniapp test` 和 `python3 -m unittest discover -s tests -v`。

应用使用 Apache-2.0；ComfyUI 与 Qwen 权重遵循各自独立许可（Qwen-Image 2.1 为 `Qwen-Research`，2512 / Edit-2511 为 `Apache-2.0`）。详见 [NOTICE](NOTICE) 与[验证范围](docs/validation.md)。
