"""Socket-free coverage for the Mode B daemon startup and recycle path."""

import io
import json
import re
import sys
import urllib.error
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness import daemon, paths, server
from ajia_harness.task_engine import TaskEngine
from test_approval_api import in_memory_requests


DAEMON_URL = "http://127.0.0.1:18923"


def test_health_advertises_idle_shutdown(tmp_path):
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    state = daemon.DaemonState(engine, Mock(), Mock(), "127.0.0.1", 18923)
    engine.start_task(label="queued")

    code, _, raw = in_memory_requests(state)("GET", "/health", headers={})

    assert code == 200
    health = json.loads(raw)
    assert health["idle_shutdown"] is True
    assert health["code_fingerprint"] == server._CODE_FINGERPRINT
    assert health["active_tasks"] == 1


def test_code_fingerprint_depends_on_relative_python_paths_and_bytes(tmp_path, monkeypatch):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root, names in [(first, ["z.py", "a.py"]), (second, ["a.py", "z.py"])]:
        package = root / "ajia_harness"
        package.mkdir(parents=True)
        for name in names:
            (package / name).write_bytes(f"# {name}\n".encode())

    monkeypatch.setattr(paths, "BASE_DIR", first)
    original = paths.compute_code_fingerprint()
    assert re.fullmatch(r"[0-9a-f]{16}", original)
    monkeypatch.setattr(paths, "BASE_DIR", second)
    package = second / "ajia_harness"
    (package / "notes.txt").write_text("ignored")
    assert paths.compute_code_fingerprint() == original
    (package / "a.py").write_bytes(b"# b.py\n")
    edited = paths.compute_code_fingerprint()
    assert edited != original
    (package / "a.py").rename(package / "b.py")
    assert paths.compute_code_fingerprint() != edited

    read_bytes = Path.read_bytes

    def unreadable(path):
        if path.name == "z.py":
            raise PermissionError(path)
        return read_bytes(path)

    readable = paths.compute_code_fingerprint()
    monkeypatch.setattr(Path, "read_bytes", unreadable)
    assert paths.compute_code_fingerprint() != readable
    assert paths.compute_code_fingerprint() == paths.compute_code_fingerprint()


class DaemonStub:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.health = self.current_health()
        self.tasks = []
        self.calls = []
        self.shutdown_response = (200, {"ok": True})
        self.stopping = False
        self.stopped = False
        self.release_listener = True
        self.posts = []
        self.submit_error = None

    def current_health(self):
        return {
            "ok": True, "version": server.APP_VERSION, "code_fingerprint": server._CODE_FINGERPRINT,
            "data_dir": str(self.data_dir), "active_tasks": 0, "idle_shutdown": True, "conversation_outbox": 1,
        }

    def open(self, req, *, timeout):
        assert urlsplit(req.full_url).netloc == urlsplit(DAEMON_URL).netloc
        route = (req.get_method(), urlsplit(req.full_url).path)
        self.calls.append(route)
        status = 200
        if route == ("GET", "/health"):
            if self.stopped:
                raise urllib.error.URLError(ConnectionRefusedError("daemon exited"))
            if self.stopping and self.release_listener:
                self.stopped = True
            body = self.health
        elif route == ("GET", "/tasks"):
            body = {"tasks": self.tasks}
        elif route == ("POST", "/shutdown"):
            assert server._DAEMON_START_LOCK.locked()
            assert self.health.get("idle_shutdown") is True
            assert req.get_header("X-approval-token") == "old-daemon-token"
            assert json.loads(req.data) == {"if_idle": True}
            status, body = self.shutdown_response
            self.stopping = status == 200
        elif route[0] == "POST" and route[1] in {"/api/approve", "/api/tasks/task-id/rollback", "/tasks/prune"}:
            self.posts.append(req.get_header("X-approval-token"))
            body = {"ok": True}
        elif route == ("POST", "/cli-tasks"):
            if self.submit_error is not None:
                raise self.submit_error
            status, body = 201, {"task": {"status": "queued"}}
        elif route == ("POST", "/tasks/task-id/retry"):
            status, body = 200, {"task": {"status": "queued"}}
        else:
            pytest.fail(f"Unexpected request {route}")
        response = io.BytesIO(json.dumps(body).encode("utf-8"))
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, body["error"], {}, response)
        response.status = status
        return response

    def spawn(self, args, **kwargs):
        assert self.stopped
        assert server._DAEMON_START_LOCK.locked()
        assert args[0] == sys.executable
        assert args[args.index("--state-file") + 1] == str(self.data_dir / "runtime" / "daemon_state.json")
        assert kwargs["start_new_session"] is True
        (self.data_dir / "runtime" / "approval.token").write_text("new-daemon-token")
        self.health = self.current_health()
        self.stopping = self.stopped = False


