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
  <sub><a href="README.md">简体中文</a> · English</sub>
</p>

<h2 align="center">Local multi-agent governance inside Antigravity.</h2>

<p align="center">
  Open source. Bring your own official <code>codex</code> and <code>claude</code> CLIs. Plan with Gemini, delegate research, coding, and review to isolated Git worktrees—<br/>with autonomous AI review, full visibility, and one-click sign-off right in the side pane.
</p>

<h3 align="center"><a href="#quick-start"><ins>Install Plugin</ins></a> &nbsp;·&nbsp; <a href="#features"><ins>Explore features →</ins></a></h3>

<p align="center">
  <img src="assets/control-tower-overview.png" alt="Ajia Harness dark-mode Control Tower showing pending approvals, active Coder and Reviewer tasks, and date-grouped history" width="960" />
</p>

> [!NOTE]
> Invokes your locally authenticated official `codex` / `claude` CLIs directly—no credential extraction, no third-party relay, no ToS bypass.

---

## Features

<table>
<tr>
<td width="44%" valign="middle">

### One-Click Approval With Zero-Delay Chat Handoff

Inspect pending decisions, check results, and Coder / Reviewer token ledgers right inside the Antigravity side pane. Click **Approve & Merge** to squash-merge into your branch, stamp the brief, and automatically deliver a zero-delay semantic alert back to the originating conversation via the durable Outbox and `PreInvocation` hook—never leaking into other chats.

</td>
<td width="56%">
  <img src="assets/antigravity-approval-demo.gif" alt="Antigravity main chat alongside the Ajia Harness v0.4.0 side pane approving a task, stamping the brief, and rendering a zero-delay semantic alert in the originating conversation" width="100%" />
</td>
</tr>
<tr>
<td width="44%" valign="middle">

### Control Tower Search, PR Brief & Split Word Diff

Filter tasks by state or press `/` to search across titles, IDs, and summaries in real time. Open any task into top-level `Overview / Code Changes / Activity` tabs with single-row file chips and unified or 50/50 split word-level diff highlights.

</td>
<td width="56%">
  <img src="assets/control-tower-demo.gif" alt="Searching tasks in Control Tower, opening a stamped PR-style decision brief, and toggling 50/50 split diff with word-level highlights" width="100%" />
</td>
</tr>
</table>

### Built-In Engineering Guardrails

- **Three on-demand roles**: Built-in read-only **`researcher`** traces code and scopes boundaries, isolated **`coder`** implements inside its own Git worktree, and read-only **`reviewer`** audits objectively—keeping parallel work clean and your main branch untouched until merge.
- **Contract boundaries**: Enforce `allowed_paths` and `forbidden_paths` up front; out-of-bounds edits auto-rework, and protected files pause for your sign-off (approval buttons are hidden from the model).
- **One-click rollback per round**: Every round is captured as a Git checkpoint (`R1` / `R2`), so you can roll back and resume cleanly if a rework goes sideways.
- **Auto-merge when safe, human gate when it matters**: Low-risk `coder` changes that pass local verification and read-only AI review can auto-merge; escalations, protected paths, or tasks with `auto_review: false` wait for your decision.

### Design Restraint

Ajia Harness is a **lightweight, on-demand governance plugin**, not a heavy standalone multi-agent desktop shell trying to replace your IDE:

