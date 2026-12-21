"""Incremental checks with real subprocesses and Git worktrees, without sockets."""

import json
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness.cli_orchestrator import CliTaskDispatcher
from ajia_harness.cli_spec import resolve_cli_spec
from ajia_harness.review_policy import (
    evaluate_review_policy,
    load_trusted_prechecks,
    match_precheck_files,
    precheck_path_matches,
    run_incremental_prechecks,
)
from ajia_harness.task_engine import TaskEngine
from ajia_harness.worktree_manager import WorktreeManager


def rule(name="syntax", **overrides):
    return {
        "name": name,
        "match": ["*.py"],
        "command": [
            sys.executable, "-c",
            "import sys; from pathlib import Path; "
            "[compile(Path(f).read_bytes(), f, 'exec') for f in sys.argv[1:]]",
            "{files}",
        ],
        "timeout_sec": 5,
        "on_fail": "auto_rework",
    } | overrides


def test_matches_files_relative_to_worktree(tmp_path):
    existing = ["root.py", "pkg/a.py", "pkg/deep/b.py", "else/pkg/c.py", "deleted.py", "pkg/readme.md"]
    for name in existing:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    changes = existing + ["missing.py", "pkg/a.py"]
    deleted = ["deleted.py"]

    assert match_precheck_files(["*.py"], changes, deleted, tmp_path) == existing[:4]
    assert match_precheck_files(["pkg/*.py"], changes, deleted, tmp_path) == ["pkg/a.py"]
    assert match_precheck_files(["pkg/**/*.py"], changes, deleted, tmp_path) == existing[1:3]
    assert match_precheck_files(["pkg/"], changes, deleted, tmp_path) == [*existing[1:3], "pkg/readme.md"]
    started = []
    result = run_incremental_prechecks(
        [rule()], ["deleted.py", "missing.py", "pkg/readme.md"], deleted, tmp_path, on_start=started.append,
    )
    assert result is None and not started


@pytest.mark.parametrize("pattern,expected", [
    ("*.py", {"a.py", "pkg/a.py", "pkg/sub/b.py", "else/pkg/a.py"}),
    ("pkg/*.py", {"pkg/a.py"}),
    ("pkg/", {"pkg/a.py", "pkg/sub/b.py", "pkg/.hidden"}),
    ("pkg/**/[ab].p?", {"pkg/a.py", "pkg/sub/b.py"}),
    ("**/pkg/**/a.py", {"pkg/a.py", "else/pkg/a.py"}),
    ("**/*.py", {"a.py", "pkg/a.py", "pkg/sub/b.py", "else/pkg/a.py"}),
    ("PKG/**", set()),
])
def test_precheck_globs_across_python_versions(monkeypatch, pattern, expected):
    paths = ["a.py", "pkg", "pkg/a.py", "pkg/sub/b.py", "pkg/.hidden", "else/pkg/a.py",
             "/pkg/a.py", "../pkg/a.py", "pkg/../a.py"]
    assert {path for path in paths if precheck_path_matches([pattern], path)} == expected
    # Exercise Python 3.11/3.12 behavior even when running on a newer interpreter.
    monkeypatch.setattr(PurePosixPath, "full_match", None, raising=False)
    assert {path for path in paths if precheck_path_matches([pattern], path)} == expected


@pytest.mark.parametrize("number,passed", [("NaN", False), ("Infinity", False), ("-Infinity", False), ("1.5", True)])
def test_repository_json_syntax_rule_rejects_nonstandard_constants(tmp_path, number, passed):
    config = Path(__file__).resolve().parents[1] / "agents.example.json"
    repo = next(key for key, rules in json.loads(config.read_text())["repo_prechecks"].items()
                if any(r["name"] == "json-syntax" for r in rules))
    syntax, = [r for r in load_trusted_prechecks(repo, roles_file=config) if r["name"] == "json-syntax"]
    (tmp_path / "value.json").write_text('{"n":' + number + '}')
    result = run_incremental_prechecks([syntax], ["value.json"], [], tmp_path)
    assert result["all_passed"] is passed
    assert result["action"] == ("pass" if passed else "auto_rework")
    if not passed:
        assert f"Invalid JSON constant: {number}" in result["results"][0]["output_tail"]