@pytest.fixture
def local_daemon(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "approval.token").write_text("old-daemon-token\n")
    stub = DaemonStub(tmp_path)
    spawn = Mock(side_effect=stub.spawn)
    monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AJIA_HARNESS_APPROVAL_TOKEN", raising=False)
    monkeypatch.setattr(server, "_DAEMON_CONFLICT_ERROR", None)
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", None)
    monkeypatch.setattr(server, "_open_local_daemon", stub.open)
    monkeypatch.setattr(server.urllib.request, "urlopen", stub.open)
    monkeypatch.setattr(server.subprocess, "Popen", spawn)
    monkeypatch.setattr(server.time, "sleep", lambda seconds: None)
    return stub, spawn, tmp_path / "logs"


@pytest.mark.parametrize("drift", ["version", "fingerprint"])
def test_recycles_stale_idle_daemon(local_daemon, monkeypatch, drift):
    stub, spawn, logs = local_daemon
    # Recycle uses the token belonging to the running daemon.
    monkeypatch.setenv("AJIA_HARNESS_APPROVAL_TOKEN", "new-config-token")
    if drift == "version":
        stub.health["version"] = "old"
    else:
        stub.health["code_fingerprint"] = "old"

    assert server._ensure_local_daemon(DAEMON_URL, logs) == (True, None)
    spawn.assert_called_once()
    assert stub.calls == [("GET", "/health"), ("POST", "/shutdown"), ("GET", "/health"),
                          ("GET", "/health"), ("GET", "/health")]
    assert server._ensure_local_daemon(DAEMON_URL, logs) == (True, None)
    spawn.assert_called_once()


def test_foreign_data_dir_prevents_recycle_even_when_idle(local_daemon):
    stub, spawn, logs = local_daemon
    stub.health.update(data_dir=str(stub.data_dir / "foreign"), version="old")
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert not ok and "running daemon uses data_dir" in error and "foreign" in error
    assert stub.calls == [("GET", "/health")]
    spawn.assert_not_called()


def test_remote_daemon_prevents_auto_start(local_daemon):
    stub, spawn, logs = local_daemon
    assert server._ensure_local_daemon("http://example.com:18923", logs) == (False, None)
    assert stub.calls == []
    spawn.assert_not_called()


@pytest.mark.parametrize("capability", [{}, {"idle_shutdown": False}, {"idle_shutdown": 1}])
def test_legacy_older_version_requires_manual_restart(local_daemon, capability):
    stub, spawn, logs = local_daemon
    stub.health.pop("idle_shutdown")
    stub.health.update(capability, version="old")

    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)

    assert not ok and "version mismatch" in error and "Restart the daemon manually" in error
    assert stub.calls == [("GET", "/health")]
    spawn.assert_not_called()


@pytest.mark.parametrize("post_times_out", [False, True])
def test_legacy_matching_version_allows_exactly_one_submission(local_daemon, monkeypatch, post_times_out):
    stub, spawn, logs = local_daemon
    stub.health = {"ok": True, "data_dir": str(stub.data_dir), "version": server.APP_VERSION}
    if post_times_out:
        stub.submit_error = TimeoutError("timed out after connect")
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", (DAEMON_URL, logs))

    assert server._ensure_local_daemon(DAEMON_URL, logs) == (True, None)
    code, body = server._http_json("POST", DAEMON_URL + "/cli-tasks", {"prompt": "once"}, timeout=0.1)

    if post_times_out:
        assert code == 503 and "timed out after connect" in body["error"]
    else:
        assert code == 201
    assert stub.calls == [("GET", "/health"), ("GET", "/health"), ("POST", "/cli-tasks")]
    spawn.assert_not_called()


@pytest.mark.parametrize("active_tasks", [1, 0], ids=["busy", "idle"])
def test_legacy_stale_fingerprint_preserves_reads_and_approvals(local_daemon, monkeypatch, active_tasks):
    stub, spawn, logs = local_daemon
    stub.health = {
        "ok": True,
        "mode": "b_daemon",
        "version": server.APP_VERSION,
        "code_fingerprint": "0123456789abcdef",
        "active_tasks": active_tasks,
        "data_dir": str(stub.data_dir),
        "pid": 12345,
        "uptime_sec": 12.5,
        "base_url": DAEMON_URL,
        "conversation_outbox": 1,
    }
    stub.tasks = [{"task_id": "approval-task", "status": "waiting_for_approval"}]
    if active_tasks:
        stub.tasks.append({"task_id": "active-task", "status": "running"})
    approval = {"task_id": "approval-task", "approval_id": "approval", "decision": "reject", "source": "mcp_app_ui"}
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", (DAEMON_URL, logs))

    assert server._ensure_local_daemon(DAEMON_URL, logs) == (True, None)
    for path, payload in [("/cli-tasks", {"prompt": "test"}), ("/tasks/task-id/retry", {})]:
        code, body = server._http_json("POST", DAEMON_URL + path, payload)
        assert code == 503 and body["daemon_conflict"] is True
        assert "code fingerprint mismatch" in body["error"]
        assert "Restart the daemon manually" in body["error"]
    assert server._http_json("GET", DAEMON_URL + "/tasks") == (200, {"tasks": stub.tasks})
    assert server._http_json("POST", DAEMON_URL + "/api/approve", approval) == (200, {"ok": True})

    assert [path for method, path in stub.calls if method == "POST"] == ["/api/approve"]
    assert stub.posts == ["old-daemon-token"]
    spawn.assert_not_called()


