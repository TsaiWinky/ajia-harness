"""Read-only checks for a proposed dispatch, using the same policy and Git as a real job."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from unittest.mock import Mock
from urllib.parse import urlsplit

import anyio
import pytest

from ajia_harness import cli_spec, ctl, daemon, preflight, server
from ajia_harness.paths import BASE_DIR
from ajia_harness.task_engine import TaskEngine
from test_approval_api import in_memory_requests


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CLI_ROLES_FILE", str(tmp_path / "agents.json"))
    for name in ("CODEX_BIN", "CLAUDE_BIN"):
        monkeypatch.setenv(name, sys.executable)
    configure(tmp_path)
    return TaskEngine("test", tmp_path / "state.json")


def configure(tmp_path, *, policy=None, **overrides):
    data = json.loads((BASE_DIR / "agents.example.json").read_text(encoding="utf-8"))
    data["review_policy"].update(policy or {})
    data.update(overrides)
    (tmp_path / "agents.json").write_text(json.dumps(data), encoding="utf-8")


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True,
    ).stdout


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo with spaces"
    root.mkdir()
    git(root, "init")
    git(root, "-c", "user.name=Tester", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "Start")
    return root


def check(engine, repo, role="coder", **options):
    return preflight.dispatch_preflight({"repo_root": str(repo), "role": role, **options}, engine)


def issues(report):
    return [item["code"] for item in report["issues"]]


def test_write_preview_distinguishes_manual_merge_from_blocking(tmp_path, repo, engine, monkeypatch):
    auth = Mock(side_effect=AssertionError("unexpected login probe"))
    monkeypatch.setattr(preflight, "_auth_status", auth)
    report = check(engine, repo)
    assert report["can_dispatch"] and report["status"] == "warning"
    assert report["merge"] == "manual" and report["git"] == "ready"
    assert report["worker"] == report["reviewer"] == {"agent": "codex", "auth": "not_checked", "available": True}
    assert report["verify_command_count"] == 0 and issues(report) == ["verification_missing"]
    assert issues(check(engine, repo, review_policy={"auto_merge": False})) == ["manual_merge"]
    assert check(engine, repo, review_policy={"require_tests_passed": False})["merge"] == "eligible"
    assert engine.list_tasks() == [] and not (tmp_path / "state.json").exists()
    assert not (tmp_path / "runtime").exists()
    assert git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_trusted_commands_counted_without_execution_or_leaking_config(tmp_path, repo, engine):
    marker = tmp_path / "should-not-exist"
    command = [sys.executable, "-c", f"open({str(marker)!r},'w').close()"]
    configure(tmp_path, policy={"repo_verify_commands": {str(repo): [command]}},
              prechecks=[{"name": "check", "match": ["*.py"], "command": command}])
    report = check(engine, repo, verify_commands=[command])
    assert report["status"] == "ready" and report["merge"] == "eligible"
    assert report["verify_command_count"] == report["precheck_count"] == 1
    assert not marker.exists() and marker.name not in json.dumps(report)
    unauthorized = check(engine, repo, verify_commands=["untrusted secret"])
    assert issues(unauthorized) == ["verify_unauthorized"] and not unauthorized["can_dispatch"]
    assert "secret" not in json.dumps(unauthorized)
    configure(tmp_path, prechecks="bad")
    assert issues(check(engine, repo)) == ["invalid_policy"]


def test_git_required_only_for_write_tasks(tmp_path, engine):
    assert check(engine, tmp_path, "researcher")["merge"] == "not_applicable"
    assert check(engine, tmp_path, "reviewer")["status"] == "ready"
    assert "invalid_root" in issues(check(engine, tmp_path / "missing", "reviewer"))
    assert "not_git_worktree" in issues(check(engine, tmp_path))
    git(tmp_path, "init")
    assert "no_commit" in issues(check(engine, tmp_path))
    assert "sandbox_unsupported" in issues(check(engine, tmp_path, "reviewer", sandbox="workspace-write"))
    assert "sandbox_unsupported" in issues(check(engine, tmp_path, "claude_coder", sandbox="read-only"))
    assert issues(check(engine, tmp_path, "nonexistent")) == ["role_unavailable"]


def test_missing_git_and_unusable_worktree_directory(engine, repo, tmp_path, monkeypatch):
    bad_root = tmp_path / "not a directory"
    bad_root.touch()
    request = {"role": "coder", "repo_root": str(repo)}
    result = preflight.dispatch_preflight(request, engine, worktree_root=bad_root / "new")
    assert "worktree_not_writable" in issues(result)
    monkeypatch.setattr(preflight.WorktreeManager, "_git", Mock(side_effect=FileNotFoundError))
    assert "git_missing" in issues(check(engine, repo))
    assert check(engine, repo, "reviewer")["can_dispatch"]


def test_disabled_and_missing_reviewer_only_affects_automatic_review(engine, repo, tmp_path, monkeypatch):
    missing = str(tmp_path / "missing")
    monkeypatch.setenv("CODEX_BIN", missing)
    report = check(engine, repo, "claude_coder")
    assert not report["can_dispatch"] and report["merge"] == "blocked"
    assert report["worker"]["available"] and not report["reviewer"]["available"]
    assert report["issues"][0]["component"] == "reviewer"
    assert "CODEX_BIN" in report["issues"][0]["hint"]
    assert issues(check(engine, repo)).count("cli_missing") == 1
    configure(tmp_path, agents={"codex": {"enabled": False}})
    assert "reviewer_unavailable" in issues(check(engine, repo, "claude_coder"))
    manual = check(engine, repo, "claude_coder", auto_review=False)
    assert manual["can_dispatch"] and issues(manual) == ["manual_review"] and "reviewer" not in manual
    assert issues(check(engine, repo, "reviewer")) == ["role_unavailable"]
    monkeypatch.setenv("CLAUDE_BIN", missing)
    assert "cli_missing" in issues(check(engine, repo, "claude_coder", auto_review=False))
    assert cli_spec.build_cli_command("claude", "edit", ".", "workspace-write")[0] == missing


def test_authentication_is_opt_in_deduplicated_and_does_not_capture_output(engine, repo, monkeypatch):
    proc = Mock()
    proc.wait.side_effect = [0, 1, 2]
    start = Mock(return_value=proc)
    monkeypatch.setattr(preflight, "start_isolated_process", start)
    assert check(engine, repo)["worker"]["auth"] == "not_checked"
    start.assert_not_called()
    assert check(engine, repo, check_auth=True)["reviewer"]["auth"] == "signed_in"
    start.assert_called_once_with(
        [sys.executable, "login", "status"], cwd=BASE_DIR, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=preflight.cli_environment(sys.executable),
    )
    report = check(engine, repo, "claude_coder", check_auth=True)
    assert not report["can_dispatch"] and report["worker"]["auth"] == "signed_out"
    assert "signed_out" in issues(report) and "auth_unknown" in issues(report)
    assert start.call_args_list[1].args[0] == [sys.executable, "auth", "status"]


def test_auth_timeout_stops_process_and_reports_uncertainty(engine, repo, monkeypatch):
    proc = Mock()
    proc.wait.side_effect = [subprocess.TimeoutExpired("login", 3), 0]
    kill = Mock()
    monkeypatch.setattr(preflight, "start_isolated_process", Mock(return_value=proc))
    monkeypatch.setattr(preflight, "terminate_process_group", kill)
    report = check(engine, repo, "reviewer", check_auth=True)
    assert report["can_dispatch"] and report["status"] == "warning"
    assert issues(report) == ["auth_unknown"]
    kill.assert_called_once_with(proc)


@pytest.mark.parametrize("options", [
    {"check_auth": "yes"}, {"depends_on": "task"}, {"depends_on": [""]}, {"timeout_sec": -1},
    {"review_policy": {"hooks": {}}}, {"label": "bad\nlabel"},
])
def test_invalid_arguments_do_not_start_anything(engine, repo, options):
    report = check(engine, repo, **options)
    assert report["status"] == "blocked" and issues(report) == ["invalid_request"]
    assert engine.list_tasks() == []


def test_dependency_checks_match_scheduler_and_pruned_history(engine, tmp_path):
    def preview(dep):
        return check(engine, tmp_path, "researcher", depends_on=[dep, dep])

    assert issues(preview("unknown")) == ["dependency_missing"]
    tid = engine.start_cli_task(prompt="investigate", repo_root=str(tmp_path))["task_id"]
    assert preview(tid)["status"] == "waiting" and preview(tid)["can_dispatch"]
    assert issues(preview(tid)) == ["dependency_waiting"]
    assert engine.complete_cli_task(tid)[0]
    # A downstream task keeps the delivered upstream status after history cleanup.
    next_id = engine.start_cli_task(prompt="follow-up", repo_root=str(tmp_path), depends_on=[tid])["task_id"]
    engine.prune_terminal_tasks()
    assert engine.get_task(tid) is None and preview(tid)["status"] == "ready"
    assert engine.cancel_task(next_id)[0]
    assert issues(preview(next_id)) == ["dependency_failed"]


def test_daemon_and_controller_no_dispatch_or_sensitive_output(tmp_path, repo, engine, monkeypatch, capsys):
    dispatcher = Mock(worktree_root=tmp_path / "custom")
    state = daemon.DaemonState(engine, dispatcher, Mock(), "127.0.0.1", 18923)
    request = in_memory_requests(state)
    assert request("POST", "/roles/preflight", b"[]")[0] == 400

    def http(method, url, payload, *, timeout):
        assert method == "POST" and url.endswith("/roles/preflight") and timeout > 6
        assert "prompt" not in payload and payload["repo_root"] == str(repo)
        code, headers, raw = request(method, "/roles/preflight", json.dumps(payload).encode(), headers={})
        assert code == 200 and "no-store" in headers["Cache-Control"]
        assert b"prompt_prefix" not in raw and b"/path/to/your/repo" not in raw
        return code, json.loads(raw)

    monkeypatch.setattr(ctl, "http_req", http)
    monkeypatch.setattr(sys, "argv", ["ctl.py", "preflight", "--role", "coder", "--repo-root", str(repo)])
    assert ctl.main() == 0
    assert json.loads(capsys.readouterr().out)["merge"] == "manual"
    dispatcher.worktree_root.touch()
    assert ctl.main() == 1
    assert "worktree_not_writable" in issues(json.loads(capsys.readouterr().out))
    assert engine.list_tasks() == []
    dispatcher.poll_and_dispatch.assert_not_called()


def test_dirty_checkout_can_dispatch_but_cannot_merge_without_cleanup(engine, repo, tmp_path):
    configure(tmp_path, policy={"repo_verify_commands": {str(repo): ["pytest -q"]}})
    tracked = repo / "example.txt"
    tracked.write_text("base\n")
    git(repo, "add", "example.txt")
    git(repo, "-c", "user.name=Tester", "-c", "user.email=test@example.org", "commit", "-m", "tracked")
    (repo / "untracked").touch()
    assert check(engine, repo)["merge"] == "eligible"
    tracked.write_text("edited\n")
    (repo / ".gitattributes").write_text("*.txt filter=probe\n")
    git(repo, "config", "filter.probe.clean", "touch filter-ran && cat")
    git(repo, "config", "core.fsmonitor", "touch monitor-ran")
    index = repo / ".git" / "index"
    before = index.stat().st_mtime_ns
    report = check(engine, repo)
    assert report["can_dispatch"] and report["target"] == "dirty"
    assert report["merge"] == "blocked" and issues(report) == ["target_dirty"]
    assert not (repo / "filter-ran").exists() and not (repo / "monitor-ran").exists()
    assert tracked.read_text() == "edited\n" and index.stat().st_mtime_ns == before


def test_unknown_target_does_not_promise_automatic_merge(engine, repo, monkeypatch):
    original = preflight.WorktreeManager._git

    def timeout(root, *args, **kwargs):
        if "status" in args:
            raise subprocess.TimeoutExpired("git", 2)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(preflight.WorktreeManager, "_git", staticmethod(timeout))
    report = check(engine, repo, review_policy={"require_tests_passed": False})
    assert report["can_dispatch"] and report["merge"] == "unknown"
    assert issues(report) == ["target_unknown"]


def test_mcp_modes_share_effective_policy_and_reject_missing_reports(engine, repo, tmp_path, monkeypatch):
    dispatcher = Mock(worktree_root=tmp_path / "worktrees")
    state = daemon.DaemonState(engine, dispatcher, Mock(), "127.0.0.1", 18923)
    request = in_memory_requests(state)

    def http(method, url, payload):
        assert method == "POST" and urlsplit(url).path == "/roles/preflight"
        code, _, raw = request(method, "/roles/preflight", json.dumps(payload).encode())
        return code, json.loads(raw)

    async def run_sync(function, *args):
        return function(*args)

    monkeypatch.setattr(server, "_http_json", http)
    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
    args = {"role": "claude_coder", "repo_root": str(repo), "review_policy": {"auto_merge": False}}
    results = []
    for local in (True, False):
        call = server._ToolCall(
            name="list_cli_roles", args=args, ctx=None, progress_token=None, engine=engine if local else None,
            dispatcher=dispatcher if local else None, daemon_url="http://memory",
        )
        result = anyio.run(server.list_cli_roles, call)
        assert not result.is_error
        results.append(json.loads(result.content[0].text)["preflight"])
        assert call.model_result({"roles": {}, "review_policy": {}}).is_error
    assert results[0] == results[1]
    assert results[0]["worker"]["agent"] == "claude" and results[0]["reviewer"]["agent"] == "codex"
    assert issues(results[0]) == ["manual_merge"]
    assert engine.list_tasks() == []


def test_check_does_not_log_proposed_commands_or_paths(tmp_path):
    logger = server.HarnessWireLogger("test", tmp_path)
    args = {"repo_root": "/secret", "review_policy": {"verify_commands": ["secret"]}}
    params = {"name": "list_cli_roles", "arguments": args}
    packet = logger._sanitize_payload("client->server", {"method": "tools/call", "params": params})
    logger.log_lifecycle("tool_call_dispatch", tool="list_cli_roles", args=args)
    assert "secret" not in json.dumps(packet) and "secret" not in logger.lifecycle_path.read_text()
    assert params["arguments"]["repo_root"] == "/secret"


@pytest.mark.skipif(os.name == "nt", reason="Unix GUI npm launchers")
@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_gui_fallback_and_dispatch_use_the_same_cli(agent, tmp_path, monkeypatch):
    monkeypatch.delenv(agent.upper() + "_BIN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    # Make the simulated home independent of any system-wide /usr/local/bin installation.
    bin_dir = tmp_path / ".local/bin"
    bin_dir.mkdir(parents=True)
    program = bin_dir / agent
    program.write_text("#!/usr/bin/env node\n")
    program.chmod(0o755)
    node = bin_dir / "node"
    node.write_text('#!/bin/sh\n[ "$3" = status ] || exit 2\n')
    node.chmod(0o755)
    assert cli_spec.build_cli_command(agent, "edit", ".", "workspace-write")[0] == str(program)
    assert preflight._auth_status(agent, str(program)) == "signed_in"
    assert os.environ["PATH"] == str(tmp_path / "empty")
    override = tmp_path / "other"
    monkeypatch.setenv(agent.upper() + "_BIN", str(override))
    assert preflight.resolve_cli_bin(agent) == str(override)


@pytest.mark.skipif(os.name == "nt", reason="Unix nvm installs")
def test_nvm_fallback_prefers_latest_installed_version(tmp_path, monkeypatch):
    monkeypatch.delenv("CODEX_BIN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    versions = tmp_path / ".nvm/versions/node"
    for version in ("v9.0.0", "v22.3.0", "v22.10.0"):
        path = versions / version / "bin" / "codex"
        path.parent.mkdir(parents=True)
        path.touch(mode=0o755)
    real_which = preflight.shutil.which

    def local_only(name, *, path=None):
        if path:
            return real_which(name, path=os.pathsep.join(p for p in path.split(os.pathsep) if p.startswith(str(tmp_path))))
        return None

    monkeypatch.setattr(preflight.shutil, "which", local_only)
    assert preflight.resolve_cli_bin("codex") == str(versions / "v22.10.0/bin/codex")
