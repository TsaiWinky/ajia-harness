"""Fault injection around the durable task ledger and real Git publication."""

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ajia_harness.cli_orchestrator import CliTaskDispatcher
from ajia_harness.task_engine import StateCommitError, TaskEngine
from ajia_harness.worktree_manager import WorktreeManager


SUBJECT = "fix: update result"
VERIFY_COMMAND = [sys.executable, "-c", "assert True"]


class SimulatedCrash(BaseException):
    pass


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Test")
    git(path, "config", "user.email", "test@example.com")
    (path / "result.txt").write_text("before\n")
    git(path, "add", ".")
    git(path, "commit", "-m", "Initial commit")
    roles = tmp_path / "roles.json"
    roles.write_text(json.dumps({
        "roles": {"reviewer": {"agent": "codex"}},
        "review_policy": {"auto_merge": True, "repo_verify_commands": {str(path): [VERIFY_COMMAND]}},
    }))
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    return path


@pytest.fixture
def open_ledger(tmp_path):
    dispatchers = []

    def open_saved_ledger():
        engine = TaskEngine("test", state_file=tmp_path / "state.json")
        dispatcher = CliTaskDispatcher(engine, tmp_path / "worktrees")
        dispatchers.append(dispatcher)
        return engine, dispatcher

    yield open_saved_ledger
    for dispatcher in reversed(dispatchers):
        dispatcher.shutdown(wait=True)


def start_merge(repo, open_ledger, *, auto=False, add_file=False):
    engine, dispatcher = open_ledger()
    spec = {"prompt": "Update result.txt", "repo_root": str(repo), "label": SUBJECT, "sandbox": "workspace-write",
            "auto_review": auto, "verify_commands": [VERIFY_COMMAND] if auto else []}
    ticket = engine.issue_binding_ticket("host", "conversation", "start_cli_task", spec)
    task, _ = engine.start_bound_cli_task(ticket, "host", "conversation", spec, dict)
    tid = task["task_id"]
    worktree, branch, base, head = WorktreeManager.create(repo, tid, dispatcher.worktree_root)
    assert engine.mark_cli_running(tid, worktree_path=str(worktree), worktree_branch=branch,
                                   base_branch=base, base_commit=head)[0]
    (worktree / "result.txt").write_text("after\n")
    if add_file:
        (worktree / "new.txt").write_text("new task file\n")
    changes = WorktreeManager.inspect_changes(worktree, base_commit=head)
    aid = None
    if not auto:
        ok, waiting = engine.set_cli_waiting_approval(
            tid, "edit", changes["changed_files"], changes["diff_stat"], changes["diff_preview"],
            snapshot=changes["snapshot"],
        )
        assert ok
        aid = waiting["approval"]["approval_id"]
    child = engine.start_cli_task("Downstream", str(repo), depends_on=[tid])["task_id"]
    assert engine.list_ready_cli_tasks() == []
    return SimpleNamespace(engine=engine, dispatcher=dispatcher, repo=repo, worktree=worktree,
                           tid=tid, aid=aid, head=head, branch=branch, child=child, changes=changes)


def approve(merge, dispatcher=None):
    return (dispatcher or merge.dispatcher).resolve_approval(merge.tid, merge.aid, "approve", "ui", True)


def read_intent(merge):
    saved = TaskEngine("test", merge.engine.state_file).get_task(merge.tid)
    intent = saved["pending_merge"]
    assert intent["orig_target_head"] == merge.head
    assert intent["expected_snapshot"] == list(merge.changes["snapshot"])
    assert intent["worktree_path"] == str(merge.worktree)
    assert intent["commit_subject"] == SUBJECT
    assert merge.worktree.exists()
    return intent


