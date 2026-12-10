"""Worktree bootstrap with real local Git and an in-memory task engine."""

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ajia_harness.cli_orchestrator import CliTaskDispatcher
from ajia_harness.cli_spec import resolve_cli_spec
from ajia_harness.task_engine import TaskEngine
from ajia_harness.worktree_manager import WorktreeManager


SECRET = "API_KEY=bootstrap-test-value\n"


def git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


def commit(repo, message):
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", message)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-b", "main")
    (root / ".gitignore").write_text(".env*\n/config/\n/deps/\n/escape\n/ignored-tracked\n")
    (root / "tracked.txt").write_text("original\n")
    (root / "ignored-tracked").write_text("tracked even though ignored\n")
    git(root, "add", ".")
    git(root, "add", "-f", "ignored-tracked")
    commit(root, "base")
    roles = tmp_path / "agents.json"
    roles.write_text("{}")
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles))
    return root


@pytest.fixture
def worktree(repo, tmp_path):
    path, branch, _, _ = WorktreeManager.create(repo, "includes", tmp_path / "worktrees")
    try:
        yield path
    finally:
        WorktreeManager.cleanup(repo, path, branch)


@pytest.fixture
def dispatch(tmp_path):
    engine = TaskEngine("test")
    dispatcher = CliTaskDispatcher(engine, worktree_root=tmp_path / "dispatched")
    try:
        yield engine, dispatcher
    finally:
        dispatcher.shutdown()


def set_rules(repo, text):
    (repo / ".worktreeinclude").write_text(text, encoding="utf-8")


def add_local_inputs(repo):
    (repo / ".env").write_text(SECRET)
    (repo / "deps").mkdir()
    (repo / "deps/version.txt").write_text("v1")


def test_copy_symlink_and_optional_paths(repo, worktree):
    add_local_inputs(repo)
    (repo / "config/nested").mkdir(parents=True)
    (repo / "config/nested/settings.ini").write_text("setting")
    (repo / "config/current").symlink_to(repo / "config/nested")
    set_rules(repo, "  # local setup\n\n.env\n copy:config/\nsymlink:deps\n.env.local\n")

    result = WorktreeManager.sync_worktree_includes(repo, worktree)

    assert result == {
        "applied": True, "copied": 2, "symlinked": 1, "skipped": 1,
        "total_bytes": len(SECRET) + len("setting"),
        "duration_sec": result["duration_sec"],
        "items": [
            {"path": ".env", "mode": "copy", "bytes": len(SECRET)},
            {"path": "config", "mode": "copy", "bytes": len("setting")},
            {"path": "deps", "mode": "symlink", "bytes": 0},
            {"path": ".env.local", "mode": "skipped", "bytes": 0},
        ],
    }
    assert result["duration_sec"] >= 0
    assert (worktree / ".env").read_text() == SECRET
    assert not (worktree / ".env").is_symlink()
    assert (worktree / "config/nested/settings.ini").read_text() == "setting"
    assert (worktree / "config/current").resolve() == worktree / "config/nested"
    assert (worktree / "deps").is_symlink()
    assert (worktree / "deps").resolve() == repo / "deps"
    assert not (worktree / ".env.local").exists()
    assert SECRET.strip() not in json.dumps(result)
    assert not WorktreeManager.inspect_changes(worktree)["has_changes"]


@pytest.mark.parametrize("entry", ["../secret", "/etc/passwd", ".git/config", "nested/.git/config", "a\\b", "a\x00b"])
def test_invalid_paths_are_rejected_even_when_missing(repo, worktree, entry):
    set_rules(repo, entry)

    with pytest.raises(ValueError, match="Invalid worktree include path"):
        WorktreeManager.sync_worktree_includes(repo, worktree)


@pytest.mark.parametrize("entry", ["escape", "symlink:escape", "copy:config"])
def test_external_symlink_escape_is_rejected(repo, worktree, tmp_path, entry):
    secret = tmp_path / "outside"
    secret.write_text(SECRET)
    (repo / "escape").symlink_to(secret)
    (repo / "config").mkdir()
    (repo / "config/escape").symlink_to(secret)
    set_rules(repo, entry)

    with pytest.raises(ValueError, match="escapes repository") as error:
        WorktreeManager.sync_worktree_includes(repo, worktree)
    assert SECRET.strip() not in str(error.value)


def test_rules_file_cannot_be_a_symlink_to_local_secrets(repo, worktree):
    (repo / ".env").write_text(SECRET)
    (repo / ".worktreeinclude").symlink_to(".env")

    with pytest.raises(ValueError, match="must be a regular file") as error:
        WorktreeManager.sync_worktree_includes(repo, worktree)
    assert SECRET.strip() not in str(error.value)


