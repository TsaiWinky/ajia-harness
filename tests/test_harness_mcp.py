"""Automated tests for TaskEngine, Mode A MCP stdio, and Mode B daemon + MCP adapter."""

from __future__ import annotations

import ast
import inspect
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

BASE_DIR = Path(__file__).resolve().parent.parent
VENV_PYTHON = str(BASE_DIR / ".venv" / "bin" / "python") if (BASE_DIR / ".venv" / "bin" / "python").exists() else sys.executable
SERVER_SCRIPT = str(BASE_DIR / "server.py")
DAEMON_SCRIPT = str(BASE_DIR / "daemon.py")

sys.path.insert(0, str(BASE_DIR))
from ajia_harness import server  # noqa: E402
from ajia_harness.task_engine import TaskEngine, TaskStatus  # noqa: E402
from ajia_harness.model_view import summarize_tool_result  # noqa: E402


HINT_FIELDS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
TOOL_HINTS = {
    "get_cli_task": (True, False, True, False),
    "wait_cli_task": (True, False, True, False),
    "list_cli_tasks": (True, False, True, False),
    "inspect_cli_task": (True, False, True, False),
    "list_cli_roles": (True, False, True, False),
    "app_list_tasks": (True, False, True, False),
    "app_get_task_brief": (True, False, True, False),
    "app_get_task_diff": (True, False, True, False),
    "open_harness_ui": (False, False, False, False),
    "app_watch_task": (True, False, True, False),
    "accept_cli_task_notice": (False, False, True, False),
    "steer_cli_task": (False, False, False, False),
    "start_cli_task": (False, False, False, True),
    "rework_cli_task": (False, False, False, True),
    "resume_cli_task": (False, False, False, True),
    "app_retry_task": (False, False, False, True),
    "app_resume_task": (False, False, False, True),
    "app_cancel_task": (False, True, False, False),
    "app_set_ui_preferences": (False, False, True, False),
    "cancel_cli_task": (False, True, True, False),
    "app_prune_tasks": (False, True, True, False),
    "app_resolve_approval": (False, True, False, True),
    "app_rollback_round": (False, True, False, True),
}


def _expected_tool_annotations(cli_only):
    return {
        name: dict(zip(HINT_FIELDS, hints, strict=True))
        for name, hints in TOOL_HINTS.items()
        if not cli_only or name not in {"cancel_cli_task", "steer_cli_task"}
    }


def test_every_tool_has_a_matching_top_level_handler():
    names = [tool.name for tool in server.build_tools()]
    assert sorted(server.TOOL_HANDLERS) == sorted(names)
    for name, handler in server.TOOL_HANDLERS.items():
        assert inspect.iscoroutinefunction(handler), name
        assert handler.__qualname__ == name
        assert getattr(server, name) is handler


@pytest.mark.parametrize(("name", "arguments", "path", "body"), [
    ("list_cli_roles", {"detail": "full"}, "/roles?detail=full", None),
    ("app_retry_task", {"task_id": "a/b"}, "/tasks/a%2Fb/retry", {}),
    ("app_resume_task", {"task_id": "a/b", "instruction": "continue"}, "/tasks/a%2Fb/resume",
     {"instruction": "continue", "source": "mcp_app_ui"}),
    ("rework_cli_task", {"task_id": "a/b", "feedback": "fix"}, "/tasks/a%2Fb/rework",
     {"approval_id": None, "feedback": "fix", "source": "mcp_mode_b", "trusted": False}),
    ("resume_cli_task", {"task_id": "a/b"}, "/tasks/a%2Fb/resume",
     {"instruction": None, "timeout_sec": None, "source": "mcp_mode_b"}),
])
def test_handler_daemon_routes(monkeypatch, name, arguments, path, body):
    requests = []

    def fake_http(method, url, payload):
        requests.append((method, url, payload))
        return 404, {"error": "not found"}

    monkeypatch.setattr(server, "_http_json", fake_http)
    call = server._ToolCall(
        name=name, args=arguments, ctx=None, progress_token=None,
        engine=None, dispatcher=None, daemon_url="http://memory",
    )
    result = anyio.run(server.TOOL_HANDLERS[name], call)
    assert result.is_error
    assert requests == [("GET" if body is None else "POST", "http://memory" + path, body)]


def test_tool_hints_are_visible_to_static_scanners():
    # M8ven reads literal declarations without following helper arguments.
    tree = ast.parse(inspect.getsource(server.build_tools))
    declarations = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or ast.unparse(node.func) != "types.Tool":
            continue
        fields = {kw.arg: kw.value for kw in node.keywords}
        name = ast.literal_eval(fields["name"])
        annotations = fields["annotations"]
        assert isinstance(annotations, ast.Call), name
        assert ast.unparse(annotations.func) == "types.ToolAnnotations", name
        hints = {kw.arg: kw.value for kw in annotations.keywords}
        for field in HINT_FIELDS:
            assert isinstance(hints[field], ast.Constant) and isinstance(hints[field].value, bool), (name, field)
        declarations[name] = {field: hints[field].value for field in HINT_FIELDS}
    assert declarations == _expected_tool_annotations(False)


