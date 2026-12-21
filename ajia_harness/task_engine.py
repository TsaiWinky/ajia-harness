"""Shared mock task state machine for Mode A (in-process) and Mode B (daemon)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from .cli_spec import _task_review_policy, resolve_commit_subject
from .handoff import freeze_handoff, handoff_options, source_summary
from .platform_support import is_pid_alive
from .review_policy import (
    blocking_precheck_scopes, check_build_contract, completion_evidence, configured_verify_commands, load_review_policy,
    protected_review_paths, review_gate_scope,
)
from .worktree_manager import WorktreeManager


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATUSES = {
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
}
CLI_ROLLBACK_STATUSES = {TaskStatus.WAITING_FOR_APPROVAL, TaskStatus.FAILED, TaskStatus.CANCELLED}
ROLLBACK_VERSION_CONFLICT = "任务状态已更新，请刷新后重试"

_CLI_ROLES = ("coder", "reviewer")
_CLI_STAGE_COMPLETION_EVENTS = {
    "precheck_completed": "precheck",
    "commit_preflight_completed": "commit_preflight",
    "host_verify_completed": "verify",
}
_CLI_POST_CODING_PHASES = {"prechecking", "commit_preflight", "verifying", "reviewing"}
_CLI_REQUEUE_EVENTS = {"rework_requested", "ai_auto_rework", "round_rolled_back", "resumed", "auto_timeout_resume"}
_USAGE_COUNTERS = ("input_tokens", "cached_input_tokens", "output_tokens", "turns", "duration_sec")
_ACTIVITY_LIMIT = 20
CLI_START_ARGUMENTS = (
    "prompt", "repo_root", "label", "agent", "sandbox", "model", "effort", "timeout_sec",
    "max_runtime_sec", "depends_on", "role", "auto_review", "review_policy",
    "allowed_paths", "forbidden_paths", "verify_commands", "handoff_mode", "acceptance_criteria",
)
BINDING_TTL_SEC = 300
OUTBOX_LEASE_SEC = 120


class DeliveryConflict(ValueError):
    """The requested Outbox transition conflicts with the current lease or receipt."""


class StateCommitError(RuntimeError):
    """The task transition could not be durably committed."""


def _binding_digest(arguments: dict[str, Any]) -> str:
    # Fingerprint the request before resolution of machine-local roles and defaults.
    business = {key: arguments[key] for key in CLI_START_ARGUMENTS if arguments.get(key) is not None}
    encoded = json.dumps(business, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


@dataclass
class BindingTicket:
    origin_host_scope: str
    origin_conversation_id: str
    tool_name: str
    arguments_digest: str
    expires_at: float
    task_id: str | None = None


@dataclass
class OutboxEntry:
    event_id: str
    task_id: str
    task_event_seq: int
    event_kind: str
    origin_host_scope: str
    origin_conversation_id: str
    created_at: float
    payload: dict[str, Any]
    state: str = "pending"
    attempt_count: int = 0
    next_attempt_at: dict[str, float] = field(default_factory=dict)
    last_error: str | None = None
    claim_channel: str | None = None
    claim_token: str | None = None
    lease_expires_at: float | None = None
    attempt_id: str | None = None
    issued_attempt_ids: list[str] = field(default_factory=list)
    hook_invocations: dict[str, int] = field(default_factory=dict)
    acked_at: float | None = None
    ack_channel: str | None = None
    ack_evidence: str | None = None
    # The entry's immutable host, conversation and event key also identifies its receipt.
    receipt: dict[str, Any] | None = None
    user_markdown_displayed: bool = False


def _sum_usage(*buckets: dict[str, Any]) -> dict[str, Any]:
    result = {key: sum(bucket.get(key, 0) for bucket in buckets) for key in _USAGE_COUNTERS}
    result["duration_sec"] = float(result["duration_sec"])
    inputs, cached = result["input_tokens"], result["cached_input_tokens"]
    result["cache_hit_rate"] = min(cached, inputs) / inputs if inputs else None
    costs = [bucket["cost_usd"] for bucket in buckets if bucket.get("cost_usd") is not None]
    if costs and math.isfinite(cost := sum(costs)):
        result["cost_usd"] = cost
    return result


def _task_usage(*ledgers: dict[str, Any]) -> dict[str, Any]:
    usage = {role: _sum_usage(*(ledger.get(role, {}) for ledger in ledgers)) for role in _CLI_ROLES}
    return {**usage, "total": _sum_usage(*usage.values())}


def _initial_activity(status: TaskStatus, started_at: float | None) -> dict[str, Any]:
    return {
        "phase": "coding" if status == TaskStatus.RUNNING else status.value,
        "phase_started_at": started_at,
        "current_action": None,
        "recent": [],
    }


@dataclass
class TaskEvent:
    seq: int
    timestamp: float
    event_type: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class ApprovalRequest:
    approval_id: str
    task_id: str
    operation: str
    created_at: float
    expires_at: float
    status: str = "pending"  # pending | approved | rejected | expired | rework | continued | superseded
    resolved_at: float | None = None
    resolution_source: str | None = None
    trusted: bool = False
    diff_stat: str = ""
    changed_files: list[str] = field(default_factory=list)
    diff_preview: str = ""
    escalation_reason: str | None = None
    snapshot: list[str] | None = None
    checkpoint_round: int | None = None
    commit_subject: str | None = None
    review_bypassed: bool = False
    missing_gates: list[str] = field(default_factory=list)
    can_continue_review: bool = False
    review_gate_blocks: list[str] = field(default_factory=list)
    merge_info: dict[str, Any] | None = None


@dataclass
class SteeringMessage:
    seq: int
    timestamp: float
    instruction: str
    source: str = "unknown"
    round: int | None = None


@dataclass
class TaskRecord:
    task_id: str
    label: str
    mode: str
    status: TaskStatus
    created_at: float
    updated_at: float
    duration_sec: int
    max_runtime_sec: int
    total_steps: int
    current_step: int = 0
    progress: float = 0.0
    require_approval: bool = False
    approval_step: int = 2
    fail_at_step: int | None = None
    error: str | None = None
    approval: ApprovalRequest | None = None
    approval_history: list[dict[str, Any]] = field(default_factory=list)
    steering_messages: list[SteeringMessage] = field(default_factory=list)
    events: list[TaskEvent] = field(default_factory=list)
    next_event_seq: int = 1
    next_steer_seq: int = 1
    kind: str = "mock"  # mock | cli_exec
    cli_spec: dict[str, Any] | None = None
    depends_on: list[str] = field(default_factory=list)
    worktree_path: str | None = None
    worktree_branch: str | None = None
    base_branch: str | None = None
    base_commit: str | None = None
    thread_id: str | None = None
    pid: int | None = None
    final_message: str | None = None
    ai_review: dict[str, Any] | None = None
    rework_count: int = 0
    auto_resume_count: int = 0
    rounds: list[dict[str, Any]] = field(default_factory=list)
    # Persist in-flight data for recovery. The rounds list exposes finished rounds only.
    active_cli_round: dict[str, Any] | None = None
    live_activity: dict[str, Any] = field(default_factory=dict)
    usage: dict[str, Any] = field(default_factory=_task_usage)
    pending_merge: dict[str, Any] | None = None
    pending_cleanup: dict[str, Any] | None = None
    origin_conversation_id: str | None = None
    origin_host_scope: str | None = None

    def __post_init__(self) -> None:
        if not self.live_activity:
            self.live_activity = _initial_activity(self.status, self.created_at if self.status == TaskStatus.QUEUED else None)

    def set_phase(self, phase: str, now: float) -> None:
        if phase != self.live_activity["phase"]:
            self.live_activity.update(phase=phase, phase_started_at=now, current_action=None)

    def set_status(self, status: TaskStatus) -> None:
        self.status = status
        self.set_phase("coding" if status == TaskStatus.RUNNING else status.value, time.time())

    def to_dict(self, after_seq: int = 0, *, include_events: bool = True) -> dict[str, Any]:
        """Return a detached public view. Never inherit new fields from the private snapshot."""
        public = (
            "task_id", "label", "mode", "kind", "created_at", "updated_at", "duration_sec", "max_runtime_sec",
            "current_step", "total_steps", "require_approval", "error", "approval_history", "cli_spec",
            "depends_on", "worktree_path", "worktree_branch", "pending_merge", "pending_cleanup",
            "base_branch", "base_commit", "thread_id", "pid", "final_message", "rework_count",
            "auto_resume_count", "ai_review", "rounds", "live_activity", "usage",
        )
        result = {name: copy.deepcopy(getattr(self, name)) for name in public}
        result.update(
            status=self.status.value, progress=round(self.progress, 3),
            elapsed_sec=round(self.updated_at - self.created_at, 2),
            approval=asdict(self.approval) if self.approval else None,
            steering_messages=[asdict(s) for s in self.steering_messages],
            events=[asdict(e) for e in self.events if e.seq > after_seq] if include_events else [],
            last_event_seq=self.events[-1].seq if self.events else 0,
        )
        if not include_events:
            result["events_total"] = len(self.events)
        active = self.active_cli_round
        if active is not None:
            for key in ("usage", "stage_finished_at"):
                if active.get(key):
                    result[f"active_round_{key}"] = copy.deepcopy(active[key])
            for key in ("prechecks", "host_verification", "commit_preflight"):
                if active.get(key) is not None:
                    result[f"active_round_{key}"] = copy.deepcopy(active[key])
            result["active_round_completion_evidence"] = completion_evidence(active)
            if "upstream_handoff" in active:
                result["active_round_upstream_handoff"] = copy.deepcopy(active["upstream_handoff"])
        if self.approval and self.kind == "cli_exec" and (self.cli_spec or {}).get("sandbox") == "workspace-write":
            approval = result["approval"]
            if approval["commit_subject"] is None:
                try:
                    approval["commit_subject"] = resolve_commit_subject(self.label, self.task_id)
                except ValueError:
                    # Older persisted labels may be invalid. The approval can still supply a valid subject.
                    approval["commit_subject"] = ""
        # Automatic merges have no approval object until publication is reconciled.
        if self.pending_merge or (self.approval and self.approval.status == "pending"):
            for event in reversed(self.events):
                if self.approval and event.timestamp < self.approval.created_at:
                    break
                if event.event_type == "merge_failed":
                    if self.pending_merge and event.data.get("merge_id") != self.pending_merge["merge_id"]:
                        continue
                    result["merge_error"] = event.data.get("error") or event.message
                    break
        return result


_NOTICE_COPY = {
    "ai_auto_rework": ("warn", "自动返工", "AI 已发起返工", "本轮审查触发了自动返工策略。"),
    "waiting_for_approval": ("warn", "待你定夺", "已生成审批单", "本轮变更已提交人工审批。"),
    "approval_granted": ("ok", "已批准合入", "人工已批准合入", "任务已通过人工审批。"),
    "ai_auto_approved": ("ok", "AI 自动合入", "AI 已自动批准合入", "任务已通过自动审批策略。"),
    "approval_rejected": ("danger", "已驳回", "人工已驳回审批", "本轮审批被驳回，任务已停止。"),
    "approval_expired": ("muted", "审批过期", "审批单已过期", "审批期限内未收到决定，任务已停止。"),
    "completed": ("ok", "已完成", "任务已完成", "本轮执行已结束。"),
    "failed": ("danger", "执行失败", "任务执行失败", "执行因错误终止。"),
    "cancelled": ("muted", "已取消", "任务已取消", "任务收到取消请求后停止。"),
    "review_gate_authorized": ("info", "门禁通过", "人工已放行审查门禁", "人工已授权继续运行验证与审查。"),
    "rework_requested": ("warn", "人工返工", "人工已要求返工", "任务已进入下一轮返工队列。"),
    "round_rolled_back": ("info", "已回退轮次", "任务已回退到历史轮次", "任务已恢复到选定的轮次。"),
}
_NOTICE_COMMIT_PREFIX = re.compile(
    r"^(?:feat|fix|docs|style|refactor|perf|test|build|ci|chore|revert)(?:\([^)]*\))?!?:\s*", re.I,
)


def _notice_text(value: Any, limit: int, *, summary: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    # Keep a short plain-text excerpt of diagnostics or review prose.
    line = next((line.strip() for line in value.splitlines() if line.strip()), "")
    line = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)
    line = " ".join("".join(char for char in line if char.isprintable() or char.isspace()).split())
    if summary:
        line = "".join(re.split(r"(?<=[。！？])|(?<=[.!?])(?=\s)", line, maxsplit=2)[:2]).strip()
    return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"


def _notice_card(entry: OutboxEntry, rec: TaskRecord | None, event: TaskEvent | None) -> dict[str, Any]:
    kind, payload = entry.event_kind, entry.payload
    data = event.data if event else {}
    tone, label, headline, summary = _NOTICE_COPY.get(kind, ("info", "任务通知", "任务已更新", "已记录任务事件。"))
    round_no = payload.get("round") or 1
    checkpoint = payload.get("checkpoint_round")
    rework = kind in {"ai_auto_rework", "rework_requested"}
    rolled_back = kind == "round_rolled_back"
    stats_round = checkpoint or (max(1, round_no - 1) if rework else round_no)
    anchor = f"R{stats_round}"
    if rework and stats_round != round_no:
        anchor += f" → R{round_no}"
    queued_rollback = rolled_back and payload.get("status") == TaskStatus.QUEUED.value
    if rolled_back and checkpoint and checkpoint != round_no:
        anchor = f"R{checkpoint} → R{round_no}" if queued_rollback else f"R{round_no} → R{checkpoint}"

    # A legacy entry may outlive its approval or task. Use only matching historical details.
    approval = rec.approval if rec else None
    if approval and approval.approval_id != payload.get("approval_id"):
        approval = None
    round_data = next((item for item in reversed(rec.rounds if rec else []) if item.get("round") == stats_round
                       and (item.get("finished_at") or 0) <= entry.created_at), {})
    at_event = rec is not None and rec.next_event_seq == entry.task_event_seq + 1
    review = round_data.get("ai_review") or (rec.ai_review if rec and at_event else None) or {}
    merge_info = approval.merge_info if approval else None
    merge = data.get("merge_commit") or (merge_info or {}).get("merge_commit")
    commit = merge[:7] if isinstance(merge, str) and re.fullmatch(r"[0-9a-fA-F]{7,64}", merge) else None

    detail = data.get("summary")
    if kind in {"approval_granted", "ai_auto_approved"}:
        if payload.get("merged"):
            summary = f"变更已合入，提交 {commit}。" if commit else "本轮变更已合入目标分支。"
        else:
            headline = "AI 已自动批准任务" if kind == "ai_auto_approved" else "人工已批准任务"
            label = "AI 自动批准" if kind == "ai_auto_approved" else "已批准"
            summary = "审批已完成，本轮没有合入提交。"
    elif kind == "waiting_for_approval":
        detail = (approval.escalation_reason if approval else None) or review.get("summary") or detail
    elif kind == "ai_auto_rework":
        detail = review.get("summary") or data.get("instruction") or detail
    elif kind == "rework_requested":
        detail = data.get("instruction") or detail
    elif rolled_back:
        if checkpoint:
            summary = (f"已从 R{checkpoint} 恢复并排队返工。" if queued_rollback
                       else f"已恢复 R{checkpoint} 的变更并生成审批单。")
        detail = data.get("steer_note") or detail
    elif kind == "completed":
        detail = round_data.get("coder_summary") or (rec.final_message if rec and at_event else None) or detail
    elif kind == "failed":
        detail = data.get("error") or (rec.error if rec and at_event else None) or (event.message if event else None)
    elif kind == "cancelled" and data.get("reason") not in ("explicit_cancel", "user_requested"):
        detail = data.get("reason") or detail

    files = data.get("changed_files", approval.changed_files if approval else round_data.get("changed_files"))
    stat = data.get("diff_stat", approval.diff_stat if approval else round_data.get("diff_stat"))
    meta = [anchor]
    if commit and payload.get("merged"):
        meta.append(commit)
    else:
        if isinstance(stat, str) and "→" not in anchor:
            stat_summary = stat.rstrip().rsplit("\n", 1)[-1].strip()
            if re.match(r"\d+ files? changed\b", stat_summary):
                changes = {sign: count for count, sign in re.findall(
                    r", (\d{1,12}) (?:insertions?|deletions?)\(([+-])\)", stat_summary,
                )}
                if changes:
                    meta.append(f"+{changes.get('+', '0')} / -{changes.get('-', '0')}")
        if isinstance(files, list) and files:
            meta.append(f"{len(files)} 个文件")

    title = _NOTICE_COMMIT_PREFIX.sub("", _notice_text(rec.label, 160)) if rec else ""
    return {
        "tone": tone, "status_label": label, "headline": headline,
        "summary": _notice_text(detail, 160, summary=True) or summary,
        "task_title": _notice_text(title, 72) or "CLI 任务", "task_id": entry.task_id,
        "meta": " · ".join(meta), "created_at": float(entry.created_at),
    }


class TaskEngine:
    """Thread-safe mock task engine driven by timer ticks or explicit controller calls.

    Query methods (get_task, list_tasks) are strictly read-only and never advance state.
    """

    MAX_AUTO_RESUME = 1

    def __init__(
        self,
        mode: str,
        state_file: Path | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        approval_ttl_sec: int = 300,
        cli_approval_ttl_sec: int = 86400,
        delivery_clock: Callable[[], float] = time.time,
    ) -> None:
        self.mode = mode
        self.state_file = state_file
        self.on_event = on_event
        self.approval_ttl_sec = approval_ttl_sec
        self.cli_approval_ttl_sec = cli_approval_ttl_sec
        self._lock = threading.RLock()
        self._prune_lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._tasks: dict[str, TaskRecord] = {}
        self._pruned_dependency_statuses: dict[str, TaskStatus] = {}
        self._pruned_dependency_handoffs: dict[str, dict] = {}
        self._cli_process_started: dict[str, tuple[str, float]] = {}
        self._outbox: dict[str, OutboxEntry] = {}
        self._binding_tickets: dict[str, BindingTicket] = {}
        self._delivery_clock = delivery_clock
        self._committed_state: bytes | None = None
        self._state_uncertain = False
        self._writes_closed = False
        self._staged_events: list[tuple[str, TaskEvent]] = []
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_file:
            return
        try:
            committed = self.state_file.read_bytes()
        except FileNotFoundError:
            return
        self._restore_state(committed)
        self._committed_state = committed

    def _restore_state(self, committed: bytes | None) -> None:
        raw = json.loads(committed) if committed is not None else {}
        self._tasks = {}
        self._outbox = {key: OutboxEntry(**item) for key, item in raw.get("outbox", {}).items()}
        self._binding_tickets = {
            key: BindingTicket(**item) for key, item in raw.get("binding_tickets", {}).items()
        }
        self._pruned_dependency_statuses = {
            task_id: TaskStatus(status)
            for task_id, status in raw.get("pruned_dependency_statuses", {}).items()
        }
        self._pruned_dependency_handoffs = raw.get("pruned_dependency_handoffs", {})
        # Optional fields use TaskRecord's defaults when opening an older snapshot.
        # Ignore unrecognized keys and rehydrate only the nested records and enum.
        record_fields = {f.name for f in fields(TaskRecord) if f.init}
        for item in raw.get("tasks", []):
            values = {key: value for key, value in item.items() if key in record_fields}
            approval_raw = item.get("approval")
            approval = ApprovalRequest(**approval_raw) if approval_raw else None
            steers = [SteeringMessage(**s) for s in item.get("steering_messages", [])]
            events = [TaskEvent(**e) for e in item.get("events", [])]
            rounds = item.get("rounds")
            active_cli_round = item.get("active_cli_round")
            live_activity = item.get("live_activity")
            values.update(
                status=TaskStatus(item["status"]),
                current_step=item["current_step"], progress=item["progress"], require_approval=item["require_approval"],
                approval=approval, approval_history=self._load_approval_history(item.get("approval_history")),
                steering_messages=steers, events=events,
                next_event_seq=item.get("next_event_seq", len(events) + 1),
                next_steer_seq=item.get("next_steer_seq", len(steers) + 1),
                depends_on=list(item.get("depends_on", [])),
                rounds=rounds if isinstance(rounds, list) else [],
                active_cli_round=active_cli_round if isinstance(active_cli_round, dict) else None,
                live_activity=live_activity if isinstance(live_activity, dict) else {},
                usage=item.get("usage") or _task_usage(),
            )
            rec = TaskRecord(**values)
            for existing_round in rec.rounds:
                if isinstance(existing_round, dict):
                    existing_round.setdefault("usage", _task_usage())
                    existing_round.setdefault("duration_sec", self._round_duration(existing_round))
            if approval_raw and "review_bypassed" not in approval_raw:
                self._restore_legacy_review_gates(rec)
            self._tasks[rec.task_id] = rec

    @staticmethod
    def _load_approval_history(raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            return []
        history: list[dict[str, Any]] = []
        seen: set[str] = set()
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            approval_id = entry.get("approval_id")
            number = entry.get("round")
            source = entry.get("resolution_source")
            if (not isinstance(approval_id, str) or not approval_id.strip() or approval_id in seen
                    or type(number) is not int or number < 1
                    or entry.get("status") not in ("approved", "rejected", "expired", "rework", "continued", "superseded")
                    or not isinstance(entry.get("trusted"), bool) or "resolution_source" not in entry
                    or (source is not None and not isinstance(source, str))):
                continue
            timestamps = (entry.get("created_at"), entry.get("resolved_at"))
            try:
                if not all(type(timestamp) in (int, float) and math.isfinite(timestamp) for timestamp in timestamps):
                    continue
            except OverflowError:
                continue
            seen.add(approval_id)
            history.append(entry)
        return history

    @staticmethod
    def _restore_legacy_review_gates(rec: TaskRecord) -> None:
        """Recover missing-gate metadata for pending approvals created by the old dispatcher."""
        approval = rec.approval
        spec = rec.cli_spec or {}
        review = rec.ai_review or {}
        if (rec.kind != "cli_exec" or rec.status != TaskStatus.WAITING_FOR_APPROVAL
                or not approval or approval.status != "pending" or review.get("decision") != "escalated"
                or review.get("verdict") or not spec.get("repo_root")):
            return
        policy = _task_review_policy(spec, load_review_policy)
        run_reviewer = bool(spec.get("auto_review") and policy["enabled"])
        verify = bool(configured_verify_commands(policy, spec["repo_root"]))
        if not (spec.get("auto_review") or verify):
            return
        changes = {"changed_files": approval.changed_files, "diff_preview": approval.diff_preview}
        paths = protected_review_paths(changes, policy["protected_paths"])
        violations = check_build_contract(changes, policy.get("allowed_paths"), policy.get("forbidden_paths"))
        prechecks = review.get("prechecks")
        blocks = [f"path:{path}" for path in paths]
        if prechecks:
            blocks.extend(blocking_precheck_scopes(prechecks))
        hook_prefix = "before_review_hook_failed: "
        hook_error = review.get("review_error") or ""
        if hook_error.startswith(hook_prefix):
            blocks.append(review_gate_scope("on_before_review", hook_error.removeprefix(hook_prefix),
                                            approval.changed_files))
        commit = review.get("commit_preflight")
        if commit and not commit["all_passed"]:
            blocks.append(review_gate_scope("commit_preflight", commit["reason"], approval.changed_files))
        if not (blocks or violations):
            return
        if (paths or hook_error or violations) and not prechecks and approval.changed_files:
            approval.missing_gates.append("prechecks")
        host = review.get("host_verification") or {}
        if verify and (not host or host.get("snapshot_matches") is False):
            approval.missing_gates.append("host_verification")
        if run_reviewer and approval.changed_files:
            approval.missing_gates.append("ai_review")
        approval.review_bypassed = bool(approval.missing_gates)
        if not violations:
            approval.review_gate_blocks = blocks
            approval.can_continue_review = bool(approval.review_bypassed and blocks and approval.snapshot)

    def close_writes(self) -> None:
        """Fence callbacks and requests that outlive daemon shutdown."""
        with self._lock:
            self._writes_closed = True

    def _require_writable_state(self) -> None:
        if self._writes_closed:
            raise StateCommitError("The daemon has stopped writing task state")
        if self._state_uncertain:
            raise StateCommitError("Task state durability is uncertain. Restart the daemon before writing or claiming notices.")

    def _require_delivery_state(self) -> None:
        if self.state_file is None:
            raise OSError("Conversation delivery requires a persistent task engine")
        self._require_writable_state()

    def _write_snapshot(self, snapshot: bytes) -> None:
        path = self.state_file
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        # Windows supports flushing the temporary file and replacing it atomically,
        # but a directory is not a valid fsync target there.
        directory = None if os.name == "nt" else os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as temp:
                temp_path = Path(temp.name)
                temp.write(snapshot)
                temp.flush()
                os.fsync(temp.fileno())
            try:
                os.replace(temp_path, path)
                if directory is not None:
                    os.fsync(directory)
            except OSError:
                # A replacement or directory sync can report failure after making the
                # new file visible. Only publish it after checking and syncing it again.
                self._state_uncertain = True
                try:
                    try:
                        visible = path.read_bytes()
                    except FileNotFoundError:
                        visible = None
                    if visible == snapshot:
                        if directory is not None:
                            os.fsync(directory)
                        self._state_uncertain = False
                        return
                    if visible == self._committed_state:
                        self._state_uncertain = False
                except OSError:
                    pass
                raise
        finally:
            if directory is not None:
                with suppress(OSError):
                    os.close(directory)
            if temp_path is not None:
                with suppress(OSError):
                    temp_path.unlink()

    def _save_state(self) -> None:
        # All writers hold _lock. Publish events only after the whole snapshot commits.
        if self.state_file:
            try:
                self._require_writable_state()
                snapshot = json.dumps({
                    "mode": self.mode,
                    "saved_at": time.time(),
                    "tasks": [asdict(rec) for rec in self._tasks.values()],
                    "pruned_dependency_statuses": self._pruned_dependency_statuses,
                    "pruned_dependency_handoffs": self._pruned_dependency_handoffs,
                    "outbox": {key: asdict(entry) for key, entry in self._outbox.items()},
                    "binding_tickets": {key: asdict(ticket) for key, ticket in self._binding_tickets.items()},
                }, indent=2, ensure_ascii=False).encode("utf-8")
                self._write_snapshot(snapshot)
            except Exception as exc:
                self._restore_state(self._committed_state)
                self._staged_events.clear()
                if isinstance(exc, StateCommitError):
                    raise
                raise StateCommitError("Task state could not be committed") from exc
            self._committed_state = snapshot
        self._cond.notify_all()
        events, self._staged_events = self._staged_events, []
        if self.on_event:
            for task_id, event in events:
                with suppress(Exception):
                    self.on_event(task_id, asdict(event))

    def _emit(
        self, rec: TaskRecord, event_type: str, message: str, data: dict[str, Any] | None = None, *,
        notice: bool = False,
    ) -> None:
        now = time.time()
        ev = TaskEvent(
            seq=rec.next_event_seq,
            timestamp=now,
            event_type=event_type,
            message=message,
            data=data or {},
        )
        rec.next_event_seq += 1
        rec.updated_at = now
        rec.events.append(ev)
        if rec.active_cli_round is not None and (stage := _CLI_STAGE_COMPLETION_EVENTS.get(event_type)):
            rec.active_cli_round.setdefault("stage_finished_at", {})[stage] = now
        if notice and rec.origin_host_scope and rec.origin_conversation_id:
            event_id = f"v1:{rec.task_id}:{ev.seq}"
            approval = rec.approval
            entry = OutboxEntry(
                event_id=event_id, task_id=rec.task_id, task_event_seq=ev.seq, event_kind=event_type,
                origin_host_scope=rec.origin_host_scope, origin_conversation_id=rec.origin_conversation_id,
                created_at=now, payload={
                    "version": 1, "status": rec.status.value, "round": rec.rework_count + 1,
                    "approval_id": ev.data.get("approval_id") or (approval.approval_id if approval else None),
                    "checkpoint_round": ev.data.get("target_round") or (approval.checkpoint_round if approval else None),
                    "merged": event_type in {"approval_granted", "ai_auto_approved"}
                    and bool(approval and approval.merge_info and approval.merge_info.get("merge_commit")),
                },
            )
            entry.payload["notice_card"] = _notice_card(entry, rec, ev)
            self._outbox[event_id] = entry
        self._staged_events.append((rec.task_id, ev))

    def issue_binding_ticket(
        self, host_scope: str, conversation_id: str, tool_name: str, arguments: dict[str, Any],
    ) -> str:
        with self._lock:
            self._require_delivery_state()
            if tool_name != "start_cli_task":
                raise ValueError("Binding tickets are only issued for start_cli_task")
            digest = _binding_digest(arguments)
            now = self._delivery_clock()
            self._binding_tickets = {
                key: ticket for key, ticket in self._binding_tickets.items() if ticket.expires_at > now
            }
            nonce = secrets.token_urlsafe(32)
            self._binding_tickets[hashlib.sha256(nonce.encode()).hexdigest()] = BindingTicket(
                host_scope, conversation_id, tool_name, digest, now + BINDING_TTL_SEC,
            )
            self._save_state()
            return nonce

    def start_bound_cli_task(
        self, nonce: str, host_scope: str, conversation_id: str, arguments: dict[str, Any],
        resolve: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> tuple[dict[str, Any], bool]:
        """Validate and consume a ticket under the same lock as the task creation."""
        with self._lock:
            self._require_delivery_state()
            ticket = self._binding_tickets.get(hashlib.sha256(nonce.encode()).hexdigest())
            if ticket is None or ticket.expires_at <= self._delivery_clock():
                raise ValueError("Invalid or expired origin binding ticket")
            if (ticket.origin_host_scope != host_scope or ticket.origin_conversation_id != conversation_id
                    or ticket.tool_name != "start_cli_task" or ticket.arguments_digest != _binding_digest(arguments)):
                raise ValueError("Origin binding ticket does not match this conversation or task request")
            if ticket.task_id:
                return self._tasks[ticket.task_id].to_dict(), False
            return self.start_cli_task(**resolve(arguments), _binding=ticket), True

    def start_task(
        self,
        label: str = "mock-job",
        duration_sec: int = 40,
        total_steps: int = 5,
        require_approval: bool = False,
        approval_step: int = 2,
        fail_at_step: int | None = None,
        max_runtime_sec: int = 180,
    ) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            task_id = f"task_{uuid.uuid4().hex[:10]}"
            duration_sec = max(1, min(int(duration_sec), 300))
            total_steps = max(2, min(int(total_steps), 20))
            max_runtime_sec = max(duration_sec + 10, min(int(max_runtime_sec), 600))
            rec = TaskRecord(
                task_id=task_id,
                label=label,
                mode=self.mode,
                status=TaskStatus.QUEUED,
                created_at=now,
                updated_at=now,
                duration_sec=duration_sec,
                max_runtime_sec=max_runtime_sec,
                total_steps=total_steps,
                require_approval=require_approval,
                approval_step=min(max(1, approval_step), total_steps),
                fail_at_step=fail_at_step,
            )
            self._emit(rec, "queued", f"Task {task_id} queued (label={label}, duration={duration_sec}s)")
            self._tasks[task_id] = rec
            self._save_state()
            return rec.to_dict()

    def start_cli_task(
        self,
        prompt: str,
        repo_root: str,
        label: str = "cli-job",
        agent: str = "codex",
        sandbox: str = "read-only",
        model: str | None = None,
        effort: str | None = None,
        timeout_sec: int = 300,
        max_runtime_sec: int = 900,
        depends_on: list[str] | None = None,
        role: str | None = None,
        auto_review: bool | None = None,
        review_policy: dict[str, Any] | None = None,
        allowed_paths: list[str] | None = None,
        forbidden_paths: list[str] | None = None,
        verify_commands: list[Any] | None = None,
        handoff_mode: str | None = None,
        acceptance_criteria: list[str] | None = None,
        *, _binding: BindingTicket | None = None,
    ) -> dict[str, Any]:
        """Queue a real local CLI execution task managed by TaskEngine."""
        with self._lock:
            now = time.time()
            task_id = f"task_{uuid.uuid4().hex[:10]}"
            timeout_sec = max(5, min(int(timeout_sec), 1800))
            if sandbox == "workspace-write":
                resolve_commit_subject(label, task_id)
            max_runtime_sec = max(timeout_sec + 60, min(int(max_runtime_sec), 3600))
            if depends_on is not None and (not isinstance(depends_on, list) or any(
                not isinstance(dep, str) or not dep.strip() for dep in depends_on
            )):
                raise ValueError("depends_on must be a list of non-empty task IDs")
            deps = list(dict.fromkeys(dep.strip() for dep in (depends_on or [])))
            cli_spec = {
                **handoff_options(handoff_mode, acceptance_criteria),
                "agent": agent,
                "prompt": prompt,
                "repo_root": repo_root,
                "sandbox": sandbox,
                "model": model,
                "effort": effort,
                "timeout_sec": timeout_sec,
                "role": role,
            }
            if auto_review is not None:
                cli_spec["auto_review"] = auto_review
            if review_policy is not None:
                cli_spec["review_policy"] = review_policy
            if allowed_paths is not None:
                cli_spec["allowed_paths"] = list(allowed_paths)
            if forbidden_paths is not None:
                cli_spec["forbidden_paths"] = list(forbidden_paths)
            if verify_commands is not None:
                cli_spec["verify_commands"] = list(verify_commands)
            rec = TaskRecord(
                task_id=task_id,
                label=label,
                mode=self.mode,
                status=TaskStatus.QUEUED,
                created_at=now,
                updated_at=now,
                duration_sec=timeout_sec,
                max_runtime_sec=max_runtime_sec,
                total_steps=1,
                require_approval=(sandbox == "workspace-write"),
                kind="cli_exec",
                cli_spec=cli_spec,
                depends_on=deps,
                origin_conversation_id=_binding.origin_conversation_id if _binding else None,
                origin_host_scope=_binding.origin_host_scope if _binding else None,
            )
            self._emit(
                rec,
                "queued",
                f"CLI task {task_id} queued (agent={agent}, sandbox={sandbox}, role={role})",
                {"agent": agent, "sandbox": sandbox, "role": role, "depends_on": deps},
            )
            self._tasks[task_id] = rec
            if _binding is not None:
                _binding.task_id = task_id
            self._save_state()
            return rec.to_dict()

    def retry_cli_task(self, task_id: str) -> tuple[bool, dict[str, Any] | str]:
        """Queue a fresh attempt without changing the original task's history."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.kind != "cli_exec":
                return False, f"Retry is only supported for cli_exec tasks (got {rec.kind})"
            if rec.status not in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
                return False, f"Cannot retry task {task_id} in status {rec.status.value}"
            if not rec.cli_spec:
                return False, f"Task {task_id} has no CLI spec"
            spec = dict(rec.cli_spec)
            spec.pop("resume_instruction", None)
            spec.pop("resume_from_thread", None)
            return True, self.start_cli_task(
                **spec,
                label=rec.label,
                max_runtime_sec=rec.max_runtime_sec,
                depends_on=rec.depends_on,
            )

    def resume_cli_task(
        self,
        task_id: str,
        instruction: str | None = None,
        timeout_sec: int | None = None,
        source: str = "local_api",
    ) -> tuple[bool, dict[str, Any] | str]:
        """Resume a failed/cancelled cli_exec task in-place using its existing worktree and thread_id."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.kind != "cli_exec":
                return False, f"Resume is only supported for cli_exec tasks (got {rec.kind})"
            if rec.status not in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
                return False, f"Cannot resume task {task_id} in status {rec.status.value}"
            if not rec.cli_spec:
                return False, f"Task {task_id} has no CLI spec"
            if rec.pending_cleanup:
                return False, "Worktree cleanup is pending"
            if instruction is not None and not isinstance(instruction, str):
                return False, "instruction must be a string or null"
            if timeout_sec is not None and (type(timeout_sec) is not int or timeout_sec <= 0):
                return False, "timeout_sec must be a positive integer"
            if not isinstance(source, str) or not source.strip():
                return False, "source must be a non-empty string"
            if rec.worktree_path and not Path(rec.worktree_path).is_dir():
                return False, f"Worktree no longer exists on disk: {rec.worktree_path}"
            if not rec.worktree_path and not rec.thread_id:
                return False, f"Task {task_id} has neither a preserved worktree nor a thread_id to resume"

            now = time.time()
            old_timeout = int(rec.cli_spec.get("timeout_sec", 300))
            if timeout_sec is not None:
                new_timeout = max(5, min(int(timeout_sec), 1800))
            else:
                new_timeout = max(old_timeout, 600)
            note = (instruction or "").strip() or (
                "请在当前工作区继续完成剩余修改，运行相关测试并核验结果，最终使用简明中文汇报。"
            )
            self._queue_cli_resume(rec, note, now, source=source)
            rec.cli_spec["timeout_sec"] = new_timeout
            rec.duration_sec = new_timeout
            rec.max_runtime_sec = max(rec.max_runtime_sec, int(now - rec.created_at) + new_timeout + 60)
            self._emit(
                rec,
                "resumed",
                f"Task {task_id} resumed in-place (#{rec.rework_count}, timeout={new_timeout}s) by {source}",
                {"source": source, "instruction": note, "timeout_sec": new_timeout, "rework_count": rec.rework_count},
            )
            self._save_state()
            return True, rec.to_dict()

    def auto_resume_cli_task(
        self, task_id: str, instruction: str, *, source: str = "auto_timeout_resume",
        reason: str = "cli_timeout",
        checkpoint_ref: str | None = None,
        snapshot: tuple[str, str] | list[str] | None = None,
    ) -> tuple[bool, str]:
        """Queue another execution of a timed-out CLI session within its retry limit."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.kind != "cli_exec" or rec.status != TaskStatus.RUNNING or not rec.cli_spec:
                return False, "任务未处于可自动续跑状态"
            if not isinstance(rec.thread_id, str) or not rec.thread_id.strip():
                return False, "任务没有可续跑的 thread_id"
            if rec.auto_resume_count >= self.MAX_AUTO_RESUME:
                return False, "任务已达到自动续跑上限"
            if rec.cli_spec.get("sandbox") == "workspace-write" and (
                not rec.worktree_path or not Path(rec.worktree_path).is_dir()
            ):
                return False, "任务的隔离工作区目录不存在"

            now = time.time()
            self._finish_cli_round(
                rec, "failed", finished_at=now, checkpoint_ref=checkpoint_ref, snapshot=snapshot,
            )
            rec.auto_resume_count += 1
            self._queue_cli_resume(rec, instruction, now, source=source, steering_source="automatic")
            self._emit(rec, "auto_timeout_resume", f"CLI 超时后自动续跑（第 {rec.auto_resume_count} 次）", {
                "source": source, "reason": reason, "instruction": instruction,
                "auto_resume_count": rec.auto_resume_count, "rework_count": rec.rework_count,
            })
            self._save_state()
            return True, "已排队自动续跑"

    def _queue_cli_resume(
        self, rec: TaskRecord, instruction: str, now: float, *, source: str, steering_source: str = "unknown",
    ) -> None:
        self._supersede_pending_approval(rec, now, source=source)
        rec.cli_spec = {
            **(rec.cli_spec or {}),
            "resume_instruction": instruction,
            "resume_from_thread": bool(rec.thread_id),
        }
        rec.steering_messages.append(SteeringMessage(rec.next_steer_seq, now, instruction, steering_source, rec.rework_count + 2))
        rec.next_steer_seq += 1
        rec.rework_count += 1
        rec.error = None
        rec.approval = None
        rec.pid = None
        rec.progress = 0.0
        rec.set_status(TaskStatus.QUEUED)

    def list_ready_cli_tasks(self) -> list[dict[str, Any]]:
        """Return queued cli_exec tasks whose depends_on are all COMPLETED."""
        with self._lock:
            self._require_writable_state()
            ready: list[dict[str, Any]] = []
            for rec in self._tasks.values():
                if rec.kind != "cli_exec" or rec.status != TaskStatus.QUEUED:
                    continue
                if rec.approval and rec.approval.status == "continued" and self._pid_alive(rec.pid):
                    continue
                if self._deps_satisfied(rec):
                    ready.append(rec.to_dict())
            return ready

    def _deps_satisfied(self, rec: TaskRecord) -> bool:
        for dep_id in rec.depends_on:
            if self._dependency_status(dep_id) != TaskStatus.COMPLETED:
                return False
        return True

    def _dependency_status(self, task_id: str) -> TaskStatus | None:
        dep = self._tasks.get(task_id)
        return dep.status if dep else self._pruned_dependency_statuses.get(task_id)

    def dependency_statuses(self, task_ids: list[str]) -> dict[str, TaskStatus | None]:
        """Snapshot the same live and pruned statuses used by the scheduler."""
        with self._lock:
            return {task_id: self._dependency_status(task_id) for task_id in task_ids}

    def _dependency_handoff(self, task_id: str) -> dict:
        dep = self._tasks.get(task_id)
        if dep is not None:
            return source_summary(dep, WorktreeManager.resolve_commit_id)
        return self._pruned_dependency_handoffs.get(task_id, {
            "task_id": task_id, "round": None, "unavailable": "pruned_status_only",
        })

    def _bind_upstream_handoff(self, rec: TaskRecord) -> None:
        active = rec.active_cli_round
        if not rec.depends_on or active is None or "upstream_handoff" in active:
            return
        # A reopened review uses exactly what its coder received, including pre-D03 rounds.
        if (rec.approval and rec.approval.status == "continued") or not self._deps_satisfied(rec):
            return
        for previous in reversed(rec.rounds):
            if "upstream_handoff" in previous:
                active["upstream_handoff"] = previous["upstream_handoff"]
                return
        mode = (rec.cli_spec or {}).get("handoff_mode", "summary")
        active["upstream_handoff"] = freeze_handoff(rec.depends_on, mode, self._dependency_handoff)

    def update_cli_execution(
        self, task_id: str, rework_count: int, update: Callable[[], Any], *,
        require_queued: bool = False,
    ) -> Any:
        """Apply a worker write only to its own execution round.

        Resume/rework advances rework_count under this same lock. Keep the
        comparison and write atomic so a cancelled worker cannot revive a task
        or overwrite the queued state, PID, events or result of a resumed round.
        """
        with self._lock:
            self._require_writable_state()
            rec = self._tasks.get(task_id)
            if (not rec or rec.rework_count != rework_count
                    or rec.status not in {TaskStatus.QUEUED, TaskStatus.RUNNING}
                    or (require_queued and rec.status != TaskStatus.QUEUED)):
                return False, "执行轮次或状态已变化，忽略旧 worker 写入"
            if require_queued and not self._deps_satisfied(rec):
                return False, "任务依赖尚未完成"
            return update()

    @staticmethod
    def _cli_round_steering(rec: TaskRecord) -> str | None:
        if rec.rework_count and rec.steering_messages:
            return rec.steering_messages[-1].instruction
        return None

    @staticmethod
    def _cli_round_dispatch_at(rec: TaskRecord, started_at: float) -> float:
        if not rec.rework_count:
            return rec.created_at
        return next((
            event.timestamp for event in reversed(rec.events)
            if event.event_type in _CLI_REQUEUE_EVENTS and event.data.get("rework_count") == rec.rework_count
        ), started_at)

    def _start_cli_round(self, rec: TaskRecord, now: float) -> None:
        if rec.active_cli_round is None:
            rec.active_cli_round = {
                "started_at": now,
                "steering_instruction": self._cli_round_steering(rec),
                "stage_finished_at": {"dispatch": self._cli_round_dispatch_at(rec, now)},
            }

    @staticmethod
    def _cli_process_stage(rec: TaskRecord, role: str = "coder") -> str:
        # The primary process keeps its existing activity and usage role in read-only tasks.
        if role == "reviewer" or (rec.cli_spec or {}).get("sandbox", "read-only") == "read-only":
            return "reviewer"
        return "coder"

    @staticmethod
    def _round_duration(round_data: dict[str, Any]) -> float:
        started, finished = round_data.get("started_at"), round_data.get("finished_at")
        return max(0.0, finished - started) if isinstance(started, (int, float)) and isinstance(finished, (int, float)) else 0.0

    def _finish_cli_round(
        self, rec: TaskRecord, outcome: str, *, finished_at: float | None = None,
        final_message: str | None = None, changed_files: list[str] | None = None,
        diff_stat: str | None = None, host_verification: dict[str, Any] | None = None,
        ai_review: dict[str, Any] | None = None,
        prechecks: dict[str, Any] | None = None,
        checkpoint_ref: str | None = None,
        snapshot: tuple[str, str] | list[str] | None = None,
        zero_diff: bool | None = None,
    ) -> None:
        number = rec.rework_count + 1
        if rec.kind != "cli_exec" or any(
            isinstance(item, dict) and item.get("round") == number for item in rec.rounds
        ):
            return

        finished_at = time.time() if finished_at is None else finished_at
        proc = self._cli_process_started.pop(rec.task_id, None)
        if proc:
            role, start = proc
            self._update_cli_activity(rec, role=role, duration_sec=time.monotonic() - start)
        active = rec.active_cli_round or {}
        stages = active.get("stage_finished_at", {}).copy()
        if "dispatch" not in stages:
            stages["dispatch"] = self._cli_round_dispatch_at(rec, active.get("started_at") or finished_at)
        if proc:
            stages.setdefault(self._cli_process_stage(rec, proc[0]), finished_at)
        if self._cli_process_stage(rec) == "coder" and active.get("started_at") is not None and (
            outcome in {"completed", "waiting_for_approval", "auto_approved", "auto_rework"}
            or active.get("coder_summary") or rec.live_activity["phase"] in _CLI_POST_CODING_PHASES
        ):
            stages.setdefault("coder", finished_at)
        if ai_review and (ai_review.get("verdict") or ai_review.get("summary")):
            stages.setdefault("reviewer", finished_at)
        if outcome != "waiting_for_approval":
            stages["decision"] = finished_at
        if host_verification is None:
            host_verification = (ai_review or {}).get("host_verification", active.get("host_verification"))
        if prechecks is None:
            prechecks = (ai_review or {}).get("prechecks", active.get("prechecks"))
        data = {
            "round": number,
            "rework_count": rec.rework_count,
            "started_at": active.get("started_at"),
            "finished_at": finished_at,
            "stage_finished_at": stages,
            "coder_summary": final_message if final_message is not None else active.get("coder_summary"),
            "steering_instruction": active.get("steering_instruction", self._cli_round_steering(rec)),
            "changed_files": changed_files if changed_files is not None else active.get("changed_files", []),
            "diff_stat": diff_stat if diff_stat is not None else active.get("diff_stat", ""),
            "host_verification": host_verification,
            "ai_review": ai_review,
            "outcome": outcome,
            "process_exit_ok": active.get("process_exit_ok"),
            "zero_diff": zero_diff if zero_diff is not None else active.get("zero_diff"),
            "usage": active.get("usage") or _task_usage(),
        }
        data["completion_evidence"] = completion_evidence(data)
        if "upstream_handoff" in active:
            data["upstream_handoff"] = active["upstream_handoff"]
        if prechecks is not None:
            data["prechecks"] = prechecks
        if combined := (ai_review or {}).get("combined_verification"):
            data["combined_verification"] = combined
        commit_preflight = active.get("commit_preflight", (ai_review or {}).get("commit_preflight"))
        if commit_preflight is not None:
            data["commit_preflight"] = commit_preflight
        if snapshot is None:
            snapshot = active.get("snapshot")
            checkpoint_ref = checkpoint_ref or active.get("checkpoint_ref")
        if checkpoint_ref is not None:
            data["checkpoint_ref"] = checkpoint_ref
        if snapshot is not None:
            data["snapshot"] = list(snapshot)
        data["duration_sec"] = self._round_duration(data)
        rec.rounds.append(copy.deepcopy(data))
        rec.active_cli_round = None

    def mark_cli_running(
        self,
        task_id: str,
        pid: int | None = None,
        worktree_path: str | None = None,
        worktree_branch: str | None = None,
        base_branch: str | None = None,
        base_commit: str | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.status in TERMINAL_STATUSES:
                return False, f"Task {task_id} already terminal ({rec.status.value})"
            if rec.kind == "cli_exec":
                # The runtime limit is measured from creation, including any time spent queued.
                now = time.time()
                spec_timeout = int((rec.cli_spec or {}).get("timeout_sec", 120))
                elapsed = math.ceil(now - rec.created_at)
                rec.max_runtime_sec = max(rec.max_runtime_sec, elapsed + spec_timeout + 60)
                if rec.status == TaskStatus.QUEUED:
                    self._start_cli_round(rec, now)
                    self._bind_upstream_handoff(rec)
            rec.set_status(TaskStatus.RUNNING)
            if rec.approval and rec.approval.status == "continued":
                rec.pid = None
                rec.set_phase("prechecking", time.time())
            if pid is not None:
                rec.pid = pid
            if worktree_path is not None:
                rec.worktree_path = worktree_path
            if worktree_branch is not None:
                rec.worktree_branch = worktree_branch
            if base_branch is not None:
                rec.base_branch = base_branch
            if base_commit is not None:
                rec.base_commit = base_commit
            self._emit(
                rec,
                "started",
                f"CLI task {task_id} running (pid={rec.pid}, worktree={rec.worktree_path})",
                {"pid": rec.pid, "worktree_path": rec.worktree_path, "worktree_branch": rec.worktree_branch},
            )
            self._save_state()
            return True, rec.to_dict()

    @staticmethod
    def _pid_alive(pid: int | None) -> bool:
        return is_pid_alive(pid)

    def recover_orphaned_cli_tasks(self) -> list[str]:
        """Requeue continued reviews and fail other running tasks whose process is gone."""
        recovered: list[str] = []
        with self._lock:
            for rec in self._tasks.values():
                if rec.kind != "cli_exec" or rec.status != TaskStatus.RUNNING or rec.pending_merge:
                    continue
                if rec.approval and rec.approval.status == "continued":
                    # A surviving subprocess must exit before another worker can use this worktree.
                    if rec.active_cli_round:
                        for key in ("prechecks", "commit_preflight", "host_verification"):
                            rec.active_cli_round.pop(key, None)
                        rec.active_cli_round["stage_finished_at"] = {
                            key: at for key, at in rec.active_cli_round.get("stage_finished_at", {}).items()
                            if key in {"dispatch", "coder"}
                        }
                    rec.set_status(TaskStatus.QUEUED)
                    self._emit(rec, "review_gate_requeued", "重启后重新排队验证与审查",
                               {"approval_id": rec.approval.approval_id})
                    recovered.append(rec.task_id)
                elif not self._pid_alive(rec.pid):
                    self._finish_cli_round(rec, "failed")
                    rec.pid = None
                    rec.set_status(TaskStatus.FAILED)
                    rec.error = "daemon_restarted_orphaned_process"
                    self._emit(
                        rec,
                        "failed",
                        "Task failed after daemon restart (orphaned CLI process no longer running)",
                        {"error": rec.error, "worktree_path": rec.worktree_path},
                        notice=True,
                    )
                    recovered.append(rec.task_id)
            if recovered:
                self._save_state()
        return recovered

    def set_cli_pid(self, task_id: str, pid: int | None) -> None:
        with self._lock:
            rec = self._tasks.get(task_id)
            if rec:
                rec.pid = pid
                self._save_state()

    def record_cli_event(
        self,
        task_id: str,
        event_type: str,
        message: str,
        data: dict[str, Any] | None = None,
        thread_id: str | None = None,
        final_message: str | None = None,
        *,
        phase: str | None = None,
        activity: dict[str, Any] | None = None,
        usage_delta: dict[str, Any] | None = None,
        role: str = "coder",
        replace_usage: bool = False,
    ) -> None:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.status in TERMINAL_STATUSES:
                return
            if thread_id:
                rec.thread_id = thread_id
            if final_message:
                rec.final_message = final_message
                if rec.active_cli_round is not None:
                    rec.active_cli_round["coder_summary"] = final_message
            self._update_cli_activity(rec, phase=phase, activity=activity, usage_delta=usage_delta,
                                      role=role, replace_usage=replace_usage)
            self._emit(rec, event_type, message, data)
            self._save_state()

    def record_cli_activity(
        self, task_id: str, *, phase: str | None = None, activity: dict[str, Any] | None = None,
        usage_delta: dict[str, Any] | None = None, role: str = "coder", duration_sec: float | None = None,
        process_started_at: float | None = None, process_finished_at: float | None = None,
    ) -> bool:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.kind != "cli_exec" or rec.status not in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
                return False
            if process_started_at is not None and rec.status == TaskStatus.RUNNING and role in _CLI_ROLES:
                self._cli_process_started[task_id] = (role, process_started_at)
            if duration_sec is not None:
                self._cli_process_started.pop(task_id, None)
                if rec.active_cli_round is not None and role in _CLI_ROLES:
                    stage = self._cli_process_stage(rec, role)
                    stamp = time.time() if process_finished_at is None else process_finished_at
                    rec.active_cli_round.setdefault("stage_finished_at", {}).setdefault(stage, stamp)
            self._update_cli_activity(rec, phase=phase, activity=activity, usage_delta=usage_delta,
                                      role=role, duration_sec=duration_sec)
            if phase or activity or usage_delta or duration_sec is not None:
                self._save_state()
            return True

    def _update_cli_activity(
        self, rec: TaskRecord, *, phase: str | None = None, activity: dict[str, Any] | None = None,
        usage_delta: dict[str, Any] | None = None, role: str = "coder", duration_sec: float | None = None,
        replace_usage: bool = False,
    ) -> None:
        if rec.kind != "cli_exec" or rec.status not in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
            return
        if phase or activity:
            now = time.time()
            if phase:
                if (rec.active_cli_round is not None and rec.live_activity["phase"] == "coding"
                        and phase in _CLI_POST_CODING_PHASES and self._cli_process_stage(rec) == "coder"):
                    rec.active_cli_round.setdefault("stage_finished_at", {}).setdefault("coder", now)
                rec.set_phase(phase, now)
                if phase == "creating_worktree":
                    self._start_cli_round(rec, now)
            if activity and role in (*_CLI_ROLES, "system"):
                recent = rec.live_activity["recent"]
                recent.append({
                    "ts": now,
                    "seq": recent[-1]["seq"] + 1 if recent else 1,
                    "kind": activity["kind"],
                    "summary": activity["summary"],
                    "target": activity.get("target"),
                    "source": role,
                })
                del recent[:-_ACTIVITY_LIMIT]
                rec.live_activity["current_action"] = activity["summary"]
            rec.updated_at = now

        if rec.active_cli_round is None or role not in _CLI_ROLES or (not usage_delta and duration_sec is None):
            return
        active = rec.active_cli_round
        ledger = active.get("usage") or _task_usage()
        previous = ledger[role]
        delta = dict(usage_delta or {})
        if duration_sec is not None:
            delta["duration_sec"] = max(0.0, duration_sec)
        if replace_usage:
            ledger[role] = _sum_usage({"duration_sec": previous["duration_sec"]}, delta)
        else:
            ledger[role] = _sum_usage(previous, delta)
        active["usage"] = _task_usage(ledger)
        finished = (round_data.get("usage") or {} for round_data in rec.rounds if isinstance(round_data, dict))
        rec.usage = _task_usage(*finished, active["usage"])

    def record_cli_round_progress(
        self, task_id: str, changed_files: list[str], diff_stat: str, *,
        final_message: str | None = None, host_verification: dict[str, Any] | None = None,
        prechecks: dict[str, Any] | None = None, clear_prechecks: bool = False, zero_diff: bool | None = None,
    ) -> None:
        """Save review inputs already available if the round is interrupted."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.status != TaskStatus.RUNNING or rec.active_cli_round is None:
                return
            rec.active_cli_round.update(changed_files=list(changed_files), diff_stat=diff_stat)
            if zero_diff is not None:
                rec.active_cli_round["zero_diff"] = zero_diff
            if final_message is not None:
                rec.active_cli_round["coder_summary"] = final_message
            if host_verification is not None:
                rec.active_cli_round["host_verification"] = copy.deepcopy(host_verification)
            if prechecks is not None or clear_prechecks:
                rec.active_cli_round["prechecks"] = copy.deepcopy(prechecks)
            self._save_state()

    def record_cli_process_exit(self, task_id: str) -> None:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.status != TaskStatus.RUNNING or rec.active_cli_round is None:
                return
            rec.active_cli_round["process_exit_ok"] = True
            self._save_state()

    def record_cli_commit_preflight(self, task_id: str, result: dict[str, Any] | None) -> None:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.status != TaskStatus.RUNNING or rec.active_cli_round is None:
                return
            rec.active_cli_round["commit_preflight"] = copy.deepcopy(result)
            self._save_state()

    def set_cli_waiting_approval(
        self,
        task_id: str,
        operation: str,
        changed_files: list[str],
        diff_stat: str,
        diff_preview: str,
        final_message: str | None = None,
        escalation_reason: str | None = None,
        ai_review: dict[str, Any] | None = None,
        snapshot: tuple[str, str] | list[str] | None = None,
        *,
        host_verification: dict[str, Any] | None = None,
        prechecks: dict[str, Any] | None = None,
        checkpoint_ref: str | None = None,
        merge_error: str | None = None,
        missing_gates: list[str] | None = None,
        review_gate_blocks: list[str] | None = None,
        zero_diff: bool | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.status in TERMINAL_STATUSES:
                return False, f"Task {task_id} already terminal ({rec.status.value})"
            norm_snapshot = (
                [str(snapshot[0]), str(snapshot[1])]
                if isinstance(snapshot, (list, tuple)) and len(snapshot) == 2
                else None
            )
            approval_fields = dict(
                operation=operation,
                diff_stat=diff_stat,
                changed_files=list(changed_files),
                diff_preview=diff_preview,
                escalation_reason=escalation_reason,
                snapshot=norm_snapshot,
                review_bypassed=bool(missing_gates),
                missing_gates=list(missing_gates or []),
                can_continue_review=bool(missing_gates and review_gate_blocks and norm_snapshot),
                review_gate_blocks=list(review_gate_blocks or []),
            )
            previous = rec.approval
            reuse_approval = (
                rec.status == TaskStatus.WAITING_FOR_APPROVAL and previous is not None
                and previous.status == "pending" and previous.checkpoint_round is None
                and all(getattr(previous, key) == value for key, value in approval_fields.items())
            )
            if (reuse_approval and not merge_error and ai_review == rec.ai_review
                    and (not final_message or final_message == rec.final_message)):
                return True, rec.to_dict()

            if final_message:
                rec.final_message = final_message
            rec.ai_review = ai_review
            if not reuse_approval:
                now = time.time()
                self._supersede_pending_approval(rec, now, source="task_engine")

                approval_id = f"apr_{uuid.uuid4().hex[:8]}"
                rec.approval = ApprovalRequest(
                    approval_id=approval_id, task_id=task_id,
                    created_at=now, expires_at=now + self.cli_approval_ttl_sec, **approval_fields,
                )
                rec.pid = None
                self._finish_cli_round(
                    rec, "waiting_for_approval", finished_at=now, final_message=final_message,
                    changed_files=changed_files, diff_stat=diff_stat, host_verification=host_verification, ai_review=ai_review,
                    prechecks=prechecks, checkpoint_ref=checkpoint_ref, snapshot=norm_snapshot, zero_diff=zero_diff,
                )
                rec.set_status(TaskStatus.WAITING_FOR_APPROVAL)
                rec.progress = 0.9
                self._emit(
                    rec,
                    "waiting_for_approval",
                    f"Worktree changes ready for approval {approval_id} ({len(changed_files)} file(s))",
                    {"approval_id": approval_id, "changed_files": changed_files, "diff_stat": diff_stat},
                    notice=True,
                )
            if merge_error:
                self._emit(rec, "merge_failed", merge_error, {"error": merge_error})
            self._save_state()
            return True, rec.to_dict()

    def auto_rework_cli_task(
        self, task_id: str, instruction: str, ai_review: dict[str, Any] | None = None,
        source: str = "ai_policy_gate", *, final_message: str | None = None,
        changed_files: list[str] | None = None, diff_stat: str | None = None,
        host_verification: dict[str, Any] | None = None,
        prechecks: dict[str, Any] | None = None,
        checkpoint_ref: str | None = None,
        snapshot: tuple[str, str] | list[str] | None = None,
        zero_diff: bool | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.kind != "cli_exec" or rec.status != TaskStatus.RUNNING:
                return False, "任务未处于可自动返工状态"
            now = time.time()
            self._finish_cli_round(
                rec, "auto_rework", finished_at=now, final_message=final_message,
                changed_files=changed_files, diff_stat=diff_stat, host_verification=host_verification, ai_review=ai_review,
                prechecks=prechecks, checkpoint_ref=checkpoint_ref, snapshot=snapshot, zero_diff=zero_diff,
            )
            rec.steering_messages.append(SteeringMessage(rec.next_steer_seq, now, instruction, "automatic", rec.rework_count + 2))
            rec.next_steer_seq += 1
            rec.rework_count += 1
            rec.ai_review = ai_review
            rec.approval = None
            rec.pid = None
            rec.error = None
            rec.progress = 0.0
            rec.set_status(TaskStatus.QUEUED)
            rec.max_runtime_sec = max(rec.max_runtime_sec, int(now - rec.created_at) + int((rec.cli_spec or {}).get("timeout_sec", 300)) + 60)
            self._emit(rec, "ai_auto_rework", "AI 策略要求自动返工", {"source": source, "instruction": instruction, "rework_count": rec.rework_count}, notice=True)
            self._save_state()
            return True, rec.to_dict()

    def finalize_ai_auto_approval(
        self, task_id: str, operation: str, changed_files: list[str], diff_stat: str, diff_preview: str,
        ai_review: dict[str, Any], merge_info: dict[str, Any] | None = None,
        final_message: str | None = None, source: str = "ai_policy_gate", *,
        pending_cleanup: dict[str, Any] | None = None,
        host_verification: dict[str, Any] | None = None,
        prechecks: dict[str, Any] | None = None,
        checkpoint_ref: str | None = None,
        snapshot: tuple[str, str] | list[str] | None = None,
        zero_diff: bool | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.kind != "cli_exec" or rec.status != TaskStatus.RUNNING:
                return False, "任务未处于可自动批准状态"
            now = time.time()
            rec.approval = ApprovalRequest(
                approval_id=f"apr_{uuid.uuid4().hex[:8]}", task_id=task_id, operation=operation,
                created_at=now, expires_at=now + self.cli_approval_ttl_sec, status="approved",
                resolution_source=source, trusted=True, merge_info=dict(merge_info) if merge_info else None,
                changed_files=list(changed_files), diff_stat=diff_stat, diff_preview=diff_preview)
            rec.pending_cleanup = dict(pending_cleanup) if pending_cleanup else None
            rec.pending_merge = None
            self._record_approval_resolution(rec, now)
            rec.ai_review = ai_review
            self._finish_cli_round(
                rec, "auto_approved", finished_at=now, final_message=final_message,
                changed_files=changed_files, diff_stat=diff_stat, host_verification=host_verification, ai_review=ai_review,
                prechecks=prechecks, checkpoint_ref=checkpoint_ref, snapshot=snapshot, zero_diff=zero_diff,
            )
            rec.set_status(TaskStatus.COMPLETED)
            rec.progress = 1.0
            rec.current_step = rec.total_steps
            rec.worktree_path = None
            rec.pid = None
            if final_message is not None:
                rec.final_message = final_message
            self._emit(rec, "ai_auto_approved", "AI 策略自动批准并合入", {"source": source, **(merge_info or {})}, notice=True)
            self._emit(rec, "completed", "CLI 任务自动合入后完成")
            self._save_state()
            return True, rec.to_dict()

    def complete_cli_task(
        self,
        task_id: str,
        final_message: str | None = None,
        ai_review: dict[str, Any] | None = None,
        *,
        changed_files: list[str] | None = None,
        diff_stat: str | None = None,
        host_verification: dict[str, Any] | None = None,
        prechecks: dict[str, Any] | None = None,
        checkpoint_ref: str | None = None,
        snapshot: tuple[str, str] | list[str] | None = None,
        zero_diff: bool | None = None,
        pending_cleanup: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.status in TERMINAL_STATUSES:
                return False, f"Task {task_id} already terminal ({rec.status.value})"
            rec.pid = None
            # Do not lose the only path to an unmerged worktree. A deferred
            # cleanup already carries its own durable copy of the path.
            if pending_cleanup or not WorktreeManager.has_worktree(rec.worktree_path):
                rec.worktree_path = None
            rec.pending_cleanup = dict(pending_cleanup) if pending_cleanup else None
            if final_message:
                rec.final_message = final_message
            rec.ai_review = ai_review
            self._finish_cli_round(
                rec, "completed", final_message=final_message, changed_files=changed_files,
                diff_stat=diff_stat, host_verification=host_verification, ai_review=ai_review,
                prechecks=prechecks, checkpoint_ref=checkpoint_ref, snapshot=snapshot, zero_diff=zero_diff,
            )
            rec.set_status(TaskStatus.COMPLETED)
            rec.current_step = rec.total_steps
            rec.progress = 1.0
            self._emit(rec, "completed", f"CLI task {task_id} completed", notice=True)
            self._save_state()
            return True, rec.to_dict()

    def fail_cli_task(
        self, task_id: str, error: str, *, final_message: str | None = None,
        changed_files: list[str] | None = None, diff_stat: str | None = None,
        host_verification: dict[str, Any] | None = None, ai_review: dict[str, Any] | None = None,
        prechecks: dict[str, Any] | None = None,
        checkpoint_ref: str | None = None,
        snapshot: tuple[str, str] | list[str] | None = None,
        zero_diff: bool | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.pending_merge is not None:
                return False, f"Cannot fail task {task_id} with an unreconciled pending_merge"
            if rec.status in TERMINAL_STATUSES:
                return False, f"Task {task_id} already terminal ({rec.status.value})"
            rec.pid = None
            if error.startswith("cli_exit_") and rec.active_cli_round is not None:
                rec.active_cli_round["process_exit_ok"] = False
            self._finish_cli_round(
                rec, "failed", final_message=final_message, changed_files=changed_files,
                diff_stat=diff_stat, host_verification=host_verification, ai_review=ai_review,
                prechecks=prechecks, checkpoint_ref=checkpoint_ref, snapshot=snapshot, zero_diff=zero_diff,
            )
            return self._fail_task(rec, error)

    def _cli_rollback_record(self, task_id: str) -> TaskRecord | None:
        rec = self._tasks.get(task_id)
        if (rec and rec.kind == "cli_exec" and rec.status in CLI_ROLLBACK_STATUSES
                and not rec.pending_merge and not rec.pending_cleanup):
            return rec
        return None

    def update_cli_rollback(
        self, task_id: str, update: Callable[[dict[str, Any]], tuple[bool, dict[str, Any] | str]],
        *, target_round: int | None = None, mode: str = "rework", steer_note: str | None = None,
        request_id: str | None = None, expected_event_seq: int | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        """Keep the restore and its state transition serialized with resume, expiry and prune."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.kind != "cli_exec":
                return False, "任务未处于可回退状态"
            if request_id is not None:
                for event in reversed(rec.events):
                    data = event.data
                    if event.event_type == "round_rolled_back" and data.get("request_id") == request_id:
                        if (data["target_round"], data["mode"], data.get("steer_note")) != (target_round, mode, steer_note):
                            return False, "同一 request_id 的回退参数不一致"
                        return True, rec.to_dict()
            if rec.status not in CLI_ROLLBACK_STATUSES or rec.pending_cleanup:
                return False, "任务未处于可回退状态"
            if expected_event_seq is not None and expected_event_seq != (rec.events[-1].seq if rec.events else 0):
                return False, ROLLBACK_VERSION_CONFLICT
            return update(rec.to_dict())

    def rollback_cli_task_for_rework(
        self, task_id: str, target_round: int, instruction: str, *,
        checkpoint_ref: str, source: str = "mcp_app_ui",
        request_id: str | None = None, steer_note: str | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._cli_rollback_record(task_id)
            if rec is None:
                return False, "任务未处于可回退状态"
            now = time.time()
            previous_approval = rec.approval
            if previous_approval and previous_approval.status == "pending":
                previous_approval.status = "rework"
                previous_approval.resolution_source = source
                self._record_approval_resolution(rec, now)
            self._queue_cli_resume(rec, instruction, now, source=source, steering_source="human")
            rec.ai_review = None
            rec.live_activity = _initial_activity(TaskStatus.QUEUED, now)
            self._emit(rec, "round_rolled_back", f"已回退至 Round {target_round} 并排队返工", {
                "target_round": target_round, "checkpoint_ref": checkpoint_ref, "mode": "rework",
                "source": source, "instruction": instruction, "rework_count": rec.rework_count,
                "steer_note": steer_note, **({"request_id": request_id} if request_id is not None else {}),
                "previous_approval_id": previous_approval.approval_id if previous_approval else None,
            }, notice=True)
            self._save_state()
            return True, rec.to_dict()

    def rollback_cli_task_for_approval(
        self, task_id: str, target_round: int, operation: str, *,
        changed_files: list[str], diff_stat: str, diff_preview: str,
        snapshot: tuple[str, str] | list[str], checkpoint_ref: str,
        escalation_reason: str | None = None, source: str = "mcp_app_ui",
        request_id: str | None = None, steer_note: str | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._cli_rollback_record(task_id)
            if rec is None:
                return False, "任务未处于可回退状态"
            now = time.time()
            previous_approval_id = rec.approval.approval_id if rec.approval else None
            self._supersede_pending_approval(rec, now, source=source)
            rec.approval = ApprovalRequest(
                approval_id=f"apr_{uuid.uuid4().hex[:8]}", task_id=task_id, operation=operation,
                created_at=now, expires_at=now + self.cli_approval_ttl_sec, diff_stat=diff_stat,
                changed_files=list(changed_files), diff_preview=diff_preview, snapshot=list(snapshot),
                escalation_reason=escalation_reason, checkpoint_round=target_round,
            )
            rec.ai_review = None
            rec.error = None
            rec.pid = None
            rec.set_status(TaskStatus.WAITING_FOR_APPROVAL)
            rec.progress = 0.9
            rec.live_activity = _initial_activity(TaskStatus.WAITING_FOR_APPROVAL, now)
            self._emit(rec, "round_rolled_back", f"已恢复 Round {target_round} 并生成新审批单", {
                "target_round": target_round, "checkpoint_ref": checkpoint_ref, "mode": "prepare_approval",
                "source": source, "approval_id": rec.approval.approval_id,
                "steer_note": steer_note, **({"request_id": request_id} if request_id is not None else {}),
                "previous_approval_id": previous_approval_id,
            }, notice=True)
            self._save_state()
            return True, rec.to_dict()

    def get_task_status(self, task_id: str) -> dict[str, Any] | None:
        """Return the compact state used to open a task brief."""
        with self._lock:
            rec = self._tasks.get(task_id)
            return {"task_id": task_id, "status": rec.status.value} if rec else None

    def claim_outbox(
        self, host_scope: str, conversation_id: str | None, channel: str,
        *, invocation_num: int | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            self._require_delivery_state()
            if channel not in {"hook", "sidecar"} or (channel == "hook" and not conversation_id):
                raise ValueError("Outbox claim requires a delivery channel and a conversation for Hook claims")
            now = self._delivery_clock()
            changed = False
            for entry in sorted(self._outbox.values(), key=lambda item: item.created_at):
                if (entry.origin_host_scope != host_scope or entry.state == "acked"
                        or (conversation_id is not None and entry.origin_conversation_id != conversation_id)
                        or (entry.state == "claimed" and entry.lease_expires_at > now)
                        or (entry.receipt is None and entry.next_attempt_at.get(channel, 0) > now)):
                    continue
                entry.state = "claimed"
                entry.claim_channel = channel
                entry.claim_token = secrets.token_urlsafe(32)
                entry.lease_expires_at = now + OUTBOX_LEASE_SEC
                changed = True
                if entry.receipt is not None:
                    self._ack_entry(entry, now)
                    continue
                entry.attempt_id = f"att_{secrets.token_urlsafe(18)}"
                entry.issued_attempt_ids.append(entry.attempt_id)
                if channel == "hook" and invocation_num is not None:
                    entry.hook_invocations[entry.attempt_id] = invocation_num
                entry.attempt_count += 1
                should_display_markdown = not entry.user_markdown_displayed
                if channel == "hook":
                    self._backfill_notice_card(entry)
                    entry.user_markdown_displayed = True
                self._save_state()
                event = {key: value for key, value in asdict(entry).items()
                         if key not in {"issued_attempt_ids", "hook_invocations"}}
                if channel == "hook":
                    event.update(
                        should_display_markdown=should_display_markdown,
                        notice_card=event["payload"]["notice_card"],
                    )
                return event
            if changed:
                self._save_state()
            return None

    def claim_display_notices(self, host_scope: str, conversation_id: str, limit: int = 3) -> list[dict]:
        """Reserve Markdown display for active Sidecar attempts without settling delivery."""
        with self._lock:
            self._require_delivery_state()
            now = self._delivery_clock()
            events = []
            for entry in sorted(self._outbox.values(), key=lambda item: item.created_at):
                if len(events) >= limit:
                    break
                if ((entry.origin_host_scope, entry.origin_conversation_id) != (host_scope, conversation_id)
                        or entry.state != "claimed" or entry.claim_channel != "sidecar"
                        or entry.lease_expires_at is None or entry.lease_expires_at <= now
                        or entry.receipt is not None or entry.user_markdown_displayed):
                    continue
                self._backfill_notice_card(entry)
                entry.user_markdown_displayed = True
                events.append({
                    "event_id": entry.event_id, "attempt_id": entry.attempt_id,
                    "task_id": entry.task_id, "event_kind": entry.event_kind,
                    "notice_card": copy.deepcopy(entry.payload["notice_card"]),
                })
            if events:
                self._save_state()
            return events

    def _outbox_entry(self, host_scope: str, conversation_id: str, event_id: str) -> OutboxEntry:
        entry = self._outbox.get(event_id)
        if entry is None or (entry.origin_host_scope, entry.origin_conversation_id) != (host_scope, conversation_id):
            raise KeyError("Outbox event not found for this conversation")
        return entry

    @staticmethod
    def _require_outbox_lease(entry: OutboxEntry, channel: str, claim_token: str, now: float) -> None:
        if (entry.claim_channel != channel or entry.claim_token is None or not claim_token.isascii()
                or not secrets.compare_digest(entry.claim_token, claim_token)):
            raise DeliveryConflict("Outbox lease token is stale or invalid")
        if entry.state == "claimed" and entry.lease_expires_at <= now:
            raise DeliveryConflict("Outbox lease has expired")

    @staticmethod
    def _ack_entry(entry: OutboxEntry, now: float) -> None:
        assert entry.receipt is not None
        entry.state = "acked"
        entry.acked_at = now
        entry.ack_channel = entry.claim_channel
        entry.ack_evidence = entry.receipt["attempt_id"]

    def ack_outbox(
        self, host_scope: str, conversation_id: str, event_id: str, channel: str, claim_token: str,
    ) -> None:
        with self._lock:
            self._require_delivery_state()
            entry = self._outbox_entry(host_scope, conversation_id, event_id)
            now = self._delivery_clock()
            self._require_outbox_lease(entry, channel, claim_token, now)
            if entry.state == "acked":
                return
            if entry.receipt is None:
                raise DeliveryConflict("Outbox acknowledgment requires a verified receipt")
            self._ack_entry(entry, now)
            self._save_state()

    def nack_outbox(
        self, host_scope: str, conversation_id: str, event_id: str, channel: str, claim_token: str,
        error: str,
    ) -> float:
        with self._lock:
            self._require_delivery_state()
            entry = self._outbox_entry(host_scope, conversation_id, event_id)
            now = self._delivery_clock()
            self._require_outbox_lease(entry, channel, claim_token, now)
            if entry.state != "claimed":
                raise DeliveryConflict("Outbox event is already acknowledged")
            next_attempt_at = now + min(60, 2 ** min(entry.attempt_count, 6))
            entry.next_attempt_at[channel] = next_attempt_at
            entry.last_error = error
            entry.state = "pending"
            entry.claim_channel = entry.claim_token = entry.attempt_id = None
            entry.lease_expires_at = None
            self._save_state()
            return next_attempt_at

    def _notice_attempt(self, host_scope: str, conversation_id: str, event_id: str, attempt_id: str) -> OutboxEntry:
        entry = self._outbox_entry(host_scope, conversation_id, event_id)
        if attempt_id not in entry.issued_attempt_ids:
            raise DeliveryConflict("Unknown attempt for this Outbox event")
        return entry

    def validate_notice_attempt(self, host_scope: str, conversation_id: str, event_id: str, attempt_id: str) -> None:
        """Check ownership and the issued attempt before signing a receipt ticket."""
        with self._lock:
            self._require_delivery_state()
            self._notice_attempt(host_scope, conversation_id, event_id, attempt_id)

    def _backfill_notice_card(self, entry: OutboxEntry) -> bool:
        if "notice_card" in entry.payload:
            return False
        rec = self._tasks.get(entry.task_id)
        event = next((ev for ev in reversed(rec.events) if ev.seq == entry.task_event_seq
                      and ev.event_type == entry.event_kind), None) if rec else None
        entry.payload["notice_card"] = _notice_card(entry, rec, event)
        return True

    def accept_cli_task_notice(
        self, host_scope: str, conversation_id: str, event_id: str, attempt_id: str,
    ) -> dict[str, Any]:
        """Record a verified receipt and return it with its historical notice card."""
        with self._lock:
            self._require_delivery_state()
            entry = self._notice_attempt(host_scope, conversation_id, event_id, attempt_id)
            legacy_entry = self._backfill_notice_card(entry)
            now = self._delivery_clock()
            ack_current = entry.state == "claimed" and entry.attempt_id == attempt_id and entry.lease_expires_at > now
            new_receipt = entry.receipt is None
            if new_receipt:
                entry.receipt = {
                    "origin_host_scope": host_scope, "origin_conversation_id": conversation_id,
                    "event_id": event_id, "attempt_id": attempt_id, "received_at": now,
                    "intent": {
                        "intent_id": event_id, "state": "pending", "task_id": entry.task_id,
                        "event_kind": entry.event_kind, "payload": copy.deepcopy(entry.payload),
                    },
                }
            if ack_current:
                self._ack_entry(entry, now)
            if new_receipt or ack_current or legacy_entry:
                self._save_state()
            return copy.deepcopy({"receipt": entry.receipt, "notice_card": entry.payload["notice_card"]})

    def get_task(self, task_id: str, after_seq: int = 0) -> dict[str, Any] | None:
        """Strictly read-only query."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return None
            return rec.to_dict(after_seq=after_seq)

    def wait_for_task(
        self, task_id: str, *, target_statuses: set[str] | None = None,
        after_seq: int = 0, timeout_sec: float = 120.0,
    ) -> tuple[bool, dict[str, Any] | str]:
        """Block without polling; state checks and snapshots share the writers' lock."""
        if target_statuses is None:
            target_statuses = {"waiting_for_approval", "completed", "failed", "cancelled"}
        deadline = time.monotonic() + timeout_sec
        with self._cond:
            while True:
                rec = self._tasks.get(task_id)
                if rec is None:
                    return False, f"Task not found: {task_id}"
                if rec.status.value in target_statuses:
                    return True, {"task": rec.to_dict(after_seq=after_seq), "timed_out": False}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return True, {"task": rec.to_dict(after_seq=after_seq), "timed_out": True}
                self._cond.wait(timeout=remaining)

    def list_tasks(self, status: str | None = None, *, include_events: bool = True) -> list[dict[str, Any]]:
        """Strictly read-only list."""
        with self._lock:
            out = []
            for rec in sorted(self._tasks.values(), key=lambda r: r.created_at, reverse=True):
                if status and rec.status.value != status:
                    continue
                out.append(rec.to_dict(include_events=include_events))
            return out

    def record_pending_merge(self, task_id: str, intent: dict[str, Any]) -> tuple[bool, str | None]:
        """Persist authorization and the recovery payload before publishing a Git commit."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.kind != "cli_exec":
                return False, f"CLI task not found: {task_id}"
            if rec.pending_merge:
                return False, "任务正在等待 Git 合入对账"
            if intent["mode"] == "human":
                ok, result = self._check_pending_approval(
                    task_id, intent["approval_id"], trusted=intent["trusted"], require_trusted=True,
                )
                if not ok:
                    return False, str(result)
            elif intent["mode"] != "auto" or rec.status != TaskStatus.RUNNING:
                return False, "任务未处于可自动批准状态"
            rec.pending_merge = copy.deepcopy(intent)
            self._save_state()
            return True, None

    def record_pending_merge_staging(
        self, task_id: str, merge_id: str, *, target_ref: str, target_head: str, staged_tree: str,
    ) -> None:
        """Pin the expected index tree before Git stages into the target checkout."""
        with self._lock:
            rec = self._tasks.get(task_id)
            intent = rec.pending_merge if rec else None
            if (not intent or intent["merge_id"] != merge_id or intent.get("target_ref") != target_ref
                    or intent["orig_target_head"] != target_head):
                raise StateCommitError("Merge intent no longer matches the target checkout")
            rec.pending_merge = intent | {"staged_tree": staged_tree}
            self._save_state()

    def clear_pending_merge(self, task_id: str) -> bool:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or not rec.pending_merge:
                return False
            rec.pending_merge = None
            self._save_state()
            return True

    def list_pending_merges(self) -> list[str]:
        with self._lock:
            return [rec.task_id for rec in self._tasks.values() if rec.pending_merge]

    def list_pending_cleanups(self) -> list[dict[str, Any]]:
        with self._lock:
            # Explicit prune failures are retried only by another prune request.
            return [dict(rec.pending_cleanup) for rec in self._tasks.values()
                    if rec.pending_cleanup and not rec.pending_cleanup.get("prune")]

    def clear_pending_cleanup(self, task_id: str) -> bool:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or not rec.pending_cleanup:
                return False
            rec.pending_cleanup = None
            self._save_state()
            return True

    def record_cleanup_failure(self, task_id: str, error: str) -> bool:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or not rec.pending_cleanup:
                return False
            previous = next((e for e in reversed(rec.events) if e.event_type == "cleanup_failed"), None)
            if previous and previous.data.get("error") == error:
                return False
            self._emit(rec, "cleanup_failed", f"资源清理待重试：{error}", {"error": error})
            self._save_state()
            return True

    def _prune_candidates(self) -> set[str]:
        now = self._delivery_clock()
        self._binding_tickets = {
            key: ticket for key, ticket in self._binding_tickets.items() if ticket.expires_at > now
        }
        retained = {ticket.task_id for ticket in self._binding_tickets.values() if ticket.task_id}
        retained.update(entry.task_id for entry in self._outbox.values() if entry.state != "acked")
        return {rec.task_id for rec in self._tasks.values()
                if rec.status in TERMINAL_STATUSES and not rec.pending_merge and rec.task_id not in retained}

    def prune_terminal_tasks(
        self, *, cleanup: Callable[[dict[str, Any]], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Keep failed cleanup requests durable without holding the task lock during Git operations."""
        with self._prune_lock:
            pending = []
            with self._lock:
                targets = self._prune_candidates()
                for tid in list(targets):
                    rec = self._tasks[tid]
                    if rec.pending_cleanup:
                        if cleanup is None or not rec.pending_cleanup.get("prune"):
                            targets.remove(tid)
                            continue
                    elif (cleanup and rec.kind == "cli_exec" and (rec.worktree_path or rec.worktree_branch)
                          and (rec.cli_spec or {}).get("repo_root") and not (rec.approval and rec.approval.merge_info)):
                        rec.pending_cleanup = {
                            "prune": True, "task_id": tid, "repo_root": rec.cli_spec["repo_root"],
                            "worktree_path": rec.worktree_path, "worktree_branch": rec.worktree_branch,
                        }
                    if rec.pending_cleanup:
                        pending.append(dict(rec.pending_cleanup))
                if pending:
                    # A crash after unlinking and before dropping the record must be retryable.
                    self._save_state()

            for item in pending:
                assert cleanup is not None
                try:
                    cleanup(item)
                except Exception as exc:
                    targets.remove(item["task_id"])
                    self.record_cleanup_failure(item["task_id"], str(exc))
            return self._finish_prune(targets)

    def _finish_prune(self, targets: set[str]) -> list[dict[str, Any]]:
        with self._lock:
            # Tasks that finished while Git was running belong to the next prune.
            targets.intersection_update(self._prune_candidates())
            pruned = []
            referenced, summaries = set(), set()
            for rec in self._tasks.values():
                if rec.task_id in targets:
                    pruned.append(rec)
                else:
                    referenced.update(rec.depends_on)
                    if (rec.cli_spec or {}).get("handoff_mode") != "none":
                        summaries.update(rec.depends_on)
            # Prepare the bounded results and cleanup snapshots before removing the source records.
            handoffs = {
                tid: entry for tid, entry in self._pruned_dependency_handoffs.items() if tid in summaries
            }
            for rec in pruned:
                if rec.status == TaskStatus.COMPLETED and rec.task_id in summaries:
                    handoffs[rec.task_id] = source_summary(rec, WorktreeManager.resolve_commit_id)
            snapshots = [dict(rec.to_dict(), pending_cleanup=None) for rec in pruned]
            for rec in pruned:
                del self._tasks[rec.task_id]
                self._pruned_dependency_statuses[rec.task_id] = rec.status
            self._pruned_dependency_handoffs = handoffs
            self._pruned_dependency_statuses = {
                task_id: status for task_id, status in self._pruned_dependency_statuses.items()
                if task_id in referenced
            }
            self._save_state()
            return snapshots

    def cancel_task(self, task_id: str, reason: str = "explicit_cancel") -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.pending_merge:
                return False, "任务正在等待 Git 合入对账"
            if rec.status in TERMINAL_STATUSES:
                return False, f"Task {task_id} already in terminal status {rec.status.value}"
            if rec.status == TaskStatus.RUNNING or rec.active_cli_round is not None:
                self._finish_cli_round(rec, "cancelled")
            rec.set_status(TaskStatus.CANCELLED)
            self._emit(rec, "cancelled", f"Task cancelled ({reason})", {"reason": reason}, notice=True)
            self._save_state()
            return True, rec.to_dict()

    def attach_cancelled_round_checkpoint(
        self, task_id: str, round_num: int, *, checkpoint_ref: str, snapshot: tuple[str, str] | list[str],
        changed_files: list[str] | None = None, diff_stat: str | None = None,
    ) -> bool:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec or rec.kind != "cli_exec" or rec.status != TaskStatus.CANCELLED or len(snapshot) != 2:
                return False
            record = next((r for r in rec.rounds if r["round"] == round_num), None)
            if not record or record.get("outcome") != "cancelled" or record.get("checkpoint_ref"):
                return False
            record.update(checkpoint_ref=checkpoint_ref, snapshot=list(snapshot))
            if changed_files is not None:
                record["changed_files"] = list(changed_files)
            if diff_stat is not None:
                record["diff_stat"] = diff_stat
            self._save_state()
            return True

    def steer_task(self, task_id: str, instruction: str) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.status in TERMINAL_STATUSES:
                return False, f"Cannot steer task {task_id} in terminal status {rec.status.value}"
            now = time.time()
            msg = SteeringMessage(seq=rec.next_steer_seq, timestamp=now, instruction=instruction, round=rec.rework_count + 1)
            rec.next_steer_seq += 1
            rec.steering_messages.append(msg)
            self._emit(
                rec,
                "steered",
                f"Steering instruction #{msg.seq} recorded",
                {"seq": msg.seq, "instruction": instruction},
            )
            self._save_state()
            return True, rec.to_dict()

    def fail_task(self, task_id: str, error: str = "simulated_failure") -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            if rec.pending_merge is not None:
                return False, f"Cannot fail task {task_id} with an unreconciled pending_merge"
            if rec.status in TERMINAL_STATUSES:
                return False, f"Task {task_id} already in terminal status {rec.status.value}"
            if rec.status == TaskStatus.RUNNING or rec.active_cli_round is not None:
                self._finish_cli_round(rec, "failed")
            return self._fail_task(rec, error)

    def _fail_task(self, rec: TaskRecord, error: str) -> tuple[bool, dict[str, Any] | str]:
        rec.set_status(TaskStatus.FAILED)
        rec.error = error
        self._emit(rec, "failed", f"Task failed: {error}", {"error": error}, notice=True)
        self._save_state()
        return True, rec.to_dict()

    def _supersede_pending_approval(self, rec: TaskRecord, now: float, *, source: str) -> None:
        approval = rec.approval
        if approval and approval.status == "pending":
            approval.status = "superseded"
            approval.resolution_source = source
            self._record_approval_resolution(rec, now)

    @staticmethod
    def _record_approval_resolution(rec: TaskRecord, now: float) -> None:
        approval = rec.approval
        assert approval is not None
        approval.resolved_at = now
        if rec.kind != "cli_exec":
            return
        if any(entry["approval_id"] == approval.approval_id for entry in rec.approval_history):
            return
        rec.approval_history.append({
            "approval_id": approval.approval_id,
            "round": approval.checkpoint_round or rec.rework_count + 1,
            "status": approval.status,
            "resolved_at": now,
            "resolution_source": approval.resolution_source,
            "trusted": approval.trusted,
            "created_at": approval.created_at,
        })

    def _check_pending_approval(
        self,
        task_id: str,
        approval_id: str | None,
        trusted: bool,
        require_trusted: bool = False,
        allow_untrusted_cli: bool = False,
        finalizing_merge: bool = False,
    ) -> tuple[bool, TaskRecord | str]:
        self._require_writable_state()
        rec = self._tasks.get(task_id)
        if not rec:
            return False, f"Task not found: {task_id}"
        if rec.pending_merge and not finalizing_merge:
            return False, "任务正在等待 Git 合入对账"
        if (require_trusted or (rec.kind == "cli_exec" and not allow_untrusted_cli)) and trusted is not True:
            return False, f"Untrusted approval is not permitted for {rec.kind} task {task_id}"
        if not rec.approval:
            return False, f"Task {task_id} has no approval request"
        eff_aid = rec.approval.approval_id if allow_untrusted_cli and approval_id is None else approval_id
        if rec.approval.approval_id != eff_aid:
            return False, f"Approval ID mismatch for task {task_id}: expected {rec.approval.approval_id}, got {approval_id}"
        if rec.approval.status != "pending":
            return False, f"Duplicate/already-resolved approval {eff_aid} (status={rec.approval.status})"
        if rec.status != TaskStatus.WAITING_FOR_APPROVAL:
            return False, f"Task {task_id} is not waiting_for_approval (status={rec.status.value})"
        now = time.time()
        # A persisted intent authorized before expiry can be finalized after expiry.
        if now >= rec.approval.expires_at and not rec.pending_merge:
            rec.approval.status = "expired"
            self._record_approval_resolution(rec, now)
            rec.set_status(TaskStatus.FAILED)
            rec.error = "approval_expired"
            self._emit(rec, "approval_expired", f"Approval {eff_aid} expired", notice=True)
            self._save_state()
            return False, f"Approval {eff_aid} expired"
        return True, rec

    def validate_pending_approval(
        self, task_id: str, approval_id: str, trusted: bool
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            ok, res = self._check_pending_approval(task_id, approval_id, trusted=trusted, require_trusted=True)
            if not ok:
                return False, str(res)
            assert isinstance(res, TaskRecord)
            return True, res.to_dict()

    def continue_cli_review(
        self, task_id: str, approval_id: str | None, source: str, trusted: bool,
        snapshot: tuple[str, str],
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            ok, rec = self._check_pending_approval(task_id, approval_id, trusted, require_trusted=True)
            if not ok:
                return False, str(rec)
            assert isinstance(rec, TaskRecord) and rec.approval is not None
            approval = rec.approval
            if rec.kind != "cli_exec" or not approval.can_continue_review or approval.snapshot != list(snapshot):
                return False, "此审批单无法放行验证与审查"
            now = time.time()
            approval.status = "continued"
            approval.resolution_source = source
            approval.trusted = trusted
            self._record_approval_resolution(rec, now)
            approval.can_continue_review = False
            # Reopen the same round and retain the Coder's evidence and usage.
            if rec.rounds and rec.rounds[-1]["round"] == rec.rework_count + 1:
                previous = rec.rounds.pop()
                rec.active_cli_round = {
                    key: previous[key] for key in (
                        "started_at", "coder_summary", "steering_instruction", "changed_files", "diff_stat", "usage",
                        "checkpoint_ref", "snapshot", "process_exit_ok", "zero_diff", "upstream_handoff",
                    ) if key in previous
                }
                rec.active_cli_round["stage_finished_at"] = {
                    key: at for key, at in previous.get("stage_finished_at", {}).items() if key in {"dispatch", "coder"}
                }
            rec.ai_review = None
            rec.pid = None
            rec.set_status(TaskStatus.QUEUED)
            self._emit(rec, "review_gate_authorized", "人工放行验证与审查", {
                "approval_id": approval_id, "source": source, "trusted": trusted,
                "snapshot": list(snapshot), "gates": approval.review_gate_blocks,
                "missing_gates": approval.missing_gates,
            }, notice=True)
            self._save_state()
            return True, rec.to_dict()

    def finalize_cli_approval(
        self,
        task_id: str,
        approval_id: str,
        source: str,
        trusted: bool,
        merge_info: dict[str, Any] | None = None,
        commit_subject: str | None = None,
        *, pending_cleanup: dict[str, Any] | None = None, zero_diff: bool = False,
        combined_evidence: dict[str, Any] | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        with self._lock:
            ok, res = self._check_pending_approval(
                task_id, approval_id, trusted=trusted, require_trusted=True,
                finalizing_merge=bool(merge_info and merge_info.get("merge_commit")),
            )
            if not ok:
                return False, str(res)
            assert isinstance(res, TaskRecord)
            assert res.approval is not None
            now = time.time()
            self._record_combined_evidence(res, combined_evidence)
            res.approval.status = "approved"
            res.approval.resolution_source = source
            res.approval.trusted = trusted
            self._record_approval_resolution(res, now)
            res.approval.commit_subject = None if zero_diff else commit_subject
            res.approval.merge_info = dict(merge_info) if merge_info else None
            res.pending_cleanup = dict(pending_cleanup) if pending_cleanup else None
            res.pending_merge = None
            res.set_status(TaskStatus.COMPLETED)
            res.current_step = res.total_steps
            res.progress = 1.0
            res.worktree_path = None
            self._emit(
                res,
                "approval_granted",
                f"Approval {approval_id} granted by {source}" + ("" if zero_diff else "; worktree merged"),
                {"approval_id": approval_id, "source": source, "trusted": trusted, **(merge_info or {})},
                notice=True,
            )
            self._emit(res, "completed", f"CLI task {task_id} completed" + ("" if zero_diff else " after merge"))
            self._save_state()
            return True, res.to_dict()

    @staticmethod
    def _record_combined_evidence(rec: TaskRecord, evidence: dict[str, Any] | None) -> None:
        if not evidence:
            return
        rec.ai_review = {**(rec.ai_review or {}), **copy.deepcopy(evidence)}
        if rec.rounds and rec.approval and rec.approval.checkpoint_round is None:
            current = rec.rounds[-1]
            if current.get("round") == rec.rework_count + 1 and current.get("snapshot") == rec.approval.snapshot:
                current.update(copy.deepcopy(evidence), ai_review=copy.deepcopy(rec.ai_review))
                current["completion_evidence"] = completion_evidence(current)

    def record_cli_merge_failure(
        self, task_id: str, approval_id: str, error: str, evidence: dict[str, Any] | None,
    ) -> tuple[bool, str]:
        with self._lock:
            ok, rec = self._check_pending_approval(task_id, approval_id, trusted=True)
            if not ok:
                return False, str(rec)
            assert isinstance(rec, TaskRecord)
            self._record_combined_evidence(rec, evidence)
            self._emit(rec, "merge_failed", error, {"error": error})
            self._save_state()
            return False, error

    def rework_cli_task(
        self,
        task_id: str,
        feedback: str,
        approval_id: str | None = None,
        *,
        source: str = "coordinator",
        trusted: bool = False,
    ) -> tuple[bool, dict[str, Any] | str]:
        """Reject current diff with steering note and re-queue in the same worktree."""
        with self._lock:
            ok, res = self._check_pending_approval(
                task_id,
                approval_id,
                trusted=trusted,
                require_trusted=False,
                allow_untrusted_cli=True,
            )
            if not ok:
                return False, str(res)
            assert isinstance(res, TaskRecord)
            if res.kind != "cli_exec":
                return False, f"Rework is only supported for cli_exec tasks (got {res.kind})"
            note = feedback.strip() if isinstance(feedback, str) else ""
            if not note:
                return False, "Rework instruction cannot be empty"
            assert res.approval is not None
            resolved_aid = res.approval.approval_id
            now = time.time()
            res.approval.status = "rework"
            res.approval.resolution_source = source
            res.approval.trusted = trusted
            self._record_approval_resolution(res, now)
            res.approval = None

            msg = SteeringMessage(res.next_steer_seq, now, note, "human" if trusted else "unknown", res.rework_count + 2)
            res.next_steer_seq += 1
            res.steering_messages.append(msg)
            res.rework_count += 1
            spec_timeout = int((res.cli_spec or {}).get("timeout_sec", 300))
            res.max_runtime_sec = max(res.max_runtime_sec, int(now - res.created_at) + spec_timeout + 60)
            res.set_status(TaskStatus.QUEUED)
            res.progress = 0.0
            self._emit(
                res,
                "rework_requested",
                f"Rework #{res.rework_count} requested by {source}",
                {"approval_id": resolved_aid, "source": source, "instruction": note, "rework_count": res.rework_count},
                notice=True,
            )
            self._save_state()
            return True, res.to_dict()

    def submit_approval(
        self,
        task_id: str,
        approval_id: str,
        decision: str,
        source: str,
        trusted: bool,
    ) -> tuple[bool, dict[str, Any] | str]:
        """Resolve a pending approval request.

        Enforces:
        - task exists and is waiting_for_approval
        - approval_id matches the active pending approval
        - not expired
        - not already resolved (rejects duplicates)
        - if rejected, task transitions to cancelled/failed (never continues)
        - cli_exec tasks strictly require trusted=True
        """
        with self._lock:
            ok, res = self._check_pending_approval(task_id, approval_id, trusted=trusted)
            if not ok:
                return False, str(res)
            assert isinstance(res, TaskRecord)
            rec = res
            assert rec.approval is not None
            now = time.time()

            norm = decision.strip().lower()
            if norm not in {"approve", "approved", "reject", "rejected"}:
                return False, f"Invalid decision: {decision}"

            approved = norm in {"approve", "approved"}
            rec.approval.status = "approved" if approved else "rejected"
            rec.approval.resolution_source = source
            rec.approval.trusted = trusted
            self._record_approval_resolution(rec, now)

            if approved:
                rec.set_status(TaskStatus.RUNNING)
                self._emit(
                    rec,
                    "approval_granted",
                    f"Approval {approval_id} granted by {source} (trusted={trusted})",
                    {"approval_id": approval_id, "source": source, "trusted": trusted},
                )
            else:
                rec.set_status(TaskStatus.CANCELLED)
                rec.error = "approval_rejected"
                self._emit(
                    rec,
                    "approval_rejected",
                    f"Approval {approval_id} rejected by {source}; task stopped",
                    {"approval_id": approval_id, "source": source, "trusted": trusted},
                    notice=True,
                )
            self._save_state()
            return True, rec.to_dict()

    def advance_task(self, task_id: str) -> tuple[bool, dict[str, Any] | str]:
        """Advance a single task by one step (called by timer or test controller)."""
        with self._lock:
            rec = self._tasks.get(task_id)
            if not rec:
                return False, f"Task not found: {task_id}"
            changed = self._advance_record(rec, force_step=True)
            if changed:
                self._save_state()
            return True, rec.to_dict()

    def tick(self) -> int:
        """Advance tasks whose timer interval has elapsed. Returns count of updated tasks."""
        with self._lock:
            updated = 0
            for rec in list(self._tasks.values()):
                if self._advance_record(rec, force_step=False):
                    updated += 1
            if updated:
                self._save_state()
            return updated

    def _advance_record(self, rec: TaskRecord, force_step: bool) -> bool:
        now = time.time()
        if rec.status in TERMINAL_STATUSES or rec.pending_merge:
            return False

        # Handle approval expiration while waiting
        if rec.status == TaskStatus.WAITING_FOR_APPROVAL:
            if rec.approval and rec.approval.status == "pending" and now >= rec.approval.expires_at:
                rec.approval.status = "expired"
                self._record_approval_resolution(rec, now)
                rec.set_status(TaskStatus.FAILED)
                rec.error = "approval_expired"
                self._emit(rec, "approval_expired", f"Approval {rec.approval.approval_id} expired", notice=True)
                return True
            return False

        # Enforce max runtime (for cli_exec, only while RUNNING so waiting/queued don't time out)
        if (rec.kind != "cli_exec" or rec.status == TaskStatus.RUNNING) and (now - rec.created_at) >= rec.max_runtime_sec:
            self._finish_cli_round(rec, "failed", finished_at=now)
            rec.set_status(TaskStatus.FAILED)
            rec.error = f"max_runtime_exceeded ({rec.max_runtime_sec}s)"
            self._emit(rec, "failed", rec.error, notice=True)
            return True

        # CLI tasks are driven externally by CliTaskDispatcher, not simulated step timers.
        if rec.kind == "cli_exec":
            if rec.status == TaskStatus.QUEUED and rec.depends_on:
                for dep_id in rec.depends_on:
                    dep_status = self._dependency_status(dep_id)
                    if dep_status is None:
                        rec.set_status(TaskStatus.FAILED)
                        rec.error = f"dependency_missing:{dep_id}"
                        self._emit(rec, "failed", f"Missing dependency: {dep_id}", notice=True)
                        return True
                    if dep_status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
                        rec.set_status(TaskStatus.FAILED)
                        rec.error = f"dependency_{dep_status.value}:{dep_id}"
                        self._emit(rec, "failed", f"Dependency {dep_id} ended with {dep_status.value}", notice=True)
                        return True
            return False

        step_interval = rec.duration_sec / rec.total_steps

        if rec.status == TaskStatus.QUEUED:
            if force_step or (now - rec.created_at) >= min(1.0, step_interval / 2.0):
                rec.set_status(TaskStatus.RUNNING)
                self._emit(rec, "started", f"Task {rec.task_id} started")
                return True
            return False

        # RUNNING
        if not force_step and (now - rec.updated_at) < step_interval:
            return False

        next_step = rec.current_step + 1
        rec.current_step = next_step
        rec.progress = min(1.0, next_step / rec.total_steps)

        if rec.fail_at_step is not None and next_step >= rec.fail_at_step:
            rec.set_status(TaskStatus.FAILED)
            rec.error = f"simulated_failure_at_step_{next_step}"
            self._emit(rec, "failed", f"Simulated failure at step {next_step}/{rec.total_steps}")
            return True

        if rec.require_approval and next_step == rec.approval_step and rec.approval is None:
            approval_id = f"apr_{uuid.uuid4().hex[:8]}"
            rec.approval = ApprovalRequest(
                approval_id=approval_id,
                task_id=rec.task_id,
                operation=f"Simulated privileged mock operation at step {next_step} for {rec.label}",
                created_at=now,
                expires_at=now + self.approval_ttl_sec,
            )
            rec.set_status(TaskStatus.WAITING_FOR_APPROVAL)
            self._emit(
                rec,
                "waiting_for_approval",
                f"Waiting for approval {approval_id} at step {next_step}/{rec.total_steps}",
                {"approval_id": approval_id, "operation": rec.approval.operation},
            )
            return True

        if next_step >= rec.total_steps:
            rec.set_status(TaskStatus.COMPLETED)
            rec.progress = 1.0
            self._emit(rec, "completed", f"Task {rec.task_id} completed ({next_step}/{rec.total_steps})")
            return True

        self._emit(
            rec,
            "progress",
            f"Step {next_step}/{rec.total_steps} ({int(rec.progress * 100)}%)",
            {"step": next_step, "total_steps": rec.total_steps, "progress": rec.progress},
        )
        return True
