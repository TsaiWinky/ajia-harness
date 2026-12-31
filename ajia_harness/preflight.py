"""Read-only dispatch preview. Never create a task, worktree, ticket, or test run."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .cli_spec import CLAUDE_READ_ONLY_ERROR, _task_review_policy, cli_roles_payload, cli_task_options, resolve_cli_spec
from .model_view import summarize_tool_result
from .paths import BASE_DIR, cli_environment, get_runtime_dir, resolve_cli_bin
from .platform_support import start_isolated_process, terminate_process_group
from .review_policy import load_review_policy, load_trusted_prechecks, resolve_verify_commands
from .task_engine import TaskEngine, TaskStatus
from .worktree_manager import WorktreeManager


_AUTH_ARGS = {"codex": ["login", "status"], "claude": ["auth", "status"]}
_AUTH_TIMEOUT = 3


def _auth_status(agent: str, executable: str) -> str:
    """Only run known status commands outside the target repository. Discard account details."""
    try:
        proc = start_isolated_process(
            [executable, *_AUTH_ARGS[agent]], cwd=BASE_DIR, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=cli_environment(executable),
        )
        try:
            code = proc.wait(timeout=_AUTH_TIMEOUT)
        except subprocess.TimeoutExpired:
            terminate_process_group(proc)
            proc.wait(timeout=1)
            return "unknown"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "unknown"
    return {0: "signed_in", 1: "signed_out"}.get(code, "unknown")


def _writable_directory(path: Path) -> bool:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path.is_dir() and os.access(path, os.W_OK | os.X_OK)


def _worktree_check(root: Path, worktree_root: Path) -> str:
    # rev-parse reads metadata without checking out files or running repository hooks.
    try:
        result = WorktreeManager._git(
            root, "rev-parse", "--is-inside-work-tree", "--path-format=absolute", "--git-common-dir",
            "--verify", "HEAD^{commit}", timeout=3,
        )
    except FileNotFoundError:
        return "git_missing"
    except (OSError, subprocess.TimeoutExpired):
        return "git_unavailable"
    lines = result.stdout.splitlines()
    if not lines or lines[0] != "true":
        return "not_git_worktree"
    if result.returncode or len(lines) != 3:
        return "no_commit"
    try:
        if not all(_writable_directory(p) for p in (root, Path(lines[1]), worktree_root)):
            return "worktree_not_writable"
    except OSError:
        return "worktree_not_writable"
    return "ready"


def _target_status(root: Path) -> str:
    """Approximate the merge gate without refreshing the index or invoking external filters."""
    try:
        filters = WorktreeManager._git(
            root, "config", "-z", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$", timeout=1,
        )
        if filters.returncode not in (0, 1):
            return "unknown"
        options = ["--no-optional-locks", "-c", "core.fsmonitor=false"]
        for key in sorted(set(filters.stdout.split("\0")) - {""}):
            if "=" in key or not key.startswith("filter.") or not key.endswith((".clean", ".process")):
                return "unknown"
            options.extend(["-c", key + "=", "-c", key.rsplit(".", 1)[0] + ".required=false"])
        status = WorktreeManager._git(
            root, *options, "status", "--porcelain", "--untracked-files=no",
            "--no-renames", "--ignore-submodules=dirty", timeout=2,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "unknown"
    if status.returncode:
        return "unknown"
    return "dirty" if status.stdout else "clean"


def _spec_issue(error: str) -> str:
    # Validation errors can contain caller-provided commands. Only return stable diagnostics.
    if error.startswith("未经可信配置授权"):
        return "verify_unauthorized"
    if error == CLAUDE_READ_ONLY_ERROR or "requires sandbox=" in error:
        return "sandbox_unsupported"
    if error.startswith("Unknown role:") or "is disabled" in error:
        return "role_unavailable"
    return "invalid_request"


_HINTS = {
    "role_unavailable": "角色或 CLI 未启用，请选择可用角色或检查 agents.json。",
    "sandbox_unsupported": "角色与沙箱不兼容，只读任务请使用 Codex。",
    "invalid_request": "请检查角色、任务参数和审查策略。",
    "invalid_root": "请填写可访问的本地仓库目录，只读任务也需要有效目录。",
    "git_missing": "未找到 Git，请安装并确认宿主程序的 PATH。",
    "git_unavailable": "无法检查 Git，请确认目录权限并重试。",
    "not_git_worktree": "写入任务需要 Git 工作区，请检查仓库路径与 Git 信任设置。",
    "no_commit": "无法解析 HEAD，请确认仓库已有提交。",
    "worktree_not_writable": "请检查目标目录、Git 元数据和插件工作树目录的写入权限。",
    "target_dirty": "目标仓库有未提交的已跟踪改动。任务从 HEAD 开始，合并前请先提交或用 git stash 暂存。",
    "target_unknown": "未能确认目标仓库是否干净，合并前请检查 git status。",
    "reviewer_unavailable": "只读审查角色不可用，请检查 reviewer_role 和 Codex 配置，或关闭自动审查改用人工审批。",
    "manual_review": "本次未启用自动审查，写入结果需人工审批。",
    "manual_merge": "策略要求人工确认合并，即使自动审查通过也需确认。",
    "verification_missing": "缺少独立验证命令，需人工审批。可在 agents.json 的 repo_verify_commands 中配置此仓库。",
    "verify_unauthorized": "验证命令未获授权，请对照可信 agents.json 中的命令白名单。",
    "invalid_policy": "无法加载验证或增量预检配置，请检查 agents.json。",
    "dependency_missing": "找不到上游任务，请核对 depends_on。",
    "dependency_failed": "上游任务已失败或取消，请改用可交付的上游任务。",
    "dependency_waiting": "所有上游任务成功完成后，下游任务才会开始执行。",
}


def dispatch_preflight(
    request: dict[str, Any], engine: TaskEngine, *, worktree_root: Path | None = None,
) -> dict[str, Any]:
    """Resolve the effective worker and review policy with the dispatcher's own rules."""
    issues: list[dict[str, str]] = []
    report: dict[str, Any] = {
        "status": "blocked", "can_dispatch": False, "merge": "blocked", "issues": issues,
    }

    def issue(code: str, *, level: str = "block", hint: str = "", **details: str) -> None:
        issues.append({"code": code, "level": level, "hint": hint or _HINTS[code], **details})

    root = request.get("repo_root")
    if not isinstance(root, str) or not root.strip() or "\x00" in root:
        issue("invalid_root")
        return report
    check_auth = request.get("check_auth", False)
    deps = request.get("depends_on", [])
    if type(check_auth) is not bool or not isinstance(deps, list) or any(
        not isinstance(dep, str) or not dep.strip() for dep in deps
    ):
        issue("invalid_request")
        return report
    try:
        spec = cli_task_options({**request, "prompt": "Preflight"})
    except (ValueError, TypeError, OSError, OverflowError, RuntimeError) as exc:
        issue(_spec_issue(str(exc)))
        return report

    write = spec["sandbox"] == "workspace-write"
    report.update(role=spec["role"], sandbox=spec["sandbox"], merge="manual" if write else "not_applicable")
    repo = Path(spec["repo_root"])
    if not os.access(repo, os.R_OK | os.X_OK) or not repo.is_dir():
        issue("invalid_root")
    elif write:
        git = _worktree_check(repo, worktree_root or get_runtime_dir() / "worktrees")
        report["git"] = git
        if git != "ready":
            issue(git)
        else:
            report["target"] = _target_status(repo)

    checked: dict[str, dict[str, Any]] = {}

    def check_cli(component: str, agent: str) -> None:
        if agent in checked:
            report[component] = checked[agent]
            return
        binary = shutil.which(resolve_cli_bin(agent))
        info = {"agent": agent, "available": bool(binary), "auth": "not_checked"}
        report[component] = checked[agent] = info
        if not binary:
            issue("cli_missing", component=component, agent=agent,
                  hint=f"找不到可执行的 {agent}，请检查 PATH 或设置 {agent.upper()}_BIN。")
        elif check_auth:
            info["auth"] = _auth_status(agent, os.path.abspath(binary))
            if info["auth"] == "signed_out":
                login = "codex login" if agent == "codex" else "claude auth login"
                issue("signed_out", component=component, agent=agent, hint=f"请在宿主环境运行 {login} 后重试。")
            elif info["auth"] == "unknown":
                issue("auth_unknown", component=component, agent=agent, level="warning",
                      hint=f"登录状态未知，请手动检查 {agent} {' '.join(_AUTH_ARGS[agent])}。")

    check_cli("worker", spec["agent"])
    if write:
        try:
            policy = _task_review_policy(spec, load_review_policy)
            commands = resolve_verify_commands(policy, repo)
            report["verify_command_count"] = len(commands)
            report["precheck_count"] = len(load_trusted_prechecks(str(repo)))
            auto_review = bool(spec.get("auto_review") and policy["enabled"])
            report["auto_review"] = auto_review
            if not auto_review:
                issue("manual_review", level="info")
            else:
                role = policy["reviewer_role"]
                ok, reviewer = resolve_cli_spec("Preflight", str(repo), role=role, sandbox="read-only", auto_review=False)
                if not role or not ok:
                    issue("reviewer_unavailable")
                else:
                    report["reviewer_role"] = role
                    check_cli("reviewer", reviewer["agent"])
                if not policy["auto_merge"]:
                    issue("manual_merge", level="info")
                elif policy["require_tests_passed"] and not commands:
                    issue("verification_missing", level="warning")
                else:
                    report["merge"] = "eligible"
        except PermissionError:
            issue("verify_unauthorized")
        except (ValueError, TypeError, OSError, KeyError, OverflowError):
            issue("invalid_policy")
        if report.get("target") == "dirty":
            issue("target_dirty", level="warning")
            report["merge"] = "blocked"
        elif report.get("target") == "unknown":
            issue("target_unknown", level="warning")
            if report["merge"] == "eligible":
                report["merge"] = "unknown"

    waiting = False
    for dep, status in engine.dependency_statuses([dep.strip() for dep in deps]).items():
        if status is None:
            issue("dependency_missing", task_id=dep)
        elif status in {TaskStatus.FAILED, TaskStatus.CANCELLED}:
            issue("dependency_failed", task_id=dep)
        elif status != TaskStatus.COMPLETED:
            waiting = True
            issue("dependency_waiting", level="info", task_id=dep)

    if any(item["level"] == "block" for item in issues):
        report["merge"] = "blocked"
    else:
        report["can_dispatch"] = True
        report["status"] = "waiting" if waiting else "warning" if issues else "ready"
    return report


def preview_roles(request: dict[str, Any], engine: TaskEngine, worktree_root: Path | None = None) -> dict[str, Any]:
    full = request.get("detail") == "full"
    roles = cli_roles_payload(full=full)
    if not full:
        roles = summarize_tool_result("list_cli_roles", roles)
    return {**roles, "preflight": dispatch_preflight(request, engine, worktree_root=worktree_root)}
