<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="84" height="84" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  English | <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <strong>A deterministic CLI agent harness &amp; human approval gate for Google Antigravity.</strong><br/>
  Orchestrate local <code>codex</code> &amp; <code>claude</code> CLIs in isolated Git worktrees with contract guardrails, shift-left verification, adversarial review, and a native MCP App Control Tower.
</p>

---

## Why Ajia Harness?

Instead of rebuilding another single-model agent loop, **Ajia Harness** is the **deterministic execution and governance layer** around your existing coding CLIs inside Antigravity:

- **Zero pollution of your working tree**: Every write task runs inside an isolated `git worktree`; nothing touches your active branch until checks pass and you approve the merge.
- **Hard engineering guardrails**: Enforce `allowed_paths`, `forbidden_paths`, and host-trusted `verify_commands`. Out-of-bounds edits trigger automatic rework; sensitive or protected paths escalate to you.
- **Protocol-level human approval gate**: All merge, reject, rework, and rollback actions in the MCP App run through `visibility: ["app"]` tools hidden from the LLM and authenticated with a local `0600` `approval.token`—**the model physically cannot self-approve merges**.
- **Built for Antigravity, works in any browser**: Opens natively in Antigravity's side pane (`aux_pane`) and sidebar (`global`) with one-click jump-to-file and context attachment, while also serving as a standalone localhost dashboard (`http://127.0.0.1:18923`).
- **Zero-config plugin lifecycle**: Auto-bootstraps its Python environment under `${PLUGIN_DATA}/.venv` and auto-starts the localhost daemon on first use.

---

## Feature Showcase

### Control Tower — Multi-Task Orchestration at a Glance
Track parallel `codex` and `claude` tasks across `Waiting for Approval`, `Running`, and `Completed` states, with prominent escalation reasons and one-click task inspection.

![Ajia Harness Control Tower](assets/screenshots/control-tower.png)

### Decision Brief — Live Activity, Token Ledger, Pipeline & Approval Gate
Inspect real-time agent activity, per-round token & cache-hit metrics, connected stage progress (`Coder → Prechecks → Verification → Reviewer → Human Gate`), round checkpoints (`R1`/`R2`), and lazy-loaded per-file diffs before approving a clean squash merge.

![Ajia Harness Decision Brief](assets/screenshots/decision-brief.png)

---

## Key Features & Design Inspirations

Ajia Harness combines a strict Plan/Build contract engine with battle-tested patterns inspired by the broader coding-agent ecosystem:

- **Worktree Cold-Start Bootstrap** *(inspired by [T3 Code](https://github.com/pingdotgg/t3code))*: Supports `.worktreeinclude` and trusted `on_worktree_create` hooks so git-ignored local files (`.env`, local configs, `node_modules`) are copied or symlinked into isolated worktrees automatically.
- **Round Checkpoints & One-Click Rollback** *(inspired by [T3 Code](https://github.com/pingdotgg/t3code))*: Every round is snapshotted under private Git refs (`refs/ajia-checkpoints/<task_id>/r<N>`). If a rework goes off track, restore any prior round in one click to rework again or re-issue an approval.
- **Incremental Static Prechecks** *(inspired by [OpenCode](https://github.com/anomalyco/opencode))*: Runs fast, changed-file-only diagnostics (e.g. `py_compile`, `ruff`, `tsc`) before expensive full test suites and AI review, catching trivial errors in seconds and triggering automatic rework.
- **Live Activity Stream** *(inspired by [OpenCode](https://github.com/anomalyco/opencode))*: Streams structured, human-readable agent actions (reads, edits, commands, review steps) with timestamps so long-running tasks are never a black box.
- **Token, Cache Hit Rate & Duration Ledger** *(inspired by DeepSeek Harness)*: Persists per-round Coder & Reviewer input/cached/output tokens, prefix cache hit rates, and stage durations directly in the Decision Brief.
- **Shift-Left Quality Pipeline**: Static path checks → Lifecycle hooks → Incremental prechecks → Git commit hook preflight (`pre-commit` / `commit-msg`) → Host `verify_commands` → Adversarial read-only AI Reviewer → Human Approval Gate.

---

## Quick Start

### Prerequisites
- **Python 3.11+** (`uv` recommended for faster first-run bootstrap) & **Git**
- At least one local coding CLI installed and logged in: `codex` or `claude`

### Install in Antigravity

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

That's it—once enabled, open **Ajia Harness** from the Antigravity sidebar or ask the agent to dispatch a coding/review task.

### Optional Customization

Copy [`agents.example.json`](agents.example.json) to `${PLUGIN_DATA}/agents.json` (or point `CLI_ROLES_FILE` to it) to configure custom CLI models, per-repo `repo_verify_commands`, `repo_prechecks`, lifecycle `hooks`, or `.worktreeinclude` rules. Set `AJIA_HARNESS_PORT` if you need a port other than `18923`, or `CODEX_BIN` / `CLAUDE_BIN` if your CLI binaries are not on `PATH`.

---

## Security & Development

- **Localhost-only & token-authenticated**: The Mode B daemon only binds loopback addresses and enforces `approval.token` / `HttpOnly` session cookies (`python3 ctl.py dashboard-url` or `/approval-login`) on all approval and rollback endpoints.
- **Run tests**: `pytest -v` (backend) and `node web/tests/goals_inline.cjs` (UI).
- **Rebuild MCP App**: `cd mcp_app && pnpm install --ignore-scripts && node build.mjs`.

## License

[MIT](LICENSE) — Third-party notices for bundled frontend dependencies are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
