<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="80" height="80" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  简体中文 | <a href="README.en.md">English</a>
</p>
<p align="center">
  <strong>在 Antigravity 里，让本地 Codex / Claude 替你写代码、跑测试、做审查——<br/>AI 自主 review，进度可盯，风险可控。</strong>
</p>

<p align="center">
  <img src="assets/control-tower.gif" alt="Ajia Harness 控制塔状态流转演示" width="100%" />
</p>

<p align="center">
  <img src="assets/decision-brief.gif" alt="Ajia Harness 决策简报全阶段演进演示" width="100%" />
</p>

<p align="center">
  <img src="assets/approve-sync.gif" alt="Ajia Harness 批准后自动同步 Antigravity 对话继续推进演示" width="100%" />
</p>

> [!NOTE]
> 直接调用你本机已登录的官方 `codex` / `claude` CLI——不抽取凭据、不走第三方中转、不绕过厂商服务条款。

---

## 为什么用 Ajia Harness？

作为 Antigravity 原生插件，与 Gemini 探讨方案，交给 Codex / Claude 编码（Codex 兼任只读 reviewer），人工核验结果可自动同步回 Antigravity 继续推进。

- **干活不碰主分支**：每个写代码任务都在独立的 Git Worktree 副本里跑，多任务并行互不打架，没过检查前主分支纹丝不动。
- **给 AI 划清红线**：派活时定好「只准改哪些目录、禁止碰哪些文件」，改越界了自动打回重做，碰到敏感路径自动拦下交给你决定。
- **全程透明，不再干等黑盒**：原生嵌入 Antigravity 侧边栏与控制塔，实时看到 AI 正在读/改哪个文件、预检和测试跑过没、每轮花了多少 Token 和缓存命中率。
- **改坏了一键反悔**：每一轮自动留好 Git 快照（`R1`/`R2`），返工改歪了点一下就能退回上一轮继续。
- **放权与把关自由切换**：默认 `coder` 通过本地验证和只读 AI 审查后，低风险改动可直接自动合并；涉及受保护路径、高风险改动或显式关闭自动审查时，会在控制塔等你亲自点「批准并合并」或「打回返工」（审批按钮对模型不可见）。

### 设计克制

Ajia Harness 是**按需介入的轻量治理插件**，不是要替代你主界面的重型多 Agent 桌面客户端：

- **平时隐身，不抢入口**：小改动、日常问答或 1～3 个文件的快速修改直接留在 Antigravity 主对话完成；只在多文件重构、跨模型审查或需要隔离防炸的重活时才拉起 Worktree，不为“看起来很忙”白烧订阅额度。
- **零重壳、最小攻击面**：无独立 Electron 外壳、无内嵌浏览器、无公网中继或云端代理，所有调度与审批严格收口在 `127.0.0.1` 本机回环与官方未修改 CLI 中。

---

## 快速开始

> **前提**：本机已安装 **Python 3.11+**（可选 `uv`）、**Git**，以及已登录的官方 **`codex`** 或 **`claude`** CLI。
> 只读审查与自动 AI 审查需要 Codex；Claude 支持在隔离工作树中执行写入任务。

### 安装插件

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

安装并启用后，首次使用会自动初始化独立 Python 环境并拉起本机守护进程，无需手动配置。直接在 Antigravity 侧边栏打开 **Ajia Harness**，或在对话中让 Agent 派发编码/审查任务即可。

### 要求人工确认后再合并

默认 `coder` 会自动审查并合并低风险改动。如果希望某个任务在合并前**必须由你亲自点头**，派单时传 `auto_review: false`：

```json
{"role": "coder", "auto_review": false, "repo_root": "/path/to/repo", "prompt": "为空输入补一项测试"}
```

### 按需自定义

复制 [`agents.example.json`](agents.example.json) 到 `${PLUGIN_DATA}/agents.json` 即可配置自定义模型、仓库级验证命令、增量预检或生命周期钩子；端口与 CLI 路径可通过 `AJIA_HARNESS_PORT`、`CODEX_BIN`、`CLAUDE_BIN` 覆盖。

旧配置若缺少 `researcher` 或 `reviewer`，升级会补上缺少的角色。已有角色保留自定义模型、提示词和推理强度，这两个内置角色始终只读。从 0.3.2 升级后，请在当前任务结束后重启 daemon 和 MCP 服务，使两者使用相同版本。

---

## 参考与致谢

Ajia Harness 在设计演进中借鉴并落地了以下优秀开源项目的工程实践：

- **[T3 Code](https://github.com/pingdotgg/t3code)**：Worktree 冷启动预热（`.worktreeinclude` + `on_worktree_create` 自动同步 `.env` 与忽略依赖），以及轮次检查点快照与一键回退。
- **[OpenCode](https://github.com/anomalyco/opencode)**：变更文件增量静态预检（全量测试前秒级拦截语法与 Lint 错误），以及带时间戳的直播级实时活动流。
- **DeepSeek Harness**：每轮 Coder / Reviewer 的 Token 消耗、Prefix Cache 命中率与阶段耗时账本。

---

## 开发与许可

Python 后端代码位于 `ajia_harness/`。根目录的 `server.py`、`daemon.py` 和 `ctl.py` 分别用于启动 MCP 服务、启动后台进程和管理任务。

- **测试**：`pytest -v` · `node web/tests/goals_inline.cjs`
- **构建前端**：`cd mcp_app && pnpm install --ignore-scripts && node build.mjs`
- **开源许可**：[MIT](LICENSE) · 前端打包第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