def test_probe_daemon_health_keeps_two_value_version_mismatch(local_daemon):
    stub, _, _ = local_daemon

    status, error = server._probe_daemon_health(
        DAEMON_URL, expected_data_dir=stub.data_dir, expected_version="9.9.9",
    )

    assert status == "mismatch" and "version mismatch" in error and "9.9.9" in error


def test_busy_older_version_prevents_recycle(local_daemon):
    stub, spawn, logs = local_daemon
    stub.health.update(version="old", active_tasks=2)
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert not ok and "version mismatch" in error
    assert "2 active task(s) running; wait for them to finish or restart the daemon" in error
    assert stub.calls == [("GET", "/health")]
    spawn.assert_not_called()


@pytest.mark.parametrize("count", [None, False, -1])
def test_unknown_active_task_count_prevents_recycle(local_daemon, count):
    stub, spawn, logs = local_daemon
    stub.health.update(version="old", active_tasks=count)
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert not ok and "could not verify the daemon is idle" in error
    assert stub.calls == [("GET", "/health")]
    spawn.assert_not_called()


@pytest.mark.parametrize("path, payload, success_code", [
    ("/cli-tasks", {"prompt": "test"}, 201),
    ("/tasks/task-id/retry", {}, 200),
], ids=["submit", "retry"])
def test_same_version_busy_daemon_blocks_execution_until_recycle(local_daemon, monkeypatch, path, payload, success_code):
    stub, spawn, logs = local_daemon
    stub.health.update(code_fingerprint="old", active_tasks=1)
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", (DAEMON_URL, logs))

    assert server._ensure_local_daemon(DAEMON_URL, logs) == (True, None)
    assert "daemon_stale_active_tasks" in (logs / "lifecycle_mode_b.log").read_text()
    assert server._http_json("GET", DAEMON_URL + "/tasks")[0] == 200
    assert server._http_json("POST", DAEMON_URL + "/api/approve", {"decision": "reject"})[0] == 200
    assert stub.posts == ["old-daemon-token"]
    code, body = server._http_json("POST", DAEMON_URL + path, payload)
    assert code == 503 and body["daemon_conflict"] is True and "code fingerprint mismatch" in body["error"]
    assert ("POST", path) not in stub.calls
    assert ("POST", "/shutdown") not in stub.calls
    spawn.assert_not_called()

    stub.health["active_tasks"] = 0
    assert server._http_json("POST", DAEMON_URL + path, payload)[0] == success_code
    assert [call for call in stub.calls if call[0] == "POST"] == [
        ("POST", "/api/approve"), ("POST", "/shutdown"), ("POST", path),
    ]
    spawn.assert_called_once()


@pytest.mark.parametrize("path, payload", [
    ("/api/approve", {"decision": "reject"}),
    ("/api/tasks/task-id/rollback", {"target_round": 1}),
    ("/tasks/prune", {}),
], ids=["approve", "rollback", "prune"])
def test_approval_routes_read_fresh_token_after_deferred_restart(local_daemon, monkeypatch, path, payload):
    stub, spawn, logs = local_daemon
    stub.health.update(version="old", active_tasks=1)
    assert server._ensure_local_daemon(DAEMON_URL, logs)[0] is False
    stub.health["active_tasks"] = 0
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", (DAEMON_URL, logs))
    code, _ = server._http_json("POST", DAEMON_URL + path, payload)
    assert code == 200 and stub.posts == ["new-daemon-token"]
    spawn.assert_called_once()


@pytest.mark.parametrize("version", ["old", server.APP_VERSION])
def test_shutdown_conflict_preserves_work_started_after_health_probe(local_daemon, version):
    stub, spawn, logs = local_daemon
    stub.health.update(version=version, code_fingerprint="old")
    stub.shutdown_response = (409, {"ok": False, "error": "Daemon has active tasks", "active_tasks": 1})
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert ok is (version == server.APP_VERSION)
    if not ok:
        assert "1 active task(s) running" in error
    assert stub.calls == [("GET", "/health"), ("POST", "/shutdown")]
    spawn.assert_not_called()


def test_no_spawn_until_old_daemon_releases_listener(local_daemon, monkeypatch):
    stub, spawn, logs = local_daemon
    stub.health["version"] = "old"
    stub.release_listener = False
    monkeypatch.setattr(server.time, "monotonic", Mock(side_effect=[0, 0, 1, 2, 3]))
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert not ok and "Timed out waiting for the daemon to shut down" in error
    assert stub.stopping
    spawn.assert_not_called()


def test_missing_local_token_prevents_recycle(local_daemon, monkeypatch):
    stub, spawn, logs = local_daemon
    stub.health["version"] = "old"
    (stub.data_dir / "runtime" / "approval.token").unlink()
    monkeypatch.setenv("AJIA_HARNESS_APPROVAL_TOKEN", "configured-token")
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert not ok and "runtime/approval.token" in error
    assert stub.calls == [("GET", "/health")]
    spawn.assert_not_called()
