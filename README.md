<h1 align="center">
  <img src="assets/logo.svg" alt="Ajia Harness" width="56" valign="middle" /> Ajia Harness
</h1>

<p align="center">
  <a href="https://github.com/TsaiWinky/ajia-harness"><img src="https://img.shields.io/github/stars/TsaiWinky/ajia-harness?style=flat&amp;label=%E2%98%85&amp;color=08C" alt="GitHub stars" /></a>
  <a href="https://github.com/TsaiWinky/ajia-harness/releases"><img src="https://img.shields.io/github/v/release/TsaiWinky/ajia-harness?style=flat&amp;color=08C" alt="Latest release" /></a>
  <img src="https://img.shields.io/badge/license-MIT-08C?style=flat" alt="License: MIT" />
  <img src="https://img.shields.io/badge/Antigravity-Plugin-4493F8?style=flat" alt="Antigravity Plugin" />
  <img src="https://img.shields.io/badge/Codex%20%7C%20Claude-CLI-10B981?style=flat" alt="Codex and Claude CLI" />
  <a href="https://m8ven.ai/mcp/tsaiwinky-ajia-harness-fyjjkx?s=readme"><img src="https://m8ven.ai/badge/mcp/tsaiwinky-ajia-harness-fyjjkx?v=1108abe36a9fd0810a5bc19171a25b54" alt="M8ven Score" /></a>
</p>

<p align="center">
  <sub>简体中文 · <a href="README.en.md">English</a></sub>
</p>

<h2 align="center">Antigravity 里的本地多 Agent 工程治理插件。</h2>

<p align="center">
  开源、零中转、自带官方订阅。在 Antigravity 里用 Gemini 规划方案，把调研、编码与审查交给本机官方 <code>codex</code> / <code>claude</code> CLI——<br/>独立 Git Worktree 隔离、AI 自主审查、进度可盯，需要拍板时就在侧边栏一键定夺。
</p>

<h3 align="center"><a href="#快速开始"><ins>快速安装</ins></a> &nbsp;·&nbsp; <a href="#核心特性"><ins>查看特性 →</ins></a></h3>

<p align="center">
  <img src="assets/control-tower-overview.png" alt="Ajia Harness 深色模式控制塔总览：待你定夺、Coder 与 Reviewer 并行执行中、以及按日期分组的任务历史" width="960" />
</p>

> [!NOTE]
> 直接调用你本机已登录的官方 `codex` / `claude` CLI——不抽取凭据、不走第三方中转、不绕过厂商服务条款。

---

## 核心特性

<table>
<tr>
<td width="44%" valign="middle">

### 侧边栏一键定夺，0 延迟定向回传主对话

在 Antigravity 侧边栏直接查看待定夺任务、验证结果与 Coder / Reviewer 账本。点击 **批准并合并** 即可将改动合入目标分支并落章留痕，同时通过持久化 Outbox 与 `PreInvocation` 自动在原主会话 0 延迟弹出四色语义通知块，续推后续步骤且绝不串线到其他会话。

</td>
<td width="56%">
  <img src="assets/antigravity-approval-demo.gif" alt="Antigravity 主对话与 Ajia Harness v0.4.0 侧边栏协同演示：查看待定夺焦点、点击批准并合并、落章并 0 延迟弹出语义通知块续推主会话" width="100%" />
</td>
</tr>
<tr>
<td width="44%" valign="middle">

### 控制塔快搜、PR 级简报与词级双栏 Diff

按状态分段筛选或按 `/` 秒搜任务标题、ID 与摘要；点进任务即可在 `概览 / 代码变更 / 活动轨迹` 间切换，单行文件条快速切文件，支持单栏与 50/50 双栏词级高亮对比，每一轮变更都清清楚楚。

</td>
<td width="56%">
  <img src="assets/control-tower-demo.gif" alt="控制塔快捷搜索任务、打开带叠层审批印章的 PR 风格简报并切换双栏词级 Diff 对比演示" width="100%" />
</td>
</tr>
</table>

### 更多工程护栏

