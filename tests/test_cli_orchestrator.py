"""End-to-end tests for lightweight CLI orchestration, git worktree isolation, and diff-gate approvals."""

from __future__ import annotations

import html
import http.client
import json
import os
import shlex
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, call

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

BASE_DIR = Path(__file__).resolve().parent.parent
VENV_PYTHON = str(BASE_DIR / ".venv" / "bin" / "python") if (BASE_DIR / ".venv" / "bin" / "python").exists() else sys.executable
SERVER_SCRIPT = str(BASE_DIR / "server.py")
DAEMON_SCRIPT = str(BASE_DIR / "daemon.py")

sys.path.insert(0, str(BASE_DIR))
from ajia_harness.cli_orchestrator import (  # noqa: E402
    CliTaskDispatcher, WorktreeManager, build_effective_prompt, load_roles, resolve_cli_spec,
)
from ajia_harness.cli_spec import build_cli_command  # noqa: E402
from ajia_harness.daemon import DaemonLogger, DaemonState, make_handler  # noqa: E402
from ajia_harness.task_engine import TaskEngine, TaskStatus  # noqa: E402


@pytest.mark.parametrize("contents", [
    "[]", "null", "true", "42", '"text"', "{invalid",
    '{"roles": []}', '{"roles": null}',
])
def test_load_roles_malformed_file(tmp_path: Path, contents: str) -> None:
    roles_file = tmp_path / "agents.json"
    roles_file.write_text(contents, encoding="utf-8")
    assert load_roles(roles_file) == {}
    ok, error = resolve_cli_spec(prompt="review", repo_root=str(tmp_path), role="reviewer", roles_file=roles_file)
    assert not ok
    assert error == "Unknown role: reviewer (available: [])"


@pytest.mark.parametrize("preset", [None, [], [["agent", "codex"]], "codex", 42, False])
def test_resolve_cli_spec_invalid_role_preset(tmp_path: Path, preset: object) -> None:
    roles_file = tmp_path / "agents.json"
    roles_file.write_text(json.dumps({"roles": {"broken": preset}}), encoding="utf-8")
    assert resolve_cli_spec(prompt="review", repo_root=str(tmp_path), role="broken", roles_file=roles_file) == (
        False, "Invalid role preset for 'broken'",
    )


@pytest.mark.parametrize("raw_timeout", [None, True, False, 0, -1, "0", "-2", "nope", "1.5", {}, []])
def test_resolve_cli_spec_invalid_preset_timeout(tmp_path: Path, raw_timeout: object) -> None:
    roles_file = tmp_path / "agents.json"
    roles_file.write_text(json.dumps({"roles": {"broken": {"timeout_sec": raw_timeout}}}), encoding="utf-8")
    assert resolve_cli_spec(prompt="review", repo_root=str(tmp_path), role="broken", roles_file=roles_file) == (
        False, f"Invalid timeout_sec: {raw_timeout!r}",
    )


@pytest.mark.parametrize("raw_timeout", [True, False, 0, -1, "0", "-2", "nope", "1.5", {}, [], float("inf"), float("nan")])
def test_resolve_cli_spec_invalid_timeout_override(tmp_path: Path, raw_timeout: object) -> None:
    assert resolve_cli_spec(
        prompt="review", repo_root=str(tmp_path), timeout_sec=raw_timeout, roles_file=tmp_path / "missing.json",
    ) == (False, f"Invalid timeout_sec: {raw_timeout!r}")


@pytest.mark.parametrize("preset_timeout,override,expected", [(30, None, 30), ("45", None, 45), (30, "60", 60), (None, 90, 90)])
def test_resolve_cli_spec_valid_preset_and_overrides(
    tmp_path: Path, preset_timeout: object, override: object, expected: int,
) -> None:
    roles_file = tmp_path / "agents.json"
    roles_file.write_text(json.dumps({"roles": {"reviewer": {
        "agent": "claude", "sandbox": "workspace-write", "model": "preset-model", "effort": "high",
        "prompt_prefix": "Review carefully", "timeout_sec": preset_timeout,
    }}}), encoding="utf-8")
    assert resolve_cli_spec(
        prompt="review", repo_root=str(tmp_path), role="reviewer", agent="codex", sandbox="read-only",
        model="override-model", effort="medium", timeout_sec=override, roles_file=roles_file,
    ) == (True, {
        "role": "reviewer", "agent": "codex", "sandbox": "read-only", "model": "override-model",
        "effort": "medium", "prompt": "Review carefully\n\nreview", "repo_root": str(tmp_path.resolve()),
        "timeout_sec": expected,
    })


def test_resolve_cli_spec_missing_roles_uses_defaults(tmp_path: Path) -> None:
    roles_file = tmp_path / "missing.json"
    assert load_roles(roles_file) == {}
    ok, spec = resolve_cli_spec(prompt="review", repo_root=str(tmp_path), roles_file=roles_file)
    assert ok and isinstance(spec, dict)
    assert spec["timeout_sec"] == 120
    assert spec["agent"] == "codex"
    assert spec["sandbox"] == "read-only"


def test_upgrade_persistent_roles_keeps_customizations_and_read_only_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CLI_ROLES_FILE", raising=False)
    path = tmp_path / "agents.json"
    custom = {"reviewer": {"model": "local-model", "prompt_prefix": "Inspect the change."},
              "local-coder": {"agent": "codex", "sandbox": "workspace-write"}}
    saved = json.dumps({"roles": custom, "repo_prechecks": {}})
    path.write_text(saved)
    roles = load_roles()
    assert set(roles) == {"researcher", "reviewer", "local-coder"}
    assert roles["local-coder"] == custom["local-coder"]
    assert roles["reviewer"]["model"] == "local-model" and roles["reviewer"]["prompt_prefix"] == "Inspect the change."
    assert "effort" not in roles["reviewer"]
    for name in ("researcher", "reviewer"):
        assert roles[name]["allow_sandbox_override"] is False
        ok, spec = resolve_cli_spec("inspect", str(tmp_path), role=name)
        assert ok and spec["sandbox"] == "read-only"
        ok, error = resolve_cli_spec("inspect", str(tmp_path), role=name, sandbox="workspace-write")
        assert not ok and "read-only" in error
    assert path.read_text() == saved
    path.write_text("{}")
    assert set(load_roles()) == set(load_roles(BASE_DIR / "agents.json"))
    path.write_text('{"roles": {}}')
    assert set(load_roles()) == {"researcher", "reviewer"}


def test_claude_read_only_is_rejected_before_dispatch(tmp_path: Path) -> None:
    roles = tmp_path / "agents.json"
    roles.write_text(json.dumps({"roles": {"reviewer": {"agent": "claude", "sandbox": "read-only"}}}))
    for options in ({"agent": "claude"}, {"role": "reviewer"}, {"agent": "claude", "sandbox": "read-only"}):
        ok, error = resolve_cli_spec("review", str(tmp_path), roles_file=roles, **options)
        assert not ok and "read-only" in error
    ok, spec = resolve_cli_spec("edit", str(tmp_path), agent="claude", sandbox="workspace-write", roles_file=roles)
    assert ok and spec["sandbox"] == "workspace-write"
    with pytest.raises(ValueError, match="read-only"):
        build_cli_command("claude", "persisted task", str(tmp_path), "read-only")


def test_effective_prompt_includes_squash_subject_for_write_tasks() -> None:
    spec = {"prompt": "修改程序", "sandbox": "workspace-write"}
    prompt = build_effective_prompt(spec, {"label": "  修正输入校验  "})
    assert "单笔 squash 提交" in prompt
    assert "提交主题为「修正输入校验」" in prompt
    assert "CHANGELOG.md" in prompt
    assert build_effective_prompt(spec, {"label": "   "}) == spec["prompt"]
    assert build_effective_prompt(spec | {"sandbox": "read-only"}, {"label": "审查变更"}) == spec["prompt"]


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "app.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "init"], check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test User"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "add", "app.txt"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, stdout=subprocess.DEVNULL)


