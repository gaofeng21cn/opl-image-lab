---
name: opl-image
description: 使用 Qwen-Image 2.1 Turbo（默认，支持原生 2K、1–4 张多图参考与透明底 RGBA PNG）或 Qwen-Image 2512 + Edit-2511（Apache-2.0）生成与编辑图片。
---

使用 `open_image_workbench` 打开工作台；有 `task_id` 或 `image_ref` 时携带同一引用。打开界面不会启动服务或生成图片。

Agent 主流程：`image_status` 核对就绪状态、推理模式（本机或远端节点）及可用预设 `profiles`；仅在本机未启动时调用 `image_control(action="start")`；`image_import` 登记参考图后，调用 `image_generate` 生成或编辑；`image_get_task` 查询同一任务；`image_list_tasks` 查看本工作台任务。结果的绝对路径可供图片读取工具查看。

预设与参数：
- `qwen21_turbo`（默认）：`1024×1024`（最高 `2048×2048`）、`8` 步、`CFG=1.0`，支持最多 4 张参考图（`image_refs`，按 `<image1>`..`<image4>` 顺序指代）和原生透明底 PNG（`transparent=true`）。
- `qwen2512_apache`（Apache-2.0 商用）：无参考图自动走 `Qwen-Image-2512` 文生图，有参考图（最多 3 张）自动走 `Qwen-Image-Edit-2511` 精编，默认 `1024×1024`、`8` 步、`CFG=1.0`（LightX2V 8-step Lightning LoRA）；不支持原生透明底。

每个新任务传入新 UUID。提交返回 `unknown` 或工具超时时，先按原编号查询，禁止换编号自动重试。`image_cancel_task` 只取消指定任务。释放内存与停止服务会影响所有共用后台的页面，忙时拒绝；远端节点模式禁止从客户端停机。关闭 MiniApp 不取消任务、不卸载模型。

通过 `image_status` 返回的 `workspace` 定位输入、结果与配置；可用 `OPL_IMAGE_WORKSPACE` 绑定数据目录，用 `OPL_IMAGE_COMFY_URL`（或 `settings.json` 中的 `"comfy_url"`）指向远端 Fleet ComfyUI 节点。