@pytest.mark.parametrize("cli_only", [False, True])
def test_build_tools_declares_explicit_annotation_hints(cli_only):
    tools = server.build_tools(cli_only=cli_only)
    expected = _expected_tool_annotations(cli_only)
    assert sorted(tool.name for tool in tools) == sorted(expected)
    for tool in tools:
        assert tool.annotations is not None, tool.name
        hints = tool.annotations.model_dump(by_alias=True, exclude_none=True)
        assert all(isinstance(hints.get(field), bool) for field in HINT_FIELDS), tool.name
        assert hints == expected[tool.name], tool.name


@pytest.mark.parametrize("cli_only", [False, True])
def test_mcp_list_tools_serializes_annotations_and_wait_schema(tmp_path, monkeypatch, cli_only):
    receipt = {"event_id": "v1:task_example:2", "intent": {"task_id": "task_example", "event_kind": "completed"}}
    notice_card = {
        "tone": "ok", "status_label": "已完成", "headline": "任务已完成", "summary": "本轮执行已结束。",
        "task_title": "Example task", "task_id": "task_example", "meta": "R1", "created_at": 1000.0,
    }

    def accept_notice(method, url, payload, **_kwargs):
        assert method == "POST" and url.endswith("/internal/outbox/accept-notice")
        assert payload["event_id"] == receipt["event_id"]
        return 200, {"receipt": receipt, "notice_card": notice_card}

    async def run_sync(function, *args):
        return function(*args)

    async def run():
        client_write, server_read = anyio.create_memory_object_stream(10)
        server_write, client_read = anyio.create_memory_object_stream(10)

        @asynccontextmanager
        async def stdio_streams():
            yield server_read, server_write

        monkeypatch.setattr(server, "stdio_server", stdio_streams)
        monkeypatch.setattr(server.signal, "signal", lambda *_: None)
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(server.run_server, "b", server.DEFAULT_DAEMON_URL, tmp_path, cli_only)
                async with client_write, client_read, ClientSession(client_read, client_write) as session:
                    await session.initialize()
                    result = await session.list_tools()
                    assert all(tool.annotations is not None for tool in result.tools)
                    notice = next(tool for tool in result.tools if tool.name == "accept_cli_task_notice")
                    assert notice.meta is None
                    resources = await session.list_resources()
                    app, = resources.resources
                    assert str(app.uri) == server.APP_URI and app.mime_type == server.APP_MIME
                    accepted = await session.call_tool("accept_cli_task_notice", {
                        "event_id": receipt["event_id"], "attempt_id": "att_example",
                        "origin_conversation_id": "A", "notice_receipt_ticket": "test-ticket",
                    })
                    assert not accepted.is_error
                    assert accepted.structured_content == {"receipt": receipt, "notice_card": notice_card}
                    assert json.loads(accepted.content[0].text) == {
                        "receipt": receipt["event_id"], "event_kind": "completed", "task_id": "task_example",
                    }

    monkeypatch.setattr(server, "_http_json", accept_notice)
    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
    anyio.run(run)
    protocol_log = tmp_path / "protocol_mode_b.jsonl"
    entries = [json.loads(line) for line in protocol_log.read_text(encoding="utf-8").splitlines()]
    tools, = [
        entry["message"]["result"]["tools"]
        for entry in entries
        if "tools" in entry["message"].get("result", {})
    ]
    annotations = {tool["name"]: tool["annotations"] for tool in tools}
    assert annotations == _expected_tool_annotations(cli_only)
    for hints in annotations.values():
        assert all(isinstance(hints[field], bool) for field in HINT_FIELDS)
    wait_tool = next(tool for tool in tools if tool["name"] == "wait_cli_task")
    timeout = wait_tool["inputSchema"]["properties"]["timeout_sec"]
    assert timeout["type"] == ["number", "null"]
    assert (timeout["minimum"], timeout["maximum"]) == (1, 300)
    cancel_tool = next(tool for tool in tools if tool["name"] == "app_cancel_task")
    assert cancel_tool["_meta"]["ui"]["visibility"] == ["app"]
    assert cancel_tool["inputSchema"] == {
        "type": "object",
        "properties": {"task_id": {"type": "string"}, "reason": {"type": ["string", "null"]}},
        "required": ["task_id"],
    }
    assert "default" not in timeout
    assert "after_seq=last_event_seq" in wait_tool["description"]
    assert "read-only wait" in wait_tool["inputSchema"]["properties"]["watch_id"]["description"]
    for description in (wait_tool["description"], timeout["description"]):
        assert "25 seconds" in description
        assert "150 seconds" in description


