---
name: comfy-colab-kit-public-release
description: Publish an authorized version of comfy-colab-kit with complete user-facing Chinese release notes, synchronized version and Compose image references, remote CI verification, dual-platform (linux/amd64, linux/arm64) GHCR images, Python wheel/sdist assets, and verified GitHub Release body. Use whenever the user asks to release, publish, tag, or ship a version of this repository.
---

# Comfy Colab Kit 公开发布流程

仅在用户明确要求发布/推送指定版本（如“发布 0.7.1”“提交 0.7.1”）时执行远端推送、打标签与发版操作。

## 1. 发布准备与工作区检查

1. 阅读 `RELEASING.md`、`.github/workflows/ci.yml`、`.github/workflows/release.yml`、最新一篇 `docs/releases/vX.Y.Z.md`，并核对自上一正式标签以来的全部代码差异。
2. 确认目标版本号、上一版本标签、当前分支、远端仓库地址与工作区状态；发布提交完成后工作区必须干净，严禁残留半截产品改动或混入任何密钥/临时文件。

## 2. 编写中文发布说明（强制前置）

在提交前创建 `docs/releases/vX.Y.Z.md`，**严禁**使用 `--generate-notes` 或提交标题列表代替正式变更日志。开头写明发布日期、上一版本及 GitHub Compare 链接，并严格包含以下五大二级标题：

- `## 版本概述`：两三句话讲清本次更新给用户带来的价值。
- `## 详细变更`：在 `### 新功能` 与 `### 问题修复` 下分栏独立列出用户可感知的变化。
- `## 升级说明`：写明数据备份、更新镜像版本号、升级后的界面或使用变化，并用一句话明确说明是否需要数据迁移。
- `## Docker 镜像`：列出固定版本标签、次版本标签、`latest`、支持平台（`linux/amd64` 与 `linux/arm64`）以及对应的 `deploy/docker-compose.*.yml`。
- `## 验证结果`：如实记录自动化测试、预设校验、安全扫描、浏览器双端验收、健康检查路由与远端 CI / 镜像工作流验证结果。

### 写作红线（违反任一条必须重写）

1. **纯普通用户视角**：只写用户看得到、用得上的新功能和不再发生的问题。
2. **零底层实现词汇**：禁止出现模块名、函数名、类名、字段名、内部算法、底层环境变量或 CLI 参数名、前端组件名、CSS 选择器等开发细节。
3. **禁止「已知限制」与兜底废话**：不设已知限制章节，不写任何自我免责兜底话术。
4. **禁止生造黑话与 AI 空话**：标题直白平实，严禁“全链路”“同构”“双粒度”“三条主线”“彻底消除”等词汇；修复条目不写技术根因复盘。

## 3. 同步全部版本号

统一更新以下文件中的版本号为 `X.Y.Z`：
- `pyproject.toml`（`[project].version`）
- `apps/gate/__init__.py`（`__version__`）
- `apps/gate/openapi.yaml`（`info.version`）
- `packages/cli/cli.py`（`CLI_VERSION`）
- `packages/cli/mcp_server.py`（`SERVER_VERSION` 与 `DEFAULT_UA` 中的 `ckit/X.Y.Z`）
- `deploy/docker-compose.nas.yml`、`deploy/docker-compose.local.yml`、`deploy/docker-compose.yml` 中的镜像版本号

更新后全文检索旧版本号（忽略历史 `docs/releases/` 文件与第三方依赖版本），确认无遗漏。

## 4. 本地验证与安全扫描

至少执行并通过：
- `python -m pytest -q`
- `python scripts/validate-profile.py`
- `bash scripts/check-secrets.sh`（必须输出 `secret scan: clean`）
- 本地服务 `/_gate/healthz` 与首页 `/` 响应检查（涉及界面改动时含真实浏览器点击与视觉核验）

## 5. 推送、远端 CI、打标与制品验收

1. 按显式路径暂存全部发布改动，提交 `release: vX.Y.Z — <中文简明主题>` 并推送 `main`。
2. 等待（或在 Fork 仓库触发）`main` 分支的 `ci.yml` 全部通过；**CI 未通过前严禁打标签**。
3. 创建带注释标签 `vX.Y.Z` 并推送远端，等待（或触发）`release.yml` 完成。
4. 逐项验收公开产物，全部确认后才算发布完成：
   - GitHub Release 页面标题与完整中文正文（非空链接）、`.whl` 与 `.tar.gz` 安装包附件；
   - GHCR 镜像标签 `X.Y.Z`、`X.Y`、`vX.Y.Z`、`latest`；
   - OCI 镜像清单同时包含 `linux/amd64` 与 `linux/arm64` 两个平台架构。
5. 向用户汇报提交哈希、标签、CI 与发布流水线记录、Release 链接、镜像标签与 Digest、双平台清单校验结论及数据迁移状态。
