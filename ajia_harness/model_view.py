"""Small, read-only projections for the MCP tools used by the coordinator."""

from __future__ import annotations

from typing import Any


def _fields(record: dict, *keys: str, limit: int = 600) -> dict:
    result = {}
    for key in keys:
        if key in record and record[key] is not None:
            value = record[key]
            result[key] = value[:limit] + "…" if isinstance(value, str) and len(value) > limit else value
    return result


def _list_entry(task: dict) -> dict:
    approval = task.get("approval") or {}
    entry = _fields(task, "task_id", "label", "status", "rework_count", "updated_at", "error")
    entry.update(_fields(task.get("cli_spec") or {}, "role"))
    if approval:
        entry["changed_files_count"] = len(approval.get("changed_files") or [])
        if approval.get("status") == "pending":
            entry["approval_id"] = approval.get("approval_id")
    return entry


def _check_summary(check: dict) -> dict:
    summary = _fields(check, "all_passed", "passed_count", "failed_count", "total", "action", "reason")
    failures = []
    for failure in check.get("results", ()):
        if failure.get("passed") is False:
            item = _fields(failure, "name", "returncode", "timed_out", "cancelled")
            command = failure.get("command", "")
            command_text = " ".join(command) if isinstance(command, list) else command
            item.update(_fields({"command": command_text}, "command", limit=160))
            failures.append(item)
            if len(failures) == 3:
                break
    if failures:
        summary["failures"] = failures
    return summary


def _outcome(task: dict, approval: dict) -> dict:
    # Restoring a checkpoint creates a fresh approval and invalidates the last round's review.
    if approval.get("checkpoint_round") is not None:
        return {}
    rounds = task.get("rounds") or []
    current = rounds[-1] if rounds else {}
    if current.get("round") != task.get("rework_count", 0) + 1:
        current = {}
    if current.get("snapshot") and approval.get("snapshot") and current["snapshot"] != approval["snapshot"]:
        current = {}

    result = {}
    review = {}
    status = task.get("status")
    role = (task.get("cli_spec") or {}).get("role")
    message_limit = 2800 if role == "researcher" else 1400
    if status in {"completed", "waiting_for_approval"}:
        review = task.get("ai_review") or {}
        result.update(_fields(task, "final_message", limit=message_limit))
    elif status in {"failed", "cancelled"}:
        # A failed retry can retain the previous round's task-level message and review.
        review = current.get("ai_review") if rounds else task.get("ai_review")
        message = current.get("coder_summary") if rounds else task.get("final_message")
        result.update(_fields({"final_message": message}, "final_message", limit=message_limit))
    review = review or {}
    decision = _fields(review, "decision", "verdict", "risk_level", "tests_passed", "summary",
                       "escalation_reason", "rework_instruction")
    if decision:
        result["ai_review"] = decision
    for key in ("host_verification", "prechecks", "commit_preflight"):
        check = task.get("active_round_" + key) or review.get(key) or current.get(key)
        if check:
            result[key] = _check_summary(check)
    return result


def _task_status(task: dict) -> dict:
    result = _fields(task, "task_id", "label", "status", "rework_count", "last_event_seq", "error", "merge_error")
    result.update(_fields(task.get("cli_spec") or {}, "role", "agent", "model"))
    status = task.get("status")
    result.update(_fields(task.get("live_activity") or {}, "phase"))
    if status in {"queued", "running"}:
        result["next_action"] = "wait_cli_task"
        if task.get("depends_on"):
            result["depends_on"] = task["depends_on"]
    elif status in {"waiting_for_approval", "failed", "cancelled"}:
        result["next_action"] = "open_harness_ui"

    approval = task.get("approval") or {}
    if approval:
        brief = _fields(approval, "approval_id", "status", "expires_at", "diff_stat", "escalation_reason",
                        "review_bypassed", "missing_gates", "can_continue_review", "checkpoint_round")
        files = approval.get("changed_files") or []
        brief.update(changed_files=files[:12], changed_files_count=len(files))
        result["approval"] = brief

    result.update(_outcome(task, approval))
    events = [e for e in task.get("events", ()) if e.get("event_type") not in {"cli_event", "reviewer_event"}]
    result["events"] = [_fields(e, "seq", "event_type", "message", limit=200) for e in events[-4:]]
    if task.get("steering_messages"):
        result["steering_messages"] = [_fields(task["steering_messages"][-1], "seq", "instruction", limit=300)]
    return result


def summarize_tool_result(name: str, payload: dict[str, Any]) -> dict[str, Any]:
    if name == "list_cli_tasks":
        return {**payload, "tasks": [_list_entry(task) for task in payload["tasks"]]}
    if name == "list_cli_roles":
        roles = {role_name: _fields(role, "agent", "model", "sandbox", "allow_sandbox_override",
                                   "effort", "timeout_sec", "auto_review")
                 for role_name, role in payload["roles"].items() if isinstance(role, dict)}
        policy = _fields(payload["review_policy"], "enabled", "reviewer_role", "max_auto_rework")
        return {**payload, "roles": roles, "review_policy": policy}
    task = payload["task"]
    if name == "start_cli_task":
        view = _fields(task, "task_id", "label", "status")
        view.update(_fields(task.get("cli_spec") or {}, "role", "agent", "model"))
    else:
        view = _task_status(task)
    return {**payload, "task": view}
