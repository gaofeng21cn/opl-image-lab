<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-logo-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-logo.webp" />
    <img src="assets/branding/opl-image-lab-logo.webp" alt="OPL Image Lab logo" width="132" decoding="async" />
  </picture>
</p>

<p align="center"><a href="./README.md">English</a> | <strong>中文</strong></p>

<h1 align="center">OPL Image Lab</h1>

<p align="center"><strong>在本机生成、编辑和比较图像。</strong></p>

OPL Image Lab是一款本地优先的 OPL 图像 MiniApp，提供文生图和自然语言编辑。标准 MCP App 与 Agent 工具调用同一任务 owner；推理使用单独安装的 ComfyUI。

公开仓库只包含应用、ComfyUI 适配器、模型配置、测试和安装工具。模型文件、提示词、原始照片、生成图像、任务历史和运行日志保存在用户选择的本机工作区，不纳入仓库。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/branding/opl-image-lab-overview-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/branding/opl-image-lab-overview.webp" />
    <img src="assets/branding/opl-image-lab-overview.webp" alt="OPL Image Lab 本地图像工作流总览" width="100%" decoding="async" loading="lazy" />
  </picture>
</p>

## 功能

- 使用本机 Qwen Image Edit Rapid AIO 工作流文生图和编辑照片。
- 通过本机文件、粘贴、网页拖放或公开图片 URL 导入图像。
- 并排比较原图与结果，将结果用于下一轮编辑并下载 PNG。
- Agent 工具支持导入、生成、任务读取、历史、定向取消和服务控制。
- 以稳定任务 ID 重开结果，不重复提交。未知结果会查询原 ComfyUI `prompt_id`。
- 运行数据按用户隔离；ComfyUI 仅监听本机；运行或排队期间拒绝释放内存和停机。

## 安装

当前提供开发安装。建议先克隆源码并准备推理环境：

```sh
git clone https://github.com/gaofeng21cn/opl-image-lab.git
cd opl-image-lab
python3 scripts/setup.py --with-inference --download-model
npm --prefix miniapp ci
npm --prefix miniapp run build
codex plugin marketplace add "$PWD"
codex plugin add opl-image@opl-image-lab
```

在当前 OPL 对话的应用工作台刷新目录，然后打开 **OPL Image Lab**，点击 **启动推理服务**。默认模型约 28.4 GB；`--with-inference` 安装依赖，`--download-model` 明确选择下载模型。

添加本地插件市场前需先构建 `miniapp/dist/`，GitHub 仓库不再提交预构建产物。这是源码/开发分发，尚未发布正式 OPL OCI Package。

## 本机开发

需要 macOS 或 Linux、Python 3.12 以上、Node 22 以上和 ComfyUI checkout。参考硬件是 128 GB 统一内存的 M4 Max。macOS 自动使用 MPS 参数；其他平台或内存规格需在工作区 `settings.json` 配置合适的 `comfy_args`。Linux 合同测试不代表 GPU 推理验收；当前 POSIX 文件锁和进程管理尚不支持 Windows。

```sh
# 使用已有 ComfyUI 依赖的 Python 环境。
python3 -m pip install -r requirements.txt
python3 scripts/setup.py --comfy-source /path/to/ComfyUI
cd miniapp
npm ci
npm run build
npm test
```

设置 `OPL_IMAGE_WORKSPACE` 可指定运行数据目录。未设置时默认遵循 OPLPaths（macOS 为 `~/Library/Application Support/OPL/data/opl-image-lab`，Linux 为 `$XDG_DATA_HOME/opl/opl-image-lab`；已有旧版 `~/Library/Application Support/OPL Image Lab` 或 `$XDG_DATA_HOME/opl-image-lab` 目录会自动无损收编并建立兼容符号链接）。源码与个人数据分开；`OPL_IMAGE_PYTHON` 可指定解释器。

运行 `python3 scripts/setup.py --with-inference --download-model` 可安装推理依赖并下载模型。ComfyUI 固定到记录的 revision，Python 依赖由 pip 解析，尚非完整环境锁定。模型精确 Hugging Face revision、文件大小和 SHA-256 见 [model-profile.json](model-profile.json)，下载后会校验。使用非默认工作区时，在 setup 和插件使用前设置同一个 `OPL_IMAGE_WORKSPACE`。

### 连接远端 Fleet ComfyUI 节点

轻薄本（如未在本机部署 28.4 GB 权重的 MacBook Air）可通过环境变量 `OPL_IMAGE_COMFY_URL` 或工作区 `settings.json` 中的 `"comfy_url"`（指向目标主机与 `8188` 等服务端口）直接连接局域网或 Tailscale 内的 Fleet 大显存 ComfyUI 节点（M4 Max 或 Windows 4090）。远端节点模式下，待编辑原图通过 `/upload/image` 自动上传暂存，生成结果通过 `/view` 自动拉回本机 `results/` 目录归档；客户端禁用远端进程启停按钮以防误停共享节点，队列空闲时仍可调用「释放模型内存」（`/free`）。

## 运行行为

默认 Qwen Rapid AIO NSFW v23，768 像素、4 步、CFG 1，支持文生图和照片编辑。模型与用户图像留在配置的本机。网络导入仅接受公开 HTTP(S) 地址，逐跳验证重定向目标，并限制文件大小和像素数。

所有打开的 MiniApp 共用一个 ComfyUI 队列。取消只针对指定任务 ID。释放模型内存与停止 ComfyUI 会影响所有页面，有运行或排队任务时会拒绝。关闭 MiniApp 不会停止任务。

节点图等高级用法继续通过 ComfyUI 完成。目前 MiniApp 尚未提供 PhotoCraft 完整的图层、选区或 PSD 编辑器。

## 测试与许可

运行 `npm --prefix miniapp test` 和 `python3 -m unittest discover -s tests -v`。将 MiniApp 产物构建到 `miniapp/dist/` 使用 `npm --prefix miniapp run build`。

应用使用 Apache-2.0。OPL DSH 主题和 SDK 依赖保留其上游许可证。ComfyUI 和 Qwen 模型另行安装并遵循各自许可证。详见 [NOTICE](NOTICE) 与[验证范围](docs/validation.md)。当前交互界面为中文，其他客户端可读取结构化工具结果。
