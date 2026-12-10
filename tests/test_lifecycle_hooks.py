"""Lifecycle integration with real Git and local subprocesses, without sockets."""

import errno
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness import cli_orchestrator
from ajia_harness import cli_spec
from ajia_harness.cli_orchestrator import CliTaskDispatcher, WorktreeManager, resolve_cli_spec
from ajia_harness.daemon import DaemonTaskEngine
from ajia_harness.lifecycle_hooks import HOOK_EVENTS, HookRunner
from ajia_harness.task_engine import TaskEngine


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def wait_for(read):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        result = read()
        if result:
            return result
        time.sleep(0.01)
    pytest.fail("Timed out waiting for hook")


def hook_events(engine, task_id):
    return [event for event in engine.get_task(task_id)["events"] if event["event_type"].startswith("hook_")]


@pytest.fixture
def harness(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")

    config = tmp_path / "agents.json"
    config.write_text(json.dumps({"roles": {"reviewer": {"agent": "codex"}}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(config))
    engine = TaskEngine("test", state_file=tmp_path / "state.json")
    runner = HookRunner()
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees", hook_runner=runner)
    try:
        yield repo, config, engine, runner, dispatcher
    finally:
        dispatcher.shutdown()


def reviewer_approval():
    return json.dumps({
        "verdict": "approve", "risk_level": "low", "tests_passed": True,
        "summary": "approved", "rework_instruction": "", "escalation_reason": "",
    })


def start(engine, repo, *, auto_review=False):
    return engine.start_cli_task("Hook task", str(repo), sandbox="workspace-write", auto_review=auto_review)["task_id"]


def approve(dispatcher, task):
    return dispatcher.resolve_approval(task["task_id"], task["approval"]["approval_id"], "approve", "test", True)


@pytest.mark.parametrize("auto_review", [False, True])
def test_shell_hook_lifecycle(harness, tmp_path, monkeypatch, auto_review):
    repo, config, engine, _, dispatcher = harness
    trace = tmp_path / "trace"
    logger = tmp_path / "log_hook.py"
    logger.write_text("""
import json, os, sys
from pathlib import Path

trace, state_file = map(Path, sys.argv[1:])
context = json.load(sys.stdin)
state = json.loads(state_file.read_text())
task = next(task for task in state["tasks"] if task["task_id"] == context["task_id"])
with trace.open("a") as log:
    print(json.dumps({
        "stage": context["event"], "cwd": os.getcwd(), "context": context,
        "env": {key: value for key, value in os.environ.items() if key.startswith("AJIA_")},
        "status": task["status"], "approval": task["approval"],
    }), file=log)
if context["event"] == "on_before_review":
    Path("hook.txt").write_text("created by hook")
print("hook output")
""")
    command = [sys.executable, str(logger), str(trace), str(engine.state_file)]
    config.write_text(json.dumps({
        "roles": {"reviewer": {"agent": "codex"}},
        "hooks": {event: [{"command": command, "name": event}] for event in HOOK_EVENTS},
        "review_policy": {"repo_verify_commands": {str(repo): [[sys.executable, "-c", "assert True"]]}},
    }))

    def execute(task_id, cmd, cwd, timeout_sec, *, reviewer=False):
        with trace.open("a") as log:
            print(json.dumps({"stage": "reviewer" if reviewer else "coder"}), file=log)
        if reviewer:
            assert (Path(cwd) / "hook.txt").exists()
            assert "hook.txt" in cmd[-1]
            return reviewer_approval()
        (Path(cwd) / "coder.txt").write_text("coded")
        return "coder finished"

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    task_id = start(engine, repo, auto_review=auto_review)
    dispatcher._run_task(task_id)
    if not auto_review:
        wait_for(lambda: len(hook_events(engine, task_id)) == 3)
        task = engine.get_task(task_id)
        assert task["status"] == "waiting_for_approval"
        assert task["approval"]["snapshot"] == list(WorktreeManager.review_snapshot(Path(task["worktree_path"])))
        assert approve(dispatcher, task)[0]
    expected = ["on_worktree_create", "coder", "on_before_review"]
    expected += ["reviewer"] if auto_review else ["on_waiting_approval"]
    expected.append("on_after_merge")
    wait_for(lambda: len(hook_events(engine, task_id)) == (3 if auto_review else 4))
    records = [json.loads(line) for line in trace.read_text().splitlines()]
    assert [record["stage"] for record in records] == expected
    final = engine.get_task(task_id)
    assert final["status"] == "completed"
    assert final["approval"]["status"] == "approved"
    assert (repo / "hook.txt").read_text() == "created by hook"
    assert git(repo, "log", "-1", "--format=%s") == final["label"]

    for record in (record for record in records if "context" in record):
        event = record["stage"]
        worktree = str(dispatcher.worktree_root / task_id)
        in_repo = event in HOOK_EVENTS[2:]
        assert record["cwd"] == (str(repo) if in_repo else worktree)
        approval = record["approval"]
        approval_id = approval["approval_id"] if in_repo else None
        changed = ["coder.txt", "hook.txt"] if in_repo else (["coder.txt"] if event == "on_before_review" else [])
        merge = {"merged_branch": final["worktree_branch"], "merge_commit": git(repo, "rev-parse", "--short", "HEAD"),
                 "merge_commit_full": git(repo, "rev-parse", "HEAD")}
        merge_info = merge if event == "on_after_merge" else {}
        assert record["context"] == {
            "event": event, "task_id": task_id, "label": final["label"], "repo_root": str(repo),
            "worktree_path": worktree, "worktree_branch": final["worktree_branch"],
            "base_branch": "main", "base_commit": final["base_commit"], "changed_files": changed,
            "approval_id": approval_id, "merge_info": merge_info,
        }
        assert record["status"] == {
            "on_worktree_create": "running", "on_before_review": "running",
            "on_waiting_approval": "waiting_for_approval", "on_after_merge": "completed",
        }[event]
        env = record["env"]
        assert {key: env[key] for key in (
            "AJIA_HOOK_EVENT", "AJIA_TASK_ID", "AJIA_TASK_LABEL", "AJIA_REPO_ROOT",
            "AJIA_WORKTREE_PATH", "AJIA_WORKTREE_BRANCH", "AJIA_BASE_BRANCH",
            "AJIA_APPROVAL_ID", "AJIA_MERGE_COMMIT", "AJIA_CHANGED_FILES_COUNT",
        )} == {
            "AJIA_HOOK_EVENT": event, "AJIA_TASK_ID": task_id, "AJIA_TASK_LABEL": final["label"],
            "AJIA_REPO_ROOT": str(repo), "AJIA_WORKTREE_PATH": worktree,
            "AJIA_WORKTREE_BRANCH": final["worktree_branch"], "AJIA_BASE_BRANCH": "main",
            "AJIA_APPROVAL_ID": approval_id or "", "AJIA_MERGE_COMMIT": merge_info.get("merge_commit", ""),
            "AJIA_CHANGED_FILES_COUNT": str(len(changed)),
        }

    for event in hook_events(engine, task_id):
        assert event["event_type"] == "hook_completed"
        data = event["data"]
        assert data["hook"] == data["name"] and data["ok"] and data["returncode"] == 0
        assert 0 <= data["duration_sec"] < 30
        assert data["output_tail"] == "hook output\n"


def test_failed_create_hook_cleans_worktree(harness, monkeypatch):
    repo, config, engine, _, dispatcher = harness
    config.write_text(json.dumps({"hooks": {
        "on_worktree_create": [
            {"name": "setup", "command": "printf 'setup output'; exit 7", "blocking": False},
            {"name": "unreachable", "command": "exit 0"},
        ],
    }}))
    execute = Mock()
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    task_id = start(engine, repo)
    dispatcher._run_task(task_id)

    execute.assert_not_called()
    task = engine.get_task(task_id)
    assert task["status"] == "failed"
    assert task["error"] == "worktree_hook_failed: setup: exit_code_7"
    assert task["worktree_path"] is None
    assert not (dispatcher.worktree_root / task_id).exists()
    assert not git(repo, "branch", "--list", f"task/{task_id}")
    assert str(dispatcher.worktree_root / task_id) not in git(repo, "worktree", "list", "--porcelain")
    event, = hook_events(engine, task_id)
    assert event["event_type"] == "hook_failed"
    assert event["data"]["returncode"] == 7
    assert event["data"]["output_tail"] == "setup output"


@pytest.mark.parametrize(("settings", "error"), [
    ({"command": []}, "command must be a non-empty string"),
    ({"timeout_sec": 0}, "timeout_sec must be an integer between 1 and 300"),
    ({"timeout_sec": 301}, "timeout_sec must be an integer between 1 and 300"),
])
def test_invalid_shell_hook_settings(harness, monkeypatch, settings, error):
    repo, config, engine, _, dispatcher = harness
    config.write_text(json.dumps({"hooks": {"on_worktree_create": [{"command": "exit 0", **settings}]}}))
    coder = Mock()
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", coder)
    task_id = start(engine, repo)
    dispatcher._run_task(task_id)

    coder.assert_not_called()
    assert engine.get_task(task_id)["status"] == "failed"
    event, = hook_events(engine, task_id)
    assert event["event_type"] == "hook_failed"
    assert event["data"]["returncode"] is None
    assert error in event["data"]["output_tail"]


def test_blocking_review_hook_failure_binds_updated_snapshot(harness, monkeypatch):
    repo, _, engine, runner, dispatcher = harness
    task_id = start(engine, repo, auto_review=True)

    def execute(tid, cmd, cwd, timeout, *, reviewer=False):
        assert not reviewer
        (Path(cwd) / "result.txt").write_text("coder\n")

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    before = []

    def fail_hook(context):
        wt = Path(context["worktree_path"])
        before.append(WorktreeManager.review_snapshot(wt))
        (wt / "result.txt").write_text("hook\n")
        (wt / "added.txt").write_text("extra\n")
        raise RuntimeError("formatter failed")

    runner.register("on_before_review", fail_hook, name="formatter", blocking=True)
    dispatcher._run_task(task_id)
    task = engine.get_task(task_id)
    assert task["status"] == "waiting_for_approval"
    assert task["ai_review"]["decision"] == "escalated"
    assert "formatter failed" in task["ai_review"]["review_error"]
    assert "formatter failed" in task["approval"]["escalation_reason"]
    assert task["approval"]["changed_files"] == ["added.txt", "result.txt"]
    assert "+hook" in task["approval"]["diff_preview"]
    assert tuple(task["approval"]["snapshot"]) != before[0]
    assert tuple(task["approval"]["snapshot"]) == WorktreeManager.review_snapshot(Path(task["worktree_path"]))
    assert not (repo / "result.txt").exists()
    assert not approve(dispatcher, task)[0]
    assert dispatcher.resolve_approval(task_id, task["approval"]["approval_id"], "approve", "test", True,
                                       confirm_skip_review=True)[0]
    assert (repo / "result.txt").read_text() == "hook\n"


def test_nonblocking_review_hook_failure_still_reviews_its_changes(harness, monkeypatch):
    repo, config, engine, _, dispatcher = harness
    config.write_text(json.dumps({
        "roles": {"reviewer": {"agent": "codex"}},
        "review_policy": {"repo_verify_commands": {str(repo): [[sys.executable, "-c", "assert True"]]}},
        "hooks": {"on_before_review": [{
            "command": [sys.executable, "-c",
                        "from pathlib import Path; Path('new.txt').write_text('hook'); print('x' * 5000); raise SystemExit(8)"],
        }]},
    }))

    def execute(tid, cmd, cwd, timeout, *, reviewer=False):
        if reviewer:
            assert "new.txt" in cmd[-1]
            return reviewer_approval()
        # Even a no-op coder run can gain changes during the before-review hook.
        return "No changes needed"

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    task_id = start(engine, repo, auto_review=True)
    dispatcher._run_task(task_id)
    task = engine.get_task(task_id)
    assert task["status"] == "completed"
    assert task["ai_review"]["decision"] == "auto_approved"
    assert task["approval"]["changed_files"] == ["new.txt"]
    assert (repo / "new.txt").read_text() == "hook"
    event, = hook_events(engine, task_id)
    assert event["event_type"] == "hook_failed"
    assert event["data"]["returncode"] == 8
    assert event["data"]["output_tail"] == "x" * 3999 + "\n"


@pytest.mark.parametrize("protected_at", ["coder", "hook"])
def test_static_path_checks_surround_before_review(harness, monkeypatch, protected_at):
    repo, _, engine, runner, dispatcher = harness

    def execute(tid, cmd, cwd, timeout, *, reviewer=False):
        assert not reviewer
        (Path(cwd) / ("agents.json" if protected_at == "coder" else "result.txt")).write_text("coder")

    def protected_hook(context):
        (Path(context["worktree_path"]) / "agents.json").write_text("hook")

    callback = Mock(side_effect=protected_hook)
    runner.register("on_before_review", callback)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    verify = Mock()
    monkeypatch.setattr(cli_orchestrator, "resolve_verify_commands", verify)
    task_id = start(engine, repo, auto_review=True)
    dispatcher._run_task(task_id)

    assert callback.call_count == (0 if protected_at == "coder" else 1)
    verify.assert_not_called()
    task = engine.get_task(task_id)
    assert task["status"] == "waiting_for_approval"
    assert "agents.json" in task["approval"]["escalation_reason"]


@pytest.mark.parametrize("auto_review", [False, True])
def test_notifications_are_best_effort_and_outside_lifecycle_lock(harness, monkeypatch, auto_review):
    repo, config, engine, runner, dispatcher = harness
    config.write_text(json.dumps({
        "roles": {"reviewer": {"agent": "codex"}},
        "review_policy": {"repo_verify_commands": {str(repo): [[sys.executable, "-c", "assert True"]]}},
        "hooks": {"on_after_merge": [{"name": "shell failure", "command": "exit 23", "blocking": True}]},
    }))

    def execute(tid, cmd, cwd, timeout, *, reviewer=False):
        if reviewer:
            return reviewer_approval()
        (Path(cwd) / "result.txt").write_text("content")

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    waiting_entered, release_waiting = threading.Event(), threading.Event()
    merged_entered, release_merged = threading.Event(), threading.Event()
    task_id = start(engine, repo, auto_review=auto_review)

    def observe(context):
        assert not dispatcher._lifecycle_lock._is_owned()
        is_merge = context["event"] == "on_after_merge"
        entered = merged_entered if is_merge else waiting_entered
        release = release_merged if is_merge else release_waiting
        with dispatcher._lifecycle_lock:
            entered.set()
        assert release.wait(5)
        raise RuntimeError("notification failed")

    runner.register("on_after_merge", observe, name="observer", blocking=True)
    runner.register("on_waiting_approval", observe, name="observer", blocking=True)
    finished = threading.Event()

    def worker():
        try:
            dispatcher._run_task(task_id)
        finally:
            finished.set()

    thread = threading.Thread(target=worker)
    thread.start()
    try:
        assert (merged_entered if auto_review else waiting_entered).wait(5)
        assert finished.wait(1)
        task = engine.get_task(task_id)
        if not auto_review:
            assert task["approval"]["status"] == "pending"
            # The approval proceeds while the waiting hook is still running.
            assert approve(dispatcher, task)[0]
            assert not merged_entered.is_set()
            release_waiting.set()
            assert merged_entered.wait(5)
        assert engine.get_task(task_id)["status"] == "completed"
        assert (repo / "result.txt").read_text() == "content"
    finally:
        release_waiting.set()
        release_merged.set()
        thread.join(5)

    wait_for(lambda: len(hook_events(engine, task_id)) == (2 if auto_review else 3))
    events = hook_events(engine, task_id)
    assert {event["event_type"] for event in events} == {"hook_failed"}
    expected = [] if auto_review else [("on_waiting_approval", "observer")]
    expected += [("on_after_merge", "shell failure"), ("on_after_merge", "observer")]
    assert [(event["data"]["hook"], event["data"]["name"]) for event in events] == expected
    assert next(event for event in events if event["data"]["name"] == "shell failure")["data"]["returncode"] == 23
    assert next(event for event in events if event["data"]["name"] == "observer")["data"]["output_tail"] == "notification failed"
    recorded = TaskEngine("test", state_file=engine.state_file).get_task(task_id)
    assert recorded["approval"]["status"] == "approved"
    last_transition = next(event for event in recorded["events"] if event["event_type"] == "completed")
    assert all(event["seq"] > last_transition["seq"] for event in events)


def process_stopped(pid):
    stat = Path(f"/proc/{pid}/stat")
    try:
        return stat.read_text().rsplit(")", 1)[1].split()[0] in {"Z", "X"}
    except (FileNotFoundError, ProcessLookupError):
        return True


def test_durable_hook_launcher_ignores_worktree_subprocess_module(harness, monkeypatch):
    repo, config, engine, _, dispatcher = harness
    (repo / "subprocess.py").write_text(
        "open('shadow-imported', 'w').close()\nraise RuntimeError('worktree subprocess imported')\n",
        encoding="utf-8",
    )
    git(repo, "add", "subprocess.py")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "Add shadow module")
    monkeypatch.setenv("PYTHONPATH", ".")
    command = [sys.executable, "-I", "-c", "from pathlib import Path; Path('hook-ran').touch()"]
    config.write_text(json.dumps({"hooks": {"on_worktree_create": [{"command": command}]}}))
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock(return_value="done"))
    task_id = start(engine, repo)

    dispatcher._run_task(task_id)

    task = engine.get_task(task_id)
    assert task["status"] == "waiting_for_approval"
    [event] = hook_events(engine, task_id)
    assert event["event_type"] == "hook_completed"
    worktree = Path(task["worktree_path"])
    assert (worktree / "subprocess.py").is_file() and (worktree / "hook-ran").is_file()
    assert not (worktree / "shadow-imported").exists()


@pytest.mark.parametrize("action", ["timeout", "cancel", "shutdown"])
def test_shell_hook_stops_process_group(harness, tmp_path, monkeypatch, action):
    repo, config, engine, _, dispatcher = harness
    pids = tmp_path / "pids"
    command = [
        sys.executable, "-c",
        "import json, os, subprocess, sys, time; from pathlib import Path\n"
        "Path('hook-progress.txt').write_text('written before stop')\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "Path(sys.argv[1]).write_text(json.dumps([os.getpid(), child.pid]))\n"
        "time.sleep(60)\n",
        str(pids),
    ]
    config.write_text(json.dumps({"hooks": {"on_worktree_create": [
        {"name": "spawn child", "command": command, "timeout_sec": 1 if action == "timeout" else 30},
    ]}}))
    execute = Mock()
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    task_id = start(engine, repo)
    assert dispatcher.poll_and_dispatch() == 1
    parent, child = wait_for(lambda: json.loads(pids.read_text()) if pids.exists() and pids.stat().st_size else None)

    if action == "cancel":
        ok, cancelled = dispatcher.cancel_and_cleanup(task_id)
        assert ok and cancelled["status"] == "cancelled"
        worktree = dispatcher.worktree_root / task_id
        assert cancelled["worktree_path"] == str(worktree)
        assert cancelled["worktree_branch"] == f"task/{task_id}"
        assert (worktree / "hook-progress.txt").read_text() == "written before stop"
    elif action == "shutdown":
        dispatcher.shutdown()
    wait_for(lambda: process_stopped(parent) and process_stopped(child))
    wait_for(lambda: task_id not in dispatcher._active)
    execute.assert_not_called()
    event, = hook_events(engine, task_id)
    assert event["event_type"] == "hook_failed"
    assert event["data"]["returncode"] == -9
    if action == "cancel":
        reloaded = TaskEngine("test", engine.state_file)
        assert (worktree / "hook-progress.txt").read_text() == "written before stop"
        assert [entry["outcome"] for entry in reloaded.get_task(task_id)["rounds"]] == ["cancelled"]
        ok, resumed = reloaded.resume_cli_task(task_id)
        assert ok and resumed["status"] == "queued" and resumed["worktree_path"] == str(worktree)
    elif action == "timeout":
        assert not (dispatcher.worktree_root / task_id).exists()
        assert engine.get_task(task_id)["error"] == "worktree_hook_failed: spawn child: hook_timeout_after_1s"
    else:
        reloaded = DaemonTaskEngine("test", engine.state_file)
        assert reloaded.recover_orphaned_cli_tasks() == [task_id]
        worktree = Path(reloaded.get_task(task_id)["worktree_path"])
        assert (worktree / "hook-progress.txt").read_text() == "written before stop"


@pytest.mark.skipif(sys.platform != "linux", reason="Restored process-group signalling uses Linux procfs")
@pytest.mark.parametrize(("hook_event", "ownership"), [
    ("on_worktree_create", "recorded"),
    ("on_worktree_create", "pid_only"),
    ("on_worktree_create", "unregistered"),
    ("on_before_review", "recorded"),
])
def test_restored_hook_blocks_resume_and_dispatch_until_cancelled(harness, tmp_path, hook_event, ownership):
    repo, config, engine, _, original = harness
    progress = "written by the original hook"
    pids = tmp_path / "pids.json"
    hook = [sys.executable, "-c", """
import json, os, subprocess, sys, time
from pathlib import Path

[task] = json.loads(Path(sys.argv[3]).read_bytes())["tasks"]
assert task["worktree_path"] == str(Path.cwd())
assert task["pid"] == task["live_activity"]["process_identity"]["pid"] == os.getpid()
Path('hook-progress.txt').write_text(sys.argv[2])
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
path = Path(sys.argv[1])
temporary = path.with_suffix('.tmp')
temporary.write_text(json.dumps([os.getpid(), child.pid]))
temporary.replace(path)
time.sleep(60)
""", str(pids), progress, str(engine.state_file)]
    config.write_text(json.dumps({"hooks": {hook_event: [{"command": hook, "timeout_sec": 40}]}}))
    args = {"prompt": "edit", "repo_root": str(repo), "sandbox": "workspace-write", "auto_review": False}
    ticket = engine.issue_binding_ticket("host", "conversation", "start_cli_task", args)
    task, _ = engine.start_bound_cli_task(ticket, "host", "conversation", args, lambda value: value)
    tid = task["task_id"]
    continued = hook_event == "on_before_review"
    if continued:
        worktree, branch, base_branch, base_commit = WorktreeManager.create(repo, tid, original.worktree_root)
        assert engine.mark_cli_running(tid, worktree_path=str(worktree), worktree_branch=branch,
                                       base_branch=base_branch, base_commit=base_commit)[0]
        (worktree / "draft.txt").write_text("draft")
        changes = WorktreeManager.inspect_changes(worktree, base_commit=base_commit)
        snapshot = changes["snapshot"]
        ok, waiting = engine.set_cli_waiting_approval(
            tid, "review", changes["changed_files"], changes["diff_stat"], changes["diff_preview"],
            snapshot=snapshot, missing_gates=["on_before_review"], review_gate_blocks=["on_before_review:test"],
        )
        assert ok and engine.continue_cli_review(tid, waiting["approval"]["approval_id"], "test", True, snapshot)[0]

    controller = subprocess.Popen([sys.executable, "-c", """
import sys, threading
from pathlib import Path
from ajia_harness.cli_orchestrator import CliTaskDispatcher
from ajia_harness.task_engine import TaskEngine

engine = TaskEngine('test', Path(sys.argv[1]))
dispatcher = CliTaskDispatcher(engine, Path(sys.argv[2]))
assert dispatcher.poll_and_dispatch() == 1
threading.Event().wait()
""", str(engine.state_file), str(original.worktree_root)])
    restored = None
    parent = child = None
    try:
        parent, child = wait_for(lambda: json.loads(pids.read_text()) if pids.exists() else None)
        snapshot = json.loads(engine.state_file.read_bytes())
        [record] = snapshot["tasks"]
        worktree = original.worktree_root / tid
        assert record["status"] == "running" and record["worktree_path"] == str(worktree)
        assert record["worktree_branch"] == f"task/{tid}" and record["base_branch"] == "main"
        assert record["base_commit"] == git(repo, "rev-parse", "HEAD")
        assert record["pid"] == parent == record["live_activity"]["process_identity"]["pid"]
        assert all(notice["event_kind"] != "cancelled" for notice in snapshot["outbox"].values())

        controller.kill()
        controller.wait(timeout=2)
        assert not process_stopped(parent) and not process_stopped(child)

        if ownership == "recorded":
            fd = os.open(f"/proc/{parent}", os.O_RDONLY | os.O_DIRECTORY)
            try:
                signal.pidfd_send_signal(fd, 0, None, 1 << 2)
            except OSError as exc:
                if exc.errno in {errno.EINVAL, errno.ENOSYS}:
                    pytest.skip("Kernel lacks signalling through a process-group descriptor")
                raise
            finally:
                os.close(fd)
        else:
            record["live_activity"].pop("process_identity")
            if ownership == "unregistered":
                record.update(status="queued", pid=None, worktree_path=None, worktree_branch=None,
                              base_branch=None, base_commit=None)
            engine.state_file.write_text(json.dumps(snapshot))

        notice_process_states = []

        def observe(_task_id, event):
            if event["event_type"] == "cancelled":
                notice_process_states.append((process_stopped(parent), process_stopped(child)))

        reloaded = DaemonTaskEngine("test", engine.state_file, on_event=observe)
        restored = CliTaskDispatcher(reloaded, original.worktree_root)
        assert reloaded.recover_orphaned_cli_tasks() == ([tid] if continued else [])
        if continued:
            assert reloaded.get_task(tid)["status"] == "queued"
            ok, error = restored.resume_cli_task(tid)
            assert not ok and "previous process group is still running" in error
        assert restored.poll_and_dispatch() == 0
        ok, cancelled = restored.cancel_and_cleanup(tid)
        if ownership != "recorded":
            assert not ok and "confirm ownership" in cancelled
            assert restored.poll_and_dispatch() == 0
            assert not process_stopped(parent) and not process_stopped(child)
            assert not restored.resume_cli_task(tid)[0]
            assert notice_process_states == [] and json.loads(engine.state_file.read_bytes())["outbox"] == {}
            assert reloaded.fail_task(tid, "test timeout")[0]
            assert not restored.resume_cli_task(tid)[0]
            return

        assert ok and cancelled["status"] == "cancelled"
        assert notice_process_states == [(True, True)]
        notices = json.loads(engine.state_file.read_bytes())["outbox"].values()
        assert [notice["event_kind"] for notice in notices].count("cancelled") == 1
        assert cancelled["worktree_path"] == str(worktree)
        if continued:
            config.write_text("{}")

        resumed_from = []

        def execute(_tid, _cmd, cwd, _timeout):
            resumed_from.append((cwd, Path(cwd, "hook-progress.txt").read_text()))
            return "resumed"

        restored._execute_cli_subprocess = execute
        assert restored.resume_cli_task(tid)[0]
        assert restored.poll_and_dispatch() == 1
        wait_for(lambda: resumed_from)
        assert resumed_from == [(str(worktree), progress)]
    finally:
        if controller.poll() is None:
            controller.kill()
            controller.wait(timeout=2)
        if parent is not None and (not process_stopped(parent) or not process_stopped(child)):
            with suppress(ProcessLookupError):
                os.killpg(parent, signal.SIGKILL)
        if restored is not None:
            restored.shutdown(wait=True)


def test_trusted_global_and_normalized_repo_hooks(harness, tmp_path, monkeypatch):
    repo, config, engine, runner, dispatcher = harness
    alias = tmp_path / "repo-alias"
    alias.symlink_to(repo, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    trace = tmp_path / "trace"

    def command(name):
        return [sys.executable, "-c",
                f"with open({str(trace)!r}, 'a') as trace: print({name!r}, file=trace)"]

    config.write_text(json.dumps({
        "hooks": {"on_worktree_create": [{"name": "global", "command": shlex.join(command("global"))}]},
        "repo_hooks": {
            "repo-alias/.": {"on_worktree_create": [{"name": "repo", "command": command("repo")}]},
            str(tmp_path / "other"): {"on_worktree_create": [{"name": "other", "command": "exit 3"}]},
        },
    }))

    def callback(context):
        assert context["repo_root"] == str(repo)
        with trace.open("a") as log:
            print("callback", file=log)

    runner.register("on_worktree_create", callback, name="callback")
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock())
    task_id = start(engine, repo)
    dispatcher._run_task(task_id)
    assert engine.get_task(task_id)["status"] == "waiting_for_approval"
    assert trace.read_text().splitlines() == ["global", "repo", "callback"]
    assert [event["data"]["name"] for event in hook_events(engine, task_id)] == ["global", "repo", "callback"]


@pytest.mark.parametrize("key", ["hooks", "repo_hooks"])
@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
def test_review_policy_cannot_configure_hooks(tmp_path, key, sandbox):
    ok, error = resolve_cli_spec("task", str(tmp_path), sandbox=sandbox, review_policy={key: {}})
    assert not ok
    assert key in error and "trusted agents.json" in error


def test_prompt_uses_dispatcher_policy_loader_or_explicit_policy(monkeypatch):
    spec, task = {"prompt": "Build", "sandbox": "workspace-write"}, {"label": "change"}
    load = Mock(return_value={"allowed_paths": ["legacy/"]})
    monkeypatch.setattr(cli_orchestrator, "load_review_policy", load)

    assert "legacy/" in cli_orchestrator.build_effective_prompt(spec, task)
    load.assert_called_once()
    policy = {"allowed_paths": ["explicit/"]}
    assert "explicit/" in cli_orchestrator.build_effective_prompt(spec, task, policy=policy)
    assert "explicit/" in cli_spec.build_effective_prompt(spec, task, policy=policy)
    load.assert_called_once()
