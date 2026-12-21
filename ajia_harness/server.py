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
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Literal
from urllib.parse import quote, urlencode, urlparse

import anyio
import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.context import ServerRequestContext
from mcp.server.stdio import stdio_server

from . import __version__ as APP_VERSION
from .model_view import summarize_tool_result, validate_tool_payload
from .paths import BASE_DIR, compute_code_fingerprint, get_data_dir, get_log_dir, get_runtime_dir, resolve_codex_bin
from .cli_spec import cli_roles_payload, cli_task_options
from .preflight import preview_roles
from .cli_orchestrator import (
    CliTaskDispatcher, WorktreeManager, normalize_cancel_reason, prune_terminal_tasks,
    approval_options, rollback_request_error,
)
from .task_engine import CLI_START_ARGUMENTS, StateCommitError, TaskEngine
from .ui_payload import (
    PANE_PROTOCOL_VERSION, approval_is_pending, brief_payload, compact_task as _compact_task,
    dashboard_payload, parsed_task_diff,
)
from .ui_preferences import read_ui_preferences, write_ui_preferences
from .wire_logger import LifecycleLogger, logged_stdio_streams

LOG_DIR = get_log_dir()
_CODE_FINGERPRINT = compute_code_fingerprint()
WATCH_STATUSES = ("waiting_for_approval", "completed", "failed", "cancelled")
INITIAL_WAIT_SEC = 25
LONG_WAIT_SEC = 150
APPROVAL_TIMEOUT_FLOOR_SEC = 60
APPROVAL_TIMEOUT_FALLBACK_SEC = 600
APPROVAL_TIMEOUT_MAX_SEC = 3600
APPROVAL_PROGRESS_INTERVAL_SEC = 20


_DELIVERY_SECRET_FIELDS = {
    "origin_binding_ticket", "notice_receipt_ticket", "delivery_token", "claim_token", "x-harness-delivery-token",
}
PREFLIGHT_ARGUMENTS = (set(CLI_START_ARGUMENTS) - {"prompt", "max_runtime_sec"}) | {"check_auth"}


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
        params = payload.get("params")
        if (direction == "client->server" and payload.get("method") == "tools/call"
                and isinstance(params, dict) and params.get("name") == "list_cli_roles"):
            # Proposed commands and paths need not be persisted, even if validation rejects them.
            payload = {**payload, "params": {**params, "arguments": {}}}
        return super()._sanitize_payload(direction, _without_delivery_secrets(payload))

    def log_lifecycle(self, event: str, **details: Any) -> None:
        if event == "wire_read_exception":
            # Parser exceptions can include the unparsed request and its credentials.
            details = {"error": "Invalid JSON-RPC input"}
        elif event == "tool_call_dispatch" and details.get("tool") == "list_cli_roles":
            details.pop("args", None)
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
_CLI_EXECUTION_ROUTE = re.compile(r"/(?:roles/preflight|cli-tasks|tasks/[^/]+/(?:rework|resume|retry))\Z")
_APPROVAL_TOKEN_ROUTE = re.compile(r"/(?:api/approve|api/tasks/[^/]+/rollback|tasks/prune)\Z")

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


def _read_approval_token_file() -> str | None:
    token_path = get_runtime_dir() / "approval.token"
    try:
        token = token_path.read_text(encoding="utf-8").strip()
        return token or None
    except (OSError, UnicodeError):
        return None


def _read_local_approval_token() -> str | None:
    return os.environ.get("AJIA_HARNESS_APPROVAL_TOKEN", "").strip() or _read_approval_token_file()


def _approval_headers() -> dict[str, str]:
    token = _read_local_approval_token()
    return {"X-Approval-Token": token} if token else {}


def _is_connection_refused(err: BaseException) -> bool:
    if isinstance(err, ConnectionRefusedError):
        return True
    if isinstance(err, urllib.error.URLError) and isinstance(err.reason, ConnectionRefusedError):
        return True
    return False


def _is_local_daemon_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_local_daemon(req: urllib.request.Request, *, timeout: float):
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect()).open(req, timeout=timeout)


@dataclass(frozen=True)
class _DaemonHealth:
    status: Literal["healthy", "stale", "mismatch", "unreachable"]
    body: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    connection_refused: bool = False

    @property
    def version(self) -> str | None:
        version = self.body.get("version")
        return version if isinstance(version, str) else None

    @property
    def active_tasks(self) -> int | None:
        count = self.body.get("active_tasks")
        return count if type(count) is int and count >= 0 else None

    @property
    def idle_shutdown(self) -> bool:
        return self.body.get("idle_shutdown") is True


def _probe_daemon_state(
    daemon_url: str,
    timeout: float = 1.5,
    *,
    expected_data_dir: Path | None = None,
    expected_version: str | None = None,
    expected_fingerprint: str | None = None,
    direct: bool = False,
) -> _DaemonHealth:
    base_url = daemon_url.rstrip("/")
    req = urllib.request.Request(f"{base_url}/health", method="GET")
    open_url = _open_local_daemon if direct else urllib.request.urlopen
    try:
        with open_url(req, timeout=timeout) as resp:
            body = json.loads(resp.read()) if resp.status == 200 else None
        if not isinstance(body, dict) or body.get("ok") is not True:
            return _DaemonHealth("unreachable")
        version = body.get("version")
        if expected_data_dir is not None:
            want_dir = expected_data_dir.expanduser().resolve()
            actual_raw = body.get("data_dir")
            actual_dir = (Path(actual_raw).expanduser().resolve()
                          if isinstance(actual_raw, str) and actual_raw.strip() else None)
            if actual_dir != want_dir:
                return _DaemonHealth(
                    "mismatch", body,
                    error=f"Mode B daemon conflict at {base_url}: running daemon uses data_dir={actual_raw!r} "
                          f"(version={version!r}), expected data_dir={str(want_dir)!r} "
                          f"(version={expected_version!r}). Stop the existing daemon or set AJIA_HARNESS_PORT.",
                )
        if expected_version is not None and version != expected_version:
            return _DaemonHealth("stale", body)
        # Legacy health responses may omit the fingerprint entirely.
        if (expected_fingerprint is not None and body.get("code_fingerprint") != expected_fingerprint
                and ("code_fingerprint" in body or body.get("idle_shutdown") is True)):
            return _DaemonHealth("stale", body)
        return _DaemonHealth("healthy", body)
    except urllib.error.HTTPError as exc:
        exc.close()
        return _DaemonHealth("unreachable", error=str(exc))
    except (OSError, http.client.HTTPException, ValueError, RuntimeError) as exc:
        return _DaemonHealth(
            "unreachable", error=f"Mode B daemon unreachable at {req.full_url}: {getattr(exc, 'reason', exc)}",
            connection_refused=_is_connection_refused(exc),
        )


