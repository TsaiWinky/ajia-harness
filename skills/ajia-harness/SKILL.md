---
name: ajia-harness
description: >-
  Orchestrate read-only investigation and planning, multi-file coding, refactoring, test generation, parallel
  subtasks, dependency-chained workflows (coder -> reviewer), Plan/Build
  contract enforcement (allowed_paths / forbidden_paths / verify_commands),
  and read-only code reviews via local Codex/Claude CLIs with git worktree
  isolation and a localhost diff approval gate.
---

# Ajia Harness (`ajia-harness`)

Use this skill when delegating coding, refactoring, testing, or code-review tasks to local `codex` / `claude` CLIs managed by the localhost Mode B daemon (`http://127.0.0.1:18923` by default, auto-started by the MCP server).

## Strict Transport & Anti-Prompt Rules

1. **ALWAYS use MCP tools, NEVER `run_command` (`ctl.py` / `curl`) for tasks**:
   - The `ajia-harness` MCP server runs outside the terminal sandbox and communicates with the local daemon without permission popups.
   - Running `ctl.py` or `curl` via `run_command` hits the terminal sandbox and forces repeated user prompts. **Never** call `ctl.py start-cli`, `ctl.py watch`, `ctl.py list`, `ctl.py get`, or `ctl.py prune` during normal orchestration.
   - If the daemon is unreachable (`503`), ask the user to restart the `ajia-harness` MCP server (which auto-starts the daemon) or run `python3 ctl.py daemon-start` in the plugin directory.
2. **NEVER read `runtime/worktrees/...` with `read_file` / `grep` / `run_command`**:
   - Worktrees live in the plugin's persistent data directory outside the target workspace. Reading them with IDE tools triggers repeated cross-workspace permission popups.
   - Always inspect worktree diffs and file contents via `inspect_cli_task(task_id=..., mode="diff"|"file", file_path=..., start_line=..., end_line=...)` over MCP (0 popups, reads directly from the bound immutable Git snapshot).
3. **Batch `.git/` write commands**:
   - When making a baseline commit in the active workspace, combine `git add ... && git commit ...` into a single shell command to avoid redundant sandbox prompts.
4. **Use `wait_cli_task` or spaced checks — NEVER 1-second polling loops**:
   - After dispatching with `start_cli_task`, call `wait_cli_task(task_id=..., timeout_sec=120)`. In Antigravity, use 120–150 seconds per call to leave room before the host's three-minute RPC deadline. For longer jobs, repeat the wait and pass the last returned `task.last_event_seq` as `after_seq`.
   - Start, list, get, wait, rework, resume and role queries return summaries by default. Get and wait include up to four recent non-stream events, a bounded final message and any available review or verification outcome. Stay on the default summary unless `task.final_message` ends with `…` (truncated) or you specifically need raw logs/policy fields — do **not** call `detail="full"` after an untruncated report or on `list_cli_roles`. Use `inspect_cli_task` for a specific diff; each of the seven tools supports `detail="full"` only when genuinely needed.

## Plan / Build Contract Workflow

1. **Plan Phase (Align & Define Contract)**:
   - When the cause or affected paths need investigation, delegate that question to `start_cli_task(role="researcher", repo_root=..., prompt=...)`. Read `task.final_message` from `wait_cli_task`. It contains the finding, file references, suggested edit boundaries, checks and open questions. Trust the researcher's cited evidence without re-reading every cited file; only spot-check a file if the report flags an unverified hypothesis or ambiguity.
   - For a requested implementation, pass the relevant findings, acceptance checks and confirmed path boundaries to the coder. `depends_on` controls execution order. Dispatch the coder directly when the goal and scope are clear.
   - Compile a structured **Build Contract** when calling `start_cli_task`:
     - `prompt`: Self-contained implementation spec.
     - `repo_root`: **Absolute path** of the target Git repository.
     - `role`: `researcher` for read-only investigation, `coder` for implementation, or `reviewer` for read-only review.
     - `allowed_paths`: File or directory patterns the worker is permitted to modify (e.g. `["scripts/", "tests/test_*.py"]`). An empty list permits no file changes.
     - `forbidden_paths`: Frozen/forbidden paths that must not be touched (e.g. `["reports/", "vendor/", "weights/"]`).
     - `verify_commands`: Host verification commands for write tasks, supplied as shell strings or argument lists (must be authorized in trusted `agents.json`). Explicit commands also run with `auto_review=False`.
     - `auto_review`: Set `False` when you (the main conversation coordinator) will review the worktree diff yourself; leave `True` (default for `coder`) when you want background AI review + auto-merge for low-risk edits.
2. **Build & Review Loop (`wait_cli_task` / `rework_cli_task`)**:
   - Static path checks run before host verification and reviewer startup. Protected paths escalate to human approval. Other contract violations go straight to automatic rework until the retry limit is reached.
   - When a task pauses at `waiting_for_approval`:
     - If you are acting as the architectural reviewer (`auto_review=False` or escalated), inspect the full or per-file diff and file contents via `inspect_cli_task(task_id=..., mode="diff"|"file", file_path=...)` over MCP — never via cross-workspace `read_file`.
     - If adjustments are needed, call `rework_cli_task(task_id=..., feedback=...)` to send the worker back into the same isolated worktree and CLI session. Omit `approval_id` to use the currently pending approval.
     - If a task timed out midway with an existing `worktree_path`, call `resume_cli_task(task_id=..., instruction=..., timeout_sec=...)`.
3. **Final Human Merge Gate (Native MCP App + Localhost Fallback)**:
   - `open_harness_ui(task_id=...)` opens or updates the full **Ajia Harness** Control Tower / Decision Brief in Antigravity's side pane (`aux_pane`) or left sidebar (`global`).
   - Human-triggered approval, rejection, rework, rollback, lazy per-file Diff loading, and cleanup run through `visibility: ["app"]` tools (`app_*`, invisible to the model), preserving the strict security invariant that the model cannot self-approve merges.
   - Inside the MCP App, the user can jump directly to workspace source files (`toggle-aux-pane`), attach Diff/verification/review snippets into the next chat message (`updateModelContext`), and optionally auto-notify the main conversation upon approval (`sendMessage`).
   - The standalone localhost Web UI (`http://127.0.0.1:18923/approve?task_id=...&approval_id=...`) remains available as a fallback for external browsers and `ctl.py`. With `auto_review=True`, eligible low-risk changes can merge automatically under the review policy.
