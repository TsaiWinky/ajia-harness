<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="84" height="84" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  <a href="README.md">English</a> | 简体中文
</p>

<p align="center">
  <strong>面向 Google Antigravity 的确定性 CLI Agent Harness 与人工审批门禁。</strong><br/>
  在隔离的 Git Worktree 中编排本地 <code>codex</code> 与 <code>claude</code> CLI，内置施工契约护栏、左移验证流水线、对抗式只读审查与原生 MCP App 控制塔。
</p>

---

## 为什么选择 Ajia Harness？

Ajia Harness 不重复造单模型 Agent Loop，而是作为套在本地 Coding CLI 之外的**确定性执行与治理控制层**，把概率性代码生成约束在可验证、可回滚、有边界的工程闭环里：

- **主工作区零污染**：每个写入任务在独立 `git worktree` 中执行，通过验证并经你批准前不会改动当前分支任何文件。
- **确定性施工契约护栏**：强制校验 `allowed_paths`、`forbidden_paths` 与宿主机受信任的 `verify_commands`。越界改动自动打回返工，敏感/受保护路径强制升级人工定夺。
- **协议级人机审批隔离**：MCP App 中的批准、拒绝、返工与回滚均走 `visibility: ["app"]` 专用工具（对模型完全不可见），并由服务端校验本机 `0600` 权限的 `approval.token`，**模型物理上无法自批合并**。
- **Antigravity 原生体验 + 独立浏览器双端统一**：原生接入侧边栏（`aux_pane`）与全屏控制塔（`global`），支持一键跳转源码与附带上下文到对话，同时可直接通过本机浏览器访问（`http://127.0.0.1:18923`）。
- **安装即用，零手工运维**：首次启动自动在 `${PLUGIN_DATA}/.venv` 初始化 Python 环境并自动拉起本机守护进程。

---

## 功能截图

### 控制塔（Control Tower）— 多任务并行编排一目了然
集中管理并行执行的 `codex` / `claude` 任务，按「待定夺 / 执行中 / 已完成」分组，高亮展示升级人工的原因，支持一键查看任务简报。

![Ajia Harness 控制塔](assets/screenshots/control-tower.png)

### 决策简报（Decision Brief）— 实时活动流、Token 账本、流水线与人工门禁
一屏查看运行中实时活动流、每轮 Token 与缓存命中率、全链路阶段流水线（`派单 → Coder → 增量静态预检 → 验证 → Reviewer → 人工定夺`）、历史轮次检查点（`R1` / `R2`）与按文件懒加载 Diff，一键批准 Squash 合入或带反馈打回返工。

![Ajia Harness 决策简报](assets/screenshots/decision-brief.png)

---

## 核心特性与设计借鉴

在严格施工契约与原生 MCP App 审批门禁之上，Ajia Harness 吸收并落地了社区优秀 Coding Agent 的工程实践：

- **Worktree 冷启动预热** *（借鉴自 [T3 Code](https://github.com/pingdotgg/t3code)）*：支持 `.worktreeinclude` 与受信任的 `on_worktree_create` 钩子，建完隔离工作树后自动复制或软链 `.env`、本地配置、`node_modules` 等被 Git 忽略的依赖文件。
- **轮次检查点与一键回退** *（借鉴自 [T3 Code](https://github.com/pingdotgg/t3code)）*：每轮结果自动保存在私有 Git 引用 `refs/ajia-checkpoints/<task_id>/r<N>`；返工改歪时可一键回退到任意历史轮次重新返工或重新待批。
- **变更文件增量静态预检** *（借鉴自 [OpenCode](https://github.com/anomalyco/opencode)）*：在昂贵的全量测试与 AI 审查前，仅针对本轮变更文件秒级运行静态诊断（如 `py_compile`、`ruff`、`tsc`），低级错误秒级拦截并自动返工。
- **直播级实时活动流** *（借鉴自 [OpenCode](https://github.com/anomalyco/opencode)）*：实时提炼并展示 Agent 正在读取、编辑、执行命令与审查的关键动作及时间戳，告别长任务黑盒等待。
- **Token / 缓存命中率 / 耗时账本** *（借鉴自 DeepSeek Harness）*：按轮次记录并展示 Coder 与 Reviewer 的输入/缓存/输出 Token、Prefix Cache 命中率及阶段耗时，让每次返工成本透明可量化。
- **完整左移质量流水线**：静态路径检查 → 生命周期 Hooks → 增量静态预检 → Git 提交钩子预检（`pre-commit` / `commit-msg`）→ 宿主机验证 → 对抗式只读 AI Reviewer → 人工审批门禁。

---

## 快速开始

### 前置条件
- **Python 3.11+**（推荐安装 `uv` 加速首次引导）与 **Git**
- 至少安装并登录一个本地 Coding CLI：`codex` 或 `claude`

### 在 Antigravity 中安装

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

启用插件后，在 Antigravity 侧边栏打开 **Ajia Harness** 控制塔，或直接在对话中派发多文件编码 / 代码审查任务即可使用。

### 按需自定义

如需自定义模型预设、仓库级 `repo_verify_commands` / `repo_prechecks`、生命周期 `hooks` 或 `.worktreeinclude` 规则，将 [`agents.example.json`](agents.example.json) 复制到 `${PLUGIN_DATA}/agents.json`（或通过 `CLI_ROLES_FILE` 指定）即可。如需修改默认端口（`18923`）或 CLI 路径，可按需设置 `AJIA_HARNESS_PORT`、`CODEX_BIN`、`CLAUDE_BIN`。

---

## 安全与开发

- **本机回环 + 强鉴权**：Mode B 守护进程仅监听 localhost，所有审批与回滚接口均强制校验 `approval.token` 或 `HttpOnly` 会话（浏览器可通过 `/approval-login` 或 `python3 ctl.py dashboard-url` 登录）。
- **运行测试**：`pytest -v`（后端）与 `node web/tests/goals_inline.cjs`（前端）。
- **重新构建前端单文件**：`cd mcp_app && pnpm install --ignore-scripts && node build.mjs`。

## 开源许可

[MIT](LICENSE) — 前端单文件打包产物中包含的第三方依赖许可与版权声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
