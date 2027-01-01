# 模型配置元数据归一化、Schema 校验与唤醒摘要防截断

- **性质**: 陷阱
- **背景**: `profile.yaml` 中未加引号的 ISO 日期标量（如 `release_date: 2026-10-16`）会被 PyYAML `yaml.safe_load` 按 YAML 1.1 解析为 `datetime.date` 实例而非字符串，直接送入 `jsonschema` 校验会因 `type: "string"` 不匹配而报错；同时 `jsonschema` 的 `pattern` 采用 ECMA-262 正则语义，若与 Python 运行时校验口径不一致或对整棵字典做无差别递归日期转换，易产生校验分叉或掩盖无关字段的类型错误。
- **内容**: 仅在显式日期字段路径（根级 `release_date` 与 `variants[*].release_date`）通过 `normalize_yaml_for_schema` 将裸 `datetime.date`（排除 `datetime.datetime`）归一化为 `YYYY-MM-DD` 字符串，并在 `apps/gate/profiles.py` 与 `scripts/validate-profile.py` 共享同一归一化入口；`packages/schemas/profile.schema.json` 与 `_parse_release_date` 统一使用零前瞻断言的格里高利历合法日期校验（拒绝 `0000` 年与非法闰日），变体显式写 `release_date: ""` 时清空继承的基础日期。
- **适用范围**: `packages/schemas/profile.schema.json`、`apps/gate/profiles.py`、`scripts/validate-profile.py` 与 `profiles/**/profile.yaml` 日期元数据解析及校验链路。

- **性质**: 约定
- **背景**: `tests/hunyuan_studio.cjs` 断言 `window.kitStudio.formatProfileSummaryLine` 在必填工作流芯片不超过 `4` 项时完整展示前 `4` 项名称（如 `HunyuanVideo 1.5` 的第 `4` 项 `720p 精细`）；若为缩短行宽改小切片上限会破坏既有工作流摘要契约，但若整行共用单段 `text-overflow: ellipsis` 又会在多工作流模型与移动端窄屏下把末尾体积与 `YYYY-MM-DD` 公开日期裁切掉。
- **内容**: `formatProfileSummaryLine` 保持最多展示 `4` 项必填工作流芯片并在末尾拼接体积与合法 `YYYY-MM-DD` 公开日期；休眠唤醒卡片 `#sel-desc` 与降级列表项 `.sel-desc` 通过 `formatSummaryDescHtml` 拆分为可弹性省略的前导段 `.sel-desc-lead`（`overflow: hidden; text-overflow: ellipsis; min-width: 0`）与不可压缩的尾部段 `.sel-desc-tail`（`flex-shrink: 0; white-space: nowrap`），同时写入完整 `title` 悬停提示。
- **适用范围**: `apps/gate/web/studio.js` 与 `apps/gate/web/index.html` 模型预设摘要行渲染。
