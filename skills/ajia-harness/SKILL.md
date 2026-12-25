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
4. **Wait for a decision or result**
   - In Antigravity, PreToolUse binds a dispatch to the originating conversation. A `start_cli_task` result with `conversation_delivery_bound=true` enables durable Outbox delivery. PreInvocation injects pending notices when that conversation next invokes the model, even with the pane closed. Pending notices stay queued while the conversation is idle.
   - For an injected notice, call `accept_cli_task_notice(event_id=..., attempt_id=...)` before querying the task's current status. Use the IDs in the notice. PreToolUse supplies receipt credentials for this conversation. Repeated delivery of an event maps to the same persisted receipt and continuation intent.
   - For same-turn follow-up or whenever delivery is unavailable, including Mode A and unbound tasks, start with `wait_cli_task(task_id=...)` and omit `timeout_sec` for the 25-second initial window. Handle a reached target status in the same turn. On timeout, continue with `wait_cli_task(task_id=..., after_seq=task.last_event_seq)` using the 150-second default and the latest cursor. Both wait and get are read-only.
   - Start, list, get, wait, rework, resume and role queries return summaries by default. Get and wait include up to four recent non-stream events, a bounded final message and any available review or verification outcome. Stay on the default summary unless `task.final_message` ends with `…` (truncated) or you specifically need raw logs/policy fields — do **not** call `detail="full"` after an untruncated report or on `list_cli_roles`. Use `inspect_cli_task` for a specific diff; each of the seven tools supports `detail="full"` only when genuinely needed.

For an existing task, `list_cli_tasks` finds its ID and `get_cli_task(task_id=...)` returns its current state.

## Check before dispatch

Before a new `start_cli_task`, call `list_cli_roles(repo_root="/absolute/path", role="coder")` with the actual role and the same planned options, including review settings, contract fields and dependencies. Omit the prompt and hook credentials. A plain role listing does not check the proposed task. Use `check_auth=true` only when the user requests a login check.

- If `preflight.can_dispatch` is false, explain the relevant `issues[].hint`, resolve the blocker and check again before dispatch. Do not silently change roles, disable review or weaken required verification.
- If `status="waiting"`, explain which upstream tasks must finish. The task can be queued now.
- If dispatch is allowed but `merge="blocked"`, explain that the worker starts from HEAD and the target checkout must be clean before merging. Leave local edits untouched.
- If `merge="manual"`, tell the user why approval will be needed and continue with the requested dispatch. If `merge="eligible"`, actual changes, review and verification still determine the outcome.
- Mention any uncertain login status. This preview does not run a job, validate model access or predict quota. If the preview fails or is missing, report that availability is unknown.

## Plan / Build Contract Workflow

