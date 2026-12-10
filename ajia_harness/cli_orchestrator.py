"""Dispatch local CLI tasks, then review and merge worktree changes."""
from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from . import cli_spec
from .cli_spec import (
    BASE_DIR, DEFAULT_ROLES_FILE, DEFAULT_WORKTREE_ROOT, _build_contract,
    build_cli_command, extract_cli_text, load_roles, resolve_cli_spec, validate_commit_subject,
)
from .lifecycle_hooks import HookRunner
from .platform_support import terminate_process_group
from .review_policy import (
    STALE_HOST_VERIFICATION_REASON,
    blocking_precheck_scopes, build_reviewer_prompt, check_build_contract, check_protected_paths,
    configured_verify_commands, evaluate_review_policy,
    load_review_policy, load_trusted_prechecks, parse_reviewer_verdict, protected_execution_paths, resolve_verify_commands,
    review_gate_scope, run_host_verifications, run_incremental_prechecks,
)
from .task_engine import StateCommitError, TaskEngine, TaskStatus
from .worktree_manager import WorktreeManager

_LOG = logging.getLogger(__name__)
_ZERO_DIFF_REASON = "未产生文件变更，缺少与当前工作区快照匹配且通过的宿主机独立验证证据"


def rollback_request_error(
    target_round: object, mode: object, steer_note: object, request_id: object, expected_event_seq: object,
) -> str | None:
    if type(target_round) is not int or target_round < 1:
        return "target_round must be a positive integer"
    if mode not in ("rework", "prepare_approval"):
        return "mode must be 'rework' or 'prepare_approval'"
    if steer_note is not None and not isinstance(steer_note, str):
        return "steer_note must be a string or null"
    if request_id is not None and (not isinstance(request_id, str) or not 1 <= len(request_id.strip()) <= 128):
        return "request_id must contain 1 to 128 characters after trimming"
    if expected_event_seq is not None and (type(expected_event_seq) is not int or expected_event_seq < 0):
        return "expected_event_seq must be a non-negative integer"
    return None


def prune_terminal_tasks(engine: TaskEngine, dispatcher: CliTaskDispatcher) -> list[dict[str, Any]]:
    dispatcher.retry_pending_cleanups()
    # The engine retains completed tasks whose cleanup still needs a retry.
    pruned = engine.prune_terminal_tasks()
    for task in pruned:
        if task["kind"] != "cli_exec" or (task.get("approval") or {}).get("merge_info"):
            continue
        repo_root = (task.get("cli_spec") or {}).get("repo_root")
        path, branch = task.get("worktree_path"), task.get("worktree_branch")
        if repo_root and (path or branch):
            try:
                WorktreeManager.cleanup(Path(repo_root), Path(path) if path else None, branch)
            except Exception:
                _LOG.warning("Could not clean up pruned task %s", task["task_id"], exc_info=True)
    return pruned


def _task_review_policy(spec: dict[str, Any]) -> dict[str, Any]:
    return cli_spec._task_review_policy(spec, load_review_policy)


def build_effective_prompt(
    spec: dict[str, Any], task: dict[str, Any], *, policy: dict[str, Any] | None = None,
) -> str:
    if policy is None:
        policy = _task_review_policy(spec)
    return cli_spec.build_effective_prompt(spec, task, policy=policy)