def fail_finalize_save(merge, monkeypatch):
    write = merge.engine._write_snapshot
    failures = []

    def fail_once(snapshot):
        saved = next(task for task in json.loads(snapshot)["tasks"] if task["task_id"] == merge.tid)
        if saved["status"] == "completed" and not failures:
            assert saved["pending_merge"] is None and saved["pending_cleanup"]
            intent = read_intent(merge)
            commit = git(merge.repo, "rev-parse", "HEAD")
            assert git(merge.repo, "show", "-s", "--format=%B", commit) == (
                f"{SUBJECT}\n\nAjia-Merge-Id: {intent['merge_id']}"
            )
            failures.append(commit)
            raise OSError("injected finalization write failure")
        write(snapshot)

    monkeypatch.setattr(merge.engine, "_write_snapshot", fail_once)
    return failures


def assert_failure_is_blocked(merge):
    engine = merge.engine
    task = engine.get_task(merge.tid)
    durable_state = engine.state_file.read_bytes()
    for fail in (engine.fail_task, engine.fail_cli_task):
        ok, message = fail(merge.tid, "cli_exit_1")
        assert not ok and "unreconciled pending_merge" in message
        assert engine.get_task(merge.tid) == task
        assert engine.state_file.read_bytes() == durable_state
    assert engine.list_ready_cli_tasks() == []


def assert_completed(merge, engine, oid, event_kind):
    saved = engine.get_task(merge.tid)
    assert saved["status"] == "completed"
    assert saved["pending_merge"] is None and saved["pending_cleanup"] is None
    assert saved["approval"]["merge_info"] == {"merge_commit_full": oid, "merged_branch": merge.branch,
                                               "merge_commit": git(merge.repo, "rev-parse", "--short", oid)}
    assert not merge.worktree.exists()
    assert git(merge.repo, "branch", "--list", merge.branch) == ""
    assert [task["task_id"] for task in engine.list_ready_cli_tasks()] == [merge.child]
    outbox = json.loads(engine.state_file.read_bytes())["outbox"]
    notice, = [entry for entry in outbox.values() if entry["event_kind"] == event_kind]
    assert notice["task_id"] == merge.tid and notice["origin_conversation_id"] == "conversation"
    assert notice["payload"]["merged"] is True
    return saved


@pytest.mark.parametrize("target_after_crash", ["unchanged", "advanced", "switched"])
def test_human_merge_reconciles_after_finalization_save_fails(repo, open_ledger, monkeypatch, target_after_crash):
    merge = start_merge(repo, open_ledger)
    failures = fail_finalize_save(merge, monkeypatch)
    assert not approve(merge)[0]
    oid, = failures
    assert merge.engine.get_task(merge.tid)["status"] == "waiting_for_approval"
    assert read_intent(merge)["merge_id"] == f"{merge.tid}:{merge.aid}"
    assert_failure_is_blocked(merge)
    if target_after_crash == "advanced":
        (repo / "unrelated.txt").write_text("another change\n")
        git(repo, "add", "unrelated.txt")
        git(repo, "commit", "-m", "Unrelated change")
        assert git(repo, "rev-parse", "HEAD") != oid
    elif target_after_crash == "switched":
        git(repo, "switch", "-c", "other", merge.head)

    head = git(repo, "rev-parse", "HEAD")
    engine, dispatcher = open_ledger()
    monkeypatch.setattr(WorktreeManager, "merge_task", Mock(side_effect=AssertionError("unexpected second merge")))
    assert dispatcher.reconcile_pending_merges() == 1
    assert dispatcher.reconcile_pending_merges() == 0
    assert_completed(merge, engine, oid, "approval_granted")
    assert git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("change", ["amend", "parent", "duplicate", "other-ref", "missing-ref", "side-history"])
