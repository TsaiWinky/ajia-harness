"""策略及自动闭环测试，全程使用子进程和内存 HTTP 处理器，不绑定端口。"""
import errno
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ajia_harness import paths
from ajia_harness.cli_orchestrator import CliTaskDispatcher, WorktreeManager, resolve_cli_spec
from ajia_harness.cli_spec import load_roles
from ajia_harness.daemon import DaemonTaskEngine
from ajia_harness.platform_support import start_isolated_process, terminate_process_group
from ajia_harness.task_engine import TaskEngine
from ajia_harness.review_policy import (DEFAULT_REVIEW_POLICY, STALE_HOST_VERIFICATION_REASON,
                           build_reviewer_prompt, evaluate_review_policy,
                           load_review_policy, load_trusted_prechecks, load_trusted_verify_commands,
                           parse_reviewer_verdict, resolve_verify_commands,
                           run_host_verifications)


def verdict(**kwargs):
    return dict(verdict="approve", risk_level="low", tests_passed=True, summary="通过",
                rework_instruction="", escalation_reason="") | kwargs


def test_resolve_verify_commands(tmp_path):
    repo = tmp_path / "repo"
    root = repo / ".." / "repo"
    defaults = {str(repo.resolve()): ["default"]}
    policy = {"repo_verify_commands": defaults, "verify_commands": ["explicit"]}
    resolved = resolve_verify_commands(policy, root)
    assert resolved == ["explicit"] and resolved is not policy["verify_commands"]
    policy["verify_commands"] = []
    assert resolve_verify_commands(policy, root) == []
    policy["verify_commands"] = None
    resolved = resolve_verify_commands(policy, root)
    assert resolved == ["default"] and resolved is not defaults[str(repo.resolve())]
    assert resolve_verify_commands({"repo_verify_commands": {str(root): ["raw"]}}, root) == ["raw"]
    assert resolve_verify_commands({}, root) == []
    assert resolve_verify_commands({"repo_verify_commands": None}, root) == []


def test_run_host_verifications_pass(tmp_path):
    commands = [[sys.executable, "-c", "from pathlib import Path; print(Path.cwd()); print('ok')"],
                shlex.join([sys.executable, "-c", "print('shell ok')"])]
    result = run_host_verifications(commands, tmp_path)
    assert result["cwd"] == str(tmp_path)
    assert result["all_passed"] and result["total"] == result["passed_count"] == 2
    assert result["failed_count"] == 0
    assert str(tmp_path) in result["results"][0]["output_tail"]
    for command, entry in zip(commands, result["results"]):
        assert entry["command"] == command and entry["returncode"] == 0
        assert entry["passed"] and not entry["timed_out"] and entry["duration_sec"] >= 0


def test_run_host_verifications_failures(tmp_path):
    result = run_host_verifications([
        [sys.executable, "-c", "import sys; print('x'*5000, flush=True); print('error', file=sys.stderr); sys.exit(3)"],
        [str(tmp_path / "missing-executable")],
        [sys.executable, "-c", "print('continued')"],
    ], tmp_path)
    assert not result["all_passed"] and result["failed_count"] == 2 and result["passed_count"] == 1
    failed, missing, passed = result["results"]
    assert failed["returncode"] == 3 and not failed["passed"] and not failed["timed_out"]
    assert len(failed["output_tail"]) == 4000 and "error" in failed["output_tail"]
    assert missing["returncode"] is None and not missing["passed"] and missing["output_tail"]
    assert passed["passed"]


def test_run_host_verifications_timeout(tmp_path):
    result = run_host_verifications([
        [sys.executable, "-c", "import time; print('before timeout', flush=True); time.sleep(10)"],
    ], tmp_path, timeout_sec=1)
    entry = result["results"][0]
    assert not result["all_passed"] and result["failed_count"] == 1
    assert entry["timed_out"] and not entry["passed"] and entry["returncode"] is None
    assert "before timeout" in entry["output_tail"]


def test_run_host_verifications_empty(tmp_path):
    assert run_host_verifications([], tmp_path) is None


def shell_child_command(pid_file):
    script = ("import os, signal, time; from pathlib import Path; "
              "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
              f"Path({str(pid_file)!r}).write_text(str(os.getpid())); "
              "print('child ready', flush=True); time.sleep(30)")
    # Keep a distinct shell leader, so killing just the shell cannot pass this test.
    return shlex.join([sys.executable, "-c", script]) + " & wait"


def assert_process_stopped(pid):
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            return
        if state == "Z":  # Dead orphan awaiting init's reap.
            return
        time.sleep(.01)
    pytest.fail(f"子进程 {pid} 仍在运行")


@pytest.mark.skipif(sys.platform != "linux", reason="Restored process-group signalling uses Linux procfs")
@pytest.mark.parametrize("ownership", ["recorded", "legacy_pid_only", "leader_exited"])
def test_cancel_restored_process_group(tmp_path, ownership):
    path = tmp_path / "state.json"
    engine = TaskEngine("test", path)
    original = CliTaskDispatcher(engine)
    args = {"prompt": "run", "repo_root": str(tmp_path)}
    ticket = engine.issue_binding_ticket("host", "conversation", "start_cli_task", args)
    task, _ = engine.start_bound_cli_task(ticket, "host", "conversation", args, lambda value: value)
    tid = task["task_id"]
    assert engine.mark_cli_running(tid)[0]
    engine.record_cli_event(tid, "thread_started", "existing thread", thread_id="thread")
    child_file = tmp_path / "child.pid"
    command = shell_child_command(child_file)
    proc = start_isolated_process(command, shell=True, cwd=tmp_path, stdout=subprocess.DEVNULL)
    restored = None
    try:
        if ownership == "recorded":
            fd = os.open(f"/proc/{proc.pid}", os.O_RDONLY | os.O_DIRECTORY)
            try:
                signal.pidfd_send_signal(fd, 0, None, 1 << 2)
            except OSError as exc:
                if exc.errno in {errno.EINVAL, errno.ENOSYS}:
                    pytest.skip("Kernel lacks signalling through a process-group descriptor")
                raise
            finally:
                os.close(fd)
        if ownership == "legacy_pid_only":
            engine.set_cli_pid(tid, proc.pid)
        else:
            original._register_verification(tid, proc)
        original._forget_process(tid, proc)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (not child_file.exists() or not child_file.stat().st_size):
            time.sleep(.01)
        child_pid = int(child_file.read_text())

        if ownership == "leader_exited":
            proc.kill()
            proc.wait(timeout=2)
            assert Path(f"/proc/{child_pid}").exists()

        published = []
        child_stat = Path(f"/proc/{child_pid}/stat")

        def observe(_task_id, event):
            if event["event_type"] == "cancelled":
                child_state = None
                with suppress(FileNotFoundError, ProcessLookupError):
                    child_state = child_stat.read_bytes().rsplit(b")", 1)[1].split()[0]
                published.append((proc.poll(), child_state))

        reloaded = DaemonTaskEngine("test", path, on_event=observe)
        assert reloaded.recover_orphaned_cli_tasks() == []
        restored = CliTaskDispatcher(reloaded)
        assert tid not in restored._procs

        ok, result = restored.cancel_and_cleanup(tid)
        notices = json.loads(path.read_text())["outbox"]
        if ownership == "recorded":
            assert ok, result
            assert result["status"] == "cancelled" and result["pid"] is None
            assert [entry["outcome"] for entry in result["rounds"]] == ["cancelled"]
            [(parent_returncode, child_state)] = published
            assert parent_returncode is not None and child_state in {None, b"Z", b"X"}
            assert [notice["event_kind"] for notice in notices.values()] == ["cancelled"]
            assert restored.resume_cli_task(tid)[0]
        else:
            assert not ok and "confirm ownership" in result
            assert reloaded.get_task(tid)["status"] == "running"
            assert not published and not notices
            assert not restored.resume_cli_task(tid)[0]
            assert child_stat.read_bytes().rsplit(b")", 1)[1].split()[0] != b"Z"
            # A later timeout/failure must not unblock a resume into an occupied worktree.
            assert reloaded.fail_task(tid, "test timeout")[0]
            assert not restored.resume_cli_task(tid)[0]
    finally:
        terminate_process_group(proc)
        proc.wait(timeout=2)
        original.shutdown(wait=True)
        if restored is not None:
            restored.shutdown(wait=True)


