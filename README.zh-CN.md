# Ajia Harness

[English](README.md) | 简体中文

面向 **Google Antigravity** 的 **Plan/Build 契约约束型本地 CLI Agent Harness**：提供 Git Worktree 隔离执行、增量静态预检、宿主机验证、对抗式只读 AI 审查、轮次检查点与一键回滚，以及原生 **Antigravity MCP App 控制塔与人工审批门禁**。

## 核心特性

- **Git Worktree 隔离沙箱**：每个写入任务（`role="coder"`）均在独立的 `git worktree` 中执行（支持 `.worktreeinclude` 预热忽略文件），合入前完全不污染主工作区。
- **Plan/Build 施工契约护栏**：强制校验 `allowed_paths`、`forbidden_paths` 与宿主机受信任的 `verify_commands`。越界修改自动打回返工，受保护路径自动升级为人工审批。
- **左移质量流水线**：
  1. 静态路径契约检查
  2. 生命周期 Hooks（`on_worktree_create`、`on_before_review`、`on_waiting_approval`、`on_after_merge`）
  3. 增量静态预检（`repo_prechecks`）
  4. Git 提交钩子预检（`pre-commit`、`prepare-commit-msg`、`commit-msg`）
  5. 宿主机受信任验证（`verify_commands`）
  6. 对抗式只读 AI Reviewer 审查（`role="reviewer"`）
- **轮次检查点与一键回滚**：每轮结果自动保存在私有 Git 引用 `refs/ajia-checkpoints/<task_id>/r<N>`，可随时回退至历史轮次继续返工或重新生成审批单。
- **原生 Antigravity MCP App + 权限隔离门禁**：
  - 内置单文件 MCP App（`ui://ajia-harness/app.html`），同时支持 Antigravity 侧边栏（`aux_pane`）、全局全屏面板（`global`）与独立本机浏览器页面（`http://127.0.0.1:18923`）。
  - 人工批准、拒绝、返工与回滚操作均通过 `visibility: ["app"]` 专用工具（`app_*`，对模型不可见）执行，配合服务端 `approval.token` 鉴权，确保**模型物理上无法自批合并**。

## 前置依赖

- **Python 3.11+**（推荐安装 `uv` 以加速首次环境引导；未安装时会自动降级为 `python3 -m venv`）
- **Git**（写入任务的目标工作区须为至少包含一次提交的 Git 仓库）
- 至少安装并登录一个本地 Coding CLI：
  - **Codex CLI**（`PATH` 中的 `codex`，或通过 `CODEX_BIN` 指定路径）
  - **Claude Code CLI**（`PATH` 中的 `claude`，或通过 `CLAUDE_BIN` 指定路径）

## 安装方式

### 作为 Antigravity 插件安装

通过 Antigravity CLI 直接从 GitHub 安装：

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

或从本地克隆目录安装：

```bash
git clone https://github.com/TsaiWinky/ajia-harness.git
agy plugin install ./ajia-harness
```

在 Antigravity 中启用后：
- `bin/start-mcp.sh` 会在首次启动时自动在 `${PLUGIN_DATA}/.venv` 中静默初始化 Python 运行环境。
- MCP Server 默认以 Mode B（`--mode b --cli-only --auto-start-daemon`）启动，并自动拉起本机守护进程（`127.0.0.1:18923`）。
- 运行时状态、日志和隔离工作树全部保存在 `${PLUGIN_DATA}` 中，插件升级不会丢失数据。

## 自定义配置

将 [`agents.example.json`](agents.example.json) 复制到 `${PLUGIN_DATA}/agents.json`（或通过 `CLI_ROLES_FILE=/path/to/agents.json` 指定），即可自定义：

- **`roles`**：角色预设的 Agent（`codex` / `claude`）、可选 `model`、`sandbox`、`effort`、`timeout_sec` 与 `prompt_prefix`。
- **`review_policy`**：`max_auto_rework`、`max_changed_files`、`max_diff_lines`、`protected_paths`、`allow_deletions`、`require_tests_passed` 及按仓库配置的受信任 `repo_verify_commands`。
- **`prechecks` / `repo_prechecks`**：面向变更文件的增量静态检查（如 `py_compile`、JSON 严格语法检查、Linter），支持 `auto_rework`、`escalate`、`warn`。
- **`hooks` / `repo_hooks`**：受信任的生命周期钩子（`on_worktree_create`、`on_before_review`、`on_waiting_approval`、`on_after_merge`）。
- **`repo_worktree_include`**：受信任的 `.worktreeinclude` 规则，用于在新建 worktree 时复制或软链被 Git 忽略的本地文件。

### 环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `AJIA_HARNESS_DATA_DIR` | 插件/仓库根目录 | 持久化目录，存放 `runtime/`、`logs/` 与自定义 `agents.json`（`mcp_config.json` 自动设为 `${PLUGIN_DATA}`） |
| `AJIA_HARNESS_URL` | `http://127.0.0.1:${AJIA_HARNESS_PORT}` | 本机 Mode B 守护进程地址 |
| `AJIA_HARNESS_PORT` | `18923` | 守护进程监听端口（仅限本机回环地址） |
| `AJIA_HARNESS_APPROVAL_TOKEN` | 每次启动随机生成 | 覆盖本机审批令牌（默认以 `0600` 权限写入 `runtime/approval.token`） |
| `CLI_ROLES_FILE` | `${AJIA_HARNESS_DATA_DIR}/agents.json` 或仓库 `agents.json` | 自定义受信任角色与策略配置文件路径 |
| `CODEX_BIN` | 自动发现（`codex`） | Codex CLI 可执行文件路径 |
| `CLAUDE_BIN` | `claude` | Claude Code CLI 可执行文件路径 |
| `AJIA_HARNESS_APP_HTML` | `web/mcp_app.html` | UI 开发调试时覆盖 MCP App HTML 加载路径 |

## 安全模型

- **仅监听本机回环地址**：`daemon.py` 拒绝绑定非 localhost 地址（仅允许 `127.0.0.1`、`localhost`、`::1`）。
- **模型无法自批合并**：MCP App 中的人工审批、拒绝、回滚操作均为 `visibility: ["app"]` 工具（对模型完全隐藏）；服务端所有审批与回滚接口均强制校验 `approval.token` 或一次性 `ticket` 换取的 `HttpOnly` 会话 Cookie（可通过 `/approval-login` 或 `python3 ctl.py dashboard-url` 登录）。
- **受信任配置边界**：宿主机 `verify_commands`、`prechecks`、`hooks` 和 `repo_worktree_include` 只能通过宿主机受信任的 `agents.json` 配置，不能由 MCP 任务请求注入。

## 本机 CLI 与开发调试

如需手动管理 Mode B 守护进程：

```bash
python3 ctl.py daemon-start
python3 ctl.py daemon-status
python3 ctl.py dashboard-url
python3 ctl.py prune
python3 ctl.py daemon-stop
```

运行后端测试：

```bash
pytest -v
```

修改 `mcp_app/src/` 后重新构建单文件 MCP App 产物（`web/mcp_app.html`）：

```bash
cd mcp_app && pnpm install --ignore-scripts && node build.mjs
```

## 开源许可

[MIT](LICENSE)。前端单文件打包产物中包含的第三方依赖许可与版权声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