def _probe_daemon_health(
    daemon_url: str,
    timeout: float = 1.5,
    *,
    expected_data_dir: Path | None = None,
    expected_version: str | None = None,
) -> tuple[str, str | None]:
    """Return (status, conflict) for the requested daemon identity checks."""
    health = _probe_daemon_state(
        daemon_url, timeout, expected_data_dir=expected_data_dir, expected_version=expected_version,
    )
    if health.status == "stale":
        return (
            "mismatch",
            f"Mode B daemon version mismatch at {daemon_url.rstrip('/')}: running version={health.body.get('version')!r}, "
            f"expected {expected_version!r}. Restart the daemon to match this plugin version.",
        )
    return health.status, health.error if health.status == "mismatch" else None


def _stale_daemon_error(base_url: str, version: str | None) -> str:
    if version != APP_VERSION:
        return (f"Mode B daemon version mismatch at {base_url}: running version={version!r}, "
                f"expected {APP_VERSION!r}")
    return f"Mode B daemon code fingerprint mismatch at {base_url}"


def _defer_daemon_recycle(
    base_url: str, log_dir: Path, version: str | None, active_tasks: int | None,
) -> tuple[bool, str | None]:
    global _DAEMON_CONFLICT_ERROR
    if version == APP_VERSION:
        HarnessWireLogger("mode_b", log_dir).log_lifecycle(
            "daemon_stale_active_tasks", daemon_url=base_url, active_tasks=active_tasks,
        )
        _DAEMON_CONFLICT_ERROR = None
        return True, None
    reason = (f"{active_tasks} active task(s) running; wait for them to finish or restart the daemon"
              if active_tasks else "could not verify the daemon is idle; retry when idle or restart the daemon")
    _DAEMON_CONFLICT_ERROR = f"{_stale_daemon_error(base_url, version)}. Automatic restart deferred: {reason}."
    return False, _DAEMON_CONFLICT_ERROR


def _ensure_local_daemon(daemon_url: str, log_dir: Path) -> tuple[bool, str | None]:
    """Start a local Mode B daemon or recycle a stale instance once it is idle."""
    global _DAEMON_CONFLICT_ERROR
    if not _is_local_daemon_url(daemon_url):
        return False, None
    parsed = urlparse(daemon_url)
    host = parsed.hostname or ""
    port = parsed.port or 18923
    base_url = daemon_url.rstrip("/")
    probe = partial(
        _probe_daemon_state, base_url, expected_data_dir=get_data_dir(),
        expected_version=APP_VERSION, expected_fingerprint=_CODE_FINGERPRINT, direct=True,
    )
    with _DAEMON_START_LOCK:
        health = probe()
        if health.status == "healthy":
            _DAEMON_CONFLICT_ERROR = None
            return True, None
        if health.status == "mismatch":
            _DAEMON_CONFLICT_ERROR = health.error
            return False, health.error
        if health.status == "stale":
            stale_error = _stale_daemon_error(base_url, health.version)
            if not health.idle_shutdown:
                if health.version == APP_VERSION:
                    # Existing work can still be queried and approved on this daemon.
                    _DAEMON_CONFLICT_ERROR = None
                    return True, None
                _DAEMON_CONFLICT_ERROR = f"{stale_error}. Restart the daemon manually to match this plugin."
                return False, _DAEMON_CONFLICT_ERROR
            if health.active_tasks != 0:
                return _defer_daemon_recycle(base_url, log_dir, health.version, health.active_tasks)

            token = _read_approval_token_file()
            if not token:
                _DAEMON_CONFLICT_ERROR = f"{stale_error}. Cannot restart automatically without runtime/approval.token."
                return False, _DAEMON_CONFLICT_ERROR
            code, body = _http_json(
                "POST", f"{base_url}/shutdown", {"if_idle": True}, timeout=1.5,
                headers={"X-Approval-Token": token}, _allow_auto_start=False, _direct_local=True,
            )
            if code == 409:
                count = body.get("active_tasks")
                count = count if type(count) is int and count >= 0 else None
                return _defer_daemon_recycle(base_url, log_dir, health.version, count)
            if code != 200 or body.get("ok") is not True:
                _DAEMON_CONFLICT_ERROR = f"{stale_error}. Automatic shutdown failed (HTTP {code})."
                return False, _DAEMON_CONFLICT_ERROR

            deadline = time.monotonic() + 3.0
            while (remaining := deadline - time.monotonic()) > 0:
                health = probe(timeout=min(remaining, 0.25))
                if health.connection_refused:
                    break
                if health.status == "healthy":
                    _DAEMON_CONFLICT_ERROR = None
                    return True, None
                if health.status == "mismatch":
                    _DAEMON_CONFLICT_ERROR = health.error
                    return False, health.error
                time.sleep(min(0.1, remaining))
            else:
                _DAEMON_CONFLICT_ERROR = f"{stale_error}. Timed out waiting for the daemon to shut down."
                return False, _DAEMON_CONFLICT_ERROR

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
            health = probe()
            if health.status == "healthy":
                _DAEMON_CONFLICT_ERROR = None
                return True, None
            if health.status == "mismatch":
                _DAEMON_CONFLICT_ERROR = health.error
                return False, health.error
            if health.status == "stale":
                _DAEMON_CONFLICT_ERROR = _stale_daemon_error(base_url, health.version)
                return False, _DAEMON_CONFLICT_ERROR
    return False, None


