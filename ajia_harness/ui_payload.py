"""Read-only task projections shared by the MCP pane and the web console."""

from __future__ import annotations

import math
import time
from typing import Any

from .diff_parser import parse_unified_diff, read_approval_diff_preview
from .worktree_manager import WorktreeManager

PANE_PROTOCOL_VERSION = 2


def approval_is_pending(task: dict[str, Any], now: float | None = None) -> bool:
    # Cancellation retains the original request for resume/rollback history.
    approval = task.get("approval")
    if not isinstance(approval, dict):
        return False
    deadline = approval.get("expires_at")
    return (
        task.get("status") == "waiting_for_approval"
        and approval.get("status") == "pending"
        and (deadline is None or (type(deadline) in (int, float) and math.isfinite(deadline)
                                  and deadline > (time.time() if now is None else now)))
    )


def approval_timing(task: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    timing = {"is_pending": approval_is_pending(task, now)}
    deadline = task["approval"].get("expires_at")
    if type(deadline) in (int, float) and math.isfinite(deadline):
        timing["remaining_sec"] = max(0, int(deadline - now))
    return timing


def compact_task(task: dict[str, Any], *, max_events: int = 80, include_events: bool = True) -> dict[str, Any]:
    out = dict(task)
    if "worktree_exists" not in out and (wt_path := out.get("worktree_path")):
        out["worktree_exists"] = WorktreeManager.has_worktree(wt_path)
    apr = task.get("approval")
    if isinstance(apr, dict):
        slim = {k: v for k, v in apr.items() if k != "diff_preview"}
        if "expires_at" in apr:
            slim.update(approval_timing(task))
        elif not approval_is_pending(task):
            slim["is_pending"] = False
        slim["has_diff"] = bool(apr.get("diff_preview") or apr.get("changed_files") or apr.get("has_diff"))
        if "diff_preview" in apr:
            slim["diff_preview_chars"] = len(apr.get("diff_preview") or "")
        out["approval"] = slim

    events = out.get("events")
    if isinstance(events, list):
        # A daemon response may already have been condensed before reaching MCP.
        out.setdefault("events_total", len(events))
        if not include_events:
            out["events"] = []
        elif len(events) > max_events:
            meaningful = [
                ev for ev in events
                if isinstance(ev, dict) and ev.get("event_type") not in {"cli_event", "reviewer_event"}
            ]
            out["events"] = (meaningful or events)[-max_events:]
    return out


def task_counts(tasks: list[dict[str, Any]]) -> dict[str, int]:
    counts = dict.fromkeys(("queued", "running", "waiting_for_approval", "completed", "failed", "cancelled"), 0)
    for task in tasks:
        status = task.get("status")
        if status in counts:
            counts[status] += 1
    return {**counts, "total": len(tasks)}


def dashboard_payload(
    tasks: list[dict[str, Any]], mode: str, daemon: dict[str, Any] | None, preferences: Any,
    *, status: str | None = None, counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    # Counts cover the full queue even when only one status is displayed.
    return {
        "view": "dashboard", "mode": mode, "daemon": daemon, "counts": counts or task_counts(tasks),
        "tasks": [compact_task(t, include_events=False) for t in tasks if status is None or t.get("status") == status],
        "ui_preferences": preferences if isinstance(preferences, dict) else {},
    }


def brief_payload(
    task: dict[str, Any], mode: str, preferences: Any, daemon_url: str | None = None, *, has_diff: bool = False,
) -> dict[str, Any]:
    compact = compact_task(task)
    approval = compact.get("approval")
    return {
        "view": "brief", "mode": mode, "task": compact, "approval": approval,
        "has_diff": has_diff or bool(isinstance(approval, dict) and approval.get("has_diff")),
        "ui_preferences": preferences if isinstance(preferences, dict) else {},
        **({"daemon_url": daemon_url} if daemon_url is not None else {}),
    }


def parsed_task_diff(
    task: dict[str, Any], file_path: str | None, offset: int, max_chars: int, round_num: int | None,
) -> tuple[bool, dict[str, Any]]:
    ok, result = WorktreeManager.inspect_task_content(
        task, mode="diff", file_path=file_path, offset=offset, max_chars=max_chars, round_num=round_num,
    )
    if ok and isinstance(result, dict):
        files = [file_path] if file_path else result.get("changed_files")
        return True, {**result, "parsed_diff": parse_unified_diff(result.get("diff") or "", files)}

    # A current approval preview is never a substitute for a requested historical round.
    approval = task.get("approval") or {}
    if round_num is not None or approval.get("diff_preview") is None:
        return False, {"error": result}
    preview = read_approval_diff_preview(
        approval["diff_preview"] or "", approval.get("changed_files") or [], file_path, offset, max_chars,
    )
    return True, {"task_id": task["task_id"], **preview}