@pytest.mark.parametrize(("decision", "hint", "post_timeout"), [
    ("approve", 1, 60),
    ("approved", 100_000, 3600),
    ("approve", None, 600),
    ("reject", None, 15),
    ("rework", None, 15),
])
def test_mode_b_approval_transport_timeout_is_bounded_and_reported(monkeypatch, decision, hint, post_timeout):
    calls = []

    def urlopen(request, *, timeout):
        method = request.get_method()
        calls.append((method, timeout))
        if method == "GET":
            response = io.BytesIO(json.dumps({"approval_timeout_sec": hint}).encode())
            response.status = 200
            return response
        if decision == "approved":
            raise urllib.error.URLError(TimeoutError("timed out"))
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    status, body = server._http_json("POST", "http://memory/api/approve", {
        "task_id": "task", "approval_id": "approval", "decision": decision, "source": "mcp_app_ui",
    })
    assert status == 504 and body["ok"] is False
    assert "等待审批结果超时" in body["error"] and "unreachable" not in body["error"]
    expected = [("GET", 3)] if decision in {"approve", "approved"} else []
    assert calls == [*expected, ("POST", post_timeout)]


def test_model_status_reports_current_checks_without_replaying_output():
    failure = {"passed": False, "command": ["node", "web/tests/goals_inline.cjs"], "returncode": 1,
               "output_tail": "verbose diagnostic" * 1000}
    check = {"all_passed": False, "snapshot_matches": False, "total": 1, "failed_count": 1, "results": [failure]}
    evidence = {"process_exit_ok": True, "host_verified": None, "reviewer_verdict": "escalate",
                "test_audit_passed": False, "zero_diff": False}
    task = {"task_id": "t", "status": "failed", "error": "verification failed", "rework_count": 0,
            "events": [{"seq": 1, "event_type": "cli_event", "message": "raw event"},
                       {"seq": 2, "event_type": "failed", "message": "verification failed"}],
            "last_event_seq": 2,
            "rounds": [{"round": 1, "coder_summary": "first attempt", "host_verification": check,
                        "completion_evidence": evidence, "ai_review": {
                            "decision": "escalated", "verdict": "escalate", "summary": "test failed", "tests_passed": False,
                        }}]}
    summary = summarize_tool_result("get_cli_task", {"task": task})["task"]
    assert summary["error"] == "verification failed"
    assert summary["host_verification"]["failures"] == [
        {"command": "node web/tests/goals_inline.cjs", "returncode": 1}]
    assert summary["host_verification"]["snapshot_matches"] is False
    assert summary["ai_review"]["decision"] == "escalated"
    assert summary["ai_review"]["test_audit_passed"] is False and "tests_passed" not in summary["ai_review"]
    assert summary["completion_evidence"] == evidence
    assert summary["final_message"] == "first attempt"
    assert [e["seq"] for e in summary["events"]] == [2]
    assert "verbose diagnostic" not in json.dumps(summary)

    task.update(status="queued", rework_count=1, error=None, final_message="old", ai_review={"summary": "old"})
    resumed = summarize_tool_result("resume_cli_task", {"task": task})["task"]
    assert resumed["next_action"] == "wait_cli_task"
    assert not {"host_verification", "ai_review", "final_message", "completion_evidence"} & resumed.keys()

    task.update(status="waiting_for_approval", rework_count=0, approval={"checkpoint_round": 1, "status": "pending"})
    restored = summarize_tool_result("wait_cli_task", {"task": task})["task"]
    assert restored["approval"]["checkpoint_round"] == 1 and restored["next_action"] == "open_harness_ui"
    assert not {"host_verification", "ai_review", "final_message", "completion_evidence"} & restored.keys()

    long_report = "x" * 2000
    research_task = {"task_id": "r", "status": "completed", "cli_spec": {"role": "researcher"}, "final_message": long_report}
    coder_task = {"task_id": "c", "status": "completed", "cli_spec": {"role": "coder"}, "final_message": long_report}
    assert summarize_tool_result("wait_cli_task", {"task": research_task})["task"]["final_message"] == long_report
    assert len(summarize_tool_result("wait_cli_task", {"task": coder_task})["task"]["final_message"]) == 1401


@pytest.mark.parametrize("length", [4344, 4800, 6000])
def test_standalone_reviewer_report_budget(length):
    report = "评" * length
    task = {"status": "completed", "cli_spec": {"role": "reviewer"}, "final_message": report}
    message = summarize_tool_result("wait_cli_task", {"task": task})["task"]["final_message"]
    assert message == (report if length <= 4800 else report[:4800] + "…")


def test_rework_summary_exposes_current_verification_and_clears_previous_verdict(tmp_path):
    engine = TaskEngine(mode="test")
    tid = engine.start_cli_task("edit", str(tmp_path), sandbox="workspace-write")["task_id"]
    assert engine.mark_cli_running(tid)[0]
    engine.record_cli_process_exit(tid)
    verification = {"all_passed": False, "total": 1, "failed_count": 1, "results": []}
    engine.record_cli_round_progress(tid, ["a.py"], "1 file", host_verification=verification, zero_diff=False)
    ok, waiting = engine.wait_for_task(tid, timeout_sec=0)
    assert ok and waiting["timed_out"] is True
    brief = summarize_tool_result("wait_cli_task", waiting)["task"]
    assert brief["host_verification"] == {"all_passed": False, "total": 1, "failed_count": 1}
    assert brief["completion_evidence"] == {
        "process_exit_ok": True, "host_verified": False, "reviewer_verdict": None,
        "test_audit_passed": None, "zero_diff": False,
    }
    review = {"decision": "auto_rework", "tests_passed": False, "host_verification": verification}
    assert engine.auto_rework_cli_task(tid, "revert change", ai_review=review)[0]
    assert engine.mark_cli_running(tid)[0]
    ok, task = engine.complete_cli_task(tid, final_message="Reverted. No changes.")
    assert ok and task["ai_review"] is None
    # Earlier daemon snapshots can still contain a stale task-level verdict.
    task["ai_review"] = review
    for name in ("wait_cli_task", "get_cli_task"):
        brief = summarize_tool_result(name, {"task": task})["task"]
        assert brief["status"] == "completed" and brief["final_message"] == "Reverted. No changes."
        assert "ai_review" not in brief and "host_verification" not in brief