def test_recovery_keeps_ambiguous_publication_pending(repo, open_ledger, monkeypatch, change):
    merge = start_merge(repo, open_ledger)
    failures = fail_finalize_save(merge, monkeypatch)
    assert not approve(merge)[0]
    published, = failures
    intent = read_intent(merge)
    if change == "amend":
        (repo / "result.txt").write_text("different content\n")
        git(repo, "commit", "--amend", "--no-edit", "-a")
    elif change == "parent":
        # The marker and tree survive, but the squash now has a different parent.
        parent = git(repo, "commit-tree", f"{merge.head}^{{tree}}", "-p", merge.head, "-m", "Intervening")
        message = git(repo, "show", "-s", "--format=%B", published)
        rewritten = git(repo, "commit-tree", intent["staged_tree"], "-p", parent, "-m", message)
        git(repo, "update-ref", intent["target_ref"], rewritten, published)
    elif change == "duplicate":
        # Two distinct commits with the same valid parent, tree and marker.
        message = git(repo, "show", "-s", "--format=%B", published)
        sibling = git(repo, "commit-tree", intent["staged_tree"], "-p", merge.head, "-m", message, "-m", "Copy")
        tip = git(repo, "commit-tree", intent["staged_tree"], "-p", published, "-p", sibling, "-m", "Join")
        git(repo, "update-ref", intent["target_ref"], tip, published)
    elif change == "side-history":
        # The squash is reachable only through the second parent. The target kept its own tree.
        git(repo, "switch", "-c", "other")
        git(repo, "branch", "-f", "main", merge.head)
        git(repo, "switch", "main")
        git(repo, "merge", "--no-ff", "-s", "ours", "other", "-m", "Keep main")
        assert git(repo, "show", "HEAD:result.txt") == "before"
    else:
        git(repo, "switch", "-c", "other")
        if change == "other-ref":
            git(repo, "branch", "-f", "main", merge.head)
        else:
            git(repo, "branch", "-d", "main")

    head = git(repo, "rev-parse", "HEAD")
    engine, dispatcher = open_ledger()
    notify = Mock()
    monkeypatch.setattr(dispatcher, "_notify_hook", notify)
    assert dispatcher.reconcile_pending_merges() == 0
    ok, error = approve(merge, dispatcher)
    assert not ok and "人工核对" in error
    saved = TaskEngine("test", engine.state_file).get_task(merge.tid)
    assert saved["merge_error"] == error
    assert saved["status"] == "waiting_for_approval" and saved["pending_merge"] == intent
    assert saved["approval"]["merge_info"] is None and saved["pending_cleanup"] is None
    assert [e["event_type"] for e in saved["events"]].count("merge_failed") == 1
    assert not any(e["payload"]["merged"] for e in json.loads(engine.state_file.read_bytes())["outbox"].values())
    assert git(repo, "rev-parse", "HEAD") == head
    assert (merge.worktree / "result.txt").read_text() == "after\n"
    assert not engine.list_ready_cli_tasks()
    notify.assert_not_called()


def test_exact_trailer_before_staging_is_not_publication_proof(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger)
    monkeypatch.setattr(WorktreeManager, "merge_task", Mock(side_effect=SimulatedCrash))
    with pytest.raises(SimulatedCrash):
        approve(merge)
    intent = read_intent(merge)
    assert "staged_tree" not in intent
    (repo / "result.txt").write_text("after\n")
    git(repo, "commit", "-a", "-m", SUBJECT, "-m", f"Ajia-Merge-Id: {intent['merge_id']}")
    assert git(repo, "rev-parse", "HEAD^{tree}") == intent["expected_snapshot"][1]
    engine, dispatcher = open_ledger()
    assert dispatcher.reconcile_pending_merges() == 0
    assert engine.get_task(merge.tid)["pending_merge"] == intent
    assert merge.worktree.exists() and not engine.list_ready_cli_tasks()


def test_recovery_uses_combined_tree_when_target_advanced_before_approval(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger)
    (repo / "unrelated.txt").write_text("another change\n")
    git(repo, "add", "unrelated.txt")
    git(repo, "commit", "-m", "Advance target before approval")
    merge.head = git(repo, "rev-parse", "HEAD")
    failures = fail_finalize_save(merge, monkeypatch)
    assert not approve(merge)[0]
    published, = failures
    intent = read_intent(merge)
    assert intent["staged_tree"] != intent["expected_snapshot"][1]
    engine, dispatcher = open_ledger()
    assert dispatcher.reconcile_pending_merges() == 1
    assert_completed(merge, engine, published, "approval_granted")