def _http_json(method: str, url: str, payload: dict[str, Any] | None = None,
               timeout: float = 15.0, *, headers: dict[str, str] | None = None,
               _allow_auto_start: bool = True, _direct_local: bool = False) -> tuple[int, dict[str, Any]]:
    bound_submit = method == "POST" and payload is not None and payload.get("origin_binding_ticket") is not None
    receipt_submit = method == "POST" and payload is not None and "notice_receipt_ticket" in payload
    if (bound_submit or receipt_submit) and not _is_local_daemon_url(url):
        return 400, {"error": "Delivery credentials require a local Mode B daemon"}
    auto_start = _AUTO_START_CONFIG
    if auto_start is not None and (
        not url.startswith(auto_start[0].rstrip("/") + "/") or not _is_local_daemon_url(auto_start[0])
    ):
        auto_start = None
    if _allow_auto_start and auto_start is not None and _DAEMON_CONFLICT_ERROR is not None:
        ok, conflict = _ensure_local_daemon(*auto_start)
        if not ok and conflict:
            return 503, {"error": conflict, "daemon_conflict": True}
    post_path = urlparse(url).path if method == "POST" else ""
    approval_post = post_path == "/api/approve"
    if (approval_post and payload and payload.get("source") == "mcp_app_ui"
            and payload.get("decision") in ("approve", "approved")):
        timeout = _app_approval_timeout(url, payload)
    if method == "POST" and (route := _CLI_EXECUTION_ROUTE.search(url)):
        # A manually managed daemon must support the current sandbox rules before starting another run.
        base_url = url[:route.start()]
        probe = partial(
            _probe_daemon_state, base_url, timeout=min(timeout, 5.0), expected_version=APP_VERSION,
            expected_data_dir=get_data_dir() if auto_start is not None else None,
            expected_fingerprint=_CODE_FINGERPRINT if auto_start is not None else None,
        )
        health = probe()
        if _allow_auto_start and auto_start is not None and (health.status == "stale" or health.connection_refused):
            ok, conflict = _ensure_local_daemon(*auto_start)
            if not ok and conflict:
                return 503, {"error": conflict, "daemon_conflict": True}
            if ok:
                health = probe()
        if health.status == "unreachable":
            return 503, {"error": health.error or "Daemon health check failed before task submission"}
        if health.status == "mismatch":
            return 503, {"error": health.error, "daemon_conflict": True}
        if health.status == "stale":
            if health.version != APP_VERSION:
                error = (f"Daemon version mismatch: running {health.version!r}, expected {APP_VERSION!r}. "
                         "Restart the daemon before submitting tasks.")
            else:
                remedy = ("Wait for the daemon to become idle before submitting tasks." if health.idle_shutdown
                          else "Restart the daemon manually before submitting tasks.")
                error = f"{_stale_daemon_error(base_url, APP_VERSION)}. {remedy}"
            return 503, {"error": error, "daemon_conflict": True}
        if bound_submit and health.body.get("conversation_outbox") != 1:
            return 503, {"error": "Daemon does not support origin binding. Restart it before submitting a bound task."}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req_headers = {"Content-Type": "application/json"} if data is not None else {}
    if _APPROVAL_TOKEN_ROUTE.search(post_path):
        # A recycle may have replaced the token file during the checks above.
        req_headers.update(_approval_headers())
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    urlopen = urllib.request.urlopen
    if _direct_local or bound_submit or receipt_submit:
        # Use a direct local connection even with a configured proxy or redirect.
        urlopen = _open_local_daemon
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
        if _allow_auto_start and auto_start is not None and _is_connection_refused(err):
            ok, conflict = _ensure_local_daemon(*auto_start)
            if ok:
                return _http_json(
                    method, url, payload, timeout=timeout, headers=headers, _allow_auto_start=False,
                    _direct_local=_direct_local,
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
    structured: bool | dict[str, Any] = False,
    compact: bool = False,
) -> types.CallToolResult:
    text = json.dumps(data, ensure_ascii=False, indent=None if compact else 2,
                      separators=(",", ":") if compact else None)
    kwargs: dict[str, Any] = {
        "content": [types.TextContent(type="text", text=text)],
        "isError": is_error,
    }
    if structured is not False:
        kwargs["structured_content"] = data if structured is True else structured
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
        f"<p>未找到打包文件：<code>{path}</code>。请运行 <code>node mcp_app/build.mjs --app</code>。</p>"
        "</body></html>"
    )


CLI_ONLY_EXCLUDED_TOOLS = {"cancel_cli_task", "steer_cli_task"}