- **Invisible until needed**: Quick questions, small edits, and 1–3 file changes stay right in your main Antigravity chat—no unnecessary worktrees or wasted subscription quota. Dispatch only when a task actually needs isolation, cross-model review, or contract guardrails.
- **Local dispatch and approvals** run through a daemon listening on `127.0.0.1` by default, without a separate Electron shell or cloud relay. The host and CLIs may send task content to model providers. See the [Privacy Policy](PRIVACY.md#english).

---

## Quick Start

> The plugin requires **Bash**, **Python 3.11+** (`uv` optional), and **Git**. Dispatching tasks also requires an authenticated official **`codex`** or **`claude`** CLI.
> Read-only `researcher` / `reviewer` tasks and automatic AI review require Codex. Claude supports write tasks inside isolated worktrees.

### Install Plugin

#### Option 1: With the Antigravity desktop app

Paste this prompt into a **local conversation** in Antigravity.

```text
Follow the repo instructions to install https://github.com/TsaiWinky/ajia-harness in my local Antigravity app without agy.
```

On Windows, the desktop app needs Git Bash from Git for Windows and Python 3.11+ on its `PATH`. See the [desktop installation guide](docs/install-antigravity.md).

#### Option 2: With the Antigravity CLI

```bash
agy plugin install https://github.com/TsaiWinky/ajia-harness
```

On first launch, the plugin automatically bootstraps an isolated Python environment and starts its localhost daemon. Open **Ajia Harness** from the Antigravity sidebar or ask your agent to dispatch a research, coding, or review task.

### Check before dispatch

Open **Dispatch check** in the Control Tower. Enter the absolute repository path on the host, select a role and click **Check**. This uses role defaults. Select **Check login** to run the relevant CLIs' login status commands. The preview creates no task or worktree and runs no tests.

In conversation the agent calls `list_cli_roles` with the planned execution options, omitting the prompt. To preview a coding task, use these arguments.

```json
{"repo_root": "/path/to/repo", "role": "coder", "check_auth": true}
```

- When `preflight.can_dispatch=false`, follow `issues[].hint` to address blockers such as a missing CLI, an unavailable read-only reviewer or an empty Git repository.
- A task with `status="waiting"` can queue now and starts after its dependencies finish.
- Uncommitted changes to tracked files allow dispatch but leave `merge="blocked"`. The worker starts from HEAD. Resolve the local changes before merging.
- With `merge="manual"`, you can dispatch and approve the changes manually. The default policy requires independent verification for auto-merge. Configure `review_policy.repo_verify_commands` in the trusted `agents.json` for your repository.
- With `merge="eligible"`, the actual changes, review and checks still determine the result. The preview does not test model access, quotas or network connectivity.

With the local daemon running, you can also run `python3 ctl.py preflight --repo-root /path/to/repo --role coder` from the plugin directory. Add `--check-auth` to check login.

### Queue dependent tasks

Dispatch A with `start_cli_task`, then put the returned task ID in B's `depends_on`. Once all direct dependencies complete, B's worker receives a summary of the delivered rounds, including reports and any applicable merge commits and verification evidence. If B triggers a background review, the reviewer receives the same summary. Use `acceptance_criteria` for B's own checks and `handoff_mode: "none"` for ordering alone.

Call `get_cli_task(task_id=B.task_id, detail="full")` to inspect the exact handoff text. Read `active_round_upstream_handoff.text` while B is running or `rounds[].upstream_handoff.text` after the round ends.

### Require Human Approval Before Merge

By default, `coder` runs automatic review and can merge low-risk edits after independent verification and policy checks. Pass `review_policy: {"auto_merge": false}` to keep automatic review and require manual approval. For fully manual review, use the following settings.

```json
{"role": "coder", "auto_review": false, "repo_root": "/path/to/repo", "prompt": "Add a test for empty input"}
```

### Optional Customization

Copy [`agents.example.json`](agents.example.json) to `${PLUGIN_DATA}/agents.json` to customize models, per-repo verification commands, incremental prechecks, or lifecycle hooks. Override port/binary defaults via `AJIA_HARNESS_PORT`, `CODEX_BIN`, or `CLAUDE_BIN`.

Upgrades supply the built-in `researcher` or `reviewer` role when either is missing from an older configuration, preserving existing custom models, prompts, and reasoning efforts while keeping both built-in roles read-only. When restarting Antigravity after an upgrade, an idle local daemon is automatically recycled to the new version while active tasks remain protected until completion.

---

## References & Acknowledgements

Ajia Harness draws inspiration from and builds upon ideas pioneered by the coding-agent community:

- **[T3 Code](https://github.com/pingdotgg/t3code)**: Worktree cold-start bootstrap (`.worktreeinclude` + `on_worktree_create` hooks for `.env` and ignored dependencies) and per-round checkpoints with one-click rollback.
- **[OpenCode](https://github.com/anomalyco/opencode)**: Fast changed-file incremental static prechecks before full test suites, plus timestamped live activity streams with paired command durations.
- **DeepSeek Harness**: Per-round Coder/Reviewer token usage, prefix cache hit rate, and stage duration ledger.

---

## Development & License

The Python backend lives in `ajia_harness/` and the MCP App frontend source lives in `mcp_app/src/` (bundled into `web/mcp_app.html`). At the repository root, `server.py` starts the MCP server, `daemon.py` starts the task daemon, and `ctl.py` manages the daemon and its tasks.

### Engineering checks

Prepare a development environment at the repository root. Running the plugin does not require frontend build tools.

```bash
python -m pip install '.[dev]'
pnpm --dir mcp_app install --frozen-lockfile --ignore-scripts
python -m pytest -q -rs
node mcp_app/build.mjs --check
```

`pytest` checks MCP tools and permissions, roles and review policies, bilingual documentation, versions, Python imports, the frontend bundle and UI behavior. Import failures identify the modules and lines that form a cycle or reverse a layer dependency. Assign new backend modules to a layer in the [dependency map](tests/test_architecture.py).

`node mcp_app/build.mjs --check` rebuilds in memory and compares the HTML byte for byte, leaving the checkout untouched. If the bundle is stale, run `node mcp_app/build.mjs` and commit the updated HTML with the source changes. Run `node web/tests/goals_inline.cjs` for frontend tests alone.

Local `pytest` runs report skipped checks when Node or esbuild is unavailable. [CI](.github/workflows/quality.yml) runs the full suite on Python 3.11 through 3.14 and requires a matching frontend bundle.

- **License**: [MIT](LICENSE) · Third-party notices in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
