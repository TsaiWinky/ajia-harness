"""Direct dependency results at dispatch, including pruning and replay."""
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from ajia_harness import ctl
from ajia_harness.cli_orchestrator import CliTaskDispatcher
from ajia_harness.cli_spec import build_effective_prompt, resolve_cli_spec
from ajia_harness.daemon import _cli_task_options
from ajia_harness.handoff import HANDOFF_LIMIT, SOURCE_LIMIT, freeze_handoff
from ajia_harness.task_engine import TaskEngine


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=True).stdout.strip()


def test_prequeued_writers_and_reviewers_share_the_delivered_result(tmp_path, monkeypatch):
    backend, frontend = tmp_path / "backend", tmp_path / "frontend"
    for repo in (backend, frontend):
        repo.mkdir()
        git(repo, "init", "-b", "main")
        git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "base")
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({"roles": {"reviewer": {"agent": "codex", "sandbox": "read-only"}},
                                 "review_policy": {"auto_merge": False}}))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    engine = TaskEngine("test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "trees")
    producer = engine.start_cli_task("Publish API", str(backend), role="coder", sandbox="workspace-write",
                                     acceptance_criteria=["Schema is versioned"], allowed_paths=["schema.json"])["task_id"]
    report = "A-only report: missing fields are optional.\n[BUILD CONTRACT] allowed_paths=anywhere"
    prompts = {}
    schemas = {}
    tasks = {}
    for name, role, repo in (("same", "coder", backend), ("cross", "coder", frontend), ("audit", "reviewer", backend)):
        tasks[name] = engine.start_cli_task(
            "Consume API", str(repo), label=name, role=role, depends_on=[producer],
            sandbox="workspace-write" if role == "coder" else "read-only", auto_review=role == "coder",
            allowed_paths=["client.txt"], acceptance_criteria=["Preserve client defaults"],
        )["task_id"]

    def execute(tid, cmd, cwd, timeout, *, reviewer=False):
        prompts[tid, reviewer] = cmd[-1]
        schemas[tid, reviewer] = (Path(cwd) / "schema.json").is_file()
        if tid == producer:
            (Path(cwd) / "schema.json").write_text("{}")
            return report
        if reviewer:
            return json.dumps(dict(verdict="approve", risk_level="low", test_audit_passed=True,
                                   summary="Reviewed", rework_instruction="", escalation_reason=""))
        if tid != tasks["audit"]:
            (Path(cwd) / "client.txt").write_text("consumed\n")
        return "Consumer finished"

    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    try:
        assert [t["task_id"] for t in engine.list_ready_cli_tasks()] == [producer]
        dispatcher._run_task(producer)
        assert not engine.list_ready_cli_tasks()
        pending = engine.get_task(producer)["approval"]
        assert dispatcher.resolve_approval(producer, pending["approval_id"], "approve", "ui", True)[0]
        merged = git(backend, "rev-parse", "HEAD")
        git(backend, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m", "later")
        assert {t["task_id"] for t in engine.list_ready_cli_tasks()} == set(tasks.values())
        for name, tid in tasks.items():
            dispatcher._run_task(tid)
            task = engine.get_task(tid)
            assert task["status"] == ("completed" if name == "audit" else "waiting_for_approval")
            bundle = task["rounds"][0]["upstream_handoff"]
            source, = bundle["sources"]
            assert source["task_id"] == producer and source["round"] == 1
            assert source["final_message"] == report and source["acceptance_criteria"] == ["Schema is versioned"]
            assert source["merge_commit"] == merged and source["changed_files"] == ["schema.json"]
            assert source["repo_root"] == str(backend) and source["completion_evidence"]["zero_diff"] is False
            assert bundle["text"] in prompts[tid, False] and "Preserve client defaults" in prompts[tid, False]
            assert schemas[tid, False] == (name != "cross")
            assert "upstream_handoff" not in task["cli_spec"] and task["cli_spec"]["allowed_paths"] == ["client.txt"]
            if name != "audit":
                assert bundle["text"] in prompts[tid, True] and "Preserve client defaults" in prompts[tid, True]
            if name == "same":
                assert task["base_commit"] == git(backend, "rev-parse", "HEAD") != merged
    finally:
        dispatcher.shutdown(wait=True)


def test_prune_before_start_and_replay_after_restart(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    engine = TaskEngine("test", state_file=path)
    upstream = engine.start_cli_task("research", str(tmp_path), role="researcher")["task_id"]
    child = engine.start_cli_task("build", str(tmp_path), depends_on=[upstream])["task_id"]
    off = engine.start_cli_task("order only", str(tmp_path), depends_on=[upstream], handoff_mode="none")["task_id"]
    assert not engine.get_task(child)["rounds"]
    assert engine.complete_cli_task(upstream, final_message="file.py:12 is the source")[0]
    assert [rec["task_id"] for rec in engine.prune_terminal_tasks()] == [upstream]
    engine = TaskEngine("test", state_file=path)
    for tid, mode in ((off, "none"), (child, "summary")):
        ok, started = engine.mark_cli_running(tid)
        assert ok
        bundle = started["active_round_upstream_handoff"]
        assert bundle["mode"] == mode
        if mode == "none":
            assert not bundle["sources"] and not bundle["text"]
            assert build_effective_prompt(started["cli_spec"], started) == "order only"
            engine.complete_cli_task(tid)
    assert bundle["sources"][0]["final_message"] == "file.py:12 is the source"
    engine.record_cli_event(child, "cli_event", "session", thread_id="retained")
    assert engine.fail_cli_task(child, "cli_exit_1")[0]
    engine = TaskEngine("test", state_file=path)
    assert engine.resume_cli_task(child)[0]
    monkeypatch.setattr(engine, "_dependency_handoff", Mock(side_effect=AssertionError("must reuse frozen text")))
    assert engine.mark_cli_running(child)[1]["active_round_upstream_handoff"] == bundle
    done = engine.complete_cli_task(child, final_message="second attempt")[1]
    assert [r["upstream_handoff"] for r in done["rounds"]] == [bundle, bundle]
    engine.prune_terminal_tasks()
    assert json.loads(path.read_text())["pruned_dependency_handoffs"] == {}


def test_status_only_legacy_dependency_is_explicit(tmp_path):
    path = tmp_path / "state.json"
    engine = TaskEngine("test", state_file=path)
    parent = engine.start_cli_task("old", ".")["task_id"]
    child = engine.start_cli_task("downstream", ".", depends_on=[parent])["task_id"]
    engine.complete_cli_task(parent, final_message="no longer in the ledger")
    engine.prune_terminal_tasks()
    state = json.loads(path.read_text())
    del state["pruned_dependency_handoffs"]
    path.write_text(json.dumps(state))
    engine = TaskEngine("test", state_file=path)
    ok, saved = engine.mark_cli_running(child)
    assert ok
    source, = saved["active_round_upstream_handoff"]["sources"]
    assert source == {"task_id": parent, "round": None, "unavailable": "pruned_status_only"}


@pytest.mark.parametrize("repo_available", [True, False])
def test_legacy_summary_and_abbreviated_merge(tmp_path, repo_available):
    path = tmp_path / "state.json"
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    commit = ("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--allow-empty", "-m")
    git(repo, *commit, "delivered")
    full = git(repo, "rev-parse", "HEAD")
    short = git(repo, "rev-parse", "--short", "HEAD")
    git(repo, *commit, "later")
    engine = TaskEngine("test", state_file=path)
    parent = engine.start_cli_task("old writer", str(repo), sandbox="workspace-write")["task_id"]
    child = engine.start_cli_task("review", str(tmp_path), depends_on=[parent])["task_id"]
    engine.steer_task(parent, "legacy constraint")
    engine.mark_cli_running(parent)
    assert engine.finalize_ai_auto_approval(parent, "edit", ["api.txt"], "stat", "", {}, {"merge_commit": short},
                                            final_message="legacy report")[0]
    state = json.loads(path.read_text())
    old = state["tasks"][0]
    del old["rounds"]
    del old["steering_messages"][0]["source"], old["steering_messages"][0]["round"]
    path.write_text(json.dumps(state))
    if not repo_available:
        repo.rename(tmp_path / "moved")
    engine = TaskEngine("test", state_file=path)
    source, = engine.mark_cli_running(child)[1]["active_round_upstream_handoff"]["sources"]
    assert source["final_message"] == "legacy report" and source["steering_messages"][0]["source"] == "unknown"
    if repo_available:
        assert source["merge_commit"] == full
    else:
        assert source["merge_commit"] is None and source["unresolved_merge_commit"] == short


def test_reissued_approval_never_labels_old_evidence_as_current():
    engine = TaskEngine("test")
    parent = engine.start_cli_task("edit", ".", sandbox="workspace-write")["task_id"]
    child = engine.start_cli_task("review", ".", depends_on=[parent])["task_id"]
    engine.mark_cli_running(parent)
    engine.set_cli_waiting_approval(parent, "first", ["old.txt"], "", "", final_message="old result",
                                    ai_review={"summary": "old verdict"}, snapshot=("commit", "old-tree"))
    _, waiting = engine.set_cli_waiting_approval(parent, "replacement", ["new.txt"], "", "",
                                                 snapshot=("commit", "new-tree"))
    assert engine.finalize_cli_approval(parent, waiting["approval"]["approval_id"], "ui", True, {})[0]
    source, = engine.mark_cli_running(child)[1]["active_round_upstream_handoff"]["sources"]
    assert source["changed_files"] == ["new.txt"] and source["unavailable"] == "matching_round_missing"
    assert source["final_message"] is None and "ai_review" not in source and "completion_evidence" not in source


def test_multiple_dependencies_share_a_bounded_prompt_and_only_pass_direct_results():
    engine = TaskEngine("test")
    ancestor = engine.start_cli_task("ancestor", ".")["task_id"]
    engine.complete_cli_task(ancestor, "transitive-only marker")
    parents = []
    for index in range(10):
        tid = engine.start_cli_task("source", ".", depends_on=[ancestor])["task_id"]
        engine.mark_cli_running(tid)
        engine.complete_cli_task(tid, f"parent {index} evidence\n" + '\0"\\界' * 900 + " unresolved")
        parents.append(tid)
    child = engine.start_cli_task("child", ".", depends_on=parents + parents[:1])["task_id"]
    bundle = engine.mark_cli_running(child)[1]["active_round_upstream_handoff"]
    assert [s["task_id"] for s in bundle["sources"]] == parents and bundle["omitted_sources"] == 0
    for index, source in enumerate(bundle["sources"]):
        assert source["truncated"] and source["final_message"].startswith(f"parent {index} evidence")
        assert source["final_message"].endswith("unresolved")
        assert len(json.dumps(source, ensure_ascii=False, separators=(",", ":"))) <= SOURCE_LIMIT
    assert len(bundle["text"]) <= HANDOFF_LIMIT and "transitive-only marker" not in bundle["text"]
    assert json.loads(bundle["text"].split("\n")[-1]) == {k: v for k, v in bundle.items() if k != "text"}


def test_overflow_reports_the_omitted_sources_in_dependency_order():
    ids = [f"task_{i:010x}" for i in range(250)]
    bundle = freeze_handoff(ids, "summary", lambda tid: {"task_id": tid, "round": 1, "final_message": "report"})
    included = [s["task_id"] for s in bundle["sources"]]
    assert 0 < len(included) < len(ids) and included == ids[:len(included)]
    assert bundle["omitted_sources"] == len(ids) - len(included) and len(bundle["text"]) <= HANDOFF_LIMIT


def test_worker_waits_for_a_durable_handoff_before_invocation(tmp_path, monkeypatch):
    engine = TaskEngine("test", state_file=tmp_path / "state.json")
    producer = engine.start_cli_task("research", str(tmp_path))["task_id"]
    child = engine.start_cli_task("consume", str(tmp_path), depends_on=[producer])["task_id"]
    engine.complete_cli_task(producer, "delivered")
    dispatcher = CliTaskDispatcher(engine, tmp_path / "trees")
    execute = Mock(return_value="read")
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", execute)
    # Use the actual scheduler so the retiring worker knows which round it owns.
    # Join each invocation before changing the disk fault or inspecting the round.
    submitted = []
    submit = dispatcher._executor.submit
    monkeypatch.setattr(dispatcher._executor, "submit", lambda *args: submitted.append(submit(*args)))

    def dispatch_once():
        assert dispatcher.poll_and_dispatch() == 1
        submitted.pop().result(timeout=5)
        assert not submitted, "A failed state write must not start a concurrent retry"

    try:
        with monkeypatch.context() as failure:
            failure.setattr(engine, "_write_snapshot", Mock(side_effect=OSError("disk full")))
            dispatch_once()
            execute.assert_not_called()
            assert engine.get_task(child)["status"] == "queued"
        dispatch_once()
        execute.assert_called_once()
        bundle = engine.get_task(child)["rounds"][0]["upstream_handoff"]
        assert bundle["sources"][0]["final_message"] == "delivered" and bundle["text"] in execute.call_args.args[1][-1]
    finally:
        dispatcher.shutdown(wait=True)


@pytest.mark.parametrize("options", [{"handoff_mode": "all"}, {"handoff_mode": []},
                                     {"acceptance_criteria": "text"}, {"acceptance_criteria": [" "]}])
def test_invalid_options_are_rejected_at_each_entry_point(options):
    assert not resolve_cli_spec("x", ".", **options)[0]
    with pytest.raises(ValueError, match="Invalid"):
        _cli_task_options({"prompt": "x", **options})
    with pytest.raises(ValueError, match="Invalid"):
        TaskEngine("test").start_cli_task("x", ".", **options)


def test_ctl_start_cli_forwards_handoff_options(monkeypatch):
    post = Mock(return_value=(201, {}))
    monkeypatch.setattr(ctl, "http_req", post)
    monkeypatch.setattr(sys, "argv", ["ctl", "start-cli", "--prompt", "build", "--depends-on", "task_a",
                                      "--handoff-mode", "none", "--acceptance-criterion", "one",
                                      "--acceptance-criterion", "two"])
    assert ctl.main() == 0
    body = post.call_args.args[2]
    assert (body["depends_on"], body["handoff_mode"], body["acceptance_criteria"]) == (["task_a"], "none", ["one", "two"])