def build_tools(cli_only: bool = False) -> list[types.Tool]:
    wait_timeout_description = (
        f"Defaults to {INITIAL_WAIT_SEC} seconds for an initial wait with the default statuses, "
        f"after_seq=0 and no watch_id. Defaults to {LONG_WAIT_SEC} seconds when a legacy watch_id is supplied, "
        "continuation waits, or custom statuses."
    )

    def input_schema(properties: dict, required: tuple[str, ...] = (), *, summary: bool = False) -> dict:
        if summary:
            properties["detail"] = {
                "type": "string", "enum": ["summary", "full"], "default": "summary",
                "description": "Defaults to a compact summary. Use full for the original unabridged response.",
            }
        schema = {"type": "object", "properties": properties}
        if required:
            schema["required"] = list(required)
        return schema

    string = {"type": "string"}
    nullable_string = {"type": ["string", "null"]}
    nonempty = {"type": "string", "minLength": 1}
    hook_field = {**string, "description": "Reserved for the trusted host hook."}
    after_seq = {"type": "integer", "default": 0}
    timeout = {"type": ["integer", "null"], "minimum": 5, "maximum": 1800}
    status = {
        **nullable_string,
        "enum": ["queued", "running", "waiting_for_approval", "completed", "failed", "cancelled", None],
    }
    offset = {"type": "integer", "default": 0, "minimum": 0}
    char_limit = {"type": "integer", "minimum": 100, "maximum": 100000}
    protocol = {"type": "integer", "description": "Required from current MCP Apps. Use 2."}
    start_fields = {
        "prompt": {
            "type": "string",
            "description": "Brief goal, acceptance checks and relevant repository paths. Use contract fields for paths and commands.",
        },
        "role": {
            "type": ["string", "null"],
            "description": "Optional preset role from agents.json",
        },
        "label": {
            "type": ["string", "null"],
            "description": "workspace-write 任务最终单笔 squash 提交的单行主题。直接填写主题，无需添加 cli-task(...) 前缀。空白时使用 cli-task(<task_id>)。",
        },
        "repo_root": {"type": "string", "default": str(BASE_DIR)},
        "agent": {"type": ["string", "null"], "enum": ["codex", "claude", None]},
        "sandbox": {"type": ["string", "null"], "enum": ["read-only", "workspace-write", None]},
        "model": nullable_string,
        "effort": {"type": ["string", "null"], "enum": ["low", "medium", "high", "xhigh", None]},
        "timeout_sec": timeout,
        "auto_review": {"type": ["boolean", "null"]},
        "review_policy": {
            "type": ["object", "null"],
            "properties": {
                "auto_merge": {
                    "type": "boolean",
                    "description": "With auto_review=true, false runs the reviewer and requires human merge approval (use for UI changes).",
                },
            },
        },
        "allowed_paths": {
            "type": ["array", "null"],
            "items": string,
            "description": "Plan/Build contract whitelist of allowed file or directory patterns",
        },
        "forbidden_paths": {
            "type": ["array", "null"],
            "items": string,
            "description": "Plan/Build contract blacklist of forbidden file or directory patterns",
        },
        "verify_commands": {
            "type": ["array", "null"],
            "items": {"anyOf": [nonempty, {"type": "array", "minItems": 1, "items": nonempty}]},
            "description": "Plan/Build contract verification commands to run on the host",
        },
        "depends_on": {
            "type": "array",
            "items": string,
            "default": [],
            "description": "Direct upstream task IDs. Wait for all to complete before starting.",
        },
        "handoff_mode": {
            "type": "string",
            "enum": ["summary", "none"],
            "description": "Default summary shares bounded upstream results with the worker and its reviewer. Use none for order only.",
        },
        "acceptance_criteria": {
            "type": "array",
            "items": nonempty,
            "description": "Acceptance checks for this task, also available as reference to its dependents.",
        },
        "origin_conversation_id": hook_field,
        "origin_binding_ticket": hook_field,
    }
    preflight_fields = {
        key: {k: v for k, v in schema.items() if k != "default"}
        for key, schema in start_fields.items()
        if key in PREFLIGHT_ARGUMENTS
    }
    preflight_fields["check_auth"] = {
        "type": "boolean", "description": "Run only the selected CLIs' login status commands. Off by default.",
    }
    tools = [
        types.Tool(
            name="get_cli_task",
            description=(
                "Read task status, approval and recent state changes since after_seq. Use detail=full for all "
                "incremental events."
            ),
            inputSchema=input_schema({"task_id": string, "after_seq": after_seq}, ("task_id",), summary=True),
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="accept_cli_task_notice",
            description=(
                "Acknowledge an Ajia Harness notice injected into this conversation. Pass the event_id and "
                "attempt_id from the notice. The trusted host hook supplies the receipt credentials. Read the "
                "current task state after acceptance."
            ),
            inputSchema=input_schema(
                {
                    "event_id": string,
                    "attempt_id": string,
                    "origin_conversation_id": hook_field,
                    "notice_receipt_ticket": hook_field,
                },
                ("event_id", "attempt_id"),
            ),
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="wait_cli_task",
            description=(
                "Block until a task enters waiting_for_approval / completed / failed / cancelled "
                "(or custom statuses), or times out. Use this instead of repeatedly polling "
                "get_cli_task with scheduled wakeups. "
                f"{wait_timeout_description} "
                "Continue with after_seq=last_event_seq after a timeout. "
                "Returns status, decision and recent state changes. Queries do not acknowledge notices."
            ),
            inputSchema=input_schema(
                {
                    "task_id": string,
                    "watch_id": {
                        "type": "string",
                        "description": "Legacy pane parameter. The call performs an ordinary read-only wait.",
                    },
                    "timeout_sec": {
                        "type": ["number", "null"],
                        "minimum": 1,
                        "maximum": 300,
                        "description": wait_timeout_description,
                    },
                    "after_seq": after_seq,
                    "statuses": {"type": "array", "items": string, "default": list(WATCH_STATUSES)},
                },
                ("task_id",),
                summary=True,
            ),
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="list_cli_tasks",
            description="Read-only list of CLI tasks.",
            inputSchema=input_schema({"status": status}, summary=True),
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="cancel_cli_task",
            description="Explicitly cancel a running/queued/waiting task by task_id.",
            inputSchema=input_schema(
                {"task_id": string, "reason": {"type": "string", "default": "user_requested"}},
                ("task_id",),
            ),
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="steer_cli_task",
            description="Append a steering instruction verbatim to a specific task_id.",
            inputSchema=input_schema({"task_id": string, "instruction": string}, ("task_id", "instruction")),
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="start_cli_task",
            description=(
                "提交由任务引擎管理的异步本地 CLI 编码任务。"
                "派单前调用 list_cli_roles，传入相同的 repo_root、角色和执行选项检查可用性。"
                "写入任务在隔离工作区执行，启用自动审查时由策略决定批准、返工或转人工审批。"
                "conversation_delivery_bound 表示可信宿主 Hook 已绑定此对话。未绑定时通过 wait_cli_task 跟进。"
            ),
            inputSchema=input_schema(
                dict(start_fields),
                ("prompt",),
                summary=True,
            ),
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
        ),
        types.Tool(
            name="rework_cli_task",
            description=(
                "Send a waiting_for_approval cli_exec task back to its isolated worktree with feedback, preserving "
                "thread_id and existing changes. Omit approval_id to use the pending approval."
            ),
            inputSchema=input_schema(
                {
                    "task_id": string,
                    "feedback": {
                        "type": "string",
                        "minLength": 1,
                        "description": "Specific rework feedback for the CLI worker",
                    },
                    "approval_id": nullable_string,
                },
                ("task_id", "feedback"),
                summary=True,
            ),
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
        ),
        types.Tool(
            name="resume_cli_task",
            description=(
                "Resume a failed or cancelled cli_exec task in-place using its preserved worktree and thread_id "
                "(e.g. after a timeout), optionally supplying a continuation instruction and larger timeout_sec."
            ),
            inputSchema=input_schema(
                {"task_id": string, "instruction": nullable_string, "timeout_sec": timeout},
                ("task_id",),
                summary=True,
            ),
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
        ),
        types.Tool(
            name="inspect_cli_task",
            description=(
                "Read-only inspection of a cli_exec task's bound Git snapshot (full/per-file diff or file contents) "
                "over MCP without reading cross-workspace worktree files directly."
            ),
            inputSchema=input_schema(
                {
                    "task_id": string,
                    "mode": {"type": "string", "enum": ["diff", "file"], "default": "diff"},
                    "file_path": {
                        "type": ["string", "null"],
                        "description": "Relative path inside the task snapshot",
                    },
                    "start_line": {"type": ["integer", "null"], "minimum": 1},
                    "end_line": {"type": ["integer", "null"], "minimum": 1},
                    "offset": offset,
                    "max_chars": {**char_limit, "default": 30000},
                },
                ("task_id",),
            ),
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="list_cli_roles",
            description=(
                "列出可用角色。派单前传 repo_root 和 start_cli_task 的相同执行选项（无需 prompt），"
                "检查执行者、Git、审查者、上游任务和自动合并条件。preflight.can_dispatch=false 时先处理阻塞。"
                "check_auth=true 时按需检查 CLI 登录状态。不会派单、创建工作树或运行测试。"
            ),
            inputSchema=input_schema(preflight_fields, summary=True),
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="open_harness_ui",
            title="Ajia Harness",
            description=(
                "Open or update the native Ajia Harness Control Tower & Approval Brief MCP App (supports side pane "
                "aux_pane and global full-page view). Opens a view immediately. Use wait_cli_task for read-only "
                "progress queries."
            ),
            inputSchema=input_schema(
                {
                    "task_id": {
                        "type": ["string", "null"],
                        "description": "Optional task_id to open directly in Brief view",
                    },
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
            ),
            meta=HARNESS_PANE_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="app_watch_task",
            description="App-only: read compact task status. Pane notification claims have been retired.",
            inputSchema=input_schema(
                {
                    "task_id": string,
                    "watch_id": string,
                    "client_id": nonempty,
                    "release": {"type": "boolean"},
                },
                ("task_id",),
            ),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="app_list_tasks",
            title="App List Tasks",
            description="App-only: list tasks, status counts, and daemon info for the MCP App UI.",
            inputSchema=input_schema({"status": status}),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="app_get_task_brief",
            title="App Get Task Brief",
            description="App-only: fetch compact decision brief for a task without raw large diff payload.",
            inputSchema=input_schema({"task_id": string, "approval_id": nullable_string}, ("task_id",)),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="app_get_task_diff",
            title="App Get Task Diff",
            description="App-only: fetch parsed diff for a task or file, optionally from a recorded round snapshot.",
            inputSchema=input_schema(
                {
                    "task_id": string,
                    "file_path": nullable_string,
                    "offset": offset,
                    "max_chars": {**char_limit, "default": 50000},
                    "round": {"type": "integer", "minimum": 1},
                },
                ("task_id",),
            ),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="app_resolve_approval",
            title="App Resolve Approval",
            description=(
                "App-only: human-triggered approve, reject, rework, or continue_review decision from the MCP App "
                "UI."
            ),
            inputSchema=input_schema(
                {
                    "protocol_version": protocol,
                    "task_id": string,
                    "approval_id": string,
                    "decision": {
                        "type": "string",
                        "enum": ["approve", "approved", "reject", "rework", "continue_review"],
                    },
                    "steer_note": nullable_string,
                    "commit_subject": {"type": ["string", "null"], "description": "人工批准合入时可选的单行 Squash 提交主题"},
                    "confirm_skip_review": {"type": "boolean", "description": "人工二次确认跳过剩余验证与审查"},
                },
                ("task_id", "approval_id", "decision"),
            ),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=True,
            ),
        ),
        types.Tool(
            name="app_rollback_round",
            title="App Rollback Round",
            description="App-only: restore a CLI round checkpoint for rework or a new human approval.",
            inputSchema=input_schema(
                {
                    "protocol_version": protocol,
                    "task_id": string,
                    "target_round": {"type": "integer", "minimum": 1},
                    "mode": {"type": "string", "enum": ["rework", "prepare_approval"]},
                    "steer_note": nullable_string,
                    "request_id": {
                        "type": ["string", "null"],
                        "minLength": 1,
                        "description": "Stable ID for retries, 1–128 characters after trimming.",
                    },
                    "expected_event_seq": {"type": ["integer", "null"], "minimum": 0},
                },
                ("task_id", "target_round", "mode"),
            ),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=True,
            ),
        ),
        types.Tool(
            name="app_prune_tasks",
            title="App Prune Tasks",
            description="App-only: prune terminal tasks and clean up their worktrees.",
            inputSchema=input_schema({}),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="app_cancel_task",
            title="App Stop and Cancel Task",
            description="App-only: human-triggered cancellation that preserves the task's worktree.",
            inputSchema=input_schema({"task_id": string, "reason": nullable_string}, ("task_id",)),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=True,
                idempotentHint=False,
                openWorldHint=False,
            ),
        ),
        types.Tool(
            name="app_retry_task",
            title="App Retry Task",
            description="App-only: retry a failed or cancelled CLI task in a fresh worktree.",
            inputSchema=input_schema({"task_id": string}, ("task_id",)),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
        ),
        types.Tool(
            name="app_resume_task",
            title="App Resume Task",
            description="App-only: resume a failed or cancelled CLI task in its preserved worktree.",
            inputSchema=input_schema({"task_id": string, "instruction": nullable_string}, ("task_id",)),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=False,
                openWorldHint=True,
            ),
        ),
        types.Tool(
            name="app_set_ui_preferences",
            title="App Set UI Preferences",
            description="App-only: persist console UI preferences such as display language.",
            inputSchema=input_schema({"locale": {"type": "string", "enum": ["zh", "en"]}}, ("locale",)),
            meta=APP_ONLY_META,
            annotations=types.ToolAnnotations(
                readOnlyHint=False,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=False,
            ),
        ),
    ]
    if cli_only:
        return [t for t in tools if t.name not in CLI_ONLY_EXCLUDED_TOOLS]
    return tools