def test_in_process_approve_reconciles_even_after_approval_expiry(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger)
    failures = fail_finalize_save(merge, monkeypatch)
    assert not approve(merge)[0]
    oid, = failures
    merge.engine._tasks[merge.tid].approval.expires_at = 0
    assert merge.engine.tick() == 0
    ok, saved = approve(merge)
    assert ok and saved == assert_completed(merge, merge.engine, oid, "approval_granted")
    assert git(repo, "rev-parse", "HEAD") == oid


@pytest.mark.parametrize("decision", ["reject", "rework", "cancel"])
def test_discard_action_reconciles_landed_merge(repo, open_ledger, monkeypatch, decision):
    merge = start_merge(repo, open_ledger)
    failures = fail_finalize_save(merge, monkeypatch)
    assert not approve(merge)[0]
    oid, = failures
    if decision == "cancel":
        ok, _ = merge.dispatcher.cancel_and_cleanup(merge.tid)
    else:
        ok, _ = merge.dispatcher.resolve_approval(merge.tid, merge.aid, decision, "ui", True, steer_note="Redo")
    assert not ok
    assert_completed(merge, merge.engine, oid, "approval_granted")


@pytest.mark.parametrize("amended", [False, True])
def test_auto_merge_replays_round_after_finalization_save_fails(repo, open_ledger, monkeypatch, amended):
    merge = start_merge(repo, open_ledger, auto=True)
    failures = fail_finalize_save(merge, monkeypatch)
    verdict = {"verdict": "approve", "risk_level": "low", "tests_passed": True, "summary": "Ready",
               "rework_instruction": "", "escalation_reason": ""}
    monkeypatch.setattr(merge.dispatcher, "_execute_cli_subprocess", Mock(return_value=json.dumps(verdict)))
    with pytest.raises(StateCommitError):
        merge.dispatcher._run_reviewer_and_gate(merge.tid, merge.changes, "edit", final_message="Updated result")
    oid, = failures
    intent = read_intent(merge)
    assert intent["merge_id"] == f"{merge.tid}:auto:r1"
    assert merge.engine.get_task(merge.tid)["status"] == "running"
    assert_failure_is_blocked(merge)
    engine, dispatcher = open_ledger()
    notify = Mock()
    monkeypatch.setattr(dispatcher, "_notify_hook", notify)
    if amended:
        (repo / "result.txt").write_text("changed since approval\n")
        git(repo, "commit", "--amend", "--no-edit", "-a")
        assert dispatcher.reconcile_pending_merges() == 0
        pending = engine.get_task(merge.tid)
        assert pending["status"] == "running" and pending["pending_merge"] == intent
        assert "人工核对" in pending["merge_error"]
        assert merge.worktree.exists() and not engine.list_ready_cli_tasks()
        notify.assert_not_called()
        # A human restores the original squash on the recorded target, keeping the edit elsewhere.
        git(repo, "switch", "-c", "amended")
        git(repo, "branch", "-f", "main", oid)
    assert engine.recover_orphaned_cli_tasks() == []  # Unresolved intents also survive an early orphan sweep.
    assert dispatcher.reconcile_pending_merges() == 1
    assert dispatcher.reconcile_pending_merges() == 0
    notify.assert_called_once()
    assert engine.recover_orphaned_cli_tasks() == []
    saved = assert_completed(merge, engine, oid, "ai_auto_approved")
    assert "merge_error" not in saved
    completed_round, = saved["rounds"]
    details = intent["round_details"]
    assert completed_round["outcome"] == "auto_approved"
    for field in ("checkpoint_ref", "snapshot", "changed_files", "diff_stat", "ai_review", "host_verification"):
        assert completed_round[field] == details[field]
    assert saved["final_message"] == "Updated result"
    assert saved["approval"]["diff_preview"] == intent["diff_preview"]


