"""Release-hardening tests for daemon identity checks, safe retries, and port config."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest
import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness import daemon, server


def _start_stub_server(handler_cls: type[BaseHTTPRequestHandler]):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{port}"


def test_probe_and_ensure_daemon_rejects_mismatched_data_dir_and_version(tmp_path, monkeypatch):
    dir_a = tmp_path / "profile_a"
    dir_b = tmp_path / "profile_b"
    dir_a.mkdir()
    dir_b.mkdir()

    class HealthHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            payload = json.dumps({
                "ok": True,
                "mode": "b_daemon",
                "data_dir": str(dir_a),
                "version": server.APP_VERSION,
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    httpd, url = _start_stub_server(HealthHandler)
    try:
        # Matching data_dir & version succeeds
        monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(dir_a))
        ok, conflict = server._ensure_local_daemon(url, dir_a / "logs")
        assert ok is True and conflict is None

        # Different data_dir fails explicitly instead of silently reusing daemon A
        monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(dir_b))
        ok, conflict = server._ensure_local_daemon(url, dir_b / "logs")
        assert ok is False and conflict is not None
        assert "data_dir" in conflict and str(dir_a) in conflict and str(dir_b) in conflict

        # Version mismatch also fails explicitly
        status, err = server._probe_daemon_health(url, expected_data_dir=dir_a, expected_version="9.9.9")
        assert status == "mismatch" and err and "version" in err.lower()
    finally:
        server._DAEMON_CONFLICT_ERROR = None
        httpd.shutdown()
        httpd.server_close()


def test_http_json_does_not_retry_post_on_timeout_after_connect(tmp_path, monkeypatch):
    post_count = 0

    class SlowPostHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            payload = json.dumps({
                "ok": True,
                "data_dir": str(tmp_path),
                "version": server.APP_VERSION,
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            nonlocal post_count
            post_count += 1
            time.sleep(0.4)
            payload = b'{"ok": true}'
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass

    httpd, url = _start_stub_server(SlowPostHandler)
    try:
        monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(server, "_AUTO_START_CONFIG", (url, tmp_path / "logs"))
        monkeypatch.setattr(server, "_DAEMON_CONFLICT_ERROR", None)
        code, body = server._http_json("POST", f"{url}/cli-tasks", {"prompt": "once"}, timeout=0.1)
        assert code == 503
        assert "error" in body
        assert post_count == 1
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_default_daemon_url_honors_ajia_harness_port(monkeypatch):
    monkeypatch.delenv("AJIA_HARNESS_URL", raising=False)
    monkeypatch.setenv("AJIA_HARNESS_PORT", "19999")
    assert server._default_daemon_url() == "http://127.0.0.1:19999"


@pytest.mark.parametrize("legacy_url", ["", "http://127.0.0.1:29991"])
def test_server_and_ctl_ignore_mock_daemon_url_and_port(monkeypatch, legacy_url):
    monkeypatch.delenv("AJIA_HARNESS_URL", raising=False)
    monkeypatch.delenv("AJIA_HARNESS_PORT", raising=False)
    monkeypatch.setenv("MOCK_DAEMON_URL", legacy_url)
    monkeypatch.setenv("MOCK_DAEMON_PORT", "29992")
    assert server._default_daemon_url() == "http://127.0.0.1:18923"

    ctl_url = subprocess.check_output(
        [sys.executable, "-c", "from ajia_harness.ctl import DEFAULT_URL; print(DEFAULT_URL)"],
        cwd=server.BASE_DIR,
        text=True,
    )
    assert ctl_url.strip() == "http://127.0.0.1:18923"


@pytest.mark.parametrize("configured_port", [None, "19999"])
def test_daemon_main_ignores_mock_daemon_port(tmp_path, monkeypatch, configured_port):
    monkeypatch.setenv("MOCK_DAEMON_PORT", "29992")
    if configured_port is None:
        monkeypatch.delenv("AJIA_HARNESS_PORT", raising=False)
    else:
        monkeypatch.setenv("AJIA_HARNESS_PORT", configured_port)
    monkeypatch.setattr(sys, "argv", ["daemon.py"])
    monkeypatch.setattr(daemon, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(daemon, "LOG_DIR", tmp_path / "logs")
    http_server = Mock(side_effect=RuntimeError("stop before binding"))
    monkeypatch.setattr(daemon, "ThreadingHTTPServer", http_server)

    with pytest.raises(RuntimeError, match="stop before binding"):
        daemon.main()
    http_server.assert_called_once()
    assert http_server.call_args.args[0] == ("127.0.0.1", int(configured_port or "18923"))


def test_server_ignores_mock_approval_token(tmp_path, monkeypatch):
    monkeypatch.delenv("AJIA_HARNESS_APPROVAL_TOKEN", raising=False)
    monkeypatch.setenv("MOCK_APPROVAL_TOKEN", "legacy-token")
    monkeypatch.setattr(server, "get_runtime_dir", lambda: tmp_path)
    assert server._read_local_approval_token() is None
    (tmp_path / "approval.token").write_text("file-token\n", encoding="utf-8")
    assert server._read_local_approval_token() == "file-token"

    monkeypatch.setenv("AJIA_HARNESS_APPROVAL_TOKEN", " env-token ")
    assert server._read_local_approval_token() == "env-token"


def test_daemon_state_ignores_mock_approval_token(tmp_path, monkeypatch):
    monkeypatch.delenv("AJIA_HARNESS_APPROVAL_TOKEN", raising=False)
    monkeypatch.setenv("MOCK_APPROVAL_TOKEN", "legacy-token")
    monkeypatch.setattr(daemon.secrets, "token_urlsafe", lambda _: "generated-token")
    state = daemon.DaemonState(Mock(), Mock(), Mock(), "127.0.0.1", 18923, data_dir=tmp_path)
    assert state.is_valid_token("generated-token")
    assert not state.is_valid_token("legacy-token")

    monkeypatch.setenv("AJIA_HARNESS_APPROVAL_TOKEN", " env-token ")
    state = daemon.DaemonState(Mock(), Mock(), Mock(), "127.0.0.1", 18923, data_dir=tmp_path)
    assert state.is_valid_token("env-token")


def test_upgraded_adapter_blocks_old_daemon_and_reports_invalid_success_payloads(tmp_path, monkeypatch):
    version = "0.3.2"
    response_body = {}
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = ({"ok": True, "version": version, "data_dir": str(tmp_path)}
                    if self.path == "/health" else response_body)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_POST(self):
            posts.append(self.path)
            self.do_GET()

    httpd, url = _start_stub_server(Handler)
    try:
        monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(server, "_DAEMON_CONFLICT_ERROR", None)
        ok, message = server._ensure_local_daemon(url, tmp_path / "logs")
        assert not ok and "version mismatch" in message

        async def check():
            nonlocal version, response_body
            # Manually managed daemons do not use the auto-start health check.
            params = StdioServerParameters(command=sys.executable,
                args=[str(server.BASE_DIR / "server.py"), "--mode", "b", "--daemon-url", url, "--log-dir", str(tmp_path)],
                env={**os.environ, "AJIA_HARNESS_AUTO_START_DAEMON": "0"})
            async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
                await session.initialize()
                execution_calls = [
                    ("start_cli_task", {"role": "researcher", "prompt": "locate"}, "/cli-tasks"),
                    ("rework_cli_task", {"task_id": "t", "feedback": "adjust"}, "/tasks/t/rework"),
                    ("resume_cli_task", {"task_id": "t"}, "/tasks/t/resume"),
                ]
                for name, arguments, _ in execution_calls:
                    blocked = await session.call_tool(name, arguments)
                    assert blocked.is_error and "Restart the daemon" in blocked.content[0].text
                assert not posts
                version = server.APP_VERSION
                response_body = {"task": {"task_id": "t", "status": "queued"}}
                for name, arguments, _ in execution_calls:
                    result = await session.call_tool(name, arguments)
                    assert not result.is_error
                assert posts == [path for _, _, path in execution_calls]
                cases = [
                    ("start_cli_task", {"prompt": "locate"}, {}),
                    ("wait_cli_task", {"task_id": "t"}, {"task": None}),
                    ("get_cli_task", {"task_id": "t"}, {"task": {"task_id": "t", "status": "running", "approval": []}}),
                    ("list_cli_tasks", {}, {"tasks": [{}]}),
                    ("list_cli_roles", {}, {"roles": []}),
                    ("rework_cli_task", {"task_id": "t", "feedback": "adjust"}, {}),
                    ("resume_cli_task", {"task_id": "t"}, []),
                ]
                for name, arguments, response_body in cases:
                    for detail in ("summary", "full"):
                        res = await session.call_tool(name, {**arguments, "detail": detail})
                        assert res.is_error and "Invalid" in json.loads(res.content[0].text)["error"]

                task = {"task_id": "t", "status": "waiting_for_approval"}
                for detail in ("summary", "full"):
                    for field, value, invalid_key in [
                        ("approval", {"status": "pending", "approval_id": ["bad"]}, "approval_id"),
                        ("active_round_host_verification", {"all_passed": "false"}, "all_passed"),
                        ("rounds", [{"round": 1, "prechecks": {"all_passed": 0}}], "all_passed"),
                    ]:
                        response_body = {"task": {**task, field: value}, "timed_out": False}
                        res = await session.call_tool("wait_cli_task", {"task_id": "t", "detail": detail})
                        error = json.loads(res.content[0].text)
                        assert res.is_error and invalid_key in error["error"] and "approval_url" not in error
                    response_body = {"task": {**task, "approval": {"status": "pending", "approval_id": "apr_1"},
                                              "active_round_host_verification": {"all_passed": False}}}
                    res = await session.call_tool("get_cli_task", {"task_id": "t", "detail": detail})
                    body = json.loads(res.content[0].text)
                    assert not res.is_error and body["approval_url"] == f"{url}/approve?task_id=t&approval_id=apr_1"
                    key = "host_verification" if detail == "summary" else "active_round_host_verification"
                    assert body["task"][key]["all_passed"] is False

        anyio.run(check)
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_wire_logger_filters_app_polling_omits_large_blobs_and_rotates(tmp_path):
    from types import SimpleNamespace
    from ajia_harness.wire_logger import LifecycleLogger

    class FakeMsg:
        def __init__(self, data):
            self._data = data

        def model_dump(self, **_kwargs):
            return self._data

    def wrap(data):
        return SimpleNamespace(message=FakeMsg(data))

    logger = LifecycleLogger("mode_b", tmp_path, max_protocol_bytes=4096, max_lifecycle_bytes=512)

    # 1. app_* UI polling request & response are skipped by default
    logger.log_wire("client->server", wrap({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                            "params": {"name": "app_list_tasks", "arguments": {}}}))
    logger.log_wire("server->client", wrap({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "x" * 20000}]}}))
    assert not logger.protocol_path.exists()

    # 2. resources/read HTML body is omitted in protocol log
    logger.log_wire("client->server", wrap({"jsonrpc": "2.0", "id": 2, "method": "resources/read",
                                            "params": {"uri": "ui://ajia-harness/app.html"}}))
    logger.log_wire("server->client", wrap({"jsonrpc": "2.0", "id": 2,
                                            "result": {"contents": [{"uri": "ui://ajia-harness/app.html", "text": "<html>" + "a" * 50000 + "</html>"}]}}))
    entries = [json.loads(line) for line in logger.protocol_path.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == 2
    assert entries[1]["message"]["result"]["contents"][0]["text"].startswith("<omitted ")

    # 3. Model-facing tools/call keeps content intact while omitting huge structuredContent
    logger.log_wire("client->server", wrap({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                            "params": {"name": "wait_cli_task", "arguments": {"task_id": "t1"}}}))
    logger.log_wire("server->client", wrap({"jsonrpc": "2.0", "id": 3,
                                            "result": {"content": [{"type": "text", "text": "{\"ok\":true}"}],
                                                       "structuredContent": {"blob": "y" * 20000}}}))
    entries = [json.loads(line) for line in logger.protocol_path.read_text(encoding="utf-8").splitlines()]
    assert entries[-1]["message"]["result"]["content"][0]["text"] == "{\"ok\":true}"
    assert entries[-1]["message"]["result"]["structuredContent"].startswith("<omitted ")

    # 4. Size-based rotation keeps active log bounded and writes single .1 backup
    for idx in range(10, 40):
        logger.log_wire("client->server", wrap({"jsonrpc": "2.0", "id": idx, "method": "tools/call",
                                                "params": {"name": "get_cli_task", "arguments": {"task_id": f"t_{idx}", "pad": "z" * 300}}}))
    backup = tmp_path / "protocol_mode_b.jsonl.1"
    assert backup.exists() and backup.stat().st_size >= 4096
    assert logger.protocol_path.stat().st_size < 4096 + 1024
    assert (tmp_path / "lifecycle_mode_b.log.1").exists()
