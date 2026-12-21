"""Git worktree isolation, snapshot inspection, and squash merges."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, NamedTuple

from .cli_spec import resolve_commit_subject
from .paths import resolve_roles_file
from .diff_parser import parse_unified_diff
from .platform_support import open_without_following, start_isolated_process, terminate_process_group
from .review_policy import _canonical_repo_keys, check_build_contract


_INCLUDE_LIMITS = {"max_file_bytes": 20 * 1024**2, "max_total_bytes": 100 * 1024**2, "max_files": 5000}
_INCLUDE_MANIFEST = "ajia-worktree-includes.json"
_CHECKPOINT_NAMESPACE = "refs/ajia-checkpoints"
_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_CHECKPOINT_REF = re.compile(rf"{_CHECKPOINT_NAMESPACE}/{_TASK_ID.pattern}/r[1-9][0-9]*")
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_COMMIT_NAME = "Local CLI Orchestrator"
_COMMIT_EMAIL = "orchestrator@localhost"
_COMMIT_IDENTITY = ("-c", f"user.name={_COMMIT_NAME}", "-c", f"user.email={_COMMIT_EMAIL}")
_COMMIT_HOOKS = ("pre-commit", "prepare-commit-msg", "commit-msg")
_SQUASH_DIFF = ("--no-ext-diff", "--no-textconv", "--ignore-submodules=none", "--name-status", "-z")

_SNAPSHOT_ERROR = "工作区与已审查快照不一致，请重新验证和审查"
_GIT_ERRORS = (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError)


class _MergeRejected(RuntimeError):
    pass


class _MergeInputs(NamedTuple):
    target_head: str
    effective_base: str
    task_tree: str
    task_paths: set[str]

    @property
    def target_advanced(self) -> bool:
        return self.target_head != self.effective_base


def _git_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _commit_environment() -> dict[str, str]:
    return {
        **_git_environment(),
        "GIT_AUTHOR_NAME": _COMMIT_NAME,
        "GIT_AUTHOR_EMAIL": _COMMIT_EMAIL,
        "GIT_COMMITTER_NAME": _COMMIT_NAME,
        "GIT_COMMITTER_EMAIL": _COMMIT_EMAIL,
    }


def _worktree_include_config(repo_root: Path, roles_file: Path | None) -> dict[str, Any]:
    config_path = resolve_roles_file(roles_file)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise ValueError("Cannot read trusted worktree include configuration") from None
    if not isinstance(raw, dict):
        raise ValueError("Trusted agents.json must contain an object")
    repo_configs = raw.get("repo_worktree_include", {})
    if not isinstance(repo_configs, dict):
        raise ValueError("repo_worktree_include must map repository paths to configurations")
    repo_key = _canonical_repo_keys(str(repo_root))[-1]
    config = {}
    for key, value in repo_configs.items():
        if _canonical_repo_keys(key)[-1] == repo_key:
            config = {"entries": value} if isinstance(value, list) else value
    if not isinstance(config, dict):
        raise ValueError("Repository worktree include configuration must be a list or object")
    return config


def _parse_worktree_include(line: str) -> tuple[Path, str] | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    mode = "copy"
    if line.startswith(("copy:", "symlink:")):
        mode, line = line.split(":", 1)
        line = line.strip()
    path = Path(line)
    if (
        not path.parts or path.is_absolute() or PureWindowsPath(line).drive
        or "\x00" in line or "\\" in line
        or any(part == ".." or part.casefold() == ".git" for part in path.parts)
    ):
        raise ValueError("Invalid worktree include path")
    return path, mode


def _resolve_include_source(root: Path, source: Path) -> Path:
    resolved = source.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("Worktree include source escapes repository")
    if any(part.casefold() == ".git" for part in resolved.relative_to(root).parts):
        raise ValueError("Worktree include source points to Git metadata")
    return resolved


class WorktreeManager:
    """Manage per-task git worktrees for low-overhead workspace-write isolation."""

    _repo_locks_guard = threading.Lock()
    _repo_locks: dict[str, threading.RLock] = {}

    @classmethod
    def _repo_lock(cls, repo_root: Path) -> threading.RLock:
        common = cls._git(repo_root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        key = str(Path(common.stdout.rstrip("\n")).resolve()) if common.returncode == 0 else str(repo_root.resolve())
        with cls._repo_locks_guard:
            lock = cls._repo_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                cls._repo_locks[key] = lock
            return lock

    @staticmethod
    def _git(
        cwd: Path, *args: str, timeout: int = 20, stdin: bytes | None = None, env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", "-C", str(cwd), *args],
            stdin=subprocess.DEVNULL if stdin is None else None,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            env=_git_environment() if env is None else env,
        )
        # NUL-delimited paths must retain whitespace, and undecodable names must block review.
        return subprocess.CompletedProcess(
            result.args, result.returncode, result.stdout.decode("utf-8", "strict" if "-z" in args else "replace"),
            result.stderr.decode("utf-8", "replace"),
        )

    @classmethod
    def _git_output(cls, cwd: Path, *args: str, stdin: bytes | None = None) -> str:
        result = cls._git(cwd, *args) if stdin is None else cls._git(cwd, *args, stdin=stdin)
        if result.returncode:
            raise RuntimeError(f"git {args[0]} failed: {result.stderr.strip() or result.stdout.strip()}")
        return result.stdout

    @classmethod
    def resolve_commit_id(cls, repo_root: str | None, recorded: str) -> str | None:
        """Expand the recorded merge in its source repository, even if HEAD moved."""
        if not isinstance(recorded, str):
            return None
        if _OBJECT_ID.fullmatch(recorded):
            return recorded
        if not repo_root or not re.fullmatch(r"[0-9a-f]{4,63}", recorded):
            return None
        try:
            result = cls._git(Path(repo_root), "rev-parse", "--verify", f"{recorded}^{{commit}}", timeout=2)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return None
        oid = result.stdout.strip()
        return oid if result.returncode == 0 and _OBJECT_ID.fullmatch(oid) and oid.startswith(recorded) else None

    @classmethod
    def ensure_git_repo(cls, repo_root: Path) -> str:
        if not repo_root.exists():
            raise RuntimeError(f"Repository path does not exist: {repo_root}")
        inside = cls._git(repo_root, "rev-parse", "--is-inside-work-tree")
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            raise RuntimeError(f"workspace-write requires a git repository: {repo_root}")
        head = cls._git(repo_root, "rev-parse", "--verify", "HEAD")
        if head.returncode != 0:
            raise RuntimeError(f"Git repository has no commits (HEAD missing): {repo_root}")
        branch = cls._git(repo_root, "symbolic-ref", "--short", "HEAD")
        return branch.stdout.strip() if branch.returncode == 0 else head.stdout.strip()

    @classmethod
    def create(cls, repo_root: Path, task_id: str, worktree_root: Path) -> tuple[Path, str, str, str]:
        with cls._repo_lock(repo_root):
            base_branch = cls.ensure_git_repo(repo_root)
            base_commit = cls._git(repo_root, "rev-parse", "--verify", "HEAD").stdout.strip()
            worktree_root.mkdir(parents=True, exist_ok=True)
            worktree_path = (worktree_root / task_id).resolve()
            branch_name = f"task/{task_id}"
            if worktree_path.exists():
                cls.cleanup(repo_root, worktree_path, branch_name)
            res = cls._git(repo_root, "worktree", "add", "-b", branch_name, str(worktree_path), base_commit)
            if res.returncode != 0:
                raise RuntimeError(f"git worktree add failed: {res.stderr.strip() or res.stdout.strip()}")
            return worktree_path, branch_name, base_branch, base_commit

    @classmethod
    def _require_untracked_include(cls, root: Path, path: Path) -> None:
        name = path.as_posix()
        tracked = cls._git(root, "--literal-pathspecs", "ls-files", "-z", "--", name)
        if tracked.returncode:
            raise ValueError(f"Cannot check Git tracking for worktree include: {name!r}")
        if tracked.stdout:
            raise ValueError(f"Worktree include path is tracked by Git: {name!r}")

    @classmethod
    def sync_worktree_includes(
        cls, repo_root: Path, worktree_path: Path, *, roles_file: Path | None = None,
    ) -> dict[str, Any]:
        """Warm a new worktree with ignored local files and return metadata only."""
        started = time.monotonic()
        summary: dict[str, Any] = dict(applied=False, copied=0, symlinked=0, skipped=0, total_bytes=0, items=[])
        try:
            config = _worktree_include_config(repo_root, roles_file)
            enabled, include_repo_file = config.get("enabled", True), config.get("include_repo_file", True)
            if not isinstance(enabled, bool):
                raise ValueError("Worktree include enabled must be a boolean")
            if not enabled:
                return summary
            if not isinstance(include_repo_file, bool):
                raise ValueError("Worktree include include_repo_file must be a boolean")
            entries = config.get("entries", [])
            if not isinstance(entries, list) or any(not isinstance(entry, str) for entry in entries):
                raise ValueError("Worktree include entries must be a list of strings")
            limits = {key: config.get(key, default) for key, default in _INCLUDE_LIMITS.items()}
            for key, limit in limits.items():
                if type(limit) is not int or limit < 0:
                    raise ValueError(f"Worktree include {key} must be a non-negative integer")

            root = repo_root.resolve()
            repo_file = root / ".worktreeinclude"
            repo_entries = []
            if include_repo_file and (repo_file.exists() or repo_file.is_symlink()):
                if repo_file.is_symlink() or not repo_file.is_file():
                    raise ValueError(".worktreeinclude must be a regular file")
                repo_entries = repo_file.read_text(encoding="utf-8").split("\n")
                summary["applied"] = True
            summary["applied"] |= bool(entries)

            rules = {}
            for entry in (*repo_entries, *entries):
                rule = _parse_worktree_include(entry)
                if rule is not None:
                    path, mode = rule
                    rules[path] = mode
            if not rules:
                return summary

            worktree = worktree_path.resolve()
            if worktree == root or worktree_path.is_symlink():
                raise ValueError("Worktree includes require a separate worktree")
            sources = {}
            for path, mode in rules.items():
                origin = root / path
                source = _resolve_include_source(root, origin)
                if not source.exists():
                    continue
                source_path = source.relative_to(root)
                if worktree.is_relative_to(source) or source.is_relative_to(worktree):
                    raise ValueError(f"Worktree include source overlaps the worktree: {path.as_posix()!r}")
                is_dir = source.is_dir()
                if not (is_dir or source.is_file()):
                    raise ValueError(f"Unsupported worktree include file type: {path.as_posix()!r}")
                cls._require_untracked_include(root, path)
                # Prefix ./ so a leading colon in the filename stays literal.
                ignored = cls._git(root, "check-ignore", "--no-index", "-q", "--", f"./{path.as_posix()}")
                if ignored.returncode:
                    raise ValueError(f"Worktree include path must be Git-ignored: {path.as_posix()!r}")
                if mode == "symlink" and source != origin:
                    cls._require_untracked_include(root, source_path)
                cls._require_untracked_include(worktree, path)
                dest = worktree / path
                if dest.exists() or any((worktree / part).is_symlink() for part in (path, *path.parents)):
                    raise ValueError(f"Worktree include destination already exists or crosses a link: {path.as_posix()!r}")
                sources[path] = source

            for path in sources:
                if any(parent in sources and rules[parent] == "symlink" for parent in path.parents):
                    raise ValueError(f"Worktree include destination crosses another link rule: {path.as_posix()!r}")

            if sources:
                git_dir = cls._git(worktree, "rev-parse", "--absolute-git-dir")
                if git_dir.returncode:
                    raise ValueError("Cannot locate Git metadata for worktree includes")
                manifest = Path(git_dir.stdout.rstrip("\n")) / _INCLUDE_MANIFEST
                with manifest.open("x", encoding="utf-8") as stream:
                    json.dump([p.as_posix() for p in sources], stream)

            file_count = 0
            for path, mode in sorted(rules.items(), key=lambda item: len(item[0].parts)):
                source = sources.get(path)
                dest = worktree / path
                size = 0
                if source is None:
                    mode = "skipped"
                    summary["skipped"] += 1
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if mode == "symlink":
                        dest.symlink_to(source, target_is_directory=source.is_dir())
                        summary["symlinked"] += 1
                    else:
                        file_count, size = cls._copy_worktree_include(
                            root, worktree, path, source, sources, limits, file_count, summary["total_bytes"],
                        )
                        summary["copied"] += 1
                        summary["total_bytes"] += size
                summary["items"].append({"path": path.as_posix(), "mode": mode, "bytes": size})
            return summary
        except (OSError, RuntimeError, subprocess.TimeoutExpired, UnicodeError):
            # Avoid propagating decoder input, subprocess diagnostics, or filesystem details.
            raise ValueError("Cannot read or write worktree includes") from None
        finally:
            summary["duration_sec"] = time.monotonic() - started

    @staticmethod
    def _copy_worktree_include(
        root: Path, worktree: Path, path: Path, source: Path, sources: dict[Path, Path],
        limits: dict[str, int], file_count: int, total_bytes: int,
    ) -> tuple[int, int]:
        start_bytes = total_bytes

        def check(limit: str, used: int) -> None:
            if used > limits[limit]:
                raise ValueError(
                    f"Worktree include {path.as_posix()!r} exceeds {limit} ({limits[limit]}). "
                    f"Use symlink:{path.as_posix()} for large dependencies"
                )

        def copy_item(src: Path, rel: Path) -> None:
            nonlocal file_count, total_bytes
            if rel != path and rel in sources:
                return
            if rel.name.casefold() == ".git":
                raise ValueError("Worktree include directory contains Git metadata")
            dest = worktree / rel
            info = src.lstat()
            if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    and not stat.S_ISLNK(info.st_mode)):
                raise ValueError(f"Unsupported worktree include reparse point: {rel.as_posix()!r}")
            if stat.S_ISDIR(info.st_mode):
                dest.mkdir()
                for child in src.iterdir():
                    copy_item(child, rel / child.name)
                return

            file_count += 1
            check("max_files", file_count)
            if stat.S_ISLNK(info.st_mode):
                target = _resolve_include_source(root, src)
                if target.is_relative_to(source):
                    target_dest = worktree / path / target.relative_to(source)
                else:
                    target_dest = worktree / target.relative_to(root)
                dest.symlink_to(os.path.relpath(target_dest, dest.parent))
                return
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Unsupported worktree include file type: {rel.as_posix()!r}")

            check("max_file_bytes", info.st_size)
            check("max_total_bytes", total_bytes + info.st_size)
            copied = 0
            with os.fdopen(open_without_following(src), "rb") as input_file:
                if not stat.S_ISREG(os.fstat(input_file.fileno()).st_mode):
                    raise ValueError("Worktree include source changed during copy")
                with os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output_file:
                    while chunk := input_file.read(1024**2):
                        copied += len(chunk)
                        check("max_file_bytes", copied)
                        check("max_total_bytes", total_bytes + copied)
                        output_file.write(chunk)
            total_bytes += copied
            shutil.copystat(src, dest, follow_symlinks=False)

        copy_item(source, path)
        return file_count, total_bytes - start_bytes

    @classmethod
    def inspect_changes(
        cls,
        worktree_path: Path,
        base_commit: str | None = None,
        max_diff_chars: int = 8000,
        snapshot: tuple[str, str] | None = None,
    ) -> dict[str, Any]:
        head_sha, tree_sha = snapshot if snapshot is not None else cls.review_snapshot(worktree_path)
        diff_ref = base_commit or head_sha

        def git(*args: str) -> str:
            result = cls._git(worktree_path, *args)
            if result.returncode:
                raise RuntimeError(f"git {args[0]} failed in worktree: {result.stderr.strip()}")
            return result.stdout

        ahead_commits = int(git("rev-list", "--count", f"{base_commit}..{head_sha}")) if base_commit else 0

        diff_args = ("diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none")
        changed_files, deleted_files = cls._parse_name_status(git(*diff_args, "--name-status", "-z", diff_ref, tree_sha))

        if not changed_files and ahead_commits == 0:
            return {
                "has_changes": False,
                "changed_files": [],
                "diff_stat": "",
                "diff_preview": "",
                "total_diff_lines": 0,
                "deleted_files": [],
                "snapshot": (head_sha, tree_sha),
            }

        stat = git(*diff_args, "--stat", diff_ref, tree_sha).strip()
        if ahead_commits > 0:
            log_out = cls._git(worktree_path, "log", "--oneline", f"{diff_ref}..{head_sha}").stdout.strip()
            if log_out:
                stat = f"Commits on branch ({ahead_commits}):\n{log_out}\n\n{stat}".strip()

        diff_full = git(*diff_args, diff_ref, tree_sha)
        parsed = parse_unified_diff(diff_full, changed_files)
        if len(diff_full) > max_diff_chars:
            diff_preview = diff_full[:max_diff_chars] + f"\n... [truncated {len(diff_full) - max_diff_chars} chars]"
        else:
            diff_preview = diff_full
        return {
            "has_changes": True,
            "changed_files": changed_files,
            "touched_paths": changed_files,
            "diff_stat": stat,
            "diff_preview": diff_preview,
            "total_diff_lines": parsed["total_additions"] + parsed["total_deletions"],
            "deleted_files": deleted_files,
            "snapshot": (head_sha, tree_sha),
        }

    @staticmethod
    def _parse_name_status(output: str) -> tuple[list[str], list[str]]:
        fields = iter(output.split("\0")[:-1])
        changed, deleted = [], []
        for status, path in zip(fields, fields):
            changed.append(path)
            if status.startswith(("R", "C")):
                changed.append(next(fields))
            if status == "D":
                deleted.append(path)
        return list(dict.fromkeys(changed)), deleted

    @classmethod
    def review_snapshot(cls, worktree_path: Path) -> tuple[str, str]:
        """Capture all mergeable content (including binary files/modes) without changing the index."""
        git_dir = cls._git(worktree_path, "rev-parse", "--absolute-git-dir")
        if git_dir.returncode:
            raise RuntimeError(f"审查快照失败：{git_dir.stderr.strip()}")
        manifest = Path(git_dir.stdout.rstrip("\n")) / _INCLUDE_MANIFEST
        try:
            includes = json.loads(manifest.read_text(encoding="utf-8"))
        except FileNotFoundError:
            includes = []
        except (OSError, ValueError):
            raise RuntimeError("审查快照失败：无法读取工作树预热路径") from None
        if not isinstance(includes, list) or any(not isinstance(path, str) or not path for path in includes):
            raise RuntimeError("审查快照失败：工作树预热路径记录无效")
        with tempfile.TemporaryDirectory(prefix="review-index-") as directory:
            env = {**_git_environment(), "GIT_INDEX_FILE": str(Path(directory) / "index")}
            # Run Git from the temporary directory with an explicit work tree and index.
            command = ["git", "-C", directory, "--git-dir", git_dir.stdout.rstrip("\n"),
                       "--work-tree", str(worktree_path.resolve())]

            def git(*args: str, stdin: bytes | None = None) -> bytes:
                result = subprocess.run([*command, *args], env=env, input=stdin, capture_output=True, timeout=20)
                if result.returncode:
                    raise RuntimeError(f"审查快照失败：{result.stderr.decode('utf-8', 'replace').strip()}")
                return result.stdout

            head = git("rev-parse", "HEAD").decode("ascii").strip()
            git("read-tree", head)
            if includes:
                if git("ls-files", "-z", "--", *(f":(literal){path}" for path in includes)):
                    raise RuntimeError("审查快照失败：工作树预热路径已被 Git 提交")
                # Git add treats explicitly named ignored paths as errors, even
                # with an exclusion pathspec. Filter the untracked list first.
                git("add", "-u")
                untracked = git(
                    "ls-files", "--others", "--exclude-standard", "-z", "--",
                    *(f":(exclude,literal){path}" for path in includes),
                )
                if untracked:
                    git("--literal-pathspecs", "add", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=untracked)
            else:
                git("add", "-A")
            return head, git("write-tree").decode("ascii").strip()

    @classmethod
    def _commit_hook_paths(cls, repo_root: Path) -> tuple[Path, Path] | None:
        root = cls._git(repo_root, "rev-parse", "--show-toplevel")
        if root.returncode != 0:
            return None
        top = Path(root.stdout.removesuffix("\n"))
        configured = cls._git(top, "config", "--path", "--get", "core.hooksPath")
        if configured.returncode == 1:
            default = cls._git_output(top, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
            return top, Path(default.removesuffix("\n"))
        if configured.returncode != 0:
            raise RuntimeError(configured.stderr.strip() or "无法读取 core.hooksPath")
        # Git resolves relative hook paths from the target root, including in a linked worktree.
        # For an explicitly empty setting, it constructs /<hook-name>.
        return top, top / (configured.stdout.removesuffix("\n") or "/")

    @staticmethod
    def _changes_commit_hooks(top: Path, hooks: Path, changed_files: list[str]) -> bool:
        watched = set()
        for candidate in (hooks, *(hooks / name for name in _COMMIT_HOOKS)):
            watched.update((Path(os.path.abspath(candidate)), candidate.resolve()))
            # A task can also replace an intermediate symlink to redirect an unchanged hook path.
            for _ in range(40):
                link = next((part for part in (*reversed(candidate.parents), candidate) if part.is_symlink()), None)
                if link is None:
                    break
                watched.add(Path(os.path.abspath(link)))
                candidate = (link.parent / link.readlink()) / candidate.relative_to(link)
        watched = {path for path in watched if path.is_relative_to(top)}
        for name in changed_files:
            path = top / name
            if any(path.is_relative_to(hook_path) or hook_path.is_relative_to(path) for hook_path in watched):
                return True
        return False

    @staticmethod
    def _run_preflight_command(
        cwd: Path, args: tuple[str, ...], env: dict[str, str], deadline: float,
        cancelled: Callable[[], bool],
    ) -> dict[str, Any]:
        started = time.monotonic()
        returncode = None
        with tempfile.TemporaryFile() as output:
            if not cancelled() and started < deadline:
                proc = start_isolated_process(
                    ["git", *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT,
                )
                try:
                    while not cancelled() and (remaining := deadline - time.monotonic()) > 0:
                        try:
                            returncode = proc.wait(timeout=min(0.1, remaining))
                            break
                        except subprocess.TimeoutExpired:
                            continue
                finally:
                    terminate_process_group(proc)
                    proc.wait()
            was_cancelled = cancelled()
            timed_out = returncode is None and not was_cancelled
            output.seek(max(0, output.tell() - 4000))
            return {
                "passed": returncode == 0 and not was_cancelled, "returncode": returncode,
                "timed_out": timed_out, "cancelled": was_cancelled,
                "duration_sec": time.monotonic() - started,
                "output_tail": output.read().decode("utf-8", "replace").strip(),
            }

    @classmethod
    def preflight_commit(
        cls, task: dict[str, Any], changes: dict[str, Any], *, timeout_sec: float = 20,
        cancelled: Callable[[], bool] = lambda: False, on_run: Callable[[], None] = lambda: None,
        merge_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Run the target's commit hooks against the task's squash in a disposable worktree."""
        worktree = task.get("worktree_path")
        if not cls.has_worktree(worktree) or cancelled():
            return None
        repo_root = Path(task["cli_spec"]["repo_root"])
        location = cls._commit_hook_paths(repo_root)
        if location is None:
            return None
        top, hooks = location
        hooks_changed = cls._changes_commit_hooks(top, hooks, changes.get("changed_files") or [])
        executable = [name for name in _COMMIT_HOOKS if (hooks / name).is_file() and os.access(hooks / name, os.X_OK)]
        if not hooks_changed and not executable:
            return None
        if cls._git(Path(worktree), "rev-parse", "--absolute-git-dir").returncode:
            return None

        on_run()
        snapshot = changes.get("snapshot") or cls.review_snapshot(Path(worktree))
        live_head, live_tree = snapshot
        subject = resolve_commit_subject(task.get("label"), task["task_id"])
        assert subject is not None
        commit_message = cls._squash_message(subject, merge_id)
        results: list[dict[str, Any]] = []

        def outcome(action: str, reason: str = "") -> dict[str, Any]:
            return {
                "action": action, "all_passed": action == "pass", "commit_subject": subject,
                "snapshot_tree": live_tree, "results": results, "reason": reason,
            }

        if hooks_changed:
            return outcome("escalate", f"提交预检已停止。任务修改了目标仓钩子路径 {hooks}，请人工审查。")

        deadline = time.monotonic() + timeout_sec
        env = {**_commit_environment(), "GIT_EDITOR": ":"}
        # Override worktree-specific configuration so hook lookup always uses the trusted target.
        # Disable implicit hook execution while populating and inspecting the temporary index.
        hook_config = ("-c", f"core.hooksPath={hooks}")

        def checked(args: tuple[str, ...]) -> str:
            result = cls._run_preflight_command(staging, (*no_hooks, *args), env, deadline, cancelled)
            if not result["passed"]:
                status = "已取消" if result["cancelled"] else "超时" if result["timed_out"] else "Git 执行失败"
                detail = result["output_tail"] or status
                raise RuntimeError(f"git {args[0]}：{detail}")
            return result["output_tail"]

        effective_base = task.get("base_commit") or cls._git_output(top, "merge-base", "HEAD", live_head).strip()
        with tempfile.TemporaryDirectory(prefix="ajia-commit-preflight-") as directory:
            disabled_hooks = Path(directory) / "disabled-hooks"
            disabled_hooks.mkdir()
            no_hooks = ("-c", f"core.hooksPath={disabled_hooks.as_posix()}", "-c", "core.fsmonitor=false")
            staging = Path(directory) / "worktree"
            try:
                with cls._repo_lock(top):
                    cls._git_output(top, *no_hooks, "worktree", "add", "--detach", "--no-checkout", str(staging), effective_base)
                checked(("read-tree", "--reset", "-u", live_tree))
                try:
                    cls.sync_worktree_includes(top, staging)
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    return outcome("escalate", f"无法准备隔离提交预检环境：{exc}")
                message = Path(checked(("rev-parse", "--path-format=absolute", "--git-path", "COMMIT_EDITMSG")))
                env["GIT_INDEX_FILE"] = checked(("rev-parse", "--path-format=absolute", "--git-path", "index"))
                for name in _COMMIT_HOOKS:
                    if name == "prepare-commit-msg":
                        message.write_text(commit_message + "\n", encoding="utf-8")
                    if name not in executable:
                        continue
                    args: tuple[str, ...] = ()
                    if name == "prepare-commit-msg":
                        args = (str(message), "message")
                    elif name == "commit-msg":
                        args = (str(message),)
                    result = cls._run_preflight_command(
                        staging, (*_COMMIT_IDENTITY, *hook_config, "hook", "run", "--ignore-missing", name,
                                  *(("--", *args) if args else ())), env, deadline, cancelled,
                    )
                    results.append({"name": name, **result})
                    if not result["passed"]:
                        status = "已取消" if result["cancelled"] else "超时" if result["timed_out"] else "未通过"
                        detail = result["output_tail"]
                        return outcome("auto_rework", f"提交预检 {name} {status}" + (f"\n{detail}" if detail else ""))
                tree = cls._run_preflight_command(staging, (*no_hooks, "write-tree"), env, deadline, cancelled)
                if not tree["passed"]:
                    detail = tree["output_tail"] or "读取暂存树超时或已取消"
                    return outcome("auto_rework", f"提交预检无法读取暂存树\n{detail}")
                if tree["output_tail"] != live_tree:
                    return outcome("auto_rework", "提交钩子修改了暂存内容，提交树与任务快照不一致")
                cls._check_squash_message(message.read_text(encoding="utf-8") if message.is_file() else "",
                                          subject, merge_id)
                return outcome("pass")
            except _MergeRejected as exc:
                return outcome("auto_rework", str(exc))
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                return outcome("escalate", f"无法完成隔离提交预检：{exc}")
            finally:
                with cls._repo_lock(top):
                    removed = cls._git(top, *no_hooks, "worktree", "remove", "--force", str(staging))
                    if removed.returncode:
                        if staging.is_symlink():
                            staging.unlink()
                        else:
                            shutil.rmtree(staging, ignore_errors=True)
                    cls._git_output(top, "worktree", "prune", *(("--expire=now",) if removed.returncode else ()))

    @staticmethod
    def _checkpoint_prefix(task_id: str) -> str:
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise ValueError("Invalid checkpoint task_id")
        return f"{_CHECKPOINT_NAMESPACE}/{task_id}/"

    @classmethod
    def checkpoint_ref(cls, task_id: str, round_num: int) -> str:
        prefix = cls._checkpoint_prefix(task_id)
        if type(round_num) is not int or round_num < 1:
            raise ValueError("Invalid checkpoint round number")
        return f"{prefix}r{round_num}"

    @staticmethod
    def has_worktree(path: str | Path | None) -> bool:
        if not path:
            return False
        worktree = Path(path)
        return not worktree.is_symlink() and (worktree / ".git").is_file()

    @classmethod
    def checkpoint_snapshot(cls, repo_root: Path, checkpoint_ref: str) -> tuple[str, str]:
        if not isinstance(checkpoint_ref, str) or not _CHECKPOINT_REF.fullmatch(checkpoint_ref):
            raise ValueError("Invalid checkpoint ref")
        with cls._repo_lock(repo_root):
            if cls._git(repo_root, "symbolic-ref", "--quiet", checkpoint_ref).returncode == 0:
                raise ValueError("Checkpoint ref must point directly to a commit")
            commit = cls._git_output(repo_root, "show-ref", "--hash", "--verify", checkpoint_ref).strip()
            parents = cls._git_output(repo_root, "rev-list", "--parents", "-n", "1", commit).split()
            if len(parents) != 2 or parents[0] != commit:
                raise ValueError("Checkpoint commit must have exactly one parent")
            tree = cls._git_output(repo_root, "rev-parse", "--verify", f"{commit}^{{tree}}").strip()
            return parents[1], tree

    @classmethod
    def save_checkpoint(
        cls, repo_root: Path, worktree_path: Path, task_id: str, round_num: int,
        snapshot: tuple[str, str], base_commit: str | None = None,
    ) -> str:
        """Anchor the snapshot with its exact HEAD as parent, regardless of the task's base."""
        ref = cls.checkpoint_ref(task_id, round_num)
        head, tree = snapshot
        if not all(isinstance(sha, str) and _OBJECT_ID.fullmatch(sha) for sha in (head, tree)):
            raise ValueError("Invalid checkpoint snapshot object IDs")
        with cls._repo_lock(repo_root):
            if cls._git(repo_root, "show-ref", "--verify", "--quiet", ref).returncode == 0:
                if cls.checkpoint_snapshot(repo_root, ref) == snapshot:
                    return ref
                raise RuntimeError(f"Checkpoint already exists with a different snapshot: {ref}")
            if (
                cls._git_output(worktree_path, "rev-parse", "--verify", f"{head}^{{commit}}").strip() != head
                or cls._git_output(worktree_path, "rev-parse", "--verify", f"{tree}^{{tree}}").strip() != tree
            ):
                raise ValueError("Checkpoint snapshot must contain a commit and a tree")
            commit = cls._git_output(
                worktree_path, *_COMMIT_IDENTITY, "commit-tree", tree, "-p", head, "-m",
                f"ajia-checkpoint: {task_id} round {round_num}",
            ).strip()
            cls._git_output(repo_root, "update-ref", "--no-deref", ref, commit, "0" * len(commit))
            return ref

    @classmethod
    def restore_checkpoint(
        cls, repo_root: Path, worktree_path: Path, checkpoint_ref: str, *, expected_branch: str | None = None,
    ) -> tuple[str, str]:
        with cls._repo_lock(repo_root):
            target = cls.checkpoint_snapshot(repo_root, checkpoint_ref)
            common_arg = ("rev-parse", "--path-format=absolute", "--git-common-dir")
            if (not cls.has_worktree(worktree_path)
                    or worktree_path.resolve() == repo_root.resolve()
                    or cls._git_output(worktree_path, *common_arg) != cls._git_output(repo_root, *common_arg)):
                raise ValueError("Checkpoint restore requires a linked worktree of this repository")
            branch = cls._git(worktree_path, "symbolic-ref", "--quiet", "--short", "HEAD")
            if branch.returncode:
                raise RuntimeError("工作区处于分离 HEAD 或无法确认当前分支，停止回退")
            current_branch = branch.stdout.strip()
            if expected_branch is not None and current_branch != expected_branch:
                raise RuntimeError(f"工作区当前分支 {current_branch} 与任务登记分支 {expected_branch} 不符，停止回退")

            index_path = Path(cls._git_output(
                worktree_path, "rev-parse", "--path-format=absolute", "--git-path", "index",
            ).rstrip("\n"))
            try:
                original_index = index_path.read_bytes()
            except FileNotFoundError:
                original_index = None
            original = cls.review_snapshot(worktree_path)
            if target == original:
                # The index may still contain staging changes even when the files match.
                cls._git_output(worktree_path, "reset", "--mixed", target[0])
                return target

            ignored = cls._git_output(
                worktree_path, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z",
            ).split("\0")[:-1]
            manifest = index_path.with_name(_INCLUDE_MANIFEST)
            if manifest.exists():
                ignored.extend(json.loads(manifest.read_text(encoding="utf-8")))
            protected = {path.rstrip("/") for path in ignored}
            for object_id in dict.fromkeys(target):
                paths = cls._git_output(worktree_path, "ls-tree", "-r", "--name-only", "-z", object_id)
                tracked = {Path(path) for path in paths.split("\0")[:-1]}
                tracked_parents = {parent for path in tracked for parent in path.parents}
                if any(Path(path) in tracked_parents or any(
                    candidate in tracked for candidate in (Path(path), *Path(path).parents)
                ) for path in protected):
                    raise RuntimeError("Checkpoint conflicts with an ignored or prewarmed worktree path")

            # Keep paths ignored before the reset even if the target changes .gitignore.
            exclusions = [
                arg for path in sorted(protected)
                for arg in ("-e", "/" + re.sub(r"([\\*?\[\] ])", r"\\\1", path))
            ]

            def restore(snapshot: tuple[str, str]) -> None:
                head, tree = snapshot
                cls._git_output(worktree_path, "reset", "--hard", head)
                cls._git_output(worktree_path, "clean", "-fd", *exclusions)
                cls._git_output(worktree_path, "read-tree", "--reset", "-u", tree)
                cls._git_output(worktree_path, "reset", "--mixed", head)
                if cls.review_snapshot(worktree_path) != snapshot:
                    raise RuntimeError("Restored worktree does not match its checkpoint snapshot")

            git_errors = (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError)
            try:
                # Track the live files before reset so it also removes obsolete files
                # that would become ignored after restoring an earlier .gitignore.
                cls._git_output(worktree_path, "read-tree", original[1])
                restore(target)
            except git_errors:
                try:
                    restore(original)
                    if original_index is None:
                        index_path.unlink(missing_ok=True)
                    else:
                        index_path.write_bytes(original_index)
                except git_errors as exc:
                    raise RuntimeError(f"Could not recover the worktree after checkpoint restore failed: {exc}") from exc
                raise
            return target

    @classmethod
    def cleanup_checkpoints(cls, repo_root: Path, task_id: str) -> int:
        prefix = cls._checkpoint_prefix(task_id)
        with cls._repo_lock(repo_root):
            refs = cls._git_output(repo_root, "for-each-ref", "--format=%(refname)", prefix).splitlines()
            if refs:
                commands = "".join(f"delete {ref}\n" for ref in refs).encode("utf-8")
                cls._git_output(repo_root, "update-ref", "--no-deref", "--stdin", stdin=commands)
            return len(refs)

    @classmethod
    def inspect_task_content(
        cls,
        task: dict[str, Any],
        *,
        mode: str = "diff",
        file_path: str | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        offset: int = 0,
        max_chars: int = 30000,
        round_num: int | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        """Inspect a recorded round, a pending approval, or the current worktree."""
        if task.get("kind") != "cli_exec":
            return False, "inspect_cli_task is only supported for cli_exec tasks"

        norm_mode = (mode or "diff").strip().lower()
        if norm_mode not in {"diff", "file"}:
            return False, f"Invalid mode: {mode!r} (expected 'diff' or 'file')"
        if round_num is not None and (type(round_num) is not int or round_num < 1 or norm_mode != "diff"):
            return False, "round must be a positive integer and requires mode='diff'"
        if offset < 0:
            return False, "offset must be >= 0"
        if not 100 <= max_chars <= 100000:
            return False, "max_chars must be between 100 and 100000"

        norm_path: str | None = None
        if file_path is not None:
            raw_p = str(file_path).strip()
            if raw_p:
                if "\x00" in raw_p or "\\" in raw_p or raw_p.startswith("/"):
                    return False, f"Invalid file_path: {file_path!r}"
                parts = raw_p.split("/")
                if any(part in {"", ".", ".."} for part in parts):
                    return False, f"Invalid file_path: {file_path!r}"
                norm_path = "/".join(parts)

        if round_num is not None:
            record = next((r for r in task.get("rounds") or [] if r.get("round") == round_num), None)
            repo_root = (task.get("cli_spec") or {}).get("repo_root")
            if record is None or not repo_root:
                return False, f"Round {round_num} has no recorded snapshot"
            wt = Path(repo_root)
            snapshot = record.get("snapshot")
            if snapshot is None and record.get("checkpoint_ref"):
                try:
                    ref = cls.checkpoint_ref(task["task_id"], round_num)
                    if record["checkpoint_ref"] == ref:
                        snapshot = cls.checkpoint_snapshot(wt, ref)
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
                    return False, f"Round {round_num} checkpoint is unavailable"
            if not (isinstance(snapshot, (list, tuple)) and len(snapshot) == 2
                    and all(isinstance(sha, str) and _OBJECT_ID.fullmatch(sha) for sha in snapshot)):
                return False, f"Round {round_num} has no valid recorded snapshot"
            head_sha, tree_sha = snapshot
        else:
            wt_raw = task.get("worktree_path")
            if not wt_raw:
                return False, "Task has no active worktree to inspect"
            wt = Path(str(wt_raw))
            if not (wt / ".git").exists():
                return False, f"Worktree is not available on disk: {wt}"
            apr = task.get("approval") or {}
            raw_snap = apr.get("snapshot")
            if (task.get("status") == "waiting_for_approval" and apr.get("status") == "pending"
                    and isinstance(raw_snap, (list, tuple)) and len(raw_snap) == 2
                    and all(isinstance(s, str) and s.strip() for s in raw_snap)):
                head_sha, tree_sha = raw_snap[0].strip(), raw_snap[1].strip()
            else:
                try:
                    head_sha, tree_sha = cls.review_snapshot(wt)
                except Exception as exc:
                    return False, str(exc)

        diff_ref = task.get("base_commit") or head_sha

        if norm_mode == "file":
            if not norm_path:
                return False, "file_path is required when mode='file'"
            if start_line is not None and start_line < 1:
                return False, "start_line must be >= 1"
            if end_line is not None and end_line < 1:
                return False, "end_line must be >= 1"
            if start_line is not None and end_line is not None and end_line < start_line:
                return False, "end_line must be >= start_line"

            obj_spec = f"{tree_sha}:{norm_path}"
            obj_type = cls._git(wt, "cat-file", "-t", obj_spec)
            if obj_type.returncode != 0:
                return False, f"File not found in task snapshot: {norm_path}"
            if obj_type.stdout.strip() != "blob":
                return False, f"Path is not a regular file in task snapshot: {norm_path}"
            # Reject symlinks (mode 120000) so inspecting a symlink never implies dereferencing outside the tree.
            ls_res = cls._git(wt, "--literal-pathspecs", "ls-tree", tree_sha, "--", norm_path)
            if ls_res.returncode == 0 and ls_res.stdout.startswith("120000 "):
                return False, f"Path is a symlink in task snapshot: {norm_path}"

            blob = cls._git(wt, "cat-file", "-p", obj_spec)
            if blob.returncode != 0:
                return False, f"Failed to read file from snapshot: {blob.stderr.strip()}"
            all_lines = blob.stdout.splitlines(keepends=True)
            total_lines = len(all_lines)
            s_idx = (start_line - 1) if start_line is not None else 0
            e_idx = end_line if end_line is not None else total_lines
            sliced = "".join(all_lines[s_idx:e_idx])
            truncated = len(sliced) > max_chars
            content = sliced[:max_chars] if truncated else sliced
            return True, {
                "task_id": task["task_id"],
                "mode": "file",
                "file_path": norm_path,
                "snapshot": [head_sha, tree_sha],
                "total_lines": total_lines,
                "start_line": s_idx + 1 if total_lines else 0,
                "end_line": min(e_idx, total_lines),
                "truncated": truncated,
                "content": content,
            }

        # mode == "diff"
        diff_args = ("--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none")
        names_res = cls._git(wt, *diff_args, "--name-status", "-z", diff_ref, tree_sha)
        if names_res.returncode != 0:
            return False, f"Failed to inspect diff names: {names_res.stderr.strip()}"
        changed_files, _ = cls._parse_name_status(names_res.stdout)

        path_tail = ("--", norm_path) if norm_path else ()
        stat_res = cls._git(wt, *diff_args, "--stat", diff_ref, tree_sha, *path_tail)
        diff_res = cls._git(wt, *diff_args, diff_ref, tree_sha, *path_tail)
        if diff_res.returncode != 0:
            return False, f"Failed to inspect diff: {diff_res.stderr.strip()}"
        full_diff = diff_res.stdout
        total_chars = len(full_diff)
        chunk = full_diff[offset : offset + max_chars]
        truncated = (offset + len(chunk)) < total_chars
        return True, {
            "task_id": task["task_id"],
            "mode": "diff",
            "file_path": norm_path,
            "snapshot": [head_sha, tree_sha],
            "changed_files": changed_files,
            "diff_stat": stat_res.stdout.strip() if stat_res.returncode == 0 else "",
            "offset": offset,
            "total_chars": total_chars,
            "truncated": truncated,
            "diff": chunk,
            **({"round": round_num} if round_num is not None else {}),
        }

    @classmethod
    def approval_snapshot(
        cls, task: dict[str, Any], *,
        allowed_paths: list[str] | None, forbidden_paths: list[str] | None,
    ) -> tuple[bool, tuple[str, str] | str | None]:
        """Check the approval's build contract and read the snapshot it authorizes."""
        approval = task.get("approval") or {}
        wt_path = task.get("worktree_path")
        if allowed_paths is not None or forbidden_paths:
            recorded = {"changed_files": approval.get("changed_files") or [], "diff_preview": approval.get("diff_preview") or ""}
            violations = check_build_contract(recorded, allowed_paths, forbidden_paths)
            if not violations and wt_path and (Path(wt_path) / ".git").exists():
                live = cls.inspect_changes(Path(wt_path), base_commit=task.get("base_commit"))
                violations = check_build_contract(live, allowed_paths, forbidden_paths)
            if violations:
                return False, "违反施工契约，禁止合入：" + "；".join(violations)
        if not (wt_path and task.get("worktree_branch")):
            return True, None
        snapshot = approval.get("snapshot")
        if not (
            isinstance(snapshot, (list, tuple)) and len(snapshot) == 2
            and all(isinstance(item, str) and item.strip() for item in snapshot)
        ):
            return False, "审批单缺少已审查快照，请重新验证和审查"
        return True, (snapshot[0].strip(), snapshot[1].strip())

    @classmethod
    def _merge_inputs(
        cls, repo_root: Path, worktree_path: Path, target_head: str, *,
        expected_snapshot: tuple[str, str] | None, base_commit: str | None, base_branch: str | None,
        expected_changed_files: list[str] | None, trusted: bool,
    ) -> _MergeInputs:
        """Validate a squash against a target HEAD read under the repository lock."""
        git = cls._git_output
        diff_args = _SQUASH_DIFF
        live_head, live_tree = cls.review_snapshot(worktree_path)
        if expected_snapshot is not None and (live_head, live_tree) != expected_snapshot:
            raise _MergeRejected(_SNAPSHOT_ERROR)

        if base_branch is not None:
            branch = cls._git(repo_root, "symbolic-ref", "--quiet", "--short", "HEAD")
            if branch.returncode not in (0, 1):
                raise RuntimeError(branch.stderr.strip())
            if branch.returncode == 0 and branch.stdout.strip() != base_branch and target_head != base_branch:
                raise _MergeRejected("目标仓已切换分支，请重新验证和审查")

        effective_base = base_commit or git(repo_root, "merge-base", target_head, live_head).strip()
        ancestor = cls._git(repo_root, "merge-base", "--is-ancestor", effective_base, target_head)
        if ancestor.returncode:
            raise _MergeRejected("目标分支历史已改写，请重新验证和审查")
        if not cls._tracked_checkout_clean(repo_root):
            raise _MergeRejected("目标仓存在未提交改动，拒绝合入")

        task_files, _ = cls._parse_name_status(git(worktree_path, "diff", *diff_args, effective_base, live_tree))
        task_paths = set(task_files)
        untracked = git(repo_root, "ls-files", "--others", "--exclude-standard", "-z").split("\0")[:-1]
        if task_paths.intersection(untracked):
            raise _MergeRejected("目标仓存在与任务变更冲突的未跟踪文件，拒绝合入")
        if not task_paths:
            raise _MergeRejected("任务没有实际文件差异，无法合入")
        if expected_changed_files is not None and task_paths != set(expected_changed_files):
            raise _MergeRejected(_SNAPSHOT_ERROR)
        if not trusted:
            location = cls._commit_hook_paths(repo_root)
            if location and cls._changes_commit_hooks(*location, task_files):
                raise _MergeRejected("任务修改了目标仓钩子路径，请人工审查")

        if target_head != effective_base:
            target_files, _ = cls._parse_name_status(git(repo_root, "diff", *diff_args, effective_base, target_head))
            if task_paths.intersection(target_files):
                raise _MergeRejected("目标分支已前进且修改了相同文件，请重新验证和审查")

        return _MergeInputs(target_head, effective_base, live_tree, task_paths)

    @classmethod
    def _merge_git(
        cls, cwd: Path, *args: str, commit: bool = False, env: dict[str, str] | None = None,
    ) -> str:
        env = _commit_environment() if commit else env
        result = cls._git(cwd, *args, env=env) if env is not None else cls._git(cwd, *args)
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"git command failed: {args}")
        return result.stdout

    @classmethod
    def _squash_source(
        cls, worktree_path: Path, inputs: _MergeInputs, subject: str, merge_id: str | None = None,
    ) -> str:
        return cls._merge_git(
            worktree_path, *_COMMIT_IDENTITY, "commit-tree", inputs.task_tree, "-p", inputs.effective_base,
            "-m", cls._squash_message(subject, merge_id), commit=True,
        ).strip()

    @classmethod
    def _stage_squash(
        cls, cwd: Path, source: str, inputs: _MergeInputs, *,
        allowed_paths: list[str] | None, forbidden_paths: list[str] | None, git_options: tuple[str, ...] = (),
    ) -> str:
        git = cls._merge_git
        git(cwd, *git_options, *_COMMIT_IDENTITY, "merge", "--squash", "--ff", "--no-overwrite-ignore", source)
        staged_tree = git(cwd, *git_options, "write-tree").strip()
        if inputs.target_advanced:
            staged_files, _ = cls._parse_name_status(git(cwd, *git_options, "diff", "--cached", *_SQUASH_DIFF))
            if set(staged_files) != inputs.task_paths or check_build_contract(
                {"changed_files": staged_files, "diff_preview": ""}, allowed_paths, forbidden_paths,
            ):
                raise _MergeRejected(_SNAPSHOT_ERROR)
        elif staged_tree != inputs.task_tree:
            raise _MergeRejected(_SNAPSHOT_ERROR)
        return staged_tree

    @staticmethod
    def _merge_trailer(merge_id: str) -> str:
        if not merge_id or merge_id.strip() != merge_id or any(c in merge_id for c in "\r\n\0"):
            raise ValueError("Invalid merge ID")
        return f"Ajia-Merge-Id: {merge_id}"

    @classmethod
    def _squash_message(cls, subject: str, merge_id: str | None) -> str:
        return subject if merge_id is None else f"{subject}\n\n{cls._merge_trailer(merge_id)}"

    @classmethod
    def _check_squash_message(cls, message: str, subject: str, merge_id: str | None) -> None:
        first_line, _, body = message.partition("\n")
        if first_line != subject or (merge_id is not None and body and not body.startswith("\n")):
            raise _MergeRejected("提交钩子修改了 Squash 提交主题，请重新验证和审查")
        if merge_id is not None and cls._merge_trailer(merge_id) not in body.split("\n"):
            raise _MergeRejected("提交钩子修改了 Ajia-Merge-Id trailer，请重新验证和审查")

    @classmethod
    def _commit_squash(
        cls, repo_root: Path, target_head: str, staged_tree: str, subject: str, merge_id: str | None,
    ) -> str:
        """Use Git's commit machinery and hooks while keeping the target ref untouched."""
        scratch = Path(tempfile.mkdtemp(prefix="ajia-squash-commit-")) / "worktree"
        git = cls._merge_git
        try:
            git(repo_root, "-c", f"core.hooksPath={scratch.parent / 'disabled-hooks'}",
                "worktree", "add", "--detach", "--no-checkout", str(scratch), target_head)
            git_dir = Path(git(scratch, "rev-parse", "--absolute-git-dir").rstrip("\n"))
            target_git_dir = Path(git(repo_root, "rev-parse", "--absolute-git-dir").rstrip("\n"))
            for name in ("config.worktree", "SQUASH_MSG"):
                source = target_git_dir / name
                if source.is_file():
                    shutil.copyfile(source, git_dir / name)
            # Hooks keep the target checkout as their cwd and see its staged files,
            # while Git commits to this private HEAD.
            env = {
                **_commit_environment(),
                "GIT_DIR": str(git_dir),
                "GIT_WORK_TREE": str(repo_root.resolve()),
                "GIT_INDEX_FILE": git(repo_root, "rev-parse", "--path-format=absolute", "--git-path", "index").rstrip("\n"),
            }
            git(repo_root, *_COMMIT_IDENTITY, "commit", "-m", cls._squash_message(subject, merge_id), env=env)
            commit = git(scratch, "rev-parse", "--verify", "HEAD").strip()
            if git(scratch, "rev-parse", f"{commit}^{{tree}}").strip() != staged_tree:
                raise _MergeRejected("提交内容与已审查快照不一致，请重新验证和审查")
            cls._check_squash_message(git(scratch, "show", "-s", "--format=%B", commit), subject, merge_id)
            if git(scratch, "rev-list", "--parents", "-1", commit).split()[1:] != [target_head]:
                raise _MergeRejected("Squash 提交的基线已变化，请重新验证和审查")
            return commit
        finally:
            cls.cleanup_combined_merge(repo_root, scratch)

    @classmethod
    def _target_ref(cls, repo_root: Path) -> str:
        branch = cls._git(repo_root, "symbolic-ref", "--quiet", "HEAD")
        if branch.returncode not in (0, 1):
            raise RuntimeError(branch.stderr.strip())
        return branch.stdout.strip() if branch.returncode == 0 else "HEAD"

    @classmethod
    def _tracked_checkout_clean(cls, repo_root: Path) -> bool:
        return not cls._git_output(repo_root, "--no-optional-locks", "status", "--porcelain",
                                   "--untracked-files=no", "--ignore-submodules=none").strip()

    @classmethod
    def _has_untracked_squash_additions(cls, repo_root: Path, head: str, staged_tree: str) -> bool:
        git = cls._git_output
        added = git(repo_root, "diff", "--name-only", "--no-renames", "--diff-filter=A", "-z",
                    head, staged_tree, "--").split("\0")[:-1]
        return bool(added and git(repo_root, "--literal-pathspecs", "ls-files", "--others", "-z", "--", *added))

    @classmethod
    def find_merged_commit(
        cls, repo_root: Path, *, merge_id: str, orig_target_head: str, target_ref: str | None,
        staged_tree: str | None, base_branch: str | None = None, worktree_branch: str | None = None,
    ) -> dict[str, Any] | None:
        """Return a verified publication, None for no marker, or raise on ambiguous evidence."""
        trailer = cls._merge_trailer(merge_id)
        with cls._repo_lock(repo_root):
            git = cls._git_output
            if not target_ref or (target_ref == "HEAD" and cls._target_ref(repo_root) != "HEAD"):
                raise RuntimeError("无法确认原合入目标引用")
            original = git(repo_root, "rev-parse", "--verify", f"{orig_target_head}^{{commit}}").strip()
            # Other refs can reveal a misplaced marker, never prove publication.
            refs = [target_ref, "HEAD"]
            if base_branch:
                refs.append(f"refs/heads/{base_branch}")
            scanned = set()
            for ref in dict.fromkeys(refs):
                tip = cls._git(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
                if tip.returncode == 1 and ref != target_ref:
                    continue
                if tip.returncode:
                    raise RuntimeError(f"无法解析合入引用 {ref}")
                oid = tip.stdout.strip()
                if oid in scanned:
                    continue
                scanned.add(oid)
                if ref == target_ref and oid != original and cls._git(
                    repo_root, "merge-base", "--is-ancestor", original, oid,
                ).returncode:
                    raise RuntimeError(f"目标引用 {ref} 的历史已改写")
                history = f"{original}..{oid}"
                matches = git(repo_root, "rev-list", "--fixed-strings", f"--grep={trailer}", history)
                published = None
                for commit in matches.splitlines():
                    tree, parents, message = git(repo_root, "show", "-s", "--format=%T%n%P%n%B", commit).split("\n", 2)
                    if trailer not in message.partition("\n")[2].split("\n"):
                        continue
                    if ref != target_ref:
                        raise RuntimeError(f"带有合入标识的提交 {commit} 不在目标引用 {target_ref} 上")
                    if published is not None:
                        raise RuntimeError(f"目标引用 {ref} 上有多个相同合入标识的提交")
                    if parents != original or tree != staged_tree:
                        raise RuntimeError(f"提交 {commit} 的父提交或内容树与合入记录不一致")
                    published = commit
                if published:
                    # A later merge may include the squash as a side parent without taking its changes.
                    if published != oid and published not in git(
                        repo_root, "rev-list", "--first-parent", history,
                    ).splitlines():
                        raise RuntimeError(f"提交 {published} 仅在目标引用 {ref} 的旁支历史中")
                    return {"merged_branch": worktree_branch or ref.removeprefix("refs/heads/"),
                            "merge_commit": git(repo_root, "rev-parse", "--short", published).strip(),
                            "merge_commit_full": published}
            return None

    @classmethod
    def recover_squash_checkout(
        cls, repo_root: Path, *, merge_id: str, orig_target_head: str, published: bool,
        target_ref: str | None = None, staged_tree: str | None = None,
    ) -> None:
        """Roll back a known index tree or leave ambiguous staging and local edits in place."""
        git = cls._git_output
        with cls._repo_lock(repo_root):
            git_dir = Path(git(repo_root, "rev-parse", "--absolute-git-dir").rstrip("\n"))
            if not published:
                if any((git_dir / name).exists() for name in (
                    "index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
                )):
                    raise RuntimeError("目标仓有未结束的 Git 操作，无法安全清除合入意图")
                if cls._tracked_checkout_clean(repo_root):
                    if staged_tree is not None and cls._has_untracked_squash_additions(repo_root, orig_target_head, staged_tree):
                        raise RuntimeError("目标仓存在归属不明的未跟踪文件，保留合入意图")
                else:
                    index_matches = staged_tree is not None and cls._git(
                        repo_root, "--no-optional-locks", "diff", "--cached", "--quiet", "--no-ext-diff",
                        "--ignore-submodules=none", staged_tree, "--",
                    ).returncode == 0
                    if not index_matches or cls._target_ref(repo_root) != target_ref:
                        raise RuntimeError("目标仓改动归属不明，保留暂存内容和合入意图")
                    head = git(repo_root, "rev-parse", "--verify", "HEAD").strip()
                    if cls._git(repo_root, "merge-base", "--is-ancestor", orig_target_head, head).returncode:
                        raise RuntimeError("目标分支历史已变化，无法安全回滚未完成的 Squash")
                    checkout_root = Path(git(repo_root, "rev-parse", "--show-toplevel").rstrip("\n"))
                    paths = git(checkout_root, "diff", "--name-only", "--no-renames", "-z",
                                staged_tree, head, "--").split("\0")[:-1]
                    missing = [path for path in paths if not os.path.lexists(checkout_root / path)]
                    # read-tree can recreate a missing file that both trees track.
                    if missing and git(checkout_root, "--literal-pathspecs", "diff", "--name-only", "--no-renames",
                                       "--diff-filter=MT", "-z", staged_tree, head, "--", *missing):
                        raise RuntimeError("目标工作区缺少回滚涉及的已跟踪文件，保留删除现场和合入意图")
                    checkout_matches = not paths or cls._git(
                        checkout_root, "--literal-pathspecs", "--no-optional-locks", "diff", "--quiet",
                        "--no-ext-diff", "--ignore-submodules=none", head, "--", *paths,
                    ).returncode == 0
                    # Leave an already-restored working copy alone. Otherwise Git protects local edits.
                    git(repo_root, "read-tree", "-m", "-i" if checkout_matches else "-u", staged_tree, head)

            message = git_dir / "SQUASH_MSG"
            try:
                lines = message.read_text(encoding="utf-8", errors="replace").splitlines()
            except FileNotFoundError:
                return
            if f"    {cls._merge_trailer(merge_id)}" in lines:
                message.unlink(missing_ok=True)

    @classmethod
    def _restore_target_checkout(
        cls, repo_root: Path, target_ref: str, original_head: str, staged_tree: str | None,
    ) -> None:
        if cls._target_ref(repo_root) != target_ref:
            return
        git = cls._merge_git
        head = git(repo_root, "rev-parse", "--verify", "HEAD").strip()
        if head == original_head:
            git(repo_root, "read-tree", "--reset", "-u", head)
        elif staged_tree is not None and git(repo_root, "write-tree").strip() == staged_tree:
            # Restore only our staged changes and keep concurrent working-copy edits.
            git(repo_root, "read-tree", "-m", "-u", staged_tree, head)

    @classmethod
    def _clear_squash_messages(cls, repo_root: Path) -> None:
        # A regular merge has its own MERGE_MSG. Leave it alone if another
        # process has started a merge in this checkout.
        if cls._git(repo_root, "rev-parse", "--verify", "--quiet", "MERGE_HEAD").returncode == 0:
            return
        for name in ("SQUASH_MSG", "MERGE_MSG"):
            path = cls._git_output(repo_root, "rev-parse", "--path-format=absolute", "--git-path", name).rstrip("\n")
            Path(path).unlink(missing_ok=True)

    @classmethod
    def prepare_combined_merge(
        cls, task: dict[str, Any], repo_root: Path, expected_snapshot: tuple[str, str],
        expected_changed_files: list[str], *, allowed_paths: list[str] | None, forbidden_paths: list[str] | None,
        commit_subject: str | None = None, trusted: bool = False,
    ) -> tuple[str, str | None, Path | None]:
        """Return the pinned HEAD and, if advanced, a staged detached worktree the caller must remove."""
        worktree_path = Path(task["worktree_path"])
        candidate = None
        prepared = False
        try:
            with cls._repo_lock(repo_root):
                target_head = cls._git_output(repo_root, "rev-parse", "--verify", "HEAD").strip()
                inputs = cls._merge_inputs(
                    repo_root, worktree_path, target_head, expected_snapshot=expected_snapshot,
                    base_commit=task.get("base_commit"), base_branch=task.get("base_branch"),
                    expected_changed_files=expected_changed_files, trusted=trusted,
                )
                if not inputs.target_advanced:
                    return target_head, None, None
                subject = resolve_commit_subject(task.get("label"), task["task_id"], commit_subject=commit_subject)
                assert subject is not None
                source = cls._squash_source(worktree_path, inputs, subject)
                candidate = Path(tempfile.mkdtemp(prefix="ajia-combined-merge-")) / "worktree"
                git_options = ("-c", f"core.hooksPath={candidate.parent / 'disabled-hooks'}", "-c", "core.fsmonitor=false")
                cls._git_output(
                    repo_root, *git_options, "worktree", "add", "--detach", "--no-checkout", str(candidate), target_head,
                )

            cls._git_output(candidate, *git_options, "read-tree", "--reset", "-u", target_head)
            tree = cls._stage_squash(
                candidate, source, inputs, allowed_paths=allowed_paths, forbidden_paths=forbidden_paths,
                git_options=git_options,
            )
            cls.sync_worktree_includes(repo_root, candidate)
            prepared = True
            return target_head, tree, candidate
        finally:
            if candidate is not None and not prepared:
                cls.cleanup_combined_merge(repo_root, candidate)

    @classmethod
    def cleanup_combined_merge(cls, repo_root: Path, candidate: Path) -> None:
        with cls._repo_lock(repo_root):
            try:
                cls._git(repo_root, "worktree", "remove", "--force", "--force", str(candidate))
            finally:
                try:
                    shutil.rmtree(candidate.parent)
                except FileNotFoundError:
                    pass
            worktrees = cls._git_output(repo_root, "worktree", "list", "--porcelain", "-z")
            if f"worktree {candidate}" in worktrees.split("\0"):
                cls._git_output(repo_root, "worktree", "prune", "--expire=now")

    @classmethod
    def merge_task(
        cls, task: dict[str, Any], repo_root: Path, snapshot: tuple[str, str] | None,
        changed_files: list[str] | None, *, allowed_paths: list[str] | None, forbidden_paths: list[str] | None,
        commit_subject: str | None = None, trusted: bool = False, cleanup: bool = True,
        expected_target_head: str | None = None, expected_combined_tree: str | None = None,
        merge_id: str | None = None,
        before_staging: Callable[[str, str, str], None] | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        return cls.merge_and_cleanup(
            repo_root, Path(task["worktree_path"]), task["worktree_branch"], task["task_id"], task.get("label"),
            expected_snapshot=snapshot, base_commit=task.get("base_commit"), base_branch=task.get("base_branch"),
            expected_changed_files=changed_files, allowed_paths=allowed_paths, forbidden_paths=forbidden_paths,
            commit_subject=commit_subject, trusted=trusted, cleanup=cleanup,
            expected_target_head=expected_target_head, expected_combined_tree=expected_combined_tree,
            merge_id=merge_id, before_staging=before_staging,
        )

    @classmethod
    def merge_and_cleanup(
        cls,
        repo_root: Path,
        worktree_path: Path,
        branch_name: str,
        task_id: str,
        label: str | None,
        expected_snapshot: tuple[str, str] | None = None,
        *,
        base_commit: str | None = None,
        base_branch: str | None = None,
        expected_changed_files: list[str] | None = None,
        allowed_paths: list[str] | None = None,
        forbidden_paths: list[str] | None = None,
        commit_subject: str | None = None,
        trusted: bool = False,
        cleanup: bool = True,
        expected_target_head: str | None = None,
        expected_combined_tree: str | None = None,
        merge_id: str | None = None,
        before_staging: Callable[[str, str, str], None] | None = None,
    ) -> tuple[bool, dict[str, Any] | str]:
        merge_error = f"Merge failed (worktree preserved at {worktree_path})"
        git = cls._merge_git

        def target_moved(expected_head: str, current_head: str) -> dict[str, str]:
            return {"code": "target_moved", "expected_target_head": expected_head,
                    "actual_target_head": current_head}

        with cls._repo_lock(repo_root):
            try:
                target_ref = cls._target_ref(repo_root)
                orig_target_head = git(repo_root, "rev-parse", "--verify", "HEAD").strip()
                if expected_target_head is not None and orig_target_head != expected_target_head:
                    return False, target_moved(expected_target_head, orig_target_head)
                if commit_subject is not None and not trusted:
                    return False, "只有受信任的人工审批可以覆写 Squash 提交主题"
                subject = resolve_commit_subject(label, task_id, commit_subject=commit_subject)
                assert subject is not None
                inputs = cls._merge_inputs(
                    repo_root, worktree_path, orig_target_head, expected_snapshot=expected_snapshot,
                    base_commit=base_commit, base_branch=base_branch,
                    expected_changed_files=expected_changed_files, trusted=trusted,
                )
                ephemeral_sha = cls._squash_source(worktree_path, inputs, subject, merge_id)
                planned_tree = expected_combined_tree
                if before_staging is not None:
                    if planned_tree is None:
                        planned_tree = (git(repo_root, "merge-tree", "--write-tree", orig_target_head, ephemeral_sha).strip()
                                        if inputs.target_advanced else inputs.task_tree)
                    if cls._has_untracked_squash_additions(repo_root, orig_target_head, planned_tree):
                        raise RuntimeError("目标仓存在与 Squash 冲突的未跟踪或忽略文件，拒绝合入")
            except _MergeRejected as exc:
                return False, str(exc)
            except _GIT_ERRORS as exc:
                return False, f"{merge_error}: {exc}"

            if before_staging is not None:
                assert planned_tree is not None
                before_staging(target_ref, orig_target_head, planned_tree)

            failure = staged_tree = None
            try:
                if before_staging is not None:
                    current_head = git(repo_root, "rev-parse", "--verify", "HEAD").strip()
                    if current_head != orig_target_head or cls._target_ref(repo_root) != target_ref:
                        return False, target_moved(orig_target_head, current_head)
                    if not cls._tracked_checkout_clean(repo_root):
                        raise _MergeRejected("目标仓存在未提交改动，拒绝合入")
                staged_tree = cls._stage_squash(
                    repo_root, ephemeral_sha, inputs, allowed_paths=allowed_paths, forbidden_paths=forbidden_paths,
                )
                if planned_tree is not None and staged_tree != planned_tree:
                    raise _MergeRejected("暂存树与已验证的组合树不一致，请重新验证和审查")
                merge_oid = cls._commit_squash(repo_root, orig_target_head, staged_tree, subject, merge_id)
                head_sha = git(repo_root, "rev-parse", "--short", merge_oid).strip()
                if merge_id is None:
                    cls._clear_squash_messages(repo_root)
                if cls._target_ref(repo_root) != target_ref:
                    raise _MergeRejected("目标仓已切换分支，请重新验证和审查")
                try:
                    git(repo_root, *_COMMIT_IDENTITY, "update-ref", "--no-deref", "-m", f"commit: {subject}",
                        target_ref, merge_oid, orig_target_head, commit=True)
                except subprocess.TimeoutExpired:
                    # A reference hook can time out after the ref transaction commits.
                    if git(repo_root, "rev-parse", "--verify", target_ref).strip() != merge_oid:
                        raise
                if merge_id is not None:
                    cls.recover_squash_checkout(repo_root, merge_id=merge_id, orig_target_head=orig_target_head,
                                                published=True)
            except _MergeRejected as exc:
                failure = str(exc)
            except _GIT_ERRORS as exc:
                failure = f"{merge_error}: {exc}"

            if failure is not None:
                current_head = orig_target_head
                try:
                    current_head = git(repo_root, "rev-parse", "--verify", target_ref).strip()
                    # Journaled merges defer rollback to reconciliation, which checks for publication first.
                    if before_staging is None:
                        cls._restore_target_checkout(repo_root, target_ref, orig_target_head, staged_tree)
                        cls._clear_squash_messages(repo_root)
                except _GIT_ERRORS as exc:
                    failure = f"{failure}\n目标仓回滚失败：{exc}"
                else:
                    if current_head != orig_target_head:
                        return False, target_moved(orig_target_head, current_head)
                return False, failure

            if cleanup:
                cls.cleanup(repo_root, worktree_path, branch_name, task_id=task_id)
            return True, {"merged_branch": branch_name, "merge_commit": head_sha, "merge_commit_full": merge_oid}

    @classmethod
    def cleanup(
        cls, repo_root: Path, worktree_path: Path | None, branch_name: str | None, *, task_id: str | None = None,
    ) -> None:
        if task_id is not None:
            cls._checkpoint_prefix(task_id)
        elif branch_name and branch_name.startswith("task/"):
            candidate = branch_name.removeprefix("task/")
            if _TASK_ID.fullmatch(candidate):
                task_id = candidate
        with cls._repo_lock(repo_root):
            if (worktree_path is not None and not worktree_path.is_symlink()
                    and repo_root.resolve().is_relative_to(worktree_path.resolve())):
                raise ValueError("Cannot remove the repository or its parent as a task worktree")
            if worktree_path is not None and worktree_path.is_symlink():
                worktree_path.unlink()
            if worktree_path is not None and repo_root.exists():
                res = cls._git(repo_root, "worktree", "remove", "--force", str(worktree_path))
                if res.returncode != 0 and worktree_path.exists():
                    # rmtree unlinks nested symlinks without visiting their targets.
                    shutil.rmtree(worktree_path, ignore_errors=True)
                cls._git(repo_root, "worktree", "prune")
            elif worktree_path is not None and worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)

            if branch_name and repo_root.exists():
                cls._git(repo_root, "branch", "-D", branch_name)
            if task_id is not None and repo_root.exists():
                cls.cleanup_checkpoints(repo_root, task_id)
