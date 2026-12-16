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

from ajia_harness import paths, server


DAEMON_URL = "http://127.0.0.1:18923"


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
        self.tasks = {"tasks": []}
        self.calls = []
        self.shutdown_response = (200, {"ok": True})
        self.stopping = False
        self.stopped = False
        self.release_listener = True
        self.posts = []

    def current_health(self):
        return {
            "ok": True, "version": server.APP_VERSION, "code_fingerprint": server._CODE_FINGERPRINT,
            "data_dir": str(self.data_dir), "active_tasks": 0, "conversation_outbox": 1,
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
            if isinstance(self.tasks, Exception):
                raise self.tasks
            body = self.tasks
        elif route == ("POST", "/shutdown"):
            assert server._DAEMON_START_LOCK.locked()
            assert req.get_header("X-approval-token") == "old-daemon-token"
            assert json.loads(req.data) == {"if_idle": True}
            status, body = self.shutdown_response
            self.stopping = status == 200
        elif route == ("POST", "/api/approve"):
            self.posts.append(req.get_header("X-approval-token"))
            body = {"ok": True}
        elif route == ("POST", "/cli-tasks"):
            status, body = 201, {"task": {"status": "queued"}}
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


@pytest.mark.parametrize("drift", ["version", "fingerprint", "legacy"])
def test_recycles_stale_idle_daemon(local_daemon, monkeypatch, drift):
    stub, spawn, logs = local_daemon
    # Recycle uses the token belonging to the running daemon.
    monkeypatch.setenv("AJIA_HARNESS_APPROVAL_TOKEN", "new-config-token")
    if drift == "version":
        stub.health["version"] = "old"
    elif drift == "fingerprint":
        stub.health["code_fingerprint"] = "old"
    else:
        stub.health.pop("code_fingerprint")
        stub.health.pop("active_tasks")
        stub.tasks = {"tasks": [{"status": "waiting_for_approval"}, {"status": "completed"}]}

    assert server._ensure_local_daemon(DAEMON_URL, logs) == (True, None)
    spawn.assert_called_once()
    expected = [("GET", "/health")]
    if drift == "legacy":
        expected.append(("GET", "/tasks"))
    assert stub.calls == expected + [("POST", "/shutdown"), ("GET", "/health"),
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


@pytest.mark.parametrize("active_field", [True, False], ids=["health", "legacy-tasks"])
def test_busy_older_version_prevents_recycle(local_daemon, active_field):
    stub, spawn, logs = local_daemon
    stub.health.update(version="old", active_tasks=2)
    if not active_field:
        stub.health.pop("active_tasks")
        stub.tasks = {"tasks": [{"status": status} for status in ["queued", "running", "completed"]]}
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert not ok and "version mismatch" in error
    assert "2 active task(s) running; wait for them to finish or restart the daemon" in error
    assert stub.calls == ([("GET", "/health")] if active_field else [("GET", "/health"), ("GET", "/tasks")])
    spawn.assert_not_called()


@pytest.mark.parametrize("tasks", [{}, {"tasks": [{"status": None}]}, TimeoutError("unavailable")])
def test_unknown_legacy_task_count_prevents_recycle(local_daemon, tasks):
    stub, spawn, logs = local_daemon
    stub.health.update(version="old", active_tasks=False)
    stub.tasks = tasks
    ok, error = server._ensure_local_daemon(DAEMON_URL, logs)
    assert not ok and "could not verify the daemon is idle" in error
    assert stub.calls == [("GET", "/health"), ("GET", "/tasks")]
    spawn.assert_not_called()


def test_same_version_busy_daemon_allows_reads_and_approvals_until_recycle(local_daemon, monkeypatch):
    stub, spawn, logs = local_daemon
    stub.health.update(code_fingerprint="old", active_tasks=1)
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", (DAEMON_URL, logs))

    assert server._ensure_local_daemon(DAEMON_URL, logs) == (True, None)
    assert "daemon_stale_active_tasks" in (logs / "lifecycle_mode_b.log").read_text()
    assert server._http_json("GET", DAEMON_URL + "/tasks")[0] == 200
    assert server._http_json("POST", DAEMON_URL + "/api/approve", {"decision": "reject"},
                             _use_approval_token=True)[0] == 200
    assert stub.posts == ["old-daemon-token"]
    code, body = server._http_json("POST", DAEMON_URL + "/cli-tasks", {"prompt": "test"})
    assert code == 503 and "code fingerprint mismatch" in body["error"]
    assert ("POST", "/cli-tasks") not in stub.calls
    assert ("POST", "/shutdown") not in stub.calls
    spawn.assert_not_called()

    stub.health["active_tasks"] = 0
    assert server._http_json("POST", DAEMON_URL + "/cli-tasks", {"prompt": "test"})[0] == 201
    spawn.assert_called_once()


def test_approval_reads_fresh_token_after_deferred_restart(local_daemon, monkeypatch):
    stub, spawn, logs = local_daemon
    stub.health.update(version="old", active_tasks=1)
    assert server._ensure_local_daemon(DAEMON_URL, logs)[0] is False
    stub.health["active_tasks"] = 0
    monkeypatch.setattr(server, "_AUTO_START_CONFIG", (DAEMON_URL, logs))
    code, _ = server._http_json("POST", DAEMON_URL + "/api/approve", {"decision": "reject"},
                                _use_approval_token=True)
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
