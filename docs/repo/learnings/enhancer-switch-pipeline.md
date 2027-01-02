# 提示词润色开关结构判定、生图阶段映射与部分历史输出防护

- **性质**: 陷阱
- **背景**: 多阶段或带自反思循环的工作流（如 `SenseNova-U1`）在提示词润色节点下游同时存在加速分支、自我反思精修开关及多路采样/解码节点。若前后端对 `ComfySwitchNode` 仅做无边界上游递归追踪，不越过条件编码、采样或生图模型边界截断，也不校验 `switch` 源是否为纯粹静态布尔字面量，会把下游 `8步加速模式`、`自我反思精修` 等生图开关误判为润色开关，导致前端常规视图把 `KSampler` 整支剪除而缺失「画面采样生成」阶段，或后端降级重试误篡改其他共享布尔源。
- **内容**: 前后端对称采用四项结构不变量识别真正的提示词润色总开关：`on_true` 直连提示词润色大语言模型链路且追踪在条件编码、采样、潜空间或解码边界处停止；`on_false` 不追踪至润色大语言模型；`switch` 控制端口解析为静态布尔字面量或无额外连线输入的纯布尔常量节点（兼容 `Reroute` 空键透传）；仅最外层总开关承担关闭润色覆盖，内层从属开关仅沿 `on_true`/`on_false` 数据端口向内收集用于读取润色文本与空输出判错。后端补丁改写布尔常量源前须确认全部下游消费者的槽位均为润色开关的 `switch` 端口，否则仅就地覆盖目标开关自身的 `inputs["switch"] = False`。
- **适用范围**: `apps/gate/queue.py` 润色开关收集与降级补丁、`apps/gate/web/studio.js` 活跃节点裁剪与执行阶段规划。

- **性质**: 约定
- **背景**: 部分多模态工作流使用 `SenseNovaInterleaveDecode` 而非传统 `VAEDecode` 输出解码图像，或包含不经 `ComfySwitchNode` 包裹的直连 `TextGenerate*` 节点；同时 ComfyUI `Video Slice` 节点的 `duration = 0` 语义为截取至视频结尾而非非法空时长。
- **内容**: 前端阶段规划与画布浮层阶段描述需将 `InterleaveDecode` 归入 `vae_decode`（画面高清解码）阶段，且 `disableEnhancer` 仅抑制 `KitH3Prompt` 的 `prompt_llm` 阶段，保留未受开关裁剪的活跃 `TextGenerate*` 节点阶段展示；常规视图视频裁切子控件 `截取时长（秒）` 默认最小允许值设为 `0`（拦截负数与空字符串回退），支持填 `0` 截取至视频末尾。
- **适用范围**: `apps/gate/web/studio.js`、`apps/gate/web/overlay.js` 阶段映射与常规视图主从参数校验。

- **性质**: 陷阱
- **背景**: 流式或多输出节点运行期间，ComfyUI `/history/{prompt_id}` 可能在整体执行尚未结束（`status.completed == False` 且无终止态 `status_str`）时提前写入阶段性 `outputs` 字典；若轮询仅凭 `bool(entry.get("outputs"))` 判定完工，会提前截断归档半成品并漏掉后续输出。
- **内容**: `/history/{prompt_id}` 归档就绪判定须优先核查 `status` 字典：显式终止态 `status_str`（`success`、`error`、`failed`、`interrupted`、`cancelled`、`canceled`）或 `completed is True` 时放行，无 `status` 字典的旧版后端兼容回退至非空 `outputs`，而 `completed is False` 且未处于终止态的中间快照继续等待队列执行完毕。
- **适用范围**: `apps/gate/queue.py` 任务执行轮询、取消中断协调与成品归档判定。
