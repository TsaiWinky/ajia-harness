<p align="center">
  <img src="assets/logo.svg" alt="Ajia Harness Logo" width="80" height="80" />
</p>

<h1 align="center">Ajia Harness</h1>

<p align="center">
  <a href="README.md">简体中文</a> | English
</p>

<p align="center">
  <strong>Let local Codex / Claude write code, run tests, and review changes right inside Antigravity—<br/>autonomous AI review, full visibility, controlled risk.</strong>
</p>

<p align="center">
  <img src="assets/control-tower.gif" alt="Ajia Harness Control Tower live state transitions" width="100%" />
</p>

<p align="center">
  <img src="assets/decision-brief.gif" alt="Ajia Harness Decision Brief stage progression" width="100%" />
</p>

<p align="center">
  <img src="assets/approve-sync.gif" alt="Ajia Harness approval automatically syncing back to Antigravity chat" width="100%" />
</p>

> [!NOTE]
> Invokes your locally authenticated official `codex` / `claude` CLIs directly—no credential extraction, no third-party relay, no ToS bypass.

---

## Why Ajia Harness?

As a native Antigravity plugin, you plan with Gemini, delegate coding to Codex / Claude (with Codex as the read-only reviewer), and your approval decisions automatically sync back to Antigravity so the conversation keeps moving.

- **Your main branch stays clean**: Every write task runs in its own isolated Git worktree, so parallel tasks never collide and your active branch stays untouched until merge.
- **Clear boundaries for AI**: Set allowed and forbidden paths up front—out-of-bounds edits auto-rework, and sensitive files pause for your sign-off.
- **Full visibility, no black box**: Native Antigravity side pane & Control Tower stream live agent actions, check results, stage timestamps, token usage, and cache hit rates.
- **One-click undo per round**: Every round is saved as a Git checkpoint (`R1`/`R2`); if a rework goes sideways, roll back to a previous round in one click.
- **Auto-merge when safe, human gate when it matters**: Low-risk `coder` changes that pass local checks and read-only AI review can auto-merge; protected paths, escalations, or tasks with `auto_review: false` wait for you in the Control Tower (merge controls are hidden from the model).

### Design Restraint

Ajia Harness is a **lightweight, on-demand governance plugin**, not a heavy standalone multi-agent desktop shell trying to replace your IDE:

- **Invisible until needed**: Quick questions, small edits, and 1–3 file changes stay right in your main Antigravity chat—no unnecessary worktrees or wasted subscription quota. Dispatch only when a task actually needs isolation, cross-model review, or contract guardrails.
- **Minimal footprint & attack surface**: No standalone Electron shell, no embedded browser, and no cloud relay—everything stays strictly on `127.0.0.1` loopback using your unmodified official CLIs.

---

## Quick Start

> **Prerequisites**: **Python 3.11+** (`uv` optional), **Git**, and an authenticated official **`codex`** or **`claude`** CLI.
> Read-only tasks and automatic AI review require Codex; Claude supports write tasks inside isolated worktrees.

### Install Plugin

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

On first launch, the plugin automatically bootstraps an isolated Python environment and starts its localhost daemon. Open **Ajia Harness** from the Antigravity sidebar or ask your agent to dispatch a coding/review task.

### Require Human Approval Before Merge

By default, `coder` runs automatic review and can merge eligible low-risk edits. Pass `auto_review: false` to always review and approve manually:

```json
{"role": "coder", "auto_review": false, "repo_root": "/path/to/repo", "prompt": "Add a test for empty input"}
```

### Optional Customization

Copy [`agents.example.json`](agents.example.json) to `${PLUGIN_DATA}/agents.json` to customize models, per-repo verification commands, incremental prechecks, or lifecycle hooks. Override port/binary defaults via `AJIA_HARNESS_PORT`, `CODEX_BIN`, or `CLAUDE_BIN`.

Upgrades supply the built-in `researcher` or `reviewer` role when either is missing from an older configuration. Existing role presets keep their model, prompt and reasoning effort. Both built-in roles always run read-only. When upgrading from 0.3.2, let active tasks finish and restart the daemon and MCP server so both run the same version.

---

## References & Acknowledgements

Ajia Harness draws inspiration from and builds upon ideas pioneered by the coding-agent community:

- **[T3 Code](https://github.com/pingdotgg/t3code)**: Worktree cold-start bootstrap (`.worktreeinclude` + `on_worktree_create` hooks for `.env` and ignored dependencies) and per-round checkpoints with one-click rollback.
- **[OpenCode](https://github.com/anomalyco/opencode)**: Fast changed-file incremental static prechecks before full test suites, plus real-time timestamped live activity streams.
- **DeepSeek Harness**: Per-round Coder/Reviewer token usage, prefix cache hit rate, and stage duration ledger.

---

## Development & License

The Python backend lives in `ajia_harness/`. At the repository root, `server.py` starts the MCP server, `daemon.py` starts the task daemon, and `ctl.py` manages the daemon and its tasks.

- **Tests**: `pytest -v` · `node web/tests/goals_inline.cjs`
- **Build UI**: `cd mcp_app && pnpm install --ignore-scripts && node build.mjs`
- **License**: [MIT](LICENSE) · Third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
