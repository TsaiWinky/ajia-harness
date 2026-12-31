"""Exercise gate continuation with Git worktrees and in-memory approval transports."""

import json
import subprocess
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode, urlsplit

import anyio
import pytest
from mcp import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness import cli_orchestrator
from ajia_harness import daemon
from ajia_harness import server
from ajia_harness.cli_orchestrator import CliTaskDispatcher, WorktreeManager
from ajia_harness.task_engine import TaskEngine, TaskStatus
from test_approval_api import in_memory_requests

PROTECTED_DAEMON_PATH = "ajia_harness/daemon.py"


def verdict(decision):
    return json.dumps(dict(verdict=decision, risk_level="low", tests_passed=True,
                           summary="checked", rework_instruction="修复缺陷", escalation_reason=""))


@pytest.fixture
def gates(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                    "commit", "--allow-empty", "-qm", "base"], check=True)
    trace = tmp_path / "order"

    def trace_command(stage):
        return [sys.executable, "-c", f"open({str(trace)!r}, 'a').write({stage + chr(10)!r})"]

    verify = trace_command("verify")
    roles = tmp_path / "roles.json"
    config = {
        "roles": {"reviewer": {"agent": "codex"}},
        "review_policy": {"repo_verify_commands": {str(repo): [verify]}},
        "repo_prechecks": {str(repo): [{"name": "static", "match": ["*", ".github/"],
                                      "command": trace_command("prechecks"), "on_fail": "escalate"}]},
    }
    roles.write_text(json.dumps(config))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    state_file = tmp_path / "state.json"
    engine = TaskEngine("test", state_file=state_file)
    dispatcher = CliTaskDispatcher(engine, tmp_path / "worktrees")
    tasks = []

    def start(path, *, allowed_paths=None, auto_review=True, verifies=True, **opts):
        task = engine.start_cli_task(
            "edit", str(repo), sandbox="workspace-write", auto_review=auto_review, allowed_paths=allowed_paths,
            verify_commands=[verify] if verifies else [], **opts,
        )
        tid = task["task_id"]
        wt, branch, base_branch, base_commit = WorktreeManager.create(repo, tid, dispatcher.worktree_root)
        tasks.append((wt, branch))
        assert engine.mark_cli_running(tid, worktree_path=str(wt), worktree_branch=branch,
                                       base_branch=base_branch, base_commit=base_commit)[0]
        edited = wt / path
        edited.parent.mkdir(parents=True, exist_ok=True)
        edited.write_text("change\n")
        return tid, wt

    def inspect(tid, wt):
        return WorktreeManager.inspect_changes(wt, base_commit=engine.get_task(tid)["base_commit"])

    def gate(tid, wt):
        return dispatcher._run_reviewer_and_gate(tid, inspect(tid, wt), "merge", final_message="coder summary")

    def wait(tid, statuses=None):
        ok, result = engine.wait_for_task(tid, target_statuses=statuses, timeout_sec=8)
        assert ok and not result["timed_out"], result
        return result["task"]

    try:
        yield SimpleNamespace(repo=repo, engine=engine, dispatcher=dispatcher, trace=trace, roles=roles, config=config,
                              start=start, gate=gate, wait=wait, state_file=state_file, inspect=inspect)
    finally:
        dispatcher.shutdown()
        dispatcher._executor.shutdown(wait=True)
        for wt, branch in tasks:
            WorktreeManager.cleanup(repo, wt, branch)


def approve_reviewer(*args, reviewer=False, **kwargs):
    assert reviewer, "放行不应重跑 Coder"
    return verdict("approve")


