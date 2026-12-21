"""Role presets and the command, prompt, and JSONL interface for CLI agents."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable

from .handoff import handoff_options
from .paths import BASE_DIR, cli_environment, get_runtime_dir, resolve_cli_bin, resolve_codex_bin, resolve_roles_file
from .platform_support import start_isolated_process
from .review_policy import (
    _trusted_config_paths, authorize_verify_commands, load_review_policy, merge_review_policies, parse_reviewer_verdict,
)

DEFAULT_ROLES_FILE = resolve_roles_file()
DEFAULT_WORKTREE_ROOT = get_runtime_dir() / "worktrees"
CLAUDE_READ_ONLY_ERROR = "The Claude adapter cannot enforce read-only execution. Use Codex for read-only tasks."


def validate_commit_subject(subject: str) -> str:
    """Normalize a nonblank, single-line Git commit subject."""
    if not isinstance(subject, str) or any(char in subject for char in "\0\r\n") or not subject.strip():
        raise ValueError("Squash 提交主题必须是非空单行文本，不能包含 NUL、回车或换行")
    return subject.strip()


def resolve_commit_subject(
    label: str | None, task_id: str | None = None, *, commit_subject: str | None = None,
) -> str | None:
    if commit_subject is not None:
        return validate_commit_subject(commit_subject)
    if label is not None:
        if not isinstance(label, str) or label.strip() or any(char in label for char in "\0\r\n"):
            return validate_commit_subject(label)
    return validate_commit_subject(f"cli-task({task_id})") if task_id else None


def _read_cli_config(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _load_cli_config(roles_file: Path | None) -> tuple[dict, dict]:
    *inherited, path = _trusted_config_paths(roles_file)
    config = _read_cli_config(path)
    defaults = (_read_cli_config(inherited[0]) or {}) if inherited else {}
    default_roles = _object(defaults.get("roles"))
    agents = _object(defaults.get("agents"))
    roles = {}
    if config is not None:
        agent_overrides = config.get("agents")
        if isinstance(agent_overrides, dict):
            agents = {**agents, **agent_overrides}
        presets = config.get("roles", default_roles)
        if isinstance(presets, dict):
            roles = presets.copy()
            for name in ("reviewer", "researcher"):
                preset = roles.get(name, default_roles.get(name))
                if isinstance(preset, dict):
                    roles[name] = {**preset, "sandbox": "read-only", "allow_sandbox_override": False}
    return roles, agents


def load_roles(roles_file: Path | None = None) -> dict[str, dict[str, Any]]:
    """Load role presets including disabled roles."""
    roles, _ = _load_cli_config(roles_file)
    return roles


def _is_disabled(config: dict) -> bool:
    return config.get("enabled") is False or config.get("disabled") is True


def _disabled_agents(agents: dict) -> set[str]:
    return {name for name, config in agents.items() if _is_disabled(_object(config))} | {
        name.strip() for name in os.environ.get("AJIA_HARNESS_DISABLED_AGENTS", "").split(",") if name.strip()
    }


def _preset_agent(preset: dict) -> str:
    return str(preset.get("agent") or "codex")


def available_cli_roles(roles: dict, disabled_agents: set[str]) -> dict:
    return {
        name: preset for name, preset in roles.items()
        if isinstance(preset, dict) and not _is_disabled(preset) and _preset_agent(preset) not in disabled_agents
    }


def cli_roles_payload(*, full: bool = False) -> dict[str, Any]:
    roles, agents = _load_cli_config(None)
    disabled_agents = _disabled_agents(agents)
    payload = {
        "roles": roles if full else available_cli_roles(roles, disabled_agents),
        "disabled_agents": sorted(disabled_agents),
        "review_policy": load_review_policy(),
    }
    if full:
        payload["agents"] = agents
    return payload


def resolve_cli_spec(
    prompt: str,
    repo_root: str,
    role: str | None = None,
    agent: str | None = None,
    sandbox: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout_sec: int | None = None,
    roles_file: Path | None = None,
    auto_review: bool | None = None,
    review_policy: dict[str, Any] | None = None,
    allowed_paths: list[str] | None = None,
    forbidden_paths: list[str] | None = None,
    verify_commands: list[Any] | None = None,
    handoff_mode: str | None = None,
    acceptance_criteria: list[str] | None = None,
) -> tuple[bool, dict[str, Any] | str]:
    """Resolve role defaults + explicit overrides into a normalized cli_spec."""
    if not isinstance(prompt, str) or not prompt.strip():
        return False, "prompt must be a non-empty string"
    if auto_review is not None and type(auto_review) is not bool:
        return False, "Invalid auto_review: expected a boolean"
    for name, value in (("role", role), ("agent", agent), ("sandbox", sandbox), ("model", model), ("effort", effort)):
        if value is not None and not isinstance(value, str):
            return False, f"{name} must be a string"
    try:
        handoff = handoff_options(handoff_mode, acceptance_criteria)
    except ValueError as exc:
        return False, str(exc)
    roles, agents = _load_cli_config(roles_file)
    disabled_agents = _disabled_agents(agents)
    preset: dict[str, Any] = {}
    if role:
        if role not in roles:
            available = sorted(available_cli_roles(roles, disabled_agents))
            return False, f"Unknown role: {role} (available: {available})"
        if not isinstance(roles[role], dict):
            return False, f"Invalid role preset for {role!r}"
        preset = roles[role]
        if _is_disabled(preset):
            return False, f"Role {role!r} is disabled"

    preset_agent = _preset_agent(preset)
    if role and preset_agent in disabled_agents:
        return False, f"Agent {preset_agent!r} is disabled"
    resolved_agent = str(agent or preset_agent)
    if resolved_agent in disabled_agents:
        return False, f"Agent {resolved_agent!r} is disabled"
    if resolved_agent not in {"codex", "claude"}:
        return False, f"Unsupported agent: {resolved_agent}"

    preset_sandbox = preset.get("sandbox") or "read-only"
    resolved_sandbox = str(sandbox or preset_sandbox)
    if preset.get("allow_sandbox_override") is False and resolved_sandbox != preset_sandbox:
        return False, f"Role {role!r} requires sandbox={preset_sandbox!r}"
    if resolved_sandbox not in {"read-only", "workspace-write"}:
        return False, f"Unsupported sandbox: {resolved_sandbox}"
    if resolved_agent == "claude" and resolved_sandbox == "read-only":
        return False, CLAUDE_READ_ONLY_ERROR

    prefix = str(preset.get("prompt_prefix") or "").strip()
    full_prompt = f"{prefix}\n\n{prompt}" if prefix else prompt

    raw_timeout = timeout_sec if timeout_sec is not None else preset.get("timeout_sec", 120)
    try:
        resolved_timeout = int(raw_timeout)
    except (ValueError, TypeError, OverflowError):
        return False, f"Invalid timeout_sec: {raw_timeout!r}"
    if isinstance(raw_timeout, bool) or resolved_timeout <= 0:
        return False, f"Invalid timeout_sec: {raw_timeout!r}"

    def string_list(value: Any) -> bool:
        return isinstance(value, list) and all(isinstance(part, str) and part.strip() for part in value)

    def valid_commands(commands: Any) -> bool:
        return isinstance(commands, list) and all(
            (isinstance(cmd, str) and cmd.strip()) or (cmd and string_list(cmd)) for cmd in commands
        )

    for field_name, val in (("allowed_paths", allowed_paths), ("forbidden_paths", forbidden_paths)):
        if val is not None and not string_list(val):
            return False, f"Invalid {field_name}: must be a list of non-empty path patterns"

    invalid_commands = "Invalid verify_commands: must be a list of non-empty commands"
    if verify_commands is not None and not valid_commands(verify_commands):
        return False, invalid_commands
    if review_policy is not None and not isinstance(review_policy, dict):
        return False, "Invalid review_policy: must be an object"
    if isinstance(review_policy, dict):
        for field in ("auto_merge", "enabled", "allow_deletions", "require_tests_passed"):
            if field in review_policy and type(review_policy[field]) is not bool:
                return False, f"Invalid review_policy.{field}: expected a boolean"
        for field in ("max_changed_files", "max_diff_lines", "max_auto_rework", "verify_timeout_sec"):
            if field in review_policy:
                value = review_policy[field]
                if type(value) is not int or value < 0 or (field == "verify_timeout_sec" and value == 0):
                    return False, f"Invalid review_policy.{field}: invalid integer limit"
        for field in ("allowed_paths", "forbidden_paths", "protected_paths"):
            paths = review_policy.get(field)
            if paths is not None and not string_list(paths):
                return False, f"Invalid review_policy.{field}: expected a list of non-empty path patterns"
        for key in ("prechecks", "hooks", "worktree_include"):
            if key in review_policy or f"repo_{key}" in review_policy:
                return False, f"Invalid review_policy: {key} and repo_{key} can only be configured in trusted agents.json"
        if "repo_verify_commands" in review_policy or "allowed_verify_commands" in review_policy:
            return False, "Invalid review_policy: host verify command whitelist can only be configured in trusted agents.json"

    policy_commands = (review_policy or {}).get("verify_commands")
    if policy_commands is not None and not valid_commands(policy_commands):
        return False, invalid_commands
    for commands in (policy_commands, verify_commands):
        if commands is not None:
            ok_auth, auth_err = authorize_verify_commands(commands, repo_root, roles_file=roles_file, role=role)
            if not ok_auth:
                return False, auth_err

    spec: dict[str, Any] = {
        **handoff,
        "role": role,
        "agent": resolved_agent,
        "prompt": full_prompt,
        "repo_root": str(Path(repo_root).resolve()),
        "sandbox": resolved_sandbox,
        "model": model if model is not None else preset.get("model"),
        "effort": effort if effort is not None else preset.get("effort"),
        "timeout_sec": resolved_timeout,
    }
    if allowed_paths is not None:
        spec["allowed_paths"] = [p.strip() for p in allowed_paths]
    if forbidden_paths is not None:
        spec["forbidden_paths"] = [p.strip() for p in forbidden_paths]
    if verify_commands is not None:
        spec["verify_commands"] = list(verify_commands)

    if resolved_sandbox == "workspace-write":
        with_auto_review = auto_review if auto_review is not None else preset.get("auto_review", False)
        policy_overrides = merge_review_policies(review_policy, _build_contract(spec))
        if with_auto_review:
            spec["auto_review"] = True
        if with_auto_review or preset.get("review_policy") or policy_overrides:
            spec["review_policy"] = load_review_policy(roles_file, policy_overrides, role=role)
    return True, spec


def cli_task_options(body: dict[str, Any]) -> dict[str, Any]:
    """Resolve only public dispatch fields. Never pass host credentials or config paths to the worker."""
    fields = (
        "role", "agent", "sandbox", "model", "effort", "timeout_sec", "auto_review", "review_policy",
        "allowed_paths", "forbidden_paths", "verify_commands", "handoff_mode", "acceptance_criteria",
    )
    ok, spec = resolve_cli_spec(
        prompt=body["prompt"], repo_root=str(body.get("repo_root") or BASE_DIR),
        **{key: body[key] for key in fields if key in body},
    )
    if not ok:
        raise ValueError(spec)
    assert isinstance(spec, dict)
    label = body.get("label")
    if label is None:
        label = spec.get("role") or f"{spec['agent']}-job"
    if spec["sandbox"] == "workspace-write":
        resolve_commit_subject(label)
    return {**spec, "label": str(label), "depends_on": body.get("depends_on")}


def _build_contract(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        key: spec[key] for key in ("allowed_paths", "forbidden_paths", "verify_commands")
        if spec.get(key) is not None
    }


def _task_review_policy(
    spec: dict[str, Any], load_policy: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    return load_policy(
        overrides=merge_review_policies(spec.get("review_policy"), _build_contract(spec)),
        role=spec.get("role"),
    )


def extract_cli_text(ev: dict[str, Any]) -> str | None:
    """Extract human-readable text from a Codex or Claude JSONL event."""
    if isinstance(ev.get("result"), str) and ev["result"]:
        return ev["result"]
    if isinstance(ev.get("message"), str) and ev["message"]:
        return ev["message"]
    item = ev.get("item")
    if isinstance(item, dict):
        if isinstance(item.get("text"), str) and item["text"]:
            return item["text"]
        content = item.get("content")
        if isinstance(content, str) and content:
            return content
        if isinstance(content, list):
            parts = [p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
            joined = "\n".join(p for p in parts if p)
            if joined:
                return joined
    msg = ev.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, list):
            parts = [p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
            joined = "\n".join(p for p in parts if p)
            if joined:
                return joined
    return None


def _activity_text(value: Any, limit: int = 120, *, compact: bool = True) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = " ".join(value.split()) if compact else value
    return text[:limit - 1] + "…" if len(text) > limit else text


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def extract_cli_activity(ev: dict[str, Any], *, reviewer: bool = False) -> dict[str, Any] | None:
    """Summarize one Codex or Claude event for the live activity feed."""
    ev = _object(ev)
    event_type = ev.get("type")
    if event_type == "stream_event":
        ev = _object(ev.get("event"))
        event_type = ev.get("type")
    phase = "reviewing" if reviewer else "coding"
    message_kind = "review" if reviewer else "message"

    def entry(kind: str, summary: str, target: str | None = None) -> dict[str, Any]:
        return {"kind": kind, "summary": _activity_text(summary), "target": target, "phase": phase}

    def message_entry(text: Any) -> dict[str, Any] | None:
        if not isinstance(text, str) or not text.strip():
            return None
        if reviewer and '"verdict"' in text:
            try:
                verdict = parse_reviewer_verdict(text)
            except (ValueError, RecursionError):
                pass
            else:
                text = verdict["summary"].strip() or "已提交审查结果"
        return entry(message_kind, text)

    if event_type in ("item.started", "item.completed"):
        item = _object(ev.get("item"))
        item_type = item.get("type")
        if item_type == "command_execution":
            command = _activity_text(item.get("command"), 240, compact=False)
            label = "执行命令" if event_type == "item.started" else "命令结束"
            return entry("command", f"{label} {command}" if command else label, command)
        if item_type == "file_change":
            changes = item.get("changes")
            paths = [
                path for change in (changes if isinstance(changes, list) else [])
                if (path := _activity_text(_object(change).get("path"), 240, compact=False))
            ]
            if not paths and (path := _activity_text(item.get("path"), 240, compact=False)):
                paths.append(path)
            label = "修改文件"
            if paths:
                label += f" {paths[0]}" + (f" 等 {len(paths)} 个文件" if len(paths) > 1 else "")
            return entry("edit", label, paths[0] if paths else None)
        if item_type == "agent_message":
            return message_entry(extract_cli_text(ev))
        if item_type == "mcp_tool_call":
            server, tool = (_activity_text(item.get(key), 120) for key in ("server", "tool"))
            target = "/".join(part for part in (server, tool) if part) or None
            return entry("tool", f"调用 MCP 工具 {target}" if target else "调用 MCP 工具", target)
        if item_type == "web_search":
            action = _object(item.get("action"))
            query = _activity_text(item.get("query") or action.get("url") or action.get("query"), 240)
            return entry("search", f"搜索网页 {query}" if query else "搜索网页", query)
        if item_type == "reasoning" and event_type == "item.completed":
            return entry(message_kind, "分析任务")
        return None

    if event_type == "assistant":
        content = _object(ev.get("message")).get("content")
        blocks = list(map(_object, content)) if isinstance(content, list) else []
    elif event_type == "content_block_start":
        blocks = [_object(ev.get("content_block"))]
    elif event_type == "tool_use":
        blocks = [ev]
    else:
        return None

    for block in blocks:
        if block.get("type") != "tool_use" or not (name := _activity_text(block.get("name"))):
            continue
        args = _object(block.get("input"))
        tool_type = name.lower()
        if tool_type == "read":
            kind, target = "read", args.get("file_path") or args.get("path")
        elif tool_type in ("edit", "write", "multiedit", "notebookedit"):
            kind, target = "edit", args.get("file_path") or args.get("notebook_path")
        elif tool_type == "bash":
            kind, target = "command", args.get("command")
        elif tool_type in ("grep", "glob", "websearch"):
            kind, target = "search", args.get("pattern") or args.get("query") or args.get("path")
        else:
            kind, target = "tool", args.get("file_path") or args.get("url")
        target = _activity_text(target, 240, compact=False)
        return entry(kind, f"{name} {target}" if target else name, target)
    for block in blocks:
        if block.get("type") == "text" and (message := message_entry(block.get("text"))):
            return message
    if any(block.get("type") == "thinking" for block in blocks):
        return entry(message_kind, "分析任务")
    return None


_CODEX_TOKENS = ("input_tokens", "cached_input_tokens", "output_tokens")
_CLAUDE_TOKENS = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _reported_cli_usage(ev: dict[str, Any]) -> dict[str, Any]:
    event_type = ev.get("type")
    codex = event_type == "turn.completed"
    message = _object(ev.get("message"))
    if codex or event_type == "result":
        usage = _object(ev.get("usage"))
    elif message:
        usage = _object(message.get("usage"))
    else:
        return {}

    counts = {
        key: count for key in (_CODEX_TOKENS if codex else _CLAUDE_TOKENS)
        if (count := _token_count(usage.get(key))) is not None
    }
    for source in (ev, usage, message):
        for key in ("total_cost_usd", "cost_usd"):
            cost = source.get(key)
            if type(cost) in (int, float) and 0 <= cost <= sys.float_info.max:
                return {**counts, "cost_usd": float(cost)}
    return counts


def _normalize_usage(usage: dict[str, Any], *, codex: bool) -> dict[str, Any]:
    cached = usage.get("cached_input_tokens" if codex else "cache_read_input_tokens", 0)
    inputs = usage.get("input_tokens", 0)
    if not codex:
        # Claude's input field excludes both cache reads and cache writes.
        inputs += cached + usage.get("cache_creation_input_tokens", 0)
    return {
        "input_tokens": inputs, "cached_input_tokens": cached,
        "output_tokens": usage.get("output_tokens", 0), "cost_usd": usage.get("cost_usd"),
    }


def extract_cli_usage(ev: dict[str, Any]) -> dict[str, Any] | None:
    """Return normalized token counts and any native cost reported by the CLI."""
    ev = _object(ev)
    usage = _reported_cli_usage(ev)
    return _normalize_usage(usage, codex=ev.get("type") == "turn.completed") if usage else None


class CliUsageStream:
    """Keep Claude's provisional messages and final result from being counted twice."""

    def __init__(self) -> None:
        self._messages: dict[str | None, dict[str, Any]] = {}

    def record(self, ev: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """Return a Codex turn delta or a Claude invocation snapshot."""
        if ev.get("type") == "turn.completed":
            usage = extract_cli_usage(ev)
            return {**(usage or {}), "turns": 1}, False
        final = ev.get("type") == "result"
        turns = _token_count(ev.get("num_turns")) if final else None
        usage = _reported_cli_usage(ev)
        if not usage and turns is None:
            return None, False
        if not final:
            message = _object(ev.get("message"))
            message_id = message.get("id")
            key = message_id if isinstance(message_id, str) else None
            self._messages.setdefault(key, {}).update(usage)
        snapshot = {key: sum(msg.get(key, 0) for msg in self._messages.values()) for key in _CLAUDE_TOKENS}
        costs = [msg["cost_usd"] for msg in self._messages.values() if "cost_usd" in msg]
        if costs and math.isfinite(cost := sum(costs)):
            snapshot["cost_usd"] = cost
        if final:
            # The result replaces the fields it reports, including a cost-only result.
            snapshot.update(usage)
        return {
            **_normalize_usage(snapshot, codex=False),
            "turns": turns if turns is not None else len(self._messages) or 1,
        }, True


def build_cli_command(
    agent: str,
    prompt: str,
    cwd: str,
    sandbox: str,
    model: str | None = None,
    effort: str | None = None,
    thread_id: str | None = None,
    rework_count: int = 0,
) -> list[str]:
    """Build non-interactive CLI invocation for the target agent binary."""
    if agent == "codex":
        codex_bin = resolve_codex_bin()
        cmd = [
            codex_bin,
            "exec",
            "--json",
            "--skip-git-repo-check",
            "-s",
            sandbox,
            "-C",
            cwd,
        ]
        if model:
            cmd.extend(["-m", model])
        if effort:
            cmd.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if thread_id and rework_count > 0:
            cmd.extend(["resume", thread_id, prompt])
        else:
            cmd.append(prompt)
        return cmd

    if agent == "claude":
        # Persisted tasks can reach dispatch without going through resolve_cli_spec again.
        if sandbox != "workspace-write":
            raise ValueError(CLAUDE_READ_ONLY_ERROR)
        claude_bin = resolve_cli_bin("claude")
        cmd = [
            claude_bin,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
        ]
        if model:
            cmd.extend(["--model", model])
        if thread_id and rework_count > 0:
            cmd.extend(["--resume", thread_id])
        return cmd

    raise ValueError(f"Unsupported agent: {agent}")


def build_effective_prompt(
    spec: dict[str, Any], task: dict[str, Any], *, policy: dict[str, Any] | None = None,
) -> str:
    """Append build contract and steering / rework history when running in a worktree."""
    base_prompt = str(spec["prompt"])
    if policy is None:
        policy = _task_review_policy(spec, load_review_policy)
    allowed = policy.get("allowed_paths")
    forbidden = policy.get("forbidden_paths")
    lines = [base_prompt]
    if spec.get("acceptance_criteria"):
        lines.extend(["", "[ACCEPTANCE CRITERIA / 本单验收项]", json.dumps(spec["acceptance_criteria"], ensure_ascii=False)])
    upstream = (task.get("active_round_upstream_handoff") or {}).get("text")
    if upstream:
        lines.extend(["", upstream])
    subject = (
        resolve_commit_subject(task.get("label"), task.get("task_id"))
        if spec.get("sandbox") == "workspace-write" else None
    )
    if subject is not None:
        lines.extend([
            "",
            "[COMMIT CONTRACT / 提交契约]",
            f"- 最终将以单笔 squash 提交合入目标分支，提交主题为「{subject}」。请使用此主题，勿另加 cli-task(...) 前缀。",
            "- 交卷后系统会在隔离环境中预检 Git 提交钩子。若仓库校验 CHANGELOG.md 标题、空白或提交格式，请遵循仓库规则并使用上述主题。",
        ])
    if allowed is not None or forbidden:
        lines.extend(["", "[BUILD CONTRACT / 施工契约]"])
        if allowed is not None:
            lines.append(f"- 允许修改范围 (allowed_paths): {', '.join(allowed) if allowed else '不允许修改文件'}")
        if forbidden:
            lines.append(f"- 严禁触碰路径 (forbidden_paths): {', '.join(forbidden)}")
        lines.append("- 任何超出范围或触碰禁区的文件修改将在交卷时被自动拦截打回。")

    steers = task.get("steering_messages") or []
    rework_count = int(task.get("rework_count") or 0)
    if not steers and rework_count == 0:
        return "\n".join(lines)

    lines.extend(["", "[STEERING / REWORK CONTEXT]"])
    if task.get("thread_id"):
        lines.append(f"上次会话 thread_id： {task['thread_id']}")
    lines.append(f"返工轮次：#{rework_count}")
    lines.append("请在现有工作区变更基础上执行以下指引：")
    for item in steers:
        lines.append(f"- (#{item.get('seq')}) {item.get('instruction')}")
    return "\n".join(lines)


def run_cli_subprocess(
    cmd: list[str], cwd: str, timeout_sec: int, *,
    on_start: Callable[[subprocess.Popen[str]], None],
    terminate: Callable[[subprocess.Popen[str]], None],
    on_event: Callable[[int, dict[str, Any], str | None, str | None, str | None], None],
) -> str | None:
    """Stream CLI events while draining stderr and enforcing the execution timeout."""
    timed_out = threading.Event()
    timer = None
    try:
        proc = start_isolated_process(
            cmd,
            cwd=cwd,
            env=cli_environment(cmd[0]),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        on_start(proc)

        def _on_timeout() -> None:
            timed_out.set()
            terminate(proc)

        timer = threading.Timer(timeout_sec, _on_timeout)
        timer.daemon = True
        timer.start()

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            for chunk in iter(lambda: proc.stderr.read(4096), ""):
                stderr_chunks.append(chunk)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        thread_id: str | None = None
        final_message: str | None = None
        event_count = 0

        if proc.stdout is not None:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    ev = {"type": "raw_line", "text": line}
                if not isinstance(ev, dict):
                    ev = {"type": "raw_line", "text": line}
                event_count += 1
                ev_tid = ev.get("thread_id") or ev.get("session_id")
                if isinstance(ev_tid, str) and ev_tid:
                    thread_id = ev_tid
                extracted = extract_cli_text(ev)
                if extracted:
                    final_message = extracted
                on_event(event_count, ev, extracted, thread_id, final_message)

        returncode = proc.wait()
        stderr_thread.join(timeout=2.0)
        stderr_text = "".join(stderr_chunks)

        if timed_out.is_set():
            raise RuntimeError(f"cli_timeout_after_{timeout_sec}s")
        if returncode != 0:
            err_detail = stderr_text.strip() or final_message or f"exit_code_{returncode}"
            raise RuntimeError(f"cli_exit_{returncode}: {err_detail[:400]}")
        return final_message
    finally:
        if timer is not None:
            timer.cancel()