@dataclass(frozen=True)
class _ToolCall:
    """Per-request state shared by the in-process and daemon implementations."""

    name: str
    args: dict[str, Any]
    ctx: ServerRequestContext[Any]
    progress_token: Any
    engine: TaskEngine | None
    dispatcher: CliTaskDispatcher | None
    daemon_url: str

    @property
    def mode_tag(self) -> str:
        return "a_inproc" if self.engine is not None else "b_adapter"

    @property
    def detail(self) -> str:
        return self.args.get("detail", "summary")

    @property
    def task_path(self) -> str:
        return "/tasks/" + quote(str(self.args.get("task_id", "")), safe="")

    async def daemon_request(
        self, path: str, body: dict[str, Any] | None = None, **options: Any,
    ) -> tuple[int, dict[str, Any]]:
        method = "GET" if body is None else "POST"
        request = partial(_http_json, method, f"{self.daemon_url}{path}", body, **options)
        return await anyio.to_thread.run_sync(request)

    async def task_status(self, tid: str) -> tuple[int, dict[str, Any]]:
        if self.engine is None:
            return await self.daemon_request(f"/tasks/{quote(tid, safe='')}/status")
        state = self.engine.get_task_status(tid)
        return (200, state) if state else (404, {"error": "Task not found"})

    def model_result(self, body: dict, is_error: bool = False) -> types.CallToolResult:
        if is_error:
            return _text_result(body, is_error=True)
        try:
            validate_tool_payload(self.name, body)
            if self.name == "list_cli_roles" and PREFLIGHT_ARGUMENTS.intersection(self.args):
                report = body.get("preflight")
                if not isinstance(report, dict) or type(report.get("can_dispatch")) is not bool:
                    raise ValueError("Missing or invalid dispatch preflight")
            if self.name in {"get_cli_task", "wait_cli_task"}:
                task = body["task"]
                approval = task.get("approval") or {}
                if approval_is_pending(task):
                    tid = task["task_id"]
                    if self.engine is None:
                        query = urlencode({"task_id": tid, "approval_id": approval["approval_id"]})
                        body["approval_url"] = f"{self.daemon_url}/approve?{query}"
                    elif self.name == "wait_cli_task":
                        body["approval_ui"] = {"tool": "open_harness_ui", "arguments": {"task_id": tid}}
            result = body if self.detail == "full" else summarize_tool_result(self.name, body)
            if self.name == "start_cli_task":
                result = {**result, "conversation_delivery_bound": body.get("conversation_delivery_bound", False)}
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            return _text_result({"error": f"Invalid response for {self.name}: {exc}"}, is_error=True)
        return _text_result(result, compact=self.detail != "full")

    async def forward(self, path: str, body: dict[str, Any] | None = None) -> types.CallToolResult:
        code, data = await self.daemon_request(path, body)
        respond = self.model_result if self.name in MODEL_SUMMARY_TOOLS else _text_result
        return respond({"mode": self.mode_tag, **data}, is_error=code >= 400)

    def app_error(self, message: str) -> types.CallToolResult:
        payload = {"mode": self.mode_tag, "ok": False, "error": message}
        return _text_result(payload, is_error=True, structured=True)

    def task_response(self, code: int, body: dict[str, Any]) -> types.CallToolResult:
        payload = {"mode": self.mode_tag, **body}
        if code < 400 and isinstance(body.get("task"), dict):
            payload["task"] = _compact_task(body["task"])
        return _text_result(payload, is_error=code >= 400, structured=True)

    def daemon_error_payload(self, view: str, code: int, body: dict[str, Any]) -> dict[str, Any]:
        return {
            **body,
            "view": view,
            "mode": self.mode_tag,
            "daemon_unreachable": code == 503 and not bool(body.get("daemon_conflict")),
            "daemon_url": self.daemon_url,
        }

    async def _fetch_dashboard(self, status_filter: str | None = None) -> tuple[int, dict[str, Any]]:
        if self.engine is not None:
            daemon = {"pid": os.getpid(), "base_url": None, "uptime_sec": 0.0}
            return 200, dashboard_payload(
                self.engine.list_tasks(include_events=False), self.mode_tag, daemon, read_ui_preferences(), status=status_filter,
            )
        qs = f"?status={quote(status_filter, safe='')}" if status_filter else ""
        code, data = await self.daemon_request(f"/api/tasks{qs}")
        if code >= 400:
            return code, self.daemon_error_payload("dashboard", code, data)
        return 200, dashboard_payload(
            data.get("tasks") or [], self.mode_tag, data.get("daemon"), data.get("ui_preferences"),
            counts=data.get("counts"),
        )

    async def _fetch_brief(self, tid: str, aid: str | None = None) -> tuple[int, dict[str, Any]]:
        if self.engine is not None:
            task = self.engine.get_task(tid)
            if not task:
                return 404, {"error": f"Task not found: {tid}"}
            return 200, brief_payload(task, self.mode_tag, read_ui_preferences())

        # A click can race a decision. A stale approval ID falls back to the current task for reads only.
        if aid:
            q = urlencode({"task_id": tid, "approval_id": aid, "include_diff": "0"})
            code, data = await self.daemon_request(f"/api/approve?{q}")
        if not aid or code == 400:
            code, data = await self.daemon_request(
                f"/tasks/{quote(tid, safe='')}?include_worktree=1&include_ui_preferences=1"
            )
        if code >= 400:
            return code, self.daemon_error_payload("brief", code, data)
        if not isinstance(data.get("task"), dict):
            return 502, self.daemon_error_payload("brief", 502, {"error": "Invalid task response"})
        return 200, brief_payload(
            data["task"], self.mode_tag, data.get("ui_preferences"), self.daemon_url, has_diff=bool(data.get("has_diff")),
        )


