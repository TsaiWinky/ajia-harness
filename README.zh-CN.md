<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="76" height="76" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  <a href="README.md">English</a> | 简体中文
</p>

<p align="center">
  <strong>面向 Google Antigravity 的确定性 CLI Agent Harness 与人工审批门禁。</strong><br/>
  Worktree 隔离 · 施工契约护栏 · 对抗式审查 · 原生 MCP App 控制塔
</p>

<p align="center">
  <img src="assets/demo.gif" alt="Ajia Harness 控制塔与决策简报演示" width="100%" />
</p>

---

## 核心优势

- **厂商合规直调**：直接调度本机官方 `codex` / `claude` CLI 与自有登录态，不提取凭据、不中转代理、不绕过服务条款。
- **主工作区零污染**：每个写入任务独占 `git worktree`，批准合入前零改动主分支。
- **确定性契约护栏**：宿主机强校验 `allowed_paths`、`forbidden_paths` 与受信任 `verify_commands`，越界自动返工。
- **协议级审批隔离**：仅监听本机回环 + 模型不可见的 `visibility: ["app"]` 工具 + `0600` `approval.token`，阻断自批合并与参数注入。
- **安装即用**：首次启动自动引导虚拟环境并拉起守护进程，零外部遥测。

---

## 核心特性与设计借鉴

- **Worktree 冷启动预热** *（借鉴 [T3 Code](https://github.com/pingdotgg/t3code)）*：`.worktreeinclude` + `on_worktree_create` 自动同步 `.env` 与忽略依赖。
- **轮次检查点回退** *（借鉴 [T3 Code](https://github.com/pingdotgg/t3code)）*：私有 Git 引用快照（`refs/ajia-checkpoints/...`），改歪一键回退。
- **增量静态预检** *（借鉴 [OpenCode](https://github.com/anomalyco/opencode)）*：变更文件秒级诊断（`py_compile` / `ruff` / `tsc`），低级错误前置拦截。
- **实时活动流** *（借鉴 [OpenCode](https://github.com/anomalyco/opencode)）*：带时间戳的读/写/命令/审查轨迹，告别长任务黑盒等待。
- **Token 与缓存账本** *（借鉴 DeepSeek Harness）*：按轮次记录 Coder/Reviewer Token、Prefix Cache 命中率与阶段耗时。
- **左移质量流水线**：路径检查 → Hooks → 增量预检 → Git 提交钩子预检 → 宿主机验证 → 只读 AI Reviewer → 人工门禁。

---

## 快速开始

**前置条件**：Python 3.11+（可选 `uv`）· Git · 已登录的 `codex` 或 `claude` CLI

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

**按需自定义**：复制 [`agents.example.json`](agents.example.json) 到 `${PLUGIN_DATA}/agents.json` 配置自定义模型、`repo_verify_commands`、`repo_prechecks` 或 Hooks；端口与 CLI 路径支持 `AJIA_HARNESS_PORT`、`CODEX_BIN`、`CLAUDE_BIN`。

---

## 开发与许可

- **测试**：`pytest -v` · `node web/tests/goals_inline.cjs`
- **构建前端**：`cd mcp_app && pnpm install --ignore-scripts && node build.mjs`
- **许可**：[MIT](LICENSE) · 前端打包第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
