"""Minimal MCP stdio server for Mode A (in-process) and Mode B (daemon adapter)."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from urllib.parse import quote, urlencode, urlparse

import anyio
import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.context import ServerRequestContext
from mcp.server.stdio import stdio_server

from . import __version__ as APP_VERSION
from .diff_parser import parse_unified_diff, read_approval_diff_preview
from .model_view import summarize_tool_result, validate_tool_payload
from .paths import BASE_DIR, get_data_dir, get_log_dir, get_runtime_dir, resolve_codex_bin
from .cli_spec import cli_roles_payload, resolve_commit_subject, validate_commit_subject
from .cli_orchestrator import (
    CliTaskDispatcher, WorktreeManager, normalize_cancel_reason, prune_terminal_tasks, resolve_cli_spec,
    rollback_request_error,
)
from .task_engine import CLI_START_ARGUMENTS, StateCommitError, TaskEngine
from .ui_payload import approval_is_pending, compact_task as _compact_task, task_counts as _task_counts
from .ui_preferences import read_ui_preferences, write_ui_preferences
from .wire_logger import LifecycleLogger, logged_stdio_streams

LOG_DIR = get_log_dir()
WATCH_STATUSES = ("waiting_for_approval", "completed", "failed", "cancelled")
INITIAL_WAIT_SEC = 25
LONG_WAIT_SEC = 150
PANE_PROTOCOL_VERSION = 2
APPROVAL_TIMEOUT_FLOOR_SEC = 60
APPROVAL_TIMEOUT_FALLBACK_SEC = 600
APPROVAL_TIMEOUT_MAX_SEC = 3600
APPROVAL_PROGRESS_INTERVAL_SEC = 20


_DELIVERY_SECRET_FIELDS = {
    "origin_binding_ticket", "notice_receipt_ticket", "delivery_token", "claim_token", "x-harness-delivery-token",
}


def _without_delivery_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_delivery_secrets(item)
            for key, item in value.items() if key.lower() not in _DELIVERY_SECRET_FIELDS
        }
    if isinstance(value, list):
        return [_without_delivery_secrets(item) for item in value]
    return value


class HarnessWireLogger(LifecycleLogger):
    def _sanitize_payload(self, direction: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        return super()._sanitize_payload(direction, _without_delivery_secrets(payload))

    def log_lifecycle(self, event: str, **details: Any) -> None:
        if event == "wire_read_exception":
            # Parser exceptions can include the unparsed request and its credentials.
            details = {"error": "Invalid JSON-RPC input"}
        super().log_lifecycle(event, **_without_delivery_secrets(details))


def _default_daemon_url() -> str:
    explicit = os.environ.get("AJIA_HARNESS_URL")
    if explicit and explicit.strip():
        return explicit.strip()
    port = os.environ.get("AJIA_HARNESS_PORT") or "18923"
    return f"http://127.0.0.1:{port.strip()}"


DEFAULT_DAEMON_URL = _default_daemon_url()
CODEX_BIN = resolve_codex_bin()
_DAEMON_START_LOCK = threading.Lock()
_AUTO_START_CONFIG: tuple[str, Path] | None = None
_DAEMON_CONFLICT_ERROR: str | None = None
_CLI_EXECUTION_ROUTE = re.compile(r"/(?:cli-tasks|tasks/[^/]+/(?:rework|resume))\Z")

APP_URI = "ui://ajia-harness/app.html"
APP_MIME = "text/html;profile=mcp-app"
DEFAULT_APP_HTML_PATH = BASE_DIR / "web" / "mcp_app.html"
HARNESS_PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Ajia Harness"},
            {"type": "global", "title": "Ajia Harness"},
        ]
    },
}
APP_ONLY_META: dict[str, Any] = {"ui": {"visibility": ["app"]}}
MODEL_SUMMARY_TOOLS = {
    "list_cli_tasks", "get_cli_task", "wait_cli_task", "start_cli_task",
    "rework_cli_task", "resume_cli_task", "list_cli_roles",
}
APP_ONLY_TOOLS = {
    "app_list_tasks",
    "app_watch_task",
    "app_get_task_brief",
    "app_get_task_diff",
    "app_resolve_approval",
    "app_rollback_round",
    "app_prune_tasks",
    "app_retry_task",
    "app_resume_task",
    "app_cancel_task",
    "app_set_ui_preferences",
}


def _read_local_approval_token() -> str | None:
    env_token = os.environ.get("AJIA_HARNESS_APPROVAL_TOKEN")
    if isinstance(env_token, str) and env_token.strip():
        return env_token.strip()
    token_path = get_runtime_dir() / "approval.token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
        return token or None
    except OSError:
        return None


def _approval_headers() -> dict[str, str]:
    token = _read_local_approval_token()
    return {"X-Approval-Token": token} if token else {}


def _is_connection_refused(err: BaseException) -> bool:
    if isinstance(err, ConnectionRefusedError):
        return True
    if isinstance(err, urllib.error.URLError) and isinstance(err.reason, ConnectionRefusedError):
        return True
    return False


def _probe_daemon_health(
    daemon_url: str,
    timeout: float = 1.5,
    *,
    expected_data_dir: Path | None = None,
    expected_version: str | None = None,
) -> tuple[str, str | None]:
    """Return ('healthy'|'mismatch'|'unreachable', error_message_if_mismatch)."""
    base_url = daemon_url.rstrip("/")
    req = urllib.request.Request(f"{base_url}/health", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return "unreachable", None
            raw = resp.read().decode("utf-8")
            body = json.loads(raw) if raw else {}
            if not body.get("ok"):
                return "unreachable", None
            if expected_data_dir is not None:
                actual_raw = body.get("data_dir")
                actual_dir = Path(actual_raw).expanduser().resolve() if isinstance(actual_raw, str) and actual_raw.strip() else None
                want_dir = expected_data_dir.expanduser().resolve()
                if actual_dir != want_dir:
                    return (
                        "mismatch",
                        f"Mode B daemon conflict at {base_url}: running daemon uses data_dir={actual_raw!r} "
                        f"(version={body.get('version')!r}), expected data_dir={str(want_dir)!r} "
                        f"(version={expected_version!r}). Stop the existing daemon or set AJIA_HARNESS_PORT.",
                    )
            if expected_version is not None and body.get("version") != expected_version:
                return (
                    "mismatch",
                    f"Mode B daemon version mismatch at {base_url}: running version={body.get('version')!r}, "
                    f"expected {expected_version!r}. Restart the daemon to match this plugin version.",
                )
            return "healthy", None
    except Exception:
        return "unreachable", None


def _ensure_local_daemon(daemon_url: str, log_dir: Path) -> tuple[bool, str | None]:
    """Start the local Mode B daemon if daemon_url targets localhost and is unreachable.

    Returns (ok, conflict_error). Refuses to reuse a daemon bound to a different data_dir/version.
    """
    global _DAEMON_CONFLICT_ERROR
    parsed = urlparse(daemon_url)
    host = parsed.hostname or ""
    if parsed.scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        return False, None
    port = parsed.port or 18923
    base_url = daemon_url.rstrip("/")
    expected_data_dir = get_data_dir()
    status, conflict = _probe_daemon_health(
        base_url, expected_data_dir=expected_data_dir, expected_version=APP_VERSION
    )
    if status == "healthy":
        _DAEMON_CONFLICT_ERROR = None
        return True, None
    if status == "mismatch":
        _DAEMON_CONFLICT_ERROR = conflict
        return False, conflict
    with _DAEMON_START_LOCK:
        status, conflict = _probe_daemon_health(
            base_url, expected_data_dir=expected_data_dir, expected_version=APP_VERSION
        )
        if status == "healthy":
            _DAEMON_CONFLICT_ERROR = None
            return True, None
        if status == "mismatch":
            _DAEMON_CONFLICT_ERROR = conflict
            return False, conflict
        runtime_dir = get_runtime_dir()
        runtime_dir.mkdir(parents=True, exist_ok=True)
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / "daemon_stderr.log").open("a", encoding="utf-8") as err_log:
            subprocess.Popen(
                [
                    sys.executable,
                    str(BASE_DIR / "daemon.py"),
                    "--host",
                    host,
                    "--port",
                    str(port),
                    "--state-file",
                    str(runtime_dir / "daemon_state.json"),
                    "--pid-file",
                    str(runtime_dir / "daemon.pid"),
                    "--log-dir",
                    str(log_dir),
                ],
                cwd=str(BASE_DIR),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=err_log,
                start_new_session=True,
            )
        for _ in range(30):
            time.sleep(0.1)
            status, conflict = _probe_daemon_health(
                base_url, expected_data_dir=expected_data_dir, expected_version=APP_VERSION
            )
            if status == "healthy":
                _DAEMON_CONFLICT_ERROR = None
                return True, None
            if status == "mismatch":
                _DAEMON_CONFLICT_ERROR = conflict
                return False, conflict
    return False, None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_json(method: str, url: str, payload: dict[str, Any] | None = None,
               timeout: float = 15.0, *, headers: dict[str, str] | None = None,
               _allow_auto_start: bool = True) -> tuple[int, dict[str, Any]]:
    bound_submit = method == "POST" and payload is not None and payload.get("origin_binding_ticket") is not None
    receipt_submit = method == "POST" and payload is not None and "notice_receipt_ticket" in payload
    if bound_submit or receipt_submit:
        parsed = urlparse(url)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
            return 400, {"error": "Delivery credentials require a local Mode B daemon"}
    if _AUTO_START_CONFIG is not None and _DAEMON_CONFLICT_ERROR is not None:
        auto_url, auto_log_dir = _AUTO_START_CONFIG
        if url.startswith(auto_url.rstrip("/")):
            ok, conflict = _ensure_local_daemon(auto_url, auto_log_dir)
            if not ok and conflict:
                return 503, {"error": conflict, "daemon_conflict": True}
    approval_post = method == "POST" and urlparse(url).path == "/api/approve"
    if (approval_post and payload and payload.get("source") == "mcp_app_ui"
            and payload.get("decision") in ("approve", "approved")):
        timeout = _app_approval_timeout(url, payload)
    if method == "POST" and (route := _CLI_EXECUTION_ROUTE.search(url)):
        # A manually managed daemon must support the current sandbox rules before starting another run.
        code, health = _http_json("GET", url[:route.start()] + "/health",
                                  timeout=min(timeout, 5.0), _allow_auto_start=_allow_auto_start)
        if code != 200:
            error = {"error": health.get("error") or "Daemon health check failed before task submission"}
            if health.get("daemon_conflict"):
                error["daemon_conflict"] = True
            return 503, error
        if not health.get("ok") or health.get("version") != APP_VERSION:
            return 503, {
                "error": f"Daemon version mismatch: running {health.get('version')!r}, "
                         f"expected {APP_VERSION!r}. Restart the daemon before submitting tasks.",
                "daemon_conflict": True,
            }
        if bound_submit and health.get("conversation_outbox") != 1:
            return 503, {"error": "Daemon does not support origin binding. Restart it before submitting a bound task."}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"} if data is not None else {}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    urlopen = urllib.request.urlopen
    if bound_submit or receipt_submit:
        # Use a direct local connection even with a configured proxy or redirect.
        urlopen = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open
    try:
        try:
            response = urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as err:
            response = err
        with response as resp:
            raw = resp.read().decode("utf-8")
            if isinstance(resp, urllib.error.HTTPError):
                try:
                    error = json.loads(raw) if raw else {"error": str(resp)}
                except json.JSONDecodeError:
                    error = {"error": raw}
                return resp.code, error if isinstance(error, dict) else {"error": str(resp)}
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                return 502, {"error": "Invalid daemon response: expected a JSON object"}
            return resp.status, body
    except (UnicodeError, json.JSONDecodeError):
        return 502, {"error": "Invalid daemon response: expected a JSON object"}
    except (urllib.error.URLError, http.client.HTTPException, OSError) as err:
        reason = getattr(err, "reason", err)
        if approval_post and isinstance(reason, TimeoutError):
            return 504, {"ok": False, "error": "等待审批结果超时，审批可能仍在处理中。请刷新任务状态后再决定是否重试。"}
        if _allow_auto_start and _AUTO_START_CONFIG is not None and _is_connection_refused(err):
            auto_url, auto_log_dir = _AUTO_START_CONFIG
            if url.startswith(auto_url.rstrip("/")):
                ok, conflict = _ensure_local_daemon(auto_url, auto_log_dir)
                if ok:
                    return _http_json(
                        method, url, payload, timeout=timeout, headers=headers, _allow_auto_start=False
                    )
                if conflict:
                    return 503, {"error": conflict, "daemon_conflict": True}
        return 503, {"error": f"Mode B daemon unreachable at {url}: {reason}"}


def _app_approval_timeout(url: str, payload: dict[str, Any]) -> int:
    query = urlencode({
        "task_id": payload.get("task_id", ""),
        "approval_id": payload.get("approval_id", ""),
        "timeout_only": 1,
        "include_diff": 0,
    })
    code, body = _http_json("GET", f"{url}?{query}", timeout=3.0, _allow_auto_start=False)
    budget = body.get("approval_timeout_sec") if code == 200 else None
    # Older daemons and failed budget lookups can still handle the approval POST.
    if type(budget) is not int or budget <= 0:
        budget = APPROVAL_TIMEOUT_FALLBACK_SEC
    return min(APPROVAL_TIMEOUT_MAX_SEC, max(APPROVAL_TIMEOUT_FLOOR_SEC, budget))


async def _approval_with_progress(
    ctx: ServerRequestContext[Any], progress_token: str | int,
    request: Callable[[], tuple[int, dict[str, Any]]],
) -> tuple[int, dict[str, Any]]:
    async def report_progress() -> None:
        started = anyio.current_time()
        while True:
            await anyio.sleep(APPROVAL_PROGRESS_INTERVAL_SEC)
            await ctx.session.send_progress_notification(
                progress_token=progress_token,
                progress=anyio.current_time() - started,
                message="正在等待守护进程完成审批验证与合入",
                related_request_id=ctx.request_id,
            )

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(report_progress)
        try:
            return await anyio.to_thread.run_sync(request)
        finally:
            tasks.cancel_scope.cancel()


def _text_result(
    data: dict[str, Any],
    is_error: bool = False,
    *,
    structured: dict[str, Any] | None = None,
    compact: bool = False,
) -> types.CallToolResult:
    text = json.dumps(data, ensure_ascii=False, indent=None if compact else 2,
                      separators=(",", ":") if compact else None)
    kwargs: dict[str, Any] = {
        "content": [types.TextContent(type="text", text=text)],
        "isError": is_error,
    }
    if structured is not None:
        kwargs["structured_content"] = structured
    return types.CallToolResult(**kwargs)


def _resolve_app_html_path() -> Path:
    override = os.environ.get("AJIA_HARNESS_APP_HTML", "").strip()
    return Path(override) if override else DEFAULT_APP_HTML_PATH


def _load_app_html() -> str:
    path = _resolve_app_html_path()
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>Ajia Harness UI</title></head><body style=\"font-family:sans-serif;padding:16px;\">"
        "<h3>Ajia Harness MCP App 尚未构建</h3>"
        f"<p>未找到打包文件：<code>{path}</code>。请运行 <code>node mcp_app/build.mjs</code>。</p>"
        "</body></html>"
    )


CLI_ONLY_EXCLUDED_TOOLS = {"cancel_cli_task", "steer_cli_task"}


def build_tools(cli_only: bool = False) -> list[types.Tool]:
    wait_timeout_description = (
        f"Defaults to {INITIAL_WAIT_SEC} seconds for an initial wait with the default statuses, "
        f"after_seq=0 and no watch_id. Defaults to {LONG_WAIT_SEC} seconds when a legacy watch_id is supplied, "
        "continuation waits, or custom statuses."
    )
    tools = [
        types.Tool(
            name="get_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            description=(
                "Read task status, approval and recent state changes since after_seq. "
                "Use detail=full for all incremental events."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "after_seq": {"type": "integer", "default": 0},
                },
                "required": ["task_id"],
            },
        ),
        types.Tool(
            name="accept_cli_task_notice",
            annotations=types.ToolAnnotations(
                readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False,
            ),
            description=(
                "Acknowledge an Ajia Harness notice injected into this conversation. Pass the event_id and attempt_id "
                "from the notice. The trusted host hook supplies the receipt credentials. Read the current task "
                "state after acceptance."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "event_id": {"type": "string"},
                    "attempt_id": {"type": "string"},
                    "origin_conversation_id": {"type": "string", "description": "Reserved for the trusted host hook."},
                    "notice_receipt_ticket": {"type": "string", "description": "Reserved for the trusted host hook."},
                },
                "required": ["event_id", "attempt_id"],
            },
        ),
        types.Tool(
            name="wait_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            description=(
                "Block until a task enters waiting_for_approval / completed / failed / cancelled "
                "(or custom statuses), or times out. Use this instead of repeatedly polling "
                "get_cli_task with scheduled wakeups. "
                f"{wait_timeout_description} "
                "Continue with after_seq=last_event_seq after a timeout. "
                "Returns status, decision and recent state changes. Queries do not acknowledge notices."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "watch_id": {"type": "string", "description": "Legacy pane parameter. The call performs an ordinary read-only wait."},
                    "timeout_sec": {
                        "type": ["number", "null"], "minimum": 1, "maximum": 300,
                        "description": wait_timeout_description,
                    },
                    "after_seq": {"type": "integer", "default": 0},
                    "statuses": {"type": "array", "items": {"type": "string"},
                                 "default": list(WATCH_STATUSES)},
                },
                "required": ["task_id"],
            },
        ),
        types.Tool(
            name="list_cli_tasks",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            description="Read-only list of CLI tasks.",
            inputSchema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": ["string", "null"],
                        "enum": ["queued", "running", "waiting_for_approval", "completed", "failed", "cancelled", None],
                    },
                },
            },
        ),
        types.Tool(
            name="cancel_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=True,
                openWorldHint=False,
            ),
            description="Explicitly cancel a running/queued/waiting task by task_id.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "reason": {"type": "string", "default": "user_requested"},
                },
                "required": ["task_id"],
            },
        ),
        types.Tool(
            name="steer_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=False,
            ),
            description="Append a steering instruction verbatim to a specific task_id.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "instruction": {"type": "string"},
                },
                "required": ["task_id", "instruction"],
            },
        ),
        types.Tool(
            name="start_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
            description=(
                "提交由任务引擎管理的异步本地 CLI 编码任务。"
                "写入任务在隔离工作区执行，启用自动审查时由策略决定批准、返工或转人工审批。"
                "conversation_delivery_bound 表示可信宿主 Hook 已绑定此对话。未绑定时通过 wait_cli_task 跟进。"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Brief goal, acceptance checks and relevant repository paths. Use contract fields for paths and commands."},
                    "role": {"type": ["string", "null"], "description": "Optional preset role from agents.json"},
                    "label": {"type": ["string", "null"], "description": (
                        "workspace-write 任务最终单笔 squash 提交的单行主题。"
                        "直接填写主题，无需添加 cli-task(...) 前缀。空白时使用 cli-task(<task_id>)。"
                    )},
                    "repo_root": {"type": "string", "default": str(BASE_DIR)},
                    "agent": {"type": ["string", "null"], "enum": ["codex", "claude", None]},
                    "sandbox": {"type": ["string", "null"], "enum": ["read-only", "workspace-write", None]},
                    "model": {"type": ["string", "null"]},
                    "effort": {"type": ["string", "null"], "enum": ["low", "medium", "high", "xhigh", None]},
                    "timeout_sec": {"type": ["integer", "null"], "minimum": 5, "maximum": 1800},
                    "auto_review": {"type": ["boolean", "null"]},
                    "review_policy": {"type": ["object", "null"], "properties": {
                        "auto_merge": {"type": "boolean", "description": "With auto_review=true, false runs the reviewer and requires human merge approval (use for UI changes)."},
                    }},
                    "allowed_paths": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Plan/Build contract whitelist of allowed file or directory patterns",
                    },
                    "forbidden_paths": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Plan/Build contract blacklist of forbidden file or directory patterns",
                    },
                    "verify_commands": {
                        "type": ["array", "null"],
                        "items": {"anyOf": [
                            {"type": "string", "minLength": 1},
                            {"type": "array", "minItems": 1, "items": {"type": "string", "minLength": 1}},
                        ]},
                        "description": "Plan/Build contract verification commands to run on the host",
                    },
                    "depends_on": {"type": "array", "items": {"type": "string"}, "default": [],
                                   "description": "Direct upstream task IDs. Wait for all to complete before starting."},
                    "handoff_mode": {"type": "string", "enum": ["summary", "none"],
                                     "description": "Default summary shares bounded upstream results with the worker and its reviewer. Use none for order only."},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string", "minLength": 1},
                                            "description": "Acceptance checks for this task, also available as reference to its dependents."},
                    "origin_conversation_id": {"type": "string", "description": "Reserved for the trusted host hook."},
                    "origin_binding_ticket": {"type": "string", "description": "Reserved for the trusted host hook."},
                },
                "required": ["prompt"],
            },
        ),
        types.Tool(
            name="rework_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
            description=(
                "Send a waiting_for_approval cli_exec task back to its isolated worktree "
                "with feedback, preserving thread_id and existing changes. Omit approval_id to use the pending approval."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "feedback": {"type": "string", "minLength": 1, "description": "Specific rework feedback for the CLI worker"},
                    "approval_id": {"type": ["string", "null"]},
                },
                "required": ["task_id", "feedback"],
            },
        ),
        types.Tool(
            name="resume_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
            description=(
                "Resume a failed or cancelled cli_exec task in-place using its preserved worktree and thread_id "
                "(e.g. after a timeout), optionally supplying a continuation instruction and larger timeout_sec."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "instruction": {"type": ["string", "null"]},
                    "timeout_sec": {"type": ["integer", "null"], "minimum": 5, "maximum": 1800},
                },
                "required": ["task_id"],
            },
        ),
        types.Tool(
            name="inspect_cli_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            description=(
                "Read-only inspection of a cli_exec task's bound Git snapshot (full/per-file diff or file contents) "
                "over MCP without reading cross-workspace worktree files directly."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "mode": {"type": "string", "enum": ["diff", "file"], "default": "diff"},
                    "file_path": {"type": ["string", "null"], "description": "Relative path inside the task snapshot"},
                    "start_line": {"type": ["integer", "null"], "minimum": 1},
                    "end_line": {"type": ["integer", "null"], "minimum": 1},
                    "offset": {"type": "integer", "default": 0, "minimum": 0},
                    "max_chars": {"type": "integer", "default": 30000, "minimum": 100, "maximum": 100000},
                },
                "required": ["task_id"],
            },
        ),
        types.Tool(
            name="list_cli_roles",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            description="列出可用的 CLI 角色、禁用的 agent 和自动审查策略。使用 detail=full 查看完整配置。",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="open_harness_ui",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=False,
            ),
            title="Ajia Harness",
            description=(
                "Open or update the native Ajia Harness Control Tower & Approval Brief MCP App "
                "(supports side pane aux_pane and global full-page view). "
                "Opens a view immediately. Use wait_cli_task for read-only progress queries."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": ["string", "null"], "description": "Optional task_id to open directly in Brief view"},
                    "view": {"type": ["string", "null"], "enum": ["dashboard", "brief", None]},
                    "watch": {
                        "type": "boolean",
                        "description": "Legacy option to open a compact brief. Use wait_cli_task to follow progress.",
                    },
                    "notify_after_merge": {
                        "type": "boolean",
                        "description": "Legacy option accepted for compatibility. Notices are routed by the daemon.",
                    },
                },
            },
            meta=HARNESS_PANE_META,
        ),
        types.Tool(
            name="app_watch_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            description="App-only: read compact task status. Pane notification claims have been retired.",
            inputSchema={"type": "object", "properties": {
                "task_id": {"type": "string"}, "watch_id": {"type": "string"},
                "client_id": {"type": "string", "minLength": 1},
                "release": {"type": "boolean"},
            }, "required": ["task_id"]},
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_list_tasks",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            title="App List Tasks",
            description="App-only: list tasks, status counts, and daemon info for the MCP App UI.",
            inputSchema={
                "type": "object",
                "properties": {
                    "status": {
                        "type": ["string", "null"],
                        "enum": ["queued", "running", "waiting_for_approval", "completed", "failed", "cancelled", None],
                    },
                },
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_get_task_brief",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            title="App Get Task Brief",
            description="App-only: fetch compact decision brief for a task without raw large diff payload.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "approval_id": {"type": ["string", "null"]},
                },
                "required": ["task_id"],
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_get_task_diff",
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            title="App Get Task Diff",
            description="App-only: fetch parsed diff for a task or file, optionally from a recorded round snapshot.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "file_path": {"type": ["string", "null"]},
                    "offset": {"type": "integer", "default": 0, "minimum": 0},
                    "max_chars": {"type": "integer", "default": 50000, "minimum": 100, "maximum": 100000},
                    "round": {"type": "integer", "minimum": 1},
                },
                "required": ["task_id"],
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_resolve_approval",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=True,
            ),
            title="App Resolve Approval",
            description="App-only: human-triggered approve, reject, rework, or continue_review decision from the MCP App UI.",
            inputSchema={
                "type": "object",
                "properties": {
                    "protocol_version": {"type": "integer", "description": "Required from current MCP Apps. Use 2."},
                    "task_id": {"type": "string"},
                    "approval_id": {"type": "string"},
                    "decision": {"type": "string", "enum": ["approve", "approved", "reject", "rework", "continue_review"]},
                    "steer_note": {"type": ["string", "null"]},
                    "commit_subject": {"type": ["string", "null"], "description": "人工批准合入时可选的单行 Squash 提交主题"},
                    "confirm_skip_review": {"type": "boolean", "description": "人工二次确认跳过剩余验证与审查"},
                },
                "required": ["task_id", "approval_id", "decision"],
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_rollback_round",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=True,
            ),
            title="App Rollback Round",
            description="App-only: restore a CLI round checkpoint for rework or a new human approval.",
            inputSchema={
                "type": "object",
                "properties": {
                    "protocol_version": {"type": "integer", "description": "Required from current MCP Apps. Use 2."},
                    "task_id": {"type": "string"},
                    "target_round": {"type": "integer", "minimum": 1},
                    "mode": {"type": "string", "enum": ["rework", "prepare_approval"]},
                    "steer_note": {"type": ["string", "null"]},
                    "request_id": {"type": ["string", "null"], "minLength": 1,
                                   "description": "Stable ID for retries, 1–128 characters after trimming."},
                    "expected_event_seq": {"type": ["integer", "null"], "minimum": 0},
                },
                "required": ["task_id", "target_round", "mode"],
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_prune_tasks",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=True,
                openWorldHint=False,
            ),
            title="App Prune Tasks",
            description="App-only: prune terminal tasks and clean up their worktrees.",
            inputSchema={"type": "object", "properties": {}},
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_cancel_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=False,
            ),
            title="App Stop and Cancel Task",
            description="App-only: human-triggered cancellation that preserves the task's worktree.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "reason": {"type": ["string", "null"]},
                },
                "required": ["task_id"],
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_retry_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
            title="App Retry Task",
            description="App-only: retry a failed or cancelled CLI task in a fresh worktree.",
            inputSchema={
                "type": "object",
                "properties": {"task_id": {"type": "string"}},
                "required": ["task_id"],
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_resume_task",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
            title="App Resume Task",
            description="App-only: resume a failed or cancelled CLI task in its preserved worktree.",
            inputSchema={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string"},
                    "instruction": {"type": ["string", "null"]},
                },
                "required": ["task_id"],
            },
            meta=APP_ONLY_META,
        ),
        types.Tool(
            name="app_set_ui_preferences",
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
            title="App Set UI Preferences",
            description="App-only: persist console UI preferences such as display language.",
            inputSchema={
                "type": "object",
                "properties": {
                    "locale": {"type": "string", "enum": ["zh", "en"]},
                },
                "required": ["locale"],
            },
            meta=APP_ONLY_META,
        ),
    ]
    for tool in tools:
        if tool.name in MODEL_SUMMARY_TOOLS:
            tool.input_schema["properties"]["detail"] = {
                "type": "string", "enum": ["summary", "full"], "default": "summary",
                "description": "Defaults to a compact summary. Use full for the original unabridged response.",
            }
    if cli_only:
        return [t for t in tools if t.name not in CLI_ONLY_EXCLUDED_TOOLS]
    return tools


async def run_server(
    mode: str,
    daemon_url: str,
    log_dir: Path,
    cli_only: bool = False,
    auto_start_daemon: bool = False,
) -> int:
    global _AUTO_START_CONFIG, _DAEMON_CONFLICT_ERROR
    logger = HarnessWireLogger(mode=f"mode_{mode}", log_dir=log_dir)
    logger.log_lifecycle("server_starting", daemon_url=daemon_url if mode == "b" else None)

    prev_auto_start = _AUTO_START_CONFIG
    prev_conflict = _DAEMON_CONFLICT_ERROR
    _DAEMON_CONFLICT_ERROR = None
    if mode == "b" and auto_start_daemon:
        _AUTO_START_CONFIG = (daemon_url, log_dir)

    engine: TaskEngine | None = TaskEngine(mode="mode_a_inproc") if mode == "a" else None
    dispatcher: CliTaskDispatcher | None = CliTaskDispatcher(engine=engine) if engine is not None else None

    async def task_status(tid: str) -> tuple[int, dict[str, Any]]:
        if engine is None:
            return await anyio.to_thread.run_sync(
                _http_json, "GET", f"{daemon_url}/tasks/{quote(tid, safe='')}/status")
        state = engine.get_task_status(tid)
        return (200, state) if state else (404, {"error": "Task not found"})

    @asynccontextmanager
    async def lifespan(_srv: Server[Any]) -> AsyncIterator[dict[str, Any]]:
        if mode == "a" and engine is not None and dispatcher is not None:
            stop_tick = anyio.Event()

            async def ticker() -> None:
                while not stop_tick.is_set():
                    engine.tick()
                    dispatcher.poll_and_dispatch()
                    with anyio.move_on_after(0.5):
                        await stop_tick.wait()

            async with anyio.create_task_group() as tg:
                tg.start_soon(ticker)
                try:
                    yield {"mode": mode}
                finally:
                    stop_tick.set()
                    dispatcher.shutdown()
                    tg.cancel_scope.cancel()
        else:
            if auto_start_daemon:
                started, conflict = await anyio.to_thread.run_sync(_ensure_local_daemon, daemon_url, log_dir)
                logger.log_lifecycle(
                    "daemon_auto_start", ok=started, daemon_url=daemon_url, conflict=conflict
                )
            try:
                yield {"mode": mode}
            finally:
                pass

    async def on_list_tools(
        _ctx: ServerRequestContext[Any], _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=build_tools(cli_only=cli_only))

    async def on_call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        name = params.name
        if cli_only and name in CLI_ONLY_EXCLUDED_TOOLS:
            return _text_result({"error": f"Tool is unavailable in CLI-only mode: {name}"}, is_error=True)
        args = dict(params.arguments or {})
        detail = args.get("detail", "summary")
        if name in MODEL_SUMMARY_TOOLS and detail not in ("summary", "full"):
            return _text_result({"error": "detail must be summary or full"}, is_error=True)

        def model_result(body: dict, is_error: bool = False) -> types.CallToolResult:
            if is_error:
                return _text_result(body, is_error=True)
            try:
                validate_tool_payload(name, body)
                if name in {"get_cli_task", "wait_cli_task"}:
                    task = body["task"]
                    approval = task.get("approval") or {}
                    if approval_is_pending(task):
                        tid = task["task_id"]
                        if engine is None:
                            query = urlencode({"task_id": tid, "approval_id": approval["approval_id"]})
                            body["approval_url"] = f"{daemon_url}/approve?{query}"
                        elif name == "wait_cli_task":
                            body["approval_ui"] = {"tool": "open_harness_ui", "arguments": {"task_id": tid}}
                result = body if detail == "full" else summarize_tool_result(name, body)
                if name == "start_cli_task":
                    result = {**result, "conversation_delivery_bound": body.get("conversation_delivery_bound", False)}
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                return _text_result({"error": f"Invalid response for {name}: {exc}"}, is_error=True)
            return _text_result(result, compact=detail != "full")

        req_id = ctx.request_id
        if isinstance(ctx.meta, dict):
            progress_token = ctx.meta.get("progressToken", ctx.meta.get("progress_token"))
        else:
            progress_token = getattr(ctx.meta, "progress_token", None)
        logger.log_lifecycle(
            "tool_call_dispatch",
            tool=name,
            request_id=req_id,
            progress_token=progress_token,
            args=args,
        )

        if name == "accept_cli_task_notice":
            if engine is not None:
                return _text_result({"error": "Notice receipts require Mode B. Use wait_cli_task in Mode A."}, is_error=True)
            fields = ("event_id", "attempt_id", "origin_conversation_id", "notice_receipt_ticket")
            if any(not isinstance(args.get(key), str) or not args[key].strip() for key in fields):
                return _text_result({"error": "A notice and trusted Hook receipt credentials are required."}, is_error=True)
            payload = {key: args[key] for key in fields}
            payload["conversation_id"] = payload.pop("origin_conversation_id")
            code, body = await anyio.to_thread.run_sync(partial(
                _http_json, "POST", f"{daemon_url}/internal/outbox/accept-notice", payload, timeout=3.0,
                _allow_auto_start=False,
            ))
            return _text_result(body, is_error=code >= 400, structured=body)

        if name == "wait_cli_task":
            tid = str(args["task_id"])
            legacy_watch_id = args.get("watch_id")
            after_seq = int(args.get("after_seq", 0))
            statuses = args.get("statuses", WATCH_STATUSES)
            target_statuses = set(statuses)
            default_statuses = target_statuses == set(WATCH_STATUSES)
            initial_wait = legacy_watch_id is None and after_seq == 0 and default_statuses
            timeout_sec = args.get("timeout_sec")
            if timeout_sec is None:
                timeout_sec = INITIAL_WAIT_SEC if initial_wait else LONG_WAIT_SEC
            wait_sec = float(timeout_sec)
            if not 1 <= wait_sec <= 300:
                return _text_result({"error": "timeout_sec must be between 1 and 300"}, is_error=True)
            if engine is not None:
                ok, result = await anyio.to_thread.run_sync(partial(
                    engine.wait_for_task, tid, target_statuses=target_statuses,
                    after_seq=after_seq, timeout_sec=wait_sec,
                ))
                code, body = (200, result) if ok else (404, {"error": result})
            else:
                query = urlencode({
                    "after_seq": after_seq, "wait_sec": wait_sec, "statuses": ",".join(statuses), "include_worktree": 1,
                })
                code, body = await anyio.to_thread.run_sync(partial(
                    _http_json, "GET", f"{daemon_url}/tasks/{quote(tid, safe='')}?{query}",
                    timeout=max(15.0, wait_sec + 15.0),
                ))
            mode_tag = "a_inproc" if engine is not None else "b_adapter"
            return model_result({"mode": mode_tag, **body}, is_error=code >= 400)

        if name in {"open_harness_ui", *APP_ONLY_TOOLS}:
            mode_tag = "a_inproc" if engine is not None else "b_adapter"
            if name in {"app_resolve_approval", "app_rollback_round"} and (
                type(args.get("protocol_version")) is not int or args["protocol_version"] != PANE_PROTOCOL_VERSION
            ):
                payload = {"mode": mode_tag, "ok": False, "error": "请刷新 Ajia Harness 侧边栏后重试。"}
                return _text_result(payload, is_error=True, structured=payload)

            def daemon_error_payload(view: str, code: int, body: dict[str, Any]) -> dict[str, Any]:
                return {
                    **body,
                    "view": view,
                    "mode": mode_tag,
                    "daemon_unreachable": code == 503 and not bool(body.get("daemon_conflict")),
                    "daemon_url": daemon_url,
                }

            async def _fetch_dashboard(status_filter: str | None = None) -> tuple[int, dict[str, Any]]:
                if engine is not None:
                    all_tasks = engine.list_tasks(include_events=False)
                    filtered = [t for t in all_tasks if status_filter is None or t.get("status") == status_filter]
                    return 200, {
                        "view": "dashboard",
                        "mode": mode_tag,
                        "daemon": {"pid": os.getpid(), "base_url": None, "uptime_sec": 0.0},
                        "counts": _task_counts(all_tasks),
                        "tasks": [_compact_task(t, include_events=False) for t in filtered],
                        "ui_preferences": read_ui_preferences(),
                    }
                qs = f"?status={quote(status_filter, safe='')}" if status_filter else ""
                code_d, body_d = await anyio.to_thread.run_sync(_http_json, "GET", f"{daemon_url}/api/tasks{qs}")
                if code_d >= 400:
                    return code_d, daemon_error_payload("dashboard", code_d, body_d)
                return 200, {
                    "view": "dashboard",
                    "mode": mode_tag,
                    "daemon": body_d.get("daemon"),
                    "counts": body_d.get("counts") or _task_counts(body_d.get("tasks") or []),
                    "tasks": [_compact_task(t, include_events=False) for t in (body_d.get("tasks") or [])],
                    "ui_preferences": body_d.get("ui_preferences") if isinstance(body_d.get("ui_preferences"), dict) else {},
                }

            async def _fetch_brief(tid: str, aid: str | None = None) -> tuple[int, dict[str, Any]]:
                if engine is not None:
                    rec = engine.get_task(tid)
                    if not rec:
                        return 404, {"error": f"Task not found: {tid}"}
                    compact_t = _compact_task(rec)
                    apr = compact_t.get("approval")
                    # A list click can race a decision. Read the latest brief, as in Mode B.
                    # Writes still require the exact approval ID shown in this brief.
                    return 200, {
                        "view": "brief",
                        "mode": mode_tag,
                        "task": compact_t,
                        "approval": apr,
                        "has_diff": bool(apr and apr.get("has_diff")),
                        "ui_preferences": read_ui_preferences(),
                    }
                if aid:
                    q = urlencode({"task_id": tid, "approval_id": aid, "include_diff": "0"})
                    code_b, body_b = await anyio.to_thread.run_sync(_http_json, "GET", f"{daemon_url}/api/approve?{q}")
                    if code_b == 200 and isinstance(body_b.get("task"), dict):
                        compact_t = _compact_task(body_b["task"])
                        return 200, {
                            "view": "brief",
                            "mode": mode_tag,
                            "task": compact_t,
                            "approval": compact_t.get("approval"),
                            "has_diff": bool(body_b.get("has_diff") or (compact_t.get("approval") or {}).get("has_diff")),
                            "daemon_url": daemon_url,
                            "ui_preferences": body_b.get("ui_preferences") if isinstance(body_b.get("ui_preferences"), dict) else {},
                        }
                    if code_b != 400:
                        return code_b, daemon_error_payload("brief", code_b, body_b)
                code_t, body_t = await anyio.to_thread.run_sync(
                    _http_json, "GET", f"{daemon_url}/tasks/{quote(tid, safe='')}?include_worktree=1&include_ui_preferences=1"
                )
                if code_t >= 400:
                    return code_t, daemon_error_payload("brief", code_t, body_t)
                compact_t = _compact_task(body_t["task"])
                apr = compact_t.get("approval")
                return 200, {
                    "view": "brief",
                    "mode": mode_tag,
                    "task": compact_t,
                    "approval": apr,
                    "has_diff": bool(apr and apr.get("has_diff")),
                    "daemon_url": daemon_url,
                    "ui_preferences": body_t.get("ui_preferences") if isinstance(body_t.get("ui_preferences"), dict) else {},
                }

            if name == "open_harness_ui":
                tid_opt = args.get("task_id")
                req_view = args.get("view")
                legacy = "watch" in args or "notify_after_merge" in args
                if isinstance(tid_opt, str) and tid_opt.strip() and req_view != "dashboard":
                    if legacy:
                        # The host may discard large UI tool results. Send the compact
                        # result and let the pane load its brief separately.
                        code_u, state = await task_status(tid_opt.strip())
                        if code_u == 200:
                            payload_u = {"view": "brief", "task": state, "load_brief": True}
                        elif code_u >= 400:
                            payload_u = daemon_error_payload("brief", code_u, state)
                        else:
                            payload_u = state
                    else:
                        code_u, payload_u = await _fetch_brief(tid_opt.strip())
                    summary = (
                        f"Opened Ajia Harness Brief for task {tid_opt.strip()}."
                        if code_u < 400
                        else f"Ajia Harness UI error ({code_u}): {payload_u.get('error', 'unknown')}"
                    )
                else:
                    code_u, payload_u = await _fetch_dashboard()
                    counts = payload_u.get("counts") or {}
                    daemon_state = "conflict" if payload_u.get("daemon_conflict") else "unreachable"
                    summary = (
                        f"Opened Ajia Harness Control Tower ({counts.get('total', 0)} tasks, "
                        f"{counts.get('waiting_for_approval', 0)} waiting for approval)."
                        if code_u < 400
                        else f"Ajia Harness UI daemon {daemon_state} ({code_u}): {payload_u.get('error', 'unknown')}"
                    )
                if code_u < 400 and legacy:
                    summary += " Use wait_cli_task to follow task progress."
                return types.CallToolResult(
                    content=[types.TextContent(type="text", text=summary)],
                    structured_content=payload_u,
                    isError=False if code_u == 503 else code_u >= 400,
                )

            if name == "app_watch_task":
                tid = str(args["task_id"])
                code_w, status = await task_status(tid)
                body_w = {**status, "accepted": False}
                return _text_result(body_w, is_error=code_w >= 400, structured=body_w)

            if name == "app_list_tasks":
                code_l, payload_l = await _fetch_dashboard(args.get("status"))
                return _text_result(payload_l, is_error=code_l >= 400, structured=payload_l)

            if name == "app_get_task_brief":
                code_b, payload_b = await _fetch_brief(str(args["task_id"]), args.get("approval_id"))
                return _text_result(payload_b, is_error=code_b >= 400, structured=payload_b)

            if name == "app_get_task_diff":
                tid = str(args["task_id"])
                file_path = args.get("file_path")
                offset = int(args.get("offset", 0))
                max_chars = int(args.get("max_chars", 50000))
                round_num = args.get("round")
                if engine is not None:
                    rec = engine.get_task(tid)
                    if not rec:
                        err = {"mode": mode_tag, "error": f"Task not found: {tid}"}
                        return _text_result(err, is_error=True, structured=err)
                    ok_i, res_i = WorktreeManager.inspect_task_content(
                        rec, mode="diff", file_path=file_path, offset=offset, max_chars=max_chars, round_num=round_num,
                    )
                    if ok_i and isinstance(res_i, dict):
                        payload_d = {
                            "mode": mode_tag,
                            **res_i,
                            "parsed_diff": parse_unified_diff(
                                res_i.get("diff") or "",
                                [file_path] if file_path else res_i.get("changed_files"),
                            ),
                        }
                        return _text_result(payload_d, structured=payload_d)
                    apr = rec.get("approval") or {}
                    if round_num is None and apr.get("diff_preview") is not None:
                        payload_d = {
                            "mode": mode_tag,
                            "task_id": tid,
                            **read_approval_diff_preview(
                                apr["diff_preview"] or "", apr.get("changed_files") or [], file_path, offset, max_chars,
                            ),
                        }
                        return _text_result(payload_d, structured=payload_d)
                    err = {"mode": mode_tag, "error": res_i}
                    return _text_result(err, is_error=True, structured=err)
                q_params: dict[str, Any] = {
                    "mode": "diff",
                    "parsed": "1",
                    "offset": offset,
                    "max_chars": max_chars,
                }
                if file_path:
                    q_params["file_path"] = str(file_path)
                if round_num is not None:
                    q_params["round"] = round_num
                code_d, body_d = await anyio.to_thread.run_sync(
                    _http_json, "GET", f"{daemon_url}/tasks/{quote(tid, safe='')}/inspect?{urlencode(q_params)}"
                )
                payload_d = {"mode": mode_tag, **body_d}
                return _text_result(payload_d, is_error=code_d >= 400, structured=payload_d)

            if name == "app_resolve_approval":
                tid = str(args["task_id"])
                aid = str(args["approval_id"])
                decision = str(args["decision"])
                steer_note = args.get("steer_note")
                approve = decision in {"approve", "approved"}
                if not approve and decision not in {"reject", "rework", "continue_review"}:
                    err = {"mode": mode_tag, "ok": False, "error": f"Invalid decision: {decision}"}
                    return _text_result(err, is_error=True, structured=err)
                subject_args = {}
                if args.get("commit_subject") is not None:
                    try:
                        if not approve:
                            raise ValueError("只有批准合入时可以覆写 Squash 提交主题")
                        subject_args["commit_subject"] = validate_commit_subject(args["commit_subject"])
                    except ValueError as exc:
                        err = {"mode": mode_tag, "ok": False, "error": str(exc)}
                        return _text_result(err, is_error=True, structured=err)
                if "confirm_skip_review" in args:
                    confirmed = args["confirm_skip_review"]
                    if not approve or type(confirmed) is not bool:
                        err = {"mode": mode_tag, "ok": False, "error": "confirm_skip_review must be a boolean for approval"}
                        return _text_result(err, is_error=True, structured=err)
                    subject_args["confirm_skip_review"] = confirmed
                if engine is not None:
                    assert dispatcher is not None
                    ok_r, res_r = await anyio.to_thread.run_sync(partial(
                        dispatcher.resolve_approval,
                        task_id=tid,
                        approval_id=aid,
                        decision=decision,
                        source="mcp_app_ui",
                        trusted=True,
                        steer_note=steer_note,
                        **subject_args,
                    ))
                    if ok_r:
                        dispatcher.poll_and_dispatch()
                        payload_r = {"mode": mode_tag, "ok": True, "task": _compact_task(res_r)}
                        return _text_result(payload_r, structured=payload_r)
                    err = {"mode": mode_tag, "ok": False, "error": str(res_r)}
                    return _text_result(err, is_error=True, structured=err)
                request = partial(
                    _http_json,
                    "POST",
                    f"{daemon_url.rstrip('/')}/api/approve",
                    {
                        "task_id": tid,
                        "approval_id": aid,
                        "decision": decision,
                        "steer_note": steer_note,
                        "source": "mcp_app_ui",
                        "protocol_version": PANE_PROTOCOL_VERSION,
                        **subject_args,
                    },
                    headers=_approval_headers(),
                )
                if approve and type(progress_token) in (str, int):
                    code_r, body_r = await _approval_with_progress(ctx, progress_token, request)
                else:
                    code_r, body_r = await anyio.to_thread.run_sync(request)
                if code_r < 400 and isinstance(body_r.get("task"), dict):
                    body_r = {**body_r, "task": _compact_task(body_r["task"])}
                payload_r = {"mode": mode_tag, **body_r}
                return _text_result(payload_r, is_error=code_r >= 400, structured=payload_r)

            if name == "app_rollback_round":
                tid = args.get("task_id")
                target_round, rollback_mode = args.get("target_round"), args.get("mode")
                steer_note = args.get("steer_note")
                request_id, expected_seq = args.get("request_id"), args.get("expected_event_seq")
                if not isinstance(tid, str) or not tid.strip():
                    error = "task_id must be a non-empty string"
                else:
                    error = rollback_request_error(target_round, rollback_mode, steer_note, request_id, expected_seq)
                if error:
                    payload = {"mode": mode_tag, "ok": False, "error": error}
                    return _text_result(payload, is_error=True, structured=payload)

                source = "mcp_app_ui"
                if engine is not None:
                    assert dispatcher is not None
                    ok, result = await anyio.to_thread.run_sync(partial(
                        dispatcher.rollback_round, tid, target_round,
                        mode=rollback_mode, steer_note=steer_note, source=source, request_id=request_id,
                        expected_event_seq=expected_seq, dispatch_rework=True,
                    ))
                    code, body = (200, {"ok": True, "task": result}) if ok else (400, {"ok": False, "error": result})
                else:
                    code, body = await anyio.to_thread.run_sync(partial(
                        _http_json, "POST", f"{daemon_url}/api/tasks/{quote(tid, safe='')}/rollback",
                        {"target_round": target_round, "mode": rollback_mode, "steer_note": steer_note, "source": source,
                         "protocol_version": PANE_PROTOCOL_VERSION,
                         "request_id": request_id, "expected_event_seq": expected_seq},
                        timeout=120.0,
                        headers=_approval_headers(),
                    ))
                if code < 400 and isinstance(body.get("task"), dict):
                    body = {**body, "task": _compact_task(body["task"])}
                payload = {"mode": mode_tag, **body}
                return _text_result(payload, is_error=code >= 400, structured=payload)

            if name == "app_prune_tasks":
                if engine is not None:
                    assert dispatcher is not None
                    pruned = await anyio.to_thread.run_sync(prune_terminal_tasks, engine, dispatcher)
                    payload_p = {"mode": mode_tag, "ok": True, "pruned_count": len(pruned)}
                    return _text_result(payload_p, structured=payload_p)
                code_p, body_p = await anyio.to_thread.run_sync(partial(
                    _http_json, "POST", f"{daemon_url}/tasks/prune", {}, headers=_approval_headers(),
                ))
                pruned_list = body_p.get("pruned") if isinstance(body_p.get("pruned"), list) else []
                payload_p = {"mode": mode_tag, "ok": code_p < 400, "pruned_count": len(pruned_list), **body_p}
                return _text_result(payload_p, is_error=code_p >= 400, structured=payload_p)

            if name == "app_cancel_task":
                tid = args.get("task_id")
                try:
                    if not isinstance(tid, str) or not tid.strip():
                        raise ValueError("task_id must be a non-empty string")
                    reason = normalize_cancel_reason(args.get("reason"))
                except ValueError as exc:
                    payload = {"mode": mode_tag, "ok": False, "error": str(exc)}
                    return _text_result(payload, is_error=True, structured=payload)

                if engine is not None:
                    assert dispatcher is not None
                    try:
                        ok, result = await anyio.to_thread.run_sync(
                            partial(dispatcher.cancel_and_cleanup, tid, reason=reason),
                        )
                    except StateCommitError:
                        ok, result = False, "Task state could not be committed"
                    body = {"task": result} if ok else {"error": result}
                else:
                    code, body = await anyio.to_thread.run_sync(
                        _http_json, "POST", f"{daemon_url}/tasks/{quote(tid, safe='')}/cancel", {"reason": reason},
                    )
                    ok = code < 400
                if ok and isinstance(body.get("task"), dict):
                    body = {**body, "task": _compact_task(body["task"])}
                payload = {**body, "mode": mode_tag, "ok": ok}
                return _text_result(payload, is_error=not ok, structured=payload)

            if name == "app_retry_task":
                tid = str(args["task_id"])
                if engine is not None:
                    assert dispatcher is not None
                    ok_rt, res_rt = engine.retry_cli_task(tid)
                    if ok_rt:
                        dispatcher.poll_and_dispatch()
                        payload_rt = {"mode": mode_tag, "ok": True, "task": _compact_task(res_rt)}
                        return _text_result(payload_rt, structured=payload_rt)
                    err = {"mode": mode_tag, "ok": False, "error": str(res_rt)}
                    return _text_result(err, is_error=True, structured=err)
                code_rt, body_rt = await anyio.to_thread.run_sync(
                    _http_json, "POST", f"{daemon_url}/tasks/{quote(tid, safe='')}/retry", {}
                )
                if code_rt < 400 and isinstance(body_rt.get("task"), dict):
                    body_rt = {**body_rt, "task": _compact_task(body_rt["task"])}
                payload_rt = {"mode": mode_tag, "ok": code_rt < 400, **body_rt}
                return _text_result(payload_rt, is_error=code_rt >= 400, structured=payload_rt)

            if name == "app_resume_task":
                tid = str(args["task_id"])
                instruction = args.get("instruction")
                if engine is not None:
                    assert dispatcher is not None
                    ok_rs, res_rs = dispatcher.resume_cli_task(tid, instruction=instruction, source="mcp_app_ui")
                    if ok_rs:
                        dispatcher.poll_and_dispatch()
                        payload_rs = {"mode": mode_tag, "ok": True, "task": _compact_task(res_rs)}
                        return _text_result(payload_rs, structured=payload_rs)
                    err = {"mode": mode_tag, "ok": False, "error": str(res_rs)}
                    return _text_result(err, is_error=True, structured=err)
                code_rs, body_rs = await anyio.to_thread.run_sync(
                    _http_json,
                    "POST",
                    f"{daemon_url}/tasks/{quote(tid, safe='')}/resume",
                    {"instruction": instruction, "source": "mcp_app_ui"},
                )
                if code_rs < 400 and isinstance(body_rs.get("task"), dict):
                    body_rs = {**body_rs, "task": _compact_task(body_rs["task"])}
                payload_rs = {"mode": mode_tag, "ok": code_rs < 400, **body_rs}
                return _text_result(payload_rs, is_error=code_rs >= 400, structured=payload_rs)

            if name == "app_set_ui_preferences":
                if engine is not None:
                    try:
                        prefs = write_ui_preferences({"locale": args.get("locale")})
                    except (TypeError, ValueError) as exc:
                        err = {"mode": mode_tag, "ok": False, "error": str(exc)}
                        return _text_result(err, is_error=True, structured=err)
                    except OSError:
                        err = {"mode": mode_tag, "ok": False, "error": "UI preferences could not be saved"}
                        return _text_result(err, is_error=True, structured=err)
                    payload_up = {"mode": mode_tag, "ok": True, "ui_preferences": prefs}
                    return _text_result(payload_up, structured=payload_up)
                code_up, body_up = await anyio.to_thread.run_sync(
                    _http_json,
                    "POST",
                    f"{daemon_url}/api/ui-preferences",
                    {"locale": args.get("locale")},
                )
                ok_up = code_up < 400 and body_up.get("ok") is not False
                payload_up = {**body_up, "mode": mode_tag, "ok": ok_up}
                return _text_result(payload_up, is_error=not ok_up, structured=payload_up)

        if mode == "a":
            assert engine is not None and dispatcher is not None
            if name == "list_cli_roles":
                return model_result({"mode": "a_inproc", **cli_roles_payload(full=detail == "full")})
            if name == "start_cli_task":
                if args.get("origin_binding_ticket") is not None:
                    return _text_result({"error": "Origin binding requires a local Mode B daemon"}, is_error=True)
                ok, spec = resolve_cli_spec(
                    prompt=args["prompt"],
                    repo_root=str(args.get("repo_root") or BASE_DIR),
                    role=args.get("role"),
                    agent=args.get("agent"),
                    sandbox=args.get("sandbox"),
                    model=args.get("model"),
                    effort=args.get("effort"),
                    timeout_sec=args.get("timeout_sec"),
                    auto_review=args.get("auto_review"),
                    review_policy=args.get("review_policy"),
                    allowed_paths=args.get("allowed_paths"),
                    forbidden_paths=args.get("forbidden_paths"),
                    verify_commands=args.get("verify_commands"),
                    handoff_mode=args.get("handoff_mode"),
                    acceptance_criteria=args.get("acceptance_criteria"),
                )
                if not ok:
                    return _text_result({"mode": "a_inproc", "error": spec}, is_error=True)
                assert isinstance(spec, dict)
                label = args.get("label")
                if label is None:
                    label = spec.get("role") or f"{spec['agent']}-job"
                if spec["sandbox"] == "workspace-write":
                    try:
                        resolve_commit_subject(label)
                    except ValueError as exc:
                        return _text_result({"mode": "a_inproc", "error": str(exc)}, is_error=True)
                try:
                    rec = engine.start_cli_task(**spec, label=str(label), depends_on=args.get("depends_on"))
                except ValueError as exc:
                    return _text_result({"mode": "a_inproc", "error": str(exc)}, is_error=True)
                dispatcher.poll_and_dispatch()
                return model_result({"mode": "a_inproc", "task": rec})
            if name == "rework_cli_task":
                ok, res = dispatcher.resolve_approval(
                    task_id=str(args["task_id"]),
                    approval_id=args.get("approval_id"),
                    decision="rework",
                    source="mcp_mode_a",
                    trusted=False,
                    steer_note=args["feedback"],
                )
                if ok:
                    dispatcher.poll_and_dispatch()
                return model_result(
                    {"mode": "a_inproc", "ok": ok, "task": res} if ok else {"mode": "a_inproc", "ok": False, "error": res},
                    is_error=not ok,
                )
            if name == "resume_cli_task":
                ok, res = dispatcher.resume_cli_task(
                    task_id=str(args["task_id"]),
                    instruction=args.get("instruction"),
                    timeout_sec=args.get("timeout_sec"),
                    source="mcp_mode_a",
                )
                if ok:
                    dispatcher.poll_and_dispatch()
                return model_result({"mode": "a_inproc", "ok": ok, "task": res} if ok else {"mode": "a_inproc", "ok": False, "error": res}, is_error=not ok)
            if name == "get_cli_task":
                rec = engine.get_task(str(args["task_id"]), after_seq=int(args.get("after_seq", 0)))
                if not rec:
                    return _text_result({"error": f"Task not found: {args['task_id']}"}, is_error=True)
                return model_result({"mode": "a_inproc", "task": rec})
            if name == "inspect_cli_task":
                rec = engine.get_task(str(args["task_id"]))
                if not rec:
                    return _text_result({"error": f"Task not found: {args['task_id']}"}, is_error=True)
                ok, res = WorktreeManager.inspect_task_content(
                    rec,
                    mode=str(args.get("mode", "diff")),
                    file_path=args.get("file_path"),
                    start_line=args.get("start_line"),
                    end_line=args.get("end_line"),
                    offset=int(args.get("offset", 0)),
                    max_chars=int(args.get("max_chars", 30000)),
                )
                return _text_result(
                    {"mode": "a_inproc", **res} if ok and isinstance(res, dict) else {"mode": "a_inproc", "error": res},
                    is_error=not ok,
                )
            if name == "list_cli_tasks":
                tasks = engine.list_tasks(status=args.get("status"))
                return model_result({"mode": "a_inproc", "tasks": tasks})
            if name == "cancel_cli_task":
                ok, res = dispatcher.cancel_and_cleanup(
                    str(args["task_id"]), reason=str(args.get("reason", "user_requested"))
                )
                return _text_result({"mode": "a_inproc", "ok": ok, "result": res}, is_error=not ok)
            if name == "steer_cli_task":
                ok, res = engine.steer_task(str(args["task_id"]), instruction=str(args["instruction"]))
                return _text_result({"mode": "a_inproc", "ok": ok, "result": res}, is_error=not ok)
            return _text_result({"error": f"Unknown tool: {name}"}, is_error=True)

        # Mode B: forward to localhost daemon
        if name == "list_cli_roles":
            roles_url = f"{daemon_url}/roles" + ("?detail=full" if detail == "full" else "")
            code, body = await anyio.to_thread.run_sync(_http_json, "GET", roles_url)
            return model_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "start_cli_task":
            keys = (*CLI_START_ARGUMENTS, "origin_conversation_id", "origin_binding_ticket")
            payload = {key: args[key] for key in keys if args.get(key) is not None}
            if payload.get("origin_binding_ticket") is None:
                # Preserve the existing Mode B request defaults for legacy callers.
                defaults = dict.fromkeys(("role", "label", "agent", "sandbox", "model", "effort",
                                          "timeout_sec", "auto_review", "review_policy"))
                payload = {**defaults, "repo_root": args.get("repo_root", str(BASE_DIR)),
                           "depends_on": [], **payload}
            code, body = await anyio.to_thread.run_sync(
                _http_json,
                "POST",
                f"{daemon_url}/cli-tasks",
                payload,
            )
            return model_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "rework_cli_task":
            tid = str(args["task_id"])
            code, body = await anyio.to_thread.run_sync(
                _http_json,
                "POST",
                f"{daemon_url}/tasks/{quote(tid, safe='')}/rework",
                {
                    "approval_id": args.get("approval_id"),
                    "feedback": args["feedback"],
                    "source": "mcp_mode_b",
                    "trusted": False,
                },
            )
            return model_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "resume_cli_task":
            tid = str(args["task_id"])
            code, body = await anyio.to_thread.run_sync(
                _http_json,
                "POST",
                f"{daemon_url}/tasks/{quote(tid, safe='')}/resume",
                {
                    "instruction": args.get("instruction"),
                    "timeout_sec": args.get("timeout_sec"),
                    "source": "mcp_mode_b",
                },
            )
            return model_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "get_cli_task":
            tid = str(args["task_id"])
            after_seq = int(args.get("after_seq", 0))
            code, body = await anyio.to_thread.run_sync(
                _http_json, "GET", f"{daemon_url}/tasks/{quote(tid, safe='')}?after_seq={after_seq}"
            )
            return model_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "inspect_cli_task":
            tid = str(args["task_id"])
            q_params: dict[str, Any] = {
                "mode": str(args.get("mode", "diff")),
                "offset": int(args.get("offset", 0)),
                "max_chars": int(args.get("max_chars", 30000)),
            }
            for opt_key in ("file_path", "start_line", "end_line"):
                if args.get(opt_key) is not None:
                    q_params[opt_key] = args[opt_key]
            code, body = await anyio.to_thread.run_sync(
                _http_json, "GET", f"{daemon_url}/tasks/{quote(tid, safe='')}/inspect?{urlencode(q_params)}"
            )
            return _text_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "list_cli_tasks":
            status = args.get("status")
            qs = f"?status={status}" if status else ""
            code, body = await anyio.to_thread.run_sync(_http_json, "GET", f"{daemon_url}/tasks{qs}")
            return model_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "cancel_cli_task":
            tid = str(args["task_id"])
            code, body = await anyio.to_thread.run_sync(
                _http_json, "POST", f"{daemon_url}/tasks/{tid}/cancel", {"reason": args.get("reason", "user_requested")}
            )
            return _text_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        if name == "steer_cli_task":
            tid = str(args["task_id"])
            code, body = await anyio.to_thread.run_sync(
                _http_json, "POST", f"{daemon_url}/tasks/{tid}/steer", {"instruction": str(args["instruction"])}
            )
            return _text_result({"mode": "b_adapter", **body}, is_error=code >= 400)

        return _text_result({"error": f"Unknown tool: {name}"}, is_error=True)

    async def on_list_resources(
        _ctx: ServerRequestContext[Any], _params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=[
                types.Resource(
                    uri=APP_URI,
                    name="Ajia Harness UI",
                    description="Native Control Tower & Decision Brief MCP App for Ajia Harness.",
                    mime_type=APP_MIME,
                    meta={"ui": {"prefersBorder": False}},
                )
            ]
        )

    async def on_read_resource(
        _ctx: ServerRequestContext[Any], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        uri_str = str(params.uri)
        if uri_str != APP_URI:
            raise ValueError(f"Unknown resource URI: {uri_str}")
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=APP_URI,
                    mime_type=APP_MIME,
                    text=_load_app_html(),
                    meta={"ui": {"prefersBorder": False}},
                )
            ]
        )

    server = Server(
        name=f"ajia-harness-{mode}",
        version=APP_VERSION,
        lifespan=lifespan,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_read_resource=on_read_resource,
    )

    def handle_sig(signum: int, _frame: Any) -> None:
        logger.log_lifecycle("signal_received", signum=signum)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    try:
        async with stdio_server() as (raw_read, raw_write):
            async with logged_stdio_streams(raw_read, raw_write, logger) as (read_stream, write_stream):
                init_opts = server.create_initialization_options(
                    notification_options=NotificationOptions(tools_changed=False)
                )
                await server.run(read_stream, write_stream, init_opts)
    except SystemExit:
        logger.log_lifecycle("server_exit_signal")
        return 0
    except Exception as exc:
        logger.log_lifecycle("server_error", error=repr(exc))
        print(f"Server error: {exc}", file=sys.stderr)
        return 1
    finally:
        _AUTO_START_CONFIG = prev_auto_start
        _DAEMON_CONFLICT_ERROR = prev_conflict
        logger.log_lifecycle("server_stopped")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="ajia_harness MCP Server")
    parser.add_argument("--mode", choices=["a", "b"], default="a")
    parser.add_argument("--daemon-url", default=DEFAULT_DAEMON_URL)
    parser.add_argument("--log-dir", default=str(LOG_DIR))
    parser.add_argument("--cli-only", action="store_true", default=False)
    parser.add_argument(
        "--auto-start-daemon",
        action="store_true",
        default=os.environ.get("AJIA_HARNESS_AUTO_START_DAEMON", "").strip().lower() in {"1", "true", "yes"},
    )
    args = parser.parse_args()
    return anyio.run(
        run_server,
        args.mode,
        args.daemon_url,
        Path(args.log_dir),
        args.cli_only,
        args.auto_start_daemon,
    )


if __name__ == "__main__":
    raise SystemExit(main())