def _write_fake_codex(bin_path: Path) -> None:
    script = """#!/usr/bin/env python3
import json
import sys
from pathlib import Path

args = sys.argv[1:]
cwd = "."
sandbox = "read-only"
if "-C" in args:
    cwd = args[args.index("-C") + 1]
if "-s" in args:
    sandbox = args[args.index("-s") + 1]
prompt = args[-1]

print(json.dumps({"type": "thread.started", "thread_id": "thr_fake_001"}), flush=True)
if sandbox == "workspace-write":
    target = Path(cwd) / "app.txt"
    existing = target.read_text(encoding="utf-8")
    if "[STEERING / REWORK CONTEXT]" in prompt:
        assert "resume" in args and "thr_fake_001" in args
        target.write_text(existing + "reworked-line\\n", encoding="utf-8")
    else:
        target.write_text(existing + "first-edit\\n", encoding="utf-8")
        (Path(cwd) / "created.txt").write_text("new-file\\n", encoding="utf-8")
    print(json.dumps({"type": "item.completed", "item": {"text": "applied edits in worktree"}}), flush=True)
else:
    print(json.dumps({"type": "item.completed", "item": {"text": "read-only review ok"}}), flush=True)
"""
    bin_path.write_text(script, encoding="utf-8")
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IEXEC)


def _wait_for_status(engine: TaskEngine, task_id: str, targets: set[str], timeout_sec: float = 10.0) -> dict:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        engine.tick()
        snap = engine.get_task(task_id)
        if snap and snap["status"] in targets:
            return snap
        time.sleep(0.05)
    raise AssertionError(f"Task {task_id} did not reach {targets}; last={engine.get_task(task_id)}")


def test_readonly_and_worktree_diff_rework_merge_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    fake_codex = tmp_path / "fake_codex.py"
    _write_fake_codex(fake_codex)
    monkeypatch.setenv("CODEX_BIN", str(fake_codex))

    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine=engine, worktree_root=tmp_path / "worktrees")
    try:
        # 1. Read-only task completes directly with zero approval gate
        ro_task = engine.start_cli_task(
            prompt="review code",
            repo_root=str(repo),
            label="review",
            agent="codex",
            sandbox="read-only",
        )
        dispatcher.poll_and_dispatch()
        ro_done = _wait_for_status(engine, ro_task["task_id"], {TaskStatus.COMPLETED.value})
        assert ro_done["thread_id"] == "thr_fake_001"
        assert ro_done["final_message"] == "read-only review ok"
        assert ro_done["approval"] is None
        entry, = ro_done["rounds"]
        assert entry["outcome"] == "completed"
        assert entry["coder_summary"] == "read-only review ok"
        assert entry["changed_files"] == [] and entry["diff_stat"] == ""
        assert entry["host_verification"] is None and entry["ai_review"] is None

        # 2. workspace-write task runs in isolated worktree -> waits for approval with diff
        ww_task = engine.start_cli_task(
            prompt="edit app",
            repo_root=str(repo),
            label="coder",
            agent="codex",
            sandbox="workspace-write",
        )
        dispatcher.poll_and_dispatch()
        waiting = _wait_for_status(engine, ww_task["task_id"], {TaskStatus.WAITING_FOR_APPROVAL.value})

        # Main repo must still be completely untouched
        assert (repo / "app.txt").read_text(encoding="utf-8") == "base\n"
        assert not (repo / "created.txt").exists()

        apr = waiting["approval"]
        assert apr is not None
        assert "app.txt" in apr["changed_files"]
        assert "created.txt" in apr["changed_files"]
        assert "first-edit" in apr["diff_preview"]
        assert "new-file" in apr["diff_preview"]

        # Untrusted approval must be blocked
        ok, err = dispatcher.resolve_approval(
            ww_task["task_id"], apr["approval_id"], "approve", "model", trusted=False
        )
        assert not ok
        assert "Untrusted" in str(err)

        # 3. Rework with steering note keeps worktree and re-runs
        ok, rew = dispatcher.resolve_approval(
            ww_task["task_id"],
            apr["approval_id"],
            "rework",
            "ctl_cli_trusted_operator",
            trusted=True,
            steer_note="add reworked-line",
        )
        assert ok
        assert rew["status"] == TaskStatus.QUEUED.value
        assert rew["rework_count"] == 1
        dispatcher.poll_and_dispatch()

        waiting2 = _wait_for_status(engine, ww_task["task_id"], {TaskStatus.WAITING_FOR_APPROVAL.value})
        apr2 = waiting2["approval"]
        assert "reworked-line" in apr2["diff_preview"]

        # 4. Trusted approve merges worktree into main repo and cleans up worktree
        ok, merged = dispatcher.resolve_approval(
            ww_task["task_id"], apr2["approval_id"], "approve", "localhost_web_ui", trusted=True
        )
        assert ok
        assert merged["status"] == TaskStatus.COMPLETED.value
        assert (repo / "app.txt").read_text(encoding="utf-8") == "base\nfirst-edit\nreworked-line\n"
        assert (repo / "created.txt").read_text(encoding="utf-8") == "new-file\n"
        assert not (tmp_path / "worktrees" / ww_task["task_id"]).exists()
    finally:
        dispatcher.shutdown()


def test_worktree_reject_and_dependency_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    fake_codex = tmp_path / "fake_codex.py"
    _write_fake_codex(fake_codex)
    monkeypatch.setenv("CODEX_BIN", str(fake_codex))

    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine=engine, worktree_root=tmp_path / "worktrees")
    try:
        t1 = engine.start_cli_task(
            prompt="edit app",
            repo_root=str(repo),
            label="step1",
            agent="codex",
            sandbox="workspace-write",
        )
        t2 = engine.start_cli_task(
            prompt="follow-up review",
            repo_root=str(repo),
            label="step2",
            agent="codex",
            sandbox="read-only",
            depends_on=[t1["task_id"]],
        )
        dispatcher.poll_and_dispatch()
        w1 = _wait_for_status(engine, t1["task_id"], {TaskStatus.WAITING_FOR_APPROVAL.value})
        # t2 must still be queued while t1 awaits approval
        assert engine.get_task(t2["task_id"])["status"] == TaskStatus.QUEUED.value

        # Reject t1 -> worktree cleaned up, main repo clean, t2 fails due to dependency_cancelled
        ok, rej = dispatcher.resolve_approval(
            t1["task_id"], w1["approval"]["approval_id"], "reject", "ctl_cli_trusted_operator", trusted=True
        )
        assert ok and rej["status"] == TaskStatus.CANCELLED.value
        assert (repo / "app.txt").read_text(encoding="utf-8") == "base\n"
        assert not (tmp_path / "worktrees" / t1["task_id"]).exists()

        t2_failed = _wait_for_status(engine, t2["task_id"], {TaskStatus.FAILED.value})
        assert "dependency_cancelled" in str(t2_failed["error"])
    finally:
        dispatcher.shutdown()


