"""Socket-free coverage for the dashboard and localhost approval API."""

import asyncio
import html
import io
import json
import os
import shutil
import subprocess
import sys
import urllib.error
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlencode, urlsplit

import anyio
import pytest
from mcp import ClientSession

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness import cli_orchestrator, daemon, server
from ajia_harness.diff_parser import parse_unified_diff
from ajia_harness.task_engine import TaskEngine


ROOT = Path(__file__).resolve().parents[1]

DIFF = """diff --git a/example.txt b/example.txt
index 111..222 100644
--- a/example.txt
+++ b/example.txt
@@ -2,3 +2,3 @@ function
 context
-old
+new
 tail
\\ No newline at end of file
@@ -10 +10,2 @@
-last
+next
+extra
"""


@pytest.fixture
def api(tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    monkeypatch.setattr(daemon, "WEB_DIR", assets)
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = Mock()
    state = daemon.DaemonState(engine, dispatcher, Mock(), "127.0.0.1", 18923)
    return state, assets, in_memory_requests(state)


def in_memory_requests(state):
    handler_cls = daemon.make_handler(state)

    def request(method, path, body=b"", headers=None):
        handler = object.__new__(handler_cls)
        handler.path = path
        handler.client_address = ("127.0.0.1", 0)
        eff_headers = {"X-Approval-Token": state.approval_token} if headers is None else headers
        handler.headers = {"Content-Length": str(len(body)), **eff_headers}
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        codes, response_headers = [], {}
        handler.send_response = lambda code, *_: codes.append(int(code))
        handler.send_header = lambda key, value: response_headers.update({key: value})
        handler.end_headers = lambda: None
        getattr(handler, f"do_{method}")()
        result = handler.wfile.getvalue()
        assert int(response_headers["Content-Length"]) == len(result)
        return codes[0], response_headers, result

    return request


def approval_task(state):
    task = state.engine.start_cli_task(prompt="edit", repo_root=".")
    tid = task["task_id"]
    state.engine.set_cli_waiting_approval(tid, "edit", ["example.txt", "missing.txt"], "stat", DIFF)
    return state.engine.get_task(tid)


@pytest.mark.parametrize(("decision", "passes"), [("approve", True), ("approved", False)])
def test_mode_b_app_returns_long_combined_verification_outcome(api, tmp_path, monkeypatch, decision, passes):
    state, _, request = api
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()

    git("init")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    git("commit", "--allow-empty", "-m", "base")
    commands = [[sys.executable, "-c", "from pathlib import Path; "
                 "assert Path('result.txt').is_file() and Path('target.txt').read_text() == 'compatible'"],
                [sys.executable, "-c", "pass"]]
    rules = [
        {"name": name, "match": [pattern], "command": commands[-1], "timeout_sec": timeout}
        for name, pattern, timeout in [("result", "*.txt", 30), ("specific", "result.txt", 40), ("python", "*.py", 90)]
    ]
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({"prechecks": rules, "review_policy": {"repo_verify_commands": {str(repo): commands}}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    monkeypatch.setenv("AJIA_HARNESS_APPROVAL_TOKEN", state.approval_token)
    engine = state.engine
    state.dispatcher = daemon.CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees")

    elapsed = 0
    verification_delay = 75 if passes else 150
    calls = []
    verify = cli_orchestrator.run_host_verifications

    def slow_verification(commands, cwd, **kwargs):
        nonlocal elapsed
        assert kwargs["timeout_sec"] == 180
        result = verify(commands, cwd, **kwargs)
        # Advance the HTTP client's clock while running the real verification commands.
        elapsed += verification_delay
        if passes and elapsed == verification_delay:
            git("commit", "--allow-empty", "-m", "target moved during verification")
        return result

    def urlopen(req, *, timeout):
        method = req.get_method()
        calls.append((method, timeout))
        url = urlsplit(req.full_url)
        started = elapsed
        path = url.path + (f"?{url.query}" if url.query else "")
        headers = {key.title(): value for key, value in req.header_items()}
        code, headers, raw = request(method, path, req.data or b"", headers=headers)
        if elapsed - started > timeout:
            raise TimeoutError("simulated approval response timeout")
        response = io.BytesIO(raw)
        if code >= 400:
            raise urllib.error.HTTPError(req.full_url, code, "approval failed", headers, response)
        response.status = code
        return response

    monkeypatch.setattr(cli_orchestrator, "run_host_verifications", slow_verification)
    monkeypatch.setattr(server.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(server.signal, "signal", lambda *_: None)

    async def call_approval(task_id, approval_id):
        loop = asyncio.get_running_loop()
        real_time = loop.time
        clock_offset = 0
        monkeypatch.setattr(loop, "time", lambda: real_time() + clock_offset)
        client_write, server_read = anyio.create_memory_object_stream(10)
        server_write, client_read = anyio.create_memory_object_stream(10)
        http_pending = anyio.Event()
        http_ready = anyio.Event()
        progress_updates = []

        @asynccontextmanager
        async def stdio_streams():
            yield server_read, server_write

        async def run_sync(function, *args):
            # Keep the HTTP worker await pending while the virtual clock advances.
            http_pending.set()
            await http_ready.wait()
            return function(*args)

        async def advance_clock():
            nonlocal clock_offset
            await http_pending.wait()
            for _ in range(6):
                clock_offset += 25
                # Let asyncio dispatch timers that just became due before advancing again.
                await anyio.lowlevel.checkpoint()
                await anyio.wait_all_tasks_blocked()
            http_ready.set()

        monkeypatch.setattr(server, "stdio_server", stdio_streams)
        monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
        with anyio.fail_after(200):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(server.run_server, "b", state.base_url, tmp_path / "logs")
                async with client_write, client_read, ClientSession(client_read, client_write) as session:
                    await session.initialize()
                    tasks.start_soon(advance_clock)
                    started = anyio.current_time()
                    with anyio.fail_after(60) as deadline:
                        async def renew_deadline(progress, total, message):
                            progress_updates.append(progress)
                            deadline.deadline = anyio.current_time() + 60

                        result = await session.call_tool("app_resolve_approval", {
                            "task_id": task_id, "approval_id": approval_id, "decision": decision, "protocol_version": 2,
                        }, progress_callback=renew_deadline)
                    assert anyio.current_time() - started >= 150
                    assert len(progress_updates) >= 2
                    assert all(next_step > step for step, next_step in zip(progress_updates, progress_updates[1:]))
                    return result

    try:
        task = engine.start_cli_task("edit", str(repo), sandbox="workspace-write",
                                     review_policy={"verify_timeout_sec": 180})
        tid = task["task_id"]
        worktree, branch, base_branch, base_commit = daemon.WorktreeManager.create(repo, tid, state.dispatcher.worktree_root)
        assert engine.mark_cli_running(tid, worktree_path=str(worktree), worktree_branch=branch,
                                       base_branch=base_branch, base_commit=base_commit)[0]
        (worktree / "result.txt").write_text("task change", encoding="utf-8")
        changes = daemon.WorktreeManager.inspect_changes(worktree, base_commit=base_commit)
        ok, waiting = engine.set_cli_waiting_approval(
            tid, "edit", changes["changed_files"], changes["diff_stat"], changes["diff_preview"], snapshot=changes["snapshot"],
        )
        assert ok
        (repo / "target.txt").write_text("compatible" if passes else "incompatible", encoding="utf-8")
        git("add", "target.txt")
        git("commit", "-m", "advance target")
        target_head = git("rev-parse", "HEAD")

        result = anyio.run(call_approval, tid, waiting["approval"]["approval_id"])
        body = result.structured_content
        assert elapsed == 150
        assert calls == [("GET", 3), ("POST", 2 * (2 * 180 + 30 + 40 + 60))]
        assert body["mode"] == "b_adapter" and body["ok"] is passes
        assert result.is_error is not passes
        if passes:
            assert body["task"]["status"] == "completed"
            merge = body["task"]["approval"]["merge_info"]
            assert git("rev-parse", merge["merge_commit"]) == git("rev-parse", "HEAD")
            assert merge["verified_target_head"] == git("rev-parse", "HEAD^") != target_head
            assert merge["combined_tree_verified"] is True
            assert (repo / "result.txt").read_text(encoding="utf-8") == "task change"
        else:
            assert body["error"] == "候选组合树宿主机验证未通过"
            assert engine.get_task(tid)["approval"]["status"] == "pending"
            assert git("rev-parse", "HEAD") == target_head
    finally:
        state.dispatcher.shutdown()


def test_rollback_api_rejects_stale_version_and_invalid_request_fields(api):
    state, _, request = api
    task = approval_task(state)
    state.dispatcher = daemon.CliTaskDispatcher(state.engine)
    try:
        path = f"/api/tasks/{task['task_id']}/rollback"
        body = {"target_round": 1, "mode": "prepare_approval", "request_id": "tab-1",
                "expected_event_seq": task["last_event_seq"] - 1}
        code, _, raw = request("POST", path, json.dumps(body).encode())
        assert code == 409 and json.loads(raw) == {"ok": False, "error": "任务状态已更新，请刷新后重试"}
        for key, bad in (("request_id", "  "), ("request_id", "x" * 129), ("request_id", 1),
                         ("expected_event_seq", True), ("expected_event_seq", -1), ("expected_event_seq", 0.5)):
            code, _, raw = request("POST", path, json.dumps(body | {key: bad}).encode())
            assert code == 400 and key in json.loads(raw)["error"]
        assert state.engine.get_task(task["task_id"]) == task
    finally:
        state.dispatcher.shutdown()


def test_diff_hunks_and_line_numbers():
    result = parse_unified_diff(DIFF)
    assert (result["total_additions"], result["total_deletions"], result["total_files"], result["truncated"]) == (3, 2, 1, False)
    file = result["files"][0]
    assert {k: v for k, v in file.items() if k != "hunks"} == dict(
        path="example.txt", old_path=None, status="modified", additions=3, deletions=2, is_binary=False)
    first, second = file["hunks"]
    assert {k: v for k, v in first.items() if k != "lines"} == dict(
        header="@@ -2,3 +2,3 @@ function", old_start=2, old_count=3, new_start=2, new_count=3)
    assert first["lines"] == [
        dict(type="context", old_line=2, new_line=2, content="context"),
        dict(type="del", old_line=3, new_line=None, content="old"),
        dict(type="add", old_line=None, new_line=3, content="new"),
        dict(type="context", old_line=4, new_line=4, content="tail"),
        dict(type="meta", old_line=None, new_line=None, content="\\ No newline at end of file"),
    ]
    assert (second["old_count"], second["new_count"]) == (1, 2)
    assert second["lines"][-1] == dict(type="add", old_line=None, new_line=11, content="extra")


def test_diff_statuses_binary_and_quoted_paths():
    diff = r'''diff --git "a/\344\270\255\346\226\207.txt" "b/\344\270\255\346\226\207.txt"
new file mode 100644
--- /dev/null
+++ "b/\344\270\255\346\226\207.txt"
@@ -0,0 +1 @@
+你好
 diff ignored
'''.replace(' diff ignored\n', '') + '''diff --git a/old.txt b/old.txt
deleted file mode 100644
--- a/old.txt
+++ /dev/null
@@ -1 +0,0 @@
-gone
diff --git a/old name.txt b/new name.txt
similarity index 100%
rename from old name.txt
rename to new name.txt
diff --git a/image.png b/image.png
Binary files a/image.png and b/image.png differ
diff --git a/patch.bin b/patch.bin
GIT binary patch
literal 0
'''
    files = parse_unified_diff(diff)["files"]
    assert [f["path"] for f in files] == ["中文.txt", "old.txt", "new name.txt", "image.png", "patch.bin"]
    assert [f["status"] for f in files] == ["added", "deleted", "renamed", "modified", "modified"]
    assert files[2]["old_path"] == "old name.txt"
    assert files[0]["additions"] == files[1]["deletions"] == 1
    assert all(f["is_binary"] and not f["hunks"] for f in files[3:])


def test_diff_quoted_rename_and_escaped_characters():
    diff = r'''diff --git "a/old\tname.txt" "b/new\"name.txt"
rename from "old\tname.txt"
rename to "new\"name.txt"
'''
    file = parse_unified_diff(diff)["files"][0]
    assert (file["path"], file["old_path"], file["status"]) == ('new"name.txt', 'old\tname.txt', 'renamed')


def test_diff_truncation_placeholders_and_empty_input():
    result = parse_unified_diff(DIFF + '... [truncated 123 chars]\ndiff --git a/no b/no\n',
                                ["example.txt", "missing", "missing"])
    assert result["truncated"] is True
    assert result["total_files"] == 2
    assert result["files"][-1] == dict(path="missing", old_path=None, status="modified",
                                        additions=0, deletions=0, is_binary=False, hunks=[])
    assert parse_unified_diff("") == dict(files=[], total_additions=0, total_deletions=0, total_files=0, truncated=False)
    assert parse_unified_diff("", ["only"])["total_files"] == 1


def test_diff_truncation_drops_cut_off_header_paths():
    for cut_header in (
        "diff --git a/",
        "diff --git a/mcp_app/src/views/dashboard.ts b/mcp_app/src/vi",
        "--- a/mcp_app/src/views/dash",
    ):
        result = parse_unified_diff(
            f"{DIFF}{cut_header}\n... [truncated 999 chars]",
            ["example.txt", "mcp_app/src/views/dashboard.ts"],
        )
        assert result["truncated"] is True
        assert [f["path"] for f in result["files"]] == ["example.txt", "mcp_app/src/views/dashboard.ts"]

    rename_cut = parse_unified_diff(
        "diff --git a/old.ts b/new.ts\nrename from old.ts\nrename to ne\n... [truncated 10 chars]",
        ["new.ts"],
    )
    assert [(f["path"], f["old_path"], f["status"]) for f in rename_cut["files"]] == [("new.ts", "old.ts", "renamed")]

    plus_cut = parse_unified_diff(
        "diff --git a/app.ts b/app.ts\n--- a/app.ts\n+++ b/ap\n... [truncated 10 chars]",
        ["app.ts"],
    )
    assert [(f["path"], f["old_path"]) for f in plus_cut["files"]] == [("app.ts", None)]


def test_diff_plain_unified_and_header_like_content():
    files = parse_unified_diff('--- a/a\n+++ b/a\n@@ -1 +1 @@\n--- old\n+++ new\n')['files']
    assert len(files) == 1
    assert [line['content'] for line in files[0]['hunks'][0]['lines']] == ['-- old', '++ new']


def test_tasks_counts_and_filter(api):
    state, _, request = api
    for status in ("queued", "running", "waiting_for_approval", "completed", "failed", "cancelled"):
        task = state.engine.start_cli_task(prompt=status, repo_root=".")
        tid = task["task_id"]
        if status == "running":
            state.engine.mark_cli_running(tid)
        elif status == "waiting_for_approval":
            state.engine.set_cli_waiting_approval(tid, "edit", [], "", "")
        elif status == "completed":
            state.engine.complete_cli_task(tid)
        elif status == "failed":
            state.engine.fail_cli_task(tid, "oops")
        elif status == "cancelled":
            state.engine.cancel_task(tid)
    for suffix, size in (("", 6), ("?status=failed", 1), ("?status=unknown", 0)):
        code, _, raw = request("GET", "/api/tasks" + suffix)
        payload = json.loads(raw)
        assert code == 200
        assert payload["counts"] == dict(total=6, queued=1, running=1, waiting_for_approval=1, completed=1, failed=1, cancelled=1)
        assert len(payload["tasks"]) == size
        assert payload["daemon"]["pid"] == os.getpid()
        assert payload["daemon"]["base_url"] == state.base_url
        assert isinstance(payload["daemon"]["uptime_sec"], float)
        assert payload["daemon"]["uptime_sec"] >= 0


def test_tasks_empty(api):
    _, _, request = api
    payload = json.loads(request("GET", "/api/tasks")[2])
    assert payload["tasks"] == []
    assert all(count == 0 for count in payload["counts"].values())


@pytest.mark.parametrize("route", ["/api/approve?task_id={tid}", "/api/tasks/{tid}/approval"])
def test_get_approval(api, monkeypatch, route):
    state, _, request = api
    task = approval_task(state)
    apr = task["approval"]
    monkeypatch.setattr(daemon.time, "time", lambda: apr["expires_at"] - 12.5)
    url = route.format(tid=task["task_id"])
    code, _, raw = request("GET", url + ("&" if "?" in url else "?") + "approval_id=" + apr["approval_id"])
    payload = json.loads(raw)
    assert code == 200
    assert payload["task"] == task
    assert payload["approval"] == {**apr, "remaining_sec": 12, "is_pending": True}
    assert payload["parsed_diff"] == parse_unified_diff(DIFF, apr["changed_files"])
    monkeypatch.setattr(daemon.time, "time", lambda: apr["expires_at"] + 1)
    expired = json.loads(request("GET", url)[2])["approval"]
    assert expired["remaining_sec"] == 0 and expired["is_pending"] is False


def test_resolved_approval_is_not_pending(api, monkeypatch):
    state, _, request = api
    task = approval_task(state)
    rec = {**task, "approval": {**task["approval"], "status": "approved"}}
    monkeypatch.setattr(state.engine, "get_task", lambda _: rec)
    assert json.loads(request("GET", "/api/approve?task_id=x")[2])["approval"]["is_pending"] is False


def test_get_approval_errors(api):
    state, _, request = api
    task = approval_task(state)
    bare = state.engine.start_cli_task(prompt="bare", repo_root=".")
    cases = [("/api/approve", 400), ("/api/approve?task_id=", 400),
             ("/api/approve?task_id=missing", 404), ("/api/tasks/missing/approval", 404),
             (f'/api/approve?task_id={bare["task_id"]}', 400),
             (f'/api/tasks/{bare["task_id"]}/approval', 400)]
    for route in (f'/api/approve?task_id={task["task_id"]}&', f'/api/tasks/{task["task_id"]}/approval?'):
        cases.extend([(route + "approval_id=bad", 400), (route + "approval_id=", 400)])
    for url, expected in cases:
        code, headers, raw = request("GET", url)
        assert code == expected
        assert "error" in json.loads(raw)
        assert headers["Content-Type"].startswith("application/json")


@pytest.mark.parametrize("note", [None, "", "adjust this"])
@pytest.mark.parametrize("decision", ["approve", "reject", "rework"])
def test_post_approval_dispatch(api, decision, note):
    state, _, request = api
    state.dispatcher.resolve_approval.return_value = (True, {"status": "queued"})
    body = dict(task_id="t", approval_id="a", decision=decision, steer_note=note)
    code, _, raw = request("POST", "/api/approve", json.dumps(body).encode())
    assert code == 200 and json.loads(raw) == {"ok": True, "task": {"status": "queued"}}
    state.dispatcher.resolve_approval.assert_called_once_with(**body, source="localhost_web_ui", trusted=True)
    state.dispatcher.poll_and_dispatch.assert_called_once_with()


@pytest.mark.parametrize("body", [b'{', b'\xff', b'[]', b'null', b'1', b'"text"', b'', b'{}'] + [
    json.dumps({**dict(task_id="t", approval_id="a", decision="approve"), field: value}).encode()
    for field in ("task_id", "approval_id", "decision") for value in (None, "", "  ", 1, [], {})
] + [b'{"task_id":"t","approval_id":"a","decision":"approve","steer_note":false}'])
def test_post_approval_validation(api, body):
    state, _, request = api
    code, _, raw = request("POST", "/api/approve", body)
    assert code == 400 and json.loads(raw)["ok"] is False
    assert json.loads(raw)["error"]
    state.dispatcher.resolve_approval.assert_not_called()
    state.dispatcher.poll_and_dispatch.assert_not_called()


def test_post_approval_rejected_and_missing_note(api):
    state, _, request = api
    state.dispatcher.resolve_approval.return_value = (False, "approval expired")
    body = dict(task_id="t", approval_id="a", decision="invalid")
    code, _, raw = request("POST", "/api/approve", json.dumps(body).encode())
    assert code == 400 and json.loads(raw) == {"ok": False, "error": "approval expired"}
    state.dispatcher.resolve_approval.assert_called_once_with(**body, steer_note=None, source="localhost_web_ui", trusted=True)
    state.dispatcher.poll_and_dispatch.assert_not_called()


@pytest.mark.parametrize("route", ["/api/approve", "/approve-form"])
def test_post_approval_rejects_missing_or_invalid_credentials(api, route):
    state, _, request = api
    task = approval_task(state)
    state.dispatcher.resolve_approval.return_value = (True, {"status": "completed"})
    body = dict(task_id=task["task_id"], approval_id=task["approval"]["approval_id"],
                decision="approve", approval_token="wrong")
    encode = json.dumps if route == "/api/approve" else urlencode
    for headers in ({}, {"X-Approval-Token": "wrong", "Cookie": "approval_session=stale; approval_token=old"}):
        assert request("POST", route, encode(body).encode(), headers=headers)[0] == 403
    state.dispatcher.resolve_approval.assert_not_called()


def test_task_approval_rejects_conflicting_task_id(api):
    state, _, request = api
    body = json.dumps(dict(task_id="different", approval_id="a", decision="approve")).encode()
    code, _, raw = request("POST", "/api/tasks/t/approve", body)
    assert code == 400 and "task_id" in json.loads(raw)["error"]
    state.dispatcher.resolve_approval.assert_not_called()


def test_dashboard_ticket_requires_token_and_exchanges_for_session_cookie(api):
    state, _, request = api
    task = approval_task(state)
    tid, aid = task["task_id"], task["approval"]["approval_id"]
    approval_query = urlencode({"task_id": tid, "approval_id": aid})

    for bad_headers in ({}, {"X-Approval-Token": "wrong"}):
        assert request("POST", "/api/approval-ticket", b"{}", headers=bad_headers)[0] == 403

    code, response_headers, raw = request(
        "POST", "/api/approval-ticket", b"{}", headers={"X-Approval-Token": state.approval_token}
    )
    assert code == 200 and response_headers["Cache-Control"] == "no-store"
    ticket = json.loads(raw)["ticket"]
    assert ticket and ticket != state.approval_token

    # Redeeming the one-time ticket sets an HttpOnly session cookie and strips ticket from URL
    code, response_headers, _ = request("GET", f"/approve?{approval_query}&ticket={ticket}", headers={})
    assert code == 303 and response_headers["Location"] == f"/approve?{approval_query}"
    cookie_header = response_headers["Set-Cookie"]
    assert "approval_session=" in cookie_header and "HttpOnly" in cookie_header
    session_cookie = cookie_header.split(";", 1)[0]

    # Session cookie authorizes approval API; re-using the consumed ticket does not issue another cookie
    state.dispatcher.resolve_approval.return_value = (True, {"status": "completed"})
    body = json.dumps(dict(task_id=tid, approval_id=aid, decision="approve")).encode()
    assert request("POST", "/api/approve", body, headers={"Cookie": session_cookie})[0] == 200
    code, replay_headers, _ = request("GET", f"/approve?{approval_query}&ticket={ticket}", headers={})
    assert code == 200 and "Set-Cookie" not in replay_headers

    redacted = daemon.redact_sensitive_text(
        f"GET /approve?{approval_query}&ticket={ticket}&approval_token={state.approval_token} HTTP/1.1",
        state.approval_token,
    )
    assert ticket not in redacted and state.approval_token not in redacted
    assert "ticket=[REDACTED]" in redacted and "approval_token=[REDACTED]" in redacted


def test_approval_login_form_validates_token_and_sets_session(api):
    state, _, request = api
    code, _, raw = request("GET", "/approval-login?task_id=task+1&approval_id=a%262", headers={})
    assert code == 200 and b'name="approval_token"' in raw

    bad = urlencode({"task_id": "task 1", "approval_id": "a&2", "approval_token": "wrong"}).encode()
    code, headers, _ = request("POST", "/approval-login", bad, headers={})
    assert code == 403 and "Set-Cookie" not in headers

    good = urlencode({"task_id": "task 1", "approval_id": "a&2", "approval_token": state.approval_token}).encode()
    code, headers, _ = request("POST", "/approval-login", good, headers={})
    assert code == 303 and headers["Location"] == "/approve?task_id=task+1&approval_id=a%262"
    assert "approval_session=" in headers["Set-Cookie"]


@pytest.mark.parametrize("route, status", [("/tasks/prune", 200), ("/prune-form", 303)])
def test_prune_requires_authentication(api, tmp_path, monkeypatch, route, status):
    state, _, request = api
    active = approval_task(state)
    tid = state.engine.start_cli_task(prompt="finished", repo_root=str(tmp_path))["task_id"]
    worktree = tmp_path / "worktree"
    assert state.engine.mark_cli_running(tid, worktree_path=str(worktree), worktree_branch="test-branch")[0]
    assert state.engine.fail_cli_task(tid, "test failure")[0]
    finished = state.engine.get_task(tid)
    cleanup = Mock()
    monkeypatch.setattr(daemon.WorktreeManager, "cleanup", cleanup)

    for credentials in ({}, {"X-Approval-Token": "wrong", "Cookie": "approval_session=expired"}):
        assert request("POST", route, headers=credentials)[0] == 403
        assert state.engine.get_task(tid) == finished
        cleanup.assert_not_called()

    cookie = {"Cookie": f"approval_session={state.create_session()}"}
    code, headers, raw = request("POST", route, headers=cookie)
    assert code == status
    if route == "/prune-form":
        assert headers["Location"] == "/" and not raw
    else:
        assert json.loads(raw) == {"pruned": [finished]}
    assert state.engine.list_tasks() == [active]
    cleanup.assert_called_once_with(tmp_path, worktree, "test-branch")


def test_shutdown_requires_authentication(api):
    state, _, request = api
    for credentials in ({}, {"X-Approval-Token": "wrong"}):
        assert request("POST", "/shutdown", headers=credentials)[0] == 403
    state.dlog.log.assert_not_called()
    assert request("POST", "/shutdown", headers={"X-Approval-Token": state.approval_token})[0] == 200
    assert state.stop_event.wait(timeout=2)


def test_health_counts_queued_and_running_tasks(api):
    state, _, request = api
    queued = state.engine.start_task(label="queued")
    running = state.engine.start_task(label="running")
    finished = state.engine.start_task(label="finished")
    state.engine.advance_task(running["task_id"])
    state.engine.fail_task(finished["task_id"], error="test")
    approval_task(state)

    code, _, raw = request("GET", "/health", headers={})
    assert code == 200
    health = json.loads(raw)
    assert health["code_fingerprint"] == daemon.daemon_code_fingerprint() == server._CODE_FINGERPRINT
    assert health["active_tasks"] == 2
    assert state.engine.get_task(queued["task_id"])["status"] == "queued"
    assert state.engine.get_task(running["task_id"])["status"] == "running"


@pytest.mark.parametrize("status", ["queued", "running"])
def test_shutdown_if_idle_preserves_active_tasks(api, status):
    state, _, request = api
    task_id = state.engine.start_task(label=status)["task_id"]
    if status == "running":
        state.engine.advance_task(task_id)

    payload = b'{"if_idle":true}'
    code, _, raw = request("POST", "/shutdown", payload)
    assert code == 409
    assert json.loads(raw) == {"ok": False, "error": "Daemon has active tasks", "active_tasks": 1}
    assert not state.stop_event.is_set()
    assert state.engine.get_task(task_id)["status"] == status

    state.engine.fail_task(task_id, error="test")
    approval_task(state)
    state.server = Mock()
    shutdown_called = daemon.threading.Event()
    state.server.shutdown.side_effect = shutdown_called.set
    cookie = {"Cookie": f"approval_session={state.create_session()}"}
    code, _, raw = request("POST", "/shutdown", payload, headers=cookie)
    assert code == 200 and json.loads(raw)["ok"] is True
    assert state.stop_event.is_set() and shutdown_called.wait(2)
    assert request("POST", "/tasks", b"{}")[0] == 503


def test_shutdown_if_idle_defers_while_a_submission_is_in_progress(api, monkeypatch):
    state, _, request = api
    start_task = state.engine.start_task

    def submit(**kwargs):
        code, _, raw = request("POST", "/shutdown", b'{"if_idle":true}')
        assert code == 409 and json.loads(raw)["active_tasks"] == 0
        assert not state.stop_event.is_set()
        return start_task(**kwargs)

    monkeypatch.setattr(state.engine, "start_task", submit)
    assert request("POST", "/tasks", b"{}")[0] == 201


def test_cancel_waiting_cli_task_without_credentials(api):
    state, _, request = api
    tid = approval_task(state)["task_id"]
    state.dispatcher.cancel_and_cleanup.side_effect = state.engine.cancel_task

    code, _, raw = request("POST", f"/tasks/{tid}/cancel", b'{"reason":"stop"}', headers={})
    assert code == 200 and json.loads(raw)["task"]["status"] == "cancelled"
    assert state.engine.get_task(tid)["status"] == "cancelled"


@pytest.mark.parametrize("body", [b'{"reason":12}', b'{"reason":""}', b'{"reason":"  "}', b"[]", b"{"])
def test_cancel_endpoint_rejects_invalid_body(api, body):
    state, _, request = api
    tid = state.engine.start_cli_task(prompt="queued", repo_root=".")["task_id"]
    code, _, raw = request("POST", f"/tasks/{tid}/cancel", body)
    assert code == 400 and json.loads(raw)["error"]
    assert state.engine.get_task(tid)["status"] == "queued"
    state.dispatcher.cancel_and_cleanup.assert_not_called()


@pytest.mark.parametrize("mode", ["a", "b"])
@pytest.mark.parametrize("status", ["queued", "running"])
def test_app_cancel_task_in_memory(api, tmp_path, monkeypatch, mode, status):
    state, _, request = api
    engine = state.engine
    dispatcher = state.dispatcher = cli_orchestrator.CliTaskDispatcher(engine, tmp_path / "worktrees")
    arguments = {"prompt": "stop this task", "repo_root": str(tmp_path)}
    if status == "running":
        repo = tmp_path / "repo"
        repo.mkdir()
        for args in (["init"], ["-c", "user.name=Test", "-c", "user.email=test@example.com",
                                 "commit", "--allow-empty", "-m", "base"]):
            subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
        arguments.update(repo_root=str(repo), sandbox="workspace-write")
    else:
        arguments["depends_on"] = [engine.start_task(duration_sec=300)["task_id"]]

    ticket = engine.issue_binding_ticket("host", "conversation", "start_cli_task", arguments)
    task, _ = engine.start_bound_cli_task(ticket, "host", "conversation", arguments, lambda args: args)
    tid = task["task_id"]
    cmd = [sys.executable, "-c", "import threading; from pathlib import Path; "
           "Path('progress.txt').write_text('preserve me'); "
           "print('{\"thread_id\":\"worker-ready\"}', flush=True); threading.Event().wait()"]
    build = Mock(return_value=cmd)
    monkeypatch.setattr(cli_orchestrator, "build_cli_command", build)
    monkeypatch.setattr(server, "TaskEngine", lambda **kwargs: engine)
    monkeypatch.setattr(server, "CliTaskDispatcher", lambda **kwargs: dispatcher)
    monkeypatch.setattr(server.signal, "signal", lambda *_: None)

    def forward(method, url, payload):
        path = urlsplit(url).path
        assert method == "POST" and path.startswith("/tasks/") and path.endswith("/cancel")
        code, _, raw = request(method, path, json.dumps(payload).encode(), headers={})
        return code, json.loads(raw)

    monkeypatch.setattr(server, "_http_json", forward)

    async def run_sync(function, *args):
        # Keep the in-memory transport on the event loop, as in the other MCP adapter tests.
        return function(*args)

    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)

    async def run():
        client_write, server_read = anyio.create_memory_object_stream(10)
        server_write, client_read = anyio.create_memory_object_stream(10)

        @asynccontextmanager
        async def streams():
            yield server_read, server_write

        monkeypatch.setattr(server, "stdio_server", streams)
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tg:
                tg.start_soon(server.run_server, mode, state.base_url, tmp_path / "logs", True)
                async with client_write, client_read, ClientSession(client_read, client_write) as session:
                    await session.initialize()
                    if status == "running":
                        dispatcher.poll_and_dispatch()
                        while engine.get_task(tid)["thread_id"] != "worker-ready":
                            await anyio.sleep(0.01)
                        proc = dispatcher._procs[tid]
                        assert proc.poll() is None
                    assert engine.get_task(tid)["status"] == status

                    legacy = await session.call_tool("cancel_cli_task", {"task_id": tid})
                    assert legacy.is_error and engine.get_task(tid)["status"] == status
                    args = {"task_id": tid, "reason": " finished manually " if status == "running" else None}
                    result = await session.call_tool("app_cancel_task", args)
                    assert not result.is_error
                    payload = result.structured_content
                    assert payload["ok"] is True and payload["mode"] == {"a": "a_inproc", "b": "b_adapter"}[mode]
                    cancelled = payload["task"]
                    assert cancelled["status"] == "cancelled" and "events_total" in cancelled
                    [event] = [ev for ev in cancelled["events"] if ev["event_type"] == "cancelled"]
                    assert event["data"]["reason"] == ("finished manually" if status == "running" else "user_requested")
                    assert dispatcher._cancel_events[tid].is_set()

                    repeated = await session.call_tool("app_cancel_task", {"task_id": tid})
                    assert repeated.is_error and repeated.structured_content["ok"] is False
                    assert "terminal status cancelled" in repeated.structured_content["error"]

                    if status == "running":
                        while tid in dispatcher._active:
                            await anyio.sleep(0.01)
                        assert tid not in dispatcher._procs and proc.returncode is not None
                        assert [entry["outcome"] for entry in cancelled["rounds"]] == ["cancelled"]
                        assert cancelled["worktree_exists"] is True
                        assert (Path(cancelled["worktree_path"]) / "progress.txt").read_text() == "preserve me"
                    else:
                        assert dispatcher.poll_and_dispatch() == 0
                        build.assert_not_called()

                    outbox = json.loads(engine.state_file.read_bytes())["outbox"]
                    [notice] = [entry for entry in outbox.values() if entry["task_id"] == tid]
                    assert notice["event_kind"] == notice["payload"]["status"] == "cancelled"
                    assert notice["origin_conversation_id"] == "conversation"

    try:
        anyio.run(run)
    finally:
        dispatcher.shutdown(wait=True)


@pytest.mark.parametrize("decision,status", [
    ("approve", "completed"), ("reject", "cancelled"), ("rework", "queued"),
])
@pytest.mark.parametrize("route", ["/api/approve", "/api/tasks/{tid}/approve", "/approve-form"])
def test_reworked_pending_task_can_be_decided_after_daemon_restart(api, tmp_path, monkeypatch, decision, status, route):
    state, _, _ = api
    task = approval_task(state)
    tid, old_id = task["task_id"], task["approval"]["approval_id"]
    old_url = f"/approve?task_id={tid}&approval_id={old_id}"
    ok, reworked = state.engine.rework_cli_task(tid, "adjust", old_id)
    assert ok
    assert reworked["rounds"] == task["rounds"]
    assert state.engine.mark_cli_running(tid)[0]
    set_waiting = state.engine.set_cli_waiting_approval
    ok, pending = set_waiting(tid, "second edit", ["example.txt"], "stat", DIFF, final_message="adjusted")
    assert ok
    ok, repeated = set_waiting(tid, "second edit", ["example.txt"], "stat", DIFF, final_message="adjusted")
    assert ok and repeated == pending
    pending["rounds"][-1]["changed_files"].clear()

    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    assert engine.recover_orphaned_cli_tasks() == []
    reloaded = engine.get_task(tid)
    assert reloaded["status"] == "waiting_for_approval" and reloaded["rework_count"] == 1
    new_id = reloaded["approval"]["approval_id"]
    assert new_id == pending["approval"]["approval_id"] != old_id
    assert reloaded["approval_history"] == reworked["approval_history"]
    dispatcher = daemon.CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees")
    try:
        monkeypatch.setattr(dispatcher, "poll_and_dispatch", Mock())
        state = daemon.DaemonState(engine, dispatcher, Mock(), "127.0.0.1", 18923, approval_token="new-token")
        request = in_memory_requests(state)
        new_url = f"/approve?task_id={tid}&approval_id={new_id}"
        assert html.escape(new_url).encode() in request("GET", "/")[2]
        assert request("GET", new_url)[0] == 200
        code, _, raw = request("GET", old_url)
        assert code == 400 and html.escape(new_url).encode() in raw
        payload = json.loads(request("GET", f"/api/tasks/{tid}/approval")[2])
        assert payload["approval"]["approval_id"] == new_id
        first, second = payload["task"]["rounds"]
        assert first == task["rounds"][0]
        assert second["round"] == 2 and second["outcome"] == "waiting_for_approval"
        assert second["coder_summary"] == "adjusted" and second["steering_instruction"] == "adjust"
        assert second["changed_files"] == ["example.txt"]

        def submit(approval_id):
            data = dict(approval_id=approval_id, decision=decision, steer_note="adjust again")
            if route in {"/api/approve", "/approve-form"}:
                data["task_id"] = tid
            encode = urlencode if route == "/approve-form" else json.dumps
            return request("POST", route.format(tid=tid), encode(data).encode())[0]

        # Another tab can still hold the old diff. Its decision must never apply to the new one.
        assert submit(old_id) == 400
        assert engine.get_task(tid)["status"] == "waiting_for_approval"
        assert submit(new_id) == 200
        resolved = engine.get_task(tid)
        assert resolved["status"] == status
        assert resolved["rounds"] == payload["task"]["rounds"]
        old_entry, new_entry = resolved["approval_history"]
        assert [old_entry] == payload["task"]["approval_history"] == reworked["approval_history"]
        assert (old_entry["approval_id"], old_entry["round"], old_entry["status"]) == (old_id, 1, "rework")
        assert (new_entry["approval_id"], new_entry["round"], new_entry["status"]) == (
            new_id, 2, {"approve": "approved", "reject": "rejected", "rework": "rework"}[decision],
        )
        assert first["finished_at"] <= old_entry["resolved_at"] <= second["finished_at"] <= new_entry["resolved_at"]
        if resolved["approval"]:
            assert new_entry["resolved_at"] == resolved["approval"]["resolved_at"]
        assert submit(new_id) == 400
        assert engine.get_task(tid)["approval_history"] == resolved["approval_history"]
    finally:
        dispatcher.shutdown()


def test_cli_rework_api_never_promotes_caller_trust(api):
    state, _, request = api
    task = approval_task(state)
    tid, aid = task["task_id"], task["approval"]["approval_id"]
    approval = {"approval_id": aid, "trusted": True, "source": "localhost_web_ui"}
    for decision in ("approve", "reject"):
        code, _, _ = request("POST", f"/tasks/{tid}/approve", json.dumps(approval | {"decision": decision}).encode())
        assert code == 403
    state.dispatcher.resolve_approval.assert_not_called()

    state.dispatcher.resolve_approval.return_value = (True, {"status": "queued"})
    code, _, raw = request("POST", f"/tasks/{tid}/rework", b'{"feedback":"adjust","trusted":true}')
    assert code == 200 and json.loads(raw)["task"]["status"] == "queued"
    state.dispatcher.resolve_approval.assert_called_once_with(
        task_id=tid, approval_id=None, decision="rework", source="local_api", trusted=False, steer_note="adjust",
    )


@pytest.mark.parametrize("extension,mime", [("css", "text/css; charset=utf-8"), ("js", "application/javascript; charset=utf-8"),
    ("html", "text/html; charset=utf-8"), ("svg", "image/svg+xml"), ("json", "application/json; charset=utf-8"),
    ("bin", "application/octet-stream")])
def test_static_files(api, extension, mime):
    _, assets, request = api
    nested = assets / "nested"
    nested.mkdir()
    (nested / f"file.{extension}").write_bytes(b"\x00asset\xff")
    code, headers, raw = request("GET", f"/web/nested/file.{extension}?v=1")
    assert (code, headers["Content-Type"], raw) == (200, mime, b"\x00asset\xff")


def test_static_containment(api, tmp_path):
    _, assets, request = api
    outside = tmp_path / "secret"
    outside.write_text("secret")
    (assets / "escape").symlink_to(outside)
    (assets / "escape-dir").symlink_to(tmp_path, target_is_directory=True)
    (assets / "loop").symlink_to(assets / "loop")
    (assets / "safe.txt").write_text("safe")
    (assets / "inside").symlink_to(assets / "safe.txt")
    for rel in ("", ".", "missing", "../secret", "%2e%2e/secret", "%2Fetc/passwd", "escape",
                "escape-dir/secret", "loop", "a/../../secret", "../assets/safe.txt", "..%5csecret", "%00",
                str(assets / "safe.txt")):
        code, headers, raw = request("GET", "/web/" + rel)
        assert code == 404, rel
        assert "error" in json.loads(raw)
        assert headers["Content-Type"].startswith("application/json")
    assert request("GET", "/web/inside")[2] == b"safe"


def test_approval_template_injection_and_fallback(api, monkeypatch):
    state, assets, request = api
    task = approval_task(state)
    task["label"] = '</script><script>alert("x")</script>中文'
    monkeypatch.setattr(state.engine, "get_task", lambda _: task)
    url = f'/approve?task_id={task["task_id"]}&approval_id={task["approval"]["approval_id"]}'
    bundle = assets / "mcp_app.html"
    shutil.copyfile(ROOT / "web" / "mcp_app.html", bundle)
    code, _, raw = request("GET", url)
    page = raw.decode()
    assert code == 200
    assert '<meta name="ajia-harness-runtime" content="web" />' in page
    assert '<script id="ajia-web-bootstrap" type="application/json">' in page
    assert task["label"] not in page and '<\\/script>' in page and "中文" in page
    payload = json.loads(
        page.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split('</script>', 1)[0]
    )
    assert payload["view"] == "brief" and payload["task"]["task_id"] == task["task_id"]
    assert payload["task"]["label"] == task["label"]
    assert payload["approval"]["is_pending"] is True and payload["has_diff"] is True
    assert "diff_preview" not in payload["approval"]
    assert request("GET", url.replace(task["approval"]["approval_id"], "bad"))[0] == 400
    bundle.unlink()
    code, _, raw = request("GET", url)
    page = raw.decode()
    assert code == 200 and 'action="/approve-form"' in page
    assert 'Request Rework (Keep Worktree)' in page and html.escape(task["label"]) in page
    assert 'Diff Preview:' in page


def test_api_brief_returns_compact_task_and_validates_inputs(api):
    state, _, request = api
    task = approval_task(state)
    bare = state.engine.start_cli_task(prompt="running task", repo_root=".")
    assert request("GET", "/api/brief")[0] == 400
    assert request("GET", "/api/brief?task_id=missing")[0] == 404

    code, _, raw = request("GET", f'/api/brief?task_id={task["task_id"]}&approval_id=stale_id')
    payload = json.loads(raw)
    assert code == 200 and payload["view"] == "brief"
    assert payload["task"]["task_id"] == task["task_id"]
    assert payload["approval"]["approval_id"] == task["approval"]["approval_id"]
    assert payload["approval"]["is_pending"] is True and payload["has_diff"] is True
    assert "diff_preview" not in payload["approval"]

    code, _, raw = request("GET", f'/api/brief?task_id={bare["task_id"]}')
    payload = json.loads(raw)
    assert code == 200 and payload["view"] == "brief"
    assert payload["task"]["task_id"] == bare["task_id"] and payload["approval"] is None


def test_frontend_briefs_and_mcp_app_in_memory():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to exercise the frontend DOM and MCP host messages")
    result = subprocess.run(
        [node, "web/tests/goals_inline.cjs"], cwd=ROOT, text=True,
        capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_approval_html_missing_task_and_id(api):
    state, _, request = api
    task = approval_task(state)
    assert request("GET", "/approve?task_id=missing&approval_id=a")[0] == 404
    assert request("GET", f'/approve?task_id={task["task_id"]}')[0] == 400


@pytest.mark.parametrize("with_bundle", [True, False])
def test_dashboard_compatibility(api, with_bundle):
    state, assets, request = api
    if with_bundle:
        shutil.copyfile(ROOT / "web" / "mcp_app.html", assets / "mcp_app.html")
    failed = state.engine.start_cli_task(prompt="fail", repo_root=".")
    state.engine.mark_cli_running(failed["task_id"], worktree_path="/tmp/worktree", worktree_branch="task/x")
    reason = 'dependency_failed:<script>alert("x")</script>&details'
    state.engine.fail_cli_task(failed["task_id"], reason)
    cancelled = state.engine.start_cli_task(prompt="cancel", repo_root=".")
    state.engine.set_cli_waiting_approval(cancelled["task_id"], "edit", [], "", "")
    apr = state.engine.get_task(cancelled["task_id"])["approval"]
    state.engine.submit_approval(cancelled["task_id"], apr["approval_id"], "reject", "test", True)
    expired = state.engine.start_task()
    state.engine.fail_task(expired["task_id"], "approval_expired")
    pending = approval_task(state)
    code, _, raw = request("GET", "/")
    page = raw.decode()
    assert code == 200
    if with_bundle:
        assert '<meta name="ajia-harness-runtime" content="web" />' in page
        assert '<script id="ajia-web-bootstrap" type="application/json">' in page
        assert reason not in page and '<\\/script>' in page
        payload = json.loads(
            page.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split('</script>', 1)[0]
        )
        assert payload["view"] == "dashboard" and payload["counts"]["total"] == 4
        assert payload["counts"]["waiting_for_approval"] == 1
        code_q, _, raw_q = request("GET", f'/?task_id={pending["task_id"]}')
        page_q = raw_q.decode()
        brief_payload = json.loads(
            page_q.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split('</script>', 1)[0]
        )
        assert code_q == 200 and brief_payload["view"] == "brief"
        assert brief_payload["task"]["task_id"] == pending["task_id"]
        return
    assert '<script>' not in page
    assert '<div class="error">' + html.escape(reason) + '</div>' in page
    assert '<b>cancelled</b><div class="error">approval_rejected</div>' in page
    assert '<b>failed</b><div class="error">approval_expired</div>' in page
    assert page.count('action="/retry-form"') == 2
    assert 'action="/resume-form"' in page and "Resume in Worktree" in page
    assert 'action="/prune-form"' in page and "Clear Finished Tasks" in page
    assert f'name="task_id" value="{failed["task_id"]}"' in page
    assert f'name="task_id" value="{cancelled["task_id"]}"' in page
    for markup in ('<main class="dash-shell">', '<header class="dash-header"><div>',
                   '<div class="table-card"><table class="task-table"><thead><tr>',
                   '</thead><tbody>', '<tr data-status="failed">', '<td class="status-badge">'):
        assert markup in page
    assert 'dash-summary-grid' not in page


def test_wait_for_task_immediate_and_missing():
    engine = TaskEngine("test")
    task = engine.start_cli_task("wait", ".")
    tid = task["task_id"]
    engine.fail_cli_task(tid, "failure")
    ok, result = engine.wait_for_task(tid, after_seq=task["last_event_seq"], timeout_sec=0)
    assert ok and result["timed_out"] is False
    assert result["task"] == engine.get_task(tid, after_seq=task["last_event_seq"])
    assert engine.wait_for_task("missing") == (False, "Task not found: missing")
    ok, result = engine.wait_for_task(tid, target_statuses=set(), timeout_sec=0)
    assert ok and result["timed_out"] is True


def test_wait_for_task_wakes_on_background_transition(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    engine = TaskEngine("test")
    tid = engine.start_cli_task("wait", ".")["task_id"]
    waiting = threading.Event()
    original_wait = engine._cond.wait
    wait_count = 0

    def observe_wait(timeout):
        nonlocal wait_count
        wait_count += 1
        if wait_count == 2:
            waiting.set()
        return original_wait(timeout)

    monkeypatch.setattr(engine._cond, "wait", observe_wait)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(engine.wait_for_task, tid, target_statuses={"completed"}, timeout_sec=2)
                   for _ in range(2)]
        try:
            assert waiting.wait(1)
            engine.record_cli_event(tid, "output", "still running")
            assert all(not future.done() for future in futures)
            engine.complete_cli_task(tid)
            for future in futures:
                ok, result = future.result(timeout=1)
                assert ok and result["timed_out"] is False
                assert result["task"]["status"] == "completed"
        finally:
            engine.cancel_task(tid)


def test_watch_notice_is_gone_and_task_status_is_read_only(api):
    state, _, request = api
    tid = approval_task(state)["task_id"]
    before = state.engine.state_file.read_bytes()
    path = f"/tasks/{tid}/watch-notice"
    for headers in ({}, {"X-Approval-Token": state.approval_token}):
        code, _, result = request("POST", path, b'{"client_id":"old-pane"}', headers=headers)
        assert code == 410 and "Refresh the sidebar" in json.loads(result)["error"]
    code, _, result = request("GET", f"/tasks/{tid}/status")
    assert code == 200 and json.loads(result) == {"task_id": tid, "status": "waiting_for_approval"}
    assert state.engine.state_file.read_bytes() == before


def test_wait_for_task_timeout():
    import time

    engine = TaskEngine("test")
    task = engine.start_cli_task("wait", ".")
    started = time.monotonic()
    ok, result = engine.wait_for_task(task["task_id"], timeout_sec=0.02)
    assert time.monotonic() - started >= 0.02
    assert ok and result == {"task": task, "timed_out": True}


def test_task_long_poll_memory_handler(api):
    state, _, request = api
    task = approval_task(state)
    tid = task["task_id"]
    code, _, raw = request("GET", f"/tasks/{tid}?wait_sec=1&after_seq={task['last_event_seq']}")
    result = json.loads(raw)
    assert code == 200 and result["timed_out"] is False
    assert result["task"]["events"] == []
    code, _, raw = request("GET", f"/tasks/{tid}?wait_sec=0.01&statuses=completed,failed")
    assert code == 200 and json.loads(raw) == {"task": task, "timed_out": True}
    code, _, raw = request("GET", "/tasks/missing?wait_sec=1")
    assert code == 404 and json.loads(raw) == {"error": "Task not found: missing"}
    for query in ("", "?wait_sec=0"):
        code, _, raw = request("GET", f"/tasks/{tid}{query}")
        assert code == 200 and json.loads(raw) == {"task": task}


@pytest.mark.parametrize("wait_sec", ["-1", "301", "nan", "inf", "invalid"])
def test_task_long_poll_invalid_timeout(api, wait_sec):
    _, _, request = api
    code, _, raw = request("GET", f"/tasks/missing?wait_sec={wait_sec}")
    assert code == 400 and "wait_sec" in json.loads(raw)["error"]


@pytest.mark.parametrize("mode", ["a", "b"])
@pytest.mark.parametrize("cli_only", [False, True], ids=["ui", "cli-only"])
def test_wait_cli_task_memory_server(api, tmp_path, monkeypatch, mode, cli_only):
    import anyio
    from ajia_harness import server
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from urllib.parse import parse_qs, urlparse
    from mcp import types

    state, _, request = api
    engine = state.engine
    tid = engine.start_cli_task("wait", ".")["task_id"]
    initial_timeout = 25
    real_wait = engine.wait_for_task

    def immediate_wait(task_id, *, target_statuses, after_seq, timeout_sec):
        # Exercise the real state matching while recording the requested timeout.
        return real_wait(task_id, target_statuses=target_statuses, after_seq=after_seq, timeout_sec=0)

    wait_for_task = Mock(side_effect=immediate_wait)
    monkeypatch.setattr(engine, "wait_for_task", wait_for_task)
    calls = []
    monkeypatch.setattr(server, "TaskEngine", lambda **kwargs: engine)
    monkeypatch.setattr(server, "CliTaskDispatcher", Mock())
    monkeypatch.setattr(server.signal, "signal", Mock())

    monkeypatch.setattr(server, "_approval_headers", lambda: {"X-Approval-Token": state.approval_token})

    def http(method, url, payload=None, timeout=15, *, headers=None):
        calls.append((method, url, timeout))
        parsed = urlparse(url)
        code, _, raw = request(method, f"{parsed.path}?{parsed.query}", json.dumps(payload).encode() if payload else b"", headers or {})
        return code, json.loads(raw)

    monkeypatch.setattr(server, "_http_json", http)
    worker_calls = []

    async def run_sync(function, *args):
        # Match the existing socket-free MCP tests: dispatch in memory while
        # the engine's real threading/notification behavior is tested above.
        worker_calls.append(function)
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
            self.list = kwargs["on_list_tools"]

        def create_initialization_options(self, **kwargs):
            return None

        async def run(self, *args):
            ctx = SimpleNamespace(request_id="wait-test", meta=None)
            tools = {t.name: t for t in (await self.list(ctx, None)).tools}
            tool = tools["wait_cli_task"]
            assert "resourceUri" not in (tool.meta or {}).get("ui", {})
            pane_meta = tools["open_harness_ui"].meta
            assert pane_meta["ui"]["resourceUri"] == "ui://ajia-harness/app.html"
            assert {e["type"] for e in pane_meta["com.google.antigravity/ui"]["entrypoints"]} == {"aux_pane", "global"}
            schema = tool.input_schema
            assert schema["required"] == ["task_id"]
            props = schema["properties"]
            assert props["after_seq"]["default"] == 0
            assert props["statuses"]["default"] == ["waiting_for_approval", "completed", "failed", "cancelled"]
            assert "default" not in props["timeout_sec"]
            assert "get_cli_task" in tool.description
            if mode == "a":
                receipt = await self.call(ctx, types.CallToolRequestParams(
                    name="accept_cli_task_notice", arguments={"event_id": "v1:task_123:42", "attempt_id": "att_02"},
                ))
                assert receipt.is_error and "wait_cli_task" in receipt.content[0].text

            async def call(**options):
                return await self.call(ctx, types.CallToolRequestParams(
                    name="wait_cli_task", arguments={"task_id": tid, **options}))

            async def ui(name, **kwargs):
                return await self.call(ctx, types.CallToolRequestParams(name=name, arguments={"task_id": tid, **kwargs}))

            async def timed_wait(expected_timeout, *, status="queued", **options):
                response = await call(**options)
                assert not response.is_error
                body = json.loads(response.content[0].text)
                assert body["timed_out"] is True
                assert body["task"]["status"] == status
                assert wait_for_task.call_args.kwargs["timeout_sec"] == expected_timeout
                assert "watch_ui" not in body and "background_wait" not in body
                assert body["task"]["next_action"] == "wait_cli_task"
                return body["task"]

            initial = await timed_wait(initial_timeout)
            reversed_targets = list(reversed(props["statuses"]["default"]))
            await timed_wait(initial_timeout, timeout_sec=None, statuses=reversed_targets)
            cursor = initial["last_event_seq"]
            assert cursor > 0
            await timed_wait(150, after_seq=cursor)
            assert wait_for_task.call_args.kwargs["after_seq"] == cursor
            await timed_wait(300, after_seq=cursor, timeout_sec=300)
            await timed_wait(150, statuses=["completed"])
            await timed_wait(150, watch_id="unavailable")

            other_tid = engine.start_cli_task("finish", ".")["task_id"]
            assert engine.mark_cli_running(other_tid)[0]
            await timed_wait(7.5, task_id=other_tid, status="running", timeout_sec=7.5)
            assert engine.complete_cli_task(other_tid, final_message="Done.")[0]
            completed = await call(task_id=other_tid)
            assert not completed.is_error
            body = json.loads(completed.content[0].text)
            assert body["timed_out"] is False
            assert body["task"]["status"] == "completed"
            assert body["task"]["final_message"] == "Done."
            assert "watch_ui" not in body

            for notify_after_merge in (True, False):
                opened = await ui("open_harness_ui", notify_after_merge=notify_after_merge)
                assert opened.structured_content["task"] == {"task_id": tid, "status": "queued"}
                assert opened.structured_content["load_brief"] is True
                assert "notify_after_merge" not in opened.structured_content
                assert "wait_cli_task" in opened.content[0].text

            opened = await ui("open_harness_ui", watch=True)
            assert opened.structured_content["task"] == {"task_id": tid, "status": "queued"}
            assert opened.structured_content["load_brief"] is True
            assert "watch_id" not in opened.structured_content
            assert "notify_after_merge" not in opened.structured_content

            legacy_poll = await ui("app_watch_task", watch_id="legacy", client_id="pane-A")
            assert legacy_poll.structured_content == {"task_id": tid, "status": "queued", "accepted": False}
            assert "wait_cli_task" in opened.content[0].text
            dashboard = await ui("open_harness_ui", watch=True, view="dashboard")
            assert dashboard.structured_content["view"] == "dashboard"
            assert "wait_cli_task" in dashboard.content[0].text
            await timed_wait(150, watch_id="legacy")
            matched = json.loads((await call(watch_id="legacy", statuses=["queued"])).content[0].text)
            assert matched["task"]["status"] == "queued" and not matched["timed_out"]
            engine.set_cli_waiting_approval(tid, "edit", ["file"], "stat", DIFF)
            pending_poll = await ui("app_watch_task", client_id="pane-B")
            assert pending_poll.structured_content == {"task_id": tid, "status": "waiting_for_approval", "accepted": False}
            ready = json.loads((await call(watch_id="legacy")).content[0].text)
            assert ready["task"]["status"] == "waiting_for_approval" and not ready["timed_out"]
            assert "background_wait" not in ready
            worker_calls.clear()
            calls.clear()
            task = engine.get_task(tid)
            aid = task["approval"]["approval_id"]
            if mode == "b":
                task["worktree_exists"] = False
            response = await call(detail="full")
            assert not response.is_error
            assert response.structured_content is None
            body = json.loads(response.content[0].text)
            approval_entry = (
                {"approval_ui": {"tool": "open_harness_ui", "arguments": {"task_id": tid}}}
                if mode == "a"
                else {"approval_url": f"http://memory/approve?task_id={tid}&approval_id={aid}"}
            )
            assert body == {
                "mode": "a_inproc" if mode == "a" else "b_adapter",
                "timed_out": False,
                "task": task,
                **approval_entry,
            }
            response = await call(after_seq=body["task"]["last_event_seq"])
            assert response.structured_content is None
            summary = json.loads(response.content[0].text)
            assert summary["task"]["events"] == []
            assert summary["task"]["last_event_seq"] == task["last_event_seq"]
            assert summary["task"]["approval"]["approval_id"] == aid
            assert "diff_preview" not in summary["task"]["approval"]
            assert {k: summary[k] for k in approval_entry} == approval_entry
            response = await call(statuses=["completed", "failed"], timeout_sec=1)
            assert response.structured_content is None
            assert json.loads(response.content[0].text)["timed_out"] is True
            response = await call(task_id="missing")
            assert response.is_error and json.loads(response.content[0].text)["error"] == "Task not found: missing"
            for timeout_sec in (0, 301):
                response = await call(timeout_sec=timeout_sec)
                assert response.is_error

            opened = await self.call(ctx, types.CallToolRequestParams(
                name="open_harness_ui", arguments={"task_id": tid}))
            assert not opened.is_error
            brief = opened.structured_content
            assert brief["view"] == "brief"
            assert brief["task"]["status"] == "waiting_for_approval"
            assert brief["approval"]["approval_id"] == aid
            assert brief["has_diff"] is True
            assert "diff_preview" not in brief["approval"]

    monkeypatch.setattr(server, "Server", MemoryServer)
    assert anyio.run(server.run_server, mode, "http://memory", tmp_path / "logs", cli_only) == 0
    if mode == "a":
        assert len(worker_calls) == 4
        assert worker_calls[0].func == engine.wait_for_task
        assert worker_calls[0].keywords["timeout_sec"] == initial_timeout
        assert worker_calls[1].keywords["timeout_sec"] == 150
    if mode == "b":
        assert len(worker_calls) == 5
        assert calls[0][0] == "GET" and calls[0][2] == initial_timeout + 15
        query = parse_qs(urlparse(calls[0][1]).query)
        assert float(query["wait_sec"][0]) == initial_timeout
        assert query["statuses"] == ["waiting_for_approval,completed,failed,cancelled"]
        assert calls[1][2] == 165
        assert calls[2][2] == 16


@pytest.mark.parametrize("failure", ["version", "data_dir", "refused", "timeout"])
def test_mode_b_ui_daemon_errors_in_memory(tmp_path, monkeypatch, failure):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import anyio
    from mcp import types
    from ajia_harness import server

    daemon_url = "http://127.0.0.1:18923"
    expected_dir = tmp_path / "expected"
    conflict = failure in {"version", "data_dir"}
    health = {"ok": True, "version": server.APP_VERSION, "data_dir": str(expected_dir), "active_tasks": 1}
    expected_error = {
        "version": "running version='0.0.0-test'",
        "data_dir": f"running daemon uses data_dir={str(tmp_path / 'other')!r}",
        "refused": "connection refused",
        "timeout": "timed out",
    }[failure]
    if conflict:
        health[failure] = "0.0.0-test" if failure == "version" else str(tmp_path / "other")

    def urlopen(request, *, timeout):
        if not conflict:
            error_type = ConnectionRefusedError if failure == "refused" else TimeoutError
            raise error_type(expected_error)
        assert request.full_url == f"{daemon_url}/health"
        response = io.BytesIO(json.dumps(health).encode())
        response.status = 200
        return response

    async def run_sync(function, *args):
        return function(*args)

    @asynccontextmanager
    async def streams(*args):
        yield None, None

    class MemoryServer:
        def __init__(self, **kwargs):
            self.call = kwargs["on_call_tool"]
            self.lifespan = kwargs["lifespan"]

        def create_initialization_options(self, **kwargs):
            return None

        async def run(self, *args):
            ctx = SimpleNamespace(request_id="daemon-error-test", meta=None)
            async with self.lifespan(self):
                for name, arguments, view in [
                    ("open_harness_ui", {}, "dashboard"),
                    ("open_harness_ui", {"task_id": "task"}, "brief"),
                    ("open_harness_ui", {"task_id": "task", "watch": True}, "brief"),
                    ("open_harness_ui", {"task_id": "task", "notify_after_merge": True}, "brief"),
                    ("app_list_tasks", {}, "dashboard"),
                    ("app_get_task_brief", {"task_id": "task"}, "brief"),
                    ("app_get_task_brief", {"task_id": "task", "approval_id": "approval"}, "brief"),
                ]:
                    result = await self.call(ctx, types.CallToolRequestParams(name=name, arguments=arguments))
                    payload = result.structured_content
                    assert payload["view"] == view
                    assert payload["mode"] == "b_adapter"
                    assert payload["daemon_url"] == daemon_url
                    assert payload["daemon_unreachable"] is (not conflict)
                    assert expected_error in payload["error"]
                    if conflict:
                        assert payload["daemon_conflict"] is True
                    else:
                        assert "daemon_conflict" not in payload
                        assert payload["error"].startswith("Mode B daemon unreachable at ")
                    assert result.is_error is (name != "open_harness_ui")
                    if name == "open_harness_ui" and view == "dashboard":
                        state = "conflict" if conflict else "unreachable"
                        assert result.content[0].text == f"Ajia Harness UI daemon {state} (503): {payload['error']}"

    monkeypatch.setattr(server, "get_data_dir", lambda: expected_dir)
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", None)
    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
    monkeypatch.setattr(server.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(server, "_open_local_daemon", urlopen)
    monkeypatch.setattr(server.subprocess, "Popen", Mock(side_effect=AssertionError("Unexpected daemon launch")))
    monkeypatch.setattr(server.signal, "signal", Mock())
    monkeypatch.setattr(server, "stdio_server", streams)
    monkeypatch.setattr(server, "logged_stdio_streams", streams)
    monkeypatch.setattr(server, "Server", MemoryServer)
    assert anyio.run(server.run_server, "b", daemon_url, tmp_path / "logs", False, conflict) == 0


@pytest.mark.parametrize("method, path", [("GET", "/api/tasks"), ("POST", "/cli-tasks")])
def test_http_json_daemon_conflict_on_connection_retry(tmp_path, monkeypatch, method, path):
    from ajia_harness import server

    daemon_url = "http://127.0.0.1:18923"
    conflict = "Mode B daemon conflict: wrong data_dir"
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", (daemon_url, tmp_path))
    monkeypatch.setattr(server, "_DAEMON_CONFLICT_ERROR", None)
    urlopen = Mock(side_effect=ConnectionRefusedError("connection refused"))
    ensure = Mock(return_value=(False, conflict))
    monkeypatch.setattr(server.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(server, "_ensure_local_daemon", ensure)

    assert server._http_json(method, daemon_url + path) == (503, {"error": conflict, "daemon_conflict": True})
    ensure.assert_called_once_with(daemon_url, tmp_path)
    urlopen.assert_called_once()
    assert urlopen.call_args.args[0].get_method() == "GET"


@pytest.mark.parametrize("timeout", [False, True], ids=["version-mismatch", "timeout"])
def test_http_json_pre_submission_health_error_in_memory(monkeypatch, timeout):
    from ajia_harness import server

    monkeypatch.setattr(server, "_AUTO_START_CONFIG", None)
    response = io.BytesIO(b'{"ok": true, "version": "0.0.0-test"}')
    response.status = 200
    urlopen = Mock(return_value=response, side_effect=TimeoutError("timed out") if timeout else None)
    monkeypatch.setattr(server.urllib.request, "urlopen", urlopen)

    code, body = server._http_json("POST", "http://memory/cli-tasks")
    assert code == 503
    if timeout:
        assert "timed out" in body["error"]
        assert "daemon_conflict" not in body
    else:
        assert "Daemon version mismatch: running '0.0.0-test'" in body["error"]
        assert body["daemon_conflict"] is True
    urlopen.assert_called_once()
    assert urlopen.call_args.args[0].full_url == "http://memory/health"


def test_http_json_timeout_in_memory(monkeypatch):
    from ajia_harness import server

    response = Mock()
    response.status = 200
    response.read.return_value = b'{}'
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    urlopen = Mock(return_value=response)
    monkeypatch.setattr(server.urllib.request, "urlopen", urlopen)
    assert server._http_json("GET", "http://memory") == (200, {})
    assert urlopen.call_args.kwargs["timeout"] == 15.0
    server._http_json("GET", "http://memory", timeout=315)
    assert urlopen.call_args.kwargs["timeout"] == 315


def test_round_diff_reads_the_recorded_git_tree_without_falling_back_to_current_preview(api, tmp_path, monkeypatch):
    state, _, request = api
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "-q")
    (repo / "example.txt").write_text("base\n")
    git("add", "--", "example.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (repo / "example.txt").write_text("historical round content\n")
    git("add", "--", "example.txt")
    tree = git("write-tree")
    (repo / "example.txt").write_text("uncommitted current content\n")

    task = {
        "task_id": "task_history", "kind": "cli_exec", "status": "completed", "base_commit": base,
        "cli_spec": {"repo_root": str(repo)}, "rounds": [
            {"round": 1, "snapshot": [base, tree]}, {"round": 2, "changed_files": ["example.txt"]},
        ],
        "approval": {"diff_preview": DIFF, "changed_files": ["example.txt"]},
    }
    monkeypatch.setattr(state.engine, "get_task", lambda tid: task if tid == task["task_id"] else None)
    path = "/tasks/task_history/inspect?mode=diff&parsed=1&file_path=example.txt"

    code, _, raw = request("GET", path + "&round=1")
    result = json.loads(raw)
    assert code == 200 and result["round"] == 1
    assert result["snapshot"] == [base, tree]
    assert "+historical round content" in result["diff"]
    assert "current content" not in result["diff"]
    assert result["parsed_diff"]["files"][0]["additions"] == 1

    for round_num in (0, 2, 999):
        code, _, raw = request("GET", path + f"&round={round_num}")
        assert code == 400 and "diff" not in json.loads(raw)

    code, _, raw = request("GET", path)
    assert code == 200 and json.loads(raw)["diff"] == DIFF


def test_archived_file_diff_keeps_copy_and_truncation_scoped_to_the_selected_file(api):
    state, _, request = api
    task = state.engine.start_cli_task(prompt="edit", repo_root=".")
    tid = task["task_id"]
    partial = (
        'diff --git "a/old name.ts" "b/large file.ts"\n'
        'rename from old name.ts\nrename to large file.ts\n'
        '--- a/old name.ts\n+++ b/large file.ts\n@@ -1 +1,4 @@\n-old\n+first\n+par'
    )
    preview = DIFF + partial + "\n... [truncated 500 chars]"
    files = ["example.txt", "large file.ts", "missing.ts"]
    state.engine.set_cli_waiting_approval(tid, "edit", files, "stat", preview)

    def inspect(**params):
        query = urlencode({"mode": "diff", "parsed": 1, **params})
        code, _, raw = request("GET", f"/tasks/{tid}/inspect?{query}")
        assert code == 200
        return json.loads(raw)

    whole = inspect()
    assert whole["diff"] == preview and whole["truncated"] is True
    assert whole["changed_files"] == files
    for file_path, status, patch, paths, truncated in [
        ("example.txt", "complete", DIFF, ["example.txt"], False),
        ("large file.ts", "partial", partial, ["large file.ts"], True),
        ("old name.ts", "partial", partial, ["large file.ts"], True),
        ("missing.ts", "missing", "", [], False),
    ]:
        result = inspect(file_path=file_path)
        assert result["archive_status"] == status and result["truncated"] is truncated
        assert result["diff"] == patch
        assert [f["path"] for f in result["parsed_diff"]["files"]] == paths

    limited = inspect(file_path="example.txt", max_chars=100)
    assert limited["archive_status"] == "complete" and limited["truncated"] is True
    assert limited["diff"] == DIFF[:100]


def test_approval_api_include_diff_zero_and_source_allowlist(api):
    state, _, request = api
    task = approval_task(state)
    tid = task["task_id"]
    aid = task["approval"]["approval_id"]

    code, _, raw = request("GET", f"/api/approve?task_id={tid}&approval_id={aid}&include_diff=0")
    assert code == 200
    payload = json.loads(raw)
    assert payload["parsed_diff"] is None
    assert payload["has_diff"] is True
    assert "diff_preview" not in payload["approval"]
    assert "diff_preview" not in payload["task"]["approval"]

    # Inspect with parsed=1 falls back to saved approval preview when worktree is absent
    code_i, _, raw_i = request("GET", f"/tasks/{tid}/inspect?mode=diff&parsed=1&file_path=example.txt")
    assert code_i == 200
    inspected = json.loads(raw_i)
    assert inspected["source"] == "approval_preview_fallback"
    assert [f["path"] for f in inspected["parsed_diff"]["files"]] == ["example.txt"]

    # Reject unknown approval source
    bad_body = json.dumps({"task_id": tid, "approval_id": aid, "decision": "approve", "source": "evil_model"}).encode()
    code_bad, _, _ = request("POST", "/api/approve", bad_body)
    assert code_bad == 400

    pane = {"task_id": tid, "approval_id": aid, "decision": "approve", "source": "mcp_app_ui"}
    code, _, raw = request("POST", "/api/approve", json.dumps(pane).encode())
    assert code == 400 and "刷新 Ajia Harness 侧边栏" in json.loads(raw)["error"]
    state.dispatcher.resolve_approval.assert_not_called()

    state.dispatcher.resolve_approval.return_value = (True, task)
    good_body = json.dumps({**pane, "protocol_version": 2}).encode()
    code_ok, _, _ = request("POST", "/api/approve", good_body)
    assert code_ok == 200
    assert state.dispatcher.resolve_approval.call_args.kwargs["source"] == "mcp_app_ui"
    assert state.dispatcher.resolve_approval.call_args.kwargs["trusted"] is True


def test_ui_preferences_storage_and_daemon_endpoints(api, tmp_path):
    from ajia_harness import ui_preferences

    state, assets, request = api
    (assets / "mcp_app.html").write_text("<html><head></head><body>ok</body></html>", encoding="utf-8")
    task = approval_task(state)
    tid = task["task_id"]
    aid = task["approval"]["approval_id"]

    # Default preferences are empty and read tolerates missing/corrupt/symlink files
    code, _, raw = request("GET", "/api/ui-preferences", headers={})
    assert code == 200 and json.loads(raw) == {"ok": True, "ui_preferences": {}}

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json", encoding="utf-8")
    assert ui_preferences.read_ui_preferences(corrupt) == {}
    corrupt.write_text(json.dumps({"locale": "fr"}), encoding="utf-8")
    assert ui_preferences.read_ui_preferences(corrupt) == {}
    target_real = tmp_path / "real.json"
    target_real.write_text(json.dumps({"locale": "en"}), encoding="utf-8")
    sym = tmp_path / "sym.json"
    sym.symlink_to(target_real)
    assert ui_preferences.read_ui_preferences(sym) == {}

    # Reject invalid preference payloads
    for bad in (b"{}", b'{"locale":"fr"}', b'{"locale":123}', b'["en"]'):
        bad_code, _, bad_raw = request("POST", "/api/ui-preferences", bad, headers={})
        assert bad_code == 400 and json.loads(bad_raw)["ok"] is False

    # Saving works without approval token and persists across DaemonState reloads
    code, _, raw = request("POST", "/api/ui-preferences", b'{"locale":"en"}', headers={})
    assert code == 200 and json.loads(raw) == {"ok": True, "ui_preferences": {"locale": "en"}}
    assert json.loads(state.ui_preferences_path.read_text(encoding="utf-8")) == {"locale": "en"}

    restarted = daemon.DaemonState(state.engine, state.dispatcher, Mock(), "127.0.0.1", 18923)
    assert restarted.get_ui_preferences() == {"locale": "en"}

    # Dashboard, Brief, Approval(include_diff=0), Task(include_ui_preferences=1), and HTML bootstraps carry it
    assert json.loads(request("GET", "/api/ui-preferences", headers={})[2])["ui_preferences"] == {"locale": "en"}
    assert json.loads(request("GET", "/api/tasks", headers={})[2])["ui_preferences"] == {"locale": "en"}
    assert json.loads(request("GET", f"/api/brief?task_id={tid}", headers={})[2])["ui_preferences"] == {"locale": "en"}
    assert json.loads(request("GET", f"/api/approve?task_id={tid}&approval_id={aid}&include_diff=0", headers={})[2])[
        "ui_preferences"
    ] == {"locale": "en"}
    assert json.loads(request("GET", f"/tasks/{tid}?include_worktree=1&include_ui_preferences=1", headers={})[2])[
        "ui_preferences"
    ] == {"locale": "en"}
    assert "ui_preferences" not in json.loads(request("GET", f"/tasks/{tid}", headers={})[2])

    for route in ("/", f"/?task_id={tid}", f"/?task_id=missing", f"/approve?task_id={tid}&approval_id={aid}"):
        html_code, _, html_raw = request("GET", route, headers={})
        assert html_code == 200
        page = html_raw.decode("utf-8")
        boot = json.loads(
            page.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split("</script>", 1)[0]
        )
        assert boot["ui_preferences"] == {"locale": "en"}


@pytest.mark.parametrize("mode", ["a", "b"])
def test_mcp_app_ui_preferences_roundtrip(api, tmp_path, monkeypatch, mode):
    state, _, request = api
    data_dir = tmp_path / f"data_{mode}"
    monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(data_dir))
    task = approval_task(state) if mode == "b" else None

    if mode == "b":
        def fake_http(method, url, payload=None, **kwargs):
            parsed = urlsplit(url)
            route = parsed.path + (f"?{parsed.query}" if parsed.query else "")
            body = json.dumps(payload).encode("utf-8") if payload is not None else b""
            code, _, raw = request(method, route, body)
            return code, json.loads(raw)

        monkeypatch.setattr(server, "_http_json", fake_http)

    async def exercise():
        c2s_w, c2s_r = anyio.create_memory_object_stream(16)
        s2c_w, s2c_r = anyio.create_memory_object_stream(16)

        @asynccontextmanager
        async def streams():
            yield c2s_r, s2c_w

        monkeypatch.setattr(server, "stdio_server", streams)
        monkeypatch.setattr(server.signal, "signal", lambda *_: None)
        async with anyio.create_task_group() as tg:
            tg.start_soon(server.run_server, mode, state.base_url, tmp_path / f"logs_{mode}", True)
            async with c2s_w, s2c_r, ClientSession(s2c_r, c2s_w) as session:
                await session.initialize()
                invalid = await session.call_tool("app_set_ui_preferences", {"locale": "de"})
                assert invalid.is_error is True

                saved = await session.call_tool("app_set_ui_preferences", {"locale": "en"})
                assert saved.is_error is False
                assert saved.structured_content["ok"] is True
                assert saved.structured_content["ui_preferences"] == {"locale": "en"}

                opened = await session.call_tool("open_harness_ui", {})
                assert opened.structured_content["ui_preferences"] == {"locale": "en"}

                listed = await session.call_tool("app_list_tasks", {})
                assert listed.structured_content["ui_preferences"] == {"locale": "en"}

                if mode == "b":
                    assert task is not None
                    brief = await session.call_tool("app_get_task_brief", {"task_id": task["task_id"]})
                    assert brief.structured_content["ui_preferences"] == {"locale": "en"}
                    brief_apr = await session.call_tool(
                        "app_get_task_brief",
                        {"task_id": task["task_id"], "approval_id": task["approval"]["approval_id"]},
                    )
                    assert brief_apr.structured_content["ui_preferences"] == {"locale": "en"}

                switched = await session.call_tool("app_set_ui_preferences", {"locale": "zh"})
                assert switched.is_error is False
                assert switched.structured_content["ui_preferences"] == {"locale": "zh"}
                assert (await session.call_tool("app_list_tasks", {})).structured_content["ui_preferences"] == {
                    "locale": "zh"
                }

    anyio.run(exercise)
    if mode == "a":
        prefs_file = data_dir / "runtime" / "ui_preferences.json"
        assert json.loads(prefs_file.read_text(encoding="utf-8")) == {"locale": "zh"}
    else:
        assert state.get_ui_preferences() == {"locale": "zh"}


@pytest.mark.parametrize("terminal", ["cancelled", "failed"])
def test_retained_approval_cannot_change_a_terminal_task(api, monkeypatch, terminal):
    state, _, request = api
    rec = approval_task(state)
    tid, approval = rec["task_id"], rec["approval"]
    stop = state.engine.cancel_task if terminal == "cancelled" else state.engine.fail_task
    assert stop(tid)[0]
    saved = state.engine.get_task(tid)
    for route in ("/api/brief", "/api/approve", "/api/approve?include_diff=0"):
        path = route + ("&" if "?" in route else "?") + "task_id=" + tid
        payload = json.loads(request("GET", path)[2])
        assert payload["approval"]["is_pending"] is False
    listed, = json.loads(request("GET", "/api/tasks")[2])["tasks"]
    assert listed["status"] == terminal and listed["approval"]["is_pending"] is False
    assert server._compact_task(saved)["approval"]["is_pending"] is False
    monkeypatch.setattr(daemon.time, "time", lambda: approval["expires_at"] + 30)
    assert not state.engine.validate_pending_approval(tid, approval["approval_id"], trusted=True)[0]
    assert state.engine.get_task(tid) == saved


def test_expiration_boundary_is_shared_by_console_and_engine(api, monkeypatch):
    state, _, request = api
    task = approval_task(state)
    tid, approval = task["task_id"], task["approval"]
    monkeypatch.setattr(daemon.time, "time", lambda: approval["expires_at"])
    payload = json.loads(request("GET", "/api/brief?task_id=" + tid)[2])
    assert not payload["approval"]["is_pending"]
    assert not state.engine.validate_pending_approval(tid, approval["approval_id"], trusted=True)[0]
    assert state.engine.get_task(tid)["error"] == "approval_expired"


def test_dashboard_skips_event_serialization_but_preserves_total(api, monkeypatch):
    from ajia_harness import task_engine

    state, _, request = api
    task = approval_task(state)
    original = task_engine.asdict

    def no_events(obj):
        assert not isinstance(obj, task_engine.TaskEvent)
        return original(obj)

    monkeypatch.setattr(task_engine, "asdict", no_events)
    entry, = json.loads(request("GET", "/api/tasks")[2])["tasks"]
    assert entry["events"] == [] and entry["events_total"] == len(task["events"]) > 0
    assert server._compact_task(entry, include_events=False) == entry


@pytest.mark.parametrize("field,value", [
    ("auto_review", "false"), ("auto_review", 1), ("prompt", ["oops"]), ("role", ["coder"]),
    ("depends_on", "task_a"), ("depends_on", [" "]), ("depends_on", [None]),
])
def test_bad_dispatch_values_never_queue_a_task(api, field, value):
    state, _, request = api
    raw = json.dumps({"prompt": "do work", field: value}).encode()
    code, _, body = request("POST", "/cli-tasks", raw)
    assert code == 400 and field in json.loads(body)["error"]
    assert state.engine.list_tasks() == []
    state.dispatcher.poll_and_dispatch.assert_not_called()


@pytest.mark.parametrize("invalid", [
    {"instruction": 42}, {"timeout_sec": "invalid"}, {"timeout_sec": False}, {"source": []},
])
def test_invalid_resume_request_is_non_mutating(api, tmp_path, invalid):
    state, _, request = api
    engine = state.engine
    tid = engine.start_cli_task("try", str(tmp_path))["task_id"]
    engine.mark_cli_running(tid, worktree_path=str(tmp_path))
    engine.fail_cli_task(tid, "timeout")
    before = engine.get_task(tid)
    state.dispatcher.resume_cli_task.side_effect = engine.resume_cli_task
    code, _, raw = request("POST", f"/tasks/{tid}/resume", json.dumps(invalid).encode())
    assert code == 400 and next(iter(invalid)) in json.loads(raw)["error"]
    assert engine.get_task(tid) == before
    state.dispatcher.poll_and_dispatch.assert_not_called()


@pytest.mark.parametrize("body", [
    b"[]", b"[", b'{"label":{}}', b'{"duration_sec":null}', b'{"total_steps":true}',
    b'{"fail_at_step":"crash"}', b'{"require_approval":"false"}',
])
def test_invalid_mock_task_options_return_400_without_creating_task(api, body):
    state, _, request = api
    code, _, raw = request("POST", "/tasks", body)
    assert code == 400 and json.loads(raw)["error"]
    assert not state.engine.list_tasks()


@pytest.mark.parametrize("action, body", [
    ("steer", {"instruction": []}), ("steer", {"instruction": "   "}), ("fail", {"error": {}}),
    ("approve", {"decision": "rework", "steer_note": 1}), ("rework", {"source": [], "feedback": "review"}),
])
def test_malformed_actions_cannot_corrupt_task_history(api, action, body):
    state, _, request = api
    task = approval_task(state)
    tid = task["task_id"]
    code, _, raw = request("POST", f"/tasks/{tid}/{action}", json.dumps(body).encode())
    assert code == 400 and json.loads(raw)["error"]
    assert task == state.engine.get_task(tid)
    state.dispatcher.resolve_approval.assert_not_called()


def test_commit_error_restores_task_and_returns_retryable_response(api, monkeypatch):
    state, _, request = api
    task = approval_task(state)
    tid = task["task_id"]
    monkeypatch.setattr(state.engine, "_write_snapshot", Mock(side_effect=OSError("private path")))
    for url in (f"/tasks/{tid}/fail", "/tasks", "/tasks/prune"):
        code, headers, raw = request("POST", url, b"{}")
        assert code == 503 and headers["Cache-Control"] == "no-store"
        assert not json.loads(raw)["ok"] and b"private path" not in raw
        assert state.engine.list_tasks() == [task]


@pytest.mark.parametrize("policy", [
    {"allow_deletions": "false"}, {"enabled": "false"}, {"require_tests_passed": 0},
    {"max_auto_rework": "2"}, {"max_diff_lines": -1}, {"verify_timeout_sec": 0}, {"allowed_paths": "src"},
])
def test_malformed_review_policy_never_enables_a_gate_or_starts_a_worker(api, policy):
    state, _, request = api
    args = {"prompt": "test", "sandbox": "workspace-write", "review_policy": policy}
    code, _, raw = request("POST", "/cli-tasks", json.dumps(args).encode())
    assert code == 400 and next(iter(policy)) in json.loads(raw)["error"]
    assert not state.engine.list_tasks()
    state.dispatcher.poll_and_dispatch.assert_not_called()


def test_approval_excludes_simultaneous_reject_rework_and_rollback(api, tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    state, _, _ = api
    task = approval_task(state)
    tid, aid = task["task_id"], task["approval"]["approval_id"]
    dispatcher = daemon.CliTaskDispatcher(state.engine, worktree_root=tmp_path / "trees")
    verifying, release = threading.Event(), threading.Event()

    def hold_verification(*args):
        verifying.set()
        assert release.wait(5)
        return False, "verification failed"

    monkeypatch.setattr(dispatcher, "_approve_cli_task", hold_verification)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(dispatcher.resolve_approval, tid, aid, "approve", "test", True)
            try:
                assert verifying.wait(3)
                for decision in ("approve", "reject", "rework", "continue_review"):
                    ok, error = dispatcher.resolve_approval(tid, aid, decision, "test", True, "please update")
                    assert not ok and "正在验证" in error
                ok, error = dispatcher.rollback_round(tid, 1)
                assert not ok and "正在验证" in error
                assert task == state.engine.get_task(tid)
            finally:
                release.set()
            assert pending.result() == (False, "verification failed")
        assert dispatcher.resolve_approval(tid, aid, "reject", "test", True)[0]
    finally:
        dispatcher.shutdown(wait=True)


def test_local_login_keeps_return_target_escaped_and_does_not_echo_invalid_token(api):
    state, _, request = api
    state.set_ui_preferences({"locale": "en"})
    form = urlencode({"task_id": 'a"<test>', "approval_id": "b&2", "approval_token": "错误令牌"}).encode()
    code, headers, body = request("POST", "/approval-login", form, headers={})
    assert code == 403 and "Set-Cookie" not in headers
    page = body.decode()
    assert 'lang="en"' in page and 'role="alert"' in page
    assert "错误令牌" not in page and state.approval_token not in page
    assert 'value="a&quot;&lt;test&gt;"' in page and 'value="b&amp;2"' in page


def test_prune_preserves_failed_cleanup_across_restart_and_retries_on_request(api, tmp_path, monkeypatch):
    state, _, request = api
    engine = state.engine
    tid = engine.start_cli_task("work", str(tmp_path))["task_id"]
    tree = tmp_path / "tree"
    tree.mkdir()
    engine.mark_cli_running(tid, worktree_path=str(tree))
    engine.fail_cli_task(tid, "timeout")
    other = engine.start_task()["task_id"]
    engine.fail_task(other)
    active = engine.start_task()["task_id"]

    def fail_first(*args):
        # Do not prune newly finished tasks or let a resume race cleanup.
        assert engine.fail_task(active)[0]
        assert not engine.resume_cli_task(tid)[0]
        raise OSError("worktree busy")

    cleanup = Mock(side_effect=fail_first)
    monkeypatch.setattr(daemon.WorktreeManager, "cleanup", cleanup)
    code, _, raw = request("POST", "/tasks/prune")
    assert code == 200 and [t["task_id"] for t in json.loads(raw)["pruned"]] == [other]
    state.engine = restored = TaskEngine("test", state_file=engine.state_file)
    task = restored.get_task(tid)
    assert task["pending_cleanup"]["prune"] and task["events"][-1]["event_type"] == "cleanup_failed"
    assert restored.get_task(active) and not restored.list_pending_cleanups()
    assert not restored.update_cli_rollback(tid, Mock(side_effect=AssertionError()))[0]

    # A cleanup that silently leaves the path behind is also incomplete.
    cleanup.side_effect = None
    _, _, raw = request("POST", "/tasks/prune")
    assert [t["task_id"] for t in json.loads(raw)["pruned"]] == [active]
    assert restored.get_task(tid)["pending_cleanup"]
    cleanup.side_effect = lambda repo, path, branch: path.rmdir()
    _, _, raw = request("POST", "/tasks/prune")
    assert [t["task_id"] for t in json.loads(raw)["pruned"]] == [tid]
    assert cleanup.call_count == 3 and not tree.exists() and not restored.list_tasks()


def test_prune_does_not_touch_worktree_without_committed_intent(api, tmp_path, monkeypatch):
    state, _, request = api
    engine = state.engine
    tid = engine.start_cli_task("work", str(tmp_path))["task_id"]
    engine.mark_cli_running(tid, worktree_path=str(tmp_path / "tree"))
    engine.cancel_task(tid)
    before = engine.get_task(tid)
    cleanup = Mock()
    monkeypatch.setattr(daemon.WorktreeManager, "cleanup", cleanup)
    monkeypatch.setattr(engine, "_write_snapshot", Mock(side_effect=OSError("disk full")))
    assert request("POST", "/tasks/prune")[0] == 503
    cleanup.assert_not_called()
    assert engine.get_task(tid) == before


def test_cleanup_rejects_repository_or_parent_as_a_worktree(tmp_path):
    parent = tmp_path / "workspace"
    repo = parent / "project"
    repo.mkdir(parents=True)
    marker = repo / "keep.txt"
    marker.write_text("keep")
    for wrong_path in (repo, parent):
        with pytest.raises(ValueError, match="repository"):
            daemon.WorktreeManager.cleanup(repo, wrong_path, None)
        assert marker.read_text() == "keep"
