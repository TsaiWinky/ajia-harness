"""Read-only task projections shared by the MCP pane and the web console."""

from __future__ import annotations

import math
import time
from typing import Any

from .worktree_manager import WorktreeManager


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
