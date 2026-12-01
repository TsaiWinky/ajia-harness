<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="80" height="80" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  English | <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <strong>Deterministic CLI Agent Harness &amp; Human Approval Gate for Google Antigravity.</strong><br/>
  Worktree isolation · Contract guardrails · Adversarial review · Native MCP App Control Tower
</p>

---

## Why Ajia Harness?

- **Official-CLI Compliant**: Invokes local `codex` & `claude` CLIs directly with your own login—no credential scraping, no third-party relay, no ToS bypass.
- **Worktree Isolation**: One `git worktree` per write task—zero pollution to your active branch before approval.
- **Contract Guardrails**: Host-enforced `allowed_paths`, `forbidden_paths`, and trusted `verify_commands`—auto-rework on violations.
- **Human-Only Merge Gate**: `visibility: ["app"]` tools + `0600` `approval.token`—the model physically cannot self-approve.
- **Local-First & Zero-Config**: Loopback-only daemon (`127.0.0.1`), zero telemetry, auto-bootstrapped venv & daemon.

---

## Showcase

### Control Tower
Parallel task status, escalation reasons, one-click inspection.

![Ajia Harness Control Tower](assets/screenshots/control-tower.png)

### Decision Brief
Live activity rail · Token & cache ledger · Stage pipeline · Round checkpoints (`R1`/`R2`) · Lazy file diffs · Human merge gate.

![Ajia Harness Decision Brief](assets/screenshots/decision-brief.png)

---

## Key Features & Inspirations

- **Worktree Bootstrap** *(inspired by [T3 Code](https://github.com/pingdotgg/t3code))*: `.worktreeinclude` + `on_worktree_create` hooks for `.env` & ignored deps.
- **Round Checkpoints** *(inspired by [T3 Code](https://github.com/pingdotgg/t3code))*: Private Git ref snapshots (`refs/ajia-checkpoints/...`) with one-click rollback.
- **Incremental Prechecks** *(inspired by [OpenCode](https://github.com/anomalyco/opencode))*: Changed-file-only static checks (`py_compile`, `ruff`, `tsc`) before full tests.
- **Live Activity Stream** *(inspired by [OpenCode](https://github.com/anomalyco/opencode))*: Real-time timestamped reads, edits, commands, and review steps.
- **Token & Cache Ledger** *(inspired by DeepSeek Harness)*: Per-round Coder/Reviewer token usage, cache hit rate, and stage duration.
- **Shift-Left Pipeline**: Path check → Hooks → Prechecks → Git commit hook preflight → Host verify → Read-only AI Reviewer → Human Gate.

---

## Quick Start

**Requirements**: Python 3.11+ (`uv` optional) · Git · Authenticated `codex` or `claude` CLI

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

**Optional customization**: Copy [`agents.example.json`](agents.example.json) to `${PLUGIN_DATA}/agents.json` for custom models, `repo_verify_commands`, `repo_prechecks`, or hooks. Override defaults via `AJIA_HARNESS_PORT`, `CODEX_BIN`, or `CLAUDE_BIN`.

---

## Security & Compliance

- **First-party CLI execution**: Runs official `codex` / `claude` binaries locally; no token harvesting, no OAuth/API spoofing, no external proxy.
- **Strict localhost boundary**: Daemon binds loopback only (`127.0.0.1` / `::1`) with `approval.token` & `HttpOnly` session auth on all approval/rollback routes.
- **Trusted host config**: Verification commands, prechecks, and hooks live only in host-owned `agents.json`—never injectable by prompts or MCP payloads.

## Development & License

- **Tests**: `pytest -v` · `node web/tests/goals_inline.cjs`
- **Build UI**: `cd mcp_app && pnpm install --ignore-scripts && node build.mjs`
- **License**: [MIT](LICENSE) · Bundled frontend notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