- **三角色按需协作**：内置只读 **`researcher`** 摸清代码边界、隔离 **`coder`** 在独立 Git Worktree 中实现、只读 **`reviewer`** 客观审查——多任务并行互不打架，没过检查前主分支纹丝不动。
- **给 AI 划清红线**：派单时约定 `allowed_paths` / `forbidden_paths`，改越界自动打回重做，碰到受保护路径自动拦下交给你决定（审批按钮对模型不可见）。
- **改坏了一键反悔**：每一轮自动保留 Git 检查点快照（`R1` / `R2`），返工改歪了点一下即可回退到上一轮继续。
- **放权与把关自由切换**：默认 `coder` 通过本地验证与只读 AI 审查后，低风险改动可直接自动合并；高风险改动、受保护路径或显式传 `auto_review: false` 时暂停等你人工定夺。

### 设计克制

Ajia Harness 是**按需介入的轻量治理插件**，不是要替代你主界面的重型多 Agent 桌面客户端：

- **平时隐身，不抢入口**：小改动、日常问答或 1～3 个文件的快速修改直接留在 Antigravity 主对话完成；只在多文件重构、跨模型审查或需要隔离防炸的重活时才拉起 Worktree，不为“看起来很忙”白烧订阅额度。
- **本机调度与审批**：守护进程默认监听 `127.0.0.1`，无需独立 Electron 外壳或云端中继。宿主和 CLI 可能向模型服务商发送任务内容，详见[隐私说明](PRIVACY.md)。

---

## 快速开始

> 插件需要本机有 **Bash**、**Python 3.11+**（可选 `uv`）和 **Git**。派单还需要已登录的官方 **`codex`** 或 **`claude`** CLI。
> 只读调研（`researcher`）、只读审查（`reviewer`）与自动 AI 审查需要 Codex。Claude 支持在隔离工作树中执行写入任务。

### 安装插件

#### 方式一：只装了 Antigravity 桌面客户端

在 Antigravity 的**本地会话**里粘贴这句话。

```text
请按仓库说明为本机 Antigravity 安装 https://github.com/TsaiWinky/ajia-harness（免 agy）。
```

安装步骤和验证方法见[桌面端安装指南](docs/install-antigravity.md)。Windows 用户需让桌面端的 `PATH` 能找到 Git for Windows 自带的 Git Bash 和 Python 3.11+。

#### 方式二：已安装 Antigravity CLI

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

安装并启用后，首次使用会自动初始化独立 Python 环境并拉起本机守护进程，无需手动配置。直接在 Antigravity 侧边栏打开 **Ajia Harness**，或在对话中让 Agent 派发调研 / 编码 / 审查任务即可。

### 派单前检查

在控制塔展开 **派单前检查**，填写本机仓库的绝对路径，选择执行角色并点击 **检查**。控制塔使用角色默认配置。勾选 **检查登录** 后才会调用相关 CLI 的登录状态命令。检查不会创建任务、创建工作树或运行测试。

对话中，Agent 会先调用 `list_cli_roles`，传入与派单相同的执行选项，省略任务正文。可用以下参数预览一次编码任务。

```json
{"repo_root": "/path/to/repo", "role": "coder", "check_auth": true}
```

- `preflight.can_dispatch=false` 时，先按 `issues[].hint` 处理阻塞，例如 CLI 缺失、只读审查角色不可用或仓库尚无提交。
- `status="waiting"` 表示可以预派，需等待上游完成。
- 目标仓库有未提交的已跟踪改动时，仍可派单，但 `merge="blocked"`。任务从当前提交开始，合并前需先处理这些改动。
- `merge="manual"` 表示可以派单，合并需要人工确认。例如，默认策略要求独立验证，仓库未配置验证命令时，可在可信的 `agents.json` 中设置 `review_policy.repo_verify_commands`。
- `merge="eligible"` 表示具备自动合并的配置条件。实际结果取决于变更内容、审查和验证。检查不探测模型权限、额度或网络连通性。

已启动本地守护进程时，也可在插件目录运行 `python3 ctl.py preflight --repo-root /path/to/repo --role coder`。需要检查登录时加上 `--check-auth`。