def test_role_resolution_and_mode_b_cli_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    fake_codex = tmp_path / "fake_codex.py"
    _write_fake_codex(fake_codex)
    monkeypatch.setenv("CODEX_BIN", str(fake_codex))

    ok, spec = resolve_cli_spec(prompt="fix bug", repo_root=str(repo), role="coder")
    assert ok and isinstance(spec, dict)
    assert spec["sandbox"] == "workspace-write"
    assert spec["agent"] == "codex"

    port = 18769
    url = f"http://127.0.0.1:{port}"
    state_file = tmp_path / "daemon_state.json"
    pid_file = tmp_path / "daemon.pid"
    dlog_dir = tmp_path / "daemon_logs"
    mlog_dir = tmp_path / "mcp_b_logs"

    env = dict(os.environ)
    env["CODEX_BIN"] = str(fake_codex)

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
        else:
            pytest.fail(f"Daemon did not become healthy at {url} (exit code: {proc.poll()})")

        holder: dict[str, str] = {}

        async def _mcp_start() -> None:
            params = StdioServerParameters(
                command=VENV_PYTHON,
                args=[SERVER_SCRIPT, "--mode", "b", "--daemon-url", url, "--log-dir", str(mlog_dir)],
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    roles_res = await session.call_tool("list_cli_roles", {})
                    roles_data = json.loads(roles_res.content[0].text)
                    assert "coder" in roles_data["roles"]
                    assert "reviewer" in roles_data["roles"]

                    start_res = await session.call_tool(
                        "start_cli_task",
                        {"prompt": "implement fix", "role": "coder", "repo_root": str(repo)},
                    )
                    task = json.loads(start_res.content[0].text)["task"]
                    holder["task_id"] = task["task_id"]

        anyio.run(_mcp_start)
        tid = holder["task_id"]

        # Wait until waiting_for_approval
        approval_id = None
        for _ in range(40):
            with urllib.request.urlopen(f"{url}/tasks/{tid}", timeout=1.0) as r:
                t = json.loads(r.read().decode("utf-8"))["task"]
                if t["status"] == "waiting_for_approval":
                    approval_id = t["approval"]["approval_id"]
                    break
            time.sleep(0.2)
        assert approval_id is not None

        # Verify unified web approval page embeds compact brief and lazy diff endpoint returns diff content
        with urllib.request.urlopen(f"{url}/approve?task_id={tid}&approval_id={approval_id}", timeout=2.0) as r:
            html_body = r.read().decode("utf-8")
            assert '<meta name="ajia-harness-runtime" content="web" />' in html_body
            assert '<script id="ajia-web-bootstrap" type="application/json">' in html_body
            boot = json.loads(
                html_body.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split("</script>", 1)[0]
            )
            assert boot["view"] == "brief"
            assert boot["task"]["task_id"] == tid
            assert boot["approval"]["approval_id"] == approval_id
            assert boot["has_diff"] is True
        with urllib.request.urlopen(f"{url}/tasks/{tid}/inspect?mode=diff&parsed=1", timeout=2.0) as r:
            diff_body = json.loads(r.read().decode("utf-8"))
            assert "first-edit" in diff_body["diff"]

        # Approve via web form with daemon's approval.token -> lands changes into repo
        token = (tmp_path / "approval.token").read_text(encoding="utf-8").strip()
        form = urllib.parse.urlencode(
            {"task_id": tid, "approval_id": approval_id, "decision": "approve"}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{url}/approve-form", data=form, headers={"X-Approval-Token": token}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=2.0) as r:
            assert r.status == 200

        with urllib.request.urlopen(f"{url}/tasks/{tid}", timeout=1.0) as r:
            final_t = json.loads(r.read().decode("utf-8"))["task"]
            assert final_t["status"] == "completed"

        assert (repo / "app.txt").read_text(encoding="utf-8") == "base\nfirst-edit\n"
        assert (repo / "created.txt").read_text(encoding="utf-8") == "new-file\n"
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_agent_commits_in_worktree_are_captured_and_merged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    fake_codex = tmp_path / "fake_commit_codex.py"
    fake_codex.write_text(
        """#!/usr/bin/env python3
import json
import subprocess
import sys
from pathlib import Path

args = sys.argv[1:]
cwd = args[args.index("-C") + 1]
prompt = args[-1]
fname = "committed_mixed.txt" if "mixed" in prompt else "committed.txt"
files = [fname, "second_commit.txt"] if "mixed" in prompt else [fname]
for name in files:
    (Path(cwd) / name).write_text("from-agent-commit\\n", encoding="utf-8")
    subprocess.run(["git", "-C", cwd, "add", name], check=True)
    subprocess.run(
        ["git", "-C", cwd, "-c", "user.name=Agent", "-c", "user.email=agent@local", "commit", "-m", name],
        check=True,
        stdout=subprocess.DEVNULL,
    )
if "mixed" in prompt:
    (Path(cwd) / "app.txt").write_text("base\\nmixed-uncommitted\\n", encoding="utf-8")
print(json.dumps({"type": "item.completed", "item": {"text": "committed inside worktree"}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("CODEX_BIN", str(fake_codex))

    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine=engine, worktree_root=tmp_path / "worktrees")
    try:
        # Pure-committed case (worktree clean, 1 commit ahead of base_commit)
        t_clean = engine.start_cli_task(
            prompt="commit only",
            repo_root=str(repo),
            label="pure-commit",
            agent="codex",
            sandbox="workspace-write",
        )
        dispatcher.poll_and_dispatch()
        w_clean = _wait_for_status(engine, t_clean["task_id"], {TaskStatus.WAITING_FOR_APPROVAL.value})
        apr = w_clean["approval"]
        assert "committed.txt" in apr["changed_files"]
        assert "from-agent-commit" in apr["diff_preview"]
        ok, res = dispatcher.resolve_approval(
            t_clean["task_id"], apr["approval_id"], "approve", "ctl_cli_trusted_operator", trusted=True
        )
        assert ok and res["status"] == TaskStatus.COMPLETED.value
        assert (repo / "committed.txt").read_text(encoding="utf-8") == "from-agent-commit\n"

        # Multiple agent commits and uncommitted edits squash into a single commit.
        t_mixed = engine.start_cli_task(
            prompt="mixed commit and dirty",
            repo_root=str(repo),
            label="mixed-commit",
            agent="codex",
            sandbox="workspace-write",
        )
        dispatcher.poll_and_dispatch()
        w_mixed = _wait_for_status(engine, t_mixed["task_id"], {TaskStatus.WAITING_FOR_APPROVAL.value})
        apr_m = w_mixed["approval"]
        assert set(apr_m["changed_files"]) == {"committed_mixed.txt", "second_commit.txt", "app.txt"}
        assert "Commits on branch (2)" in apr_m["diff_stat"]
        assert "mixed-uncommitted" in apr_m["diff_preview"]
        ok, res_m = dispatcher.resolve_approval(
            t_mixed["task_id"], apr_m["approval_id"], "approve", "ctl_cli_trusted_operator", trusted=True
        )
        assert ok and res_m["status"] == TaskStatus.COMPLETED.value
        parents = subprocess.check_output(
            ["git", "-C", str(repo), "rev-list", "--parents", "-1", "HEAD"], text=True
        ).split()[1:]
        assert parents == [w_mixed["base_commit"]]
        assert (repo / "committed_mixed.txt").read_text(encoding="utf-8") == "from-agent-commit\n"
        assert (repo / "second_commit.txt").read_text(encoding="utf-8") == "from-agent-commit\n"
        assert (repo / "app.txt").read_text(encoding="utf-8") == "base\nmixed-uncommitted\n"
    finally:
        dispatcher.shutdown()


def test_large_stderr_does_not_deadlock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    fake_codex = tmp_path / "fake_stderr_codex.py"
    fake_codex.write_text(
        """#!/usr/bin/env python3
import json
import sys

sys.stderr.write("E" * (1024 * 1024))
sys.stderr.flush()
print(json.dumps({"type": "item.completed", "item": {"text": "survived 1MiB stderr"}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("CODEX_BIN", str(fake_codex))

    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine=engine, worktree_root=tmp_path / "worktrees")
    try:
        t = engine.start_cli_task(
            prompt="noisy stderr",
            repo_root=str(repo),
            label="stderr-test",
            agent="codex",
            sandbox="read-only",
            timeout_sec=5,
        )
        dispatcher.poll_and_dispatch()
        done = _wait_for_status(engine, t["task_id"], {TaskStatus.COMPLETED.value}, timeout_sec=5.0)
        assert done["final_message"] == "survived 1MiB stderr"
    finally:
        dispatcher.shutdown()


def test_recover_orphaned_cli_tasks_on_restart(tmp_path: Path) -> None:
    state_file = tmp_path / "daemon_state.json"
    eng1 = TaskEngine(mode="mode_b_daemon", state_file=state_file)
    t = eng1.start_cli_task(prompt="orphan", repo_root=str(tmp_path), label="orphan")
    # Simulate an old process PID that no longer exists
    eng1.mark_cli_running(t["task_id"], pid=99999999)

    eng2 = TaskEngine(mode="mode_b_daemon", state_file=state_file)
    recovered = eng2.recover_orphaned_cli_tasks()
    assert recovered == [t["task_id"]]
    snap = eng2.get_task(t["task_id"])
    assert snap is not None
    assert snap["status"] == TaskStatus.FAILED.value
    assert snap["error"] == "daemon_restarted_orphaned_process"
    entry, = snap["rounds"]
    assert entry["outcome"] == "failed" and entry["started_at"] <= entry["finished_at"]


def test_ctl_http_req_handles_connection_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    from ajia_harness import ctl  # noqa: E402

    def _raise_reset(*_args: object, **_kwargs: object) -> object:
        raise ConnectionResetError(104, "Connection reset by peer")

    monkeypatch.setattr(urllib.request, "urlopen", _raise_reset)
    code, body = ctl.http_req("GET", "http://127.0.0.1:18923/health")
    assert code == 503
    assert "Connection reset" in body["error"]


@pytest.fixture
def daemon_state(tmp_path: Path) -> Iterator[DaemonState]:
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine=engine, worktree_root=tmp_path / "worktrees")
    state = DaemonState(engine, dispatcher, DaemonLogger(tmp_path / "logs"), "127.0.0.1", 0)
    server = ThreadingHTTPServer((state.host, 0), make_handler(state))
    state.server = server
    state.port = server.server_port
    # No ticker: tests explicitly dispatch workers and advance the engine.
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        dispatcher.shutdown()


def _daemon_request(
    state: DaemonState, method: str, path: str, payload: dict | None = None, *, form: bool = False,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    body = urllib.parse.urlencode(payload or {}) if form else json.dumps(payload or {})
    content_type = "application/x-www-form-urlencoded" if form else "application/json"
    conn = http.client.HTTPConnection(state.host, state.port, timeout=5)
    try:
        conn.request(
            method, path, body=body if method == "POST" else None,
            headers={"Content-Type": content_type, **(headers or {})},
        )
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read().decode("utf-8")
    finally:
        conn.close()


def test_dashboard_renders_errors_and_retry_controls(
    daemon_state: DaemonState, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from ajia_harness import daemon as daemon_mod

    engine = daemon_state.engine
    failed = engine.start_cli_task(prompt="fail", repo_root=".")
    reason = 'dependency_failed:<script>alert("x")</script>&details'
    engine.fail_cli_task(failed["task_id"], reason)
    cancelled = engine.start_cli_task(prompt="cancel", repo_root=".")
    engine.set_cli_waiting_approval(cancelled["task_id"], "edit", [], "", "")
    approval = engine.get_task(cancelled["task_id"])["approval"]
    engine.submit_approval(cancelled["task_id"], approval["approval_id"], "reject", "test", True)
    expired = engine.start_task()
    engine.fail_task(expired["task_id"], "approval_expired")
    engine.start_cli_task(prompt="queued", repo_root=".")

    code, _, unified_page = _daemon_request(daemon_state, "GET", "/")
    assert code == 200
    assert '<meta name="ajia-harness-runtime" content="web" />' in unified_page
    assert reason not in unified_page and "<\\/script>" in unified_page
    boot = json.loads(
        unified_page.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split("</script>", 1)[0]
    )
    assert boot["view"] == "dashboard" and boot["counts"]["total"] == 4
    by_id = {t["task_id"]: t for t in boot["tasks"]}
    assert by_id[failed["task_id"]]["error"] == reason
    assert by_id[cancelled["task_id"]]["error"] == "approval_rejected"
    assert by_id[expired["task_id"]]["error"] == "approval_expired"

    monkeypatch.setattr(daemon_mod, "WEB_DIR", tmp_path / "no-web")
    code, _, page = _daemon_request(daemon_state, "GET", "/")
    assert code == 200
    assert '<div class="error">' + html.escape(reason) + '</div>' in page
    assert '<script>' not in page
    assert '<b>cancelled</b><div class="error">approval_rejected</div>' in page
    assert '<b>failed</b><div class="error">approval_expired</div>' in page
    assert page.count('action="/retry-form"') == 2
    assert f'name="task_id" value="{failed["task_id"]}"' in page
    assert f'name="task_id" value="{cancelled["task_id"]}"' in page
    assert 'action="/prune-form"' in page
    assert "Clear Finished Tasks" in page


def test_engine_prune_preserves_active_tasks_and_persists(tmp_path: Path) -> None:
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    active, terminal = [], []
    for kind in ("mock", "cli_exec"):
        for status in TaskStatus:
            task = engine.start_task() if kind == "mock" else engine.start_cli_task(prompt="test", repo_root=".")
            tid = task["task_id"]
            if status == TaskStatus.RUNNING:
                engine.mark_cli_running(tid)
            elif status == TaskStatus.WAITING_FOR_APPROVAL:
                engine.set_cli_waiting_approval(tid, "edit", [], "", "")
            elif status == TaskStatus.COMPLETED:
                engine.complete_cli_task(tid)
            elif status == TaskStatus.FAILED:
                engine.fail_task(tid)
            elif status == TaskStatus.CANCELLED:
                engine.cancel_task(tid)
            snapshot = engine.get_task(tid)
            target = terminal if status in {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED} else active
            target.append(snapshot)

    assert engine.prune_terminal_tasks() == terminal
    assert {t["task_id"] for t in engine.list_tasks()} == {t["task_id"] for t in active}
    for task in active:
        assert engine.get_task(task["task_id"]) == task
    assert TaskEngine(mode="test", state_file=engine.state_file).list_tasks() == engine.list_tasks()
    assert engine.prune_terminal_tasks() == []


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_prune_preserves_dependency_outcomes(tmp_path: Path, status: str) -> None:
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dependency = engine.start_cli_task(prompt="dependency", repo_root=str(tmp_path))
    dep_id = dependency["task_id"]
    if status == "completed":
        engine.complete_cli_task(dep_id)
    elif status == "failed":
        engine.fail_cli_task(dep_id, "test_failure")
    else:
        engine.cancel_task(dep_id)
    child = engine.start_cli_task(prompt="child", repo_root=str(tmp_path), depends_on=[dep_id])

    assert [task["task_id"] for task in engine.prune_terminal_tasks()] == [dep_id]
    assert engine.get_task(child["task_id"]) == child
    assert engine.get_task(dep_id) is None
    reloaded = TaskEngine(mode="test", state_file=engine.state_file)
    for current in (engine, reloaded):
        current.tick()
        snapshot = current.get_task(child["task_id"])
        if status == "completed":
            assert current.list_ready_cli_tasks() == [snapshot]
            assert snapshot["status"] == "queued"
            current.complete_cli_task(child["task_id"])
        else:
            assert current.list_ready_cli_tasks() == []
            assert snapshot["status"] == "failed"
            assert snapshot["error"] == f"dependency_{status}:{dep_id}"
        current.prune_terminal_tasks()
        assert json.loads(current.state_file.read_text())["pruned_dependency_statuses"] == {}


@pytest.mark.parametrize("remaining", ["path", "branch", "neither"])
def test_prune_cleans_remaining_worktree_artifacts(tmp_path: Path, remaining: str) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine=engine, worktree_root=tmp_path / "worktrees")
    state = DaemonState(engine, dispatcher, DaemonLogger(tmp_path / "logs"), "127.0.0.1", 0)
    try:
        task = engine.start_cli_task(prompt="edit", repo_root=str(repo), sandbox="workspace-write")
        tid = task["task_id"]
        wt_path, branch, _, _ = WorktreeManager.create(repo, tid, dispatcher.worktree_root)
        if remaining in {"branch", "neither"}:
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", str(wt_path)], check=True)
        if remaining == "neither":
            subprocess.run(["git", "-C", str(repo), "branch", "-D", branch], check=True, capture_output=True)
        engine.mark_cli_running(
            tid, worktree_path=str(wt_path) if remaining != "branch" else None,
            worktree_branch=branch if remaining != "path" else None,
        )
        engine.fail_cli_task(tid, "test_failure")

        assert [t["task_id"] for t in state.prune_terminal_tasks()] == [tid]
        assert not wt_path.exists()
        branches = subprocess.run(
            ["git", "-C", str(repo), "branch", "--list", branch],
            check=True, capture_output=True, text=True,
        )
        # Without branch metadata, only the recorded worktree path can be cleaned.
        assert bool(branches.stdout.strip()) == (remaining == "path")
        assert engine.list_tasks() == []
    finally:
        dispatcher.shutdown()


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_engine_retry_preserves_original_attempt(tmp_path: Path, status: str) -> None:
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    original = engine.start_cli_task(
        prompt="edit", repo_root=str(tmp_path), label="retry me", sandbox="workspace-write",
        agent="claude", model="test-model", effort="high", timeout_sec=30, max_runtime_sec=900,
        role="coder", depends_on=["dependency"],
    )
    tid = original["task_id"]
    engine.mark_cli_running(tid, pid=12345, worktree_path="/old/worktree", worktree_branch="task/old")
    engine.record_cli_event(tid, "cli_event", "old attempt", thread_id="old-thread", final_message="old output")
    if status == "failed":
        engine.fail_cli_task(tid, "cli_exit_1")
    else:
        engine.cancel_task(tid)
    original = engine.get_task(tid)
    entry, = original["rounds"]
    assert entry["outcome"] == status and entry["coder_summary"] == "old output"

    ok, retry = engine.retry_cli_task(tid)
    assert ok and isinstance(retry, dict)
    assert retry["task_id"] != tid
    assert retry["kind"] == "cli_exec"
    assert retry["status"] == "queued"
    assert retry["rounds"] == []
    for key in ("cli_spec", "label", "depends_on", "max_runtime_sec"):
        assert retry[key] == original[key]
    for key in ("error", "approval", "pid", "thread_id", "worktree_path", "worktree_branch", "final_message"):
        assert retry[key] is None
    assert [event["event_type"] for event in retry["events"]] == ["queued"]
    assert engine.get_task(tid) == original
    reloaded = TaskEngine(mode="test", state_file=engine.state_file)
    assert reloaded.get_task(tid) == original
    assert reloaded.get_task(retry["task_id"]) == retry


@pytest.mark.parametrize("path", ["/tasks/prune", "/prune-form"])
def test_prune_keeps_active_tasks_and_cleans_worktrees(
    daemon_state: DaemonState, tmp_path: Path, path: str
) -> None:
    engine = daemon_state.engine
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    active = []
    terminal = []
    for status in TaskStatus:
        task = engine.start_cli_task(prompt=status.value, repo_root=str(repo), sandbox="workspace-write")
        tid = task["task_id"]
        if status == TaskStatus.QUEUED:
            active.append(engine.get_task(tid))
            continue
        wt_path, branch, base_branch, base_commit = WorktreeManager.create(
            repo, tid, daemon_state.dispatcher.worktree_root
        )
        engine.mark_cli_running(tid, worktree_path=str(wt_path), worktree_branch=branch,
                                base_branch=base_branch, base_commit=base_commit)
        if status == TaskStatus.WAITING_FOR_APPROVAL:
            engine.set_cli_waiting_approval(tid, "edit", [], "", "")
        elif status == TaskStatus.COMPLETED:
            engine.complete_cli_task(tid)
            assert engine.get_task(tid)["worktree_path"] == str(wt_path)
        elif status == TaskStatus.FAILED:
            engine.fail_cli_task(tid, "approval_expired")
        elif status == TaskStatus.CANCELLED:
            engine.cancel_task(tid)
        snapshot = engine.get_task(tid)
        (active if status in {TaskStatus.RUNNING, TaskStatus.WAITING_FOR_APPROVAL} else terminal).append(snapshot)
    mock = engine.start_task()
    engine.fail_task(mock["task_id"])
    terminal.append(engine.get_task(mock["task_id"]))

    assert _daemon_request(daemon_state, "POST", path, headers={})[0] == 403
    for task in terminal:
        assert engine.get_task(task["task_id"]) == task
        if task["worktree_path"]:
            assert Path(task["worktree_path"]).is_dir()
    code, headers, body = _daemon_request(
        daemon_state,
        "POST",
        path,
        form=path == "/prune-form",
        headers={"X-Approval-Token": daemon_state.approval_token},
    )
    if path == "/prune-form":
        assert code == 303
        assert headers["Location"] == "/"
    else:
        assert code == 200
        assert json.loads(body)["pruned"] == terminal
    assert {t["task_id"] for t in engine.list_tasks()} == {t["task_id"] for t in active}
    for task in active:
        assert engine.get_task(task["task_id"]) == task
        if task["worktree_path"]:
            assert Path(task["worktree_path"]).exists()
    for task in terminal:
        assert engine.get_task(task["task_id"]) is None
        if task["worktree_path"]:
            assert not Path(task["worktree_path"]).exists()
            branch = subprocess.run(["git", "-C", str(repo), "branch", "--list", task["worktree_branch"]],
                                    check=True, capture_output=True, text=True)
            assert not branch.stdout.strip()
    reloaded = TaskEngine(mode="test", state_file=engine.state_file)
    assert reloaded.list_tasks() == engine.list_tasks()
    assert engine.prune_terminal_tasks() == []


@pytest.mark.parametrize("status", ["failed", "cancelled"])
@pytest.mark.parametrize("form", [False, True])
def test_retry_queues_fresh_cli_task(
    daemon_state: DaemonState, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, form: bool
) -> None:
    engine = daemon_state.engine
    fake_codex = tmp_path / "fake_codex.py"
    _write_fake_codex(fake_codex)
    monkeypatch.setenv("CODEX_BIN", str(fake_codex))
    dependency = engine.start_cli_task(prompt="dependency", repo_root=str(tmp_path))
    engine.complete_cli_task(dependency["task_id"])
    original = engine.start_cli_task(
        prompt="review", repo_root=str(tmp_path), label="retry me", model="test-model", effort="high",
        timeout_sec=30, max_runtime_sec=900, role="reviewer", depends_on=[dependency["task_id"]]
    )
    tid = original["task_id"]
    engine.mark_cli_running(tid, pid=12345, worktree_path="/old/worktree", worktree_branch="task/old")
    engine.record_cli_event(tid, "cli_event", "old attempt", thread_id="old-thread", final_message="old output")
    if status == "failed":
        engine.fail_cli_task(tid, "cli_exit_1")
    else:
        engine.cancel_task(tid)
    original = engine.get_task(tid)
    poll = daemon_state.dispatcher.poll_and_dispatch
    poll_spy = Mock(return_value=0)
    monkeypatch.setattr(daemon_state.dispatcher, "poll_and_dispatch", poll_spy)

    path = "/retry-form" if form else f"/tasks/{tid}/retry"
    code, headers, body = _daemon_request(daemon_state, "POST", path, {"task_id": tid}, form=form)
    if form:
        assert code == 303
        assert headers["Location"] == "/"
        retry = next(t for t in engine.list_tasks() if t["task_id"] not in {tid, dependency["task_id"]})
    else:
        assert code == 200
        retry = json.loads(body)["task"]
    poll_spy.assert_called_once_with()
    assert retry["task_id"] != tid
    assert retry["status"] == "queued"
    assert retry["kind"] == "cli_exec"
    for key in ("cli_spec", "label", "depends_on", "max_runtime_sec"):
        assert retry[key] == original[key]
    for key in ("error", "approval", "pid", "thread_id", "worktree_path", "worktree_branch", "final_message"):
        assert retry[key] is None
    assert retry["rework_count"] == 0
    assert [event["event_type"] for event in retry["events"]] == ["queued"]
    assert engine.get_task(tid) == original
    assert TaskEngine(mode="test", state_file=engine.state_file).get_task(retry["task_id"]) == retry
    assert poll() == 1
    done = _wait_for_status(engine, retry["task_id"], {"completed"})
    assert done["final_message"] == "read-only review ok"


@pytest.mark.parametrize("kind,status", [
    ("missing", "failed"), ("mock", "failed"), ("cli_exec", "queued"),
    ("cli_exec", "running"), ("cli_exec", "waiting_for_approval"), ("cli_exec", "completed"),
])
def test_retry_rejects_ineligible_tasks(
    daemon_state: DaemonState, monkeypatch: pytest.MonkeyPatch, kind: str, status: str
) -> None:
    engine = daemon_state.engine
    tid = "missing"
    if kind != "missing":
        task = engine.start_task() if kind == "mock" else engine.start_cli_task(prompt="test", repo_root=".")
        tid = task["task_id"]
        if status == "failed":
            engine.fail_task(tid)
        elif status == "running":
            engine.mark_cli_running(tid)
        elif status == "waiting_for_approval":
            engine.set_cli_waiting_approval(tid, "edit", [], "", "")
        elif status == "completed":
            engine.complete_cli_task(tid)
    before = engine.list_tasks()
    poll_spy = Mock(return_value=0)
    monkeypatch.setattr(daemon_state.dispatcher, "poll_and_dispatch", poll_spy)
    code, _, body = _daemon_request(daemon_state, "POST", f"/tasks/{tid}/retry")
    assert code == 400
    assert json.loads(body)["error"]
    assert engine.list_tasks() == before
    poll_spy.assert_not_called()


def test_retry_form_escapes_validation_error(daemon_state: DaemonState) -> None:
    code, _, body = _daemon_request(daemon_state, "POST", "/retry-form", {"task_id": "<script>"}, form=True)
    assert code == 400
    assert "&lt;script&gt;" in body
    assert "<script>" not in body


@pytest.mark.parametrize("code,expected", [(200, 0), (503, 1)])
def test_ctl_prune_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                           code: int, expected: int) -> None:
    from ajia_harness import ctl

    monkeypatch.setattr(ctl, "RUNTIME_DIR", tmp_path)
    (tmp_path / "approval.token").write_text("prune-token\n", encoding="utf-8")
    response = {"pruned": []} if code == 200 else {"error": "unavailable"}
    request = Mock(return_value=(code, response))
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(sys, "argv", ["ctl.py", "--url", "http://localhost:1234", "prune"])
    assert ctl.main() == expected
    request.assert_called_once_with(
        "POST", "http://localhost:1234/tasks/prune", {}, headers={"X-Approval-Token": "prune-token"}
    )
    assert json.loads(capsys.readouterr().out) == response


def test_ctl_cleanup_preserves_state_when_shutdown_denied(tmp_path, monkeypatch):
    from ajia_harness import ctl

    pid_file = tmp_path / "daemon.pid"
    state_file = tmp_path / "state.json"
    token_file = tmp_path / "approval.token"
    pid_file.write_text("12345")
    state_file.write_text("{}")
    token_file.write_text("stale-token")
    monkeypatch.setattr(ctl, "PID_FILE", pid_file)
    monkeypatch.setattr(ctl, "STATE_FILE", state_file)
    kill = Mock()
    monkeypatch.setattr(ctl.os, "kill", kill)
    request = Mock(side_effect=[(200, {"ok": True}), (403, {"error": "Invalid token"})])
    monkeypatch.setattr(ctl, "http_req", request)

    assert ctl.cmd_daemon_cleanup("http://localhost:1234", token_file) == 1
    assert request.call_args == call("POST", "http://localhost:1234/shutdown", {},
                                     headers={"X-Approval-Token": "stale-token"})
    kill.assert_not_called()
    assert pid_file.read_text() == "12345" and state_file.read_text() == "{}"


def test_ctl_watch_completed(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from ajia_harness import ctl

    events = [
        {"seq": seq, "event_type": kind, "message": message}
        for seq, kind, message in [(1, "queued", "queued"), (2, "running", "started"),
                                   (5, "cli_event", "review ✓"), (9, "completed", "done")]
    ]
    request = Mock(side_effect=[
        (200, {"task": {"status": "running", "events": events[:2]}}),
        (200, {"task": {"status": "running", "events": []}}),
        (200, {"task": {"status": "running", "events": events[2:3]}}),
        (200, {"task": {"status": "completed", "events": events[3:]}}),
    ])
    sleep = Mock()
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(ctl.time, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["ctl.py", "--url", "http://localhost:1234", "watch", "task-1", "--interval", "0.25"])

    assert ctl.main() == 0
    assert request.call_args_list == [
        call("GET", f"http://localhost:1234/tasks/task-1?after_seq={seq}") for seq in (0, 2, 2, 5)
    ]
    assert sleep.call_args_list == [call(0.25)] * 3
    lines = capsys.readouterr().out.splitlines()
    assert [json.loads(line) for line in lines[:-1]] == events
    assert lines[-1] == "Task task-1: completed"


def test_ctl_watch_waiting_for_approval(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from ajia_harness import ctl

    event = {"seq": 4, "event_type": "approval_required", "message": "Review diff"}
    request = Mock(side_effect=[
        (200, {"task": {"status": "running", "events": []}}),
        (200, {"task": {"status": "waiting_for_approval", "events": [event],
                        "approval": {"approval_id": "apr-1"}}}),
    ])
    sleep = Mock()
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(ctl.time, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["ctl.py", "--url", "http://localhost:1234", "watch", "task-1"])

    assert ctl.main() == 0
    assert request.call_args_list == [call("GET", "http://localhost:1234/tasks/task-1?after_seq=0")] * 2
    sleep.assert_called_once_with(0.5)
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[0]) == event
    assert lines[1] == "Task task-1: waiting_for_approval"
    assert lines[2] == "http://localhost:1234/approve?task_id=task-1&approval_id=apr-1"
    assert shlex.split(lines[3]) == [
        str(ctl.VENV_PYTHON), str(ctl.BASE_DIR / "ctl.py"), "--url", "http://localhost:1234",
        "approve", "task-1", "apr-1",
    ]


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_ctl_watch_failed_or_cancelled(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: str,
) -> None:
    from ajia_harness import ctl

    event = {"seq": 3, "event_type": status, "message": "Task stopped"}
    request = Mock(return_value=(200, {"task": {"status": status, "events": [event]}}))
    sleep = Mock()
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(ctl.time, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["ctl.py", "--url", "http://localhost:1234", "watch", "task-1"])

    assert ctl.main() == 1
    request.assert_called_once_with("GET", "http://localhost:1234/tasks/task-1?after_seq=0")
    sleep.assert_not_called()
    lines = capsys.readouterr().out.splitlines()
    assert json.loads(lines[0]) == event
    assert lines[1] == f"Task task-1: {status}"


@pytest.mark.parametrize("code", [400, 404, 503])
def test_ctl_watch_http_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: int,
) -> None:
    from ajia_harness import ctl

    request = Mock(return_value=(code, {"error": "unavailable"}))
    sleep = Mock()
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(ctl.time, "sleep", sleep)
    monkeypatch.setattr(sys, "argv", ["ctl.py", "--url", "http://localhost:1234", "watch", "task-1"])

    assert ctl.main() == 1
    request.assert_called_once_with("GET", "http://localhost:1234/tasks/task-1?after_seq=0")
    sleep.assert_not_called()
    assert json.loads(capsys.readouterr().out) == {"error": "unavailable"}


@pytest.mark.parametrize("interval", ["0", "-1", "nan", "inf"])
def test_ctl_watch_invalid_interval(monkeypatch: pytest.MonkeyPatch, interval: str) -> None:
    from ajia_harness import ctl

    request = Mock()
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(sys, "argv", ["ctl.py", "watch", "task-1", "--interval", interval])
    with pytest.raises(SystemExit) as exc:
        ctl.main()
    assert exc.value.code == 2
    request.assert_not_called()


def test_role_timeout_defaults_and_upper_bound(tmp_path: Path) -> None:
    roles_file = BASE_DIR / "agents.json"
    ok_coder, spec_coder = resolve_cli_spec(prompt="code", repo_root=str(tmp_path), role="coder", roles_file=roles_file)
    ok_rev, spec_rev = resolve_cli_spec(prompt="review", repo_root=str(tmp_path), role="reviewer", roles_file=roles_file)
    assert ok_coder and isinstance(spec_coder, dict) and spec_coder["timeout_sec"] == 900
    assert ok_rev and isinstance(spec_rev, dict) and spec_rev["timeout_sec"] == 600

    eng = TaskEngine(mode="test")
    t = eng.start_cli_task(prompt="long", repo_root=str(tmp_path), timeout_sec=1500)
    assert t["cli_spec"]["timeout_sec"] == 1500
    assert t["max_runtime_sec"] >= 1560


@pytest.mark.parametrize("sandbox, historical_thread", [
    ("read-only", False), ("workspace-write", False), ("read-only", True),
])
def test_cli_timeout_auto_resumes_in_same_session(tmp_path, monkeypatch, sandbox, historical_thread):
    repo = tmp_path / "repo"
    worktree = tmp_path / "worktree" if sandbox == "workspace-write" else None
    engine = TaskEngine("test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees", max_workers=1)
    if worktree:
        worktree.mkdir()
        create = Mock(return_value=(worktree, "task/test", "main", "base-sha"))
        monkeypatch.setattr(WorktreeManager, "create", create)
        monkeypatch.setattr(WorktreeManager, "inspect_changes", Mock(return_value={
            "has_changes": False, "changed_files": [], "diff_stat": "", "diff_preview": "",
            "snapshot": ("base-sha", "base-tree"),
        }))
        monkeypatch.setattr(WorktreeManager, "cleanup", Mock())

    task_id = engine.start_cli_task("执行任务", str(repo), sandbox=sandbox, timeout_sec=5)["task_id"]
    if historical_thread:
        assert engine.mark_cli_running(task_id)[0]
        engine.record_cli_event(task_id, "cli_event", "thread.started", thread_id="timeout-thread")
        assert engine.fail_cli_task(task_id, "cli_exit_1")[0]
        assert engine.resume_cli_task(task_id, "继续上次任务", timeout_sec=5)[0]
    rounds = []

    def execute(tid, cmd, cwd, timeout_sec):
        rounds.append((cmd, cwd, engine.get_task(tid)))
        if len(rounds) == 1:
            if not historical_thread:
                engine.record_cli_event(tid, "cli_event", "thread.started", thread_id="timeout-thread")
            raise RuntimeError(f"cli_timeout_after_{timeout_sec}s")
        return "已续跑完成"

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    try:
        assert dispatcher.poll_and_dispatch() == 1
        expected = "waiting_for_approval" if worktree else "completed"
        done = _wait_for_status(engine, task_id, {expected, "failed"})
        assert done["status"] == expected
        assert done["final_message"] == "已续跑完成"
        assert done["auto_resume_count"] == 1
        assert done["rework_count"] == (2 if historical_thread else 1)
        assert [entry["outcome"] for entry in done["rounds"]] == ["failed"] * (1 + historical_thread) + [expected]
        assert [entry["process_exit_ok"] for entry in done["rounds"]] == (
            ([False] if historical_thread else []) + [None, True]
        )
        assert done["rounds"][-1]["coder_summary"] == "已续跑完成"
        assert len(rounds) == 2
        first_cmd, first_cwd, first_task = rounds[0]
        resumed_cmd, resumed_cwd, resumed_task = rounds[1]
        assert ("resume" in first_cmd) == historical_thread
        assert resumed_cmd[-3:-1] == ["resume", "timeout-thread"]
        instruction = (
            "上次执行已达时限，请基于当前工作区已有进度继续完成收尾并自检。"
            if worktree
            else "上次执行已达时限，请停止继续大范围扫描，立即基于已掌握证据输出最终结论。"
        )
        assert instruction in resumed_cmd[-1]
        assert first_cwd == resumed_cwd == str(worktree or repo)
        for key in ("worktree_path", "worktree_branch", "base_branch", "base_commit"):
            assert resumed_task[key] == first_task[key]
        if worktree:
            create.assert_called_once()
        else:
            assert resumed_task["worktree_path"] is None
        assert resumed_task["cli_spec"]["resume_from_thread"] is True
        assert resumed_task["cli_spec"]["resume_instruction"] == instruction
        events = [event for event in done["events"] if event["event_type"] == "auto_timeout_resume"]
        assert len(events) == 1
        assert events[0]["data"]["reason"] == "cli_timeout_after_5s"
        assert events[0]["data"]["auto_resume_count"] == 1
        assert sum(event["event_type"] == "failed" for event in done["events"]) == int(historical_thread)
        assert TaskEngine("test", state_file=engine.state_file).get_task(task_id) == done
    finally:
        dispatcher.shutdown()


@pytest.mark.parametrize("case, expected_rounds", [("limit", 2), ("no_thread", 1), ("missing_worktree", 1)])
def test_cli_timeout_fails_when_auto_resume_unavailable(tmp_path, monkeypatch, case, expected_rounds):
    engine = TaskEngine("test")
    dispatcher = CliTaskDispatcher(engine, max_workers=1)
    sandbox = "read-only"
    if case == "missing_worktree":
        sandbox = "workspace-write"
        worktree = tmp_path / "worktree"
        worktree.mkdir()
        monkeypatch.setattr(WorktreeManager, "create", Mock(return_value=(worktree, "task/test", "main", "base-sha")))
    task_id = engine.start_cli_task("执行任务", str(tmp_path), sandbox=sandbox, timeout_sec=5)["task_id"]

    def timeout(tid, cmd, cwd, timeout_sec):
        if "resume" not in cmd and case != "no_thread":
            engine.record_cli_event(tid, "cli_event", "thread.started", thread_id="timeout-thread")
        if case == "missing_worktree":
            Path(cwd).rmdir()
        raise RuntimeError(f"cli_timeout_after_{timeout_sec}s")

    execute = Mock(side_effect=timeout)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    try:
        assert dispatcher.poll_and_dispatch() == 1
        failed = _wait_for_status(engine, task_id, {"completed", "failed"})
        assert failed["status"] == "failed"
        assert failed["error"] == "cli_timeout_after_5s"
        assert execute.call_count == expected_rounds
        assert failed["auto_resume_count"] == failed["rework_count"] == expected_rounds - 1
    finally:
        dispatcher.shutdown()

    if case == "limit":
        ok, fresh = engine.retry_cli_task(task_id)
        assert ok and fresh["auto_resume_count"] == 0 and fresh["thread_id"] is None
        assert "resume_instruction" not in fresh["cli_spec"]
        assert "resume_from_thread" not in fresh["cli_spec"]
        ok, resumed = engine.resume_cli_task(task_id, "继续手动检查")
        assert ok and resumed["status"] == "queued" and resumed["thread_id"] == "timeout-thread"
        assert resumed["auto_resume_count"] == 1 and resumed["rework_count"] == 2


def test_mark_cli_running_extends_wall_clock_limit(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr("ajia_harness.task_engine.time.time", lambda: now)
    engine = TaskEngine("test")
    task = engine.start_cli_task("长时间排队", str(tmp_path), timeout_sec=90, max_runtime_sec=150)
    task_id = task["task_id"]

    now += 4000.5
    assert engine.tick() == 0
    ok, running = engine.mark_cli_running(task_id)
    assert ok and running["max_runtime_sec"] >= now - task["created_at"] + 90 + 60
    started_at = now

    now += 1
    assert engine.mark_cli_running(task_id)[0]

    now += 90
    assert engine.tick() == 0
    running = engine.get_task(task_id)
    assert running["status"] == "running" and running["error"] is None

    now = task["created_at"] + running["max_runtime_sec"]
    assert engine.tick() == 1
    failed = engine.get_task(task_id)
    assert failed["error"].startswith("max_runtime_exceeded")
    entry, = failed["rounds"]
    assert (entry["started_at"], entry["finished_at"], entry["outcome"]) == (started_at, now, "failed")


def test_resume_failed_cli_task_in_same_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    fake_codex = tmp_path / "fake_resume_timeout.py"
    fake_codex.write_text(
        """#!/usr/bin/env python3
import json
import sys
from pathlib import Path

args = sys.argv[1:]
cwd = args[args.index("-C") + 1]
prompt = args[-1]
print(json.dumps({"type": "thread.started", "thread_id": "thr_partial_01"}), flush=True)
if "resume" in args:
    assert "thr_partial_01" in args
    assert "[STEERING / REWORK CONTEXT]" in prompt
    (Path(cwd) / "part2.txt").write_text("finished\\n", encoding="utf-8")
    print(json.dumps({"type": "item.completed", "item": {"text": "resumed and finished"}}), flush=True)
else:
    (Path(cwd) / "part1.txt").write_text("partial\\n", encoding="utf-8")
    sys.stderr.write("simulated partial failure before tests\\n")
    sys.exit(2)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(fake_codex.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("CODEX_BIN", str(fake_codex))

    eng = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine=eng, worktree_root=tmp_path / "worktrees")
    try:
        t = eng.start_cli_task(
            prompt="implement two parts",
            repo_root=str(repo),
            label="partial-job",
            agent="codex",
            sandbox="workspace-write",
            timeout_sec=180,
        )
        dispatcher.poll_and_dispatch()
        failed = _wait_for_status(eng, t["task_id"], {TaskStatus.FAILED.value})
        assert failed["thread_id"] == "thr_partial_01"
        assert failed["worktree_path"] is not None
        assert (Path(failed["worktree_path"]) / "part1.txt").exists()

        # Verify dashboard shows Resume in Worktree button for failed task with worktree
        from ajia_harness import daemon as daemon_mod

        dlog = daemon_mod.DaemonLogger(tmp_path / "dlogs")
        dstate = daemon_mod.DaemonState(engine=eng, dispatcher=dispatcher, dlog=dlog, host="127.0.0.1", port=18923)
        handler_cls = daemon_mod.make_handler(dstate)
        assert hasattr(handler_cls, "do_POST")

        # Resume in-place via engine
        ok, resumed = eng.resume_cli_task(
            t["task_id"],
            instruction="finish part2",
            timeout_sec=900,
            source="test_operator",
        )
        assert ok and isinstance(resumed, dict)
        assert resumed["status"] == TaskStatus.QUEUED.value
        assert resumed["cli_spec"]["timeout_sec"] == 900
        assert resumed["rework_count"] == 1
        dispatcher.poll_and_dispatch()

        waiting = _wait_for_status(eng, t["task_id"], {TaskStatus.WAITING_FOR_APPROVAL.value})
        apr = waiting["approval"]
        assert "part1.txt" in apr["changed_files"]
        assert "part2.txt" in apr["changed_files"]

        ok, merged = dispatcher.resolve_approval(
            t["task_id"], apr["approval_id"], "approve", "ctl_cli_trusted_operator", trusted=True
        )
        assert ok and merged["status"] == TaskStatus.COMPLETED.value
        assert (repo / "part1.txt").read_text(encoding="utf-8") == "partial\n"
        assert (repo / "part2.txt").read_text(encoding="utf-8") == "finished\n"
    finally:
        dispatcher.shutdown()


def test_daemon_resume_endpoint_and_ui_button(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ajia_harness import daemon as daemon_mod
    from io import BytesIO

    wt = tmp_path / "wt"
    wt.mkdir()
    eng = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    t = eng.start_cli_task(prompt="p", repo_root=str(tmp_path), sandbox="workspace-write")
    eng.mark_cli_running(t["task_id"], worktree_path=str(wt), worktree_branch="task/x")
    eng.fail_cli_task(t["task_id"], "cli_timeout_after_180s")

    dispatcher = CliTaskDispatcher(engine=eng, worktree_root=tmp_path / "worktrees")
    dlog = daemon_mod.DaemonLogger(tmp_path / "dlogs")
    dstate = daemon_mod.DaemonState(engine=eng, dispatcher=dispatcher, dlog=dlog, host="127.0.0.1", port=18923)
    handler_cls = daemon_mod.make_handler(dstate)

    def _call(method: str, path: str, body: bytes = b"") -> tuple[int, str]:
        h = object.__new__(handler_cls)
        h.path = path
        h.client_address = ("127.0.0.1", 0)
        h.headers = {"Content-Length": str(len(body))}
        h.rfile = BytesIO(body)
        h.wfile = BytesIO()
        status_holder: list[int] = []
        h.send_response = lambda code, *_a: status_holder.append(int(code))
        h.send_header = lambda *_a: None
        h.end_headers = lambda: None
        getattr(h, f"do_{method}")()
        return status_holder[0], h.wfile.getvalue().decode("utf-8")

    code, html_home = _call("GET", "/")
    assert code == 200
    assert '<script id="ajia-web-bootstrap" type="application/json">' in html_home
    boot = json.loads(
        html_home.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split("</script>", 1)[0]
    )
    assert boot["tasks"][0]["worktree_path"] == str(wt)

    monkeypatch.setattr(daemon_mod, "WEB_DIR", tmp_path / "no-web")
    code, fallback_home = _call("GET", "/")
    assert code == 200
    assert 'action="/resume-form"' in fallback_home
    assert "Resume in Worktree" in fallback_home

    # Test JSON /tasks/<id>/resume
    code_res, res_json = _call(
        "POST",
        f"/tasks/{t['task_id']}/resume",
        json.dumps({"instruction": "keep going", "timeout_sec": 700}).encode("utf-8"),
    )
    assert code_res == 200
    parsed = json.loads(res_json)["task"]
    assert parsed["status"] == TaskStatus.QUEUED.value
    assert parsed["cli_spec"]["timeout_sec"] == 700
    dispatcher.shutdown()


def test_ctl_dashboard_url_and_token_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from ajia_harness import ctl

    url = "http://localhost:1234"
    argv = ["ctl.py", "--url", url]
    monkeypatch.setattr(ctl, "RUNTIME_DIR", tmp_path)
    (tmp_path / "approval.token").write_text("default-token\n", encoding="utf-8")
    custom_token_file = tmp_path / "custom.token"
    custom_token_file.write_text("custom-token\n", encoding="utf-8")

    def fake_http(method, target, payload=None, *, headers=None):
        if method == "POST" and target.endswith("/api/approval-ticket"):
            assert headers == {"X-Approval-Token": "default-token"}
            return 200, {"ok": True, "ticket": "ephemeral-ticket-1"}
        return 200, {"task": {"approval": {"approval_id": "apr-1", "status": "pending"}}}

    request = Mock(side_effect=fake_http)
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(sys, "argv", [*argv, "dashboard-url"])
    assert ctl.main() == 0
    out_dash = json.loads(capsys.readouterr().out)
    assert out_dash == {"url": f"{url}/?ticket=ephemeral-ticket-1"}
    assert "default-token" not in out_dash["url"]

    monkeypatch.setattr(sys, "argv", [*argv, "dashboard-url", "--task-id", "task-1"])
    assert ctl.main() == 0
    out_apr = json.loads(capsys.readouterr().out)
    assert out_apr == {
        "url": f"{url}/approve?task_id=task-1&approval_id=apr-1&ticket=ephemeral-ticket-1",
    }
    assert "default-token" not in out_apr["url"]

    request = Mock(return_value=(200, {"ok": True}))
    monkeypatch.setattr(ctl, "http_req", request)
    monkeypatch.setattr(sys, "argv", [*argv, "approve", "task-1", "apr-1"])
    assert ctl.main() == 0
    monkeypatch.setattr(sys, "argv", [
        *argv, "reject", "task-1", "apr-1", "--token-file", str(custom_token_file),
    ])
    assert ctl.main() == 0
    assert request.call_args_list == [
        call(
            "POST", f"{url}/api/approve",
            {"task_id": "task-1", "approval_id": "apr-1", "decision": decision},
            headers={"X-Approval-Token": token},
        )
        for decision, token in [("approve", "default-token"), ("reject", "custom-token")]
    ]

