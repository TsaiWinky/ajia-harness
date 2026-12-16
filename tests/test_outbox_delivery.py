"""In-memory daemon and MCP coverage for conversation-scoped delivery."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import io
import json
import os
import signal
import stat
import sys
from threading import Barrier
from unittest.mock import Mock
from urllib.parse import urlsplit

import anyio
from mcp import ClientSession
import pytest

from test_approval_api import in_memory_requests
from test_cli_orchestrator import _init_git_repo
from test_hook_scripts import hook, tool_input
from ajia_harness import daemon, server, task_engine
from ajia_harness.cli_orchestrator import CliTaskDispatcher, WorktreeManager
from ajia_harness.task_engine import BINDING_TTL_SEC, OUTBOX_LEASE_SEC, StateCommitError, TaskEngine

CONFIRMATION_DELAY_SEC = 90
NOTICE_STATUS = {
    "ai_auto_rework": ("warn", "自动返工"),
    "waiting_for_approval": ("warn", "待你定夺"),
    "approval_granted": ("ok", "已批准合入"),
    "ai_auto_approved": ("ok", "AI 自动合入"),
    "approval_rejected": ("danger", "已驳回"),
    "approval_expired": ("muted", "审批过期"),
    "completed": ("ok", "已完成"),
    "failed": ("danger", "执行失败"),
    "cancelled": ("muted", "已取消"),
    "review_gate_authorized": ("info", "门禁通过"),
    "rework_requested": ("warn", "人工返工"),
    "round_rolled_back": ("info", "已回退轮次"),
}


def assert_notice_card(entry):
    card = entry["payload"]["notice_card"]
    assert set(card) == {"tone", "status_label", "headline", "summary", "task_title", "task_id", "meta", "created_at"}
    assert (card["tone"], card["status_label"]) == NOTICE_STATUS[entry["event_kind"]]
    assert card["headline"] and 0 < len(card["summary"]) <= 160 and 0 < len(card["task_title"]) <= 72
    assert card["task_id"] == entry["task_id"] and card["meta"].startswith("R")
    assert isinstance(card["created_at"], float) and card["created_at"] == entry["created_at"]
    return card


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Harness:
    def __init__(self, tmp_path):
        self.path = tmp_path / "state.json"
        self.clock = Clock()
        self.events = Mock()
        self.restart()

    def restart(self):
        self.engine = TaskEngine("test", self.path, self.events, delivery_clock=self.clock)
        self.state = daemon.DaemonState(self.engine, Mock(), Mock(), "127.0.0.1", 18923, approval_token="approver")
        self.request = in_memory_requests(self.state)

    def post(self, path, body, headers=None):
        code, response_headers, raw = self.request("POST", path, json.dumps(body).encode(), headers or {})
        if path.startswith(daemon.OUTBOX_PREFIX):
            assert response_headers["Cache-Control"] == "no-store"
        return code, json.loads(raw)

    def delivery(self, action, body, channel="hook"):
        headers = {daemon.DELIVERY_TOKEN_HEADER: self.state.delivery_tokens[channel]}
        return self.post(daemon.OUTBOX_PREFIX + action, body, headers)

    def ticket_request(self, arguments, conversation="A"):
        return {"conversation_id": conversation, "tool_name": "start_cli_task", "arguments": arguments}

    def ticket(self, arguments, conversation="A"):
        status, body = self.delivery("binding-ticket", self.ticket_request(arguments, conversation))
        assert status == 200
        assert body["origin_host_scope"] == self.state.origin_host_scope
        return body["origin_binding_ticket"]

    def start(self, conversation="A", **arguments):
        args = {"prompt": "test", "repo_root": ".", **arguments}
        ticket = self.ticket(args, conversation)
        status, result = self.post("/cli-tasks", dict(args, origin_binding_ticket=ticket, origin_conversation_id=conversation))
        assert status == 201, result
        return result["task"]["task_id"]

    def snapshot(self):
        return json.loads(self.path.read_bytes())

    def entries(self, task_id):
        return [entry for entry in self.snapshot()["outbox"].values() if entry["task_id"] == task_id]

    def claim(self, conversation="A", channel="hook"):
        body = {"conversation_id": conversation} if conversation is not None else {}
        code, result = self.delivery("claim", body, channel)
        assert code == 200, result
        return result["event"]

    @staticmethod
    def notice(event, conversation="A", **fields):
        return {"conversation_id": conversation, "event_id": event["event_id"], **fields}


@pytest.fixture
def harness(tmp_path):
    return Harness(tmp_path)


def test_daemon_refuses_shared_state_before_loading_or_rotating_credentials(tmp_path, monkeypatch, capsys):
    state_path = tmp_path / "state.json"
    state_alias = tmp_path / "state-alias.json"
    state_alias.symlink_to(state_path.name)
    credentials = state_path.with_suffix(".delivery-credentials.json")
    args = ["daemon.py", "--state-file", str(state_path), "--pid-file", str(tmp_path / "daemon.pid"),
            "--log-dir", str(tmp_path / "logs"), "--port", "19001"]
    other_args = ["daemon.py", "--state-file", str(state_alias), "--pid-file", str(tmp_path / "other.pid"),
                  "--log-dir", str(tmp_path / "other-logs"), "--port", "19002"]
    engines = []
    engine_type = daemon.DaemonTaskEngine

    def open_engine(**options):
        engine = engine_type(**options)
        engines.append(engine)
        return engine

    def refuse_second_daemon():
        before = credentials.read_bytes()
        with monkeypatch.context() as nested:
            nested.setattr(sys, "argv", other_args)
            assert daemon.main() == 2
        assert "already using state file" in capsys.readouterr().err
        assert len(engines) == 1
        assert credentials.read_bytes() == before
        assert not (tmp_path / "other.pid").exists()

    def serving():
        # Snapshot replacement must leave the companion lock in force.
        engines[0].start_task()
        refuse_second_daemon()

    first_server = Mock(serve_forever=Mock(side_effect=serving), server_close=Mock(side_effect=refuse_second_daemon))
    next_server = Mock()
    fake_server = Mock(side_effect=[first_server, next_server])
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(daemon, "DaemonTaskEngine", open_engine)
    monkeypatch.setattr(daemon, "ThreadingHTTPServer", fake_server)
    monkeypatch.setattr(daemon.signal, "signal", Mock())
    assert daemon.main() == 0
    before_restart = credentials.read_bytes()
    assert json.loads(before_restart)["daemon_url"] == "http://127.0.0.1:19001"
    fake_server.assert_called_once()
    with pytest.raises(StateCommitError, match="stopped"):
        engines[0].start_task()

    monkeypatch.setattr(sys, "argv", other_args)
    assert daemon.main() == 0
    assert len(engines) == 2 and len(engines[1].list_tasks()) == 1
    assert credentials.read_bytes() != before_restart
    assert fake_server.call_args_list[1].args[0] == ("127.0.0.1", 19002)


def test_daemon_releases_state_lock_if_its_pid_file_cannot_be_written(tmp_path, monkeypatch):
    pid_path = tmp_path / "daemon.pid"
    monkeypatch.setattr(sys, "argv", [
        "daemon.py", "--state-file", str(tmp_path / "state.json"),
        "--pid-file", str(pid_path), "--log-dir", str(tmp_path / "logs"),
    ])
    monkeypatch.setattr(daemon.signal, "signal", Mock())
    first_server, next_server = Mock(), Mock()
    monkeypatch.setattr(daemon, "ThreadingHTTPServer", Mock(side_effect=[first_server, next_server]))
    write = daemon._atomic_write_file

    def fail_pid_file(path, content, mode=None):
        if path == pid_path:
            raise OSError("daemon PID file could not be written")
        write(path, content, mode)

    with monkeypatch.context() as patch:
        patch.setattr(daemon, "_atomic_write_file", fail_pid_file)
        with pytest.raises(OSError, match="PID file"):
            daemon.main()
    first_server.server_close.assert_called_once_with()
    first_server.serve_forever.assert_not_called()
    assert daemon.main() == 0
    next_server.serve_forever.assert_called_once_with()


@pytest.mark.parametrize("failure_on", ["pid", "event"])
def test_worker_reaps_child_before_deregistering_on_storage_error(harness, tmp_path, monkeypatch, failure_on):
    tid = harness.start(sandbox="workspace-write")
    worktree = tmp_path / "task-worktree"
    worktree.mkdir()
    monkeypatch.setattr(WorktreeManager, "create", Mock(return_value=(worktree, "branch", "main", "base")))
    monkeypatch.setattr(WorktreeManager, "sync_worktree_includes", Mock(return_value={"applied": False}))
    from ajia_harness import cli_orchestrator

    command = [sys.executable, "-u", "-c", 'import time; print("{}"); time.sleep(60)']
    monkeypatch.setattr(cli_orchestrator, "build_cli_command", Mock(return_value=command))
    dispatcher = CliTaskDispatcher(harness.engine)
    persist = harness.engine._write_snapshot
    forget = dispatcher._forget_process
    kill_group = Mock(wraps=os.killpg)
    monkeypatch.setattr(os, "killpg", kill_group)
    children = []

    def fail_child_save(snapshot):
        task, = json.loads(snapshot)["tasks"]
        failed = task["pid"] is not None and (
            failure_on == "pid" or task["events"][-1]["event_type"] == "cli_event"
        )
        if failed:
            children.append(dispatcher._procs[tid])
            raise OSError("worker state could not be written")
        persist(snapshot)

    def forget_after_reaping(task_id, proc):
        assert dispatcher._procs[task_id] is proc
        assert proc.returncode == -signal.SIGKILL
        kill_group.assert_called_once_with(proc.pid, signal.SIGKILL)
        with pytest.raises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
        forget(task_id, proc)

    monkeypatch.setattr(harness.engine, "_write_snapshot", fail_child_save)
    monkeypatch.setattr(dispatcher, "_forget_process", forget_after_reaping)
    try:
        dispatcher._run_task(tid)
        child, = children
        assert tid not in dispatcher._procs
        assert harness.engine.get_task(tid)["status"] == "running"
        assert harness.engine.get_task(tid)["pid"] == (child.pid if failure_on == "event" else None)
        assert not harness.entries(tid)
        harness.restart()
        assert harness.engine.recover_orphaned_cli_tasks() == [tid]
        restored = harness.engine.get_task(tid)
        assert restored["status"] == "failed" and restored["pid"] is None
        assert restored["worktree_path"] == str(worktree)
        assert harness.engine.resume_cli_task(tid)[0]
        assert harness.engine.get_task(tid)["status"] == "queued"
    finally:
        dispatcher.shutdown(wait=True)


def test_binding_and_internal_http_authorization(harness):
    args = {"prompt": "edit", "repo_root": ".", "depends_on": ["dependent"], "sandbox": "workspace-write",
            "review_policy": {"auto_merge": False}, "allowed_paths": ["module.py"], "forbidden_paths": ["web/"],
            "handoff_mode": "summary", "acceptance_criteria": ["Check compatibility"]}
    ticket_request = harness.ticket_request(args)
    browser_session = harness.state.create_session()
    for headers in ({}, {"X-Approval-Token": "approver"}, {"Cookie": f"approval_session={browser_session}"}):
        for operation in ("binding-ticket", "claim", "ack", "nack", "accept-notice"):
            assert harness.post(daemon.OUTBOX_PREFIX + operation, ticket_request, headers)[0] == 403
    assert harness.delivery("binding-ticket", ticket_request, "sidecar")[0] == 403
    assert harness.delivery("claim", {})[0] == 400
    assert harness.delivery("binding-ticket", ticket_request | {"tool_name": "get_cli_task"})[0] == 400
    assert harness.delivery("binding-ticket", ticket_request | {"origin_host_scope": "other"})[0] == 400

    ticket = harness.ticket(args)
    payload = dict(args, origin_conversation_id="A", origin_binding_ticket=ticket)
    for changes in ({"origin_binding_ticket": "fake"}, {"origin_conversation_id": "B"},
                    {"prompt": "different"}, {"allowed_paths": ["web/"]}, {"max_runtime_sec": 1234},
                    {"handoff_mode": "none"}, {"acceptance_criteria": []}):
        code, response = harness.post("/cli-tasks", payload | changes)
        assert code == 400 and "binding ticket" in response["error"].lower()
    assert harness.engine.list_tasks() == []
    assert ticket not in harness.path.read_text()
    harness.restart()

    harness.clock.advance(CONFIRMATION_DELAY_SEC)
    code, result = harness.post("/cli-tasks", payload)
    assert code == 201
    tid = result["task"]["task_id"]
    stored, = harness.snapshot()["tasks"]
    assert (stored["origin_conversation_id"], stored["origin_host_scope"]) == ("A", harness.state.origin_host_scope)
    assert stored["cli_spec"]["allowed_paths"] == ["module.py"]
    assert stored["cli_spec"]["handoff_mode"] == "summary" and stored["cli_spec"]["acceptance_criteria"] == args["acceptance_criteria"]
    assert stored["depends_on"] == ["dependent"]
    assert ticket not in harness.path.read_text()
    assert harness.state.dispatcher.poll_and_dispatch.call_count == 1

    harness.restart()
    assert harness.post("/cli-tasks", dict(reversed(list(payload.items())))) == (200, result)
    harness.state.dispatcher.poll_and_dispatch.assert_not_called()
    assert harness.post("/cli-tasks", payload | {"depends_on": []})[0] == 400
    harness.clock.advance(BINDING_TTL_SEC - CONFIRMATION_DELAY_SEC + 1)
    assert harness.post("/cli-tasks", payload)[0] == 400
    assert harness.post("/cli-tasks", {"prompt": "legacy", "origin_conversation_id": "B"})[0] == 201
    unbound = next(task for task in harness.snapshot()["tasks"] if task["task_id"] != tid)
    assert unbound["origin_conversation_id"] is unbound["origin_host_scope"] is None
    assert harness.engine.complete_cli_task(unbound["task_id"])[0]
    assert harness.snapshot()["outbox"] == {}


def test_concurrent_binding_consumption_and_failed_save(harness, monkeypatch):
    args = {"prompt": "same"}
    ticket = harness.ticket(args)
    payload = dict(args, origin_conversation_id="A", origin_binding_ticket=ticket)
    with monkeypatch.context() as patch:
        patch.setattr(task_engine.os, "replace", Mock(side_effect=OSError("commit failed")))
        assert harness.post("/cli-tasks", payload)[0] == 503
    assert harness.engine.list_tasks() == []
    assert all(item["task_id"] is None for item in harness.snapshot()["binding_tickets"].values())
    barrier = Barrier(2)

    def submit():
        barrier.wait(timeout=5)
        return harness.post("/cli-tasks", payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(submit) for _ in range(2)]
        first, second = [result.result(timeout=5) for result in results]
    assert sorted((first[0], second[0])) == [200, 201]
    assert first[1]["task"]["task_id"] == second[1]["task"]["task_id"]


def test_canonical_notices_for_manual_and_automatic_merge(harness, monkeypatch, tmp_path):
    engine = harness.engine
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    tid = harness.start(sandbox="workspace-write", repo_root=str(repo), label="feat(delivery): Inline notice")
    files = ["x", "y", "z"]
    stat = "3 files changed, 84 insertions(+), 29 deletions(-)"
    pending = engine.set_cli_waiting_approval(tid, "edit", files, stat, "diff")[1]
    aid = pending["approval"]["approval_id"]
    assert engine.set_cli_waiting_approval(tid, "edit", files, stat, "diff")[1] == pending

    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees")
    try:
        monkeypatch.setattr(WorktreeManager, "approval_snapshot", Mock(return_value=(True, ("base", "tree"))))
        merge = Mock(side_effect=[(False, "merge conflict"), (True, {"merge_commit": "a8f31c9e010"})])
        monkeypatch.setattr(WorktreeManager, "merge_task", merge)
        monkeypatch.setattr(dispatcher, "_notify_hook", Mock())
        assert dispatcher.resolve_approval(tid, aid, "approve", "B", True) == (False, "merge conflict")
        assert [event["event_kind"] for event in harness.entries(tid)] == ["waiting_for_approval"]
        ok, saved = dispatcher.resolve_approval(tid, aid, "approve", "B", True)
        assert ok
        assert dispatcher.resolve_approval(tid, aid, "approved", "B", True) == (True, saved)
        assert merge.call_count == 2
    finally:
        dispatcher.shutdown()

    auto = harness.start(sandbox="workspace-write")
    assert engine.mark_cli_running(auto)[0]
    assert engine.finalize_ai_auto_approval(auto, "edit", ["x"], "stat", "diff", {}, {"merge_commit": "a8f31c9e010"})[0]
    for task_id, source in ((tid, "approval_granted"), (auto, "ai_auto_approved")):
        event = harness.entries(task_id)[-1]
        seq = next(item["seq"] for item in engine.get_task(task_id)["events"] if item["event_type"] == source)
        assert event["event_id"] == f"v1:{task_id}:{seq}"
        assert event["event_kind"] == source and event["payload"]["merged"] is True
        assert event["origin_conversation_id"] == "A"
        card = assert_notice_card(event)
        assert card["meta"] == "R1 · a8f31c9" and "a8f31c9" in card["summary"]
        assert "diff" not in event["payload"]
        assert "completed" not in [item["event_kind"] for item in harness.entries(task_id)]
    assert len(harness.entries(tid)) == 2
    assert len(harness.entries(auto)) == 1
    waiting = assert_notice_card(harness.entries(tid)[0])
    assert waiting["task_title"] == "Inline notice"
    assert waiting["meta"] == "R1 · +84 / -29 · 3 个文件"


def test_zero_diff_approval_card_describes_the_approval_without_a_merge(harness):
    tid = harness.start(sandbox="workspace-write")
    ok, pending = harness.engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    aid = pending["approval"]["approval_id"]
    assert harness.engine.finalize_cli_approval(tid, aid, "B", True, zero_diff=True)[0]
    entry = harness.entries(tid)[-1]
    assert entry["payload"]["merged"] is False
    card = entry["payload"]["notice_card"]
    assert (card["tone"], card["status_label"], card["meta"]) == ("ok", "已批准", "R1")
    assert card["headline"] == "人工已批准任务"


def test_other_canonical_transitions_and_binding_preservation(harness, monkeypatch):
    monkeypatch.setattr(task_engine.time, "time", harness.clock)
    engine = harness.engine
    tid = harness.start(sandbox="workspace-write")
    engine.record_cli_event(tid, "completed", "arbitrary progress text")
    assert not harness.entries(tid)
    assert engine.mark_cli_running(tid)[0]
    assert engine.auto_rework_cli_task(tid, "revise", changed_files=["x", "y", "z"], ai_review={
        "summary": "\x1b[31m缺少回归覆盖。建议补齐。第三句。\x1b[0m\n详细审查记录",
    })[0]
    gate = engine.set_cli_waiting_approval(
        tid, "edit", ["x"], "stat", "diff", snapshot=("base", "tree"),
        review_gate_blocks=["precheck"], missing_gates=["prechecks"],
    )[1]["approval"]["approval_id"]
    assert engine.continue_cli_review(tid, gate, "B", True, ("base", "tree"))[0]
    aid = engine.set_cli_waiting_approval(tid, "edit", ["x"], "stat", "diff")[1]["approval"]["approval_id"]
    assert engine.rework_cli_task(tid, "revise", aid, source="B", trusted=True)[0]
    assert engine.set_cli_waiting_approval(tid, "edit", ["x"], "stat", "diff")[0]
    assert engine.rollback_cli_task_for_rework(tid, 1, "redo", checkpoint_ref="first")[0]
    assert engine.fail_cli_task(tid, "worker failure " * 20 + "\ntraceback")[0]
    restored = engine.rollback_cli_task_for_approval(
        tid, 1, "edit", changed_files=["x"], diff_stat="stat", diff_preview="diff",
        snapshot=("base", "tree"), checkpoint_ref="first",
    )[1]["approval"]["approval_id"]
    assert engine.submit_approval(tid, restored, "reject", "B", True)[0]
    notices = harness.entries(tid)
    assert [entry["event_kind"] for entry in notices] == [
        "ai_auto_rework", "waiting_for_approval", "review_gate_authorized", "waiting_for_approval",
        "rework_requested", "waiting_for_approval", "round_rolled_back", "failed", "round_rolled_back", "approval_rejected",
    ]
    assert [entry["payload"]["approval_id"] for entry in notices if entry["event_kind"] == "round_rolled_back"] == [None, restored]
    assert all(entry["origin_conversation_id"] == "A" for entry in notices)
    assert len({entry["event_id"] for entry in notices}) == len(notices)
    cards = [assert_notice_card(entry) for entry in notices]
    assert cards[0]["summary"] == "缺少回归覆盖。建议补齐。"
    assert cards[0]["meta"] == "R1 → R2 · 3 个文件"
    assert cards[4]["summary"] == "revise"
    assert cards[7]["summary"].startswith("worker failure") and cards[7]["summary"].endswith("…")
    assert cards[8]["meta"] == "R4 → R1 · 1 个文件"
    for finish, kind in ((engine.complete_cli_task, "completed"), (engine.cancel_task, "cancelled")):
        task_id = harness.start()
        assert finish(task_id)[0]
        assert [entry["event_kind"] for entry in harness.entries(task_id)] == [kind]
        assert_notice_card(harness.entries(task_id)[0])

    task_id = harness.start()
    engine.set_cli_waiting_approval(task_id, "edit", [], "", "")
    harness.clock.advance(engine.cli_approval_ttl_sec + 1)
    assert engine.tick() == 1
    assert [entry["event_kind"] for entry in harness.entries(task_id)] == ["waiting_for_approval", "approval_expired"]
    assert_notice_card(harness.entries(task_id)[-1])


@pytest.mark.parametrize("retain_task", [True, False])
def test_legacy_notice_card_backfill_uses_the_original_event_and_survives_restart(harness, retain_task):
    task_id = harness.start(label="fix: Repair worker")
    assert harness.engine.mark_cli_running(task_id)[0]
    harness.engine.record_cli_event(task_id, "cli_event", "started", thread_id="thread")
    assert harness.engine.fail_cli_task(task_id, "original worker failure")[0]
    claimed = harness.claim()
    notice = harness.notice(claimed, attempt_id=claimed["attempt_id"])
    code, accepted = harness.delivery("accept-notice", notice)
    assert code == 200

    if retain_task:
        assert harness.engine.resume_cli_task(task_id, "retry")[0]
        assert harness.engine.fail_cli_task(task_id, "different failure in a later round")[0]
    else:
        harness.clock.advance(BINDING_TTL_SEC + 1)
        assert [task["task_id"] for task in harness.engine.prune_terminal_tasks()] == [task_id]

    state = harness.snapshot()
    legacy = state["outbox"][claimed["event_id"]]
    del legacy["payload"]["notice_card"], legacy["receipt"]["intent"]["payload"]["notice_card"]
    assert set(legacy["payload"]) == {"version", "status", "round", "approval_id", "checkpoint_round", "merged"}
    harness.path.write_text(json.dumps(state))
    harness.restart()

    code, backfilled = harness.delivery("accept-notice", notice)
    assert code == 200 and backfilled["receipt"] == legacy["receipt"]
    if retain_task:
        assert backfilled["notice_card"] == accepted["notice_card"]
    else:
        assert backfilled["notice_card"] == accepted["notice_card"] | {
            "task_title": "CLI 任务", "summary": "执行因错误终止。",
        }

    harness.restart()
    persisted = harness.path.read_bytes()
    assert harness.delivery("accept-notice", notice) == (200, backfilled)
    assert harness.path.read_bytes() == persisted


@pytest.mark.parametrize("failure", ["file_sync", "replace", "dir_sync", "dir_sync_once"])
def test_atomic_save_recovery_and_delayed_callbacks(harness, monkeypatch, failure):
    tid = harness.start()
    before = harness.path.read_bytes()
    plain = harness.engine.get_task(tid)
    harness.events.reset_mock()
    real_fsync = os.fsync
    should_fail = True

    def fsync(fd):
        nonlocal should_fail
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if should_fail and (directory == failure.startswith("dir_sync")):
            should_fail = failure != "dir_sync_once"
            raise OSError("sync failed")
        real_fsync(fd)

    with monkeypatch.context() as patch:
        if failure == "replace":
            patch.setattr(task_engine.os, "replace", Mock(side_effect=OSError("replace failed")))
        else:
            patch.setattr(task_engine.os, "fsync", fsync)
        if failure == "dir_sync_once":
            assert harness.engine.complete_cli_task(tid)[0]
        else:
            with pytest.raises(StateCommitError):
                harness.engine.complete_cli_task(tid)
            assert harness.engine.get_task(tid) == plain
            harness.events.assert_not_called()

    if failure == "dir_sync":
        assert harness.delivery("claim", {"conversation_id": "A"})[0] == 503
        assert harness.engine.get_task(tid) == plain
        harness.restart()
    elif failure != "dir_sync_once":
        assert harness.path.read_bytes() == before
        assert harness.claim() is None
        assert harness.engine.complete_cli_task(tid)[0]
    event, = harness.entries(tid)
    assert harness.engine.get_task(tid)["status"] == "completed"
    assert event["event_id"] == f"v1:{tid}:2"
    if failure != "dir_sync":
        harness.events.assert_called_once()


def test_old_state_recovery(harness):
    old_task = harness.engine.start_cli_task("old submission", ".")
    old_state = harness.snapshot()
    del old_state["outbox"], old_state["binding_tickets"]
    del old_state["tasks"][0]["origin_conversation_id"], old_state["tasks"][0]["origin_host_scope"]
    harness.path.write_text(json.dumps(old_state))
    harness.restart()
    assert harness.engine.get_task(old_task["task_id"]) == old_task
    assert harness.engine.complete_cli_task(old_task["task_id"])[0]
    stored, = harness.snapshot()["tasks"]
    assert stored["origin_conversation_id"] is stored["origin_host_scope"] is None
    assert harness.snapshot()["outbox"] == {}


def test_task_view_is_detached_from_private_snapshot_after_restart(harness):
    tid = harness.start()
    snapshot = harness.snapshot()
    row, = snapshot["tasks"]
    row["future_field"] = "from another version"
    row["active_cli_round"] = {"prechecks": {}, "usage": {}, "upstream_handoff": {"items": []}}
    harness.path.write_text(json.dumps(snapshot))
    harness.restart()

    task = harness.engine.get_task(tid)
    assert not {"future_field", "origin_conversation_id", "origin_host_scope", "active_cli_round"} & task.keys()
    assert task["active_round_prechecks"] == {} and "active_round_usage" not in task
    task["active_round_upstream_handoff"]["items"].append("changed")
    task["cli_spec"]["prompt"] = "changed"
    task["events"].clear()
    restored = harness.engine.get_task(tid)
    assert restored["active_round_upstream_handoff"] == {"items": []}
    assert restored["cli_spec"] == row["cli_spec"] and restored["events"] == row["events"]


def test_display_notices_requires_loopback_hook_credentials_and_explicit_scope(harness, monkeypatch):
    action = "display-notices"
    path = daemon.OUTBOX_PREFIX + action
    scope = harness.state.origin_host_scope
    body = {"origin_host_scope": scope, "conversation_id": "A"}
    headers = {daemon.DELIVERY_TOKEN_HEADER: harness.state.delivery_tokens["hook"]}
    assert harness.post(path, body)[0] == 403
    assert harness.post(path, body, {"X-Approval-Token": "approver"})[0] == 403
    assert harness.delivery(action, body, "sidecar")[0] == 403
    for invalid in ({"conversation_id": "A"}, {"origin_host_scope": scope},
                    body | {"origin_host_scope": "other"}, body | {"conversation_id": " "}):
        assert harness.delivery(action, invalid)[0] == 400
    assert harness.delivery(action, body) == (200, {"events": []})

    class RemoteHandler(daemon.make_handler(harness.state)):
        def do_POST(self):
            self.client_address = ("192.0.2.1", 0)
            super().do_POST()

    monkeypatch.setattr(daemon, "make_handler", lambda _: RemoteHandler)
    remote_request = in_memory_requests(harness.state)
    assert remote_request("POST", path, json.dumps(body).encode(), headers)[0] == 403


def test_claim_display_notices_is_bounded_scoped_and_durable(harness):
    scope = harness.state.origin_host_scope
    events = []
    for conversation in ("A", "B", "A", "A", "A"):
        tid = harness.start(conversation)
        assert harness.engine.complete_cli_task(tid)[0]
        events.append(harness.claim(conversation, "sidecar"))
    first, foreign, second, third, fourth = events
    targets = [first, second, third, fourth]
    before = harness.snapshot()["outbox"]
    assert harness.engine.claim_display_notices("other", "A") == []
    assert harness.engine.claim_display_notices(scope, "A", limit=0) == []

    barrier = Barrier(2)

    def claim_display():
        barrier.wait(timeout=5)
        return harness.engine.claim_display_notices(scope, "A")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim_display) for _ in range(2)]
        last, batch = sorted((future.result(timeout=5) for future in futures), key=len)
    assert [event["event_id"] for event in batch] == [event["event_id"] for event in targets[:3]]
    assert [event["event_id"] for event in last] == [fourth["event_id"]]
    after = harness.snapshot()["outbox"]
    for claimed, displayed in zip(targets, batch + last, strict=True):
        event_id = claimed["event_id"]
        assert displayed == {key: claimed[key] for key in ("event_id", "attempt_id", "task_id", "event_kind")} | {
            "notice_card": claimed["payload"]["notice_card"],
        }
        assert after[event_id] == before[event_id] | {"user_markdown_displayed": True}
    assert after[foreign["event_id"]] == before[foreign["event_id"]]

    harness.restart()
    assert harness.engine.claim_display_notices(scope, "A") == []
    harness.clock.advance(OUTBOX_LEASE_SEC)
    retry = harness.claim()
    assert retry["event_id"] == first["event_id"] and retry["attempt_id"] != first["attempt_id"]
    assert retry["should_display_markdown"] is False
    assert retry["notice_card"] == first["payload"]["notice_card"]


def test_display_notices_excludes_pending_expired_hook_claimed_and_received_events(harness):
    scope = harness.state.origin_host_scope
    tid = harness.start()
    assert harness.engine.complete_cli_task(tid)[0]
    assert harness.engine.claim_display_notices(scope, "A") == []
    original = harness.claim("A", "sidecar")
    harness.clock.advance(OUTBOX_LEASE_SEC)
    assert harness.engine.claim_display_notices(scope, "A") == []
    current = harness.claim("A", "sidecar")
    assert harness.delivery("accept-notice", harness.notice(original, attempt_id=original["attempt_id"]))[0] == 200
    tid = harness.start()
    assert harness.engine.complete_cli_task(tid)[0]
    claimed = harness.claim()
    assert claimed["should_display_markdown"] is True
    assert claimed["notice_card"] == claimed["payload"]["notice_card"]
    assert harness.engine.claim_display_notices(scope, "A") == []
    entries = harness.snapshot()["outbox"]
    received = entries[current["event_id"]]
    assert received["state"] == "claimed" and received["receipt"] is not None
    assert received["user_markdown_displayed"] is False
    assert entries[claimed["event_id"]]["user_markdown_displayed"] is True


@pytest.mark.parametrize("channel", ["hook", "sidecar"])
def test_display_claim_backfills_legacy_entry(harness, channel):
    scope = harness.state.origin_host_scope
    tid = harness.start(label="fix: Repair worker")
    assert harness.engine.fail_cli_task(tid, "original failure")[0]
    if channel == "sidecar":
        harness.claim("A", "sidecar")

    snapshot = harness.snapshot()
    legacy, = snapshot["outbox"].values()
    expected = legacy["payload"].pop("notice_card")
    del legacy["user_markdown_displayed"]
    harness.path.write_text(json.dumps(snapshot))
    harness.restart()

    if channel == "sidecar":
        displayed, = harness.engine.claim_display_notices(scope, "A")
    else:
        displayed = harness.claim()
        assert displayed["should_display_markdown"] is True
    assert displayed["notice_card"] == expected
    entry, = harness.entries(tid)
    assert entry["user_markdown_displayed"] is True and entry["payload"]["notice_card"] == expected


def test_restart_and_resume_preserve_the_original_recipient(harness):
    tid = harness.start()
    assert harness.engine.mark_cli_running(tid)[0]
    harness.engine.record_cli_event(tid, "cli_event", "started", thread_id="thread")
    harness.restart()
    assert harness.engine.recover_orphaned_cli_tasks() == [tid]
    assert harness.engine.resume_cli_task(tid, "resume", source="B")[0]
    assert harness.engine.mark_cli_running(tid)[0]
    assert harness.engine.complete_cli_task(tid)[0]
    failed, completed = harness.entries(tid)
    assert [failed["event_kind"], completed["event_kind"]] == ["failed", "completed"]
    assert [failed["payload"]["round"], completed["payload"]["round"]] == [1, 2]
    assert failed["origin_conversation_id"] == completed["origin_conversation_id"] == "A"


def test_delayed_receipt_atomically_acks_and_preserves_binding_retry(harness, monkeypatch):
    arguments = {"prompt": "job"}
    ticket = harness.ticket(arguments)
    dispatch = dict(arguments, origin_conversation_id="A", origin_binding_ticket=ticket)
    tid = harness.post("/cli-tasks", dispatch)[1]["task"]["task_id"]
    assert harness.engine.complete_cli_task(tid)[0]
    claimed = harness.claim()
    notice = harness.notice(claimed, attempt_id=claimed["attempt_id"])
    monkeypatch.setattr(daemon.time, "monotonic", harness.clock)
    code, signed = harness.delivery("notice-ticket", notice)
    assert code == 200
    harness.clock.advance(CONFIRMATION_DELAY_SEC)
    assert harness.claim() is None
    accepted = harness.post(daemon.OUTBOX_PREFIX + "accept-notice", notice | signed)
    assert accepted[0] == 200
    entry, = harness.entries(tid)
    assert entry["state"] == "acked" and entry["receipt"] == accepted[1]["receipt"]
    assert set(accepted[1]) == {"receipt", "notice_card"}
    assert accepted[1]["notice_card"] == assert_notice_card(entry) == claimed["payload"]["notice_card"]
    assert harness.engine.prune_terminal_tasks() == []
    assert harness.post("/cli-tasks", dispatch)[1]["task"]["task_id"] == tid
    harness.restart()
    ack = harness.notice(claimed, claim_token=claimed["claim_token"])
    assert harness.delivery("ack", ack)[0] == 200
    assert harness.delivery("accept-notice", notice) == accepted


def test_claim_nack_lease_races_and_late_ack(harness):
    tid = harness.start()
    assert harness.engine.complete_cli_task(tid)[0]
    assert harness.claim("B") is None
    barrier = Barrier(2)

    def claim(channel):
        barrier.wait(timeout=5)
        return harness.claim("A", channel)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(claim, channel) for channel in ("hook", "sidecar")]
        first, = [event for future in results if (event := future.result(timeout=5)) is not None]

    assert first["state"] == "claimed" and first["attempt_count"] == 1
    channel = first["claim_channel"]
    raw_ack = harness.notice(first, claim_token=first["claim_token"])
    assert harness.delivery("ack", raw_ack, channel)[0] == 409
    assert harness.delivery("ack", raw_ack | {"conversation_id": "B"}, channel)[0] == 404
    code, retry = harness.delivery("nack", raw_ack | {"error": "host unavailable"}, channel)
    assert code == 200 and retry["next_attempt_at"] == harness.clock.now + 2
    assert harness.claim("A", channel) is None

    other = "hook" if channel == "sidecar" else "sidecar"
    second = harness.claim("A", other)
    assert second["event_id"] == first["event_id"] and second["attempt_id"] != first["attempt_id"]
    harness.restart()
    assert harness.claim() is None
    harness.clock.advance(OUTBOX_LEASE_SEC)
    stale_ack = harness.notice(second, claim_token=second["claim_token"])
    assert harness.delivery("ack", stale_ack, other)[0] == 409
    third = harness.claim("A", other)
    assert third["event_id"] == first["event_id"] and third["attempt_count"] == 3
    assert harness.delivery("nack", stale_ack | {"error": "late"}, other)[0] == 409

    notice = harness.notice(second, attempt_id=second["attempt_id"])
    assert harness.delivery("accept-notice", notice, "sidecar")[0] == 403
    assert harness.delivery("accept-notice", notice | {"conversation_id": "B"})[0] == 404
    assert harness.delivery("accept-notice", notice | {"attempt_id": "unknown"})[0] == 409
    assert harness.delivery("accept-notice", notice)[0] == 200
    assert harness.entries(tid)[0]["state"] == "claimed"
    assert harness.delivery("ack", stale_ack, other)[0] == 409
    current_ack = harness.notice(third, claim_token=third["claim_token"])
    assert harness.delivery("ack", current_ack, other)[0] == 200
    assert harness.delivery("ack", current_ack, other)[0] == 200
    assert harness.entries(tid)[0]["state"] == "acked"


def test_restart_receipt_and_intent_dedup_with_prune(harness, monkeypatch):
    tid = harness.start()
    assert harness.engine.cancel_task(tid)[0]
    first = harness.claim()
    notice = harness.notice(first, attempt_id=first["attempt_id"])
    harness.restart()
    harness.clock.advance(BINDING_TTL_SEC + OUTBOX_LEASE_SEC)
    assert harness.engine.prune_terminal_tasks() == []

    with monkeypatch.context() as patch:
        patch.setattr(task_engine.os, "replace", Mock(side_effect=OSError("commit failed")))
        assert harness.delivery("accept-notice", notice)[0] == 503
        assert harness.entries(tid)[0]["receipt"] is None
    result = harness.delivery("accept-notice", notice)
    assert result[0] == 200
    receipt = result[1]["receipt"]
    assert receipt["intent"]["intent_id"] == first["event_id"]
    assert receipt["intent"]["state"] == "pending"
    assert harness.entries(tid)[0]["state"] == "claimed"

    harness.restart()
    assert harness.delivery("accept-notice", notice) == result
    assert harness.claim(None, "sidecar") is None
    acked, = harness.entries(tid)
    assert acked["state"] == "acked" and acked["ack_channel"] == "sidecar"
    assert acked["ack_evidence"] == first["attempt_id"]
    assert harness.delivery("ack", harness.notice(first, claim_token=first["claim_token"]))[0] == 409
    assert [task["task_id"] for task in harness.engine.prune_terminal_tasks()] == [tid]
    assert harness.engine.get_task(tid) is None
    harness.restart()
    assert harness.claim() is None
    assert harness.delivery("accept-notice", notice) == result


def test_receipt_ticket_is_local_scoped_and_short_lived(harness, monkeypatch):
    tid = harness.start()
    assert harness.engine.complete_cli_task(tid)[0]
    code, claimed = harness.delivery("claim", {"conversation_id": "A", "invocation_num": 8})
    assert code == 200
    event = claimed["event"]
    assert harness.entries(tid)[0]["hook_invocations"] == {event["attempt_id"]: 8}
    assert "hook_invocations" not in event
    notice = harness.notice(event, attempt_id=event["attempt_id"])
    sign_path = daemon.OUTBOX_PREFIX + "notice-ticket"
    accept_path = daemon.OUTBOX_PREFIX + "accept-notice"
    before = harness.path.read_bytes()
    assert harness.post(sign_path, notice, {"X-Approval-Token": "approver"})[0] == 403
    assert harness.delivery("notice-ticket", notice, "sidecar")[0] == 403
    assert harness.delivery("notice-ticket", notice | {"conversation_id": "B"})[0] == 404
    assert harness.delivery("notice-ticket", notice | {"attempt_id": "unknown"})[0] == 409
    assert harness.post(accept_path, notice, {"X-Approval-Token": "approver"})[0] == 403
    assert harness.delivery("claim", {"conversation_id": "A", "invocation_num": True})[0] == 400

    monkeypatch.setattr(daemon.time, "monotonic", harness.clock)
    code, signed = harness.delivery("notice-ticket", notice)
    assert code == 200
    with_ticket = notice | signed
    for tampered in ({"conversation_id": "B"}, {"attempt_id": "att_other"}, {"event_id": "v1:task_other:1"},
                     {"notice_receipt_ticket": "forgery"}):
        assert harness.post(accept_path, with_ticket | tampered)[0] == 403
    assert harness.path.read_bytes() == before
    harness.clock.advance(daemon.NOTICE_TICKET_TTL_SEC + 1)
    assert harness.post(accept_path, with_ticket)[0] == 403
    assert harness.path.read_bytes() == before

    _, renewed = harness.delivery("notice-ticket", notice)
    harness.restart()
    assert harness.post(accept_path, notice | renewed)[0] == 403
    assert harness.path.read_bytes() == before


@pytest.mark.parametrize("channel", ["hook", "sidecar"])
def test_hook_redelivers_unaccepted_notice_only_to_origin_after_lease_expiry(harness, channel):
    class HookClient:
        def post(self, action, data):
            status, result = harness.delivery(action, {**data, "origin_host_scope": harness.state.origin_host_scope})
            return result if status == 200 else {}

    tid = harness.start()
    assert harness.engine.complete_cli_task(tid)[0]
    if channel == "sidecar":
        harness.claim("A", "sidecar")
    assert hook.handle("PreInvocation", {"conversationId": "B", "invocationNum": 1}, HookClient) == {}
    initial = hook.handle("PreInvocation", {"conversationId": "A", "invocationNum": 1}, HookClient)
    first, = harness.entries(tid)
    assert first["state"] == "claimed" and first["receipt"] is None
    step, = initial["injectSteps"]
    model_message = step["systemMessage"]["systemMessage"]
    if channel == "sidecar":
        assert model_message == ""
    else:
        assert first["attempt_id"] in model_message
    assert step["systemMessage"]["metadata"]["user_markdown"].startswith("> [!TIP]\n")
    assert hook.handle("PreInvocation", {"conversationId": "A", "invocationNum": 2}, HookClient) == {}

    harness.clock.advance(OUTBOX_LEASE_SEC - 1)
    assert hook.handle("PreInvocation", {"conversationId": "A", "invocationNum": 3}, HookClient) == {}
    harness.clock.advance(2)
    recovered = hook.handle("PreInvocation", {"conversationId": "A", "invocationNum": 4}, HookClient)
    latest, = harness.entries(tid)
    assert latest["event_id"] == first["event_id"] and latest["attempt_id"] != first["attempt_id"]
    step, = recovered["injectSteps"]
    assert set(step["systemMessage"]) == {"systemMessage"}
    assert latest["attempt_id"] in step["systemMessage"]["systemMessage"]
    assert latest["hook_invocations"] == first["hook_invocations"] | {latest["attempt_id"]: 4}
    ids = {key: latest[key] for key in ("event_id", "attempt_id")}
    assert hook.handle("PreToolUse", tool_input("accept_cli_task_notice", ids, conversation="B"), HookClient) == {
        "decision": "allow",
    }
    acceptance = hook.handle("PreToolUse", tool_input("accept_cli_task_notice", ids), HookClient)
    ticket = acceptance["overwrite"]["Arguments"]["notice_receipt_ticket"]
    assert harness.post(daemon.OUTBOX_PREFIX + "accept-notice",
                        {"conversation_id": "A", "notice_receipt_ticket": ticket, **ids})[0] == 200
    assert hook.handle("PreInvocation", {"conversationId": "A", "invocationNum": 5}, HookClient) == {}


def test_mode_b_mcp_forwarding_redaction_and_cross_conversation_reads(harness, tmp_path, monkeypatch):
    args = {"prompt": "original prompt", "repo_root": ".", "sandbox": "workspace-write", "allowed_paths": ["x"]}
    ticket = harness.ticket(args)

    def http(method, url, payload=None, timeout=15, *, headers=None, _allow_auto_start=True):
        parsed = urlsplit(url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        body = json.dumps(payload).encode() if payload else b""
        code, _, raw = harness.request(method, path, body, headers or {})
        return code, json.loads(raw)

    async def run_sync(function, *args):
        return function(*args)

    async def run():
        client_write, server_read = anyio.create_memory_object_stream(10)
        server_write, client_read = anyio.create_memory_object_stream(10)

        @asynccontextmanager
        async def streams():
            yield server_read, server_write

        monkeypatch.setattr(server, "stdio_server", streams)
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(server.run_server, "b", "http://127.0.0.1:18923", tmp_path)
                async with client_write, client_read, ClientSession(client_read, client_write) as session:
                    await session.initialize()
                    result = await session.call_tool("start_cli_task", dict(
                        args, origin_conversation_id="A", origin_binding_ticket=ticket, detail="full",
                    ))
                    assert not result.is_error
                    started = json.loads(result.content[0].text)
                    assert started["conversation_delivery_bound"] is True
                    tid = started["task"]["task_id"]
                    assert harness.engine.complete_cli_task(tid)[0]
                    before = harness.path.read_bytes()
                    cursor = harness.engine.get_task(tid)["last_event_seq"]
                    for caller in ("B", "A"):
                        for tool in ("get_cli_task", "wait_cli_task"):
                            response = await session.call_tool(tool, {
                                "task_id": tid, "after_seq": cursor, "watch_id": "legacy",
                                "origin_conversation_id": caller,
                            })
                            assert not response.is_error
                            body = json.loads(response.content[0].text)
                            assert body["task"]["status"] == "completed" and body["task"]["events"] == []
                            assert "background_wait" not in body and "claim_token" not in body
                    assert harness.path.read_bytes() == before
                    assert harness.entries(tid)[0]["state"] == "pending"
                    assert harness.claim("B") is None
                    event = harness.claim()
                    assert event["task_id"] == tid
                    ids = {key: event[key] for key in ("event_id", "attempt_id")}
                    code, signed = harness.delivery("notice-ticket", {"conversation_id": "A", **ids})
                    assert code == 200
                    receipt_ticket = signed["notice_receipt_ticket"]
                    before = harness.path.read_bytes()
                    for denied in (ids, ids | signed | {"origin_conversation_id": "B"},
                                   ids | {"origin_conversation_id": "A", "notice_receipt_ticket": "fake-mcp-ticket"}):
                        assert (await session.call_tool("accept_cli_task_notice", denied)).is_error
                        assert harness.path.read_bytes() == before
                    accepted = await session.call_tool("accept_cli_task_notice", ids | signed | {"origin_conversation_id": "A"})
                    assert not accepted.is_error
                    receipt = accepted.structured_content["receipt"]
                    assert receipt["event_id"] == event["event_id"]
                    assert accepted.structured_content["notice_card"] == event["payload"]["notice_card"]
                    assert json.loads(accepted.content[0].text) == {
                        "receipt": event["event_id"], "event_kind": "completed", "task_id": tid,
                    }
                    assert receipt["intent"]["task_id"] == tid and receipt["intent"]["state"] == "pending"
                    entry, = harness.entries(tid)
                    assert entry["receipt"] == receipt and entry["state"] == "acked"
                    assert entry["ack_evidence"] == event["attempt_id"]
                    before = harness.path.read_bytes()
                    retry = await session.call_tool("accept_cli_task_notice", ids | signed | {"origin_conversation_id": "A"})
                    assert not retry.is_error and retry.structured_content == accepted.structured_content
                    assert harness.path.read_bytes() == before
                    assert harness.claim() is None
                    return receipt_ticket

    monkeypatch.setattr(server, "_http_json", http)
    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
    monkeypatch.setattr(server.signal, "signal", Mock())
    receipt_ticket = anyio.run(run)

    for file in (tmp_path / "protocol_mode_b.jsonl", tmp_path / "lifecycle_mode_b.log"):
        contents = file.read_text()
        assert ticket not in contents and "origin_binding_ticket" not in contents
        assert receipt_ticket not in contents and "fake-mcp-ticket" not in contents and "notice_receipt_ticket" not in contents
        assert "original prompt" in contents and "allowed_paths" in contents


def test_bound_submission_requires_local_daemon_with_outbox_capability(monkeypatch):
    fake_urlopen = Mock()
    monkeypatch.setattr(server.urllib.request, "urlopen", fake_urlopen)
    payload = {"prompt": "bound", "origin_binding_ticket": "secret"}
    assert server._http_json("POST", "http://other.example/cli-tasks", payload)[0] == 400
    fake_urlopen.assert_not_called()
    health = io.BytesIO(json.dumps({"ok": True, "version": server.APP_VERSION}).encode())
    health.status = 200
    fake_urlopen.return_value = health
    assert server._http_json("POST", "http://127.0.0.1/cli-tasks", payload)[0] == 503
    assert fake_urlopen.call_count == 1


def test_mcp_receipt_credential_cannot_be_forwarded_to_remote_daemon(monkeypatch):
    network = Mock()
    monkeypatch.setattr(server.urllib.request, "urlopen", network)
    monkeypatch.setattr(server.urllib.request, "build_opener", network)
    code, _ = server._http_json("POST", "http://other.example/internal/outbox/accept-notice",
                                {"notice_receipt_ticket": "sensitive"})
    assert code == 400
    network.assert_not_called()
