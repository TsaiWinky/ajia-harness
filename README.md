<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="80" height="80" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  简体中文 | <a href="README.en.md">English</a>
</p>
<p align="center">
  <strong>在 Antigravity 里，让本地 Codex / Claude 替你调研、写代码、跑测试、做审查——<br/>独立工作树隔离，PR 级决策简报，AI 自主 review，风险可控。</strong>
</p>

<p align="center">
  <img src="assets/control-tower.png" alt="Ajia Harness 控制塔：按日期分组的任务历史、快捷搜索与状态筛选" width="100%" />
</p>

<p align="center">
  <img src="assets/decision-brief.png" alt="Ajia Harness PR 风格决策简报：叠层审批印章、执行阶段轴、Token 账本与文件改动统计" width="100%" />
</p>

<p align="center">
  <img src="assets/code-diff.png" alt="Ajia Harness 代码变更视图：单行文件切换条、双栏 50/50 对比与词级差异高亮" width="100%" />
</p>

> [!NOTE]
> 直接调用你本机已登录的官方 `codex` / `claude` CLI——不抽取凭据、不走第三方中转、不绕过厂商服务条款。

---

## 为什么用 Ajia Harness？

作为 Antigravity 原生插件，与 Gemini 探讨方案，按需调度内置三角色——只读 **`researcher`** 摸清代码边界、隔离 **`coder`** 动手实现、只读 **`reviewer`** 客观审查——人工定夺结果可自动同步回 Antigravity 对话继续推进。

- **干活不碰主分支**：每个写代码任务都在独立的 Git Worktree 副本里跑，多任务并行互不打架，没过检查前主分支纹丝不动。
- **给 AI 划清红线**：派活时定好「只准改哪些目录、禁止碰哪些文件」，改越界了自动打回重做，碰到敏感路径自动拦下交给你决定。
- **PR 级透明简报与词级 Diff**：原生嵌入 Antigravity 侧边栏与本地控制塔——支持按日期分组与 `/` 快捷检索；详情页采用 `概览 / 代码变更 / 活动轨迹` 顶置标签，提供单栏/双栏词级差异高亮、命令配对耗时、Token/缓存账本与平滑盖章式审批反馈。
- **改坏了一键反悔**：每一轮自动留好 Git 快照（`R1` / `R2`），返工改歪了点一下就能退回上一轮继续。
- **放权与把关自由切换**：默认 `coder` 通过本地验证和只读 AI 审查后，低风险改动可直接自动合并；涉及受保护路径、高风险改动或显式关闭自动审查时，会在控制塔等你亲自点「批准并合并」或「打回返工」（审批按钮对模型不可见）。

### 设计克制

Ajia Harness 是**按需介入的轻量治理插件**，不是要替代你主界面的重型多 Agent 桌面客户端：

- **平时隐身，不抢入口**：小改动、日常问答或 1～3 个文件的快速修改直接留在 Antigravity 主对话完成；只在多文件重构、跨模型审查或需要隔离防炸的重活时才拉起 Worktree，不为“看起来很忙”白烧订阅额度。
- **零重壳、最小攻击面**：无独立 Electron 外壳、无内嵌浏览器、无公网中继或云端代理，所有调度与审批严格收口在 `127.0.0.1` 本机回环与官方未修改 CLI 中。

---

## 快速开始

> **前提**：本机已安装 **Python 3.11+**（可选 `uv`）、**Git**，以及已登录的官方 **`codex`** 或 **`claude`** CLI。
> 只读调研（`researcher`）、只读审查（`reviewer`）与自动 AI 审查需要 Codex；Claude 支持在隔离工作树中执行写入任务。

### 安装插件

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

安装并启用后，首次使用会自动初始化独立 Python 环境并拉起本机守护进程，无需手动配置。直接在 Antigravity 侧边栏打开 **Ajia Harness**，或在对话中让 Agent 派发调研 / 编码 / 审查任务即可。

### 要求人工确认后再合并

默认 `coder` 会自动审查并合并低风险改动。如果希望某个任务在合并前**必须由你亲自点头**，派单时传 `auto_review: false`：

```json
{"role": "coder", "auto_review": false, "repo_root": "/path/to/repo", "prompt": "为空输入补一项测试"}
```

### 按需自定义

复制 [`agents.example.json`](agents.example.json) 到 `${PLUGIN_DATA}/agents.json` 即可配置自定义模型、仓库级验证命令、增量预检或生命周期钩子；端口与 CLI 路径可通过 `AJIA_HARNESS_PORT`、`CODEX_BIN`、`CLAUDE_BIN` 覆盖。

旧配置若缺少 `researcher` 或 `reviewer`，升级会自动补齐对应角色并保持只读约束，已有角色的自定义模型、提示词与推理强度均会保留。从 `v0.3.2` 升级到 `v0.3.3` 后，请在当前任务结束后重启 daemon 与 MCP 服务，使两侧运行同一版本。

---

## 参考与致谢

Ajia Harness 在设计演进中借鉴并落地了以下优秀开源项目的工程实践：

- **[T3 Code](https://github.com/pingdotgg/t3code)**：Worktree 冷启动预热（`.worktreeinclude` + `on_worktree_create` 自动同步 `.env` 与忽略依赖），以及轮次检查点快照与一键回退。
- **[OpenCode](https://github.com/anomalyco/opencode)**：变更文件增量静态预检（全量测试前秒级拦截语法与 Lint 错误），以及带时间戳与命令耗时的实时活动流。
- **DeepSeek Harness**：每轮 Coder / Reviewer 的 Token 消耗、Prefix Cache 命中率与阶段耗时账本。

---

## 开发与许可

Python 后端代码位于 `ajia_harness/`，MCP App 前端源码位于 `mcp_app/src/`（单文件产物打包至 `web/mcp_app.html`）。根目录的 `server.py`、`daemon.py` 和 `ctl.py` 分别用于启动 MCP 服务、启动后台守护进程与管理任务。

- **测试**：`pytest -v` · `node web/tests/goals_inline.cjs`
- **构建前端**：`cd mcp_app && pnpm install --ignore-scripts && node build.mjs`
- **开源许可**：[MIT](LICENSE) · 前端打包第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