@pytest.mark.parametrize("first", ["approve", "rework", "verify_failure"])
def test_allowed_protected_source_runs_all_gates_and_still_needs_final_approval(gates, monkeypatch, first):
    g = gates
    path = "ajia_harness/server.py"
    tid, wt = g.start(path, allowed_paths=[path])
    g.dispatcher.hook_runner.register("on_before_review", lambda _: g.trace.open("a").write("hook\n"))
    preflight = Mock(return_value=None)
    monkeypatch.setattr(WorktreeManager, "preflight_commit", preflight)

    def review(*args, reviewer=False, **kwargs):
        assert reviewer and preflight.called
        assert g.trace.read_text().splitlines()[-3:] == ["hook", "prechecks", "verify"]
        return verdict(first if first == "rework" and not g.engine.get_task(tid)["rework_count"] else "approve")

    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", review)
    if first == "verify_failure":
        verify = cli_orchestrator.run_host_verifications

        def fail_once(*args, **kwargs):
            execution = verify(*args, **kwargs)
            execution["all_passed"] = bool(g.engine.get_task(tid)["rework_count"])
            return execution

        monkeypatch.setattr(cli_orchestrator, "run_host_verifications", fail_once)
    if first != "approve":
        assert g.gate(tid, wt)
        reworked = g.engine.get_task(tid)
        assert reworked["rework_count"] == 1
        assert reworked["rounds"][0]["outcome"] == "auto_rework"
        assert g.engine.mark_cli_running(tid)[0]
    assert not g.gate(tid, wt)
    checked = g.wait(tid)
    assert checked["status"] == "waiting_for_approval"
    assert not checked["approval"]["review_bypassed"] and not checked["approval"]["can_continue_review"]
    assert checked["ai_review"]["verdict"] == "approve"
    assert checked["ai_review"]["host_verification"]["all_passed"]
    assert checked["rounds"][-1]["prechecks"]["all_passed"]
    assert path in checked["ai_review"]["escalation_reason"]
    assert not (g.repo / path).exists()


@pytest.mark.parametrize("path, allowed", [
    (PROTECTED_DAEMON_PATH, None), (".env.local", [".env*"]), ("private/service.key", ["private/"]),
    ("agents.json", ["agents.json"]), (".github/workflows/ci.yml", [".github/"]),
    (".githooks/commit-msg", [".githooks/"]), ("runtime/settings", ["runtime/"]),
])
def test_sensitive_paths_block_all_execution_even_if_listed(gates, monkeypatch, path, allowed):
    g = gates
    tid, wt = g.start(path, allowed_paths=allowed)
    review = Mock(side_effect=AssertionError("前置拦截不得运行 Reviewer"))
    preflight = Mock(side_effect=AssertionError("前置拦截不得运行 Git 钩子"))
    hook = Mock()
    g.dispatcher.hook_runner.register("on_before_review", hook)
    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", review)
    monkeypatch.setattr(WorktreeManager, "preflight_commit", preflight)
    g.gate(tid, wt)
    approval = g.wait(tid)["approval"]
    assert approval["review_bypassed"] and approval["can_continue_review"]
    assert approval["missing_gates"] == ["prechecks", "host_verification", "ai_review"]
    assert approval["review_gate_blocks"] == [f"path:{path}"]
    assert not g.trace.exists()
    for skipped in (review, preflight, hook):
        skipped.assert_not_called()


def test_continuation_is_trusted_snapshot_bound_and_gets_a_new_approval(gates, monkeypatch):
    g = gates
    tid, wt = g.start(PROTECTED_DAEMON_PATH)
    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", approve_reviewer)
    g.gate(tid, wt)
    before = g.wait(tid)
    approval = before["approval"]
    aid = approval["approval_id"]
    assert not g.dispatcher.resolve_approval(tid, aid, "continue_review", "model", False)[0]
    assert not g.dispatcher.resolve_approval(tid, aid, "approve", "human", True)[0]
    (wt / PROTECTED_DAEMON_PATH).write_text("tampered\n")
    ok, message = g.dispatcher.resolve_approval(tid, aid, "continue_review", "human", True)
    assert not ok and "快照不一致" in message
    (wt / PROTECTED_DAEMON_PATH).write_text("change\n")
    ok, accepted = g.dispatcher.resolve_approval(tid, aid, "continue_review", "human", True)
    assert ok and accepted["approval"]["status"] == "continued"
    checked = g.wait(tid)
    assert checked["approval"]["approval_id"] != aid and not checked["approval"]["review_bypassed"]
    assert checked["ai_review"]["host_verification"]["all_passed"]
    assert checked["ai_review"]["summary"] == "checked" and checked["rework_count"] == 0
    assert len(checked["rounds"]) == 1
    assert checked["rounds"][0]["coder_summary"] == "coder summary"
    assert checked["rounds"][0]["checkpoint_ref"] == before["rounds"][0]["checkpoint_ref"]
    authorization = next(event["data"] for event in checked["events"] if event["event_type"] == "review_gate_authorized")
    assert authorization == dict(approval_id=aid, source="human", trusted=True, snapshot=approval["snapshot"],
                                 gates=[f"path:{PROTECTED_DAEMON_PATH}"], missing_gates=approval["missing_gates"])
    assert not g.dispatcher.resolve_approval(tid, aid, "approve", "human", True, confirm_skip_review=True)[0]
    assert not g.dispatcher.resolve_approval(tid, checked["approval"]["approval_id"], "continue_review", "human", True)[0]
    assert not (g.repo / PROTECTED_DAEMON_PATH).exists()
    assert g.dispatcher.resolve_approval(tid, checked["approval"]["approval_id"], "approve", "human", True)[0]
    assert (g.repo / PROTECTED_DAEMON_PATH).read_text() == "change\n"