def test_reissued_approval_only_shows_verdict_for_its_snapshot(tmp_path):
    engine = TaskEngine(mode="test")
    tid = engine.start_cli_task("edit", str(tmp_path), sandbox="workspace-write")["task_id"]
    assert engine.mark_cli_running(tid)[0]
    args = (tid, "review", ["a.py"], "stat", "diff")
    assert engine.set_cli_waiting_approval(*args, snapshot=("base", "first"),
        host_verification={"all_passed": True}, ai_review={"decision": "auto_approved"})[0]
    ok, task = engine.set_cli_waiting_approval(*args, snapshot=("base", "second"), ai_review={"decision": "escalated"})
    assert ok
    brief = summarize_tool_result("wait_cli_task", {"task": task})["task"]
    assert brief["ai_review"] == {"decision": "escalated"} and "host_verification" not in brief


def test_engine_readonly_and_timer_progression() -> None:
    eng = TaskEngine(mode="test")
    t = eng.start_task(label="timer-job", duration_sec=4, total_steps=4)
    tid = t["task_id"]
    assert t["status"] == TaskStatus.QUEUED.value

    # Read-only get_task must NOT advance state even after calling multiple times
    for _ in range(5):
        snap = eng.get_task(tid)
        assert snap is not None
        assert snap["status"] == TaskStatus.QUEUED.value
        assert snap["current_step"] == 0

    # Manual advance moves queued -> running -> steps -> completed
    ok, res = eng.advance_task(tid)
    assert ok and res["status"] == TaskStatus.RUNNING.value
    for expected_step in range(1, 5):
        ok, res = eng.advance_task(tid)
        assert ok
        assert res["current_step"] == expected_step
    assert res["status"] == TaskStatus.COMPLETED.value


def test_engine_approval_cases() -> None:
    eng = TaskEngine(mode="test", approval_ttl_sec=60)
    t = eng.start_task(label="apr-job", duration_sec=10, total_steps=4, require_approval=True, approval_step=2)
    tid = t["task_id"]

    eng.advance_task(tid)  # running
    eng.advance_task(tid)  # step 1
    eng.advance_task(tid)  # step 2 -> waiting_for_approval
    snap = eng.get_task(tid)
    assert snap is not None
    assert snap["status"] == TaskStatus.WAITING_FOR_APPROVAL.value
    aid = snap["approval"]["approval_id"]

    # Unapproved: tick() must not advance
    assert eng.tick() == 0
    assert eng.get_task(tid)["status"] == TaskStatus.WAITING_FOR_APPROVAL.value

    # Wrong task_id / wrong approval_id rejected
    ok, _ = eng.submit_approval("task_wrong", aid, "approve", "test", True)
    assert not ok
    ok, _ = eng.submit_approval(tid, "apr_wrong", "approve", "test", True)
    assert not ok

    # Valid approval resumes task
    ok, res = eng.submit_approval(tid, aid, "approve", "localhost_web_ui", True)
    assert ok
    assert res["status"] == TaskStatus.RUNNING.value

    # Duplicate approval rejected
    ok, msg = eng.submit_approval(tid, aid, "approve", "localhost_web_ui", True)
    assert not ok
    assert "Duplicate" in str(msg)


def test_engine_approval_reject_and_expiry() -> None:
    # Rejection stops task permanently
    eng = TaskEngine(mode="test", approval_ttl_sec=60)
    t = eng.start_task(label="rej-job", duration_sec=10, total_steps=4, require_approval=True, approval_step=2)
    tid = t["task_id"]
    for _ in range(3):
        eng.advance_task(tid)
    aid = eng.get_task(tid)["approval"]["approval_id"]

    ok, res = eng.submit_approval(tid, aid, "reject", "localhost_web_ui", True)
    assert ok
    assert res["status"] == TaskStatus.CANCELLED.value
    assert eng.tick() == 0

    # Expiry fails task
    eng_exp = TaskEngine(mode="test", approval_ttl_sec=0)
    t2 = eng_exp.start_task(label="exp-job", duration_sec=10, total_steps=4, require_approval=True, approval_step=2)
    tid2 = t2["task_id"]
    for _ in range(3):
        eng_exp.advance_task(tid2)
    aid2 = eng_exp.get_task(tid2)["approval"]["approval_id"]
    time.sleep(0.05)
    ok, err = eng_exp.submit_approval(tid2, aid2, "approve", "localhost_web_ui", True)
    assert not ok
    assert "expired" in str(err).lower()
    assert eng_exp.get_task(tid2)["status"] == TaskStatus.FAILED.value