@pytest.mark.parametrize(("entry", "error"), [
    ("visible", "must be Git-ignored"),
    ("ignored-tracked", "tracked by Git"),
    ("config", "tracked by Git"),
])
def test_only_ignored_untracked_paths_are_allowed(repo, worktree, entry, error):
    (repo / "visible").write_text("untracked but visible")
    (repo / "config").mkdir()
    (repo / "config/tracked").write_text("tracked inside an ignored directory")
    git(repo, "add", "-f", "config/tracked")
    set_rules(repo, entry)

    with pytest.raises(ValueError, match=error):
        WorktreeManager.sync_worktree_includes(repo, worktree)


def test_local_only_ignore_rule_is_still_excluded_from_snapshot(repo, worktree):
    (repo / ".gitignore").write_text("/scratch\n")
    (repo / "scratch").write_text(SECRET)
    set_rules(repo, "scratch")

    WorktreeManager.sync_worktree_includes(repo, worktree)

    assert (worktree / "scratch").read_text() == SECRET
    assert not WorktreeManager.inspect_changes(worktree)["has_changes"]


@pytest.mark.parametrize("limit", ["max_file_bytes", "max_total_bytes", "max_files"])
def test_copy_limits_across_rules_and_nested_files(repo, worktree, tmp_path, limit):
    (repo / ".env").write_text("123")
    (repo / "config").mkdir()
    (repo / "config/settings.ini").write_text("456")
    set_rules(repo, ".env\nconfig")
    roles = tmp_path / "trusted.json"
    amount = {"max_file_bytes": 2, "max_total_bytes": 5, "max_files": 1}[limit]
    roles.write_text(json.dumps({"repo_worktree_include": {str(repo): {limit: amount}}}))

    with pytest.raises(ValueError, match=rf"exceeds {limit}.*Use symlink:"):
        WorktreeManager.sync_worktree_includes(repo, worktree, roles_file=roles)


@pytest.mark.parametrize("mode", ["list", "disabled", "trusted_only"])
def test_trusted_config_matches_normalized_repo_and_controls_rules(repo, worktree, tmp_path, monkeypatch, mode):
    add_local_inputs(repo)
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    monkeypatch.chdir(tmp_path)
    entries = ["copy:deps", "symlink:./deps/"]
    config = {
        "list": entries,
        "disabled": {"enabled": False, "entries": entries},
        "trusted_only": {"include_repo_file": False, "entries": entries, "max_files": 0},
    }
    (tmp_path / "agents.json").write_text(json.dumps({
        "repo_worktree_include": {"alias/.": config[mode], "different-repo": ["../invalid"]},
    }))
    set_rules(repo, "copy:deps\n.env" if mode == "list" else "../invalid")

    result = WorktreeManager.sync_worktree_includes(repo, worktree)

    assert result["applied"] is (mode != "disabled")
    assert result["symlinked"] == (mode != "disabled")
    assert result["copied"] == (mode == "list")
    assert (worktree / "deps").is_symlink() is (mode != "disabled")
    assert (worktree / ".env").is_file() is (mode == "list")


@pytest.mark.parametrize("sandbox", ["read-only", "workspace-write"])
@pytest.mark.parametrize("key", ["worktree_include", "repo_worktree_include"])
def test_review_policy_cannot_inject_include_rules(repo, sandbox, key):
    ok, error = resolve_cli_spec("task", str(repo), sandbox=sandbox, review_policy={key: []})
    assert not ok
    assert key in error and "trusted agents.json" in error


def test_dispatcher_cleans_failed_bootstrap_before_hooks(repo, dispatch, monkeypatch):
    engine, dispatcher = dispatch
    (repo / ".env").write_text(SECRET)
    # A sparse file exercises the default limit without writing 20 MiB of data.
    with (repo / ".env.big").open("wb") as stream:
        stream.truncate(20 * 1024**2 + 1)
    set_rules(repo, ".env\n.env.big")
    hook = Mock()
    dispatcher.hook_runner.register("on_worktree_create", hook)
    coder = Mock()
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", coder)
    task_id = engine.start_cli_task("bootstrap", str(repo), sandbox="workspace-write")["task_id"]

    dispatcher._run_task(task_id)

    hook.assert_not_called()
    coder.assert_not_called()
    task = engine.get_task(task_id)
    assert task["status"] == "failed"
    assert task["error"].startswith("worktree_include_failed: ")
    assert "max_file_bytes" in task["error"]
    assert any(task["error"] in str(event) for event in task["events"])
    assert SECRET.strip() not in json.dumps(task)
    assert not (dispatcher.worktree_root / task_id).exists()
    assert not git(repo, "branch", "--list", f"task/{task_id}")
    assert task_id not in git(repo, "worktree", "list", "--porcelain")
    assert (repo / ".env").read_text() == SECRET


@pytest.mark.parametrize("rules", [None, " # no rules\n", ".env.optional"])
def test_dispatcher_reports_empty_or_skipped_rules_only_when_configured(repo, dispatch, monkeypatch, rules):
    engine, dispatcher = dispatch
    if rules is not None:
        set_rules(repo, rules)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", Mock(return_value="done"))
    task_id = engine.start_cli_task("bootstrap", str(repo), sandbox="workspace-write")["task_id"]

    dispatcher._run_task(task_id)

    task = engine.get_task(task_id)
    assert task["status"] == "waiting_for_approval"
    events = [event for event in task["events"] if event["event_type"] == "worktree_bootstrap"]
    if rules is None:
        assert not events
    else:
        event, = events
        assert event["data"]["skipped"] == (rules == ".env.optional")