class CliTaskDispatcher:
    """Background worker dispatcher bridging TaskEngine cli_exec tasks to local CLI + worktrees."""

    def __init__(
        self,
        engine: TaskEngine,
        worktree_root: Path = DEFAULT_WORKTREE_ROOT,
        max_workers: int = 4,
        hook_runner: HookRunner | None = None,
    ) -> None:
        self.engine = engine
        self.worktree_root = worktree_root
        self.hook_runner = hook_runner if hook_runner is not None else HookRunner()
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="cli-worker")
        self._lock = threading.Lock()
        # Serialize stop requests with dispatch and the irreversible merge/finalize phase.
        # Always acquire this before _lock; subprocess registration only needs _lock.
        self._lifecycle_lock = threading.RLock()
        self._active: set[str] = set()
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._stopping = threading.Event()
        # Replaced only when a new execution is dispatched after the old worker exits.
        self._cancel_events: dict[str, threading.Event] = {}
        self._execution_counts: dict[str, int] = {}

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lifecycle_lock:
            self._stopping.set()
            with self._lock:
                procs = list(self._procs.values())
            for proc in procs:
                self._terminate_proc(proc)
            self.hook_runner.shutdown()
        # Workers take _lifecycle_lock when unwinding a cancelled execution.
        self._executor.shutdown(wait=wait, cancel_futures=True)

    @staticmethod
    def _terminate_proc(proc: subprocess.Popen[str]) -> None:
        terminate_process_group(proc)

    def _verification_cancelled(self, task_id: str) -> bool:
        with self._lock:
            event = self._cancel_events.get(task_id)
            return self._stopping.is_set() or (event is not None and event.is_set())

    def _update_execution(self, task_id: str, method: str, *args, **kwargs):
        with self._lifecycle_lock:
            if self._verification_cancelled(task_id):
                return False, "执行轮次已停止，忽略旧 worker 写入"
            with self._lock:
                count = self._execution_counts.get(task_id)
            if count is None:
                # Direct/in-memory callers can run a gate without dispatching a worker.
                task = self.engine.get_task(task_id)
                if not task:
                    return False, "任务不存在"
                count = task["rework_count"]
            return self.engine.update_cli_execution(
                task_id, count, lambda: getattr(self.engine, method)(task_id, *args, **kwargs),
                require_queued=method == "mark_cli_running")

    def _register_verification(self, task_id: str, proc: subprocess.Popen) -> None:
        with self._lock:
            self._procs[task_id] = proc
            event = self._cancel_events.get(task_id)
            stopped = self._stopping.is_set() or (event is not None and event.is_set())
        if stopped:
            self._terminate_proc(proc)
        self._update_execution(task_id, "set_cli_pid", proc.pid)

    def _forget_process(self, task_id: str, proc: subprocess.Popen) -> None:
        with self._lock:
            if self._procs.get(task_id) is proc:
                self._procs.pop(task_id)

    def _unregister_verification(self, task_id: str, proc: subprocess.Popen) -> None:
        self._forget_process(task_id, proc)
        task = self.engine.get_task(task_id)
        if task and task["pid"] == proc.pid:
            self._update_execution(task_id, "set_cli_pid", None)

    def poll_and_dispatch(self) -> int:
        """Schedule ready queued cli_exec tasks whose dependencies are satisfied."""
        self.retry_pending_cleanups()
        ready = self.engine.list_ready_cli_tasks()
        launched = 0
        with self._lifecycle_lock, self._lock:
            for task in ready:
                if self._stopping.is_set():
                    break
                tid = task["task_id"]
                if tid in self._active:
                    continue
                # The ready list may have been read before a concurrent cancellation.
                current = self.engine.get_task(tid)
                if not current or current["status"] != TaskStatus.QUEUED.value:
                    continue
                self._cancel_events[tid] = threading.Event()
                self._execution_counts[tid] = current["rework_count"]
                self._active.add(tid)
                self._executor.submit(self._run_task, tid)
                launched += 1
        return launched

    def cancel_and_cleanup(self, task_id: str, reason: str = "user_requested") -> tuple[bool, dict[str, Any] | str]:
        with self._lifecycle_lock:
            ok, res = self.engine.cancel_task(task_id, reason=reason)
            if not ok:
                return ok, res
            with self._lock:
                self._cancel_events.setdefault(task_id, threading.Event()).set()
                proc = self._procs.get(task_id)
            if proc is not None:
                self._terminate_proc(proc)
            self.hook_runner.cancel(task_id)
            return ok, res

    def _hook_cancel_check(self, task_id: str) -> Callable[[], bool]:
        with self._lock:
            event = self._cancel_events.get(task_id)
            if event is None:
                event = self._cancel_events[task_id] = threading.Event()
            return event.is_set

    def _notify_hook(self, event: str, task: dict, saved: dict, merge_info: dict | None = None) -> None:
        self.hook_runner.notify(
            event, task, saved["approval"], self.engine, merge_info=merge_info,
            lifecycle_lock=self._lifecycle_lock, cancelled=self._hook_cancel_check(task["task_id"]),
        )

    @staticmethod
    def _pending_cleanup(task: dict, repo_root: Path) -> dict:
        return {
            "repo_root": str(repo_root), "task_id": task["task_id"],
            "worktree_path": task.get("worktree_path"), "worktree_branch": task.get("worktree_branch"),
        }

    def _try_cleanup(self, pending: dict) -> bool:
        task_id = pending["task_id"]
        try:
            path = pending["worktree_path"]
            WorktreeManager.cleanup(Path(pending["repo_root"]), Path(path) if path else None,
                                    pending["worktree_branch"], task_id=task_id)
        except Exception as exc:
            if self.engine.record_cleanup_failure(task_id, str(exc)):
                _LOG.warning("Could not clean up completed task %s: %s", task_id, exc)
            return False
        return self.engine.clear_pending_cleanup(task_id)

    def retry_pending_cleanups(self) -> int:
        with self._lifecycle_lock:
            return sum(self._try_cleanup(pending) for pending in self.engine.list_pending_cleanups())

    def resolve_approval(
        self,
        task_id: str,
        approval_id: str | None,
        decision: str,
        source: str,
        trusted: bool,
        steer_note: str | None = None,
        *,
        commit_subject: str | None = None,
        confirm_skip_review: bool = False,
    ) -> tuple[bool, dict[str, Any] | str]:
        """Resolve an approval and schedule continued review on the dispatcher."""
        with self._lifecycle_lock:
            ok, result = self._resolve_approval(
                task_id, approval_id, decision, source, trusted, steer_note, commit_subject, confirm_skip_review,
            )
        if ok and decision.strip().lower() == "continue_review":
            self.poll_and_dispatch()
        return ok, result

    @staticmethod
    def _continued_review_changes(task: dict[str, Any]) -> dict[str, Any]:
        expected = task["approval"].get("snapshot")
        path = task.get("worktree_path")
        if not expected or not task.get("worktree_branch") or not WorktreeManager.has_worktree(path):
            raise ValueError("审批单缺少可继续审查的工作区快照")
        changes = WorktreeManager.inspect_changes(Path(path), base_commit=task.get("base_commit"))
        if list(changes["snapshot"]) != expected:
            raise ValueError("工作区与审批快照不一致，请重新验证和审查")
        policy = _task_review_policy(task["cli_spec"])
        violations = check_build_contract(changes, policy.get("allowed_paths"), policy.get("forbidden_paths"))
        if violations:
            raise ValueError("违反施工契约，禁止放行：" + "；".join(violations))
        return changes

    def _resolve_approval(
        self, task_id: str, approval_id: str | None, decision: str, source: str, trusted: bool,
        steer_note: str | None, commit_subject: str | None, confirm_skip_review: bool,
    ) -> tuple[bool, dict[str, Any] | str]:
        task = self.engine.get_task(task_id)
        if not task:
            return False, f"Task not found: {task_id}"
        norm = decision.strip().lower()
        if commit_subject is not None:
            if not trusted or norm not in {"approve", "approved"} or task.get("kind") != "cli_exec":
                return False, "只有受信任的人工批准合入可以覆写 Squash 提交主题"
            try:
                commit_subject = validate_commit_subject(commit_subject)
            except ValueError as exc:
                return False, str(exc)
        if task.get("kind") != "cli_exec":
            return self.engine.submit_approval(task_id, approval_id, decision, source, trusted)

        if norm == "continue_review":
            if self._verification_cancelled(task_id):
                return False, "调度器已关闭或任务已取消，不能继续审查"
            ok, current = self.engine.validate_pending_approval(task_id, approval_id, trusted=trusted)
            if not ok:
                return False, current
            if not current["approval"].get("can_continue_review"):
                return False, "此审批单无法放行验证与审查"
            try:
                changes = self._continued_review_changes(current)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                return False, str(exc)
            return self.engine.continue_cli_review(task_id, approval_id, source, trusted, changes["snapshot"])

        if norm == "rework":
            return self.engine.rework_cli_task(
                task_id=task_id, approval_id=approval_id, feedback=steer_note or "", source=source, trusted=trusted,
            )

        if norm in {"reject", "rejected"}:
            ok, res = self.engine.submit_approval(task_id, approval_id, "reject", source, trusted)
            if ok and isinstance(res, dict):
                spec = res.get("cli_spec") or {}
                repo_root = spec.get("repo_root")
                wt_path = res.get("worktree_path")
                wt_branch = res.get("worktree_branch")
                if repo_root and (wt_path or wt_branch):
                    WorktreeManager.cleanup(
                        Path(repo_root), Path(wt_path) if wt_path else None, wt_branch, task_id=task_id,
                    )
            return ok, res

        if norm in {"approve", "approved"}:
            approval = task.get("approval") or {}
            # Only a recorded merge can be replayed. Ordinary approvals keep their duplicate check.
            if (trusted is True and task["status"] == TaskStatus.COMPLETED.value
                    and approval.get("status") == "approved" and approval["approval_id"] == approval_id
                    and (approval.get("merge_info") or {}).get("merge_commit")
                    and (commit_subject is None or commit_subject == approval.get("commit_subject"))):
                if task.get("pending_cleanup"):
                    self._try_cleanup(task["pending_cleanup"])
                    task = self.engine.get_task(task_id) or task
                return True, task
            if self._verification_cancelled(task_id):
                return False, "调度器已关闭或任务已取消，不能开始合入"
            ok, res = self.engine.validate_pending_approval(task_id, approval_id, trusted=trusted)
            if not ok:
                return False, res
            assert isinstance(res, dict)
            spec = res.get("cli_spec") or {}
            repo_root = Path(str(spec.get("repo_root", BASE_DIR)))
            policy = _task_review_policy(spec)
            paths = {"allowed_paths": policy.get("allowed_paths"), "forbidden_paths": policy.get("forbidden_paths")}
            zero_diff = False
            if res["approval"].get("changed_files") == [] and res.get("worktree_path") and res.get("worktree_branch"):
                checked, snapshot = WorktreeManager.approval_snapshot(res, allowed_paths=None, forbidden_paths=None)
                if not checked:
                    return False, snapshot
                try:
                    live = WorktreeManager.inspect_changes(Path(res["worktree_path"]), base_commit=res.get("base_commit"))
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    return False, str(exc)
                if live["snapshot"] != snapshot:
                    return False, "工作区与已审查快照不一致，请重新验证和审查"
                zero_diff = not live["has_changes"]
            if not zero_diff:
                checked, snapshot = WorktreeManager.approval_snapshot(res, **paths)
                if not checked:
                    return False, snapshot
            if res["approval"].get("review_bypassed") and confirm_skip_review is not True:
                if zero_diff:
                    return False, "当前任务尚未完成独立验证，请打开审批简报放行验证或确认跳过后完成"
                return False, "当前改动尚未经过完整审查，请打开审批简报放行审查或确认跳过后合入"
            if commit_subject is not None and snapshot is None:
                return False, "审批单没有可合入的工作区快照"
            merge_info = {}
            pending_cleanup = None
            if zero_diff:
                pending_cleanup = self._pending_cleanup(res, repo_root)
            elif snapshot is not None:
                merged, merge_res = WorktreeManager.merge_task(
                    res, repo_root, snapshot, (res.get("approval") or {}).get("changed_files"), **paths,
                    commit_subject=commit_subject, trusted=trusted, cleanup=False,
                )
                if not merged:
                    self.engine.record_cli_event(task_id, "merge_failed", str(merge_res), {"error": str(merge_res)})
                    return False, str(merge_res)
                merge_info = merge_res
                pending_cleanup = self._pending_cleanup(res, repo_root)
            try:
                ok, saved = self.engine.finalize_cli_approval(
                    task_id=task_id, approval_id=approval_id, source=source, trusted=trusted,
                    merge_info=merge_info, commit_subject=commit_subject, pending_cleanup=pending_cleanup,
                    zero_diff=zero_diff,
                )
            except StateCommitError:
                if merge_info.get("merge_commit"):
                    return False, f"Git 已合入 {merge_info['merge_commit']}，任务状态落盘失败。请先核对合入记录。"
                return False, "审批结果落盘失败，请重试。"
            if ok:
                if pending_cleanup:
                    self._try_cleanup(pending_cleanup)
                    saved = self.engine.get_task(task_id) or saved
                if not zero_diff:
                    self._notify_hook("on_after_merge", res, saved, merge_info)
            return ok, saved

        return False, f"Invalid decision: {decision}"

    def rollback_round(
        self, task_id: str, target_round: int, *, mode: str = "rework",
        steer_note: str | None = None, source: str = "mcp_app_ui",
        request_id: str | None = None, expected_event_seq: int | None = None, dispatch_rework: bool = False,
    ) -> tuple[bool, dict[str, Any] | str]:
        error = rollback_request_error(target_round, mode, steer_note, request_id, expected_event_seq)
        if error:
            return False, error
        request_id = request_id.strip() if request_id is not None else None
        steer_note = (steer_note or "").strip() or None
        schedule = False

        def restore(current):
            nonlocal schedule
            if self._stopping.is_set():
                return False, "调度器已关闭"
            ok, result = self._rollback_round(current, target_round, mode, steer_note, source, request_id)
            schedule = ok and dispatch_rework and mode == "rework"
            return ok, result

        with self._lifecycle_lock:
            result = self.engine.update_cli_rollback(
                task_id, restore, target_round=target_round, mode=mode, steer_note=steer_note,
                request_id=request_id, expected_event_seq=expected_event_seq,
            )
        if schedule:
            self.poll_and_dispatch()
        return result

    def _rollback_round(
        self, task: dict[str, Any], target_round: int, mode: str, steer_note: str | None, source: str,
        request_id: str | None,
    ) -> tuple[bool, dict[str, Any] | str]:
        task_id = task["task_id"]
        with self._lock:
            if task_id in self._active and task["status"] != TaskStatus.WAITING_FOR_APPROVAL:
                return False, "执行进程仍在退出，请稍后回退"
        path = task.get("worktree_path")
        if not WorktreeManager.has_worktree(path):
            return False, "任务的隔离工作区已不存在"
        if not task.get("worktree_branch"):
            return False, "任务缺少登记的隔离分支，无法回退"
        wt = Path(path)
        round_data = next((r for r in task["rounds"] if r.get("round") == target_round), {})
        checkpoint_ref = round_data.get("checkpoint_ref")
        spec = task.get("cli_spec") or {}
        repo_root = Path(spec.get("repo_root", BASE_DIR))

        try:
            if checkpoint_ref != WorktreeManager.checkpoint_ref(task_id, target_round):
                return False, f"Round {target_round} 没有有效的检查点"
            snapshot = WorktreeManager.checkpoint_snapshot(repo_root, checkpoint_ref)
            recorded = round_data.get("snapshot")
            if recorded is not None and recorded != list(snapshot):
                return False, f"Round {target_round} 的检查点与原始快照不一致"
            if mode == "prepare_approval":
                # Refuse an ineligible approval before changing the worktree or approval ID.
                changes = WorktreeManager.inspect_changes(wt, base_commit=task.get("base_commit"), snapshot=snapshot)
                if not changes["changed_files"]:
                    return False, "任务没有实际文件差异，无法准备合并审批"
                policy = _task_review_policy(spec)
                violations = check_build_contract(changes, policy.get("allowed_paths"), policy.get("forbidden_paths"))
                if violations:
                    return False, "违反施工契约，禁止准备合并审批：" + "；".join(violations)
            restored = WorktreeManager.restore_checkpoint(
                repo_root, wt, checkpoint_ref, expected_branch=task["worktree_branch"],
            )
            if restored != snapshot:
                return False, f"Round {target_round} 的检查点在恢复期间发生变化"
            if mode == "prepare_approval":
                changes = WorktreeManager.inspect_changes(wt, base_commit=task.get("base_commit"), snapshot=restored)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            return False, f"恢复检查点失败：{exc}"

        if mode == "rework":
            note = steer_note or "请核对现有改动并继续完成任务。"
            instruction = f"[已将工作区回退至 Round {target_round} 快照，请以当前磁盘文件为准继续修改]\n{note}"
            return self.engine.rollback_cli_task_for_rework(
                task_id, target_round, instruction, checkpoint_ref=checkpoint_ref, source=source,
                request_id=request_id, steer_note=steer_note,
            )

        operation = f"将恢复的 Round {target_round} 快照（{len(changes['changed_files'])} 个文件）合并至 {repo_root}"
        ok, saved = self.engine.rollback_cli_task_for_approval(
            task_id, target_round, operation, changed_files=changes["changed_files"],
            diff_stat=changes["diff_stat"], diff_preview=changes["diff_preview"],
            snapshot=restored, checkpoint_ref=checkpoint_ref, source=source,
            request_id=request_id, steer_note=steer_note,
        )
        if ok:
            with self._lock:
                self._cancel_events[task_id] = threading.Event()
            self._notify_hook("on_waiting_approval", task, saved)
        return ok, saved

    def _checkpoint_round(
        self, task: dict[str, Any], snapshot: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        path = task.get("worktree_path")
        if not WorktreeManager.has_worktree(path):
            return {}
        spec = task.get("cli_spec") or {}
        task_id = task["task_id"]
        round_num = task["rework_count"] + 1
        details: dict[str, Any] = {}
        try:
            wt = Path(path)
            if snapshot is None:
                snapshot = WorktreeManager.review_snapshot(wt)
            details["snapshot"] = list(snapshot)
            details["checkpoint_ref"] = WorktreeManager.save_checkpoint(
                Path(spec.get("repo_root", BASE_DIR)), wt, task_id, round_num, snapshot,
                base_commit=task.get("base_commit"),
            )
        except Exception:
            _LOG.warning("Could not save checkpoint for %s round %s", task_id, round_num, exc_info=True)
        return details

    def _save_cancelled_checkpoint(self, task: dict, count: int) -> None:
        number = count + 1
        try:
            spec = task.get("cli_spec") or {}
            if spec.get("sandbox") != "workspace-write" or not WorktreeManager.has_worktree(task.get("worktree_path")):
                return
            if not any(r.get("round") == number and r.get("outcome") == "cancelled" and not r.get("checkpoint_ref")
                       for r in task["rounds"]):
                return
            wt = Path(task["worktree_path"])
            changes = WorktreeManager.inspect_changes(wt, base_commit=task.get("base_commit"))
            ref = WorktreeManager.save_checkpoint(
                Path(spec["repo_root"]), wt, task["task_id"], number, changes["snapshot"],
                base_commit=task.get("base_commit"),
            )
            self.engine.attach_cancelled_round_checkpoint(
                task["task_id"], number, checkpoint_ref=ref, snapshot=changes["snapshot"],
                changed_files=changes["changed_files"], diff_stat=changes["diff_stat"],
            )
        except Exception:
            _LOG.warning("Could not save cancelled checkpoint for %s round %s", task["task_id"], number, exc_info=True)

    def _execute_cli_subprocess(
        self, task_id: str, cmd: list[str], run_cwd: str, timeout_sec: int, *, reviewer: bool = False,
    ) -> str | None:
        role = "reviewer" if reviewer else "coder"
        usage_stream = cli_spec.CliUsageStream()

        def record_event(index, event, text, thread_id, final_message):
            usage, replace_usage = usage_stream.record(event)
            self._update_execution(
                task_id, "record_cli_event", "reviewer_event" if reviewer else "cli_event",
                f"CLI event #{index}: {event.get('type', 'event')}",
                data={"seq_idx": index, "event_type": event.get("type"), "text": text},
                thread_id=None if reviewer else thread_id, final_message=None if reviewer else final_message,
                activity=cli_spec.extract_cli_activity(event, reviewer=reviewer),
                usage_delta=usage, role=role, replace_usage=replace_usage,
            )

        started_at = time.monotonic()
        if self._update_execution(task_id, "record_cli_activity", role=role, process_started_at=started_at) is not True:
            return None
        process = None
        reaped = False

        def register(proc: subprocess.Popen[str]) -> None:
            nonlocal process
            process = proc
            self._register_verification(task_id, proc)

        def persist_finish() -> None:
            self._update_execution(
                task_id, "record_cli_activity", role=role, duration_sec=time.monotonic() - started_at,
                process_finished_at=time.time(),
            )
            self._update_execution(task_id, "set_cli_pid", None)

        try:
            result = cli_spec.run_cli_subprocess(
                cmd, run_cwd, timeout_sec, on_start=register, terminate=self._terminate_proc, on_event=record_event,
            )
            reaped = True
            persist_finish()
            return result
        except BaseException as exc:
            if process is not None:
                # Either callback can raise before run_cli_subprocess reaches wait().
                self._terminate_proc(process)
                process.wait()
            if not reaped:
                reaped = True
                if isinstance(exc, Exception) and not isinstance(exc, StateCommitError):
                    persist_finish()
            raise
        finally:
            if process is not None and reaped:
                self._forget_process(task_id, process)

    def _run_reviewer_and_gate(
        self, task_id: str, changes: dict[str, Any], operation: str, *, final_message: str | None = None,
    ) -> bool:
        task = self.engine.get_task(task_id)
        spec = task["cli_spec"]
        policy = _task_review_policy(spec)
        run_reviewer = bool(spec.get("auto_review") and policy["enabled"])
        verify_configured = bool(configured_verify_commands(policy, spec["repo_root"]))
        verdict = error = host_verification = host_snapshot = reviewed_snapshot = reviewer_spec = None
        prechecks = commit_preflight = None
        precheck_snapshot = None
        hook_block = hook_failure = commit_block = None
        precheck_blocks = []
        manual_reasons = []
        prechecks_reached = reviewer_started = False
        authorized = set()
        for event in reversed(task["events"]):
            if event["event_type"] in {"resumed", "round_rolled_back"}:
                break
            if event["event_type"] == "review_gate_authorized" and event["data"].get("trusted") is True:
                authorized.update(event["data"]["gates"])
        self._update_execution(
            task_id, "record_cli_round_progress", changes["changed_files"], changes["diff_stat"],
            final_message=final_message, zero_diff=not changes["has_changes"],
        )

        def path_blocks() -> list[str]:
            return [f"path:{path}" for path in protected_execution_paths(changes, policy)
                    if f"path:{path}" not in authorized]

        def contract_violations() -> list[str]:
            return check_build_contract(changes, policy.get("allowed_paths"), policy.get("forbidden_paths"))

        def blocked_paths() -> bool:
            return bool(path_blocks() or contract_violations())

        def capture_verified_changes() -> None:
            nonlocal reviewed_snapshot, changes, operation
            wt = Path(task["worktree_path"])
            changes = WorktreeManager.inspect_changes(wt, base_commit=task.get("base_commit"))
            reviewed_snapshot = changes["snapshot"]
            if host_verification is not None and host_snapshot != reviewed_snapshot:
                host_verification["snapshot_matches"] = False
            if changes["has_changes"]:
                operation = f"将隔离工作区 `{task['worktree_branch']}`（{len(changes['changed_files'])} 个文件）合并至 {spec['repo_root']}"
            else:
                operation = "确认未产生文件变更的任务可以完成"

        def precheck_started() -> None:
            self._update_execution(
                task_id, "record_cli_event", "precheck_started", "开始增量静态预检", phase="prechecking",
                activity={"kind": "command", "summary": "开始增量静态预检"}, role="system",
            )

        def run_prechecks() -> None:
            nonlocal prechecks, precheck_snapshot, precheck_blocks, prechecks_reached, blocked
            if reviewed_snapshot is None:
                capture_verified_changes()
                blocked = blocked_paths()
                if blocked:
                    return
            before_snap = reviewed_snapshot
            prechecks_reached = True
            previous = prechecks
            prechecks = run_incremental_prechecks(
                load_trusted_prechecks(spec["repo_root"]), changes["changed_files"],
                changes.get("deleted_files", []), task["worktree_path"],
                cancelled=lambda: self._verification_cancelled(task_id),
                on_start=lambda proc: self._register_verification(task_id, proc),
                on_finish=lambda proc: self._unregister_verification(task_id, proc), on_run=precheck_started,
            )
            if self._verification_cancelled(task_id):
                return
            precheck_snapshot = before_snap
            if prechecks is not None:
                prechecks["snapshot_tree"] = before_snap[1]
            if prechecks is not None or previous is not None:
                self._update_execution(
                    task_id, "record_cli_round_progress", changes["changed_files"], changes["diff_stat"],
                    prechecks=prechecks, clear_prechecks=prechecks is None, zero_diff=not changes["has_changes"],
                )
            if prechecks is not None:
                self._update_execution(
                    task_id, "record_cli_event", "precheck_completed", "增量静态预检完成",
                    data={key: prechecks[key] for key in (
                        "all_passed", "total", "passed_count", "failed_count", "action", "snapshot_tree",
                    )},
                    activity={"kind": "message", "summary": "增量静态预检完成"}, role="system",
                )
            precheck_blocks = blocking_precheck_scopes(prechecks) if prechecks else []
            capture_verified_changes()
            blocked = blocked_paths()
            if reviewed_snapshot != before_snap:
                raise ValueError("静态预检期间工作区已改变，预检快照已过期")

        def commit_preflight_started() -> None:
            self._update_execution(
                task_id, "record_cli_event", "commit_preflight_started", "开始提交预检", phase="commit_preflight",
                activity={"kind": "command", "summary": "开始提交预检"}, role="system",
            )

        def check_commit() -> bool:
            nonlocal commit_preflight, commit_block
            previous = commit_preflight
            commit_preflight = WorktreeManager.preflight_commit(
                task, changes, cancelled=lambda: self._verification_cancelled(task_id), on_run=commit_preflight_started,
            ) if changes.get("changed_files") else None
            if commit_preflight is not None or previous is not None:
                self._update_execution(task_id, "record_cli_commit_preflight", commit_preflight)
            if commit_preflight is None:
                commit_block = None
                return False
            self._update_execution(
                task_id, "record_cli_event", "commit_preflight_completed", "提交预检完成",
                data={key: commit_preflight[key] for key in ("all_passed", "action", "commit_subject", "snapshot_tree")},
                activity={"kind": "message", "summary": "提交预检完成"}, role="system",
            )
            commit_block = None if commit_preflight["all_passed"] else review_gate_scope(
                "commit_preflight", commit_preflight["reason"], changes["changed_files"],
            )
            if commit_block and commit_preflight["action"] == "escalate" and authorized:
                # The commit preflight detects writes to the target's actual hooks path.
                # An existing path grant covers that same gate, while the hooks stay skipped.
                location = WorktreeManager._commit_hook_paths(Path(spec["repo_root"]))
                if location:
                    hook_paths = [
                        path for path in changes["changed_files"]
                        if WorktreeManager._changes_commit_hooks(*location, [path])
                    ]
                    if hook_paths and all(f"path:{path}" in authorized for path in hook_paths):
                        return False
            return bool(commit_block and commit_block not in authorized)

        blocked = blocked_paths()
        commit_blocked = False
        preflight_snapshot = None
        try:
            if not blocked and self.hook_runner.has_hooks("on_before_review", spec["repo_root"]):
                hook_error = self.hook_runner.run(
                    "on_before_review", {**task, "changed_files": changes["changed_files"]}, self.engine,
                    cancelled=self._hook_cancel_check(task_id),
                )
                if self._verification_cancelled(task_id):
                    return False
                if hook_error:
                    hook_failure = f"before_review_hook_failed: {hook_error}"
                capture_verified_changes()
                if hook_error:
                    gate = review_gate_scope("on_before_review", hook_error, changes["changed_files"])
                    if gate in authorized:
                        manual_reasons.append(hook_failure)
                    else:
                        hook_block = gate
                blocked = blocked_paths()
            if not blocked and not hook_block and (changes.get("changed_files") or verify_configured):
                run_prechecks()
                if self._verification_cancelled(task_id):
                    return False
            if not blocked and not hook_block and authorized.issuperset(precheck_blocks):
                preflight_snapshot = changes.get("snapshot")
                commit_blocked = check_commit()
                if self._verification_cancelled(task_id):
                    return False
            if (not blocked and not hook_block and authorized.issuperset(precheck_blocks) and not commit_blocked
                    and ((run_reviewer and changes["has_changes"]) or verify_configured)):
                verify_cmds = resolve_verify_commands(policy, spec["repo_root"])
                if verify_cmds:
                    reviewed_snapshot = None
                    host_snapshot = changes.get("snapshot")
                    self._update_execution(
                        task_id, "record_cli_event", "host_verify_started", "开始宿主机验证",
                        data={"commands": verify_cmds, "cwd": task["worktree_path"]}, phase="verifying",
                        activity={"kind": "command", "summary": "开始宿主机验证"}, role="system",
                    )
                    host_verification = run_host_verifications(
                        verify_cmds, task["worktree_path"], timeout_sec=int(policy.get("verify_timeout_sec") or 120),
                        cancelled=lambda: self._verification_cancelled(task_id),
                        on_start=lambda proc: self._register_verification(task_id, proc),
                        on_finish=lambda proc: self._unregister_verification(task_id, proc))
                if self._verification_cancelled(task_id):
                    return False
                if reviewed_snapshot is None:
                    capture_verified_changes()
                    blocked = blocked_paths()
                if host_verification is not None:
                    self._update_execution(
                        task_id, "record_cli_round_progress", changes["changed_files"], changes["diff_stat"],
                        host_verification=host_verification, zero_diff=not changes["has_changes"],
                    )
                    self._update_execution(
                        task_id, "record_cli_event", "host_verify_completed", "宿主机验证完成",
                        data={k: v for k, v in host_verification.items() if k != "results"},
                        activity={"kind": "message", "summary": "宿主机验证完成"}, role="system",
                    )
                if reviewed_snapshot != preflight_snapshot and commit_preflight is not None:
                    commit_preflight = commit_block = None
                    self._update_execution(task_id, "record_cli_commit_preflight", None)
                if not blocked and reviewed_snapshot != precheck_snapshot:
                    run_prechecks()
                    if self._verification_cancelled(task_id):
                        return False
                prechecks_passed_or_authorized = authorized.issuperset(precheck_blocks)
                if not blocked and prechecks_passed_or_authorized and reviewed_snapshot != preflight_snapshot:
                    commit_blocked = check_commit()
                if self._verification_cancelled(task_id):
                    return False
                if (run_reviewer and changes["has_changes"] and not blocked
                        and prechecks_passed_or_authorized and not commit_blocked):
                    if host_verification is None:
                        self._update_execution(
                            task_id, "record_cli_round_progress", changes["changed_files"], changes["diff_stat"],
                            zero_diff=False,
                        )
                    ok, resolved = resolve_cli_spec(
                        prompt=build_reviewer_prompt(
                            task, changes, policy, host_verification=host_verification, prechecks=prechecks,
                            commit_preflight=commit_preflight,
                        ),
                        repo_root=task["worktree_path"], role=policy["reviewer_role"], sandbox="read-only", auto_review=False,
                    )
                    if not ok:
                        raise ValueError(resolved)
                    reviewer_spec = resolved
                    cmd = build_cli_command(**{k: reviewer_spec[k] for k in ("agent", "prompt", "sandbox", "model", "effort")}, cwd=task["worktree_path"])
                    self._update_execution(
                        task_id, "record_cli_activity", phase="reviewing", role="reviewer",
                        activity={"kind": "review", "summary": "开始审查工作区变更"},
                    )
                    reviewer_started = True
                    output = self._execute_cli_subprocess(task_id, cmd, task["worktree_path"], reviewer_spec["timeout_sec"], reviewer=True)
                    verdict = parse_reviewer_verdict(output)
        except StateCommitError:
            raise
        except Exception as exc:
            error = error or str(exc)
        if reviewed_snapshot is None and task.get("worktree_path"):
            try:
                capture_verified_changes()
                blocked = blocked_paths()
            except Exception as exc:
                error = error or str(exc)
        review = {}
        host_stale = host_verification is not None and host_verification.get("snapshot_matches") is False
        host_passed = (not host_stale and host_verification is not None and reviewed_snapshot is not None
                       and host_verification.get("all_passed") is True and host_snapshot == reviewed_snapshot)
        path_gate_blocks = path_blocks()
        violations = contract_violations()
        precheck_gate_blocks = [gate for gate in precheck_blocks if gate not in authorized]
        if precheck_blocks and not precheck_gate_blocks:
            manual_reasons.append(prechecks["escalation_reason"] or prechecks["rework_instruction"])
        gate_blocks = [*path_gate_blocks, *precheck_gate_blocks]
        if hook_block:
            gate_blocks.append(hook_block)
        if commit_blocked:
            gate_blocks.append(commit_block)
        protected = check_protected_paths(changes, policy["protected_paths"])
        if ((run_reviewer and changes["has_changes"]) or protected or violations or error or gate_blocks
                or manual_reasons or commit_block):
            previous_round = (task.get("rounds") or [{}])[-1]
            previous_commit_preflight = (
                previous_round.get("commit_preflight") if previous_round.get("round") == task["rework_count"] else None
            )
            execution_block_reason = hook_failure if hook_block else ""
            if path_gate_blocks:
                execution_block_reason = "\n".join(filter(None, (
                    execution_block_reason, "前置审查门禁需要人工放行",
                    "；".join(violations),
                )))
            review = evaluate_review_policy(verdict, changes, task["rework_count"], policy,
                                            review_error=error, host_verification=host_verification, prechecks=prechecks,
                                            commit_preflight=commit_preflight, previous_commit_preflight=previous_commit_preflight,
                                            execution_block_reason=execution_block_reason,
                                            prechecks_authorized=bool(precheck_blocks and not precheck_gate_blocks),
                                            commit_preflight_authorized=bool(commit_block and not commit_blocked),
                                            manual_reasons=manual_reasons)
            if precheck_gate_blocks and prechecks["action"] == "auto_rework" and not run_reviewer and not blocked and not commit_blocked:
                review.pop("rework_instruction", None)
                review.update(
                    decision="escalated",
                    escalation_reason="自动审查已关闭，静态预检失败需人工处理。\n" + prechecks["rework_instruction"],
                )
            if hook_block:
                review["review_error"] = hook_failure
            if reviewer_spec:
                model = reviewer_spec.get("model") or reviewer_spec.get("agent")
                if model:
                    review.setdefault("reviewer_model", model)
                if reviewer_spec.get("effort"):
                    review.setdefault("reviewer_effort", reviewer_spec["effort"])
        else:
            if prechecks is not None:
                review["prechecks"] = prechecks
            if commit_preflight is not None:
                review["commit_preflight"] = commit_preflight
            if host_verification is not None:
                review["host_verification"] = host_verification
            if host_stale:
                review.update(decision="escalated", escalation_reason=STALE_HOST_VERIFICATION_REASON)
            elif host_verification is not None and host_verification.get("all_passed") is False:
                review.update(decision="escalated", escalation_reason="宿主机验证未通过")
        zero_diff = not changes["has_changes"]
        complete_zero_diff = (zero_diff and host_passed and not gate_blocks and not violations
                              and review.get("decision") not in {"escalated", "auto_rework"})
        if zero_diff and not complete_zero_diff:
            reason = "未产生文件变更" if host_passed else _ZERO_DIFF_REASON
            review.update(decision="escalated", escalation_reason="\n".join(filter(None, (
                reason, review.get("escalation_reason") or review.get("rework_instruction"),
            ))))
        with self._lifecycle_lock:
            # Policy evaluation may race shutdown/cancel. Recheck inside the same
            # critical section used by stop requests and retain it through finalization.
            current = self.engine.get_task(task_id)
            if (self._verification_cancelled(task_id) or not current
                    or current["status"] != TaskStatus.RUNNING.value):
                return False
            round_details = {
                "final_message": final_message,
                "host_verification": host_verification,
                "prechecks": prechecks,
                "ai_review": review or None,
                "changed_files": changes.get("changed_files", []),
                "diff_stat": changes.get("diff_stat", ""),
                "zero_diff": zero_diff,
                **self._checkpoint_round(current, reviewed_snapshot),
            }
            if review.get("decision") == "auto_rework":
                ok, _ = self._update_execution(task_id, "auto_rework_cli_task", review["rework_instruction"], **round_details)
                return ok
            if complete_zero_diff:
                pending_cleanup = self._pending_cleanup(task, Path(spec["repo_root"]))
                ok, _ = self._update_execution(task_id, "complete_cli_task", pending_cleanup=pending_cleanup, **round_details)
                if ok:
                    self._try_cleanup(pending_cleanup)
                return False
            merge_error = None
            if review.get("decision") == "auto_approved":
                repo_root = Path(spec["repo_root"])
                merged, info = WorktreeManager.merge_task(
                    task, repo_root, reviewed_snapshot, changes.get("changed_files"),
                    allowed_paths=policy.get("allowed_paths"), forbidden_paths=policy.get("forbidden_paths"), cleanup=False,
                )
                if merged:
                    pending_cleanup = self._pending_cleanup(task, repo_root)
                    ok, saved = self._update_execution(
                        task_id, "finalize_ai_auto_approval", operation, diff_preview=changes["diff_preview"],
                        merge_info=info, pending_cleanup=pending_cleanup, **round_details)
                    if ok:
                        self._try_cleanup(pending_cleanup)
                        self._notify_hook("on_after_merge", task, saved, info)
                    return False
                merge_error = str(info)
                review.update(decision="escalated", escalation_reason=f"自动合入失败：{merge_error}")
            if reviewed_snapshot is None:
                self._update_execution(
                    task_id, "fail_cli_task", f"review_snapshot_failed: {error or '无法生成工作区快照'}", **round_details)
                return False
            missing_gates = []
            if (gate_blocks or violations) and (spec.get("auto_review") or verify_configured):
                if not prechecks_reached and changes["changed_files"]:
                    missing_gates.append("prechecks")
                if verify_configured and (host_verification is None or host_stale):
                    missing_gates.append("host_verification")
                if run_reviewer and changes["has_changes"] and not reviewer_started:
                    missing_gates.append("ai_review")
            ok, saved = self._update_execution(
                task_id, "set_cli_waiting_approval", operation, diff_preview=changes["diff_preview"],
                escalation_reason=review.get("escalation_reason"), merge_error=merge_error,
                missing_gates=missing_gates, review_gate_blocks=gate_blocks if not violations else [],
                **round_details)
            if ok:
                self._notify_hook("on_waiting_approval", task, saved)
            return False

    def _run_task(self, task_id: str) -> None:
        redispatch = False
        final_message = None
        try:
            task = self.engine.get_task(task_id)
            if not task or task["status"] in {s.value for s in (TaskStatus.CANCELLED, TaskStatus.FAILED, TaskStatus.COMPLETED)}:
                return

            with self._lock:
                count = self._execution_counts.get(task_id, task["rework_count"])
            if task["rework_count"] != count or self._verification_cancelled(task_id):
                return

            spec = task.get("cli_spec") or {}
            sandbox = str(spec.get("sandbox", "read-only"))
            repo_root = Path(str(spec.get("repo_root", BASE_DIR)))
            timeout_sec = int(spec.get("timeout_sec", 120))
            worktree = {key: task.get(key) for key in ("worktree_path", "worktree_branch", "base_branch", "base_commit")}
            if (task.get("approval") or {}).get("status") == "continued":
                ok, _ = self._update_execution(task_id, "mark_cli_running", **worktree)
                if ok:
                    changes = self._continued_review_changes(task)
                    final_message = task.get("final_message")
                    redispatch = self._run_reviewer_and_gate(
                        task_id, changes, "", final_message=final_message,
                    )
                return
            new_worktree = None
            if sandbox == "workspace-write" and not worktree["worktree_path"]:
                started = self._update_execution(
                    task_id, "record_cli_activity", phase="creating_worktree", role="system",
                    activity={"kind": "command", "summary": "创建隔离工作区"},
                )
                if started is not True:
                    return
                try:
                    new_worktree, branch, base_branch, base_commit = WorktreeManager.create(repo_root, task_id, self.worktree_root)
                except Exception as exc:
                    self._update_execution(task_id, "fail_cli_task", f"worktree_setup_failed: {exc}")
                    return
                try:
                    bootstrap = WorktreeManager.sync_worktree_includes(repo_root, new_worktree)
                except Exception as exc:
                    try:
                        WorktreeManager.cleanup(repo_root, new_worktree, branch)
                    finally:
                        self._update_execution(task_id, "fail_cli_task", f"worktree_include_failed: {exc}")
                    return
                if bootstrap["applied"]:
                    message = f"同步 worktree 预热项（copy {bootstrap['copied']}, symlink {bootstrap['symlinked']}）"
                    self._update_execution(
                        task_id, "record_cli_event", "worktree_bootstrap", message, data=bootstrap,
                        activity={"kind": "command", "summary": message}, role="system",
                    )
                worktree.update(worktree_path=str(new_worktree), worktree_branch=branch,
                                base_branch=base_branch, base_commit=base_commit)
                if self.hook_runner.has_hooks("on_worktree_create", str(repo_root)):
                    error = self.hook_runner.run(
                        "on_worktree_create", task | worktree, self.engine, cancelled=self._hook_cancel_check(task_id),
                    )
                    if error:
                        try:
                            WorktreeManager.cleanup(repo_root, new_worktree, branch)
                        finally:
                            self._update_execution(task_id, "fail_cli_task", f"worktree_hook_failed: {error}")
                        return

            ok, task = self._update_execution(task_id, "mark_cli_running", **worktree)
            if not ok:
                if new_worktree is not None:
                    WorktreeManager.cleanup(repo_root, new_worktree, worktree["worktree_branch"])
                return

            run_cwd = worktree["worktree_path"] or str(repo_root)
            cmd = build_cli_command(
                agent=str(spec.get("agent", "codex")), prompt=build_effective_prompt(spec, task), cwd=run_cwd,
                sandbox=sandbox, model=spec.get("model"), effort=spec.get("effort"),
                thread_id=task.get("thread_id"), rework_count=int(task.get("rework_count") or 0),
            )
            output = self._execute_cli_subprocess(task_id, cmd, run_cwd, timeout_sec)
            final_message = output if isinstance(output, str) else None
            current = self.engine.get_task(task_id)
            if not current or current["status"] != TaskStatus.RUNNING.value:
                return
            self._update_execution(task_id, "record_cli_process_exit")

            if sandbox == "read-only" or not worktree["worktree_path"]:
                self._update_execution(task_id, "complete_cli_task", final_message=final_message)
                return

            changes = WorktreeManager.inspect_changes(Path(run_cwd), base_commit=worktree["base_commit"])
            redispatch = self._run_reviewer_and_gate(task_id, changes, "", final_message=final_message)
        except StateCommitError:
            # Storage failure leaves the last committed round intact for recovery.
            _LOG.exception("Could not persist CLI task %s", task_id)
        except Exception as exc:
            error = str(exc)
            with self._lifecycle_lock:
                current = self.engine.get_task(task_id)
                if not current or current["status"] not in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
                    return
                if self._verification_cancelled(task_id):
                    return
                checkpoint = self._checkpoint_round(current)
                if error.startswith("cli_timeout_after_"):
                    spec = current.get("cli_spec") or {}
                    instruction = (
                        "上次执行已达时限，请基于当前工作区已有进度继续完成收尾并自检。"
                        if spec.get("sandbox") == "workspace-write"
                        else "上次执行已达时限，请停止继续大范围扫描，立即基于已掌握证据输出最终结论。"
                    )
                    redispatch, _ = self._update_execution(
                        task_id, "auto_resume_cli_task", instruction, reason=error, **checkpoint,
                    )
                if not redispatch:
                    failure = error if error.startswith(("cli_timeout_", "cli_exit_")) else f"cli_worker_exception: {error}"
                    self._update_execution(task_id, "fail_cli_task", failure, final_message=final_message, **checkpoint)
        finally:
            with self._lifecycle_lock:
                current = self.engine.get_task(task_id)
                with self._lock:
                    count = self._execution_counts.pop(task_id, None)
                if current and current["status"] == TaskStatus.CANCELLED.value and count is not None:
                    self._save_cancelled_checkpoint(current, count)
                with self._lock:
                    self._active.discard(task_id)
                # A continuation reuses the same round number as the retiring worker.
                pending_resume = (
                    current and current["status"] == TaskStatus.QUEUED.value
                    and (current["rework_count"] != count
                         or (current.get("approval") or {}).get("status") == "continued")
                )
            if redispatch or pending_resume:
                self.poll_and_dispatch()
