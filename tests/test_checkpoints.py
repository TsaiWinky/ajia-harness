"""Round checkpoint tests using temp Git repositories and in-memory requests."""

import io
import json
import shutil
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import mcp.types as types
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness import daemon
from ajia_harness import server
from ajia_harness.cli_orchestrator import CliTaskDispatcher
from ajia_harness.task_engine import TaskEngine
from ajia_harness.worktree_manager import WorktreeManager


NAMESPACE = "refs/ajia-checkpoints"
ROLLBACK_LABEL = "Add round checkpoints and one-click rollback"
IDENTITY = ("-c", "user.name=Test", "-c", "user.email=test@example.com")


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def refs(repo, task_id):
    return git(repo, "for-each-ref", "--format=%(refname)", f"{NAMESPACE}/{task_id}/").splitlines()


@pytest.fixture
def harness(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / ".gitignore").write_text(".venv/\n.worktreeinclude\n.warmed/\nlocal.cache\nlater.tmp\n")
    (repo / "base.txt").write_text("base\n")
    (repo / "delete.txt").write_text("delete me\n")
    (repo / "branch.txt").write_text("base commit\n")
    git(repo, "add", ".")
    git(repo, *IDENTITY, "commit", "-m", "base")
    (repo / ".warmed").mkdir()
    (repo / ".warmed" / "cache").write_text("warmed\n")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "tool").write_text("tool\n")
    (repo / ".worktreeinclude").write_text("copy:.warmed\nsymlink:.venv\ncopy:.worktreeinclude\n")
    monkeypatch.setenv("CLI_ROLES_FILE", str(tmp_path / "roles.json"))
    engine = TaskEngine("test", state_file=tmp_path / "state.json")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "worktrees")
    try:
        yield SimpleNamespace(repo=repo, engine=engine, dispatcher=dispatcher, tmp=tmp_path)
    finally:
        dispatcher.shutdown()


def start_task(h, **spec):
    return h.engine.start_cli_task(
        "改动工作树", str(h.repo), label=ROLLBACK_LABEL, sandbox="workspace-write",
        auto_review=False, verify_commands=[], **spec,
    )["task_id"]


def run_round(h, tid, coder):
    h.dispatcher._execute_cli_subprocess = coder
    h.dispatcher._run_task(tid)
    return h.engine.get_task(tid)


