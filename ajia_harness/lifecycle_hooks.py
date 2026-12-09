"""Run trusted lifecycle hooks in the task worktree or the target repository."""
from __future__ import annotations

import copy
import json
import logging
import os
import subprocess
import tempfile
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .paths import resolve_roles_file
from .platform_support import start_isolated_process, terminate_process_group
from .review_policy import _canonical_repo_keys
from .task_engine import TERMINAL_STATUSES, TaskEngine

HOOK_EVENTS = ("on_worktree_create", "on_before_review", "on_waiting_approval", "on_after_merge")
_NOTIFICATION_EVENTS = frozenset(HOOK_EVENTS[2:])
_OUTPUT_LIMIT = 4000
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Hook:
    name: str
    blocking: bool
    action: Any


def _configured_hooks(raw: Any) -> dict[str, tuple[_Hook, ...]]:
    events = {}
    if isinstance(raw, dict):
        for event in HOOK_EVENTS:
            entries = raw.get(event)
            if isinstance(entries, list) and entries:
                hooks = []
                for index, item in enumerate(entries, 1):
                    config = item if isinstance(item, dict) else {}
                    name = str(config.get("name") or f"{event}[{index}]")
                    hooks.append(_Hook(name, config.get("blocking") is True, config))
                events[event] = tuple(hooks)
    return events


def _record_hook_event(engine: TaskEngine, task_id: str, event_type: str, message: str, data: dict) -> None:
    with engine._lock:
        task = engine._tasks.get(task_id)
        sequence = task.next_event_seq if task is not None else None
        engine.record_cli_event(task_id, event_type, message, data)
        # The public writer ignores terminal tasks. Notifications can finish
        # after completion or cancellation, so append only their audit event.
        if task is not None and task.status in TERMINAL_STATUSES and task.next_event_seq == sequence:
            engine._emit(task, event_type, message, data)
            engine._save_state()