def test_shell_timeout_kills_descendants(tmp_path):
    pid_file = tmp_path / "child.pid"
    try:
        result = run_host_verifications([shell_child_command(pid_file)], tmp_path, timeout_sec=1)
        assert result["results"][0]["timed_out"]
        assert "child ready" in result["results"][0]["output_tail"]
        assert_process_stopped(int(pid_file.read_text()))
    finally:
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def _git_output(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def running_review_task(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_output(repo, "init")
    (repo / "base.txt").write_text("base\n")
    _git_output(repo, "add", ".")
    _git_output(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({
        "roles": {"reviewer": {"agent": "codex"}},
        "review_policy": {"repo_verify_commands": {str(repo): [[sys.executable, "-c", "assert True"]]}},
    }))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    engine = TaskEngine("test")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees")
    task = engine.start_cli_task("实现需求", str(repo), sandbox="workspace-write", auto_review=True)
    tid = task["task_id"]
    wt, branch, base_branch, base_commit = WorktreeManager.create(repo, tid, dispatcher.worktree_root)
    engine.mark_cli_running(tid, worktree_path=str(wt), worktree_branch=branch,
                            base_branch=base_branch, base_commit=base_commit)
    (wt / "result.txt").write_text("result\n")
    try:
        yield engine, dispatcher, tid, repo, wt
    finally:
        dispatcher.shutdown()
        WorktreeManager.cleanup(repo, wt, branch)


@pytest.mark.parametrize("action", ["cancel", "shutdown"])
def test_dispatcher_stops_host_process_group(running_review_task, tmp_path, monkeypatch, action):
    engine, dispatcher, tid, repo, wt = running_review_task
    pid_file, marker = tmp_path / "child.pid", tmp_path / "should-not-run"
    # Set policy through the same resolver used by production tasks.
    from ajia_harness import cli_orchestrator
    monkeypatch.setattr(cli_orchestrator, "resolve_verify_commands", lambda *args: [
        shell_child_command(pid_file),
        [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
    ])
    reviewer = Mock(side_effect=AssertionError("取消后不得启动 reviewer"))
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", reviewer)
    errors = []
    def run():
        try:
            dispatcher._run_reviewer_and_gate(tid, WorktreeManager.inspect_changes(wt), "merge")
        except Exception as exc:
            errors.append(exc)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        deadline = time.monotonic() + 3
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert pid_file.exists()
        assert tid in dispatcher._procs and engine.get_task(tid)["pid"] is not None
        if action == "cancel":
            assert dispatcher.cancel_and_cleanup(tid)[0]
        else:
            dispatcher.shutdown()
        worker.join(timeout=3)
        assert not worker.is_alive() and not errors
        assert_process_stopped(int(pid_file.read_text()))
        assert not marker.exists() and not reviewer.called and tid not in dispatcher._procs
        assert not (repo / "result.txt").exists()
        if action == "cancel":
            cancelled = engine.get_task(tid)
            assert cancelled["status"] == "cancelled"
            entry, = cancelled["rounds"]
            assert entry["outcome"] == "cancelled"
            assert entry["changed_files"] == ["result.txt"]
            assert entry["host_verification"] is None
    finally:
        dispatcher.shutdown()
        worker.join(timeout=3)


def test_cancel_then_resume_starts_fresh_execution(tmp_path, monkeypatch):
    cli = tmp_path / "cli.py"
    cli.write_text(f"#!{sys.executable}\n" + '''
import json, sys, time
print(json.dumps({'thread_id': 'resume-thread'}), flush=True)
if 'resume' not in sys.argv:
    time.sleep(30)
print(json.dumps({'type': 'result', 'result': 'resumed successfully'}), flush=True)
''')
    cli.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(cli))
    engine = TaskEngine("test")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees")
    task = engine.start_cli_task("只读检查", str(tmp_path), sandbox="read-only")
    tid = task["task_id"]
    try:
        assert dispatcher.poll_and_dispatch() == 1
        deadline = time.monotonic() + 3
        while not engine.get_task(tid)["thread_id"] and time.monotonic() < deadline:
            time.sleep(.01)
        assert engine.get_task(tid)["thread_id"] == "resume-thread"
        old_round = dispatcher._cancel_events[tid]
        assert dispatcher.cancel_and_cleanup(tid)[0]
        deadline = time.monotonic() + 3
        while tid in dispatcher._active and time.monotonic() < deadline:
            time.sleep(.01)
        assert tid not in dispatcher._active and old_round.is_set()
        cancelled = engine.get_task(tid)
        assert cancelled["status"] == "cancelled"
        assert [entry["outcome"] for entry in cancelled["rounds"]] == ["cancelled"]
        assert engine.resume_cli_task(tid, "继续只读检查")[0]
        assert dispatcher.poll_and_dispatch() == 1
        new_round = dispatcher._cancel_events[tid]
        assert new_round is not old_round and not new_round.is_set()
        deadline = time.monotonic() + 3
        while engine.get_task(tid)["status"] not in {"failed", "completed"} and time.monotonic() < deadline:
            time.sleep(.01)
        resumed = engine.get_task(tid)
        assert resumed["status"] == "completed", resumed.get("error")
        assert resumed["final_message"] == "resumed successfully"
        assert resumed["error"] is None
        previous, current = resumed["rounds"]
        assert previous == cancelled["rounds"][0]
        assert previous["coder_summary"] is None
        assert (current["round"], current["outcome"]) == (2, "completed")
        assert current["steering_instruction"] == "继续只读检查"
        assert current["coder_summary"] == "resumed successfully"
    finally:
        dispatcher.shutdown()


@pytest.mark.parametrize("cancel_source", ["dispatcher", "engine"])
def test_immediate_resume_rejects_old_worker_writes(tmp_path, monkeypatch, cancel_source):
    cli = tmp_path / "cli.py"
    cli.write_text(f"#!{sys.executable}\n" + '''
import json, sys
assert 'resume' in sys.argv
print(json.dumps({'type': 'result', 'result': 'new round completed'}), flush=True)
''')
    cli.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(cli))
    engine = TaskEngine("test")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees", max_workers=1)
    task = engine.start_cli_task("只读检查", str(tmp_path), sandbox="read-only")
    tid = task["task_id"]
    # Make resume legal even though the old worker has not started its subprocess yet.
    engine.record_cli_event(tid, "test_thread", "existing thread", thread_id="resume-thread")
    before_mark, allow_mark, rejected, allow_exit = (threading.Event() for _ in range(4))
    original_update = dispatcher._update_execution
    attempts = []
    def update(task_id, method, *args, **kwargs):
        if method == "mark_cli_running" and not before_mark.is_set():
            before_mark.set()
            assert allow_mark.wait(3)
            result = original_update(task_id, method, *args, **kwargs)
            attempts.append(result)
            rejected.set()
            assert allow_exit.wait(3)
            return result
        return original_update(task_id, method, *args, **kwargs)
    monkeypatch.setattr(dispatcher, "_update_execution", update)
    try:
        assert dispatcher.poll_and_dispatch() == 1
        assert before_mark.wait(3)
        if cancel_source == "dispatcher":
            assert dispatcher.cancel_and_cleanup(tid)[0]
        else:
            assert engine.cancel_task(tid)[0]
        assert engine.resume_cli_task(tid, "立即恢复")[0]
        resumed = engine.get_task(tid)
        assert resumed["status"] == "queued" and resumed["rework_count"] == 1
        assert tid in dispatcher._active  # Deliberately do NOT wait for the old worker.
        assert dispatcher.poll_and_dispatch() == 0
        # Late metadata/failure/result writes must also leave the new round untouched.
        for method, args in [
            ("set_cli_pid", (12345,)),
            ("record_cli_event", ("stale", "old result")),
            ("fail_cli_task", ("old failure",)),
            ("complete_cli_task", ("old completion",)),
        ]:
            assert original_update(tid, method, *args)[0] is False
        assert engine.get_task(tid) == resumed
        allow_mark.set()
        assert rejected.wait(3)
        assert attempts[0][0] is False
        assert engine.get_task(tid) == resumed  # Old mark_cli_running cannot revive this round.
        allow_exit.set()
        deadline = time.monotonic() + 3
        while engine.get_task(tid)["status"] not in {"completed", "failed"} and time.monotonic() < deadline:
            time.sleep(.01)
        completed = engine.get_task(tid)
        assert completed["status"] == "completed", completed.get("error")
        assert completed["final_message"] == "new round completed"
        assert sum(e["event_type"] == "started" for e in completed["events"]) == 1
    finally:
        allow_mark.set()
        allow_exit.set()
        dispatcher.shutdown()


@pytest.mark.parametrize("action", ["shutdown", "cancel"])
def test_stop_after_policy_check_prevents_merge(running_review_task, monkeypatch, action):
    engine, dispatcher, tid, repo, wt = running_review_task
    from ajia_harness import cli_orchestrator
    evaluated, proceed = threading.Event(), threading.Event()
    original = cli_orchestrator.evaluate_review_policy
    def evaluate(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result["decision"] == "auto_approved"
        evaluated.set()
        assert proceed.wait(3)
        return result
    monkeypatch.setattr(cli_orchestrator, "evaluate_review_policy", evaluate)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock(return_value=json.dumps(verdict())))
    merge = Mock(side_effect=AssertionError("停止生效后不得合入"))
    monkeypatch.setattr(WorktreeManager, "merge_and_cleanup", merge)
    errors = []
    before = WorktreeManager.inspect_changes(wt)
    def run():
        try:
            dispatcher._run_reviewer_and_gate(tid, before, "merge")
        except Exception as exc:
            errors.append(exc)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert evaluated.wait(3)
        if action == "shutdown":
            dispatcher.shutdown()
        else:
            assert dispatcher.cancel_and_cleanup(tid)[0]
        proceed.set()
        worker.join(3)
        assert not worker.is_alive() and not errors and not merge.called
        task = engine.get_task(tid)
        assert task["status"] == ("running" if action == "shutdown" else "cancelled")
        assert not any(e["event_type"] in {"completed", "ai_auto_approved"} for e in task["events"])
        assert not (repo / "result.txt").exists()
    finally:
        proceed.set()
        worker.join(3)


@pytest.mark.parametrize("action", ["shutdown", "cancel"])
def test_merge_and_finalize_are_serialized_with_stop(running_review_task, monkeypatch, action):
    engine, dispatcher, tid, repo, wt = running_review_task
    merging, finish_merge, stop_requested = threading.Event(), threading.Event(), threading.Event()
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock(return_value=json.dumps(verdict())))
    def merge(*args, **kwargs):
        merging.set()
        assert finish_merge.wait(3)
        assert not dispatcher._verification_cancelled(tid)
        return True, {"merge_commit": "test"}
    monkeypatch.setattr(WorktreeManager, "merge_and_cleanup", merge)
    before = WorktreeManager.inspect_changes(wt)
    errors, stop_results = [], []
    def run():
        try:
            dispatcher._run_reviewer_and_gate(tid, before, "merge")
        except Exception as exc:
            errors.append(exc)
    def stop():
        stop_requested.set()
        if action == "shutdown":
            dispatcher.shutdown()
        else:
            stop_results.append(dispatcher.cancel_and_cleanup(tid))
    worker, stopper = threading.Thread(target=run), threading.Thread(target=stop)
    worker.start()
    try:
        assert merging.wait(3)
        # The gate owns the lifecycle lock until both merge and completion finish.
        acquired = dispatcher._lifecycle_lock.acquire(blocking=False)
        if acquired:
            dispatcher._lifecycle_lock.release()
        assert not acquired
        stopper.start()
        assert stop_requested.wait(3)
        assert not dispatcher._stopping.is_set()
        finish_merge.set()
        worker.join(3)
        stopper.join(3)
        assert not worker.is_alive() and not stopper.is_alive() and not errors
        assert engine.get_task(tid)["status"] == "completed"
        if action == "shutdown":
            assert dispatcher._stopping.is_set()
        else:
            assert not stop_results[0][0]  # Completion won; a terminal task cannot be cancelled.
    finally:
        finish_merge.set()
        worker.join(3)
        if stopper.ident is not None:
            stopper.join(3)


def test_verification_added_protected_file_is_reviewed(running_review_task, monkeypatch):
    engine, dispatcher, tid, repo, wt = running_review_task
    from ajia_harness import cli_orchestrator
    monkeypatch.setattr(cli_orchestrator, "resolve_verify_commands", lambda *args: [
        [sys.executable, "-c", "from pathlib import Path; Path('agents.json').write_text('{}')"]])
    before = WorktreeManager.inspect_changes(wt)
    assert "agents.json" not in before["changed_files"]
    reviewer = Mock(side_effect=AssertionError("验证新增受保护文件后应直接升级"))
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", reviewer)
    dispatcher._run_reviewer_and_gate(tid, before, "merge")
    task = engine.get_task(tid)
    assert task["ai_review"]["decision"] == "escalated"
    assert "agents.json" in task["ai_review"]["escalation_reason"]
    assert task["ai_review"]["host_verification"]["all_passed"]
    assert "agents.json" in task["approval"]["changed_files"]
    assert not reviewer.called
    assert not (repo / "agents.json").exists() and wt.exists()


@pytest.mark.parametrize("mutation", ["new_file", "binary", "tail", "mode", "deleted"])
def test_review_snapshot_blocks_late_changes(running_review_task, monkeypatch, mutation):
    engine, dispatcher, tid, repo, wt = running_review_task
    (wt / "binary.dat").write_bytes(b"\x00old")
    (wt / "long.txt").write_text("long line\n" * 1000)
    before = WorktreeManager.inspect_changes(wt)
    def reviewer(*args, **kwargs):
        if mutation == "new_file":
            (wt / "agents.json").write_text("{}")
        elif mutation == "binary":
            (wt / "binary.dat").write_bytes(b"\x00new")
        elif mutation == "tail":
            with (wt / "long.txt").open("a") as stream:
                stream.write("unreviewed\n")
        elif mutation == "mode":
            (wt / "result.txt").chmod(0o755)
        else:
            (wt / "base.txt").unlink()
        return json.dumps(verdict())
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", reviewer)
    # Allow the long fixture so the snapshot gate, rather than the size gate, blocks it.
    from ajia_harness import cli_orchestrator
    original = cli_orchestrator.load_review_policy
    monkeypatch.setattr(cli_orchestrator, "load_review_policy",
                        lambda **kwargs: original(**kwargs) | {"max_diff_lines": 2000})
    dispatcher._run_reviewer_and_gate(tid, before, "merge")
    task = engine.get_task(tid)
    assert task["status"] == "waiting_for_approval"
    assert task["ai_review"]["decision"] == "escalated"
    assert "快照不一致" in task["ai_review"]["escalation_reason"]
    assert wt.exists() and not (repo / "result.txt").exists()


@pytest.mark.parametrize("phase", ["stage", "commit"])
def test_merge_rechecks_staged_and_committed_tree(running_review_task, monkeypatch, phase):
    engine, _, tid, repo, wt = running_review_task
    target = repo.parent / "target"
    _git_output(repo, "worktree", "add", "--detach", str(target))
    snapshot = WorktreeManager.review_snapshot(wt)
    if phase == "stage":
        original_git = WorktreeManager._git

        def git(cwd, *args, **kwargs):
            result = original_git(cwd, *args, **kwargs)
            if cwd == target and "--squash" in args and result.returncode == 0:
                (target / "unreviewed.txt").write_text("unreviewed\n")
                _git_output(target, "add", "unreviewed.txt")
            return result

        monkeypatch.setattr(WorktreeManager, "_git", staticmethod(git))
    else:
        _install_hook(repo, "pre-commit", "echo unreviewed > unreviewed.txt\ngit add unreviewed.txt\n")

    task = engine.get_task(tid)
    merged, reason = WorktreeManager.merge_and_cleanup(
        target, wt, task["worktree_branch"], tid, "test", expected_snapshot=snapshot)
    prefix = "工作区" if phase == "stage" else "提交内容"
    assert not merged and reason == f"{prefix}与已审查快照不一致，请重新验证和审查"
    _assert_clean_target(target, task["base_commit"])
    assert WorktreeManager.review_snapshot(wt) == snapshot


def _install_hook(repo, name, script):
    hooks = repo / ".git" / "hooks"
    _git_output(repo, "config", "core.hooksPath", str(hooks))
    hook = hooks / name
    hook.write_text("#!/bin/sh\nset -eu\n" + script)
    hook.chmod(0o755)
    return hook


def _assert_clean_target(repo, head):
    assert _git_output(repo, "rev-parse", "HEAD") == head
    assert _git_output(repo, "write-tree") == _git_output(repo, "rev-parse", "HEAD^{tree}")
    assert not _git_output(repo, "status", "--porcelain")
    for name in ("SQUASH_MSG", "MERGE_MSG", "MERGE_HEAD"):
        path = _git_output(repo, "rev-parse", "--path-format=absolute", "--git-path", name)
        assert not Path(path).exists()


def _open_merge_approval(engine, tid, wt):
    task = engine.get_task(tid)
    changes = WorktreeManager.inspect_changes(wt, base_commit=task["base_commit"])
    ok, waiting = engine.set_cli_waiting_approval(
        tid, "merge", changes["changed_files"], changes["diff_stat"], changes["diff_preview"], snapshot=changes["snapshot"])
    assert ok
    return waiting["approval"]["approval_id"]


