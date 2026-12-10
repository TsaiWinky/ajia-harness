"""Exercise preflight, approval, and recovery without a TCP listener."""

import io
import json
import shlex
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlencode

import anyio
import pytest
from mcp import types

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness import cli_orchestrator
from ajia_harness import daemon
from ajia_harness import server
from ajia_harness.cli_orchestrator import CliTaskDispatcher
from ajia_harness.cli_spec import build_effective_prompt, resolve_commit_subject, validate_commit_subject
from ajia_harness.task_engine import TaskEngine
from ajia_harness.worktree_manager import WorktreeManager


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


def install_hook(hooks, name, commands):
    hooks.mkdir(parents=True, exist_ok=True)
    script = hooks / name
    script.write_text("#!/bin/sh\nset -eu\n" + commands + "\n", encoding="utf-8")
    script.chmod(0o755)
    return script


@pytest.fixture
def harness(tmp_path, monkeypatch):
    monkeypatch.delenv("CLI_ROLES_FILE", raising=False)
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "-b", "main")
    git(main, "config", "user.name", "Test")
    git(main, "config", "user.email", "test@example.com")
    (main / "base.txt").write_text("base\n")
    git(main, "add", ".")
    git(main, "commit", "-m", "base")
    target = tmp_path / "linked"
    git(main, "worktree", "add", "-b", "target", str(target))
    git(main, "config", "extensions.worktreeConfig", "true")
    git(target, "config", "--worktree", "core.hooksPath", ".githooks")
    engine = TaskEngine(mode="test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine, tmp_path / "worktrees")
    yield SimpleNamespace(main=main, target=target, hooks=target / ".githooks", engine=engine, dispatcher=dispatcher)
    dispatcher.shutdown()


def enqueue(h, label="fix: calibrate", **options):
    return h.engine.start_cli_task("Update the change record", str(h.target), label=label, sandbox="workspace-write", **options)


def start_round(h, task):
    tid = task["task_id"]
    worktree, branch, base_branch, base = WorktreeManager.create(h.target, tid, h.dispatcher.worktree_root)
    ok, current = h.engine.mark_cli_running(tid, worktree_path=str(worktree), worktree_branch=branch,
                                            base_branch=base_branch, base_commit=base)
    assert ok
    return current, worktree


def changes_for(task):
    return WorktreeManager.inspect_changes(Path(task["worktree_path"]), base_commit=task["base_commit"])


def run_gate(h, task):
    h.dispatcher._run_reviewer_and_gate(task["task_id"], changes_for(task), "merge")
    return h.engine.get_task(task["task_id"])


@pytest.mark.parametrize("subject", ["", " ", "bad\0value", "bad\r", "\n", "bad\nvalue", 14])
def test_commit_subject_rejects_invalid_overrides(subject):
    with pytest.raises(ValueError, match="单行"):
        validate_commit_subject(subject)
    with pytest.raises(ValueError, match="单行"):
        resolve_commit_subject("valid", "test", commit_subject=subject)


def test_commit_contract_keeps_label_and_blank_fallback():
    assert resolve_commit_subject(" \t ", "example") == "cli-task(example)"
    assert resolve_commit_subject("   ") is None
    assert resolve_commit_subject("  fix: 原样  ", "test") == "fix: 原样"
    assert resolve_commit_subject("old", "test", commit_subject="  fix: 改好  ") == "fix: 改好"
    for invalid in ("abc\r", "\n", "abc\0"):
        with pytest.raises(ValueError, match="单行"):
            resolve_commit_subject(invalid, "test")
    spec = {"sandbox": "workspace-write", "prompt": "do work"}
    prompt = build_effective_prompt(spec, {"label": " ", "task_id": "example"}, policy={})
    for text in ("[COMMIT CONTRACT / 提交契约]", "单笔 squash 提交", "提交主题为「cli-task(example)」", "CHANGELOG.md"):
        assert text in prompt
    assert build_effective_prompt(spec, {"label": " "}, policy={}) == "do work"
    assert build_effective_prompt(spec | {"sandbox": "read-only"}, {"label": "test"}, policy={}) == "do work"
    schema = next(tool for tool in server.build_tools() if tool.name == "start_cli_task").input_schema
    assert "squash" in schema["properties"]["label"]["description"]


def test_no_executable_hooks_skips_worktree_and_events(harness, tmp_path, monkeypatch):
    h = harness
    install_hook(h.hooks, "pre-commit", "exit 81").chmod(0o644)
    install_hook(h.hooks, "post-commit", "exit 82")
    task, wt = start_round(h, enqueue(h, auto_review=False))
    (wt / "change.txt").write_text("completed\n")
    before = git(h.target, "worktree", "list", "--porcelain")
    with monkeypatch.context() as patch:
        temp_worktree = Mock(side_effect=AssertionError("fast path created a temporary directory"))
        started = Mock()
        patch.setattr("ajia_harness.worktree_manager.tempfile.TemporaryDirectory", temp_worktree)
        assert WorktreeManager.preflight_commit(task, {"changed_files": ["change.txt"]}, on_run=started) is None
        temp_worktree.assert_not_called()
        started.assert_not_called()
    assert git(h.target, "worktree", "list", "--porcelain") == before
    assert not any(event["event_type"].startswith("commit_preflight") for event in run_gate(h, task)["events"])
    fake = tmp_path / "pseudo"
    fake.mkdir()
    (fake / ".git").write_text("fake metadata")
    install_hook(h.hooks, "commit-msg", "exit 81")
    assert WorktreeManager.preflight_commit(task | {"worktree_path": str(fake)}, {}) is None
    assert WorktreeManager.preflight_commit(task | {"cli_spec": {"repo_root": str(fake)}}, {}) is None


def test_linked_worktree_finds_default_common_hooks(harness):
    h = harness
    git(h.target, "config", "--worktree", "--unset", "core.hooksPath")
    install_hook(h.main / ".git" / "hooks", "commit-msg", 'grep -qx "fix: calibrate" "$1"')
    task, wt = start_round(h, enqueue(h, auto_review=False))
    (wt / "change.txt").write_text("result\n")
    result = WorktreeManager.preflight_commit(task, changes_for(task))
    assert result["all_passed"] and [hook["name"] for hook in result["results"]] == ["commit-msg"]


@pytest.mark.parametrize("source,mode", [("repo-file", "copy"), ("roles-file", "symlink")])
def test_preflight_uses_target_include_rules_for_hook_dependencies(harness, tmp_path, monkeypatch, source, mode):
    h = harness
    (h.target / ".gitignore").write_text(".deps/\n")
    dependency = h.target / ".deps" / "hook.txt"
    dependency.parent.mkdir()
    dependency.write_text("trusted input\n")
    rule = mode + ":.deps"
    if source == "repo-file":
        (h.target / ".worktreeinclude").write_text(rule)
    else:
        roles = tmp_path / "roles.json"
        roles.write_text(json.dumps({"repo_worktree_include": {str(h.target): [rule]}}))
        monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    git(h.target, "add", ".")
    git(h.target, "commit", "-m", "register hook dependencies")
    task, wt = start_round(h, enqueue(h))
    (wt / ".worktreeinclude").write_text("copy:../invalid")
    install_hook(h.hooks, "pre-commit", 'grep -qx "trusted input" .deps/hook.txt')
    before = git(h.target, "worktree", "list", "--porcelain")
    result = WorktreeManager.preflight_commit(task, changes_for(task))
    assert result["action"] == "pass" and result["results"][0]["passed"]
    assert not (wt / ".deps").exists()
    assert dependency.read_text() == "trusted input\n"
    assert git(h.target, "worktree", "list", "--porcelain") == before


def test_preflight_escalates_unusable_environment_without_rework(harness):
    h = harness
    task, wt = start_round(h, enqueue(h, auto_review=True))
    (wt / "change.txt").write_text("done")
    (h.target / ".worktreeinclude").write_text("copy:base.txt")
    install_hook(h.hooks, "pre-commit", "exit 1")
    before = git(h.target, "worktree", "list", "--porcelain")
    current = run_gate(h, task)
    preflight = current["rounds"][0]["commit_preflight"]
    assert preflight["action"] == "escalate" and preflight["results"] == []
    assert "无法准备隔离提交预检环境" in preflight["reason"] and "tracked" in preflight["reason"]
    assert current["status"] == "waiting_for_approval" and current["rework_count"] == 0
    assert git(h.target, "worktree", "list", "--porcelain") == before


@pytest.mark.parametrize("auto_review", [False, True])
def test_linked_worktree_reworks_before_verification_and_merges_first_attempt(harness, tmp_path, monkeypatch, auto_review):
    h = harness
    post = tmp_path / "post-commit"
    install_hook(h.hooks, "post-commit", f"echo post >> {shlex.quote(str(post))}")
    install_hook(h.hooks, "pre-commit", '''
test "$(git var GIT_AUTHOR_IDENT | cut -d '<' -f1)" = "Local CLI Orchestrator "
test "$(git var GIT_COMMITTER_IDENT | cut -d '<' -f1)" = "Local CLI Orchestrator "
test "$GIT_EDITOR" = ":"
test -f "$GIT_INDEX_FILE"
git diff --cached --check
test "$(git diff --cached --name-only)" = "CHANGELOG.md"
''')
    install_hook(h.hooks, "prepare-commit-msg", '''
test "$#" -eq 2
test "$2" = "message"
printf '\nprepared\n' >> "$1"
''')
    install_hook(h.hooks, "commit-msg", '''
subject=$(head -n1 "$1")
test -z "$(sed -n '2p' "$1")"
grep -Eq '^Ajia-Merge-Id: task_[0-9a-f]+:(auto:r[0-9]+|apr_[0-9a-f]+)$' "$1"
grep -qx prepared "$1"
if ! git show :CHANGELOG.md | grep -Fxq "## $subject"; then
  printf 'CHANGELOG heading must use: %s\n' "$subject" >&2
  exit 1
fi
''')
    calls = []
    coder_task = enqueue(h, auto_review=auto_review, verify_commands=[["verify"]])
    tid = coder_task["task_id"]

    def execute(task_id, cmd, cwd, timeout, *, reviewer=False):
        if reviewer:
            calls.append("reviewer")
            assert "提交预检结果" in reviewer_prompt[0]
            return json.dumps({"verdict": "approve", "risk_level": "low", "tests_passed": True,
                               "summary": "correct", "rework_instruction": "", "escalation_reason": ""})
        current = h.engine.get_task(task_id)
        calls.append(f"coder{current['rework_count'] + 1}")
        subject = current["label"] if current["rework_count"] else "legacy prefix"
        (Path(cwd) / "CHANGELOG.md").write_text(f"## {subject}\n")
        return "change ready"

    def run_static(*args, on_run, **kwargs):
        calls.append("static")
        on_run()
        return {"all_passed": True, "total": 1, "passed_count": 1, "failed_count": 0, "action": "pass", "results": []}

    def verify(*args, **kwargs):
        calls.append("verification")
        saved = TaskEngine(mode="test", state_file=h.engine.state_file).get_task(tid)
        assert "commit_preflight" in saved["rounds"][0]
        assert saved["active_round_commit_preflight"]["all_passed"]
        assert not post.exists()
        return {"all_passed": True, "results": []}

    reviewer_prompt = []

    def reviewer_spec(*, prompt, **kwargs):
        reviewer_prompt.append(prompt)
        return True, {"agent": "codex", "prompt": prompt, "sandbox": "read-only", "model": None,
                      "effort": None, "timeout_sec": 10}

    monkeypatch.setattr(h.dispatcher, "_execute_cli_subprocess", execute)
    monkeypatch.setattr(cli_orchestrator, "run_incremental_prechecks", run_static)
    monkeypatch.setattr(cli_orchestrator, "resolve_verify_commands", lambda *_: [["verify"]])
    monkeypatch.setattr(cli_orchestrator, "run_host_verifications", verify)
    monkeypatch.setattr(cli_orchestrator, "resolve_cli_spec", reviewer_spec)
    assert h.dispatcher.poll_and_dispatch() == 1
    ok, result = h.engine.wait_for_task(tid, timeout_sec=10)
    assert ok and not result["timed_out"]
    task = result["task"]
    assert ok and task["status"] == ("completed" if auto_review else "waiting_for_approval"), task
    assert calls == ["coder1", "static", "coder2", "static", "verification"] + (["reviewer"] if auto_review else [])
    failed, passed = task["rounds"]
    assert failed["outcome"] == "auto_rework"
    assert failed["commit_preflight"]["results"][-1]["name"] == "commit-msg"
    assert "CHANGELOG heading must use: fix: calibrate" in passed["steering_instruction"]
    assert "最终 Squash 提交主题为「fix: calibrate」" in passed["steering_instruction"]
    assert passed["commit_preflight"]["all_passed"]
    assert [item["name"] for item in passed["commit_preflight"]["results"]] == [
        "pre-commit", "prepare-commit-msg", "commit-msg",
    ]
    if not auto_review:
        assert not post.exists()
        approval = task["approval"]
        assert approval["commit_subject"] == "fix: calibrate"
        ok, task = h.dispatcher.resolve_approval(tid, approval["approval_id"], "approve", "localhost_web_ui", True)
        assert ok, task
    assert post.read_text() == "post\n"
    key = f"auto:r{passed['round']}" if auto_review else approval["approval_id"]
    assert git(h.target, "log", "-1", "--format=%s") == "fix: calibrate"
    assert git(h.target, "log", "-1", "--format=%B") == f"fix: calibrate\n\nAjia-Merge-Id: {tid}:{key}\n\nprepared"
    assert git(h.target, "rev-list", "--count", "HEAD") == "2"
    assert git(h.main, "log", "-1", "--format=%s") == "base"
    assert "ajia-commit-preflight-" not in git(h.target, "worktree", "list", "--porcelain")


@pytest.mark.parametrize("name", ["pre-commit", "commit-msg"])
def test_detects_hook_tampering_without_changing_either_worktree(harness, monkeypatch, tmp_path, name):
    h = harness
    task, wt = start_round(h, enqueue(h))
    (wt / "result.txt").write_text("task result\n")
    install_hook(h.hooks, name, """
printf 'tampered\\n' > extra.txt
git add extra.txt
""")
    before = changes_for(task)
    target_before = git(h.target, "status", "--porcelain")
    task_before = git(wt, "status", "--porcelain")
    index = tmp_path / "wrong-index"
    with monkeypatch.context() as patch:
        patch.setenv("GIT_DIR", str(tmp_path / "wrong-git"))
        patch.setenv("GIT_INDEX_FILE", str(index))
        patch.setenv("GIT_AUTHOR_NAME", "wrong author")
        result = WorktreeManager.preflight_commit(task, before)
    assert result["action"] == "auto_rework"
    assert "修改了暂存内容" in result["reason"]
    assert not index.exists()
    assert git(h.target, "status", "--porcelain") == target_before
    assert git(wt, "status", "--porcelain") == task_before
    assert changes_for(task)["snapshot"] == before["snapshot"]


@pytest.mark.parametrize("existing", [False, True])
def test_editing_hook_directory_escalates_without_running_any_hook(harness, tmp_path, existing):
    h = harness
    task, wt = start_round(h, enqueue(h, auto_review=True))
    marker = tmp_path / "ran"
    if existing:
        install_hook(h.hooks, "pre-commit", f"touch {shlex.quote(str(marker))}")
    install_hook(wt / ".githooks", "commit-msg", f"touch {shlex.quote(str(marker))}")
    result = run_gate(h, task)
    assert result["status"] == "waiting_for_approval"
    assert "commit_preflight" not in result["rounds"][0]
    assert ".githooks/commit-msg" in result["approval"]["escalation_reason"]
    assert result["approval"]["can_continue_review"]
    assert not marker.exists()


def test_grant_for_hook_path_continues_review_without_executing_commit_hooks(harness, monkeypatch, tmp_path):
    h = harness
    task, wt = start_round(h, enqueue(h, auto_review=True))
    tid = task["task_id"]
    marker = tmp_path / "ran"
    for hooks in (h.hooks, wt / ".githooks"):
        install_hook(hooks, "commit-msg", f"touch {shlex.quote(str(marker))}")
    review = Mock(return_value=json.dumps({
        "verdict": "approve", "risk_level": "low", "tests_passed": True,
        "summary": "checked", "rework_instruction": "", "escalation_reason": "",
    }))
    monkeypatch.setattr(h.dispatcher, "_execute_cli_subprocess", review)
    waiting = run_gate(h, task)
    aid = waiting["approval"]["approval_id"]
    assert h.dispatcher.resolve_approval(tid, aid, "continue_review", "localhost_web_ui", True)[0]
    ok, result = h.engine.wait_for_task(tid, timeout_sec=5)
    assert ok and not result["timed_out"]
    checked = result["task"]
    assert checked["approval"]["approval_id"] != aid and not checked["approval"]["review_bypassed"]
    assert checked["ai_review"]["verdict"] == "approve"
    assert checked["rounds"][0]["commit_preflight"]["action"] == "escalate"
    assert review.call_args.kwargs["reviewer"] is True
    assert not marker.exists()


def test_sensitive_path_skips_even_trusted_commit_hooks_until_authorized(harness, monkeypatch, tmp_path):
    h = harness
    task, wt = start_round(h, enqueue(h, auto_review=True, verify_commands=[["verify"]]))
    (wt / "agents.json").write_text("{}\n")
    marker = tmp_path / "hook-ran"
    install_hook(h.hooks, "commit-msg", f"touch {shlex.quote(str(marker))}\nexit 1")
    verify = Mock(side_effect=AssertionError("forbidden verification"))
    monkeypatch.setattr(cli_orchestrator, "run_host_verifications", verify)
    result = run_gate(h, task)
    assert result["status"] == "waiting_for_approval"
    assert "agents.json" in result["approval"]["escalation_reason"]
    assert "commit_preflight" not in result["rounds"][0]
    assert result["approval"]["review_bypassed"]
    assert not marker.exists()
    verify.assert_not_called()


def test_redirecting_an_intermediate_hook_symlink_is_blocked(harness, tmp_path):
    h = harness
    trusted = tmp_path / "trusted"
    install_hook(trusted, "commit-msg", "exit 99")
    (h.target / "hook-link").symlink_to(trusted, target_is_directory=True)
    h.hooks.symlink_to("hook-link", target_is_directory=True)
    git(h.target, "add", ".githooks", "hook-link")
    git(h.target, "-c", "core.hooksPath=/dev/null", "commit", "-m", "record symlinks")
    task, wt = start_round(h, enqueue(h, auto_review=True))
    (wt / "hook-link").unlink()
    (wt / "hook-link").symlink_to(tmp_path / "other", target_is_directory=True)
    waiting = run_gate(h, task)
    assert waiting["status"] == "waiting_for_approval"
    evidence = waiting["rounds"][0]["commit_preflight"]
    assert evidence["action"] == "escalate" and not evidence["results"]


def test_commit_failure_respects_rework_budget(harness):
    h = harness
    install_hook(h.hooks, "pre-commit", "echo 'reject staged content' >&2\nexit 1")
    task, wt = start_round(h, enqueue(h, auto_review=False, review_policy={"max_auto_rework": 0}))
    (wt / "result.txt").write_text("result\n")
    waiting = run_gate(h, task)
    assert waiting["status"] == "waiting_for_approval" and waiting["rework_count"] == 0
    assert "已达上限" in waiting["approval"]["escalation_reason"]


def test_repeated_snapshot_and_manual_override_after_reload(harness, tmp_path):
    h = harness
    install_hook(h.hooks, "commit-msg", "grep -q '^fix: ' \"$1\" || { echo 'fix prefix required' >&2; exit 1; }")
    task, wt = start_round(h, enqueue(h, "invalid", auto_review=False, review_policy={"max_auto_rework": 5}))
    (wt / "result.txt").write_text("result\n")
    tid = task["task_id"]
    first = run_gate(h, task)
    assert first["status"] == "queued" and first["rework_count"] == 1
    assert h.engine.mark_cli_running(tid)[0]
    failed = run_gate(h, task)
    assert failed["status"] == "waiting_for_approval" and failed["rework_count"] == 1
    evidence = [item["commit_preflight"] for item in failed["rounds"]]
    assert evidence[0]["snapshot_tree"] == evidence[1]["snapshot_tree"]
    assert "连续两轮" in failed["approval"]["escalation_reason"]
    assert "调整 Squash 提交主题" in failed["approval"]["escalation_reason"]

    reloaded = TaskEngine(mode="test", state_file=h.engine.state_file)
    assert reloaded.get_task(tid)["rounds"] == failed["rounds"]
    dispatcher = CliTaskDispatcher(reloaded, tmp_path / "unused-worktrees")
    aid = failed["approval"]["approval_id"]
    try:
        for decision, trusted, subject in [("approve", False, "fix: attempt"), ("rework", True, "fix: attempt"),
                                            ("approve", True, "fix: attempt\nsecond line")]:
            ok, _ = dispatcher.resolve_approval(tid, aid, decision, "test", trusted, commit_subject=subject)
            assert not ok
        ok, merged = dispatcher.resolve_approval(tid, aid, "approve", "mcp_app_ui", True, commit_subject="  fix: approved  ")
        assert ok, merged
    finally:
        dispatcher.shutdown()
    assert git(h.target, "log", "-1", "--format=%s") == "fix: approved"
    saved = TaskEngine(mode="test", state_file=h.engine.state_file).get_task(tid)
    assert saved["approval"]["commit_subject"] == "fix: approved"
    assert saved["label"] == "invalid" and not wt.exists()


@pytest.mark.parametrize("stop", ["timeout", "cancel"])
def test_preflight_stops_process_group_and_prunes_worktree(harness, tmp_path, stop):
    h = harness
    task, wt = start_round(h, enqueue(h))
    (wt / "result.txt").write_text("result\n")
    state = tmp_path / "child"
    install_hook(h.hooks, "pre-commit", f'''
sleep 30 &
printf '%s\\n%s\\n' "$!" "$PWD" > {shlex.quote(str(state))}
wait
''')
    before = git(h.target, "worktree", "list", "--porcelain")
    cancellation = threading.Event()
    observed = []
    failure = []
    changes = changes_for(task)

    def run():
        try:
            observed.append(WorktreeManager.preflight_commit(
                task, changes, timeout_sec=1 if stop == "timeout" else 5, cancelled=cancellation.is_set,
            ))
        except Exception as exc:
            failure.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        end = time.monotonic() + 3
        while not state.exists() and time.monotonic() < end:
            time.sleep(0.01)
        assert state.exists()
        lock = WorktreeManager._repo_lock(h.target)
        assert lock.acquire(timeout=0.25)
        lock.release()
        if stop == "cancel":
            cancellation.set()
        thread.join(4)
        assert not thread.is_alive() and not failure
    finally:
        cancellation.set()
        thread.join(6)
    result, = observed
    hook, = result["results"]
    assert hook["timed_out"] is (stop == "timeout")
    assert hook["cancelled"] is (stop == "cancel")
    pid, preflight_worktree = state.read_text().splitlines()
    stat = Path(f"/proc/{pid}/stat")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            process_state = stat.read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            break
        if process_state == "Z":
            break
        time.sleep(0.01)
    else:
        pytest.fail(f"Commit preflight left child {pid} running")
    assert not Path(preflight_worktree).exists()
    assert git(h.target, "worktree", "list", "--porcelain") == before


def memory_request(h, method, path, *, payload=None, form=False):
    state = daemon.DaemonState(h.engine, h.dispatcher, Mock(), "127.0.0.1", 18923)
    handler = object.__new__(daemon.make_handler(state))
    body = (urlencode(payload) if form else json.dumps(payload)).encode() if payload is not None else b""
    handler.path = path
    handler.headers = {"Content-Length": str(len(body)), "X-Approval-Token": state.approval_token}
    handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
    status = []
    handler.send_response = lambda code, *_: status.append(int(code))
    handler.send_header = handler.end_headers = Mock()
    getattr(handler, f"do_{method}")()
    return status[0], handler.wfile.getvalue().decode()


@pytest.mark.parametrize("form", [False, True])
def test_daemon_approval_routes_accept_single_line_override(harness, monkeypatch, form):
    h = harness
    task, wt = start_round(h, enqueue(h, "label", auto_review=False))
    (wt / "result.txt").write_text("result\n")
    task = run_gate(h, task)
    aid = task["approval"]["approval_id"]
    code, page = memory_request(h, "GET", "/approve?" + urlencode({"task_id": task["task_id"], "approval_id": aid}))
    assert code == 200 and '<script id="ajia-web-bootstrap" type="application/json">' in page
    bootstrap = json.loads(
        page.split('<script id="ajia-web-bootstrap" type="application/json">', 1)[1].split('</script>', 1)[0]
    )
    assert bootstrap["approval"]["commit_subject"] == "label"
    if form:
        monkeypatch.setattr(daemon, "WEB_DIR", h.target / "no-web-bundle")
        code, fallback_page = memory_request(h, "GET", "/approve?" + urlencode({"task_id": task["task_id"], "approval_id": aid}))
        assert code == 200 and 'name="commit_subject" value="label"' in fallback_page
    url = "/approve-form" if form else "/api/approve"
    fields = {"task_id": task["task_id"], "approval_id": aid, "decision": "approve"}
    status, body = memory_request(h, "POST", url, payload=fields | {"commit_subject": "bad\rsubject"}, form=form)
    assert status == 400 and "单行" in body
    status, body = memory_request(h, "POST", url, payload=fields | {"commit_subject": "fix: from daemon"}, form=form)
    assert status == 200, body
    assert git(h.target, "log", "-1", "--format=%s") == "fix: from daemon"


def test_late_hook_failure_keeps_approval_and_recovers_with_reason(harness, monkeypatch):
    h = harness
    task, wt = start_round(h, enqueue(h, auto_review=False))
    (wt / "result.txt").write_text("result\n")
    task = run_gate(h, task)
    tid, aid = task["task_id"], task["approval"]["approval_id"]
    # The approval predates the hook. An unsuccessful merge must keep the same snapshot and approval.
    install_hook(h.hooks, "commit-msg", "echo 'late hook needs a change' >&2\nexit 1")
    fields = {"task_id": tid, "approval_id": aid}
    code, page = memory_request(h, "POST", "/approve-form", payload=fields | {"decision": "approve"}, form=True)
    assert code == 400 and "带失败原因打回返工" in page and "late hook needs a change" in page
    assert wt.exists() and git(h.target, "rev-list", "--count", "HEAD") == "1"
    h.engine = TaskEngine(mode="test", state_file=h.engine.state_file)
    reload = h.engine.get_task(tid)
    assert reload["approval"]["approval_id"] == aid
    assert reload["approval"]["snapshot"] == task["approval"]["snapshot"]
    failure = reload["merge_error"]
    assert "late hook needs a change" in failure
    code, response = memory_request(h, "GET", "/api/approve?" + urlencode(fields))
    assert code == 200 and json.loads(response)["task"]["merge_error"] == failure

    h.dispatcher.shutdown()
    h.dispatcher = CliTaskDispatcher(h.engine, h.dispatcher.worktree_root)
    monkeypatch.setattr(h.dispatcher, "poll_and_dispatch", Mock())
    try:
        code, page = memory_request(h, "GET", "/approve?" + urlencode(fields))
        assert code == 200 and "late hook needs a change" in page
        monkeypatch.setattr(daemon, "WEB_DIR", h.target / "no-web-bundle")
        code, fallback_page = memory_request(h, "GET", "/approve?" + urlencode(fields))
        assert code == 200 and "带失败原因打回返工" in fallback_page and "late hook needs a change" in fallback_page
        code, _ = memory_request(h, "POST", "/approve-form", payload=fields | {
            "decision": "rework", "steer_note": "请修复合入失败的原因。\n" + failure,
        }, form=True)
        assert code == 200
        queued = h.engine.get_task(tid)
        assert queued["status"] == "queued" and wt.exists()
        assert "late hook needs a change" in queued["steering_messages"][-1]["instruction"]
    finally:
        h.dispatcher.shutdown()


@pytest.mark.parametrize("mode", ["a", "b"])
def test_mcp_app_approval_subject_in_memory(harness, tmp_path, monkeypatch, mode):
    h = harness
    task, wt = start_round(h, enqueue(h, auto_review=False))
    (wt / "result.txt").write_text("result\n")
    task = run_gate(h, task)
    approval = {"task_id": task["task_id"], "approval_id": task["approval"]["approval_id"], "decision": "approve"}
    if mode == "a":
        monkeypatch.setattr(server, "TaskEngine", lambda **_: h.engine)
        monkeypatch.setattr(server, "CliTaskDispatcher", lambda **_: h.dispatcher)
    monkeypatch.setattr(server.signal, "signal", Mock())

    def http(method, url, payload, headers=None):
        assert method == "POST" and url == "http://memory/api/approve"
        assert payload["source"] == "mcp_app_ui"
        code, body = memory_request(h, method, "/api/approve", payload=payload)
        return code, json.loads(body)

    monkeypatch.setattr(server, "_http_json", http)

    async def run_sync(function, *args):
        return function(*args)

    @asynccontextmanager
    async def streams(*_):
        yield None, None

    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
    monkeypatch.setattr(server, "stdio_server", streams)
    monkeypatch.setattr(server, "logged_stdio_streams", streams)

    class MemoryServer:
        def __init__(self, **handlers):
            self.call = handlers["on_call_tool"]
            self.list = handlers["on_list_tools"]

        def create_initialization_options(self, **_):
            return None

        async def run(self, *_):
            ctx = SimpleNamespace(request_id="approve-test", meta=None)
            tools = (await self.list(ctx, None)).tools
            tool = next(t for t in tools if t.name == "app_resolve_approval")
            assert tool.meta == {"ui": {"visibility": ["app"]}}
            assert "commit_subject" in tool.input_schema["properties"]

            async def approve(subject, **protocol):
                return await self.call(ctx, types.CallToolRequestParams(
                    name=tool.name, arguments=approval | {"commit_subject": subject} | protocol,
                ))

            for old in ({}, {"protocol_version": 1}, {"protocol_version": True}, {"protocol_version": "2"}):
                stale = await approve("fix: from app", **old)
                assert stale.is_error and "刷新 Ajia Harness 侧边栏" in stale.structured_content["error"]
            assert (await approve("bad\nsubject", protocol_version=2)).is_error
            result = await approve("fix: from app", protocol_version=2)
            assert not result.is_error and result.structured_content["task"]["approval"]["commit_subject"] == "fix: from app"

    monkeypatch.setattr(server, "Server", MemoryServer)
    assert anyio.run(server.run_server, mode, "http://memory", tmp_path / "mcp-logs") == 0
    assert git(h.target, "log", "-1", "--format=%s") == "fix: from app"


def test_host_verification_changed_snapshot_is_checked_before_reviewer(harness, monkeypatch):
    h = harness
    task, wt = start_round(h, enqueue(h, auto_review=True, verify_commands=[["verify"]]))
    (wt / "result.txt").write_text("valid\n")
    install_hook(h.hooks, "pre-commit", "git show :result.txt | grep -qx valid")
    monkeypatch.setattr(cli_orchestrator, "resolve_verify_commands", lambda *_: [["verify"]])

    def mutate(*_args, **_kwargs):
        (wt / "result.txt").write_text("invalid\n")
        return {"all_passed": True}

    reviewer = Mock(side_effect=AssertionError("uncommittable snapshot reached Reviewer"))
    monkeypatch.setattr(cli_orchestrator, "run_host_verifications", mutate)
    monkeypatch.setattr(cli_orchestrator, "resolve_cli_spec", reviewer)
    queued = run_gate(h, task)
    reviewer.assert_not_called()
    assert queued["status"] == "queued"
    assert queued["rounds"][0]["commit_preflight"]["snapshot_tree"] == changes_for(task)["snapshot"][1]
    completed = [event for event in queued["events"] if event["event_type"] == "commit_preflight_completed"]
    assert [event["data"]["all_passed"] for event in completed] == [True, False]