def test_dispatcher_bootstraps_before_hook_and_coder_and_squash_excludes_inputs(repo, dispatch, monkeypatch):
    engine, dispatcher = dispatch
    add_local_inputs(repo)
    set_rules(repo, ".env\nsymlink:deps")
    observed = []

    def check_inputs(path):
        assert (path / ".env").read_text() == SECRET
        assert (path / "deps").is_symlink()
        assert (path / "deps/version.txt").read_text() == "v1"

    def hook(context):
        check_inputs(Path(context["worktree_path"]))
        task = engine.get_task(context["task_id"])
        assert [event["event_type"] for event in task["events"]][-2:] == ["worktree_bootstrap", "started"]
        assert task["worktree_path"] == context["worktree_path"]
        observed.append("hook")

    def coder(task_id, cmd, cwd, timeout):
        path = Path(cwd)
        check_inputs(path)
        # Even an updated ignore file and a forced staging operation cannot add bootstrap inputs to the snapshot.
        (path / ".gitignore").write_text("# changed by the task\n")
        git(path, "add", "-f", ".env", "deps")
        (path / "result.txt").write_text("ready\n")
        observed.append("coder")
        return "done"

    dispatcher.hook_runner.register("on_worktree_create", hook)
    monkeypatch.setattr(dispatcher, "_execute_cli_subprocess", coder)
    task_id = engine.start_cli_task("bootstrap", str(repo), sandbox="workspace-write")["task_id"]
    dispatcher._run_task(task_id)

    assert observed == ["hook", "coder"]
    task = engine.get_task(task_id)
    assert task["status"] == "waiting_for_approval"
    worktree = Path(task["worktree_path"])
    changes = WorktreeManager.inspect_changes(worktree, base_commit=task["base_commit"])
    assert set(changes["changed_files"]) == {".gitignore", "result.txt"}
    assert set(task["approval"]["changed_files"]) == {".gitignore", "result.txt"}
    assert SECRET.strip() not in changes["diff_preview"]
    assert "diff --git a/.env" not in changes["diff_preview"]
    assert "diff --git a/deps" not in changes["diff_preview"]
    assert SECRET.strip() not in json.dumps(task)
    bootstrap, = [event for event in task["events"] if event["event_type"] == "worktree_bootstrap"]
    activity, = [entry for entry in task["live_activity"]["recent"] if entry["summary"] == bootstrap["message"]]
    assert activity["source"] == "system" and activity["kind"] == "command"
    assert (bootstrap["data"]["copied"], bootstrap["data"]["symlinked"]) == (1, 1)

    ok, result = dispatcher.resolve_approval(task_id, task["approval"]["approval_id"], "approve", "test", True)

    assert ok, result
    assert engine.get_task(task_id)["status"] == "completed"
    assert not worktree.exists()
    assert set(git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()) == {
        ".gitignore", "result.txt",
    }
    assert ".env" not in git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert "deps" not in git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert (repo / ".env").read_text() == SECRET
    assert (repo / "deps/version.txt").read_text() == "v1"


def test_committed_bootstrap_path_blocks_snapshot_and_merge(repo, worktree):
    add_local_inputs(repo)
    set_rules(repo, ".env")
    WorktreeManager.sync_worktree_includes(repo, worktree)
    head = git(repo, "rev-parse", "HEAD")
    git(worktree, "add", "-f", ".env")
    commit(worktree, "unexpected local config")

    with pytest.raises(RuntimeError, match="工作树预热路径已被 Git 提交"):
        WorktreeManager.inspect_changes(worktree)
    ok, error = WorktreeManager.merge_and_cleanup(repo, worktree, "task/includes", "includes", None)
    assert not ok and "工作树预热路径已被 Git 提交" in error
    assert SECRET.strip() not in error
    assert git(repo, "rev-parse", "HEAD") == head


def test_cleanup_fallback_unlinks_shared_directory(repo, worktree, monkeypatch):
    add_local_inputs(repo)
    set_rules(repo, "symlink:deps")
    WorktreeManager.sync_worktree_includes(repo, worktree)
    git_method = WorktreeManager._git

    def git_with_failed_remove(root, *args):
        if args[:2] == ("worktree", "remove"):
            return subprocess.CompletedProcess(args, 1, "", "simulated Git failure")
        return git_method(root, *args)

    with monkeypatch.context() as patch:
        patch.setattr(WorktreeManager, "_git", staticmethod(git_with_failed_remove))
        WorktreeManager.cleanup(repo, worktree, "task/includes")

    assert not worktree.exists()
    assert not git(repo, "branch", "--list", "task/includes")
    assert (repo / "deps/version.txt").read_text() == "v1"