@pytest.mark.parametrize("worktree_config", [False, True])
def test_squash_runs_changelog_commit_msg_hook_once(running_review_task, tmp_path, worktree_config):
    engine, dispatcher, tid, repo, wt = running_review_task
    task = engine.get_task(tid)
    (wt / "CHANGELOG.md").write_text(f"# {task['label']}\n")
    hook_log = tmp_path / "commit-msg.log"
    hook = _install_hook(repo, "commit-msg", f"""printf '%s\\n' "$PWD" >> {shlex.quote(str(hook_log))}
subject=$(head -n 1 "$1")
heading=$(sed -n '1s/^# //p' CHANGELOG.md)
[ "$heading" = "$subject" ] || {{ echo 'CHANGELOG title mismatch' >&2; exit 1; }}
""")
    if worktree_config:
        _git_output(repo, "config", "extensions.worktreeConfig", "true")
        configured_hooks = repo / ".local-hooks"
        configured_hooks.mkdir()
        hook.rename(configured_hooks / hook.name)
        _git_output(repo, "config", "--worktree", "core.hooksPath", ".local-hooks")
    aid = _open_merge_approval(engine, tid, wt)
    ok, completed = dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)

    assert ok and completed["status"] == "completed"
    assert _git_output(repo, "log", "-1", "--format=%s") == task["label"]
    assert _git_output(repo, "rev-list", "--parents", "-1", "HEAD").split()[1:] == [task["base_commit"]]
    assert hook_log.read_text().splitlines() == [str(repo)]
    assert not wt.exists() and not _git_output(repo, "branch", "--list", task["worktree_branch"])


@pytest.mark.parametrize("recovery", ["rework", "retry"])
def test_squash_hook_rejection_can_be_recovered(running_review_task, recovery):
    engine, dispatcher, tid, repo, wt = running_review_task
    task = engine.get_task(tid)
    (wt / "base.txt").write_text("staged edit\n")
    _git_output(wt, "add", "base.txt")
    (wt / "base.txt").write_text("latest edit\n")
    wt_index = _git_output(wt, "ls-files", "--stage")
    wt_status = _git_output(wt, "status", "--porcelain")
    aid = _open_merge_approval(engine, tid, wt)
    approval = engine.get_task(tid)["approval"]
    hook = _install_hook(repo, "commit-msg", "echo 'hook rejected the subject' >&2\nexit 1\n")

    ok, error = dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)
    assert not ok and "hook rejected the subject" in error
    _assert_clean_target(repo, task["base_commit"])
    assert _git_output(wt, "rev-parse", "HEAD") == task["base_commit"]
    assert _git_output(wt, "ls-files", "--stage") == wt_index
    assert _git_output(wt, "status", "--porcelain") == wt_status
    assert (wt / "base.txt").read_text() == "latest edit\n" and (wt / "result.txt").read_text() == "result\n"
    waiting = engine.get_task(tid)
    assert waiting["status"] == "waiting_for_approval"
    assert waiting["approval"] == approval and approval["status"] == "pending"
    event = waiting["events"][-1]
    assert event["event_type"] == "merge_failed" and event["data"] == {"error": error}

    if recovery == "rework":
        ok, reworked = engine.rework_cli_task(tid, "调整提交主题", approval_id=aid)
        assert ok and reworked["status"] == "queued" and reworked["worktree_path"] == str(wt)
    else:
        hook.unlink()
        ok, completed = dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)
        assert ok and completed["status"] == "completed" and not wt.exists()
        assert (repo / "base.txt").read_text() == "latest edit\n" and (repo / "result.txt").read_text() == "result\n"


@pytest.mark.parametrize("dirty_case", ["unstaged", "staged", "untracked", "ignored"])
def test_squash_refuses_dirty_target_without_touching_it(running_review_task, dirty_case):
    engine, dispatcher, tid, repo, wt = running_review_task
    aid = _open_merge_approval(engine, tid, wt)
    filename = "result.txt" if dirty_case in {"untracked", "ignored"} else "base.txt"
    (repo / filename).write_text("target's own edit\n")
    if dirty_case == "staged":
        _git_output(repo, "add", filename)
    if dirty_case == "ignored":
        (repo / ".gitignore").write_text(f"{filename}\n")
    status = _git_output(repo, "status", "--porcelain")
    index = _git_output(repo, "ls-files", "--stage")

    ok, error = dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)
    expected_error = {
        "unstaged": "未提交改动",
        "staged": "未提交改动",
        "untracked": "冲突的未跟踪文件",
        "ignored": "Merge failed",
    }
    assert not ok and expected_error[dirty_case] in error
    if dirty_case == "ignored":
        assert not (repo / ".git" / "SQUASH_MSG").exists()
        assert (repo / ".gitignore").read_text() == f"{filename}\n"
    assert (repo / filename).read_text() == "target's own edit\n"
    assert _git_output(repo, "status", "--porcelain") == status
    assert _git_output(repo, "ls-files", "--stage") == index
    task = engine.get_task(tid)
    assert _git_output(repo, "rev-parse", "HEAD") == task["base_commit"]
    assert task["status"] == "waiting_for_approval" and task["pending_merge"] is None and wt.exists()


@pytest.mark.parametrize("overlap", [False, True])
def test_squash_checks_target_changes_since_review_base(running_review_task, monkeypatch, overlap):
    engine, dispatcher, tid, repo, wt = running_review_task
    Path(os.environ["CLI_ROLES_FILE"]).write_text("{}")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    _git_output(repo, "config", "merge.ff", "only")
    (wt / "base.txt").write_text("task prepends\nbase\n")
    aid = _open_merge_approval(engine, tid, wt)
    target_file = "base.txt" if overlap else "target.txt"
    (repo / target_file).write_text("base\ntarget appends\n" if overlap else "target only\n")
    _git_output(repo, "add", target_file)
    _git_output(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "target change")
    target_head = _git_output(repo, "rev-parse", "HEAD")

    ok, result = dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)
    if overlap:
        assert not ok and "目标分支已前进且修改了相同文件" in result
        _assert_clean_target(repo, target_head)
        assert (repo / "base.txt").read_text() == "base\ntarget appends\n"
        waiting = engine.get_task(tid)
        assert waiting["status"] == "waiting_for_approval" and waiting["approval"]["status"] == "pending"
        assert wt.exists()
    else:
        assert ok and result["status"] == "completed" and not wt.exists()
        assert _git_output(repo, "rev-list", "--parents", "-1", "HEAD").split()[1:] == [target_head]
        assert (repo / "target.txt").read_text() == "target only\n"
        assert (repo / "base.txt").read_text() == "task prepends\nbase\n"
        assert (repo / "result.txt").read_text() == "result\n"


_COMBINATION_CHECK = """from pathlib import Path
def read(name):
    path = Path(name)
    return int(path.read_text()) if path.exists() else 0

raise SystemExit(0 if read("result.txt") + read("b.txt") <= 1 else 1)
"""


def _configure_combined_checks(repo, wt, monkeypatch, *, command=None, prechecks=None):
    from ajia_harness import cli_orchestrator

    config = Path(os.environ["CLI_ROLES_FILE"])
    roles = json.loads(config.read_text())
    roles["review_policy"]["repo_verify_commands"][str(repo)] = [command] if command else []
    if prechecks:
        roles["repo_prechecks"] = {str(repo): prechecks}
    config.write_text(json.dumps(roles))
    (wt / "result.txt").write_text("1\n")
    return cli_orchestrator


def _advance_combined_target(repo, value):
    (repo / "b.txt").write_text(f"{value}\n")
    _git_output(repo, "add", "b.txt")
    _git_output(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "target change")
    return _git_output(repo, "rev-parse", "HEAD")


def _run_combined_approval(engine, dispatcher, tid, wt, monkeypatch, mode):
    if mode == "manual":
        aid = _open_merge_approval(engine, tid, wt)
        return dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock(return_value=json.dumps(verdict())))
    task = engine.get_task(tid)
    changes = WorktreeManager.inspect_changes(wt, base_commit=task["base_commit"])
    dispatcher._run_reviewer_and_gate(tid, changes, "merge")
    return None


def _assert_combined_cleanup(repo, candidates):
    assert candidates
    for candidate in candidates:
        assert not candidate.parent.exists()
        assert str(candidate) not in _git_output(repo, "worktree", "list", "--porcelain")


@pytest.mark.parametrize("mode", ["auto", "manual"])
@pytest.mark.parametrize("passes", [False, True])
def test_verify_combined_tree_before_squash(running_review_task, monkeypatch, mode, passes):
    from ajia_harness.model_view import summarize_tool_result

    engine, dispatcher, tid, repo, wt = running_review_task
    command = [sys.executable, "-c", _COMBINATION_CHECK]
    orchestrator = _configure_combined_checks(repo, wt, monkeypatch, command=command)
    target_head = _advance_combined_target(repo, 0 if passes else 1)
    for checkout in (repo, wt):
        assert subprocess.run(command, cwd=checkout).returncode == 0
    # Repositories can depend on local tooling even though it is absent from Git.
    exclude = repo / ".git" / "info" / "exclude"
    with exclude.open("a") as stream:
        stream.write("/.worktreeinclude\n/.local-tool\n")
    (repo / ".worktreeinclude").write_text("copy:.local-tool\n")
    (repo / ".local-tool").write_text("tool\n")
    candidates = []

    def verify(commands, cwd, **kwargs):
        candidate = Path(cwd)
        if candidate != wt:
            candidates.append(candidate)
            assert not dispatcher._lifecycle_lock._is_owned()
            assert not WorktreeManager._repo_lock(repo)._is_owned()
            assert _git_output(candidate, "rev-parse", "HEAD") == target_head
            assert (candidate / ".local-tool").read_text() == "tool\n"
            assert (candidate / "result.txt").read_text() == "1\n"
            assert (candidate / "b.txt").read_text() == ("0\n" if passes else "1\n")
        return run_host_verifications(commands, cwd, **kwargs)

    monkeypatch.setattr(orchestrator, "run_host_verifications", verify)
    outcome = _run_combined_approval(engine, dispatcher, tid, wt, monkeypatch, mode)
    if mode == "manual":
        assert outcome[0] == passes, outcome
    task = engine.get_task(tid)
    assert task["status"] == ("completed" if passes else "waiting_for_approval"), task.get("merge_error")
    host = task["ai_review"]["host_verification"]
    assert task["rounds"][-1]["host_verification"] == host
    assert host["verified_target_head"] == target_head and host["snapshot_matches"] is True
    assert host["combined_tree_verified"] == passes
    assert host["all_passed"] == passes and host["results"][0]["returncode"] == (0 if passes else 1)
    summary = summarize_tool_result("get_cli_task", {"task": task})["task"]
    assert summary["host_verification"]["verified_tree"] == host["verified_tree"]
    assert summary["combined_verification"]["combined_tree_verified"] == passes
    events = [event["event_type"] for event in task["events"]]
    assert events.count("combined_verify_started") == events.count("combined_verify_completed") == 1
    if passes:
        assert _git_output(repo, "rev-parse", "HEAD^") == target_head
        assert _git_output(repo, "rev-parse", "HEAD^{tree}") == host["verified_tree"]
        info = task["approval"]["merge_info"]
        assert info["verified_target_head"] == target_head and info["combined_tree_verified"] is True
        assert not wt.exists()
    else:
        _assert_clean_target(repo, target_head)
        assert "merge_failed" in events and wt.exists()
        assert task["approval"]["status"] == "pending"
        if mode == "auto":
            assert task["ai_review"]["decision"] == "escalated"
    _assert_combined_cleanup(repo, candidates)


@pytest.mark.parametrize("mode", ["auto", "manual"])
@pytest.mark.parametrize("keep_moving", [False, True])
def test_combined_verification_retries_target_cas(running_review_task, monkeypatch, mode, keep_moving):
    engine, dispatcher, tid, repo, wt = running_review_task
    orchestrator = _configure_combined_checks(repo, wt, monkeypatch, command=[sys.executable, "-c", _COMBINATION_CHECK])
    heads = [_advance_combined_target(repo, -1)]
    checked_heads, candidates = [], []

    def verify(commands, cwd, **kwargs):
        candidate = Path(cwd)
        if candidate != wt:
            candidates.append(candidate)
            checked_heads.append(_git_output(candidate, "rev-parse", "HEAD"))
            assert checked_heads[-1] == heads[-1]
            if len(checked_heads) == 1 or keep_moving:
                on_start = kwargs["on_start"]

                def advance(proc):
                    on_start(proc)
                    heads.append(_advance_combined_target(repo, -1 - len(checked_heads)))

                kwargs["on_start"] = advance
        return run_host_verifications(commands, cwd, **kwargs)

    monkeypatch.setattr(orchestrator, "run_host_verifications", verify)
    outcome = _run_combined_approval(engine, dispatcher, tid, wt, monkeypatch, mode)
    if mode == "manual":
        assert outcome[0] == (not keep_moving), outcome
    task = engine.get_task(tid)
    assert checked_heads == heads[:2]
    moved = [e for e in task["events"] if e["event_type"] == "combined_verify_target_moved"]
    assert len(moved) == (2 if keep_moving else 1)
    assert moved[0]["data"]["actual_target_head"] == heads[1]
    assert task["ai_review"]["host_verification"]["verified_target_head"] == heads[1]
    if keep_moving:
        assert task["status"] == "waiting_for_approval"
        assert "重试上限" in task["merge_error"] and wt.exists()
        _assert_clean_target(repo, heads[-1])
    else:
        assert task["status"] == "completed", task.get("merge_error")
        assert task["approval"]["merge_info"]["verified_target_head"] == heads[-1]
        assert _git_output(repo, "rev-parse", "HEAD^") == heads[-1]
    _assert_combined_cleanup(repo, candidates)