def test_intent_without_publication_is_cleared_and_retryable(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger)

    def stop_before_git(*args, merge_id, **kwargs):
        assert read_intent(merge)["merge_id"] == merge_id
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(WorktreeManager, "merge_task", stop_before_git)
        with pytest.raises(SimulatedCrash):
            approve(merge)
    assert git(repo, "rev-parse", "HEAD") == merge.head
    # A matching prefix and a matching subject are both insufficient evidence of publication.
    trailer = f"Ajia-Merge-Id: {merge.tid}:{merge.aid}"
    git(repo, "commit", "--allow-empty", "-m", trailer, "-m", f"{trailer}-other")
    engine, dispatcher = open_ledger()
    assert dispatcher.reconcile_pending_merges() == 0
    saved = engine.get_task(merge.tid)
    assert saved["pending_merge"] is None and saved["status"] == "waiting_for_approval"
    assert approve(merge, dispatcher)[0]
    assert_completed(merge, engine, git(repo, "rev-parse", "HEAD"), "approval_granted")


@pytest.mark.parametrize("checkout", ["unchanged", "advanced", "already restored", "locally edited"])
def test_recovery_rolls_back_owned_squash_staging(repo, open_ledger, monkeypatch, checkout):
    merge = start_merge(repo, open_ledger)
    if checkout == "advanced":
        (repo / "unrelated.txt").write_text("another change\n")
        git(repo, "add", "unrelated.txt")
        git(repo, "commit", "-m", "Unrelated change")
    head = git(repo, "rev-parse", "HEAD")
    commit_squash = WorktreeManager._commit_squash

    def stop_before_publication(*args, **kwargs):
        commit_squash(*args, **kwargs)
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(WorktreeManager, "_commit_squash", stop_before_publication)
        with pytest.raises(SimulatedCrash):
            approve(merge)
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "diff", "--cached", "--name-only") == "result.txt"
    if checkout == "already restored":
        # Simulate a second crash between restoring the index and deleting SQUASH_MSG.
        git(repo, "read-tree", "-m", "-u", git(repo, "write-tree"), head)
    engine, dispatcher = open_ledger()
    if checkout == "locally edited":
        (repo / "result.txt").write_text("local edit after crash\n")
        assert dispatcher.reconcile_pending_merge(merge.tid)[0] is False
        assert (repo / "result.txt").read_text() == "local edit after crash\n"
        assert engine.list_pending_merges() == [merge.tid]
    else:
        assert dispatcher.reconcile_pending_merge(merge.tid) is None
        assert git(repo, "status", "--porcelain") == ""
        saved = engine.get_task(merge.tid)
        assert saved["status"] == "waiting_for_approval" and saved["pending_merge"] is None
        assert approve(merge, dispatcher)[0]
        assert_completed(merge, engine, git(repo, "rev-parse", "HEAD"), "approval_granted")


@pytest.mark.parametrize("skip_worktree", [False, True])
def test_recovery_preserves_locally_deleted_squash_path(repo, open_ledger, monkeypatch, skip_worktree):
    merge = start_merge(repo, open_ledger)

    def stop_before_publication(*args, **kwargs):
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(WorktreeManager, "_commit_squash", stop_before_publication)
        with pytest.raises(SimulatedCrash):
            approve(merge)
    intent = read_intent(merge)
    assert git(repo, "show", "HEAD:result.txt") == "before"
    assert git(repo, "show", f"{intent['staged_tree']}:result.txt") == "after"
    result = repo / "result.txt"
    assert result.read_text() == "after\n"
    if skip_worktree:
        git(repo, "update-index", "--skip-worktree", result.name)
    result.unlink()
    assert git(repo, "status", "--porcelain") == ("M  result.txt" if skip_worktree else "MD result.txt")
    index_path = Path(git(repo, "rev-parse", "--absolute-git-dir")) / "index"
    index = index_path.read_bytes()

    engine, dispatcher = open_ledger()
    reconciled = dispatcher.reconcile_pending_merge(merge.tid)
    assert not result.exists()
    assert index_path.read_bytes() == index
    assert engine.get_task(merge.tid)["pending_merge"] == intent
    assert TaskEngine("test", engine.state_file).get_task(merge.tid)["pending_merge"] == intent
    assert reconciled is not None and not reconciled[0]