@pytest.mark.parametrize("new_sensitive", [False, True])
def test_rework_keeps_existing_grant_but_needs_one_for_new_sensitive_file(gates, monkeypatch, new_sensitive):
    g = gates
    tid, wt = g.start(PROTECTED_DAEMON_PATH)
    calls = []

    def execute(*args, reviewer=False, **kwargs):
        calls.append("reviewer" if reviewer else "coder")
        if reviewer:
            return verdict("rework" if calls == ["reviewer"] else "approve")
        (wt / PROTECTED_DAEMON_PATH).write_text("fixed\n")
        if new_sensitive:
            (wt / ".env").write_text("dummy\n")
        return "fixed"

    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", execute)
    g.gate(tid, wt)
    aid = g.wait(tid)["approval"]["approval_id"]
    assert g.dispatcher.resolve_approval(tid, aid, "continue_review", "human", True)[0]
    checked = g.wait(tid)
    assert checked["rework_count"] == 1
    assert checked["rounds"][0]["outcome"] == "auto_rework"
    assert calls == (["reviewer", "coder"] if new_sensitive else ["reviewer", "coder", "reviewer"])
    assert checked["approval"]["review_bypassed"] == new_sensitive
    assert checked["approval"]["review_gate_blocks"] == (["path:.env"] if new_sensitive else [])
    assert g.trace.read_text().splitlines() == ["prechecks", "verify"] * (1 if new_sensitive else 2)


@pytest.mark.parametrize("options", [
    {"auto_review": False, "verifies": False},
    {"allowed_paths": ["result.txt"]}, {"forbidden_paths": [PROTECTED_DAEMON_PATH]},
])
def test_manual_only_and_contract_violations_cannot_be_continued(gates, options):
    g = gates
    tid, wt = g.start(PROTECTED_DAEMON_PATH, **options)
    g.gate(tid, wt)
    approval = g.wait(tid)["approval"]
    assert not approval["can_continue_review"]
    assert approval["review_bypassed"] == (options.get("auto_review") is not False)
    assert not g.dispatcher.resolve_approval(tid, approval["approval_id"], "continue_review", "human", True)[0]


@pytest.mark.parametrize("gate_kind", ["precheck", "on_before_review"])
def test_failed_gate_can_be_waived_and_stays_in_review_evidence(gates, monkeypatch, gate_kind):
    g = gates
    tid, wt = g.start("result.txt")
    if gate_kind == "precheck":
        g.config["repo_prechecks"][str(g.repo)][0]["command"] = [sys.executable, "-c", "raise SystemExit(3)"]
        g.roles.write_text(json.dumps(g.config))
    else:
        g.dispatcher.hook_runner.register("on_before_review", lambda _: False, blocking=True)
    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", approve_reviewer)
    g.gate(tid, wt)
    waiting = g.wait(tid)
    assert waiting["approval"]["review_gate_blocks"][0].startswith(gate_kind + ":")
    assert not g.trace.exists()
    assert g.dispatcher.resolve_approval(tid, waiting["approval"]["approval_id"], "continue_review", "human", True)[0]
    checked = g.wait(tid)
    assert checked["ai_review"]["host_verification"]["all_passed"] and checked["ai_review"]["verdict"] == "approve"
    assert not checked["approval"]["review_bypassed"]
    assert ("增量静态预检" if gate_kind == "precheck" else "before_review_hook_failed") in checked["ai_review"]["escalation_reason"]
    assert g.trace.read_text().splitlines()[-1] == "verify"


