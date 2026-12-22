# 发布规范

每个正式版本都必须在 GitHub 发布页提供完整、详细的中文发布说明，严禁以自动生成的提交列表（`--generate-notes`）代替版本说明。

智能体执行本项目发布时必须自动遵守本文件与 `.agents/skills/comfy-colab-kit-public-release/SKILL.md`，不得等待用户重复提醒更新日志、远端 CI 或多架构镜像验收要求。

## 发布说明要求

1. 以最近一个正式版本标签为基线核对完整差异，同时检查标签之后已经推送的提交和尚未提交的工作区修改。
2. 在 `docs/releases/vX.Y.Z.md` 新建与标签同名的发布说明，包含发布日期、上一版本、GitHub Compare 链接，并必须完整包含以下五大章节：
   - `## 版本概述`：两三句话说清这次更新给用户带来了什么。
   - `## 详细变更`：按主题列出用户可感知的变化，严格在 `### 新功能` 与 `### 问题修复` 下分栏独立成条。
   - `## 升级说明`：只写用户需要动手或会注意到的事（备份、镜像版本号、升级后的界面或行为变化、需要做的选择），并用一句话说明有无数据迁移。
   - `## Docker 镜像`：写明完整镜像地址（固定版本、次版本系列、`latest`）、支持架构（`linux/amd64` 与 `linux/arm64`）及对应 Compose 编排文件。
   - `## 验证结果`：如实记录自动化测试、预设校验、安全扫描、浏览器真实点击检查、健康检查接口及远端 CI / 镜像构建验证结论。
3. 发布说明的唯一读者是普通用户。**硬性红线**：只写用户可感知的变化；禁止出现模块、函数、数据结构、字段名、底层命令行参数、环境变量细节、前端组件或 CSS 等任何系统实现词汇；禁止「已知限制」章节及任何兜底废话；禁止空洞总结、生造概念黑话与自我评价的 AI 套话；修复只写「什么问题不再发生」，不写根因复盘。违反任何一条即不合格，必须重写。
4. 发布说明必须给出与上一版本的 GitHub Compare 链接，不能只写“修复若干问题”或直接粘贴 Git 提交标题。
5. 发布前必须同步更新全部版本号引用：
   - `pyproject.toml`、`apps/gate/__init__.py`、`apps/gate/openapi.yaml`、`packages/cli/cli.py`、`packages/cli/mcp_server.py`；
   - `deploy/docker-compose.nas.yml`、`deploy/docker-compose.local.yml`、`deploy/docker-compose.yml` 中的默认或推荐镜像版本；
   - 发布说明及文档中的版本与仓库引用。
6. 发布前必须完成本地验证，推送后必须等待 `main` 分支远端 CI 全部通过，再创建并推送版本标签。
7. 标签触发的 `.github/workflows/release.yml` 会强制检查 `docs/releases/vX.Y.Z.md` 及五大章节；缺少文件或必要章节时直接终止发布。双架构镜像（`linux/amd64` 与 `linux/arm64`）与 Python 安装包均构建成功后，工作流才会使用 `--notes-file` 创建或更新 GitHub Release。

## 发布顺序

1. 完成版本号同步和 `docs/releases/vX.Y.Z.md` 中文发布说明，检查工作区差异及敏感文件。
2. 运行 `pytest` 测试套件、`scripts/validate-profile.py` 预设校验、`scripts/check-secrets.sh` 安全扫描及本地服务健康与界面检查。
3. 提交完整工作区变更（`release: vX.Y.Z — 简明中文摘要`）并推送 `main`，确认远端 CI 全部通过。
4. 创建带说明的 `vX.Y.Z` 标签并推送。
5. 等待双架构 GHCR 镜像、Python 安装包及 GitHub Release 工作流全部完成。
6. 核对 GitHub Release 页面中文正文、安装包附件、GHCR 镜像标签以及 `linux/amd64` 与 `linux/arm64` 双平台 OCI 清单。

## 工作区完整性（禁止部分提交）

- 发布提交必须包含发布时工作区的全部受控改动，提交后 `git status` 不得残留未提交的产品改动。
- 归属或完成度存疑的改动，先询问用户并等待答复后再暂存，不得以沉默排除的方式处理。
- 严禁混入密钥文件、会话临时产物或本地调试日志；提交前必须运行 `bash scripts/check-secrets.sh` 并核对 `git status -s`。