@pytest.mark.parametrize("decision", ["approve", "rework", "reject"])
def test_zero_diff_requires_human_completion(harness, monkeypatch, decision):
    h = harness
    tid = start_task(h, review_policy={"require_tests_passed": False})
    child = h.engine.start_cli_task("downstream", str(h.repo), depends_on=[tid])["task_id"]
    base = git(h.repo, "rev-parse", "HEAD")
    merge = Mock(side_effect=AssertionError("zero-diff approval must not merge"))
    monkeypatch.setattr(WorktreeManager, "merge_task", merge)
    cleanup = Mock(wraps=WorktreeManager.cleanup)
    monkeypatch.setattr(WorktreeManager, "cleanup", cleanup)
    notify = Mock()
    monkeypatch.setattr(h.dispatcher, "_notify_hook", notify)

    waiting = run_round(h, tid, Mock(return_value="No edits"))
    approval = waiting["approval"]
    worktree = Path(waiting["worktree_path"])
    assert waiting["status"] == "waiting_for_approval" and worktree.exists()
    assert approval["changed_files"] == [] and "未产生文件变更" in approval["escalation_reason"]
    assert "缺少" in approval["escalation_reason"] and "宿主机独立验证证据" in approval["escalation_reason"]
    assert approval["snapshot"] == list(WorktreeManager.review_snapshot(worktree))
    assert waiting["rounds"][0]["completion_evidence"] == {
        "process_exit_ok": True, "zero_diff": True, "host_verified": None,
        "reviewer_verdict": None, "test_audit_passed": None,
    }
    assert not h.engine.list_ready_cli_tasks()
    cleanup.assert_not_called()

    aid = approval["approval_id"]
    if decision == "approve":
        drift = worktree / "drift.txt"
        drift.write_text("changed after review")
        assert h.dispatcher.resolve_approval(tid, aid, decision, "ui", True) == (
            False, "工作区与已审查快照不一致，请重新验证和审查",
        )
        assert h.engine.get_task(tid)["status"] == "waiting_for_approval" and not h.engine.list_ready_cli_tasks()
        cleanup.assert_not_called()
        drift.unlink()
    ok, resolved = h.dispatcher.resolve_approval(tid, aid, decision, "ui", True, steer_note="Try another approach")
    assert ok
    assert resolved["status"] == {"approve": "completed", "rework": "queued", "reject": "cancelled"}[decision]
    assert worktree.exists() == (decision == "rework")
    assert [item["task_id"] for item in h.engine.list_ready_cli_tasks()] == {
        "approve": [child], "rework": [tid], "reject": [],
    }[decision]
    if decision == "approve":
        assert resolved["approval"]["merge_info"] is None and resolved["pending_cleanup"] is None
        assert "merge" not in resolved["events"][-1]["message"]
        source, = h.engine.mark_cli_running(child)[1]["active_round_upstream_handoff"]["sources"]
        assert source["merge_commit"] is None and source["changed_files"] == []
        assert source["approval_source"] == "ui" and source["completion_evidence"]["zero_diff"] is True
        assert source["completion_evidence"]["host_verified"] is None
    merge.assert_not_called()
    assert [call.args[0] for call in notify.call_args_list] == ["on_waiting_approval"]
    assert git(h.repo, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("source", ["explicit", "repo"])
@pytest.mark.parametrize("returncode", [0, 1])
def test_zero_diff_runs_configured_host_verification(harness, monkeypatch, source, returncode):
    h = harness
    marker = h.tmp / "verification-cwd"
    verify = [sys.executable, "-c", (
        f"from pathlib import Path; Path({str(marker)!r}).write_text(str(Path.cwd())); "
        f"raise SystemExit({returncode})"
    )]
    repo_key = "*" if source == "explicit" else str(h.repo)
    (h.tmp / "roles.json").write_text(json.dumps({"review_policy": {"repo_verify_commands": {repo_key: [verify]}}}))
    options = {"verify_commands": [verify]} if source == "explicit" else {}
    tid = h.engine.start_cli_task("check current state", str(h.repo), sandbox="workspace-write",
                                  auto_review=False, **options)["task_id"]
    cleanups = []
    original_cleanup = WorktreeManager.cleanup

    def cleanup(*args, **kwargs):
        cleanups.append(TaskEngine("test", state_file=h.engine.state_file).get_task(tid))
        return original_cleanup(*args, **kwargs)

    monkeypatch.setattr(WorktreeManager, "cleanup", cleanup)
    task = run_round(h, tid, Mock(return_value="No edits"))
    worktree = Path(marker.read_text())
    assert worktree == h.dispatcher.worktree_root / tid
    round_, = task["rounds"]
    assert round_["host_verification"]["results"][0]["returncode"] == returncode
    assert round_["completion_evidence"] == {
        "process_exit_ok": True, "zero_diff": True, "host_verified": returncode == 0,
        "reviewer_verdict": None, "test_audit_passed": None,
    }
    if returncode == 0:
        assert task["status"] == "completed" and task["pending_cleanup"] is None
        assert task["approval"] is None and not worktree.exists()
        saved, = cleanups
        assert saved["status"] == "completed" and saved["pending_cleanup"]["worktree_path"] == str(worktree)
    else:
        assert task["status"] == "waiting_for_approval" and worktree.exists()
        assert "宿主机验证未通过" in task["approval"]["escalation_reason"]
        assert not cleanups


def test_zero_diff_when_host_verification_removes_coder_changes(harness):
    h = harness
    verify = [sys.executable, "-c", "from pathlib import Path; Path('result.txt').unlink()"]
    (h.tmp / "roles.json").write_text(json.dumps({"review_policy": {"repo_verify_commands": {str(h.repo): [verify]}}}))
    tid = h.engine.start_cli_task("edit", str(h.repo), sandbox="workspace-write",
                                  auto_review=True, review_policy={"require_tests_passed": False})["task_id"]

    def edit(_tid, _cmd, cwd, _timeout, *, reviewer=False):
        assert not reviewer
        (Path(cwd) / "result.txt").write_text("temporary change")

    task = run_round(h, tid, edit)
    round_, = task["rounds"]
    assert task["status"] == "waiting_for_approval" and task["approval"]["changed_files"] == []
    assert "宿主机验证快照已过期" in task["approval"]["escalation_reason"]
    assert round_["host_verification"]["all_passed"] is True and round_["host_verification"]["snapshot_matches"] is False
    assert round_["completion_evidence"]["host_verified"] is None and round_["zero_diff"] is True


def two_rounds(h):
    tid = start_task(h)

    def first(_tid, _cmd, cwd, _timeout, **_):
        wt = Path(cwd)
        (wt / "branch.txt").write_text("round one commit\n")
        git(wt, "add", "branch.txt")
        git(wt, *IDENTITY, "commit", "-m", "round one")
        (wt / "base.txt").write_text("round one edit\n")
        (wt / "delete.txt").unlink()
        (wt / "first.txt").write_text("round one untracked\n")
        (wt / "local.cache").write_text("local ignored\n")
        return "round one summary"

    first_task = run_round(h, tid, first)
    assert first_task["status"] == "waiting_for_approval"
    ok, reworked = h.dispatcher.resolve_approval(
        tid, first_task["approval"]["approval_id"], "rework", "mcp_app_ui", True, "Try again",
    )
    assert ok
    assert reworked["rounds"] == first_task["rounds"]
    first_decision, = reworked["approval_history"]
    assert (first_decision["approval_id"], first_decision["round"], first_decision["status"]) == (
        first_task["approval"]["approval_id"], 1, "rework",
    )
    assert first_decision["resolved_at"] >= first_task["rounds"][0]["finished_at"]

    def second(_tid, _cmd, cwd, _timeout, **_):
        wt = Path(cwd)
        (wt / "branch.txt").write_text("round two commit\n")
        git(wt, "add", "branch.txt")
        git(wt, *IDENTITY, "commit", "-m", "round two")
        (wt / "base.txt").write_text("round two edit\n")
        (wt / "delete.txt").write_text("restored in round two\n")
        (wt / "first.txt").unlink()
        (wt / "second.txt").write_text("round two untracked\n")
        ignore = wt / ".gitignore"
        ignore.write_text(ignore.read_text().replace("later.tmp\n", ""))
        (wt / "later.tmp").write_text("only unignored in round two\n")
        git(wt, "add", "base.txt")
        return "round two summary"

    task = run_round(h, tid, second)
    assert task["status"] == "waiting_for_approval"
    assert task["rounds"][0] == first_task["rounds"][0]
    assert task["approval_history"] == reworked["approval_history"]
    return task, Path(task["worktree_path"])


@pytest.mark.parametrize("approved_round", [1, 2])
def test_handoff_follows_the_approved_checkpoint_and_its_steering(harness, approved_round):
    h = harness
    task, _ = two_rounds(h)
    tid = task["task_id"]
    child = h.engine.start_cli_task("Review delivered result", str(h.repo), depends_on=[tid])["task_id"]
    if approved_round == 1:
        ok, task = h.dispatcher.rollback_round(tid, 1, mode="prepare_approval")
        assert ok
    assert h.dispatcher.resolve_approval(tid, task["approval"]["approval_id"], "approve", "ui", True)[0]
    source, = h.engine.mark_cli_running(child)[1]["active_round_upstream_handoff"]["sources"]
    accepted = task["rounds"][approved_round - 1]
    assert source["round"] == approved_round and source["final_message"] == accepted["coder_summary"]
    assert source["changed_files"] == task["approval"]["changed_files"]
    assert source["merge_commit"] == git(h.repo, "rev-parse", "HEAD")
    if approved_round == 1:
        assert "steering_messages" not in source
        assert "second.txt" not in source["changed_files"]
    else:
        note, = source["steering_messages"]
        assert (note["round"], note["source"], note["instruction"]) == (2, "human", "Try again")


def assert_round_one(h, wt, snapshot):
    assert WorktreeManager.review_snapshot(wt) == tuple(snapshot)
    assert git(wt, "diff", "--cached", "--name-only") == ""
    assert (wt / "branch.txt").read_text() == "round one commit\n"
    assert (wt / "base.txt").read_text() == "round one edit\n"
    assert (wt / "first.txt").read_text() == "round one untracked\n"
    assert not (wt / "delete.txt").exists()
    assert not (wt / "second.txt").exists()
    assert not (wt / "later.tmp").exists()
    assert "later.tmp" in (wt / ".gitignore").read_text()
    assert (wt / "local.cache").read_text() == "local ignored\n"
    assert (wt / ".worktreeinclude").read_text() == (h.repo / ".worktreeinclude").read_text()
    assert (wt / ".warmed" / "cache").read_text() == "warmed\n"
    assert (wt / ".venv").is_symlink()
    assert (wt / ".venv" / "tool").read_text() == "tool\n"


def test_private_immutable_refs_and_exact_worktree_restore(harness):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    assert refs(h.repo, tid) == [f"{NAMESPACE}/{tid}/r1", f"{NAMESPACE}/{tid}/r2"]
    assert git(h.repo, "branch", "--format=%(refname:short)").splitlines() == ["main", f"task/{tid}"]
    assert git(h.repo, "for-each-ref", "--format=%(refname)", "refs/heads/ajia-checkpoints") == ""
    r1, r2 = task["rounds"]
    for record in (r1, r2):
        ref = record["checkpoint_ref"]
        assert git(h.repo, "rev-parse", ref + "^", ref + "^{tree}").splitlines() == record["snapshot"]
        assert git(h.repo, "log", "-1", "--format=%s", ref) == f"ajia-checkpoint: {tid} round {record['round']}"
    assert r1["snapshot"][0] != task["base_commit"] != r2["snapshot"][0]
    assert r1["snapshot"][0] != r2["snapshot"][0]
    assert WorktreeManager.save_checkpoint(h.repo, wt, tid, 1, tuple(r1["snapshot"])) == r1["checkpoint_ref"]
    with pytest.raises(RuntimeError, match="different snapshot"):
        WorktreeManager.save_checkpoint(h.repo, wt, tid, 1, tuple(r2["snapshot"]))

    assert WorktreeManager.restore_checkpoint(h.repo, wt, r1["checkpoint_ref"]) == tuple(r1["snapshot"])
    assert_round_one(h, wt, r1["snapshot"])
    assert WorktreeManager.restore_checkpoint(h.repo, wt, r2["checkpoint_ref"]) == tuple(r2["snapshot"])


def test_failed_restore_recovers_files_and_index(harness, monkeypatch):
    h = harness
    task, wt = two_rounds(h)
    r1, r2 = task["rounds"]
    saved_index = git(wt, "write-tree")
    real_git = WorktreeManager._git

    def fail_read_tree(cwd, *args, **kwargs):
        if args == ("read-tree", "--reset", "-u", r1["snapshot"][1]):
            return subprocess.CompletedProcess(args, 1, "", "simulated checkout failure")
        return real_git(cwd, *args, **kwargs)

    monkeypatch.setattr(WorktreeManager, "_git", staticmethod(fail_read_tree))
    with pytest.raises(RuntimeError, match="simulated checkout failure"):
        WorktreeManager.restore_checkpoint(h.repo, wt, r1["checkpoint_ref"])
    assert WorktreeManager.review_snapshot(wt) == tuple(r2["snapshot"])
    assert git(wt, "write-tree") == saved_index
    assert (wt / "local.cache").read_text() == "local ignored\n"


@pytest.mark.parametrize("mode", ["rework", "prepare_approval"])
@pytest.mark.parametrize("detached", [False, True], ids=["other-branch", "detached"])
def test_rollback_preserves_unrelated_head_index_and_files(harness, mode, detached):
    h = harness
    task, wt = two_rounds(h)
    git(wt, "switch", *(("--detach",) if detached else ("-c", "experiment")))
    git(wt, *IDENTITY, "commit", "-m", "unrelated work")
    (wt / "base.txt").write_text("staged edit\n")
    git(wt, "add", "base.txt")
    (wt / "base.txt").write_text("unstaged edit\n")
    head = git(wt, "rev-parse", "HEAD")
    all_refs = git(wt, "show-ref")
    index = git(wt, "write-tree")
    snapshot = WorktreeManager.review_snapshot(wt)
    if detached:
        with pytest.raises(RuntimeError, match="分离 HEAD"):
            WorktreeManager.restore_checkpoint(h.repo, wt, task["rounds"][0]["checkpoint_ref"])
    ok, error = h.dispatcher.rollback_round(task["task_id"], 1, mode=mode)
    assert not ok
    assert ("分离 HEAD" if detached else "当前分支 experiment 与任务登记分支") in error
    assert git(wt, "rev-parse", "HEAD") == head
    assert git(wt, "branch", "--show-current") == ("" if detached else "experiment")
    assert git(wt, "show-ref") == all_refs
    assert git(wt, "write-tree") == index
    assert WorktreeManager.review_snapshot(wt) == snapshot
    assert (wt / "base.txt").read_text() == "unstaged edit\n"
    assert h.engine.get_task(task["task_id"]) == task


@pytest.mark.parametrize("auto_review", [False, True], ids=["manual", "ai"])
def test_merge_persists_before_cleanup_and_retries_after_restart(harness, monkeypatch, auto_review):
    h = harness
    (h.tmp / "roles.json").write_text(json.dumps({
        "roles": {"reviewer": {"agent": "codex"}},
        "review_policy": {"repo_verify_commands": {str(h.repo): [[sys.executable, "-c", "assert True"]]}},
    }))
    tid = h.engine.start_cli_task("edit", str(h.repo), label="Save result", sandbox="workspace-write",
                                 auto_review=auto_review)["task_id"]
    base = git(h.repo, "rev-parse", "HEAD")
    lock = h.repo / ".git" / f"{NAMESPACE}/{tid}/r1.lock"
    original_cleanup = WorktreeManager.cleanup_checkpoints
    at_cleanup = []

    def cleanup_with_ref_lock(repo, task_id):
        at_cleanup.append(TaskEngine("test", state_file=h.engine.state_file).get_task(task_id))
        lock.touch()
        return original_cleanup(repo, task_id)

    def execute(_tid, _cmd, cwd, _timeout, *, reviewer=False):
        if reviewer:
            return json.dumps({"verdict": "approve", "risk_level": "low", "tests_passed": True,
                               "summary": "ok", "rework_instruction": "", "escalation_reason": ""})
        (Path(cwd) / "result.txt").write_text("verified result\n")
        return "done"

    after_merge = Mock()
    monkeypatch.setattr(h.dispatcher, "_notify_hook", after_merge)
    with monkeypatch.context() as locked:
        locked.setattr(WorktreeManager, "cleanup_checkpoints", cleanup_with_ref_lock)
        task = run_round(h, tid, execute)
        if not auto_review:
            assert task["status"] == "waiting_for_approval"
            ok, task = h.dispatcher.resolve_approval(tid, task["approval"]["approval_id"], "approve", "ui", True,
                                                    commit_subject="Reviewed result")
            assert ok, task
        else:
            assert task["ai_review"]["decision"] == "auto_approved"
    assert lock.is_file()
    assert task["status"] == "completed" and task["worktree_path"] is None
    assert task["approval"]["status"] == "approved"
    assert git(h.repo, "rev-parse", "HEAD^") == base
    assert (h.repo / "result.txt").read_text() == "verified result\n"
    info = task["approval"]["merge_info"]
    assert info == {"merge_commit": git(h.repo, "rev-parse", "--short", "HEAD"),
                    "merge_commit_full": git(h.repo, "rev-parse", "HEAD"), "merged_branch": task["worktree_branch"]}
    pending = task["pending_cleanup"]
    assert pending == {"repo_root": str(h.repo), "task_id": tid, "worktree_path": str(h.dispatcher.worktree_root / tid),
                       "worktree_branch": task["worktree_branch"]}
    persisted, = at_cleanup
    assert persisted["status"] == "completed"
    assert persisted["approval"]["merge_info"] == info and persisted["pending_cleanup"] == pending
    failed, = [e for e in task["events"] if e["event_type"] == "cleanup_failed"]
    assert "cannot lock ref" in failed["data"]["error"]
    assert refs(h.repo, tid) == [f"{NAMESPACE}/{tid}/r1"]
    assert [call.args[0] for call in after_merge.call_args_list].count("on_after_merge") == 1

    engine = TaskEngine("test", state_file=h.engine.state_file)
    dispatcher = CliTaskDispatcher(engine)
    try:
        assert engine.get_task(tid) == task
        aid = task["approval"]["approval_id"]
        merge = Mock(side_effect=AssertionError("repeated approval attempted another merge"))
        monkeypatch.setattr(WorktreeManager, "merge_task", merge)
        notify = Mock()
        monkeypatch.setattr(dispatcher, "_notify_hook", notify)
        assert not dispatcher.resolve_approval(tid, aid, "approve", "ui", False)[0]
        assert not dispatcher.resolve_approval(tid, "wrong-id", "approve", "ui", True)[0]
        assert not dispatcher.resolve_approval(tid, aid, "approve", "ui", True, commit_subject="Different")[0]
        ok, replay = dispatcher.resolve_approval(tid, aid, "approved", "ui", True,
                                                 commit_subject=task["approval"]["commit_subject"])
        assert ok and replay["approval"]["merge_info"] == info and replay["pending_cleanup"] == pending
        assert engine.list_pending_cleanups() == [pending]
        state = daemon.DaemonState(engine, dispatcher, Mock(), "127.0.0.1", 0)
        other = engine.start_cli_task("other", str(h.repo))["task_id"]
        assert engine.cancel_task(other)[0]
        assert [t["task_id"] for t in state.prune_terminal_tasks()] == [other]
        assert engine.list_pending_cleanups() == [pending]
        lock.unlink()
        if auto_review:
            assert dispatcher.poll_and_dispatch() == 0
        else:
            assert dispatcher.retry_pending_cleanups() == 1
        assert dispatcher.retry_pending_cleanups() == 0
        ok, replay = dispatcher.resolve_approval(tid, aid, "approve", "ui", True)
        assert ok and replay["status"] == "completed" and replay["approval"]["merge_info"] == info
        assert replay["pending_cleanup"] is None and engine.list_pending_cleanups() == []
        assert TaskEngine("test", state_file=engine.state_file).get_task(tid) == replay
        assert not Path(pending["worktree_path"]).exists() and refs(h.repo, tid) == []
        assert not git(h.repo, "branch", "--list", pending["worktree_branch"])
        merge.assert_not_called()
        notify.assert_not_called()
    finally:
        dispatcher.shutdown()


def test_restore_preserves_prewarms_when_target_changes_ignores(harness):
    h = harness
    wt, _, _, base = WorktreeManager.create(h.repo, "prewarms", h.dispatcher.worktree_root)
    WorktreeManager.sync_worktree_includes(h.repo, wt)
    (wt / ".gitignore").write_text(".venv/\nlocal.cache\n")
    git(wt, "add", ".gitignore")
    git(wt, *IDENTITY, "commit", "-m", "stop ignoring two prewarmed paths")
    snapshot = WorktreeManager.review_snapshot(wt)
    ref = WorktreeManager.save_checkpoint(h.repo, wt, "prewarms", 1, snapshot)
    git(wt, "reset", "--hard", base)
    (wt / "discard.txt").write_text("remove on rollback\n")

    assert WorktreeManager.restore_checkpoint(h.repo, wt, ref) == snapshot
    assert (wt / ".gitignore").read_text() == ".venv/\nlocal.cache\n"
    assert (wt / ".warmed" / "cache").read_text() == "warmed\n"
    assert (wt / ".worktreeinclude").is_file()
    assert not (wt / "discard.txt").exists()


def test_restore_refuses_to_overwrite_ignored_files(harness):
    h = harness
    wt, _, _, base = WorktreeManager.create(h.repo, "collision", h.dispatcher.worktree_root)
    cache = wt / "local.cache"
    cache.write_text("tracked checkpoint\n")
    git(wt, "add", "-f", "local.cache")
    git(wt, *IDENTITY, "commit", "-m", "track ignored path")
    ref = WorktreeManager.save_checkpoint(h.repo, wt, "collision", 1, WorktreeManager.review_snapshot(wt))
    git(wt, "reset", "--hard", base)
    cache.write_text("private local value\n")

    with pytest.raises(RuntimeError, match="conflicts with an ignored"):
        WorktreeManager.restore_checkpoint(h.repo, wt, ref)
    assert cache.read_text() == "private local value\n"
    assert git(wt, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("cancel_first", [False, True])
def test_prepare_approval_persists_and_squash_merges_round_one(harness, cancel_first):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    previous_aid = task["approval"]["approval_id"]
    r1 = task["rounds"][0]
    if cancel_first:
        assert h.dispatcher.cancel_and_cleanup(tid)[0]

    ok, result = h.dispatcher.rollback_round(tid, 1, mode="prepare_approval")
    assert ok, result
    assert result["status"] == "waiting_for_approval" and result["error"] is None
    assert result["rounds"] == task["rounds"]
    fresh = result["approval"]
    first_decision, superseded = result["approval_history"]
    assert [first_decision] == task["approval_history"]
    assert (superseded["approval_id"], superseded["round"], superseded["status"]) == (previous_aid, 2, "superseded")
    assert task["rounds"][1]["finished_at"] <= superseded["resolved_at"] == fresh["created_at"]
    assert fresh["approval_id"] != previous_aid
    assert fresh["snapshot"] == r1["snapshot"]
    assert fresh["checkpoint_round"] == 1
    assert set(fresh["changed_files"]) == {"base.txt", "branch.txt", "delete.txt", "first.txt"}
    assert_round_one(h, wt, r1["snapshot"])
    persisted = TaskEngine("test", state_file=h.engine.state_file).get_task(tid)
    assert persisted["rounds"] == task["rounds"]
    assert persisted["approval"] == fresh
    assert persisted["approval_history"] == result["approval_history"]

    assert not h.dispatcher.resolve_approval(tid, previous_aid, "approve", "mcp_app_ui", True)[0]
    ok, merged = h.dispatcher.resolve_approval(tid, fresh["approval_id"], "approve", "mcp_app_ui", True)
    assert ok, merged
    assert merged["status"] == "completed"
    assert merged["rounds"] == task["rounds"]
    assert merged["approval_history"][:-1] == result["approval_history"]
    approved = merged["approval_history"][-1]
    assert (approved["approval_id"], approved["round"], approved["status"]) == (fresh["approval_id"], 1, "approved")
    assert approved["resolved_at"] == merged["approval"]["resolved_at"]
    assert git(h.repo, "rev-parse", "HEAD^{tree}") == r1["snapshot"][1]
    assert git(h.repo, "rev-parse", "HEAD^") == task["base_commit"]
    assert git(h.repo, "log", "-1", "--format=%s") == ROLLBACK_LABEL
    assert not wt.exists() and refs(h.repo, tid) == []


def test_rework_runs_coder_on_restored_round(harness):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    r1 = task["rounds"][0]
    note = "保留第一轮文件并添加验收说明"

    def inspect(record, snapshot, expected):
        for mode, key in (("file", "content"), ("diff", "diff")):
            ok, result = WorktreeManager.inspect_task_content(record, mode=mode, file_path="base.txt")
            assert ok and result["snapshot"] == snapshot
            assert expected in result[key]

    def redo(_tid, cmd, cwd, _timeout, **_):
        assert Path(cwd) == wt
        assert_round_one(h, wt, r1["snapshot"])
        running = h.engine.get_task(tid)
        assert running["status"] == "running"
        inspect(running, r1["snapshot"], "round one edit")
        inspect(running | {"approval": task["approval"]}, r1["snapshot"], "round one edit")
        assert "已将工作区回退至 Round 1 快照" in cmd[-1]
        assert note in cmd[-1]
        (wt / "acceptance.txt").write_text("done\n")
        return "round three summary"

    h.dispatcher._execute_cli_subprocess = redo
    ok, queued = h.dispatcher.rollback_round(tid, 1, steer_note=note)
    assert ok, queued
    assert queued["status"] == "queued" and queued["rework_count"] == 2
    assert queued["live_activity"]["phase"] == "queued"
    assert queued["approval"] is None
    inspect(queued, r1["snapshot"], "round one edit")
    inspect(queued | {"approval": task["approval"]}, r1["snapshot"], "round one edit")
    inspect(task, task["approval"]["snapshot"], "round two edit")
    inspect(task | {"approval": task["approval"] | {"status": "rework"}}, r1["snapshot"], "round one edit")
    assert queued["events"][-1]["event_type"] == "round_rolled_back"
    assert queued["rounds"] == task["rounds"]
    first_decision, second_decision = queued["approval_history"]
    assert [first_decision] == task["approval_history"]
    assert (second_decision["approval_id"], second_decision["round"], second_decision["status"]) == (
        task["approval"]["approval_id"], 2, "rework",
    )
    assert second_decision["resolution_source"] == "mcp_app_ui"
    assert task["rounds"][1]["finished_at"] <= second_decision["resolved_at"] <= queued["events"][-1]["timestamp"]
    assert h.dispatcher.poll_and_dispatch() == 1
    _, waited = h.engine.wait_for_task(tid, timeout_sec=10)
    reviewed = waited["task"]
    assert reviewed["status"] == "waiting_for_approval", reviewed["error"]
    assert reviewed["rounds"][2]["checkpoint_ref"] == f"{NAMESPACE}/{tid}/r3"
    result = h.dispatcher.resolve_approval(tid, reviewed["approval"]["approval_id"], "approve", "mcp_app_ui", True)
    assert result[0], result
    assert (h.repo / "acceptance.txt").read_text() == "done\n"
    assert (h.repo / "first.txt").read_text() == "round one untracked\n"
    assert not (h.repo / "second.txt").exists()
    assert refs(h.repo, tid) == []


@pytest.mark.parametrize("mode", ["rework", "prepare_approval"])
def test_cancelled_worker_saves_last_edits_before_rollback(harness, monkeypatch, mode):
    h = harness
    tid = start_task(h)
    coder = h.tmp / "coder"
    coder.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\nimport time\n"
        "Path('unfinished.txt').write_text('last edit')\n"
        "Path(__file__).with_suffix('.ready').touch()\ntime.sleep(60)\n"
    )
    coder.chmod(0o755)
    monkeypatch.setenv("CODEX_BIN", str(coder))
    exited, release = threading.Event(), threading.Event()
    execute = h.dispatcher._execute_cli_subprocess

    def execute_and_wait(*args, **kwargs):
        try:
            return execute(*args, **kwargs)
        finally:
            exited.set()
            release.wait(5)

    monkeypatch.setattr(h.dispatcher, "_execute_cli_subprocess", execute_and_wait)
    assert h.dispatcher.poll_and_dispatch() == 1
    try:
        deadline = time.monotonic() + 5
        while not coder.with_suffix(".ready").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert coder.with_suffix(".ready").exists()
        ok, cancelled = h.dispatcher.cancel_and_cleanup(tid)
        assert ok and exited.wait(5)
        assert not cancelled["rounds"][0].get("checkpoint_ref")
        ok, error = h.dispatcher.rollback_round(tid, 1, mode=mode)
        assert not ok and "仍在退出" in error
    finally:
        release.set()
    h.dispatcher._executor.shutdown(wait=True)
    record, = TaskEngine("test", state_file=h.engine.state_file).get_task(tid)["rounds"]
    wt = Path(cancelled["worktree_path"])
    assert record["outcome"] == "cancelled" and record["checkpoint_ref"] == f"{NAMESPACE}/{tid}/r1"
    assert record["snapshot"] == list(WorktreeManager.review_snapshot(wt))
    assert record["changed_files"] == ["unfinished.txt"] and "unfinished.txt" in record["diff_stat"]
    assert not h.engine.attach_cancelled_round_checkpoint(tid, 1, checkpoint_ref="other", snapshot=["x", "y"])
    (wt / "unfinished.txt").write_text("later")
    ok, restored = h.dispatcher.rollback_round(tid, 1, mode=mode)
    assert ok and restored["status"] == ("queued" if mode == "rework" else "waiting_for_approval")
    assert (wt / "unfinished.txt").read_text() == "last edit"
    if mode == "prepare_approval":
        assert restored["approval"]["snapshot"] == record["snapshot"]


@pytest.mark.parametrize("mode", ["rework", "prepare_approval"])
def test_rollback_replay_survives_restart_and_precedes_version_check(harness, monkeypatch, mode):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    original = dict(mode=mode, request_id="  retry-id ", expected_event_seq=task["last_event_seq"],
                    steer_note=" note ", dispatch_rework=True)
    restore = Mock(wraps=WorktreeManager.restore_checkpoint)
    poll = Mock()
    monkeypatch.setattr(WorktreeManager, "restore_checkpoint", restore)
    monkeypatch.setattr(h.dispatcher, "poll_and_dispatch", poll)
    ok, first = h.dispatcher.rollback_round(tid, 1, **original)
    assert ok
    event = first["events"][-1]
    assert event["event_type"] == "round_rolled_back"
    assert event["data"]["request_id"] == "retry-id" and event["data"]["steer_note"] == "note"
    engine = TaskEngine("test", state_file=h.engine.state_file)
    dispatcher = CliTaskDispatcher(engine)
    monkeypatch.setattr(dispatcher, "poll_and_dispatch", poll)
    replay = original | {"request_id": "retry-id", "steer_note": "note"}
    try:
        assert dispatcher.rollback_round(tid, 1, **replay) == (True, first)
        for round_num, override in [(2, {}), (1, {"steer_note": "other"}),
                                    (1, {"mode": "rework" if mode == "prepare_approval" else "prepare_approval"})]:
            ok, error = dispatcher.rollback_round(tid, round_num, **(replay | override))
            assert not ok and "request_id" in error
        assert engine.get_task(tid) == first
        if mode == "prepare_approval":
            ok, error = dispatcher.rollback_round(tid, 1, **(replay | {"request_id": "different"}))
            assert not ok and "刷新" in error
            assert engine.get_task(tid) == first
            assert dispatcher.resolve_approval(tid, first["approval"]["approval_id"], "approve", "ui", True)[0]
            assert (h.repo / "base.txt").read_text() == "round one edit\n"
        else:
            assert first["status"] == "queued" and first["rework_count"] == task["rework_count"] + 1
            assert (wt / "base.txt").read_text() == "round one edit\n"
        restore.assert_called_once()
        assert poll.call_count == (1 if mode == "rework" else 0)
    finally:
        dispatcher.shutdown()


@pytest.mark.parametrize("forbidden", [False, True])
def test_worker_failure_checkpoint_and_prepare_validation_leave_worktree_untouched(harness, forbidden):
    h = harness
    tid = start_task(h, forbidden_paths=["blocked.txt"])

    def fail(_tid, _cmd, cwd, _timeout, **_):
        wt = Path(cwd)
        if forbidden:
            (wt / "blocked.txt").write_text("blocked\n")
        else:
            git(wt, *IDENTITY, "commit", "--allow-empty", "-m", "no file changes")
        raise RuntimeError("cli_exit_1")

    task = run_round(h, tid, fail)
    assert task["status"] == "failed"
    record = task["rounds"][0]
    assert record["checkpoint_ref"] == f"{NAMESPACE}/{tid}/r1"
    wt = Path(task["worktree_path"])
    (wt / "live.txt").write_text("existing local change\n")
    before = WorktreeManager.review_snapshot(wt)
    ok, error = h.dispatcher.rollback_round(tid, 1, mode="prepare_approval")
    assert not ok and ("施工契约" if forbidden else "没有实际文件差异") in error
    assert WorktreeManager.review_snapshot(wt) == before
    assert h.engine.get_task(tid) == task
    assert h.dispatcher.rollback_round(tid, 1, mode="rework")[0]
    assert WorktreeManager.review_snapshot(wt) == tuple(record["snapshot"])


def test_checkpoint_write_error_does_not_block_approval(harness, monkeypatch):
    h = harness
    tid = start_task(h)
    monkeypatch.setattr(WorktreeManager, "save_checkpoint", Mock(side_effect=OSError(" unavailable")))

    def coder(_tid, _cmd, cwd, _timeout, **_):
        (Path(cwd) / "file.txt").write_text("changed\n")

    task = run_round(h, tid, coder)
    assert task["status"] == "waiting_for_approval"
    assert task["rounds"][0]["snapshot"] == task["approval"]["snapshot"]
    assert not task["rounds"][0].get("checkpoint_ref")


def test_invalid_refs_rounds_status_and_missing_worktree(harness):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    snapshot = tuple(task["rounds"][0]["snapshot"])
    for bad_id in ("", ".", "a/b", "../escape", "x.lock", "x\ny", "-x"):
        with pytest.raises(ValueError, match="task_id"):
            WorktreeManager.save_checkpoint(h.repo, wt, bad_id, 1, snapshot)
    for bad_round in (True, 0, -1, "1", 1.0, 99):
        assert not h.dispatcher.rollback_round(tid, bad_round)[0]
    for bad_ref in ("HEAD", f"{NAMESPACE}/{tid}/r0", f"{NAMESPACE}/{tid}/r1^", f"{NAMESPACE}/../r1"):
        with pytest.raises(ValueError, match="Invalid checkpoint ref"):
            WorktreeManager.restore_checkpoint(h.repo, wt, bad_ref)
    assert not h.dispatcher.rollback_round(tid, 1, mode=[])[0]
    assert not h.dispatcher.rollback_round(tid, 1, steer_note=42)[0]
    assert not h.dispatcher.rollback_round(h.engine.start_task("mock")["task_id"], 1)[0]

    with h.engine._lock:
        record = h.engine._tasks[tid].rounds[0]
        valid_ref = record["checkpoint_ref"]
        for bad_ref in ("HEAD", f"{NAMESPACE}/other/r1", f"{NAMESPACE}/{tid}/r2"):
            record["checkpoint_ref"] = bad_ref
            assert not h.dispatcher.rollback_round(tid, 1)[0]
        record["checkpoint_ref"] = valid_ref
    assert h.engine.mark_cli_running(tid)[0]
    assert not h.dispatcher.rollback_round(tid, 1)[0]
    assert h.engine.set_cli_waiting_approval(tid, "edit", ["example"], "", "")[0]
    shutil.rmtree(wt)
    assert not h.dispatcher.rollback_round(tid, 1)[0]
    assert h.engine.complete_cli_task(tid)[0]
    assert not h.dispatcher.rollback_round(tid, 1)[0]


def test_reject_cleans_every_ref_and_keeps_other_tasks_checkpoints(harness):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    other = f"{tid}-other"
    saved = task["rounds"][0]["snapshot"]
    WorktreeManager.save_checkpoint(h.repo, wt, other, 1, tuple(saved))
    assert h.dispatcher.resolve_approval(tid, task["approval"]["approval_id"], "reject", "mcp_app_ui", True)[0]
    assert not wt.exists()
    assert refs(h.repo, tid) == [] and refs(h.repo, other) == [f"{NAMESPACE}/{other}/r1"]
    assert not h.dispatcher.rollback_round(tid, 1)[0]
    WorktreeManager.cleanup(h.repo, None, f"task/{other}")
    assert refs(h.repo, other) == [] and WorktreeManager.cleanup_checkpoints(h.repo, other) == 0


def memory_request(state, path, body, *, headers=None):
    handler = object.__new__(daemon.make_handler(state))
    handler.path = path
    eff_headers = {"X-Approval-Token": state.approval_token} if headers is None else headers
    handler.headers = {"Content-Length": str(len(body)), **eff_headers}
    handler.rfile, handler.wfile = io.BytesIO(body), io.BytesIO()
    handler.send_response = Mock()
    handler.send_header = Mock()
    handler.end_headers = Mock()
    handler.do_POST()
    return int(handler.send_response.call_args.args[0]), json.loads(handler.wfile.getvalue())


def test_daemon_rollback_validates_payload_and_dispatches_only_rework(harness, monkeypatch):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    poll = Mock()
    monkeypatch.setattr(h.dispatcher, "poll_and_dispatch", poll)
    state = daemon.DaemonState(h.engine, h.dispatcher, Mock(), "127.0.0.1", 18923)
    path = f"/api/tasks/{tid}/rollback"
    rollback = {"target_round": 1, "mode": "prepare_approval"}
    for invalid in (
        [], None, {}, {**rollback, "target_round": True}, {**rollback, "target_round": 0},
        {**rollback, "target_round": "1"}, {**rollback, "mode": []}, {**rollback, "mode": "approve"},
        {**rollback, "steer_note": 1}, {**rollback, "source": "model"},
    ):
        code, body = memory_request(state, path, json.dumps(invalid).encode())
        assert code == 400 and body["ok"] is False and body["error"]
    assert memory_request(state, path, b"{")[0] == 400
    code, body = memory_request(state, path, json.dumps({**rollback, "source": "mcp_app_ui"}).encode())
    assert code == 400 and "刷新 Ajia Harness 侧边栏" in body["error"]
    assert h.engine.get_task(tid) == task
    code, body = memory_request(state, path, json.dumps(rollback).encode())
    assert code == 200 and body["ok"] and body["task"]["status"] == "waiting_for_approval"
    assert body["task"]["events"][-1]["data"]["source"] == "localhost_web_ui"
    assert_round_one(h, wt, task["rounds"][0]["snapshot"])
    poll.assert_not_called()

    rollback.update(mode="rework", steer_note="check again", source="mcp_app_ui", protocol_version=2)
    code, body = memory_request(state, path, json.dumps(rollback).encode())
    assert code == 200 and body["task"]["status"] == "queued"
    assert body["task"]["events"][-1]["data"]["source"] == "mcp_app_ui"
    poll.assert_called_once_with()


@pytest.mark.parametrize("mode", ["a", "b"])
def test_mcp_app_only_rollback_dispatch_in_memory(harness, monkeypatch, mode):
    h = harness
    task, wt = two_rounds(h)
    tid = task["task_id"]
    state = daemon.DaemonState(h.engine, h.dispatcher, Mock(), "127.0.0.1", 18923)
    poll = Mock()
    monkeypatch.setattr(h.dispatcher, "poll_and_dispatch", poll)
    if mode == "a":
        monkeypatch.setattr(server, "TaskEngine", lambda **_: h.engine)
        monkeypatch.setattr(server, "CliTaskDispatcher", lambda **_: h.dispatcher)

    def http(method, url, payload, **_):
        assert method == "POST"
        assert url == f"http://memory/api/tasks/{tid}/rollback"
        assert payload["source"] == "mcp_app_ui"
        assert payload["request_id"] == "app-retry" and payload["expected_event_seq"] == task["last_event_seq"]
        return memory_request(state, url.removeprefix("http://memory"), json.dumps(payload).encode())

    proxy = Mock(side_effect=http)
    monkeypatch.setattr(server, "_http_json", proxy)

    async def run_sync(function, *args):
        return function(*args)

    @asynccontextmanager
    async def streams(*_):
        yield None, None

    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
    monkeypatch.setattr(server, "stdio_server", streams)
    monkeypatch.setattr(server, "logged_stdio_streams", streams)

    class MemoryServer:
        def __init__(self, **kwargs):
            self.call = kwargs["on_call_tool"]
            self.list = kwargs["on_list_tools"]

        def create_initialization_options(self, **_):
            return None

        async def run(self, *_):
            ctx = SimpleNamespace(request_id="rollback", meta=None)
            tools = (await self.list(ctx, None)).tools
            tool = next(t for t in tools if t.name == "app_rollback_round")
            assert tool.meta == {"ui": {"visibility": ["app"]}}
            assert tool.input_schema["required"] == ["task_id", "target_round", "mode"]
            assert tool.input_schema["properties"]["target_round"]["minimum"] == 1

            async def call(round_num, **protocol):
                return await self.call(ctx, types.CallToolRequestParams(
                    name=tool.name,
                    arguments={"task_id": tid, "target_round": round_num, "mode": "rework", "steer_note": "from app",
                               "request_id": "app-retry", "expected_event_seq": task["last_event_seq"], **protocol},
                ))

            stale = await call(1)
            assert stale.is_error and "刷新 Ajia Harness 侧边栏" in stale.structured_content["error"]
            assert (await call(True, protocol_version=2)).is_error
            response = await call(1, protocol_version=2)
            assert not response.is_error, response.content
            result = response.structured_content
            assert result["ok"] and result["task"]["status"] == "queued"
            event = result["task"]["events"][-1]
            assert event["data"]["source"] == "mcp_app_ui"
            assert event["data"]["request_id"] == "app-retry"
            assert "from app" in event["data"]["instruction"]
            assert (await call(1, protocol_version=2)).structured_content == result

    monkeypatch.setattr(server, "Server", MemoryServer)
    assert anyio.run(server.run_server, mode, "http://memory", h.tmp / "logs") == 0
    assert_round_one(h, wt, task["rounds"][0]["snapshot"])
    poll.assert_called_once_with()
    assert proxy.call_count == (2 if mode == "b" else 0)
