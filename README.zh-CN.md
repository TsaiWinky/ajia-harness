<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="80" height="80" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  <a href="README.md">English</a> | 简体中文
</p>

<p align="center">
  <strong>面向 Google Antigravity 的确定性 CLI Agent Harness 与人工审批门禁。</strong><br/>
  Worktree 隔离 · 施工契约护栏 · 对抗式审查 · 原生 MCP App 控制塔
</p>

---

## 核心优势

- **厂商合规直调**：直接调用本机官方 `codex` / `claude` CLI 与自有登录态——不提取凭据、不中转代理、不绕过模型厂商服务条款。
- **主工作区零污染**：每个写入任务独占 `git worktree`，批准合入前零改动主分支。
- **确定性契约护栏**：宿主机强校验 `allowed_paths`、`forbidden_paths` 与受信任 `verify_commands`，越界自动返工。
- **协议级审批隔离**：`visibility: ["app"]` 专用工具 + `0600` `approval.token`，模型物理上无法自批合并。
- **纯本机 · 安装即用**：仅监听 `127.0.0.1`，零外部遥测，首次启动自动引导虚拟环境并拉起守护进程。

---

## 界面一览

### 控制塔（Control Tower）
并行任务总览 · 升级原因高亮 · 一键进入简报。

![Ajia Harness 控制塔](assets/screenshots/control-tower.png)

### 决策简报（Decision Brief）
实时活动流 · Token 与缓存命中率账本 · 阶段流水线 · 轮次检查点（`R1`/`R2`）· 按文件懒加载 Diff · 人工合入门禁。

![Ajia Harness 决策简报](assets/screenshots/decision-brief.png)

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

**按需自定义**：复制 [`agents.example.json`](agents.example.json) 到 `${PLUGIN_DATA}/agents.json` 即可配置自定义模型、`repo_verify_commands`、`repo_prechecks` 与 Hooks；端口和 CLI 路径支持 `AJIA_HARNESS_PORT`、`CODEX_BIN`、`CLAUDE_BIN`。

---

## 合规与安全

- **官方原生 CLI 合规**：仅调度本机官方 `codex` / `claude` 可执行程序，无凭据窃取、无鉴权伪造、无第三方流量转发。
- **严格本机安全边界**：Daemon 仅绑定回环地址（`127.0.0.1` / `::1`），审批与回滚全接口强制校验 `approval.token` / `HttpOnly` 会话。
- **受信任配置隔离**：宿主机验证命令、预检与 Hooks 仅从本机受信任 `agents.json` 读取，阻断提示词或 MCP 参数注入执行。

## 开发与许可

- **测试**：`pytest -v` · `node web/tests/goals_inline.cjs`
- **构建前端**：`cd mcp_app && pnpm install --ignore-scripts && node build.mjs`
- **许可**：[MIT](LICENSE) · 前端打包第三方声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