@pytest.mark.parametrize("entry", ["api", "form", "app_a", "app_b"])
def test_trusted_transports_return_while_worker_is_reviewing(gates, monkeypatch, entry):
    g = gates
    tid, wt = g.start(".env")
    g.gate(tid, wt)
    aid = g.wait(tid)["approval"]["approval_id"]
    started, release = threading.Event(), threading.Event()
    submitted_from = threading.get_ident()

    def review(*args, reviewer=False, **kwargs):
        assert reviewer and threading.get_ident() != submitted_from
        started.set()
        assert release.wait(8)
        return verdict("approve")

    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", review)
    state = daemon.DaemonState(g.engine, g.dispatcher, Mock(), "127.0.0.1", 0)
    request = in_memory_requests(state)
    body = dict(task_id=tid, approval_id=aid, decision="continue_review")
    try:
        if entry in {"api", "form"}:
            assert request("POST", f"/tasks/{tid}/approve", json.dumps(body).encode())[0] == 403
            route, encode = ("/approve-form", urlencode) if entry == "form" else ("/api/approve", json.dumps)
            assert request("POST", route, encode(body).encode())[0] == 200
        else:
            def http(method, url, payload=None, timeout=15, headers=None):
                target = urlsplit(url)
                status, _, raw = request(method, target.path, json.dumps(payload or {}).encode())
                return status, json.loads(raw)

            @asynccontextmanager
            async def streams(*args):
                yield None, None

            async def run_sync(function, *args):
                return function(*args)

            class MemoryServer:
                def __init__(self, **kwargs):
                    self.call, self.list = kwargs["on_call_tool"], kwargs["on_list_tools"]

                def create_initialization_options(self, **kwargs):
                    return None

                async def run(self, *args):
                    ctx = SimpleNamespace(request_id="continue", meta=None)
                    tools = {tool.name: tool for tool in (await self.list(ctx, None)).tools}
                    app_tool = tools["app_resolve_approval"]
                    assert app_tool.meta["ui"]["visibility"] == ["app"]
                    assert "continue_review" in app_tool.input_schema["properties"]["decision"]["enum"]
                    response = await self.call(ctx, types.CallToolRequestParams(
                        name="app_resolve_approval", arguments=body | {"protocol_version": 2},
                    ))
                    assert not response.is_error, response
                    assert response.structured_content["task"]["approval"]["status"] == "continued"

            monkeypatch.setattr(server, "TaskEngine", lambda **kwargs: g.engine)
            monkeypatch.setattr(server, "CliTaskDispatcher", lambda *args, **kwargs: g.dispatcher)
            monkeypatch.setattr(server, "_http_json", http)
            monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
            monkeypatch.setattr(server, "stdio_server", streams)
            monkeypatch.setattr(server, "logged_stdio_streams", streams)
            monkeypatch.setattr(server, "Server", MemoryServer)
            monkeypatch.setattr(server.signal, "signal", Mock())
            mode = "a" if entry == "app_a" else "b"
            assert anyio.run(server.run_server, mode, "http://memory", g.state_file.parent / "logs") == 0
        assert started.wait(4)
        assert g.engine.get_task(tid)["status"] == "running"
    finally:
        release.set()
    assert not g.wait(tid)["approval"]["review_bypassed"]