### 预派有依赖的任务

先用 `start_cli_task` 派 A。拿到回执中的 `task_id` 后即可派 B，把这个 ID 放进 B 的 `depends_on`。所有直接依赖完成后，B 的执行者会收到上游摘要，包含交付轮次、最终说明，以及写任务可用的提交号和验证证据。该轮若触发后台审查，审查者会收到相同的摘要。B 的 `acceptance_criteria` 用来列出本单验收项。仅需要执行顺序时，传 `handoff_mode: "none"`。

用 `get_cli_task(task_id=B.task_id, detail="full")` 可回查交接原文。B 执行中看 `active_round_upstream_handoff.text`，该轮结束后看 `rounds[].upstream_handoff.text`。

### 要求人工确认后再合并

默认 `coder` 会自动审查。低风险改动通过独立验证和策略检查后可自动合并。若希望保留自动审查并由你确认合并，传 `review_policy: {"auto_merge": false}`。若要完全手动审查，可按下例派单。

```json
{"role": "coder", "auto_review": false, "repo_root": "/path/to/repo", "prompt": "为空输入补一项测试"}
```

### 按需自定义

复制 [`agents.example.json`](agents.example.json) 到 `${PLUGIN_DATA}/agents.json` 即可配置自定义模型、仓库级验证命令、增量预检或生命周期钩子；端口与 CLI 路径可通过 `AJIA_HARNESS_PORT`、`CODEX_BIN`、`CLAUDE_BIN` 覆盖。

旧配置若缺少 `researcher` 或 `reviewer`，升级会自动补齐对应角色并保持只读约束，已有角色的自定义模型、提示词与推理强度均会保留。升级后重启 Antigravity 时，若本机旧守护进程空闲会自动无感换血；有任务在跑时则保持运行直至收尾，绝不中断正在执行的任务。

---

## 参考与致谢

Ajia Harness 在设计演进中借鉴并落地了以下优秀开源项目的工程实践：

- **[T3 Code](https://github.com/pingdotgg/t3code)**：Worktree 冷启动预热（`.worktreeinclude` + `on_worktree_create` 自动同步 `.env` 与忽略依赖），以及轮次检查点快照与一键回退。
- **[OpenCode](https://github.com/anomalyco/opencode)**：变更文件增量静态预检（全量测试前秒级拦截语法与 Lint 错误），以及带时间戳与命令耗时的实时活动流。
- **DeepSeek Harness**：每轮 Coder / Reviewer 的 Token 消耗、Prefix Cache 命中率与阶段耗时账本。

---

## 开发与许可

Python 后端代码位于 `ajia_harness/`，MCP App 前端源码位于 `mcp_app/src/`（单文件产物打包至 `web/mcp_app.html`）。根目录的 `server.py`、`daemon.py` 和 `ctl.py` 分别用于启动 MCP 服务、启动后台守护进程与管理任务。

### 工程检查

在仓库根目录准备开发环境。插件运行时无需安装前端构建工具。

```bash
python -m pip install '.[dev]'
pnpm --dir mcp_app install --frozen-lockfile --ignore-scripts
python -m pytest -q -rs
node mcp_app/build.mjs --check
```

`pytest` 会检查 MCP 工具与权限、角色与审查策略、中英文文档、版本号、Python 模块依赖，以及前端产物和交互。依赖检查会列出形成循环或跨层反向导入的文件与行号。新增后端模块需要在[依赖分层表](tests/test_architecture.py)中标明所属层。

`node mcp_app/build.mjs --check` 在内存中重建并逐字节比对 HTML，不会修改工作区。产物过期时运行 `node mcp_app/build.mjs`，把更新后的 HTML 与源码一起提交。可用 `node web/tests/goals_inline.cjs` 单独运行前端回归。

本地缺少 Node 或 esbuild 时，`pytest` 会列出跳过的检查。[持续集成](.github/workflows/quality.yml)在 Python 3.11 至 3.14 上运行完整测试，并强制核对前端产物。

- **开源许可**：[MIT](LICENSE) · 前端打包第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