@pytest.mark.parametrize("mode", ["auto", "manual"])
def test_combined_checks_reject_verification_mutation(running_review_task, monkeypatch, mode):
    engine, dispatcher, tid, repo, wt = running_review_task
    command = [sys.executable, "-c",
               "from pathlib import Path; Path('b.txt').write_text('2') if Path('b.txt').exists() else None"]
    _configure_combined_checks(repo, wt, monkeypatch, command=command)
    target_head = _advance_combined_target(repo, 0)
    outcome = _run_combined_approval(engine, dispatcher, tid, wt, monkeypatch, mode)
    if mode == "manual":
        assert outcome[0] is False
    task = engine.get_task(tid)
    assert task["status"] == "waiting_for_approval" and wt.exists()
    _assert_clean_target(repo, target_head)
    host = task["rounds"][-1]["host_verification"]
    assert host["all_passed"] is True and host["snapshot_matches"] is False
    assert host["combined_tree_verified"] is False
    _assert_combined_cleanup(repo, [Path(host["cwd"])])


@pytest.mark.parametrize("authorized", [False, True])
def test_combined_prechecks_without_host_commands(running_review_task, monkeypatch, authorized):
    from ajia_harness.review_policy import review_gate_scope

    engine, dispatcher, tid, repo, wt = running_review_task
    command = [sys.executable, "-c", _COMBINATION_CHECK]
    rule = {"name": "invariant", "match": ["result.txt"], "command": [*command, "{files}"], "on_fail": "escalate"}
    orchestrator = _configure_combined_checks(repo, wt, monkeypatch, prechecks=[rule])
    target_head = _advance_combined_target(repo, 1)
    aid = _open_merge_approval(engine, tid, wt)
    if authorized:
        gate = review_gate_scope("precheck", "invariant", [*command, "result.txt"], ["result.txt"], "escalate")
        engine.record_cli_event(tid, "review_gate_authorized", "Authorized", {"trusted": True, "gates": [gate]})
    candidates = []
    run_prechecks = orchestrator.run_incremental_prechecks

    def check(rules, changed, deleted, candidate, **kwargs):
        assert not dispatcher._lifecycle_lock._is_owned()
        assert not WorktreeManager._repo_lock(repo)._is_owned()
        candidates.append(candidate)
        return run_prechecks(rules, changed, deleted, candidate, **kwargs)

    monkeypatch.setattr(orchestrator, "run_incremental_prechecks", check)
    ok, result = dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)
    assert ok == authorized, result
    prechecks = engine.get_task(tid)["rounds"][-1]["prechecks"]
    assert prechecks["results"][0]["returncode"] == 1
    assert prechecks["verified_target_head"] == target_head and prechecks["combined_tree_verified"] == authorized
    if authorized:
        assert result["approval"]["merge_info"]["combined_tree_verified"] is True
    else:
        _assert_clean_target(repo, target_head)
        assert wt.exists()
    _assert_combined_cleanup(repo, candidates)


def test_merge_cas_rejects_unverified_staged_tree(running_review_task):
    engine, _, tid, repo, wt = running_review_task
    target_head = _advance_combined_target(repo, 1)
    task = engine.get_task(tid)
    changes = WorktreeManager.inspect_changes(wt, task["base_commit"])
    ok, error = WorktreeManager.merge_task(
        task, repo, changes["snapshot"], changes["changed_files"], allowed_paths=None, forbidden_paths=None,
        expected_target_head=target_head, expected_combined_tree=changes["snapshot"][1],
    )
    assert not ok and "暂存树与已验证的组合树不一致" in error
    _assert_clean_target(repo, target_head)
    assert wt.exists()


@pytest.mark.parametrize("when", ["commit_hook", "update_ref"])
def test_external_commit_during_final_squash_is_preserved(running_review_task, tmp_path, monkeypatch, when):
    engine, _, tid, repo, wt = running_review_task
    target_head = _advance_combined_target(repo, 0)
    task = engine.get_task(tid)
    changes = WorktreeManager.inspect_changes(wt, task["base_commit"])
    head, tree, candidate = WorktreeManager.prepare_combined_merge(
        task, repo, changes["snapshot"], changes["changed_files"], allowed_paths=None, forbidden_paths=None,
    )
    WorktreeManager.cleanup_combined_merge(repo, candidate)
    assert head == target_head

    # An independent Git process can advance the ref without taking the
    # dispatcher lock or using the target checkout's staged index.
    external = tmp_path / "external"
    _git_output(repo, "worktree", "add", "--detach", str(external), head)
    (external / "concurrent.txt").write_text("external commit\n")
    _git_output(external, "add", "concurrent.txt")
    _git_output(external, "-c", "user.name=External", "-c", "user.email=external@example.com",
                "commit", "-m", "external change")
    external_head = _git_output(external, "rev-parse", "HEAD")
    target_ref = _git_output(repo, "symbolic-ref", "HEAD")

    if when == "commit_hook":
        _install_hook(repo, "commit-msg", f"""
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
git -C {shlex.quote(str(external))} update-ref {target_ref} {external_head} {head}
exit 1
""")
    else:
        git = WorktreeManager._git

        def publish(cwd, *args, **kwargs):
            if "update-ref" in args and target_ref in args:
                _git_output(external, "update-ref", target_ref, external_head, head)
            return git(cwd, *args, **kwargs)

        monkeypatch.setattr(WorktreeManager, "_git", staticmethod(publish))

    ok, error = WorktreeManager.merge_task(
        task, repo, changes["snapshot"], changes["changed_files"], allowed_paths=None, forbidden_paths=None,
        expected_target_head=head, expected_combined_tree=tree,
    )
    assert not ok
    assert error == {"code": "target_moved", "expected_target_head": head, "actual_target_head": external_head}
    _assert_clean_target(repo, external_head)
    assert (repo / "concurrent.txt").read_text() == "external commit\n"
    assert not (repo / "result.txt").exists() and wt.exists()
    assert "ajia-squash-commit-" not in _git_output(repo, "worktree", "list", "--porcelain")


@pytest.mark.parametrize("failure", ["cancel", "timeout", "exception"])
def test_combined_candidate_cleanup_on_interrupted_manual_verification(running_review_task, monkeypatch, failure):
    engine, dispatcher, tid, repo, wt = running_review_task
    command = [sys.executable, "-c", "import time; time.sleep(30)"]
    orchestrator = _configure_combined_checks(repo, wt, monkeypatch, command=command)
    target_head = _advance_combined_target(repo, 0)
    candidates = []

    def verify(commands, cwd, **kwargs):
        candidates.append(Path(cwd))
        if failure == "exception":
            raise RuntimeError("simulated verification exception")
        if failure == "cancel":
            on_start = kwargs["on_start"]

            def cancel(proc):
                on_start(proc)
                assert dispatcher.cancel_and_cleanup(tid)[0]

            kwargs["on_start"] = cancel
        kwargs["timeout_sec"] = 1
        return run_host_verifications(commands, cwd, **kwargs)

    monkeypatch.setattr(orchestrator, "run_host_verifications", verify)
    ok, error = _run_combined_approval(engine, dispatcher, tid, wt, monkeypatch, "manual")
    assert not ok
    task = engine.get_task(tid)
    assert task["status"] == ("cancelled" if failure == "cancel" else "waiting_for_approval")
    if failure == "timeout":
        assert task["ai_review"]["host_verification"]["results"][0]["timed_out"] is True
    if failure == "exception":
        assert "simulated verification exception" in error
        assert task["ai_review"]["combined_verification"]["combined_tree_verified"] is False
    _assert_clean_target(repo, target_head)
    assert tid not in dispatcher._procs
    _assert_combined_cleanup(repo, candidates)


def test_target_moving_from_original_base_cannot_skip_combined_checks(running_review_task, monkeypatch):
    engine, dispatcher, tid, repo, wt = running_review_task
    _configure_combined_checks(repo, wt, monkeypatch, command=[sys.executable, "-c", _COMBINATION_CHECK])
    merge = WorktreeManager.merge_task
    target_heads = []

    def race(*args, **kwargs):
        assert kwargs["expected_target_head"] == engine.get_task(tid)["base_commit"]
        assert kwargs["expected_combined_tree"] is None
        target_heads.append(_advance_combined_target(repo, 1))
        return merge(*args, **kwargs)

    monkeypatch.setattr(WorktreeManager, "merge_task", race)
    ok, _ = _run_combined_approval(engine, dispatcher, tid, wt, monkeypatch, "manual")
    assert not ok
    task = engine.get_task(tid)
    assert task["status"] == "waiting_for_approval"
    target_head, = target_heads
    _assert_clean_target(repo, target_head)
    host = task["ai_review"]["host_verification"]
    assert host["verified_target_head"] == target_head and host["combined_tree_verified"] is False
    _assert_combined_cleanup(repo, [Path(host["cwd"])])