@pytest.mark.parametrize("tampered", [False, True])
def test_continuation_survives_restart_and_rechecks_snapshot_on_worker(gates, monkeypatch, tampered):
    g = gates
    upstream = g.engine.start_cli_task("research", str(g.repo))["task_id"]
    g.engine.complete_cli_task(upstream, "prior finding")
    tid, wt = g.start(PROTECTED_DAEMON_PATH, depends_on=[upstream])
    handoff = g.engine.get_task(tid)["active_round_upstream_handoff"]
    assert handoff["sources"][0]["final_message"] == "prior finding"
    g.gate(tid, wt)
    aid = g.wait(tid)["approval"]["approval_id"]
    monkeypatch.setattr(g.dispatcher, "poll_and_dispatch", lambda: 0)
    assert g.dispatcher.resolve_approval(tid, aid, "continue_review", "human", True)[0]
    assert g.engine.mark_cli_running(tid)[0]
    restarted = TaskEngine("test", state_file=g.state_file)
    assert restarted.recover_orphaned_cli_tasks() == [tid]
    assert restarted.get_task(tid)["status"] == "queued"
    worker = CliTaskDispatcher(restarted, g.dispatcher.worktree_root)
    review = Mock(side_effect=approve_reviewer)
    monkeypatch.setattr(worker, "_execute_cli_subprocess", review)
    try:
        if tampered:
            (wt / PROTECTED_DAEMON_PATH).write_text("tampered after authorization")
        assert worker.poll_and_dispatch() == 1
        ok, result = restarted.wait_for_task(tid, timeout_sec=5)
        assert ok and not result["timed_out"]
        if tampered:
            assert "快照不一致" in result["task"]["error"]
            review.assert_not_called()
            assert not g.trace.exists()
        else:
            assert result["task"]["ai_review"]["verdict"] == "approve"
            assert handoff["text"] in review.call_args.args[1][-1]
        assert result["task"]["rounds"][0]["upstream_handoff"] == handoff
        assert result["task"]["rounds"][0]["coder_summary"] == "coder summary"
    finally:
        worker.shutdown()
        worker._executor.shutdown(wait=True)


def test_existing_blocked_approval_gains_continuation_after_upgrade(gates):
    g = gates
    tid, wt = g.start(PROTECTED_DAEMON_PATH)
    g.gate(tid, wt)
    state = json.loads(g.state_file.read_text())
    approval = state["tasks"][0]["approval"]
    for key in ("review_bypassed", "can_continue_review", "missing_gates", "review_gate_blocks"):
        approval.pop(key)
    g.state_file.write_text(json.dumps(state))
    reloaded = TaskEngine("test", state_file=g.state_file).get_task(tid)["approval"]
    assert reloaded["approval_id"] == approval["approval_id"]
    assert reloaded["review_bypassed"] and reloaded["can_continue_review"]
    assert reloaded["review_gate_blocks"] == [f"path:{PROTECTED_DAEMON_PATH}"]


def test_cancellation_of_continued_review_keeps_the_original_checkpoint(gates, monkeypatch):
    g = gates
    tid, wt = g.start(".env")
    g.gate(tid, wt)
    waiting = g.wait(tid)
    started, release = threading.Event(), threading.Event()

    def review(*args, **kwargs):
        started.set()
        assert release.wait(8)
        return verdict("approve")

    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", review)
    assert g.dispatcher.resolve_approval(tid, waiting["approval"]["approval_id"], "continue_review", "human", True)[0]
    try:
        assert started.wait(4)
        assert g.dispatcher.cancel_and_cleanup(tid)[0]
    finally:
        release.set()
    g.dispatcher._executor.shutdown(wait=True)
    cancelled = g.wait(tid)
    assert cancelled["status"] == "cancelled" and cancelled["approval"]["status"] == "continued"
    assert cancelled["rounds"][0]["outcome"] == "cancelled"
    assert cancelled["rounds"][0]["checkpoint_ref"] == waiting["rounds"][0]["checkpoint_ref"]
    assert not (g.repo / ".env").exists()


def test_skip_requires_confirmation_for_quick_api_and_native_form(gates, monkeypatch):
    g = gates
    tid, wt = g.start(PROTECTED_DAEMON_PATH)
    g.gate(tid, wt)
    aid = g.wait(tid)["approval"]["approval_id"]
    request = in_memory_requests(daemon.DaemonState(g.engine, g.dispatcher, Mock(), "127.0.0.1", 0))
    args = dict(task_id=tid, approval_id=aid, decision="approve")
    monkeypatch.setattr(daemon, "WEB_DIR", g.repo / "no-template")
    code, _, page = request("GET", f"/approve?{urlencode(dict(task_id=tid, approval_id=aid))}")
    body = page.decode()
    assert code == 200 and "放行并继续验证/审查" in body
    assert "Rework Steering Note (required for Rework):" in body
    assert request("POST", "/api/approve", json.dumps(args).encode())[0] == 400
    code, _, page = request("POST", "/approve-form", urlencode(args).encode())
    assert code == 200 and "警告：将跳过剩余验证与审查并直接合并" in page.decode() and "确认跳过审查直接合并" in page.decode()
    assert not (g.repo / PROTECTED_DAEMON_PATH).exists()
    assert request("POST", "/approve-form", urlencode(args | {"confirm_skip_review": aid}).encode())[0] == 200
    assert (g.repo / PROTECTED_DAEMON_PATH).exists()


