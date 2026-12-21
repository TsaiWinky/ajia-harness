# Ajia Harness Routing Policy

Decide whether to handle a request directly or delegate it via the `ajia-harness` skill. Production MCP tools are `start_cli_task`, `wait_cli_task`, `inspect_cli_task`, `get_cli_task`, `list_cli_tasks`, `rework_cli_task`, `resume_cli_task`, `list_cli_roles`, `open_harness_ui`, and `accept_cli_task_notice`.

## Handle Directly (Do NOT Dispatch)
- Conceptual questions, quick explanations, or a targeted lookup in 1-3 known files.
- Small, localized edits (a few lines in a single file) or fast checks (< ~30s) where immediate inline output is preferred.
- Tightly coupled interactive back-and-forth debugging where waiting for a background worktree cycle would slow the user down.
- Write tasks targeting directories that are not Git repositories with commits (unless using `read-only` review), or live self-edits to the active `ajia-harness` daemon/server while it is serving the current call unless explicitly requested.

## Auto-Trigger `ajia-harness` (Plan/Build Contract Delegation)
Automatically load the `ajia-harness` skill and dispatch via `ajia-harness` MCP whenever any of the following applies in a Git repository:
1. **Multi-file or heavy coding (> ~30s)**: Feature implementation across multiple files, module refactoring, or writing/expanding test suites (`role="coder"`, isolated in a `git worktree` with `allowed_paths` / `forbidden_paths` contract guardrails).
2. **Coordinator-reviewed phased delivery**: When planning with the user and delegating execution to a coding CLI (`auto_review=False`), wait with `wait_cli_task`, review the worktree diff, call `rework_cli_task` if acceptance checks need fixes, and present the final `approval_url` to the user when ready to merge.
3. **Parallel workstreams**: Requests that split cleanly into 2 or more independent subtasks that can run concurrently in separate worktrees.
4. **Standalone code review or audit**: Requests to review a repo, module, or recent changes for bugs, security risks, or edge cases (`role="reviewer"`, `sandbox="read-only"`).
5. **Investigation or planning**: When the cause or edit scope is unclear and requires tracing code across the repository, dispatch `role="researcher"` with the question, symptoms and known constraints. Wait for its short report. For a planning-only request, return the findings. When implementation is requested, use the cited evidence to set the coder's goal, acceptance checks and path boundaries. If those are already clear, dispatch the coder directly.

## Mandatory Execution Rules
- **Before dispatch** call `list_cli_roles` with the proposed absolute `repo_root`, role and execution options, omitting the prompt and hook fields. Read `preflight` before `start_cli_task`. If blocked, explain the blocker and remedy before creating any task. Report manual approval or pending dependencies up front. Keep the requested review and verification policy intact. Check login only on request.
- **MCP only**: Operate strictly through `ajia-harness` MCP tools (`call_mcp_tool`), **never** via `run_command` calling `ctl.py` or `curl` during normal orchestration.
- **NEVER read worktree files directly across workspaces**: Do **not** call `read_file`, `grep`, or `run_command` on `runtime/worktrees/...` (that triggers repeated IDE permission popups). Always use `inspect_cli_task(task_id=..., mode="diff"|"file", file_path=...)` over MCP to inspect full/per-file diffs or file contents from the bound Git snapshot with zero popups.
- **Batch `.git/` writes**: When a baseline commit or git write is needed in the active workspace, combine `git add ... && git commit ...` into a single command to minimize sandbox prompts.
- **Conversation delivery**. Antigravity's PreToolUse Hook binds dispatch to the current conversation. When `start_cli_task` returns `conversation_delivery_bound=true`, the daemon records task notices in the Outbox. The originating conversation's PreInvocation Hook delivers pending notices before its next model invocation. For each injected notice, call `accept_cli_task_notice(event_id=..., attempt_id=...)` to acknowledge it, then query the current task. The Hook supplies the credentials. Read-only queries leave delivery state intact.
- **Waiting**. For same-turn follow-up or a host without delivery capability, start with `wait_cli_task(task_id=...)` and omit `timeout_sec` for the 25-second initial window. Handle a reached target status in the same turn. After a timeout, continue with `wait_cli_task(task_id=..., after_seq=task.last_event_seq)` using the 150-second default and the latest cursor. Hook delivery resumes when the originating conversation invokes the model again.
- **UI changes and human merge requests**. Dispatch with `auto_review=true, review_policy={"auto_merge":false}`. Use the background verdict and checks, pulling a specific diff only for unresolved questions. The pane displays the approval result and the Outbox routes the notice to the dispatching conversation.
- **Dispatch prompt**: Give the change, acceptance criteria and relevant repo references. Put paths and verification commands in the structured contract once. Include requirements that the worker cannot look up.
- **Pass Build Contract**: Always pass `repo_root` (absolute path), appropriate `timeout_sec` (600-1800), and `allowed_paths` / `forbidden_paths` when scope boundaries are known.
- Use `rework_cli_task(task_id=..., feedback=...)` to send a task awaiting approval back to its existing worktree and session. An omitted `approval_id` uses the pending approval. Use `resume_cli_task` to continue a timed-out task in its existing worktree.
- When a task is awaiting human merge/discard approval, `open_harness_ui(task_id=...)` opens or updates the native side pane; also include the localhost Web UI `approval_url` as a fallback link.