def test_engine_steer_verbatim() -> None:
    eng = TaskEngine(mode="test")
    t = eng.start_task(label="steer-job", duration_sec=20, total_steps=4)
    tid = t["task_id"]
    verbatim = "DO NOT PARAPHRASE: keep exact token `XYZ-987` & line\nbreak"
    ok, res = eng.steer_task(tid, verbatim)
    assert ok
    assert res["steering_messages"][0]["instruction"] == verbatim


def test_mode_a_mcp_stdio_end_to_end(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs_a"
    fake_cli = tmp_path / "fake_codex.py"
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import json, threading\n"
        "print(json.dumps({'thread_id': 'mode-a-thread'}), flush=True)\n"
        "threading.Event().wait()\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)

    async def _run() -> None:
        params = StdioServerParameters(
            command=VENV_PYTHON,
            args=[SERVER_SCRIPT, "--mode", "a", "--log-dir", str(log_dir)],
            env={**os.environ, "CODEX_BIN": str(fake_cli)},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init_res = await session.initialize()
                assert init_res.server_info.name == "ajia-harness-a"

                tools_res = await session.list_tools()
                tools_by_name = {t.name: t for t in tools_res.tools}
                tool_names = set(tools_by_name)
                expected_app_only = {
                    "app_watch_task",
                    "app_list_tasks",
                    "app_get_task_brief",
                    "app_get_task_diff",
                    "app_resolve_approval",
                    "app_rollback_round",
                    "app_prune_tasks",
                    "app_retry_task",
                    "app_resume_task",
                    "app_cancel_task",
                    "app_set_ui_preferences",
                }
                assert {
                    "start_cli_task",
                    "accept_cli_task_notice",
                    "wait_cli_task",
                    "inspect_cli_task",
                    "get_cli_task",
                    "list_cli_tasks",
                    "cancel_cli_task",
                    "steer_cli_task",
                    "rework_cli_task",
                    "resume_cli_task",
                    "list_cli_roles",
                    "open_harness_ui",
                    *expected_app_only,
                } == tool_names
                assert not (
                    {"start_mock_task", "long_running_mock_tool", "simulate_mock_approval", "run_codex_exec"}
                    & tool_names
                )

                # Verify MCP App tool metadata & visibility isolation
                for app_tool in expected_app_only:
                    assert tools_by_name[app_tool].meta == {"ui": {"visibility": ["app"]}}
                open_ui_meta = tools_by_name["open_harness_ui"].meta or {}
                assert open_ui_meta["ui"]["resourceUri"] == "ui://ajia-harness/app.html"
                entry_types = {e["type"] for e in open_ui_meta["com.google.antigravity/ui"]["entrypoints"]}
                assert entry_types == {"aux_pane", "global"}
                wait_ui_meta = (tools_by_name["wait_cli_task"].meta or {}).get("ui", {})
                assert "resourceUri" not in wait_ui_meta
                for name in ("start_cli_task", "get_cli_task", "list_cli_tasks", "wait_cli_task",
                             "resume_cli_task", "rework_cli_task", "list_cli_roles"):
                    assert tools_by_name[name].input_schema["properties"]["detail"]["default"] == "summary"

                # Verify MCP App resource registration & HTML bundle
                res_list = await session.list_resources()
                ui_res = next(r for r in res_list.resources if str(r.uri) == "ui://ajia-harness/app.html")
                assert ui_res.mime_type == "text/html;profile=mcp-app"
                read_res = await session.read_resource("ui://ajia-harness/app.html")
                html_body = read_res.contents[0].text
                assert "<!doctype html>" in html_body.lower()
                assert len(html_body.encode("utf-8")) < 10 * 1024 * 1024

                # Start CLI task, steer, get (read-only), cancel
                start_res = await session.call_tool(
                    "start_cli_task",
                    {"prompt": "inspect only", "repo_root": str(tmp_path), "sandbox": "read-only"},
                )
                receipt = json.loads(start_res.content[0].text)["task"]
                tid = receipt["task_id"]
                assert "cli_spec" not in receipt

                steer_res = await session.call_tool("steer_cli_task", {"task_id": tid, "instruction": "keep-exact-a"})
                assert json.loads(steer_res.content[0].text)["ok"] is True

                get_res = await session.call_tool("get_cli_task", {"task_id": tid})
                assert json.loads(get_res.content[0].text)["task"]["steering_messages"][0]["instruction"] == "keep-exact-a"
                full = await session.call_tool("get_cli_task", {"task_id": tid, "detail": "full"})
                assert json.loads(full.content[0].text)["task"]["cli_spec"]["prompt"] == "inspect only"
                listed = await session.call_tool("list_cli_tasks", {})
                row, = json.loads(listed.content[0].text)["tasks"]
                assert row["task_id"] == tid and "events" not in row and "cli_spec" not in row
                roles = await session.call_tool("list_cli_roles", {})
                assert all("prompt_prefix" not in role for role in json.loads(roles.content[0].text)["roles"].values())

                cancel_res = await session.call_tool("cancel_cli_task", {"task_id": tid, "reason": "pytest_cancel"})
                assert json.loads(cancel_res.content[0].text)["result"]["status"] == "cancelled"

    anyio.run(_run)

    # Verify wire log and lifecycle log recorded initialize + tool_call_dispatch + stdin_eof
    proto_lines = (log_dir / "protocol_mode_a.jsonl").read_text(encoding="utf-8").splitlines()
    methods = [json.loads(line)["message"].get("method") for line in proto_lines]
    assert "initialize" in methods
    assert "tools/call" in methods
    life_text = (log_dir / "lifecycle_mode_a.log").read_text(encoding="utf-8")
    assert "mcp_initialize_request" in life_text
    assert "stdin_eof" in life_text or "server_stopped" in life_text


def test_mode_b_daemon_persists_across_mcp_reconnect_and_web_approval(tmp_path: Path) -> None:
    port = 18766
    url = f"http://127.0.0.1:{port}"
    state_file = tmp_path / "daemon_state.json"
    pid_file = tmp_path / "daemon.pid"
    dlog_dir = tmp_path / "daemon_logs"
    mlog_dir = tmp_path / "mcp_b_logs"

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    (repo / "app.txt").write_text("v0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    fake_cli = tmp_path / "fake_codex_b.py"
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv\n"
        "cwd = Path(args[args.index('-C') + 1])\n"
        "print(json.dumps({'thread_id': 'mode-b-thread'}), flush=True)\n"
        "if args[args.index('-s') + 1] == 'read-only':\n"
        "    assert 'model_reasoning_effort=\"high\"' in args\n"
        "    assert (cwd / 'app.txt').read_text() == 'v0\\n'\n"
        "    print(json.dumps({'type': 'result', 'result': 'app.txt:1 has v0'}), flush=True)\n"
        "    sys.exit(0)\n"
        "if 'resume' not in args:\n"
        "    assert '[UPSTREAM HANDOFF' in args[-1] and 'app.txt:1 has v0' in args[-1]\n"
        "    (cwd / 'app.txt').write_text('v1\\n', encoding='utf-8')\n"
        "else:\n"
        "    assert 'apply v2-reworked' in args[-1]\n"
        "    (cwd / 'app.txt').write_text('v2-reworked\\n', encoding='utf-8')\n"
        "print(json.dumps({'type': 'result', 'result': 'done'}), flush=True)\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    env = {**os.environ, "CODEX_BIN": str(fake_cli), "CLI_ROLES_FILE": str(BASE_DIR / "agents.json"),
           "AJIA_HARNESS_APPROVAL_TOKEN": "test-mcp-app-token"}

    proc = subprocess.Popen(
        [
            VENV_PYTHON,
            DAEMON_SCRIPT,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--state-file",
            str(state_file),
            "--pid-file",
            str(pid_file),
            "--log-dir",
            str(dlog_dir),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Wait for daemon health
        for _ in range(30):
            try:
                with urllib.request.urlopen(f"{url}/health", timeout=1.0) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        task_id_holder: list[str] = []

        async def _session_1() -> None:
            params = StdioServerParameters(
                command=VENV_PYTHON,
                args=[SERVER_SCRIPT, "--mode", "b", "--daemon-url", url, "--log-dir", str(mlog_dir)],
                env=env,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    research = {"role": "researcher", "repo_root": str(repo), "prompt": "Locate the initial value."}
                    invalid = await session.call_tool("start_cli_task", {**research, "sandbox": "workspace-write"})
                    assert invalid.is_error and "read-only" in invalid.content[0].text
                    started = await session.call_tool("start_cli_task", research)
                    assert not started.is_error
                    receipt = json.loads(started.content[0].text)["task"]
                    assert receipt["role"] == "researcher" and receipt["agent"] == "codex"
                    res = await session.call_tool(
                        "start_cli_task",
                        {
                            "prompt": "Update the value from the research.",
                            "depends_on": [receipt["task_id"]],
                            "repo_root": str(repo),
                            "sandbox": "workspace-write",
                            "auto_review": False,
                        },
                    )
                    payload = json.loads(res.content[0].text)
                    assert not res.is_error
                    task_id_holder.append(payload["task"]["task_id"])
                    waited = await session.call_tool("wait_cli_task", {"task_id": receipt["task_id"], "timeout_sec": 10})
                    report = json.loads(waited.content[0].text)["task"]
                    assert report["status"] == "completed" and report["final_message"] == "app.txt:1 has v0"
                    assert "approval" not in report

        # Run session 1 and disconnect completely (MCP stdio process exits)
        anyio.run(_session_1)
        tid = task_id_holder[0]

        # Wait for daemon background worker to finish round 1 and enter waiting_for_approval
        approval_id = None
        for _ in range(40):
            with urllib.request.urlopen(f"{url}/tasks/{tid}", timeout=1.0) as r:
                t = json.loads(r.read().decode("utf-8"))["task"]
                if t["status"] == "waiting_for_approval":
                    approval_id = t["approval"]["approval_id"]
                    break
            time.sleep(0.1)
        assert approval_id is not None

        # Reconnect in session 2, inspect waiting task, and trigger rework_cli_task via Mode B MCP
        async def _session_2_check_and_rework() -> None:
            params = StdioServerParameters(
                command=VENV_PYTHON,
                args=[SERVER_SCRIPT, "--mode", "b", "--daemon-url", url, "--log-dir", str(mlog_dir)],
                env=env,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.call_tool("get_cli_task", {"task_id": tid})
                    data = json.loads(res.content[0].text)
                    assert data["task"]["status"] == "waiting_for_approval"
                    assert "approval_url" in data

                    # Inspect diff and file content over MCP (zero cross-workspace file reads)
                    diff_res = await session.call_tool("inspect_cli_task", {"task_id": tid, "mode": "diff"})
                    diff_data = json.loads(diff_res.content[0].text)
                    assert not diff_res.is_error and "v1" in diff_data["diff"]
                    assert diff_data["changed_files"] == ["app.txt"]

                    file_res = await session.call_tool(
                        "inspect_cli_task",
                        {"task_id": tid, "mode": "file", "file_path": "app.txt", "start_line": 1, "end_line": 1},
                    )
                    file_data = json.loads(file_res.content[0].text)
                    assert not file_res.is_error and file_data["content"] == "v1\n"

                    rw_res = await session.call_tool(
                        "rework_cli_task",
                        {"task_id": tid, "feedback": "apply v2-reworked"},
                    )
                    rw_data = json.loads(rw_res.content[0].text)
                    assert not rw_res.is_error
                    assert rw_data["task"]["rework_count"] == 1
                    assert "cli_spec" not in rw_data["task"]
                    assert "final_message" not in rw_data["task"]

        anyio.run(_session_2_check_and_rework)

        # Wait for round 2 (rework) to reach waiting_for_approval
        second_approval_id = None
        for _ in range(40):
            with urllib.request.urlopen(f"{url}/tasks/{tid}", timeout=1.0) as r:
                t = json.loads(r.read().decode("utf-8"))["task"]
                if t["status"] == "waiting_for_approval" and t["rework_count"] == 1:
                    second_approval_id = t["approval"]["approval_id"]
                    break
            time.sleep(0.1)
        assert second_approval_id is not None and second_approval_id != approval_id

        # Web approval requires the daemon's local approval.token; unauthenticated POST is rejected.
        token = (tmp_path / "approval.token").read_text(encoding="utf-8").strip()
        assert token
        form = urllib.parse.urlencode(
            {
                "task_id": tid,
                "approval_id": second_approval_id,
                "decision": "approve",
            }
        ).encode("utf-8")
        unauth_req = urllib.request.Request(f"{url}/approve-form", data=form, method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(unauth_req, timeout=2.0)
        assert exc_info.value.code == 403

        req = urllib.request.Request(
            f"{url}/approve-form", data=form, headers={"X-Approval-Token": token}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=2.0) as r:
            assert r.status == 200

        with urllib.request.urlopen(f"{url}/tasks/{tid}", timeout=1.0) as r:
            final_t = json.loads(r.read().decode("utf-8"))["task"]
            assert final_t["status"] == "completed"
        assert (repo / "app.txt").read_text(encoding="utf-8") == "v2-reworked\n"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_mode_b_mcp_app_tools_and_approval_flow(tmp_path: Path) -> None:
    port = 18767
    url = f"http://127.0.0.1:{port}"
    state_file = tmp_path / "daemon_state.json"
    pid_file = tmp_path / "daemon.pid"
    dlog_dir = tmp_path / "daemon_logs"
    mlog_dir = tmp_path / "mcp_app_logs"

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    (repo / "app.txt").write_text("v0\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )

    fake_cli = tmp_path / "fake_codex_app.py"
    fake_cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv\n"
        "cwd = Path(args[args.index('-C') + 1])\n"
        "print(json.dumps({'thread_id': 'mcp-app-thread'}), flush=True)\n"
        "(cwd / 'app.txt').write_text('v1-mcp-app\\n', encoding='utf-8')\n"
        "print(json.dumps({'type': 'result', 'result': 'updated app.txt'}), flush=True)\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    env = {**os.environ, "CODEX_BIN": str(fake_cli), "AJIA_HARNESS_APPROVAL_TOKEN": "test-mcp-app-token"}

    proc = subprocess.Popen(
        [
            VENV_PYTHON,
            DAEMON_SCRIPT,
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--state-file",
            str(state_file),
            "--pid-file",
            str(pid_file),
            "--log-dir",
            str(dlog_dir),
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(30):
            try:
                with urllib.request.urlopen(f"{url}/health", timeout=1.0) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.1)

        async def _run() -> None:
            params = StdioServerParameters(
                command=VENV_PYTHON,
                args=[SERVER_SCRIPT, "--mode", "b", "--cli-only", "--daemon-url", url, "--log-dir", str(mlog_dir)],
                env=env,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()

                    # Open dashboard with empty args {} (entrypoint contract)
                    dash = await session.call_tool("open_harness_ui", {})
                    assert not dash.is_error
                    assert dash.structured_content["view"] == "dashboard"
                    assert dash.structured_content["counts"]["total"] == 0

                    # Dispatch write task and wait for its JSON status
                    started = await session.call_tool(
                        "start_cli_task",
                        {
                            "prompt": "edit app.txt",
                            "repo_root": str(repo),
                            "sandbox": "workspace-write",
                            "auto_review": False,
                        },
                    )
                    tid = json.loads(started.content[0].text)["task"]["task_id"]

                    waited = await session.call_tool("wait_cli_task", {"task_id": tid, "timeout_sec": 30})
                    assert not waited.is_error
                    assert waited.structured_content is None
                    wait_body = json.loads(waited.content[0].text)
                    assert wait_body["mode"] == "b_adapter"
                    assert wait_body["timed_out"] is False
                    assert wait_body["task"]["status"] == "waiting_for_approval"
                    approval = wait_body["task"]["approval"]
                    aid = approval["approval_id"]
                    assert "diff_preview" not in approval and approval["changed_files"]
                    assert wait_body["task"]["next_action"] == "open_harness_ui"
                    assert "cli_spec" not in wait_body["task"]
                    assert wait_body["approval_url"] == f"{url}/approve?task_id={tid}&approval_id={aid}"
                    cursor = wait_body["task"]["last_event_seq"]
                    full = await session.call_tool("wait_cli_task", {"task_id": tid, "detail": "full", "after_seq": cursor})
                    full_task = json.loads(full.content[0].text)["task"]
                    assert full_task["approval"]["diff_preview"] and full_task["events"] == []
                    assert full_task["last_event_seq"] == cursor

                    opened = await session.call_tool("open_harness_ui", {"task_id": tid})
                    assert not opened.is_error
                    pane_brief = opened.structured_content
                    assert pane_brief["view"] == "brief"
                    assert pane_brief["task"]["task_id"] == tid
                    assert pane_brief["approval"]["approval_id"] == aid
                    assert pane_brief["approval"]["has_diff"] is True
                    assert "diff_preview" not in pane_brief["approval"]

                    # App-only list & brief
                    listed = await session.call_tool("app_list_tasks", {})
                    assert listed.structured_content["counts"]["waiting_for_approval"] == 1
                    brief = await session.call_tool("app_get_task_brief", {"task_id": tid, "approval_id": aid})
                    assert brief.structured_content["view"] == "brief"
                    assert brief.structured_content["has_diff"] is True
                    assert "diff_preview" not in brief.structured_content["approval"]

                    # Lazy per-file diff loading
                    diff_res = await session.call_tool("app_get_task_diff", {"task_id": tid, "file_path": "app.txt"})
                    assert not diff_res.is_error
                    parsed = diff_res.structured_content["parsed_diff"]
                    assert parsed["total_files"] == 1
                    assert parsed["files"][0]["path"] == "app.txt"
                    assert parsed["files"][0]["additions"] == 1

                    # App-only approve merges worktree and records mcp_app_ui source
                    rollback = {"task_id": tid, "protocol_version": 2, "target_round": 1, "mode": "prepare_approval",
                                "request_id": "restore-from-brief", "expected_event_seq": brief.structured_content["task"]["last_event_seq"]}
                    restored = await session.call_tool("app_rollback_round", rollback)
                    assert not restored.is_error
                    restored_task = restored.structured_content["task"]
                    assert restored_task["approval"]["approval_id"] != aid
                    aid = restored_task["approval"]["approval_id"]
                    replay = await session.call_tool("app_rollback_round", rollback)
                    assert not replay.is_error and replay.structured_content["task"]["approval"]["approval_id"] == aid
                    stale = await session.call_tool("app_rollback_round", rollback | {"request_id": "other-tab"})
                    assert stale.is_error and "刷新" in stale.structured_content["error"]
                    approved = await session.call_tool(
                        "app_resolve_approval",
                        {"task_id": tid, "approval_id": aid, "decision": "approve", "protocol_version": 2},
                    )
                    assert not approved.is_error
                    assert approved.structured_content["ok"] is True
                    assert approved.structured_content["task"]["status"] == "completed"
                    assert approved.structured_content["task"]["approval"]["resolution_source"] == "mcp_app_ui"

                    # Historical diff still works via saved preview fallback after worktree cleanup
                    hist_diff = await session.call_tool("app_get_task_diff", {"task_id": tid})
                    assert not hist_diff.is_error
                    assert hist_diff.structured_content["parsed_diff"]["files"][0]["path"] == "app.txt"

                    # Prune terminal tasks
                    pruned = await session.call_tool("app_prune_tasks", {})
                    assert not pruned.is_error
                    assert pruned.structured_content["pruned_count"] == 1

        anyio.run(_run)
        assert (repo / "app.txt").read_text(encoding="utf-8") == "v1-mcp-app\n"
    finally:
        proc.terminate()
        proc.wait(timeout=5)