@pytest.mark.parametrize("target_change", ["branch", "history"])
def test_auto_squash_escalates_if_target_no_longer_matches_base(running_review_task, monkeypatch, target_change):
    engine, dispatcher, tid, repo, wt = running_review_task
    if target_change == "branch":
        _git_output(repo, "checkout", "-b", "other")
        reason = "目标仓已切换分支"
    else:
        _git_output(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--amend", "-m", "rewritten base")
        reason = "目标分支历史已改写"
    head = _git_output(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock(return_value=json.dumps(verdict())))
    dispatcher._run_reviewer_and_gate(tid, WorktreeManager.inspect_changes(wt), "merge")

    task = engine.get_task(tid)
    assert task["status"] == "waiting_for_approval"
    assert task["approval"]["status"] == "pending" and reason in task["approval"]["escalation_reason"]
    _assert_clean_target(repo, head)
    assert wt.exists()


@pytest.mark.parametrize("task", [{}, {"rework_count": 0}, {"rework_count": True},
                                  {"rework_count": "1"}, {"rework_count": 1.0}])
def test_reviewer_prompt_without_rework_guidance(task):
    prompt = build_reviewer_prompt(task, {}, {})
    guidance = prompt[:prompt.index('{\n')]
    assert "rework 仅用于真实阻断级缺陷或回归" in guidance
    assert "低频展示瑕疵、非核心兼容边角、轻微风格建议或需多重罕见异常叠加的理论时序组合均为非阻断项" in guidance
    assert "应判 approve 并在 summary 中简要记录" in guidance
    assert "需求存在歧义或超出策略边界需人工定夺时，判 escalate" in guidance
    assert "当前处于返工复审轮" not in guidance


@pytest.mark.parametrize("count", [1, 2])
def test_reviewer_prompt_rework_convergence(count):
    history = [{"instruction": "修复状态不一致"}]
    prompt = build_reviewer_prompt({"rework_count": count, "steering_messages": history}, {}, {})
    context_start = prompt.index('{\n')
    guidance = prompt[:context_start]
    context = json.JSONDecoder().raw_decode(prompt[context_start:])[0]
    assert context["返工轮次"] == count and context["历史指引"] == history
    assert "当前处于返工复审轮" in guidance
    assert "逐项核验「历史指引」中要求修复的问题是否已闭环，以及是否引入新回归" in guidance
    assert "除非仍存在真实阻断级缺陷或新回归" in guidance
    assert "应收敛放行（approve），并将剩余低风险建议简要记入 summary" in guidance


def test_reviewer_prompt_host_verification():
    host = {"all_passed": True, "results": [{"command": "pytest", "passed": True}]}
    assert "宿主机验证结果" not in build_reviewer_prompt({}, {}, {})
    prompt = build_reviewer_prompt({}, {}, {}, host_verification=host)
    context = json.JSONDecoder().raw_decode(prompt[prompt.index('{\n'):])[0]
    assert context["宿主机验证结果"] == host
    assert all(word in prompt for word in ("纯只读", "tmp_path", "绑定端口"))
    assert '"test_audit_passed":true|false|null' in prompt
    assert '"tests_passed":' not in prompt
    assert "测试是否真实、未被弱化或篡改，并覆盖核心变更" in prompt
    assert "测试真实性审查有否决权，不能替代宿主机独立执行验证" in prompt


@pytest.mark.parametrize("count,decision", [(0, "auto_rework"), (2, "escalated")])
def test_host_failure_blocks_reviewer_approval(count, decision):
    host = {"all_passed": False}
    result = evaluate_review_policy(verdict(), {}, count, {}, host_verification=host)
    assert result["host_verification"] == host and result["decision"] == decision
    assert "宿主机验证未通过" in (result.get("rework_instruction", "") + result["escalation_reason"])
    assert evaluate_review_policy(verdict(), {}, count, {"require_tests_passed": False},
                                  host_verification=host)["decision"] == decision


@pytest.mark.parametrize("require_tests_passed", [True, False])
def test_independent_host_evidence_and_audit_veto(require_tests_passed):
    policy = {"require_tests_passed": require_tests_passed}
    host = {"all_passed": True}
    audit = verdict(test_audit_passed=True, host_verification=host)
    result = evaluate_review_policy(audit, {}, 0, policy)
    assert result["decision"] == ("escalated" if require_tests_passed else "auto_approved")
    assert "host_verification" not in result and result["test_audit_passed"] is True
    if require_tests_passed:
        assert "缺少宿主机独立验证证据" in result["escalation_reason"]
    assert evaluate_review_policy(audit, {}, 0, policy, host_verification=host)["decision"] == "auto_approved"

    pending_audit = evaluate_review_policy(verdict(test_audit_passed=None), {}, 0, policy, host_verification=host)
    assert pending_audit["decision"] == ("escalated" if require_tests_passed else "auto_approved")
    if require_tests_passed:
        assert "未确认测试真实性审查通过" in pending_audit["escalation_reason"]
    veto = verdict(test_audit_passed=False)
    assert evaluate_review_policy(veto, {}, 0, policy, host_verification=host)["decision"] == "auto_rework"
    escalate = veto | {"verdict": "escalate", "escalation_reason": "需要人工判断"}
    result = evaluate_review_policy(escalate, {}, 0, policy, host_verification=host)
    assert result["decision"] == "escalated" and result["escalation_reason"] == "需要人工判断"

    result = evaluate_review_policy(audit, {}, 0, policy, host_verification=host | {"snapshot_matches": False})
    assert result["decision"] == "escalated"
    assert result["escalation_reason"] == STALE_HOST_VERIFICATION_REASON


@pytest.mark.parametrize("wrapper", ["{}", "```json\n{}\n```", "前言 {} 后记"])
def test_parse_last_verdict(wrapper):
    last = verdict(verdict="rework", rework_instruction="修复")
    parsed = parse_reviewer_verdict(json.dumps(verdict()) + wrapper.format(json.dumps(last)))
    assert parsed == {key: value for key, value in last.items() if key != "tests_passed"} | {"test_audit_passed": True}


@pytest.mark.parametrize("audit", [True, False, None])
def test_parse_primary_test_audit_and_strip_host_verification(audit):
    payload = verdict(test_audit_passed=audit, host_verification={"all_passed": True})
    parsed = parse_reviewer_verdict(json.dumps(payload))
    assert parsed["test_audit_passed"] is audit
    assert "tests_passed" not in parsed and "host_verification" not in parsed
    payload.pop("tests_passed")
    assert parse_reviewer_verdict(json.dumps(payload)) == parsed
    with pytest.raises(ValueError, match="测试真实性"):
        parse_reviewer_verdict(json.dumps(payload | {"test_audit_passed": 1, "tests_passed": True}))
    payload.pop("test_audit_passed")
    with pytest.raises(ValueError, match="测试真实性"):
        parse_reviewer_verdict(json.dumps(payload))


def test_reviewer_cannot_supply_combined_verification_evidence(running_review_task, monkeypatch):
    engine, dispatcher, tid, repo, wt = running_review_task
    _configure_combined_checks(repo, wt, monkeypatch)
    config = Path(os.environ["CLI_ROLES_FILE"])
    roles = json.loads(config.read_text())
    roles["review_policy"]["require_tests_passed"] = False
    config.write_text(json.dumps(roles))
    forged = {
        "verified_target_head": "forged-head", "verified_tree": "forged-tree", "combined_tree_verified": True,
    }
    extra = forged | {key: dict(forged, all_passed=True) for key in (
        "host_verification", "prechecks", "combined_verification", "commit_preflight", "merge_info",
    )}
    payload = verdict(**extra)
    assert not extra.keys() & parse_reviewer_verdict(json.dumps(payload)).keys()
    assert not extra.keys() & evaluate_review_policy(payload, {}, 0, {}).keys()
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock(return_value=json.dumps(payload)))
    dispatcher._run_reviewer_and_gate(tid, WorktreeManager.inspect_changes(wt), "merge")
    task = engine.get_task(tid)
    assert task["status"] == "completed", task.get("merge_error")
    assert not extra.keys() & task["ai_review"].keys()
    assert not forged.keys() & task["approval"]["merge_info"].keys()
    assert task["rounds"][-1]["host_verification"] is None


@pytest.mark.parametrize("text", ["", "garbage", "{}", '{"verdict":',
    json.dumps(verdict(verdict="yes")), json.dumps(verdict(risk_level="critical")),
    json.dumps(verdict(verdict=[])), json.dumps(verdict(risk_level={})),
    json.dumps(verdict(tests_passed=1)), json.dumps(verdict(summary=None)),
    json.dumps({"verdict": "approve"})])
def test_parse_invalid(text):
    with pytest.raises(ValueError):
        parse_reviewer_verdict(text)


@pytest.mark.parametrize("v,changes,count,decision,reason", [
    ({}, {}, 0, "auto_approved", ""),
    ({"risk_level": "high"}, {}, 0, "escalated", "高"),
    ({"tests_passed": False}, {}, 0, "auto_rework", ""),
    ({"tests_passed": False}, {}, 2, "escalated", "上限"),
    ({"tests_passed": None}, {}, 0, "escalated", "测试"),
    ({}, {"changed_files": [f"file{i}" for i in range(13)]}, 0, "escalated", "文件数"),
    ({}, {"total_diff_lines": 601}, 0, "escalated", "行数"),
    ({}, {"deleted_files": ["old.txt"]}, 0, "escalated", "删除"),
    ({"verdict": "rework"}, {}, 1, "auto_rework", ""),
    ({"verdict": "rework"}, {}, 2, "escalated", "上限"),
    ({"verdict": "escalate", "escalation_reason": "需人工检查"}, {}, 0, "escalated", "人工"),
])
def test_policy(v, changes, count, decision, reason):
    result = evaluate_review_policy(verdict(**v), changes, count, DEFAULT_REVIEW_POLICY,
                                    host_verification={"all_passed": True})
    assert result["decision"] == decision
    assert reason in result["escalation_reason"]


@pytest.mark.parametrize("path", [
    "ajia_harness/review_policy.py", "ajia_harness/cli_orchestrator.py", "ajia_harness/task_engine.py",
    "ajia_harness/daemon.py", "ajia_harness/server.py", "ajia_harness/worktree_manager.py",
    "ajia_harness/cli_spec.py", "ajia_harness/preflight.py", "ajia_harness/handoff.py", "ajia_harness/lifecycle_hooks.py",
    "ajia_harness/platform_support.py", ".github/workflows/test.yml", "secret.pem", "keys/private.key",
    ".env.local", "app/.env",
])
def test_protected_paths(path):
    result = evaluate_review_policy(verdict(), {"changed_files": [path]}, 0, {})
    assert result["decision"] == "escalated"
    assert f"命中受保护路径：{path}" in result["escalation_reason"]


@pytest.mark.parametrize("path", ["server.py", "daemon.py", "app/server.py", "workers/daemon.py"])
def test_other_project_entry_points_pass_protected_path_gate(path):
    policy = load_review_policy(Path(__file__).resolve().parents[1] / "agents.json")
    result = evaluate_review_policy(verdict(test_audit_passed=True), {"changed_files": [path]}, 0, policy,
                                    host_verification={"all_passed": True})
    assert result["decision"] == "auto_approved"


def test_full_diff_fallback_and_override():
    diff = 'diff --git a/a b/a\ndeleted file mode 100644\n--- a/a\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n'
    changes = {"diff_preview": diff}
    assert evaluate_review_policy(verdict(), changes, 0, {})["decision"] == "escalated"
    assert evaluate_review_policy(verdict(), changes, 0, {"allow_deletions": True},
                                  host_verification={"all_passed": True})["decision"] == "auto_approved"
    changes.update(deleted_files=[], total_diff_lines=700)
    assert "行数" in evaluate_review_policy(verdict(), changes, 0, {})["escalation_reason"]
    assert evaluate_review_policy(None, {}, 0, {}, review_error="超时")["decision"] == "escalated"
    assert evaluate_review_policy(verdict(tests_passed=None), {}, 0, {"require_tests_passed": False})["decision"] == "auto_approved"


