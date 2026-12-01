# Ajia Harness

English | [简体中文](README.zh-CN.md)

**Plan/Build contract-enforced local CLI agent harness for Google Antigravity**, with Git worktree isolation, incremental static prechecks, host verification, adversarial read-only review, round checkpoints & rollback, and a native **Antigravity MCP App Control Tower & Human Approval Gate**.

## Highlights

- **Git Worktree Isolation**: Every write task (`role="coder"`) executes inside an isolated `git worktree` (with optional `.worktreeinclude` bootstrap), keeping your main working tree clean until merge.
- **Plan/Build Contract Guardrails**: Enforce `allowed_paths`, `forbidden_paths`, and trusted host `verify_commands`. Out-of-bounds edits trigger automatic rework; protected paths escalate to human approval.
- **Shift-Left Quality Pipeline**:
  1. Static path contract check
  2. Lifecycle hooks (`on_worktree_create`, `on_before_review`, `on_waiting_approval`, `on_after_merge`)
  3. Incremental static prechecks (`repo_prechecks`)
  4. Git commit hook preflight (`pre-commit`, `prepare-commit-msg`, `commit-msg`)
  5. Trusted host verification (`verify_commands`)
  6. Adversarial read-only AI reviewer (`role="reviewer"`)
- **Round Checkpoints & One-Click Rollback**: Every round is snapshotted under private Git refs (`refs/ajia-checkpoints/<task_id>/r<N>`), enabling instant rollback to any prior round for rework or approval.
- **Native Antigravity MCP App + Security Isolation**:
  - Ships a single-file MCP App (`ui://ajia-harness/app.html`) that opens in Antigravity's side pane (`aux_pane`) and full-page sidebar (`global`), and also serves as the standalone localhost web UI (`http://127.0.0.1:18923`).
  - Human merge/reject/rework/rollback actions run exclusively through `visibility: ["app"]` tools (`app_*`, invisible to the model), enforcing the invariant that **the model cannot self-approve merges**.

## Prerequisites

- **Python 3.11+** (`uv` recommended for fast first-run bootstrap; falls back to `python3 -m venv` automatically)
- **Git** (target workspaces for write tasks must be Git repositories with at least one commit)
- At least one local coding CLI installed and authenticated:
  - **Codex CLI** (`codex` on `PATH`, or override via `CODEX_BIN`)
  - **Claude Code CLI** (`claude` on `PATH`, or override via `CLAUDE_BIN`)

## Installation

### As an Antigravity Plugin

Install directly from GitHub via the Antigravity CLI:

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

Or install from a local clone:

```bash
git clone https://github.com/TsaiWinky/ajia-harness.git
agy plugin install ./ajia-harness
```

Once enabled in Antigravity:
- `bin/start-mcp.sh` automatically bootstraps a persistent Python environment under `${PLUGIN_DATA}/.venv` on first launch.
- The MCP server runs in Mode B (`--mode b --cli-only --auto-start-daemon`) and automatically starts the localhost daemon (`127.0.0.1:18923`).
- Runtime state, logs, and worktrees are stored under `${PLUGIN_DATA}` so plugin updates preserve your state.

## Configuration

Copy [`agents.example.json`](agents.example.json) to `${PLUGIN_DATA}/agents.json` (or set `CLI_ROLES_FILE=/path/to/agents.json`) to customize:

- **`roles`**: Preset agent (`codex` / `claude`), optional `model`, `sandbox`, `effort`, `timeout_sec`, and `prompt_prefix`.
- **`review_policy`**: `max_auto_rework`, `max_changed_files`, `max_diff_lines`, `protected_paths`, `allow_deletions`, `require_tests_passed`, and per-repo trusted `repo_verify_commands`.
- **`prechecks` / `repo_prechecks`**: Fast incremental diagnostics (e.g., `py_compile`, linters) with `on_fail` set to `auto_rework`, `escalate`, or `warn`.
- **`hooks` / `repo_hooks`**: Trusted lifecycle commands invoked at `on_worktree_create`, `on_before_review`, `on_waiting_approval`, and `on_after_merge`.
- **`repo_worktree_include`**: Trusted `.worktreeinclude` rules for copying or symlinking git-ignored local files into isolated worktrees.

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `AJIA_HARNESS_DATA_DIR` | Plugin/repo root | Persistent directory for `runtime/`, `logs/`, and custom `agents.json` (set to `${PLUGIN_DATA}` by `mcp_config.json`) |
| `AJIA_HARNESS_URL` | `http://127.0.0.1:18923` | Localhost Mode B daemon URL |
| `AJIA_HARNESS_PORT` | `18923` | Daemon listen port (localhost-only) |
| `AJIA_HARNESS_APPROVAL_TOKEN` | Random per start | Override local web UI approval token (written to `runtime/approval.token` with `0600`) |
| `CLI_ROLES_FILE` | `${AJIA_HARNESS_DATA_DIR}/agents.json` or repo `agents.json` | Custom trusted roles/policy configuration path |
| `CODEX_BIN` | Auto-detected (`codex`) | Path to Codex CLI binary |
| `CLAUDE_BIN` | `claude` | Path to Claude Code CLI binary |
| `AJIA_HARNESS_APP_HTML` | `web/mcp_app.html` | Override MCP App HTML path during UI development |

## Security Model

- **Localhost-only daemon**: `daemon.py` refuses to bind non-localhost addresses (`127.0.0.1`, `localhost`, `::1`).
- **Model cannot self-approve**: All human merge/reject/rollback controls in the MCP App are `visibility: ["app"]` tools hidden from the LLM; the standalone browser fallback requires a local `approval.token` session.
- **Trusted configuration boundary**: Host `verify_commands`, `prechecks`, `hooks`, and `repo_worktree_include` can only be configured in the host's trusted `agents.json`, never injected by an untrusted MCP task payload.

## Local CLI & Development

Manage the Mode B daemon manually if needed:

```bash
python3 ctl.py daemon-start
python3 ctl.py daemon-status
python3 ctl.py dashboard-url
python3 ctl.py prune
python3 ctl.py daemon-stop
```

Run the backend test suite:

```bash
pytest -v
```

Rebuild the single-file MCP App bundle (`web/mcp_app.html`) after editing `mcp_app/src/`:

```bash
cd mcp_app && pnpm install --ignore-scripts && node build.mjs
```

## License

[MIT](LICENSE). Third-party notices for bundled frontend dependencies are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