class HookRunner:
    """Load trusted config once on first use and track hook process groups."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded = False
        self._global: dict[str, tuple[_Hook, ...]] = {}
        self._repos: dict[str, dict[str, tuple[_Hook, ...]]] = {}
        self._callbacks: dict[str, tuple[_Hook, ...]] = {}
        self._processes: dict[str, set[subprocess.Popen]] = defaultdict(set)
        self._notifications: ThreadPoolExecutor | None = None
        self._stopped = threading.Event()

    def register(
        self, event: str, callback: Callable[[dict[str, Any]], Any], *,
        name: str | None = None, blocking: bool = False,
    ) -> None:
        """Register a synchronous callback. Raise or return False to signal failure."""
        if event not in HOOK_EVENTS:
            raise ValueError(f"Unknown hook event: {event}")
        hook = _Hook(name or getattr(callback, "__name__", event), blocking, callback)
        with self._lock:
            self._callbacks[event] = (*self._callbacks.get(event, ()), hook)

    def _load_config(self) -> None:
        with self._lock:
            if self._loaded:
                return
            path = resolve_roles_file()
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                raw = {}
            if isinstance(raw, dict):
                self._global = _configured_hooks(raw.get("hooks"))
                repos = raw.get("repo_hooks")
                if isinstance(repos, dict):
                    for key, value in repos.items():
                        canonical = _canonical_repo_keys(key)[-1]
                        events = self._repos.setdefault(canonical, {})
                        for event, hooks in _configured_hooks(value).items():
                            events[event] = (*events.get(event, ()), *hooks)
            self._loaded = True

    def _hooks_for(self, event: str, repo_root: str) -> tuple[_Hook, ...]:
        if not self._loaded:
            self._load_config()
        canonical = _canonical_repo_keys(repo_root)[-1] if self._repos else None
        return (
            self._global.get(event, ())
            + self._repos.get(canonical, {}).get(event, ())
            + self._callbacks.get(event, ())
        )

    def has_hooks(self, event: str, repo_root: str) -> bool:
        return bool(self._hooks_for(event, repo_root))

    def notify(
        self, event: str, task: dict[str, Any], approval: dict[str, Any], engine: TaskEngine, *,
        lifecycle_lock: threading.RLock, cancelled: Callable[[], bool],
        merge_info: dict[str, Any] | None = None,
    ) -> None:
        """Queue a notification in transition order, deferring execution until the lock is released."""
        def deliver() -> None:
            with lifecycle_lock:
                pass
            self.run(event, task | {"approval": approval}, engine, cancelled=cancelled, merge_info=merge_info)

        try:
            if not self.has_hooks(event, task["cli_spec"]["repo_root"]):
                return
            with self._lock:
                if self._stopped.is_set():
                    return
                if self._notifications is None:
                    self._notifications = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cli-hook")
                self._notifications.submit(deliver)
        except Exception:
            _LOG.exception("Could not schedule %s for task %s", event, task["task_id"])

    def run(
        self, event: str, task: dict[str, Any], engine: TaskEngine, *,
        cancelled: Callable[[], bool], merge_info: dict[str, Any] | None = None,
    ) -> str | None:
        """Run hooks in order and return the first blocking failure, if any."""
        repo_root = task["cli_spec"]["repo_root"]
        hooks = self._hooks_for(event, repo_root)
        if not hooks:
            return None
        approval = task.get("approval") or {}
        context = {
            "event": event, "task_id": task["task_id"], "label": task.get("label"),
            "repo_root": repo_root, "worktree_path": task.get("worktree_path"),
            "worktree_branch": task.get("worktree_branch"), "base_branch": task.get("base_branch"),
            "base_commit": task.get("base_commit"),
            "changed_files": task.get("changed_files", approval.get("changed_files", [])),
            "approval_id": approval.get("approval_id"), "merge_info": merge_info or {},
        }
        cwd = repo_root if event in _NOTIFICATION_EVENTS else context["worktree_path"]

        def stopped() -> bool:
            return self._stopped.is_set() or cancelled()

        for hook in hooks:
            if stopped():
                break
            started = time.monotonic()
            returncode, output, error = None, "", ""
            try:
                if callable(hook.action):
                    result = hook.action(copy.deepcopy(context))
                    returncode = 1 if result is False else 0
                else:
                    returncode, output, error = self._run_shell(hook.action, context, cwd, stopped)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                output = error
            if stopped():
                error = "hook cancelled"
            if not error and returncode != 0:
                error = f"exit_code_{returncode}"
            data = {
                "hook": event, "name": hook.name, "ok": not error, "returncode": returncode,
                "duration_sec": time.monotonic() - started, "output_tail": output[-_OUTPUT_LIMIT:],
            }
            event_type = "hook_failed" if error else "hook_completed"
            message = f"{event} / {hook.name}" + (f": {error[:400]}" if error else "")
            try:
                _record_hook_event(engine, context["task_id"], event_type, message, data)
            except Exception:
                _LOG.exception("Could not record %s for task %s", event_type, context["task_id"])
            if error and (event == "on_worktree_create" or (event == "on_before_review" and hook.blocking)):
                return f"{hook.name}: {error[:400]}"
        return None

    def _run_shell(
        self, config: dict, context: dict[str, Any], cwd: str, stopped: Callable[[], bool],
    ) -> tuple[int | None, str, str]:
        command = config.get("command")
        if not (
            (isinstance(command, str) and command.strip())
            or (isinstance(command, list) and command and all(isinstance(arg, str) and arg.strip() for arg in command))
        ):
            raise ValueError("command must be a non-empty string or array of non-empty strings")
        timeout = config.get("timeout_sec", 30)
        if type(timeout) is not int or not 1 <= timeout <= 300:
            raise ValueError("timeout_sec must be an integer between 1 and 300")
        env = {
            "HOOK_EVENT": context["event"], "TASK_ID": context["task_id"], "TASK_LABEL": context["label"],
            "REPO_ROOT": context["repo_root"], "WORKTREE_PATH": context["worktree_path"],
            "WORKTREE_BRANCH": context["worktree_branch"], "BASE_BRANCH": context["base_branch"],
            "APPROVAL_ID": context["approval_id"], "MERGE_COMMIT": context["merge_info"].get("merge_commit"),
            "CHANGED_FILES_COUNT": len(context["changed_files"]),
        }
        env = {**os.environ, **{f"AJIA_{key}": "" if value is None else str(value) for key, value in env.items()}}
        task_id = context["task_id"]
        error = ""
        with tempfile.TemporaryFile() as output:
            with self._lock:
                if stopped():
                    return None, "", "hook cancelled"
                proc = start_isolated_process(
                    command, cwd=cwd, env=env, shell=isinstance(command, str), stdin=subprocess.PIPE,
                    stdout=output, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                )
                self._processes[task_id].add(proc)
            try:
                proc.communicate(json.dumps(context, ensure_ascii=False), timeout=timeout)
            except subprocess.TimeoutExpired:
                error = f"hook_timeout_after_{timeout}s"
            finally:
                with self._lock:
                    terminate_process_group(proc)
                    self._processes[task_id].remove(proc)
                    if not self._processes[task_id]:
                        del self._processes[task_id]
                proc.wait()
            end = output.seek(0, os.SEEK_END)
            output.seek(max(0, end - _OUTPUT_LIMIT))
            return proc.returncode, output.read().decode("utf-8", "replace"), error

    def cancel(self, task_id: str) -> None:
        with self._lock:
            for proc in self._processes.get(task_id, ()):
                terminate_process_group(proc)

    def shutdown(self) -> None:
        with self._lock:
            self._stopped.set()
            for procs in self._processes.values():
                for proc in procs:
                    terminate_process_group(proc)
            if self._notifications is not None:
                self._notifications.shutdown(wait=False, cancel_futures=True)