def test_load_and_resolve(tmp_path, monkeypatch):
    roles = tmp_path / "agents.json"
    roles.write_text(json.dumps({"review_policy": {"max_changed_files": 3}, "roles": {
        "coder": {"sandbox": "workspace-write", "auto_review": True}}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    policy = load_review_policy(overrides={"max_diff_lines": 20})
    assert policy["max_changed_files"] == 3 and policy["max_diff_lines"] == 20
    ok, spec = resolve_cli_spec("需求", str(tmp_path), role="coder")
    assert ok and spec["auto_review"] and spec["review_policy"]["max_changed_files"] == 3
    for overrides in ({"sandbox": "read-only"}, {"auto_review": False}):
        ok, spec = resolve_cli_spec("需求", str(tmp_path), role="coder", **overrides)
        assert ok and "auto_review" not in spec and "review_policy" not in spec
    prompt = build_reviewer_prompt({"cli_spec": {"prompt": "需求"}, "final_message": "总结", "rework_count": 1,
        "steering_messages": [{"instruction": "修复"}]}, {"changed_files": ["x"], "diff_stat": "统计", "diff_preview": "补丁"}, policy)
    assert all(word in prompt for word in ["需求", "修复", "统计", "补丁", "只读", "```json"])
    assert "coder总结" not in prompt and "总结" not in prompt


@pytest.fixture
def layered_trusted_config(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    plugin = tmp_path / "plugin"
    bundled.mkdir()
    plugin.mkdir()
    repo = str(tmp_path / "repo")
    (bundled / "agents.json").write_text(json.dumps({
        "review_policy": {"max_diff_lines": 800, "repo_verify_commands": {repo: [["pytest"]]}},
        "roles": {"coder": {
            "sandbox": "workspace-write", "auto_review": True, "verify_commands": [["pytest", "tests"]],
            "review_policy": {"max_diff_lines": 750, "protected_paths": ["bundled-role/"]},
        }},
        "prechecks": [{"name": "bundled global", "match": ["*.py"], "command": ["python", "-V"]}],
        "repo_prechecks": {repo: [{"name": "bundled repo", "match": ["*.py"], "command": ["python", "-V"]}]},
    }))
    monkeypatch.setattr(paths, "BASE_DIR", bundled)
    monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(plugin))
    monkeypatch.delenv("CLI_ROLES_FILE", raising=False)
    return plugin / "agents.json", repo


def test_plugin_review_policy_layers_over_inherited_role(layered_trusted_config):
    config, repo = layered_trusted_config
    command = ["pytest", "-q"]
    plugin = {"review_policy": {"max_diff_lines": 700, "repo_verify_commands": {repo: [command]}}}
    config.write_text(json.dumps(plugin))

    assert load_trusted_verify_commands(repo, role="coder") == [["pytest"], ["pytest", "tests"], command]
    ok, spec = resolve_cli_spec("edit", repo, role="coder")
    assert ok, spec
    assert spec["review_policy"]["max_diff_lines"] == 700
    assert "bundled-role/" in spec["review_policy"]["protected_paths"]

    config.write_text(json.dumps({**plugin, "roles": {}}))
    assert load_trusted_verify_commands(repo, role="coder") == [["pytest"], command]
    assert "bundled-role/" not in load_review_policy(role="coder")["protected_paths"]


@pytest.mark.parametrize("source", ["implicit", "argument", "environment"])
def test_trusted_config_inheritance_depends_on_source(layered_trusted_config, monkeypatch, source):
    config, repo = layered_trusted_config
    plugin = {"agents": {"claude": {"enabled": False}}, "review_policy": {"max_changed_files": 3}}
    options = {}
    if source == "argument":
        options["roles_file"] = config
    elif source == "environment":
        monkeypatch.setenv("CLI_ROLES_FILE", str(config))
    implicit = source == "implicit"
    bundled_prechecks = ["bundled global", "bundled repo"] if implicit else []

    config.write_text(json.dumps(plugin))
    assert set(load_roles(**options)) == ({"coder"} if implicit else set())
    assert load_review_policy(**options)["max_diff_lines"] == (800 if implicit else DEFAULT_REVIEW_POLICY["max_diff_lines"])
    assert load_review_policy(**options)["max_changed_files"] == 3
    assert load_trusted_verify_commands(repo, **options) == ([["pytest"]] if implicit else [])
    assert [rule["name"] for rule in load_trusted_prechecks(repo, **options)] == bundled_prechecks

    plugin["repo_prechecks"] = {repo: [{"name": "plugin repo", "match": ["*.py"], "command": ["python", "-V"]}]}
    config.write_text(json.dumps(plugin))
    assert [rule["name"] for rule in load_trusted_prechecks(repo, **options)] == [*bundled_prechecks, "plugin repo"]


def test_task_cannot_relax_trusted_manual_merge_gate(tmp_path):
    roles = tmp_path / "agents.json"
    roles.write_text(json.dumps({"review_policy": {"auto_merge": False}, "roles": {
        "coder": {"sandbox": "workspace-write", "auto_review": True}}}))
    ok, spec = resolve_cli_spec("需求", str(tmp_path), role="coder", roles_file=roles,
                                review_policy={"auto_merge": True})
    assert ok and spec["review_policy"]["auto_merge"] is False
    ok, error = resolve_cli_spec("需求", str(tmp_path), role="coder", roles_file=roles,
                                 review_policy={"auto_merge": "false"})
    assert not ok and "expected a boolean" in error


@pytest.mark.parametrize("mode", ["approve", "human_merge", "rework", "limit", "escalate", "timeout", "invalid"])
def test_dispatcher_loop(tmp_path, monkeypatch, mode):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout
    git("init")
    (repo / "base.txt").write_text("base\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "initial")
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({"roles": {"reviewer": {"agent": "codex", "timeout_sec": 1}},
        "review_policy": {"repo_verify_commands": {str(repo.resolve()): [
            [sys.executable, "-c", "from pathlib import Path; assert Path('result.txt').exists()"]]}}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    monkeypatch.setenv("REVIEW_MODE", mode)
    cli = tmp_path / "cli.py"
    cli.write_text('''#!/usr/bin/env python3
import sys, os, json, time
from pathlib import Path
args = sys.argv
cwd = Path(args[args.index('-C')+1])
review = args[args.index('-s')+1] == 'read-only'
mode = os.environ['REVIEW_MODE']
print(json.dumps({'thread_id': 'review-thread' if review else 'coder-thread'}), flush=True)
if not review:
    if 'resume' in args:
        assert 'coder-thread' in args
        assert '修复结果' in args[-1]
    p = cwd / 'result.txt'
    p.write_text('fixed\\n' if 'resume' in args else 'first\\n')
    result = '返工已修复' if 'resume' in args else '初版编码完成'
else:
    prompt = args[-1]
    context = json.JSONDecoder().raw_decode(prompt[prompt.index('{\\n'):])[0]
    assert context['宿主机验证结果']['all_passed'] is True
    assert context['宿主机验证结果']['cwd'] == str(cwd)
    if mode == 'timeout': time.sleep(5)
    v = 'rework' if mode == 'limit' or (mode == 'rework' and (cwd / 'result.txt').read_text() == 'first\\n') else 'approve'
    if mode == 'escalate': v = 'escalate'
    result = '乱码' if mode == 'invalid' else json.dumps(dict(verdict=v, risk_level='low', tests_passed=True, summary='需要修复' if v == 'rework' else '审查完成', rework_instruction='修复结果', escalation_reason='需要人工'))
print(json.dumps({'type': 'result', 'result': result}), flush=True)
''')
    cli.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(cli))
    engine = TaskEngine("test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees", max_workers=1)
    try:
        task = engine.start_cli_task("实现需求", str(repo), sandbox="workspace-write", auto_review=True,
                                     review_policy={"max_auto_rework": 1, "auto_merge": mode != "human_merge"})
        dispatcher.poll_and_dispatch()
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            task = engine.get_task(task["task_id"])
            if task["status"] in {"completed", "waiting_for_approval", "failed"} and task["pending_cleanup"] is None:
                break
            time.sleep(.02)
        assert task["pending_cleanup"] is None
        assert task["thread_id"] == "coder-thread"
        multi_round = mode in {"rework", "limit"}
        assert task["final_message"] == ("返工已修复" if multi_round else "初版编码完成")
        assert task["pid"] is None
        assert task["ai_review"]
        host = task["ai_review"]["host_verification"]
        assert host["all_passed"] and host["passed_count"] == 1
        events = [e["event_type"] for e in task["events"]]
        assert events.index("host_verify_started") < events.index("host_verify_completed") < events.index("reviewer_event")
        rounds = task["rounds"]
        assert len(rounds) == (2 if multi_round else 1)
        for number, entry in enumerate(rounds, start=1):
            assert (entry["round"], entry["rework_count"]) == (number, number - 1)
            assert entry["started_at"] <= entry["finished_at"]
            assert entry["changed_files"] == ["result.txt"] and "result.txt" in entry["diff_stat"]
            assert entry["host_verification"] == entry["ai_review"]["host_verification"]
            assert entry["host_verification"]["all_passed"]
            assert entry["completion_evidence"] == {
                "process_exit_ok": True, "host_verified": True, "zero_diff": False,
                "reviewer_verdict": (entry["ai_review"] or {}).get("verdict"),
                "test_audit_passed": (entry["ai_review"] or {}).get("test_audit_passed"),
            }
            assert entry["checkpoint_ref"] == f"refs/ajia-checkpoints/{task['task_id']}/r{number}"
            assert len(entry["snapshot"]) == 2
        checkpoint_refs = git("for-each-ref", "--format=%(refname)", f"refs/ajia-checkpoints/{task['task_id']}/").splitlines()
        assert rounds[-1]["host_verification"] == host
        assert rounds[-1]["ai_review"] == task["ai_review"]
        assert rounds[0]["steering_instruction"] is None
        assert rounds[0]["coder_summary"] == "初版编码完成"
        if multi_round:
            assert rounds[0]["finished_at"] <= rounds[1]["started_at"]
            assert rounds[0]["outcome"] == "auto_rework"
            assert rounds[0]["ai_review"]["verdict"] == "rework"
            assert rounds[0]["ai_review"]["decision"] == "auto_rework"
            assert rounds[0]["ai_review"]["summary"] == "需要修复"
            assert rounds[0]["ai_review"]["rework_instruction"] == "修复结果"
            assert rounds[1]["steering_instruction"] == "修复结果"
            assert rounds[1]["coder_summary"] == "返工已修复"
        if mode in {"approve", "rework"}:
            assert task["status"] == "completed"
            assert rounds[-1]["outcome"] == "auto_approved"
            assert {k: v for k, v in rounds[-1]["ai_review"].items() if k != "host_verification"} == {
                "verdict": "approve", "decision": "auto_approved", "risk_level": "low", "test_audit_passed": True,
                "summary": "审查完成", "rework_instruction": "修复结果", "escalation_reason": "", "reviewer_model": "codex",
            }
            assert _git_output(repo, "log", "-1", "--format=%s") == task["label"]
            assert _git_output(repo, "rev-list", "--parents", "-1", "HEAD").split()[1:] == [task["base_commit"]]
            assert task["approval"]["trusted"] and task["approval"]["status"] == "approved"
            assert task["worktree_path"] is None
            assert not (tmp_path / "worktrees" / task["task_id"]).exists()
            assert not git("branch", "--list", task["worktree_branch"]).strip()
            assert not checkpoint_refs
            assert (repo / "result.txt").read_text() == ("fixed\n" if mode == "rework" else "first\n")
            assert task["rework_count"] == (1 if mode == "rework" else 0)
            events = [e["event_type"] for e in task["events"]]
            assert events[-2:] == ["ai_auto_approved", "completed"]
            if mode == "rework": assert "ai_auto_rework" in events
        elif mode == "human_merge":
            assert task["status"] == "waiting_for_approval"
            assert task["ai_review"]["verdict"] == "approve"
            assert task["ai_review"]["decision"] == "awaiting_human_merge"
            assert not task["approval"]["review_bypassed"]
            assert git("rev-parse", "HEAD").strip() == task["base_commit"]
            assert not (repo / "result.txt").exists()
            assert TaskEngine("test", state_file=engine.state_file).get_task(task["task_id"]) == task
            ok, _ = dispatcher.resolve_approval(task["task_id"], task["approval"]["approval_id"], "approve",
                                               source="mcp_app_ui", trusted=True)
            assert ok and (repo / "result.txt").read_text() == "first\n"
            task = engine.get_task(task["task_id"])
            assert task["status"] == "completed"
        else:
            assert task["status"] == "waiting_for_approval"
            assert checkpoint_refs == [entry["checkpoint_ref"] for entry in rounds]
            assert rounds[-1]["outcome"] == "waiting_for_approval"
            assert task["approval"]["escalation_reason"]
            assert task["ai_review"]["decision"] == "escalated"
            assert Path(task["worktree_path"]).exists()
            assert not (repo / "result.txt").exists()
            if mode == "timeout": assert "timeout" in task["approval"]["escalation_reason"]
            if mode == "limit":
                assert rounds[-1]["ai_review"]["verdict"] == "rework"
                assert "上限" in rounds[-1]["ai_review"]["escalation_reason"]
        assert TaskEngine("test", state_file=engine.state_file).get_task(task["task_id"]) == task
    finally:
        dispatcher.shutdown()


def test_roles_and_start_memory_handler(tmp_path, monkeypatch):
    from ajia_harness import daemon
    roles = tmp_path / "roles.json"
    roles.write_text('{"roles": {"coder": {"sandbox": "workspace-write", "auto_review": true}}}')
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    engine = TaskEngine("test")
    state = daemon.DaemonState(engine, Mock(), Mock(), "127.0.0.1", 1234)
    handler_cls = daemon.make_handler(state)
    def request(method, path, body=None):
        data = json.dumps(body or {}).encode()
        h = object.__new__(handler_cls)
        h.path, h.client_address = path, ("127.0.0.1", 0)
        h.headers = {"Content-Length": str(len(data))}
        h.rfile, h.wfile = io.BytesIO(data), io.BytesIO()
        h.send_response = Mock()
        h.send_header = Mock()
        h.end_headers = Mock()
        getattr(h, "do_" + method)()
        return json.loads(h.wfile.getvalue())
    assert request("GET", "/roles")["review_policy"]["enabled"]
    task = request("POST", "/cli-tasks", {"prompt": "实现", "role": "coder", "repo_root": str(tmp_path),
        "auto_review": True, "review_policy": {"max_changed_files": 4}})["task"]
    assert task["cli_spec"]["auto_review"]
    assert task["cli_spec"]["review_policy"]["max_changed_files"] == 4


def test_inspect_full_diff_and_state_compatibility(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    git("init")
    (repo / "z-delete.txt").write_text("old\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
    (repo / "a-large.txt").write_text("many lines\n" * 1000)
    (repo / "z-delete.txt").unlink()
    changes = WorktreeManager.inspect_changes(repo, max_diff_chars=100)
    assert "truncated" in changes["diff_preview"]
    assert changes["total_diff_lines"] == 1001
    assert changes["deleted_files"] == ["z-delete.txt"]
    assert evaluate_review_policy(verdict(), changes, 0, {})["decision"] == "escalated"

    state = tmp_path / "state.json"
    engine = TaskEngine("test", state_file=state)
    task = engine.start_cli_task("p", str(repo), auto_review=True, review_policy={"max_auto_rework": 1})
    engine.fail_cli_task(task["task_id"], "模拟失败")
    ok, retry = engine.retry_cli_task(task["task_id"])
    assert ok and retry["cli_spec"] == task["cli_spec"]
    raw = json.loads(state.read_text())
    for item in raw["tasks"]:
        item.pop("ai_review", None)
        item.pop("auto_resume_count", None)
        if item["task_id"] == task["task_id"]:
            item.pop("rounds")
        else:
            item["rounds"] = {"round": 1}
    state.write_text(json.dumps(raw))
    reloaded = TaskEngine("test", state_file=state)
    restored = reloaded.get_task(task["task_id"])
    assert restored["ai_review"] is None
    assert restored["auto_resume_count"] == 0
    assert restored["rounds"] == []
    assert reloaded.get_task(retry["task_id"])["rounds"] == []


def test_renamed_protected_path_is_checked_outside_the_diff_preview(running_review_task):
    _, _, _, _, worktree = running_review_task
    git = lambda *args: subprocess.run(["git", "-C", str(worktree), *args], check=True, capture_output=True)
    (worktree / ".github").mkdir()
    protected = ".github/中文 run\nme.yml"
    (worktree / protected).write_text("workflow")
    git("add", "--", protected)
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "workflow")
    (worktree / "a-large.txt").write_text("many lines\n" * 1000)
    git("mv", "--", protected, "z-renamed.yml")
    changes = WorktreeManager.inspect_changes(worktree, max_diff_chars=100)
    assert ".github" not in changes["diff_preview"]
    assert {protected, "z-renamed.yml"} <= set(changes["changed_files"])
    result = evaluate_review_policy(verdict(), changes, 0, {"protected_paths": []})
    assert result["decision"] == "escalated"
    assert protected in result["escalation_reason"]


@pytest.mark.parametrize("mode", ["a", "b"])
def test_mcp_review_options_in_memory(tmp_path, monkeypatch, mode):
    import anyio
    from ajia_harness import server
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from mcp import types

    policy = {"max_changed_files": 4, "auto_merge": False}
    contract = {"allowed_paths": ["src/"], "forbidden_paths": ["reports/"],
                "verify_commands": [[sys.executable, "-V"]]}
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({"review_policy": {"repo_verify_commands": {
        str(tmp_path.resolve()): [[sys.executable, "-V"]],
    }}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    handoff = {"handoff_mode": "none", "acceptance_criteria": ["Keep the API compatible"]}
    options = {"prompt": "实现", "repo_root": str(tmp_path), "sandbox": "workspace-write",
               "auto_review": True, "review_policy": policy, **contract, **handoff}
    calls = []
    monkeypatch.setattr(server, "CliTaskDispatcher", Mock())
    monkeypatch.setattr(server.signal, "signal", Mock())
    def http(method, url, body=None):
        calls.append((method, url, body))
        if method == "GET":
            return 200, {"roles": {}, "review_policy": policy}
        return 201, {"task": {"task_id": "t", "status": "queued", "cli_spec": body}}
    monkeypatch.setattr(server, "_http_json", http)
    async def run_sync(function, *args):
        return function(*args)
    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)

    @asynccontextmanager
    async def streams(*args):
        yield None, None
    monkeypatch.setattr(server, "stdio_server", streams)
    monkeypatch.setattr(server, "logged_stdio_streams", streams)

    class MemoryServer:
        def __init__(self, **kwargs):
            self.call = kwargs["on_call_tool"]
        def create_initialization_options(self, **kwargs):
            return None
        async def run(self, *args):
            ctx = SimpleNamespace(request_id="test", meta=None)
            roles = await self.call(ctx, types.CallToolRequestParams(name="list_cli_roles", arguments={}))
            assert "review_policy" in json.loads(roles.content[0].text)
            response = await self.call(ctx, types.CallToolRequestParams(
                name="start_cli_task", arguments={**options, "detail": "full"}))
            spec = json.loads(response.content[0].text)["task"]["cli_spec"]
            assert spec["auto_review"] is True
            assert spec["review_policy"]["max_changed_files"] == 4
            assert {field: spec[field] for field in contract} == contract
            assert {field: spec[field] for field in handoff} == handoff
    monkeypatch.setattr(server, "Server", MemoryServer)
    assert anyio.run(server.run_server, mode, "http://memory", tmp_path / "logs") == 0
    if mode == "b":
        assert calls[-1] == ("POST", "http://memory/cli-tasks", options | {
            "role": None, "label": None, "agent": None, "model": None, "effort": None,
            "timeout_sec": None, "depends_on": []})
    tool = next(t for t in server.build_tools() if t.name == "start_cli_task")
    assert handoff.keys() <= tool.input_schema["properties"].keys()
    assert {"auto_review", "review_policy", "allowed_paths", "forbidden_paths", "verify_commands"} <= tool.input_schema["properties"].keys()


def test_p0_cli_only_tools_and_coordinator_rework(tmp_path):
    from ajia_harness import server

    all_names = {t.name for t in server.build_tools(cli_only=False)}
    cli_tools = server.build_tools(cli_only=True)
    cli_names = {t.name for t in cli_tools}
    retired_tools = {
        "start_mock_task", "long_running_mock_tool", "simulate_mock_approval", "run_codex_exec",
        "get_mock_task", "list_mock_tasks", "cancel_mock_task", "steer_mock_task",
    }
    assert retired_tools.isdisjoint(all_names | cli_names)
    model_visible_cli = {t.name for t in cli_tools if (t.meta or {}).get("ui", {}).get("visibility") != ["app"]}
    app_only_cli = {t.name for t in cli_tools if (t.meta or {}).get("ui", {}).get("visibility") == ["app"]}
    assert model_visible_cli == {
        "start_cli_task", "wait_cli_task", "inspect_cli_task", "rework_cli_task", "resume_cli_task",
        "accept_cli_task_notice",
        "list_cli_roles", "get_cli_task", "list_cli_tasks", "open_harness_ui",
    }
    assert app_only_cli == {
        "app_watch_task",
        "app_list_tasks", "app_get_task_brief", "app_get_task_diff", "app_resolve_approval",
        "app_prune_tasks", "app_retry_task", "app_resume_task", "app_rollback_round", "app_cancel_task",
        "app_set_ui_preferences",
    }
    schema = next(t.input_schema for t in server.build_tools(cli_only=True) if t.name == "rework_cli_task")
    assert schema["required"] == ["task_id", "feedback"]

    engine = TaskEngine("test")
    t = engine.start_cli_task("p", str(tmp_path), sandbox="workspace-write")
    tid = t["task_id"]
    engine.mark_cli_running(tid, worktree_path=str(tmp_path), worktree_branch="task/x")
    engine.record_cli_event(tid, "cli_event", "started", thread_id="coder-thread")
    engine.set_cli_waiting_approval(tid, "merge", ["a.py"], "1 file", "diff")

    # Untrusted approve/reject must still be blocked
    aid = engine.get_task(tid)["approval"]["approval_id"]
    assert not engine.submit_approval(tid, aid, "approve", "mcp_mode_b", trusted=False)[0]
    assert not engine.submit_approval(tid, aid, "reject", "mcp_mode_b", trusted=False)[0]
    assert not engine.submit_approval(tid, "", "approve", "localhost_web_ui", trusted=True)[0]
    assert not engine.rework_cli_task(tid, "调整", approval_id="wrong")[0]

    # Coordinator rework via MCP (trusted=False, omitted approval_id) is permitted
    ok, rew = engine.rework_cli_task(tid, "补齐边界测试", source="mcp_mode_b")
    assert ok and rew["status"] == "queued" and rew["rework_count"] == 1
    assert rew["steering_messages"][-1]["instruction"] == "补齐边界测试"
    assert rew["thread_id"] == "coder-thread" and rew["worktree_path"] == str(tmp_path)
    assert rew["events"][-1]["data"]["approval_id"] == aid
    assert not engine.rework_cli_task(tid, "重复请求", approval_id=aid)[0]


def test_p0_protected_paths_cannot_be_cleared_and_preempt_host_verify(running_review_task, monkeypatch):
    # Overrides cannot strip base protected_paths
    pol = load_review_policy(overrides={"protected_paths": ["custom_secret.txt"]})
    path = "ajia_harness/daemon.py"
    assert {path, "custom_secret.txt"} <= set(pol["protected_paths"])

    engine, dispatcher, tid, repo, wt = running_review_task
    (wt / path).parent.mkdir()
    (wt / path).write_text("# modified protected file\n")
    before = WorktreeManager.inspect_changes(wt)
    host_verify = Mock(side_effect=AssertionError("命中受保护路径时不得先执行宿主机验证"))
    reviewer = Mock(side_effect=AssertionError("命中受保护路径时不得启动 reviewer"))
    from ajia_harness import cli_orchestrator
    monkeypatch.setattr(cli_orchestrator, "run_host_verifications", host_verify)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", reviewer)

    dispatcher._run_reviewer_and_gate(tid, before, "merge")
    task = engine.get_task(tid)
    assert task["status"] == "waiting_for_approval"
    assert task["ai_review"]["decision"] == "escalated"
    assert path in task["ai_review"]["escalation_reason"]
    assert not host_verify.called and not reviewer.called


def test_additive_path_policy_through_all_layers(tmp_path):
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({
        "review_policy": {"protected_paths": [], "forbidden_paths": ["global/"]},
        "roles": {"coder": {"sandbox": "workspace-write", "review_policy": {
            "protected_paths": ["private.txt"], "forbidden_paths": ["role/"],
        }}},
    }))
    ok, spec = resolve_cli_spec("p", str(tmp_path), role="coder", roles_file=roles, auto_review=False,
                                review_policy={"protected_paths": [], "forbidden_paths": ["task/"]},
                                forbidden_paths=["task/", "contract/"])
    assert ok
    policy = spec["review_policy"]
    assert {"ajia_harness/server.py", "private.txt"} <= set(policy["protected_paths"])
    assert policy["forbidden_paths"] == ["global/", "role/", "task/", "contract/"]


def test_p0_repo_lock_per_repository(tmp_path):
    r1 = tmp_path / "r1"
    r2 = tmp_path / "r2"
    r1.mkdir()
    r2.mkdir()
    assert WorktreeManager._repo_lock(r1) is WorktreeManager._repo_lock(r1)
    assert WorktreeManager._repo_lock(r1) is not WorktreeManager._repo_lock(r2)


def test_p0_parallel_worktree_mutations_share_the_repo_lock(running_review_task, tmp_path):
    _, _, _, repo, existing = running_review_task
    assert WorktreeManager._repo_lock(repo) is WorktreeManager._repo_lock(existing)

    def create(i):
        return WorktreeManager.create(repo, f"parallel-{i}", tmp_path / "parallel")

    def merge(job):
        i, (worktree, branch, _, _) = job
        (worktree / f"result-{i}.txt").write_text(f"{i}\n")
        return WorktreeManager.merge_and_cleanup(repo, worktree, branch, str(i), f"Merge {i}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        worktrees = list(pool.map(create, range(8)))
        results = list(pool.map(merge, enumerate(worktrees)))

    assert all(ok for ok, _ in results), results
    assert len({result["merge_commit"] for _, result in results}) == len(results)
    assert all((repo / f"result-{i}.txt").read_text() == f"{i}\n" for i in range(len(results)))
    assert all(not worktree.exists() for worktree, *_ in worktrees)


def test_p1_build_contract_validation_and_policy_enforcement(tmp_path):
    from ajia_harness.review_policy import check_build_contract

    ok_bad, err_bad = resolve_cli_spec("p", str(tmp_path), allowed_paths=[""])
    assert not ok_bad and "allowed_paths" in err_bad
    ok_forb, err_forb = resolve_cli_spec("p", str(tmp_path), forbidden_paths=[123])  # type: ignore[list-item]
    assert not ok_forb and "forbidden_paths" in err_forb

    changes = {"changed_files": ["scripts/train.py", "reports/summary.json", "README.md"]}
    violations = check_build_contract(
        changes,
        allowed_paths=["scripts/", "tests/test_*.py"],
        forbidden_paths=["reports/", "vendor/"],
    )
    assert any("触碰契约禁区路径：reports/summary.json" in v for v in violations)
    assert any("超出契约允许修改范围：README.md" in v for v in violations)
    assert not any("scripts/train.py" in v for v in violations)
    assert len(check_build_contract(changes, allowed_paths=[])) == 3

    res_rw = evaluate_review_policy(
        verdict(),
        changes,
        0,
        {"allowed_paths": ["scripts/"], "forbidden_paths": ["reports/"]},
    )
    assert res_rw["decision"] == "auto_rework"
    assert "违反施工契约" in res_rw["rework_instruction"]

    res_esc = evaluate_review_policy(
        verdict(),
        changes,
        2,
        {"allowed_paths": ["scripts/"], "forbidden_paths": ["reports/"], "max_auto_rework": 2},
    )
    assert res_esc["decision"] == "escalated"
    assert "自动返工次数已达上限" in res_esc["escalation_reason"]


def test_p1_dispatcher_contract_auto_rework_before_review(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout
    git("init")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "app.py").write_text("v0\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init")

    cli = tmp_path / "cli.py"
    cli.write_text(f"#!{sys.executable}\n" + '''
import json, sys
from pathlib import Path
args = sys.argv
cwd = Path(args[args.index('-C') + 1])
prompt = args[-1]
assert "[BUILD CONTRACT / 施工契约]" in prompt
print(json.dumps({"thread_id": "contract-thread"}), flush=True)
if "resume" not in args:
    # First attempt violates contract by writing into forbidden reports/
    (cwd / "reports").mkdir(exist_ok=True)
    (cwd / "reports" / '中文 "dirty"\\n.txt').write_text("forbidden\\n")
    (cwd / "scripts" / "app.py").write_text("v1\\n")
else:
    # Rework cleans up the forbidden file
    dirty = cwd / "reports" / '中文 "dirty"\\n.txt'
    if dirty.exists():
        dirty.unlink()
    (cwd / "scripts" / "app.py").write_text("v2-clean\\n")
print(json.dumps({"type": "result", "result": "done"}), flush=True)
''')
    cli.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(cli))
    verify_cmd = [sys.executable, "-c", (
        "from pathlib import Path; assert not list(Path('reports').iterdir()); "
        "assert Path('scripts/app.py').read_text().startswith('v2-clean')"
    )]
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({"review_policy": {"repo_verify_commands": {
        str(repo.resolve()): [verify_cmd],
    }}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))

    engine = TaskEngine("test")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees", max_workers=1)
    try:
        ok, spec = resolve_cli_spec(
            "更新脚本",
            str(repo),
            sandbox="workspace-write",
            auto_review=False,
            allowed_paths=["scripts/"],
            forbidden_paths=["reports/"],
            verify_commands=[verify_cmd],
        )
        assert ok and isinstance(spec, dict)
        t = engine.start_cli_task(
            prompt=spec["prompt"],
            repo_root=spec["repo_root"],
            sandbox="workspace-write",
            auto_review=False,
            allowed_paths=spec["allowed_paths"],
            forbidden_paths=spec["forbidden_paths"],
            verify_commands=spec["verify_commands"],
        )
        tid = t["task_id"]
        dispatcher.poll_and_dispatch()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            snap = engine.get_task(tid)
            if snap["status"] in {"waiting_for_approval", "failed", "completed"}:
                break
            time.sleep(0.02)
        snap = engine.get_task(tid)
        assert snap["status"] == "waiting_for_approval"
        assert snap["rework_count"] == 1
        assert snap["approval"]["changed_files"] == ["scripts/app.py"]
        assert "v2-clean" in snap["approval"]["diff_preview"]
        assert snap["ai_review"]["host_verification"]["all_passed"]
        assert sum(event["event_type"] == "host_verify_started" for event in snap["events"]) == 1
    finally:
        dispatcher.shutdown()


def test_p1_verify_commands_must_be_authorized_by_trusted_config(running_review_task, tmp_path, monkeypatch):
    engine, dispatcher, tid, repo, wt = running_review_task
    allowed_cmd = [sys.executable, "-c", "print('authorized')"]
    roles = tmp_path / "trusted_roles.json"
    roles.write_text(json.dumps({
        "review_policy": {"repo_verify_commands": {str(repo.resolve()): [allowed_cmd]}},
    }))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))

    # Authorized command succeeds in resolve_cli_spec
    assert resolve_cli_spec("p", str(repo), sandbox="workspace-write", verify_commands=[allowed_cmd])[0]
    assert resolve_cli_spec("p", str(repo), sandbox="workspace-write", verify_commands=[])[0]

    # Unauthorized command or attempting to inject repo_verify_commands via review_policy is rejected
    ok_unauth, err_unauth = resolve_cli_spec("p", str(repo), sandbox="workspace-write", verify_commands=["echo pwned"])
    assert not ok_unauth and "未经可信配置授权" in str(err_unauth)
    ok_rp, err_rp = resolve_cli_spec("p", str(repo), sandbox="workspace-write",
                                     review_policy={"verify_commands": ["echo pwned"]})
    assert not ok_rp and "未经可信配置授权" in str(err_rp)
    ok_inject, _ = resolve_cli_spec("p", str(repo), sandbox="workspace-write",
                                    review_policy={"repo_verify_commands": {str(repo.resolve()): ["echo pwned"]}})
    assert not ok_inject

    # Defense-in-depth: even if injected directly into TaskEngine, dispatcher blocks execution before Popen
    bad_task = engine.start_cli_task("p", str(repo), sandbox="workspace-write", auto_review=False,
                                     verify_commands=["echo pwned"])
    bad_id = bad_task["task_id"]
    engine.mark_cli_running(bad_id, worktree_path=str(wt), worktree_branch="task/bad")
    from ajia_harness import cli_orchestrator
    host_verify = Mock(side_effect=AssertionError("未授权宿主机命令不得执行"))
    monkeypatch.setattr(cli_orchestrator, "run_host_verifications", host_verify)
    dispatcher._run_reviewer_and_gate(bad_id, WorktreeManager.inspect_changes(wt), "merge")
    snap = engine.get_task(bad_id)
    assert snap["status"] == "waiting_for_approval"
    assert "未经可信配置授权" in snap["approval"]["escalation_reason"]
    assert not host_verify.called

    # Role-scoped authorized command succeeds both at enqueue time and execution time
    role_cmd = [sys.executable, "-c", "print('coder-role-only')"]
    roles.write_text(json.dumps({
        "roles": {
            "coder": {"sandbox": "workspace-write", "verify_commands": [role_cmd]},
            "other": {"sandbox": "workspace-write"},
        },
    }))
    ok_role, role_spec = resolve_cli_spec("p", str(repo), role="coder", verify_commands=[role_cmd])
    assert ok_role and isinstance(role_spec, dict)
    assert not resolve_cli_spec("p", str(repo), role="other", verify_commands=[role_cmd])[0]
    assert resolve_verify_commands(role_spec["review_policy"], str(repo)) == [role_cmd]

    # Symlinked repo alias in repo_verify_commands stays consistent across enqueue and execution
    link_repo = tmp_path / "repo_symlink"
    link_repo.symlink_to(repo, target_is_directory=True)
    roles.write_text(json.dumps({
        "review_policy": {"repo_verify_commands": {str(link_repo): [allowed_cmd]}},
    }))
    ok_sym, sym_spec = resolve_cli_spec("p", str(link_repo), sandbox="workspace-write", verify_commands=[allowed_cmd])
    assert ok_sym and isinstance(sym_spec, dict)
    assert sym_spec["repo_root"] == str(repo.resolve())
    assert resolve_verify_commands(sym_spec["review_policy"], sym_spec["repo_root"]) == [allowed_cmd]


def test_p1_human_approve_verifies_bound_snapshot_and_cancel_preserves_worktree(running_review_task, monkeypatch):
    engine, dispatcher, tid, repo, wt = running_review_task
    changes = WorktreeManager.inspect_changes(wt)
    # Enter waiting_for_approval via gate (auto_review disabled)
    task = engine.start_cli_task("p", str(repo), sandbox="workspace-write", auto_review=False,
                                 allowed_paths=["result.txt"])
    t_id = task["task_id"]
    engine.mark_cli_running(t_id, worktree_path=str(wt), worktree_branch="task/snap")
    dispatcher._run_reviewer_and_gate(t_id, changes, "merge")
    snap = engine.get_task(t_id)
    assert snap["status"] == "waiting_for_approval"
    bound_snap = tuple(snap["approval"]["snapshot"])
    assert list(bound_snap) == list(WorktreeManager.review_snapshot(wt))
    aid = snap["approval"]["approval_id"]

    # Mutate an allowed path in worktree after approval was generated -> Approve must reject unreviewed changes,
    # and inspect_changes(wt, snapshot=bound_snap) still reads from the immutable captured Git tree!
    (wt / "result.txt").write_text("tampered-after-approval\n")
    tree_diff = WorktreeManager.inspect_changes(wt, snapshot=bound_snap)
    assert "tampered-after-approval" not in tree_diff["diff_preview"]
    assert "+result" in tree_diff["diff_preview"]
    ok_apr, err_apr = dispatcher.resolve_approval(t_id, aid, "approve", "localhost_web_ui", trusted=True)
    assert not ok_apr and "快照不一致" in str(err_apr)
    assert not (repo / "result.txt").exists()
    assert engine.get_task(t_id)["status"] == "waiting_for_approval"

    # Legacy/missing snapshot on approval must also be rejected rather than merging unchecked
    with engine._lock:
        engine._tasks[t_id].approval.snapshot = None
    ok_no_snap, err_no_snap = dispatcher.resolve_approval(t_id, aid, "approve", "localhost_web_ui", trusted=True)
    assert not ok_no_snap and "缺少已审查快照" in str(err_no_snap)

    # Cancelling a task preserves the worktree on disk (unlike reject)
    ok_can, _ = dispatcher.cancel_and_cleanup(t_id)
    assert ok_can and wt.exists()


def test_inspect_cli_task_reads_bound_snapshot_and_blocks_traversal(running_review_task, tmp_path):
    from ajia_harness import daemon

    engine, dispatcher, _, repo, wt = running_review_task
    (wt / "result.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret\n", encoding="utf-8")
    (wt / "escape.link").symlink_to(outside)

    task = engine.start_cli_task("p", str(repo), sandbox="workspace-write", auto_review=False)
    t_id = task["task_id"]
    engine.mark_cli_running(t_id, worktree_path=str(wt), worktree_branch="task/inspect")
    dispatcher._run_reviewer_and_gate(t_id, WorktreeManager.inspect_changes(wt), "merge")
    snap_task = engine.get_task(t_id)
    assert snap_task["status"] == "waiting_for_approval"

    # Mutate working tree on disk after snapshot was bound: inspect_task_content must still read bound snapshot
    (wt / "result.txt").write_text("mutated-on-disk\n", encoding="utf-8")

    ok_diff, diff_out = WorktreeManager.inspect_task_content(snap_task, mode="diff", file_path="result.txt", max_chars=200)
    assert ok_diff and isinstance(diff_out, dict)
    assert "+line2" in diff_out["diff"] and "mutated-on-disk" not in diff_out["diff"]
    assert "result.txt" in diff_out["changed_files"]

    ok_file, file_out = WorktreeManager.inspect_task_content(
        snap_task, mode="file", file_path="result.txt", start_line=2, end_line=3,
    )
    assert ok_file and isinstance(file_out, dict)
    assert file_out["content"] == "line2\nline3\n" and file_out["total_lines"] == 3

    # Reject path traversal, absolute paths, symlinks, and missing files
    for bad_path in ("../secret.txt", "/etc/passwd", "a/../result.txt", "escape.link", "missing.txt"):
        ok_bad, _ = WorktreeManager.inspect_task_content(snap_task, mode="file", file_path=bad_path)
        assert not ok_bad, bad_path

    # Verify HTTP GET /tasks/{tid}/inspect endpoint in daemon.py
    state = daemon.DaemonState(engine, dispatcher, Mock(), "127.0.0.1", 18923)
    handler_cls = daemon.make_handler(state)
    h = object.__new__(handler_cls)
    h.path = f"/tasks/{t_id}/inspect?mode=file&file_path=result.txt&start_line=1&end_line=1"
    h.client_address = ("127.0.0.1", 0)
    h.headers = {"Content-Length": "0"}
    h.rfile, h.wfile = io.BytesIO(), io.BytesIO()
    codes = []
    h.send_response = lambda code, *_: codes.append(int(code))
    h.send_header = lambda *_: None
    h.end_headers = lambda: None
    h.do_GET()
    assert codes == [200]
    assert json.loads(h.wfile.getvalue())["content"] == "line1\n"


def test_p1_contract_violation_blocks_merge_even_after_max_rework(running_review_task):
    engine, dispatcher, _, repo, wt = running_review_task
    (wt / "forbidden.txt").write_text("out of bounds\n")
    changes = WorktreeManager.inspect_changes(wt)
    task = engine.start_cli_task(
        "p", str(repo), sandbox="workspace-write", auto_review=False,
        allowed_paths=["result.txt"], forbidden_paths=["forbidden.txt"],
    )
    tid = task["task_id"]
    engine.mark_cli_running(tid, worktree_path=str(wt), worktree_branch="task/c")
    # Simulate reaching max_auto_rework and entering waiting_for_approval
    dispatcher._run_reviewer_and_gate(tid, changes, "merge")
    engine.mark_cli_running(tid, worktree_path=str(wt), worktree_branch="task/c")
    dispatcher._run_reviewer_and_gate(tid, changes, "merge")
    engine.mark_cli_running(tid, worktree_path=str(wt), worktree_branch="task/c")
    dispatcher._run_reviewer_and_gate(tid, changes, "merge")
    snap = engine.get_task(tid)
    assert snap["status"] == "waiting_for_approval"
    assert snap["rework_count"] == 2
    aid = snap["approval"]["approval_id"]

    # Even trusted human Approve must refuse to merge contract-violating changes
    ok, err = dispatcher.resolve_approval(tid, aid, "approve", "localhost_web_ui", trusted=True)
    assert not ok and "违反施工契约，禁止合入" in str(err)
    assert not (repo / "forbidden.txt").exists()
    assert engine.get_task(tid)["status"] == "waiting_for_approval"


def test_p2_noop_write_task_still_runs_explicit_verify_commands(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout
    git("init")
    (repo / "base.txt").write_text("base\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init")

    noop_cli = tmp_path / "noop_cli.py"
    noop_cli.write_text(
        f"#!{sys.executable}\n"
        "import json\n"
        "print(json.dumps({'thread_id': 'noop-thread'}), flush=True)\n"
        "print(json.dumps({'type': 'result', 'result': 'no files changed'}), flush=True)\n"
    )
    noop_cli.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(noop_cli))

    marker = tmp_path / "verified.txt"
    pass_cmd = [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')"]
    fail_cmd = [sys.executable, "-c", "import sys; sys.exit(1)"]
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({"review_policy": {"repo_verify_commands": {
        str(repo.resolve()): [pass_cmd, fail_cmd],
    }}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))

    engine = TaskEngine("test")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees", max_workers=1)
    try:
        # 1. Passing explicit verify_commands on no-diff write task executes verification and completes
        t1 = engine.start_cli_task("noop-pass", str(repo), sandbox="workspace-write",
                                   auto_review=False, verify_commands=[pass_cmd])
        dispatcher.poll_and_dispatch()
        ok1, res1 = engine.wait_for_task(t1["task_id"], timeout_sec=5)
        assert ok1 and not res1["timed_out"]
        assert res1["task"]["status"] == "completed"
        assert marker.exists() and res1["task"]["ai_review"]["host_verification"]["all_passed"] is True

        # 2. Failing explicit verify_commands on no-diff write task escalates instead of completing
        t2 = engine.start_cli_task("noop-fail", str(repo), sandbox="workspace-write",
                                   auto_review=False, verify_commands=[fail_cmd])
        dispatcher.poll_and_dispatch()
        ok2, res2 = engine.wait_for_task(t2["task_id"], timeout_sec=5)
        assert ok2 and not res2["timed_out"]
        assert res2["task"]["status"] == "waiting_for_approval"
        assert res2["task"]["ai_review"]["host_verification"]["all_passed"] is False
    finally:
        dispatcher.shutdown()