def test_fallback_approval_distinguishes_zero_diff_completion(gates, monkeypatch):
    g = gates
    tid, wt = g.start(PROTECTED_DAEMON_PATH)
    g.gate(tid, wt)
    aid = g.wait(tid)["approval"]["approval_id"]
    with g.engine._lock:
        task = g.engine._tasks[tid]
        assert task.approval is not None
        task.approval.changed_files = []
        task.approval.diff_stat = ""
        task.rounds[-1]["completion_evidence"] = {"zero_diff": True}
    request = in_memory_requests(daemon.DaemonState(g.engine, g.dispatcher, Mock(), "127.0.0.1", 0))
    args = dict(task_id=tid, approval_id=aid, decision="approve")
    monkeypatch.setattr(daemon, "WEB_DIR", g.repo / "no-template")
    code, _, page = request("GET", f"/approve?{urlencode(dict(task_id=tid, approval_id=aid))}")
    assert code == 200 and "跳过审查并批准完成" in page.decode()
    code, _, page = request("POST", "/approve-form", urlencode(args).encode())
    confirm = page.decode()
    assert code == 200 and "警告：将跳过剩余验证与审查并批准完成" in confirm and "确认跳过审查并批准完成" in confirm


def test_continuation_handover_waits_for_previous_worker_to_retire(gates, monkeypatch):
    g = gates
    tid, wt = g.start(PROTECTED_DAEMON_PATH)
    worker_finishing, release = threading.Event(), threading.Event()
    run_gate = g.dispatcher._run_reviewer_and_gate
    coder = Mock(return_value="coder summary")

    def execute(*args, reviewer=False, **kwargs):
        return verdict("approve") if reviewer else coder()

    def run_then_pause(*args, **kwargs):
        outcome = run_gate(*args, **kwargs)
        if not worker_finishing.is_set():
            worker_finishing.set()
            assert release.wait(8)
        return outcome

    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", execute)
    monkeypatch.setattr(g.dispatcher, "_run_reviewer_and_gate", run_then_pause)
    with g.engine._lock:
        g.engine._tasks[tid].set_status(TaskStatus.QUEUED)
    assert g.dispatcher.poll_and_dispatch() == 1
    try:
        assert worker_finishing.wait(4)
        aid = g.wait(tid)["approval"]["approval_id"]
        assert g.dispatcher.resolve_approval(tid, aid, "continue_review", "human", True)[0]
        assert g.engine.get_task(tid)["status"] == "queued"
    finally:
        release.set()
    checked = g.wait(tid)
    assert checked["ai_review"]["verdict"] == "approve"
    assert checked["approval"]["approval_id"] != aid
    coder.assert_called_once()


def test_verify_only_continuation_keeps_reviewer_disabled(gates, monkeypatch):
    g = gates
    tid, wt = g.start(".env", auto_review=False)
    reviewer = Mock(side_effect=AssertionError("任务未配置 Reviewer"))
    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", reviewer)
    g.gate(tid, wt)
    approval = g.wait(tid)["approval"]
    assert approval["missing_gates"] == ["prechecks", "host_verification"]
    assert g.dispatcher.resolve_approval(tid, approval["approval_id"], "continue_review", "human", True)[0]
    checked = g.wait(tid)
    assert checked["ai_review"]["host_verification"]["all_passed"]
    assert not checked["approval"]["review_bypassed"]
    reviewer.assert_not_called()


def test_continued_review_can_merge_when_the_blocker_disappears(gates, monkeypatch):
    g = gates
    tid, wt = g.start("result.txt")
    hook = Mock(side_effect=[False, True])
    g.dispatcher.hook_runner.register("on_before_review", hook, blocking=True)
    monkeypatch.setattr(g.dispatcher, "_execute_cli_subprocess", approve_reviewer)
    g.gate(tid, wt)
    approval = g.wait(tid)["approval"]
    assert g.dispatcher.resolve_approval(tid, approval["approval_id"], "continue_review", "human", True)[0]
    checked = g.wait(tid)
    assert checked["status"] == "completed" and checked["ai_review"]["decision"] == "auto_approved"
    assert (g.repo / "result.txt").read_text() == "change\n"