def test_files_expand_as_literal_argv_and_no_placeholder_runs_once(tmp_path):
    names = ["pkg/a space.py", "a; echo pwned.py", "-option.py"]
    (tmp_path / "pkg").mkdir()
    for name in names:
        (tmp_path / name).touch()
    print_args = [sys.executable, "-c", "import json, sys; print(json.dumps(sys.argv[1:]))"]
    result = run_incremental_prechecks([
        rule("expand", command=[*print_args, "before", "{files}", "after"]),
        rule("once", command=print_args),
    ], names, [], tmp_path)
    expanded, once = result["results"]
    expected = ["before", *names[:2], "./-option.py", "after"]
    assert result["action"] == "pass"
    assert result["all_passed"] and result["passed_count"] == result["total"] == 2
    assert expanded["matched_files"] == names
    assert expanded["command"] == [*print_args, *expected]
    assert json.loads(expanded["output_tail"]) == expected
    assert once["command"] == print_args
    assert once["output_tail"] == "[]\n"


@pytest.mark.parametrize(("actions", "expected"), [
    (["warn"], "warn"),
    (["auto_rework", "warn"], "auto_rework"),
    (["auto_rework", "escalate", "warn"], "escalate"),
])
def test_failure_priority_and_output_tail(tmp_path, actions, expected):
    (tmp_path / "a.py").touch()
    command = [sys.executable, "-c", "print('x' * 5000 + ' diagnostic'); raise SystemExit(7)"]
    result = run_incremental_prechecks([
        rule(action, command=command, on_fail=action) for action in actions
    ], ["a.py"], [], tmp_path)
    assert not result["all_passed"]
    assert result["action"] == expected
    assert result["total"] == result["failed_count"] == len(actions)
    assert result["passed_count"] == 0
    for item in result["results"]:
        assert item["returncode"] == 7
        assert len(item["output_tail"]) == 4000
        assert item["output_tail"].endswith("diagnostic\n")

    if expected in {"auto_rework", "escalate"}:
        key = "rework_instruction" if expected == "auto_rework" else "escalation_reason"
        assert expected in result[key]
        assert "a.py" in result[key] and "diagnostic" in result[key]
        assert "x" * 1001 not in result[key]


@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancel"])
def test_stops_process_group_even_after_parent_exits(tmp_path, cancel):
    (tmp_path / "a.py").touch()
    ready = tmp_path / "child.pid"
    script = (
        "import subprocess, sys; "
        "from pathlib import Path; "
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)']); "
        "print(child.pid, flush=True); Path(sys.argv[1]).write_text(str(child.pid))"
    )
    started, finished = [], []
    result = run_incremental_prechecks([
        rule(command=[sys.executable, "-c", script, str(ready)], timeout_sec=1),
        rule("later"),
    ], ["a.py"], [], tmp_path, cancelled=lambda: cancel and ready.exists(),
       on_start=started.append, on_finish=finished.append)
    item = result["results"][0]
    assert item["timed_out"] is not cancel and item["cancelled"] is cancel
    assert item["duration_sec"] < 5
    assert not item["passed"] and started == finished
    assert result["total"] == (1 if cancel else 2)
    assert all(proc.poll() is not None for proc in finished)

    pid = int(item["output_tail"].strip())
    stat = Path(f"/proc/{pid}/stat")
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        try:
            if stat.read_text().rsplit(") ", 1)[1].startswith("Z "):
                break  # The OS may briefly retain an exited process until it is reaped.
        except (FileNotFoundError, ProcessLookupError):
            break
        time.sleep(0.01)
    else:
        pytest.fail(f"Precheck left child {pid} running")


