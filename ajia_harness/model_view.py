"""Small, read-only projections for the MCP tools used by the coordinator."""

from __future__ import annotations

from typing import Any

from .cli_spec import available_cli_roles
from .review_policy import reviewer_test_audit

_CHECK_FIELDS = ("host_verification", "prechecks", "commit_preflight")
_COMBINED_FIELDS = ("verified_target_head", "verified_tree", "combined_tree_verified")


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
    summary = _fields(check, "all_passed", "snapshot_matches", "passed_count", "failed_count", "total", "action",
                      "reason", *_COMBINED_FIELDS)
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
        # A restored checkpoint can have fresh combined verification at approval time.
        return {key: _check_summary(check) for key in (*_CHECK_FIELDS, "combined_verification")
                if (check := (task.get("ai_review") or {}).get(key)) and "combined_tree_verified" in check}
    rounds = task.get("rounds") or []
    current = rounds[-1] if rounds else {}
    if current.get("round") != task.get("rework_count", 0) + 1:
        current = {}
    approval_round = current.get("outcome") == "waiting_for_approval"
    if current.get("snapshot") and approval.get("snapshot") and current["snapshot"] != approval["snapshot"]:
        current = {}

    result = {}
    review = {}
    status = task.get("status")
    role = (task.get("cli_spec") or {}).get("role")
    message_limit = {"researcher": 2800, "reviewer": 4800}.get(role, 1400)
    if status in {"completed", "waiting_for_approval", "failed", "cancelled"}:
        # Legacy records without rounds store the outcome on the task itself.
        # An empty review on a recorded round means that round had no review.
        review = current.get("ai_review") if rounds else task.get("ai_review")
        message = current.get("coder_summary") if rounds else task.get("final_message")
        if approval_round and approval.get("status") in {"pending", "approved"}:
            # Reissuing an approval refreshes its live verdict without rewriting the historical round.
            review = task.get("ai_review")
        result.update(_fields({"final_message": message}, "final_message", limit=message_limit))
    review = review or {}
    decision = _fields(review, "decision", "verdict", "risk_level", "summary",
                       "escalation_reason", "rework_instruction")
    if "test_audit_passed" in review or "tests_passed" in review:
        decision["test_audit_passed"] = reviewer_test_audit(review)
    if decision:
        result["ai_review"] = decision
    for key in _CHECK_FIELDS:
        check = task.get("active_round_" + key) or review.get(key) or current.get(key)
        if check:
            result[key] = _check_summary(check)
    if combined := review.get("combined_verification"):
        result["combined_verification"] = _check_summary(combined)
    evidence = task.get("active_round_completion_evidence") or current.get("completion_evidence")
    if evidence is not None:
        evidence = dict(evidence)
        if host := result.get("host_verification"):
            evidence["host_verified"] = None if host.get("snapshot_matches") is False else host.get("all_passed")
        if review:
            evidence.update(reviewer_verdict=review.get("verdict"), test_audit_passed=reviewer_test_audit(review))
        result["completion_evidence"] = evidence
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
        if combined := _fields(approval.get("merge_info") or {}, *_COMBINED_FIELDS):
            brief["merge_info"] = combined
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
        disabled_agents = payload.get("disabled_agents", [])
        available = available_cli_roles(payload["roles"], set(disabled_agents))
        roles = {name: _fields(role, "agent", "model", "sandbox", "allow_sandbox_override",
                               "effort", "timeout_sec", "auto_review") for name, role in available.items()}
        policy = _fields(payload["review_policy"], "enabled", "reviewer_role", "max_auto_rework")
        return {**payload, "roles": roles, "review_policy": policy, "disabled_agents": disabled_agents}
    task = payload["task"]
    if name == "start_cli_task":
        view = _fields(task, "task_id", "label", "status")
        view.update(_fields(task.get("cli_spec") or {}, "role", "agent", "model"))
    else:
        view = _task_status(task)
    if name == "wait_cli_task" and payload.get("watch_ui") and view.get("status") in {"queued", "running"}:
        view["next_action"] = "open_harness_ui"
    return {**payload, "task": view}


def _validate_checks(record: dict, prefix: str = "") -> None:
    for key in _CHECK_FIELDS:
        field = prefix + key
        check = record.get(field)
        if check is None:
            continue
        if not isinstance(check, dict):
            raise ValueError(f"expected a {field} object")
        for flag in ("all_passed", "snapshot_matches", "combined_tree_verified"):
            if flag in check and not isinstance(check[flag], bool):
                raise ValueError(f"expected a boolean {field}.{flag}")


def validate_tool_payload(name: str, payload: dict) -> None:
    if name == "list_cli_roles":
        if not isinstance(payload.get("roles"), dict) or not isinstance(payload.get("review_policy"), dict):
            raise ValueError("expected roles and review_policy objects")
        disabled_agents = payload.get("disabled_agents", [])
        if not isinstance(disabled_agents, list) or any(not isinstance(agent, str) for agent in disabled_agents):
            raise ValueError("expected a disabled_agents array of strings")
        return
    if name == "list_cli_tasks":
        tasks = payload.get("tasks")
        if not isinstance(tasks, list):
            raise ValueError("expected a tasks array")
    else:
        tasks = [payload.get("task")]
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get("task_id"), str) or not isinstance(task.get("status"), str):
            raise ValueError("expected a task object with task_id and status")
        approval = task.get("approval")
        if approval is not None:
            if not isinstance(approval, dict):
                raise ValueError("invalid task approval")
            aid = approval.get("approval_id")
            if aid is not None or approval.get("status") == "pending":
                if not isinstance(aid, str) or not aid.strip():
                    raise ValueError("expected a non-empty string approval_id")
        _validate_checks(task, "active_round_")
        _validate_checks(task.get("ai_review") or {})
        for recorded_round in task.get("rounds") or ():
            _validate_checks(recorded_round)
            _validate_checks(recorded_round.get("ai_review") or {})
    if name == "wait_cli_task" and not isinstance(payload.get("timed_out"), bool):
        raise ValueError("expected a boolean timed_out flag")