1. **Plan Phase (Align & Define Contract)**:
   - When the cause or affected paths need investigation, delegate that question to `start_cli_task(role="researcher", repo_root=..., prompt=...)`. Read `task.final_message` from `wait_cli_task`. It contains the finding, file references, suggested edit boundaries, checks and open questions. Trust the researcher's cited evidence without re-reading every cited file; only spot-check a file if the report flags an unverified hypothesis or ambiguity.
   - When the downstream goal and path boundaries are known, queue the coder as soon as the upstream task ID is available. Put the ID in `depends_on`. On start, the worker and its background reviewer receive the same bounded, read-only summary of each direct dependency's delivered round. Use `handoff_mode="none"` when only execution order matters. Put this task's own checks in `acceptance_criteria`; its path and command contracts still belong to this dispatch.
   - Compile a structured **Build Contract** when calling `start_cli_task`:
     - `prompt`: State the change and its acceptance checks in a few sentences for routine work. Reference tracked design files, examples and repository instructions by path. Include essential details from chat or unavailable mockups directly. Put paths and commands in their contract fields once. Keep complex requirements as detailed as needed.
     - `repo_root`: **Absolute path** of the target Git repository.
     - `role`: `researcher` for read-only investigation, `coder` for implementation, or `reviewer` for read-only review.
     - For a `workspace-write` task, set `label` to the planned squash commit subject using the [commit message rules](#commit-message-rules) below. Harness uses this value as the default commit subject.
     - `allowed_paths`: File or directory patterns the worker is permitted to modify (e.g. `["scripts/", "tests/test_*.py"]`). An empty list permits no file changes.
     - `forbidden_paths`: Frozen/forbidden paths that must not be touched (e.g. `["reports/", "vendor/", "weights/"]`).
     - `verify_commands`: Host verification commands for write tasks, supplied as shell strings or argument lists (must be authorized in trusted `agents.json`). Explicit commands also run with `auto_review=False`.
     - For UI changes or a requested human merge, use `auto_review=true, review_policy={"auto_merge":false}`. The backend reviewer examines the snapshot and the user approves the merge. Use its verdict, summary and verification results. Inspect a specific diff for an unresolved issue, an incomplete review, or an explicit request. For coordinator-led review use `auto_review=false`. Ordinary low-risk automatic merge remains available under the configured policy.
2. **Build & Review Loop (`wait_cli_task` / `rework_cli_task`)**:
   - Static path checks run before host verification and reviewer startup. Protected paths escalate to human approval. Other contract violations go straight to automatic rework until the retry limit is reached.
   - When a task pauses at `waiting_for_approval`:
     - If the coordinator is responsible for review (`auto_review=false` or missing reviewer evidence), inspect the full or per-file diff and file contents via `inspect_cli_task(task_id=..., mode="diff"|"file", file_path=...)` over MCP — never via cross-workspace `read_file`.
     - If adjustments are needed, call `rework_cli_task(task_id=..., feedback=...)` to send the worker back into the same isolated worktree and CLI session. Omit `approval_id` to use the currently pending approval.
     - If a task timed out midway with an existing `worktree_path`, call `resume_cli_task(task_id=..., instruction=..., timeout_sec=...)`.
3. **Final Human Merge Gate (Native MCP App + Localhost Fallback)**:
   - `open_harness_ui(task_id=...)` opens or updates the full **Ajia Harness** Control Tower / Decision Brief in Antigravity's side pane (`aux_pane`) or left sidebar (`global`).
   - Human-triggered approval, rejection, rework, rollback, lazy per-file Diff loading, and cleanup run through `visibility: ["app"]` tools (`app_*`, invisible to the model), preserving the strict security invariant that the model cannot self-approve merges.
   - Inside the MCP App, the user can jump directly to workspace source files (`toggle-aux-pane`) and attach Diff/verification/review snippets to model context (`updateModelContext`). Approval and rollback feedback appears in the pane. The daemon routes notices to the originating conversation according to the task's binding. After upgrading, restart the daemon and MCP server and refresh any open Harness pane to use the current approval protocol.
   - The standalone localhost Web UI (`http://127.0.0.1:18923/approve?task_id=...&approval_id=...`) remains available as a fallback for external browsers and `ctl.py`. With `auto_review=True`, eligible low-risk changes can merge automatically under the review policy.

## Commit message rules

Use `<type>(<scope>): <subject>` unless the user specifies a format or the target repository has a more specific written rule. Use `<type>: <subject>` when there is no clear module.

- Choose the type by the main purpose. Use `feat` (new behavior), `fix` (bug fix), `refactor` (restructure without behavior changes), `perf` (performance), `docs` (documentation), `test` (tests), `build` (build, dependencies, or containers), `ci` (CI/CD), `chore` (maintenance), `style` (formatting only), or `revert` (reversal). If the user is planning commits, suggest splitting independent changes.
- Use one short, recognizable module name for the scope. Prefer names already used in the target repository and avoid generic scopes such as `misc` or `changes`.
- Keep the subject concise and specific. Base it on the intended change at dispatch and the actual diff when reviewing the commit. Follow the repository's language convention, defaulting to an English imperative, and omit the trailing period.

For example, use `fix(tracker): handle occlusion timeout` or `docs: clarify installation requirements`. If the actual change differs from the planned subject, update it in the approval UI before a human merge.