def test_loads_only_trusted_top_level_rules_in_order(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    config = tmp_path / "agents.json"
    default_rule = rule("global")
    default_rule.pop("timeout_sec")
    default_rule.pop("on_fail")
    config.write_text(json.dumps({
        "prechecks": [default_rule],
        "repo_prechecks": {
            str(alias): [rule("alias")],
            str(repo) + "/../repo": [rule("canonical")],
            str(tmp_path / "other"): [rule("irrelevant")],
        },
        "review_policy": {"prechecks": [rule("nested")]},
        "roles": {"coder": {"prechecks": [rule("role")]}},
    }))
    monkeypatch.setenv("CLI_ROLES_FILE", str(config))

    rules = load_trusted_prechecks(str(repo))
    assert [item["name"] for item in rules] == ["global", "alias", "canonical"]
    assert rules[0]["timeout_sec"] == 30
    assert rules[0]["on_fail"] == "auto_rework"
    assert load_trusted_prechecks(str(alias), roles_file=config) == rules


@pytest.mark.parametrize(("field", "value"), [
    ("name", ""),
    ("match", "*.py"),
    ("match", []),
    ("match", [" "]),
    ("match", [False]),
    ("command", "echo should-not-run"),
    ("command", []),
    ("command", ["python", 42]),
    ("command", ["{files}"]),
    ("timeout_sec", 0),
    ("timeout_sec", 121),
    ("timeout_sec", True),
    ("timeout_sec", "15"),
    ("on_fail", "ignore"),
])
def test_rejects_invalid_rules(tmp_path, field, value):
    config = tmp_path / "agents.json"
    config.write_text(json.dumps({"prechecks": [rule() | {field: value}]}))
    with pytest.raises(ValueError, match=field):
        load_trusted_prechecks(str(tmp_path), roles_file=config)


@pytest.mark.parametrize("field", ["prechecks", "repo_prechecks"])
def test_mcp_cannot_inject_rules(tmp_path, field):
    ok, error = resolve_cli_spec(
        "test", str(tmp_path), sandbox="workspace-write",
        review_policy={field: None},
    )
    assert not ok
    assert field in error and "trusted agents.json" in error


def test_policy_checks_paths_before_precheck_and_precheck_before_verdict():
    prechecks = {"action": "auto_rework", "rework_instruction": "syntax error"}
    blocked = evaluate_review_policy(None, {"changed_files": ["agents.json"]}, 0, {}, prechecks=prechecks)
    assert blocked["decision"] == "escalated"
    assert "受保护路径" in blocked["escalation_reason"]
    reviewed = evaluate_review_policy(
        {"verdict": "approve", "rework_instruction": "AI instruction"},
        {"changed_files": ["a.py"]}, 0, {}, prechecks=prechecks,
    )
    assert reviewed["decision"] == "auto_rework"
    assert reviewed["rework_instruction"] == "syntax error"
    assert reviewed["prechecks"] == prechecks


@pytest.fixture
def harness(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)

    git("init", "-b", "main")
    git("config", "user.name", "Precheck test")
    git("config", "user.email", "test@example.com")
    git("commit", "--allow-empty", "-m", "base")

    config = tmp_path / "agents.json"
    monkeypatch.setenv("CLI_ROLES_FILE", str(config))
    engine = TaskEngine("test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees")
    trace = tmp_path / "verified"
    verify = [sys.executable, "-c", "from pathlib import Path; import sys; Path(sys.argv[1]).touch()", str(trace)]

    def start(*, on_fail="auto_rework", limit=2, auto_review=True, rules=None, verify_commands=None, **task_options):
        commands = [verify] if verify_commands is None else verify_commands
        config.write_text(json.dumps({
            "roles": {"reviewer": {"agent": "codex"}},
            "review_policy": {"verify_commands": commands},
            "repo_prechecks": {str(repo): [rule(on_fail=on_fail)] if rules is None else rules},
        }))
        return engine.start_cli_task(
            "Implement change", str(repo), sandbox="workspace-write", auto_review=auto_review,
            review_policy={"max_auto_rework": limit}, verify_commands=commands, **task_options,
        )["task_id"]

    try:
        yield repo, engine, dispatcher, trace, start
    finally:
        dispatcher.shutdown()


APPROVE = json.dumps({
    "verdict": "approve", "risk_level": "low", "tests_passed": True,
    "summary": "OK", "rework_instruction": "", "escalation_reason": "",
})


def event_types(task):
    return [event["event_type"] for event in task["events"]]


@pytest.mark.parametrize("initial", ["valid-json", "unmatched", "empty"])
def test_verification_writes_broken_json_and_blocks_merge(harness, monkeypatch, initial):
    repo, engine, dispatcher, _, start = harness
    json_rule = rule("json-syntax", match=["*.json"], command=[
        sys.executable, "-c", "import json, pathlib, sys; [json.loads(pathlib.Path(p).read_text()) for p in sys.argv[1:]]",
        "{files}",
    ])
    verify = [sys.executable, "-c", "from pathlib import Path; Path('data.json').write_text('{')"]
    tid = start(limit=0, rules=[json_rule], verify_commands=[verify])
    base = subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"])
    approve_review = Mock(return_value=APPROVE)
    preflight = Mock(wraps=WorktreeManager.preflight_commit)
    monkeypatch.setattr(WorktreeManager, "preflight_commit", preflight)

    def execute(_tid, _cmd, cwd, _timeout, *, reviewer=False):
        if reviewer:
            return approve_review()
        if initial == "valid-json":
            (Path(cwd) / "data.json").write_text('{"ok": true}')
        elif initial == "unmatched":
            (Path(cwd) / "notes.txt").write_text("notes")
        return "done"

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    dispatcher._run_task(tid)
    task = engine.get_task(tid)
    assert task["status"] == "waiting_for_approval" and task["ai_review"]["decision"] == "escalated"
    round_, = task["rounds"]
    assert round_["host_verification"]["all_passed"] is True
    assert round_["host_verification"]["snapshot_matches"] is False
    assert round_["completion_evidence"]["host_verified"] is None
    checks = round_["prechecks"]
    assert not checks["all_passed"] and checks["results"][0]["matched_files"] == ["data.json"]
    assert checks["snapshot_tree"] == task["approval"]["snapshot"][1] == round_["snapshot"][1]
    checked = [event["data"] for event in task["events"] if event["event_type"] == "precheck_completed"]
    assert [item["all_passed"] for item in checked] == ([True, False] if initial == "valid-json" else [False])
    assert len({item["snapshot_tree"] for item in checked}) == len(checked)
    assert checked[-1]["snapshot_tree"] == checks["snapshot_tree"]
    assert preflight.call_count == (0 if initial == "empty" else 1)
    assert all(call.args[1]["snapshot"][1] != checks["snapshot_tree"] for call in preflight.call_args_list)
    approve_review.assert_not_called()
    assert (Path(task["worktree_path"]) / "data.json").read_text() == "{"
    assert not (repo / "data.json").exists()
    assert subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"]) == base


@pytest.mark.parametrize("still_matches", [True, False], ids=["still-matches", "no-longer-matches"])
def test_verification_changes_replace_previous_precheck_evidence(harness, monkeypatch, still_matches):
    repo, engine, dispatcher, _, start = harness
    edit = "write_text('pass  # verified')" if still_matches else "rename('result.txt')"
    verify = [sys.executable, "-c", f"from pathlib import Path; Path('app.py').{edit}"]
    tid = start(verify_commands=[verify])
    preflight = Mock(wraps=WorktreeManager.preflight_commit)
    monkeypatch.setattr(WorktreeManager, "preflight_commit", preflight)

    def execute(_tid, _cmd, cwd, _timeout, *, reviewer=False):
        if reviewer:
            return APPROVE
        (Path(cwd) / "app.py").write_text("pass")

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    dispatcher._run_task(tid)
    task = engine.get_task(tid)
    assert task["status"] == "waiting_for_approval" and task["ai_review"]["decision"] == "escalated"
    assert "宿主机验证快照已过期" in task["approval"]["escalation_reason"]
    before, after = [call.args[1]["snapshot"][1] for call in preflight.call_args_list]
    assert before != after and after == task["approval"]["snapshot"][1]
    round_, = task["rounds"]
    assert not round_["host_verification"]["snapshot_matches"]
    assert round_["completion_evidence"]["host_verified"] is None
    events = [e["data"]["snapshot_tree"] for e in task["events"] if e["event_type"] == "precheck_completed"]
    if still_matches:
        assert events == [before, after]
        assert round_["prechecks"]["snapshot_tree"] == task["ai_review"]["prechecks"]["snapshot_tree"] == after
    else:
        assert events == [before]
        assert "prechecks" not in round_ and "prechecks" not in task["ai_review"]


def test_precheck_writing_its_own_input_escalates(harness, monkeypatch):
    repo, engine, dispatcher, trace, start = harness
    tid = start(rules=[rule(command=[sys.executable, "-c", "from pathlib import Path; Path('app.py').write_text('(')"])])

    def execute(_tid, _cmd, cwd, _timeout, *, reviewer=False):
        assert not reviewer
        (Path(cwd) / "app.py").write_text("pass")

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    dispatcher._run_task(tid)
    task = engine.get_task(tid)
    review = task["ai_review"]
    assert review["prechecks"]["snapshot_tree"] != task["approval"]["snapshot"][1]
    assert review["decision"] == "escalated" and "预检快照已过期" in review["escalation_reason"]
    assert not trace.exists() and not (repo / "app.py").exists()


def test_policy_rejects_approved_verdict_with_expired_precheck():
    review = evaluate_review_policy(json.loads(APPROVE), {"changed_files": ["app.py"], "snapshot": ("head", "new")},
                                    0, {}, prechecks={"action": "pass", "snapshot_tree": "old"})
    assert review["decision"] == "escalated" and "预检快照已过期" in review["escalation_reason"]


def test_precheck_short_circuit_reworks_then_verifies_and_merges(harness, monkeypatch):
    repo, engine, dispatcher, trace, start = harness
    task_id = start()
    calls = []
    verify_phases = []
    register = dispatcher._register_verification

    def register_process(tid, proc):
        verify_phases.append(engine.get_task(tid)["live_activity"]["phase"])
        register(tid, proc)

    def execute(tid, cmd, cwd, timeout_sec, *, reviewer=False):
        task = engine.get_task(tid)
        if reviewer:
            assert trace.exists()
            assert task["active_round_prechecks"]["action"] == "pass"
            assert "增量静态预检结果" in cmd[-1]
            calls.append("reviewer")
            return APPROVE
        path = Path(cwd) / "pkg" / "app.py"
        path.parent.mkdir(exist_ok=True)
        if task["rework_count"] == 0:
            path.write_text("def broken(:\n")
            calls.append("coder 1")
        else:
            assert not trace.exists()
            assert all(text in cmd[-1] for text in ("syntax", "pkg/app.py", "SyntaxError"))
            path.write_text("answer = 42\n")
            calls.append("coder 2")
        return "Coder finished"

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    monkeypatch.setattr(dispatcher, "_register_verification", register_process)
    assert dispatcher.poll_and_dispatch() == 1
    ok, waited = engine.wait_for_task(task_id, timeout_sec=10)
    assert ok and not waited["timed_out"], waited
    final = waited["task"]
    assert final["status"] == "completed", final.get("error")
    assert calls == ["coder 1", "coder 2", "reviewer"]
    assert verify_phases == ["prechecking", "prechecking", "verifying"]
    first_round, second_round = final["rounds"]
    first_check = first_round["prechecks"]
    assert first_round["outcome"] == "auto_rework" and first_round["host_verification"] is None
    assert first_check["action"] == "auto_rework"
    assert first_check["results"][0]["matched_files"] == ["pkg/app.py"]
    assert first_round["ai_review"]["prechecks"] == first_check
    assert second_round["prechecks"]["action"] == "pass"
    assert second_round["host_verification"]["all_passed"]
    assert (repo / "pkg" / "app.py").read_text() == "answer = 42\n"
    events = event_types(final)
    pipeline = {"precheck_started", "precheck_completed", "host_verify_started", "ai_auto_rework"}
    assert [event for event in events if event in pipeline] == [
        "precheck_started", "precheck_completed", "ai_auto_rework",
        "precheck_started", "precheck_completed", "host_verify_started",
    ]
    reloaded = TaskEngine("test", state_file=engine.state_file).get_task(task_id)
    assert reloaded["rounds"] == final["rounds"]


@pytest.mark.parametrize(("on_fail", "auto_review", "limit", "reason", "reworks"), [
    ("auto_rework", True, 1, "自动返工次数已达上限", 1),
    ("auto_rework", False, 2, "自动审查已关闭", 0),
    ("escalate", True, 2, "增量静态预检要求人工处理", 0),
    ("escalate", False, 2, "增量静态预检要求人工处理", 0),
])
def test_blocking_precheck_escalations(harness, monkeypatch, on_fail, auto_review, limit, reason, reworks):
    _, engine, dispatcher, trace, start = harness
    task_id = start(on_fail=on_fail, auto_review=auto_review, limit=limit)

    def execute(tid, cmd, cwd, timeout_sec, *, reviewer=False):
        assert not reviewer
        (Path(cwd) / "app.py").write_text("def broken(:\n")

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    monkeypatch.setattr(dispatcher, "poll_and_dispatch", lambda: 0)
    for _ in range(reworks + 1):
        dispatcher._run_task(task_id)
    task = engine.get_task(task_id)
    assert task["status"] == "waiting_for_approval"
    assert task["rework_count"] == reworks
    assert len(task["rounds"]) == reworks + 1
    assert all(round_["prechecks"]["action"] == on_fail for round_ in task["rounds"])
    assert task["ai_review"]["decision"] == "escalated"
    escalation = task["approval"]["escalation_reason"]
    assert all(text in escalation for text in (reason, "app.py", "SyntaxError"))
    assert not trace.exists()
    assert "host_verify_started" not in event_types(task)


@pytest.mark.parametrize("auto_review", [True, False])
def test_warn_keeps_later_stages_eligible_after_hook(harness, monkeypatch, auto_review):
    _, engine, dispatcher, trace, start = harness
    task_id = start(on_fail="warn", auto_review=auto_review)
    reviewer_calls = []

    def add_bad_file(task):
        (Path(task["worktree_path"]) / "hook.py").write_text("def broken(:\n")

    def execute(tid, cmd, cwd, timeout_sec, *, reviewer=False):
        if reviewer:
            assert trace.exists()
            assert all(text in cmd[-1] for text in ("增量静态预检结果", "warn", "hook.py", "SyntaxError"))
            reviewer_calls.append(tid)
            return APPROVE
        (Path(cwd) / "changed.txt").write_text("Coder output")

    dispatcher.hook_runner.register("on_before_review", add_bad_file)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    dispatcher._run_task(task_id)
    task = engine.get_task(task_id)
    events = event_types(task)
    assert events.index("hook_completed") < events.index("precheck_started") < events.index("host_verify_started")
    assert task["rounds"][0]["prechecks"]["results"][0]["matched_files"] == ["hook.py"]
    assert task["rounds"][0]["prechecks"]["action"] == "warn"
    assert task["status"] == ("completed" if auto_review else "waiting_for_approval")
    assert reviewer_calls == ([task_id] if auto_review else [])
    assert trace.exists()


def test_hook_added_protected_file_skips_prechecks(harness, monkeypatch):
    _, engine, dispatcher, trace, start = harness
    task_id = start()

    def add_protected_file(task):
        path = Path(task["worktree_path"]) / "ajia_harness/review_policy.py"
        path.parent.mkdir(exist_ok=True)
        path.write_text("invalid (")

    dispatcher.hook_runner.register("on_before_review", add_protected_file)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", lambda *args: None)
    dispatcher._run_task(task_id)
    task = engine.get_task(task_id)
    assert task["status"] == "waiting_for_approval"
    assert "受保护路径" in task["ai_review"]["escalation_reason"]
    assert "precheck_started" not in event_types(task)
    assert "prechecks" not in task["rounds"][0]
    assert not trace.exists()