async def get_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        rec = call.engine.get_task(str(args["task_id"]), after_seq=int(args.get("after_seq", 0)))
        if not rec:
            return _text_result({"error": f"Task not found: {args['task_id']}"}, is_error=True)
        return call.model_result({"mode": "a_inproc", "task": rec})
    return await call.forward(f"{call.task_path}?after_seq={int(args.get('after_seq', 0))}")


async def accept_cli_task_notice(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        return _text_result({"error": "Notice receipts require Mode B. Use wait_cli_task in Mode A."}, is_error=True)
    fields = ("event_id", "attempt_id", "origin_conversation_id", "notice_receipt_ticket")
    if any(not isinstance(args.get(key), str) or not args[key].strip() for key in fields):
        return _text_result({"error": "A notice and trusted Hook receipt credentials are required."}, is_error=True)
    payload = {key: args[key] for key in fields}
    payload["conversation_id"] = payload.pop("origin_conversation_id")
    code, body = await call.daemon_request(
        "/internal/outbox/accept-notice", payload, timeout=3.0, _allow_auto_start=False,
    )
    if code != 200:
        return _text_result(body, is_error=True, structured=True, compact=True)
    receipt = body["receipt"]
    intent = receipt["intent"]
    return _text_result({
        "receipt": receipt["event_id"], "event_kind": intent["event_kind"], "task_id": intent["task_id"],
    }, structured=body, compact=True)


async def wait_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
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
    if call.engine is not None:
        ok, result = await anyio.to_thread.run_sync(partial(
            call.engine.wait_for_task, tid, target_statuses=target_statuses,
            after_seq=after_seq, timeout_sec=wait_sec,
        ))
        code, body = (200, result) if ok else (404, {"error": result})
    else:
        query = urlencode({
            "after_seq": after_seq, "wait_sec": wait_sec, "statuses": ",".join(statuses), "include_worktree": 1,
        })
        code, body = await call.daemon_request(f"/tasks/{quote(tid, safe='')}?{query}", timeout=wait_sec + 15)
    return call.model_result({"mode": call.mode_tag, **body}, is_error=code >= 400)


async def list_cli_tasks(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        tasks = call.engine.list_tasks(status=args.get("status"))
        return call.model_result({"mode": "a_inproc", "tasks": tasks})
    status = args.get("status")
    return await call.forward("/tasks?" + urlencode({"status": status}) if status else "/tasks")


async def cancel_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        assert call.dispatcher is not None
        ok, res = call.dispatcher.cancel_and_cleanup(
            str(args["task_id"]), reason=str(args.get("reason", "user_requested"))
        )
        return _text_result({"mode": "a_inproc", "ok": ok, "result": res}, is_error=not ok)
    return await call.forward(call.task_path + "/cancel", {"reason": args.get("reason", "user_requested")})


async def steer_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        ok, res = call.engine.steer_task(str(args["task_id"]), instruction=str(args["instruction"]))
        return _text_result({"mode": "a_inproc", "ok": ok, "result": res}, is_error=not ok)
    return await call.forward(call.task_path + "/steer", {"instruction": str(args["instruction"])})


async def start_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        assert call.dispatcher is not None
        if args.get("origin_binding_ticket") is not None:
            return _text_result({"error": "Origin binding requires a local Mode B daemon"}, is_error=True)
        try:
            rec = call.engine.start_cli_task(**cli_task_options(args))
        except ValueError as exc:
            return _text_result({"mode": "a_inproc", "error": str(exc)}, is_error=True)
        call.dispatcher.poll_and_dispatch()
        return call.model_result({"mode": "a_inproc", "task": rec})
    keys = (*CLI_START_ARGUMENTS, "origin_conversation_id", "origin_binding_ticket")
    payload = {key: args[key] for key in keys if args.get(key) is not None}
    if payload.get("origin_binding_ticket") is None:
        # Preserve the existing Mode B request defaults for legacy callers.
        defaults = dict.fromkeys(("role", "label", "agent", "sandbox", "model", "effort",
                                  "timeout_sec", "auto_review", "review_policy"))
        payload = {**defaults, "repo_root": args.get("repo_root", str(BASE_DIR)),
                   "depends_on": [], **payload}
    return await call.forward("/cli-tasks", payload)


async def rework_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        assert call.dispatcher is not None
        tid = str(args["task_id"])
        ok, res = call.dispatcher.resolve_approval(
            task_id=tid, approval_id=args.get("approval_id"), decision="rework",
            source="mcp_mode_a", trusted=False, steer_note=args["feedback"],
        )
        if ok:
            call.dispatcher.poll_and_dispatch()
        return call.model_result({"mode": call.mode_tag, "ok": ok, "task" if ok else "error": res}, is_error=not ok)
    return await call.forward(call.task_path + "/rework", {
        "approval_id": args.get("approval_id"), "feedback": args["feedback"],
        "source": "mcp_mode_b", "trusted": False,
    })


async def resume_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        assert call.dispatcher is not None
        tid = str(args["task_id"])
        ok, res = call.dispatcher.resume_cli_task(
            task_id=tid, instruction=args.get("instruction"),
            timeout_sec=args.get("timeout_sec"), source="mcp_mode_a",
        )
        if ok:
            call.dispatcher.poll_and_dispatch()
        return call.model_result({"mode": call.mode_tag, "ok": ok, "task" if ok else "error": res}, is_error=not ok)
    return await call.forward(call.task_path + "/resume", {
        "instruction": args.get("instruction"), "timeout_sec": args.get("timeout_sec"), "source": "mcp_mode_b",
    })


async def inspect_cli_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        rec = call.engine.get_task(str(args["task_id"]))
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
    query = {
        "mode": str(args.get("mode", "diff")), "offset": int(args.get("offset", 0)),
        "max_chars": int(args.get("max_chars", 30000)),
    }
    query.update({k: args[k] for k in ("file_path", "start_line", "end_line") if args.get(k) is not None})
    return await call.forward(f"{call.task_path}/inspect?{urlencode(query)}")


async def list_cli_roles(call: _ToolCall) -> types.CallToolResult:
    options = {key: value for key, value in call.args.items() if key in PREFLIGHT_ARGUMENTS}
    if options:
        if call.detail == "full":
            options["detail"] = "full"
        if call.engine is None:
            return await call.forward("/roles/preflight", options)
        root = call.dispatcher.worktree_root if call.dispatcher else None
        payload = await anyio.to_thread.run_sync(preview_roles, options, call.engine, root)
        return call.model_result({"mode": "a_inproc", **payload})
    if call.engine is not None:
        return call.model_result({"mode": "a_inproc", **cli_roles_payload(full=call.detail == "full")})
    return await call.forward("/roles?detail=full" if call.detail == "full" else "/roles")


async def open_harness_ui(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid_opt = args.get("task_id")
    req_view = args.get("view")
    legacy = "watch" in args or "notify_after_merge" in args
    if isinstance(tid_opt, str) and tid_opt.strip() and req_view != "dashboard":
        if legacy:
            # The host may discard large UI tool results. Send the compact
            # result and let the pane load its brief separately.
            code_u, state = await call.task_status(tid_opt.strip())
            if code_u == 200:
                payload_u = {"view": "brief", "task": state, "load_brief": True}
            elif code_u >= 400:
                payload_u = call.daemon_error_payload("brief", code_u, state)
            else:
                payload_u = state
        else:
            code_u, payload_u = await call._fetch_brief(tid_opt.strip())
        summary = (
            f"Opened Ajia Harness Brief for task {tid_opt.strip()}."
            if code_u < 400
            else f"Ajia Harness UI error ({code_u}): {payload_u.get('error', 'unknown')}"
        )
    else:
        code_u, payload_u = await call._fetch_dashboard()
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


async def app_watch_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid = str(args["task_id"])
    code_w, status = await call.task_status(tid)
    body_w = {**status, "accepted": False}
    return _text_result(body_w, is_error=code_w >= 400, structured=True)


async def app_list_tasks(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    code_l, payload_l = await call._fetch_dashboard(args.get("status"))
    return _text_result(payload_l, is_error=code_l >= 400, structured=True)


async def app_get_task_brief(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    code_b, payload_b = await call._fetch_brief(str(args["task_id"]), args.get("approval_id"))
    return _text_result(payload_b, is_error=code_b >= 400, structured=True)


async def app_get_task_diff(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid = str(args["task_id"])
    file_path = args.get("file_path")
    offset = int(args.get("offset", 0))
    max_chars = int(args.get("max_chars", 50000))
    round_num = args.get("round")
    if call.engine is not None:
        rec = call.engine.get_task(tid)
        if not rec:
            err = {"mode": call.mode_tag, "error": f"Task not found: {tid}"}
            return _text_result(err, is_error=True, structured=True)
        ok, data = parsed_task_diff(rec, file_path, offset, max_chars, round_num)
    else:
        query = {"mode": "diff", "parsed": "1", "offset": offset, "max_chars": max_chars}
        if file_path:
            query["file_path"] = str(file_path)
        if round_num is not None:
            query["round"] = round_num
        code, data = await call.daemon_request(f"/tasks/{quote(tid, safe='')}/inspect?{urlencode(query)}")
        ok = code < 400
    return _text_result({"mode": call.mode_tag, **data}, is_error=not ok, structured=True)


async def app_resolve_approval(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid = str(args["task_id"])
    aid = str(args["approval_id"])
    decision = str(args["decision"])
    steer_note = args.get("steer_note")
    approve = decision in {"approve", "approved"}
    if not approve and decision not in {"reject", "rework", "continue_review"}:
        return call.app_error(f"Invalid decision: {decision}")
    try:
        subject_args = approval_options(args, approve=approve)
    except ValueError as exc:
        return call.app_error(str(exc))
    if call.engine is not None:
        assert call.dispatcher is not None
        ok_r, res_r = await anyio.to_thread.run_sync(partial(
            call.dispatcher.resolve_approval,
            task_id=tid,
            approval_id=aid,
            decision=decision,
            source="mcp_app_ui",
            trusted=True,
            steer_note=steer_note,
            **subject_args,
        ))
        if ok_r:
            call.dispatcher.poll_and_dispatch()
            return call.task_response(200, {"ok": True, "task": res_r})
        return call.app_error(str(res_r))
    request = partial(
        _http_json,
        "POST",
        f"{call.daemon_url.rstrip('/')}/api/approve",
        {
            "task_id": tid,
            "approval_id": aid,
            "decision": decision,
            "steer_note": steer_note,
            "source": "mcp_app_ui",
            "protocol_version": PANE_PROTOCOL_VERSION,
            **subject_args,
        },
    )
    if approve and type(call.progress_token) in (str, int):
        code_r, body_r = await _approval_with_progress(call.ctx, call.progress_token, request)
    else:
        code_r, body_r = await anyio.to_thread.run_sync(request)
    return call.task_response(code_r, body_r)


async def app_rollback_round(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid = args.get("task_id")
    target_round, rollback_mode = args.get("target_round"), args.get("mode")
    steer_note = args.get("steer_note")
    request_id, expected_seq = args.get("request_id"), args.get("expected_event_seq")
    if not isinstance(tid, str) or not tid.strip():
        error = "task_id must be a non-empty string"
    else:
        error = rollback_request_error(target_round, rollback_mode, steer_note, request_id, expected_seq)
    if error:
        return call.app_error(error)

    source = "mcp_app_ui"
    if call.engine is not None:
        assert call.dispatcher is not None
        ok, result = await anyio.to_thread.run_sync(partial(
            call.dispatcher.rollback_round, tid, target_round,
            mode=rollback_mode, steer_note=steer_note, source=source, request_id=request_id,
            expected_event_seq=expected_seq, dispatch_rework=True,
        ))
        code, body = (200, {"ok": True, "task": result}) if ok else (400, {"ok": False, "error": result})
    else:
        code, body = await call.daemon_request(
            f"/api/tasks/{quote(tid, safe='')}/rollback",
            {"target_round": target_round, "mode": rollback_mode, "steer_note": steer_note,
             "source": source, "protocol_version": PANE_PROTOCOL_VERSION,
             "request_id": request_id, "expected_event_seq": expected_seq},
            timeout=120.0,
        )
    return call.task_response(code, body)


async def app_prune_tasks(call: _ToolCall) -> types.CallToolResult:
    if call.engine is not None:
        assert call.dispatcher is not None
        pruned = await anyio.to_thread.run_sync(prune_terminal_tasks, call.engine, call.dispatcher)
        payload_p = {"mode": call.mode_tag, "ok": True, "pruned_count": len(pruned)}
        return _text_result(payload_p, structured=True)
    code_p, body_p = await call.daemon_request("/tasks/prune", {})
    pruned_list = body_p.get("pruned") if isinstance(body_p.get("pruned"), list) else []
    payload_p = {"mode": call.mode_tag, "ok": code_p < 400, "pruned_count": len(pruned_list), **body_p}
    return _text_result(payload_p, is_error=code_p >= 400, structured=True)


async def app_cancel_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid = args.get("task_id")
    try:
        if not isinstance(tid, str) or not tid.strip():
            raise ValueError("task_id must be a non-empty string")
        reason = normalize_cancel_reason(args.get("reason"))
    except ValueError as exc:
        return call.app_error(str(exc))

    if call.engine is not None:
        assert call.dispatcher is not None
        try:
            ok, result = await anyio.to_thread.run_sync(
                partial(call.dispatcher.cancel_and_cleanup, tid, reason=reason),
            )
        except StateCommitError:
            ok, result = False, "Task state could not be committed"
        body = {"task": result} if ok else {"error": result}
    else:
        code, body = await call.daemon_request(f"/tasks/{quote(tid, safe='')}/cancel", {"reason": reason})
        ok = code < 400
    return call.task_response(200 if ok else 400, {**body, "mode": call.mode_tag, "ok": ok})


async def app_retry_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid = str(args["task_id"])
    if call.engine is not None:
        assert call.dispatcher is not None
        ok, result = call.engine.retry_cli_task(tid)
        if not ok:
            return call.app_error(str(result))
        call.dispatcher.poll_and_dispatch()
        return call.task_response(200, {"ok": True, "task": result})
    code, body = await call.daemon_request(f"/tasks/{quote(tid, safe='')}/retry", {})
    return call.task_response(code, {"ok": code < 400, **body})


async def app_resume_task(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    tid = str(args["task_id"])
    options = {"instruction": args.get("instruction"), "source": "mcp_app_ui"}
    if call.engine is not None:
        assert call.dispatcher is not None
        ok, result = call.dispatcher.resume_cli_task(tid, **options)
        if not ok:
            return call.app_error(str(result))
        call.dispatcher.poll_and_dispatch()
        return call.task_response(200, {"ok": True, "task": result})
    code, body = await call.daemon_request(f"/tasks/{quote(tid, safe='')}/resume", options)
    return call.task_response(code, {"ok": code < 400, **body})


async def app_set_ui_preferences(call: _ToolCall) -> types.CallToolResult:
    args = call.args
    if call.engine is not None:
        try:
            prefs = write_ui_preferences({"locale": args.get("locale")})
        except (TypeError, ValueError) as exc:
            return call.app_error(str(exc))
        except OSError:
            return call.app_error("UI preferences could not be saved")
        payload_up = {"mode": call.mode_tag, "ok": True, "ui_preferences": prefs}
        return _text_result(payload_up, structured=True)
    code_up, body_up = await call.daemon_request("/api/ui-preferences", {"locale": args.get("locale")})
    ok_up = code_up < 400 and body_up.get("ok") is not False
    payload_up = {**body_up, "mode": call.mode_tag, "ok": ok_up}
    return _text_result(payload_up, is_error=not ok_up, structured=True)


TOOL_HANDLERS: dict[str, Callable[[_ToolCall], Awaitable[types.CallToolResult]]] = {
    "get_cli_task": get_cli_task,
    "accept_cli_task_notice": accept_cli_task_notice,
    "wait_cli_task": wait_cli_task,
    "list_cli_tasks": list_cli_tasks,
    "cancel_cli_task": cancel_cli_task,
    "steer_cli_task": steer_cli_task,
    "start_cli_task": start_cli_task,
    "rework_cli_task": rework_cli_task,
    "resume_cli_task": resume_cli_task,
    "inspect_cli_task": inspect_cli_task,
    "list_cli_roles": list_cli_roles,
    "open_harness_ui": open_harness_ui,
    "app_watch_task": app_watch_task,
    "app_list_tasks": app_list_tasks,
    "app_get_task_brief": app_get_task_brief,
    "app_get_task_diff": app_get_task_diff,
    "app_resolve_approval": app_resolve_approval,
    "app_rollback_round": app_rollback_round,
    "app_prune_tasks": app_prune_tasks,
    "app_cancel_task": app_cancel_task,
    "app_retry_task": app_retry_task,
    "app_resume_task": app_resume_task,
    "app_set_ui_preferences": app_set_ui_preferences,
}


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
            yield {"mode": mode}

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

        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            return _text_result({"error": f"Unknown tool: {name}"}, is_error=True)
        call = _ToolCall(
            name=name, args=args, ctx=ctx, progress_token=progress_token,
            engine=engine, dispatcher=dispatcher, daemon_url=daemon_url,
        )
        if name in {"app_resolve_approval", "app_rollback_round"} and (
            type(args.get("protocol_version")) is not int or args["protocol_version"] != PANE_PROTOCOL_VERSION
        ):
            return call.app_error("请刷新 Ajia Harness 侧边栏后重试。")
        return await handler(call)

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
                ),
            ]
        )

    async def on_read_resource(
        _ctx: ServerRequestContext[Any], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        uri_str = str(params.uri)
        if uri_str == APP_URI:
            html = _load_app_html()
        else:
            raise ValueError(f"Unknown resource URI: {uri_str}")
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=params.uri,
                    mime_type=APP_MIME,
                    text=html,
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