@pytest.mark.parametrize("squash_message", [None, "Squashed commit of the following:\n\ncommit "])
@pytest.mark.parametrize("advanced,index_only", [(False, False), (True, False), (False, True)])
def test_index_update_without_squash_message_is_recoverable(
    repo, open_ledger, monkeypatch, squash_message, advanced, index_only,
):
    user_file = repo / "user.txt"
    user_file.write_text("initial\n")
    git(repo, "add", user_file.name)
    git(repo, "commit", "-m", "Add user file")
    merge = start_merge(repo, open_ledger)
    if advanced:
        user_file.write_text("target advanced\n")
        git(repo, "add", user_file.name)
        git(repo, "commit", "-m", "Advance target")
    head = git(repo, "rev-parse", "HEAD")
    message_path = Path(git(repo, "rev-parse", "--absolute-git-dir")) / "SQUASH_MSG"
    stage_squash = WorktreeManager._stage_squash

    def interrupt_staging(cwd, *args, **kwargs):
        if cwd != repo:
            return stage_squash(cwd, *args, **kwargs)
        # Read the durable ledger before Git changes either the index or the checkout.
        engine, _ = open_ledger()
        intent = engine.get_task(merge.tid)["pending_merge"]
        assert intent["orig_target_head"] == head and intent["target_ref"] == "refs/heads/main"
        staged_tree = intent["staged_tree"]
        assert (staged_tree != merge.changes["snapshot"][1]) == advanced
        assert git(repo, "diff", "--cached", "--name-only") == ""
        git(repo, "read-tree", "-m", "-i" if index_only else "-u", head, staged_tree)
        if squash_message is not None:
            message_path.write_text(squash_message)
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(WorktreeManager, "_stage_squash", interrupt_staging)
        with pytest.raises(SimulatedCrash):
            approve(merge)
    assert git(repo, "diff", "--cached", "--name-only") == "result.txt"
    assert (message_path.read_text() if message_path.exists() else None) == squash_message
    user_file.write_text("local change after crash\n")
    notes = repo / "notes.txt"
    notes.write_text("untracked notes\n")
    engine, dispatcher = open_ledger()
    assert dispatcher.reconcile_pending_merge(merge.tid) is None
    assert engine.get_task(merge.tid)["pending_merge"] is None
    assert git(repo, "diff", "--cached", "--name-only") == ""
    assert (repo / "result.txt").read_text() == "before\n"
    assert user_file.read_text() == "local change after crash\n"
    git(repo, "add", user_file.name)
    git(repo, "commit", "-m", "Keep the local change")
    assert approve(merge, dispatcher)[0]
    assert_completed(merge, engine, git(repo, "rev-parse", "HEAD"), "approval_granted")
    assert user_file.read_text() == "local change after crash\n"
    assert notes.read_text() == "untracked notes\n"


def test_recovery_preserves_unattributed_file_written_before_index_update(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger, add_file=True)
    ambiguous_file = repo / "new.txt"

    def interrupt_staging(*args, **kwargs):
        ambiguous_file.write_text("interrupted checkout\n")
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(WorktreeManager, "_stage_squash", interrupt_staging)
        with pytest.raises(SimulatedCrash):
            approve(merge)
    assert git(repo, "diff", "--cached", "--name-only") == ""
    engine, dispatcher = open_ledger()
    assert not dispatcher.reconcile_pending_merge(merge.tid)[0]
    assert engine.list_pending_merges() == [merge.tid]
    assert ambiguous_file.read_text() == "interrupted checkout\n"
    saved_file = ambiguous_file.rename(repo / "saved.txt")
    assert approve(merge, dispatcher)[0]
    assert ambiguous_file.read_text() == "new task file\n"
    assert saved_file.read_text() == "interrupted checkout\n"


@pytest.mark.parametrize("recorded_staging", [False, True])
def test_recovery_leaves_unattributed_index_changes_in_place(repo, open_ledger, monkeypatch, recorded_staging):
    merge = start_merge(repo, open_ledger)

    def crash(*args, **kwargs):
        raise SimulatedCrash

    with monkeypatch.context() as patch:
        patch.setattr(WorktreeManager, "_commit_squash" if recorded_staging else "merge_task", crash)
        with pytest.raises(SimulatedCrash):
            approve(merge)
    user_file = repo / "user.txt"
    user_file.write_text("user staging\n")
    git(repo, "add", user_file.name)
    index_path = Path(git(repo, "rev-parse", "--absolute-git-dir")) / "index"
    index = index_path.read_bytes()
    engine, dispatcher = open_ledger()
    intent = engine.get_task(merge.tid)["pending_merge"]
    assert ("staged_tree" in intent) == recorded_staging
    assert not dispatcher.reconcile_pending_merge(merge.tid)[0]
    assert engine.get_task(merge.tid)["pending_merge"] == intent
    assert index_path.read_bytes() == index
    assert user_file.read_text() == "user staging\n"
    assert (repo / "result.txt").read_text() == ("after\n" if recorded_staging else "before\n")


def test_staging_intent_save_failure_leaves_target_index_untouched(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger)
    write = merge.engine._write_snapshot

    def fail_staging_record(snapshot):
        saved = next(task for task in json.loads(snapshot)["tasks"] if task["task_id"] == merge.tid)
        if "staged_tree" in (saved["pending_merge"] or {}):
            raise OSError("injected staging record write failure")
        write(snapshot)

    with monkeypatch.context() as patch:
        patch.setattr(merge.engine, "_write_snapshot", fail_staging_record)
        assert not approve(merge)[0]
    assert "staged_tree" not in read_intent(merge)
    assert git(repo, "rev-parse", "HEAD") == merge.head
    assert git(repo, "status", "--porcelain") == ""
    engine, dispatcher = open_ledger()
    assert dispatcher.reconcile_pending_merge(merge.tid) is None
    assert approve(merge, dispatcher)[0]


def test_write_ahead_failure_prevents_git_publication(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger)
    publish = Mock()
    monkeypatch.setattr(WorktreeManager, "merge_task", publish)
    monkeypatch.setattr(merge.engine, "_write_snapshot", Mock(side_effect=OSError("injected write-ahead failure")))
    ok, error = approve(merge)
    assert not ok and "合入意图落盘失败" in error
    publish.assert_not_called()
    assert git(repo, "rev-parse", "HEAD") == merge.head
    assert not merge.engine.list_pending_merges()


def test_reported_merge_failure_reconciles_if_ref_was_published(repo, open_ledger, monkeypatch):
    merge = start_merge(repo, open_ledger)
    publish = WorktreeManager.merge_task

    def fail_after_publish(*args, **kwargs):
        assert publish(*args, **kwargs)[0]
        return False, "injected ref hook failure after publication"

    monkeypatch.setattr(WorktreeManager, "merge_task", fail_after_publish)
    assert approve(merge)[0]
    assert_completed(merge, merge.engine, git(repo, "rev-parse", "HEAD"), "approval_granted")


def test_commit_hooks_cannot_strip_merge_trailer(repo, open_ledger):
    merge = start_merge(repo, open_ledger)
    hook = Path(git(repo, "rev-parse", "--absolute-git-dir")) / "hooks" / "commit-msg"
    hook.write_text('#!/bin/sh\nsed -i "/^Ajia-Merge-Id:/d" "$1"\n')
    hook.chmod(0o755)
    task = merge.engine.get_task(merge.tid)
    preflight = WorktreeManager.preflight_commit(task, merge.changes, merge_id=f"{merge.tid}:{merge.aid}")
    assert not preflight["all_passed"] and "Ajia-Merge-Id" in preflight["reason"]
    ok, failure = approve(merge)
    assert not ok and "Ajia-Merge-Id" in failure
    assert merge.worktree.exists() and git(repo, "rev-parse", "HEAD") == merge.head
    assert not merge.engine.list_pending_merges()
    assert git(repo, "status", "--porcelain") == ""
