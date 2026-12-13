"""Mode B: Standalone localhost-only background task daemon & minimal approval web UI."""

from __future__ import annotations

import argparse
import hashlib
import html
import hmac
import ipaddress
import json
import math
import os
import re
import secrets
import signal
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, suppress
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from . import __version__ as APP_VERSION
from .cli_spec import cli_roles_payload, resolve_commit_subject, validate_commit_subject
from .cli_orchestrator import (
    _COMBINED_MERGE_ATTEMPTS, _process_group_alive, _task_review_policy,
    CliTaskDispatcher, WorktreeManager, normalize_cancel_reason, prune_terminal_tasks, resolve_cli_spec,
    rollback_request_error,
)
from .task_engine import DeliveryConflict, ROLLBACK_VERSION_CONFLICT, StateCommitError, TaskEngine
from .diff_parser import parse_unified_diff, read_approval_diff_preview
from .paths import BASE_DIR, get_data_dir, get_log_dir, get_runtime_dir
from .platform_support import lock_exclusive, open_without_following
from .review_policy import configured_verify_commands, load_trusted_prechecks, precheck_path_matches
from .ui_payload import approval_is_pending, approval_timing, compact_task, task_counts
from .ui_preferences import PREFERENCES_FILENAME, read_ui_preferences, write_ui_preferences

WEB_DIR = BASE_DIR / "web"
RUNTIME_DIR = get_runtime_dir()
LOG_DIR = get_log_dir()
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18923
SESSION_TTL_SEC = 24 * 3600
TICKET_TTL_SEC = 60
NOTICE_TICKET_TTL_SEC = 300
DELIVERY_TOKEN_HEADER = "X-Harness-Delivery-Token"
OUTBOX_PREFIX = "/internal/outbox/"
_REVIEW_GATE_LABELS = {
    "prechecks": "增量静态预检",
    "host_verification": "宿主机验证",
    "ai_review": "AI Reviewer 审查",
}


_SENSITIVE_QS_RE = re.compile(
    r'((?:[?&]|^)(?:approval_token|origin_binding_ticket|notice_receipt_ticket|delivery_token|claim_token'
    r'|token|ticket|secret|key)=)[^&\s"\']+',
    re.IGNORECASE,
)


class DaemonTaskEngine(TaskEngine):
    @staticmethod
    def _pid_alive(pid: int | None) -> bool:
        # A restored leader can be gone while children still own the worktree.
        return TaskEngine._pid_alive(pid) or (type(pid) is int and pid > 1 and _process_group_alive(pid))


def redact_sensitive_text(text: str, *secrets_to_hide: str | None) -> str:
    redacted = _SENSITIVE_QS_RE.sub(r"\1[REDACTED]", text)
    for sec in secrets_to_hide:
        if isinstance(sec, str) and sec:
            redacted = redacted.replace(sec, "[REDACTED]")
    return redacted


def _required_delivery_text(body: dict[str, Any], key: str, limit: int = 512) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{key} must be a nonempty string of at most {limit} characters")
    return value


def _approval_timeout_budget(task: dict[str, Any]) -> int | None:
    if task.get("kind") != "cli_exec":
        return None
    spec = task.get("cli_spec") or {}
    try:
        repo_root = spec["repo_root"]
        policy = _task_review_policy(spec)
        host_budget = len(configured_verify_commands(policy, repo_root)) * max(
            0, int(policy.get("verify_timeout_sec") or 120),
        )
        changed_files = task["approval"].get("changed_files") or []
        precheck_budget = sum(
            rule["timeout_sec"] for rule in load_trusted_prechecks(repo_root)
            if any(precheck_path_matches(rule["match"], path) for path in changed_files)
        )
    except (KeyError, OSError, TypeError, ValueError, OverflowError):
        return None  # Let the approval POST report any configuration error.
    # Each CAS attempt may repeat all checks and needs time for Git, hooks and cleanup.
    return min(sys.maxsize, _COMBINED_MERGE_ATTEMPTS * (host_budget + precheck_budget + 60))


def _cli_task_options(body: dict[str, Any]) -> dict[str, Any]:
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt is required")
    for field in ("repo_root", "label"):
        if body.get(field) is not None and not isinstance(body[field], str):
            raise ValueError(f"{field} must be a string")
    ok, spec = resolve_cli_spec(
        prompt=prompt.strip(),
        repo_root=str(body.get("repo_root") or BASE_DIR),
        role=body.get("role"),
        agent=body.get("agent"),
        sandbox=body.get("sandbox"),
        model=body.get("model"),
        effort=body.get("effort"),
        timeout_sec=body.get("timeout_sec"),
        auto_review=body.get("auto_review"),
        review_policy=body.get("review_policy"),
        allowed_paths=body.get("allowed_paths"),
        forbidden_paths=body.get("forbidden_paths"),
        verify_commands=body.get("verify_commands"),
        handoff_mode=body.get("handoff_mode"),
        acceptance_criteria=body.get("acceptance_criteria"),
    )
    if not ok:
        raise ValueError(spec)
    assert isinstance(spec, dict)
    label = body.get("label")
    if label is None:
        label = spec.get("role") or f"{spec['agent']}-job"
    if spec["sandbox"] == "workspace-write":
        resolve_commit_subject(label)
    max_runtime = body.get("max_runtime_sec")
    if max_runtime is None:
        max_runtime = max(int(spec["timeout_sec"]) + 60, 900)
    elif isinstance(max_runtime, bool) or int(max_runtime) <= 0:
        raise ValueError("max_runtime_sec must be positive")
    return {**spec, "label": str(label), "max_runtime_sec": int(max_runtime), "depends_on": body.get("depends_on")}


class DaemonLogger:
    def __init__(self, log_dir: Path) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = log_dir / "daemon.log"
        self.events_path = log_dir / "daemon_events.jsonl"
        self._lock = threading.Lock()

    def log(self, msg: str, **details: Any) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
        line = f"[{ts}] pid={os.getpid()} {msg}"
        if details:
            line += " " + json.dumps(details, ensure_ascii=False, default=str)
        line = redact_sensitive_text(line)
        with self._lock:
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")

    def log_event(self, task_id: str, event: dict[str, Any]) -> None:
        entry = {"ts": time.time(), "task_id": task_id, **event}
        with self._lock:
            with self.events_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


class DaemonState:
    def __init__(
        self,
        engine: TaskEngine,
        dispatcher: CliTaskDispatcher,
        dlog: DaemonLogger,
        host: str,
        port: int,
        approval_token: str | None = None,
        data_dir: Path | None = None,
    ) -> None:
        self.engine = engine
        self.dispatcher = dispatcher
        self.dlog = dlog
        self.host = host
        self.port = port
        self.data_dir = (data_dir or get_data_dir()).expanduser().resolve()
        self.started_at = time.time()
        self.stop_event = threading.Event()
        self.server: ThreadingHTTPServer | None = None
        env_token = os.environ.get("AJIA_HARNESS_APPROVAL_TOKEN")
        self.approval_token = (
            approval_token.strip()
            if isinstance(approval_token, str) and approval_token.strip()
            else (env_token.strip() if isinstance(env_token, str) and env_token.strip() else secrets.token_urlsafe(24))
        )
        self._auth_lock = threading.Lock()
        self._ui_prefs_lock = threading.Lock()
        self._sessions: dict[str, float] = {}
        self._tickets: dict[str, float] = {}
        path = engine.state_file
        self.ui_preferences_path = (
            path.parent / PREFERENCES_FILENAME
            if isinstance(path, Path)
            else self.data_dir / "runtime" / PREFERENCES_FILENAME
        )
        self.origin_host_scope = hashlib.sha256(os.fsencode(path.resolve())).hexdigest() if isinstance(path, Path) else None
        self.delivery_tokens = {channel: secrets.token_urlsafe(32) for channel in ("hook", "sidecar")}
        self._notice_ticket_key = secrets.token_bytes(32)

    def get_ui_preferences(self) -> dict[str, str]:
        with self._ui_prefs_lock:
            return read_ui_preferences(self.ui_preferences_path)

    def set_ui_preferences(self, updates: Any) -> dict[str, str]:
        with self._ui_prefs_lock:
            return write_ui_preferences(updates, self.ui_preferences_path)

    def authorized_delivery(self, channel: str, candidate: str | None) -> bool:
        expected = self.delivery_tokens.get(channel)
        return bool(expected and candidate and candidate.isascii() and secrets.compare_digest(candidate, expected))

    def _notice_signature(self, conversation_id: str, event_id: str, attempt_id: str, expiry: int) -> str:
        message = json.dumps([self.origin_host_scope, conversation_id, event_id, attempt_id, expiry]).encode("ascii")
        return hmac.new(self._notice_ticket_key, message, hashlib.sha256).hexdigest()

    def issue_notice_ticket(self, conversation_id: str, event_id: str, attempt_id: str) -> str:
        expiry = int(time.monotonic()) + NOTICE_TICKET_TTL_SEC
        return f"{expiry}.{self._notice_signature(conversation_id, event_id, attempt_id, expiry)}"

    def valid_notice_ticket(self, ticket: str, conversation_id: str, event_id: str, attempt_id: str) -> bool:
        expiry, _, signature = ticket.partition(".")
        if not expiry.isascii() or not expiry.isdecimal() or not signature.isascii():
            return False
        expiry_num = int(expiry)
        return expiry_num > time.monotonic() and hmac.compare_digest(
            signature, self._notice_signature(conversation_id, event_id, attempt_id, expiry_num),
        )

    def is_valid_token(self, candidate: str | None) -> bool:
        if not isinstance(candidate, str) or not candidate.strip():
            return False
        return secrets.compare_digest(candidate.strip().encode(), self.approval_token.encode())

    def create_session(self) -> str:
        now = time.time()
        sid = secrets.token_urlsafe(24)
        with self._auth_lock:
            self._sessions = {k: exp for k, exp in self._sessions.items() if exp > now}
            self._sessions[sid] = now + SESSION_TTL_SEC
        return sid

    def is_valid_session(self, session_id: str | None) -> bool:
        if not isinstance(session_id, str) or not session_id.strip():
            return False
        now = time.time()
        with self._auth_lock:
            exp = self._sessions.get(session_id.strip())
            if exp is None or exp <= now:
                self._sessions.pop(session_id.strip(), None)
                return False
            return True

    def create_ticket(self) -> str:
        now = time.time()
        ticket = secrets.token_urlsafe(18)
        with self._auth_lock:
            self._tickets = {k: exp for k, exp in self._tickets.items() if exp > now}
            self._tickets[ticket] = now + TICKET_TTL_SEC
        return ticket

    def redeem_ticket(self, ticket: str | None) -> str | None:
        if not isinstance(ticket, str) or not ticket.strip():
            return None
        now = time.time()
        with self._auth_lock:
            exp = self._tickets.pop(ticket.strip(), None)
            if exp is None or exp <= now:
                return None
        return self.create_session()

    @property
    def base_url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    def prune_terminal_tasks(self) -> list[dict[str, Any]]:
        pruned = prune_terminal_tasks(self.engine, self.dispatcher)
        self.dlog.log("tasks_pruned", task_ids=[task["task_id"] for task in pruned])
        return pruned


def make_handler(state: DaemonState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Suppress default stderr HTTP noise; write redacted request to daemon.log instead.
            raw_req = format % args
            safe_req = redact_sensitive_text(raw_req, state.approval_token, *state.delivery_tokens.values())
            state.dlog.log("http", client=self.client_address[0], req=safe_req)

        def _send_json(self, code: int, payload: Any, *, no_store: bool = False) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if no_store:
                self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, code: int, body_html: str) -> None:
            body = body_html.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        @staticmethod
        def _approval_url(task_id: str, approval_id: str = "") -> str:
            if not task_id:
                return "/"
            params = {"task_id": task_id}
            if approval_id:
                params["approval_id"] = approval_id
                return "/approve?" + urlencode(params)
            return "/?" + urlencode(params)

        def _approval_login(self, task_id: str, approval_id: str, *, invalid: bool = False) -> None:
            english = state.get_ui_preferences().get("locale") == "en"
            title = "Local approval sign-in" if english else "登录本机审批"
            label = "Approval token" if english else "审批令牌"
            submit = "Sign in" if english else "登录"
            back = "Back to dashboard" if english else "返回控制塔"
            hint = (
                "Paste the token from <code>runtime/approval.token</code> or open a signed link from"
                if english else "粘贴 <code>runtime/approval.token</code> 中的令牌，或运行以下命令获取登录链接。"
            )
            error = ""
            if invalid:
                reason = "Invalid approval token. Try again." if english else "审批令牌无效，请重新输入。"
                error = f'<p role="alert" id="login-error">{reason}</p>'
            fields = self._approval_form_fields(task_id, approval_id)
            page = f"""<!doctype html>
<html lang="{'en' if english else 'zh-CN'}"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} · Ajia Harness</title>
<style>
*{{box-sizing:border-box}} :root{{color-scheme:light dark;--border:light-dark(#dce0e9,#353d50)}}
body{{margin:0;display:grid;min-height:100dvh;place-items:center;padding:16px;font:15px/1.6 system-ui,sans-serif;
color:light-dark(#192238,#f0f3fa);background:light-dark(#f5f7fb,#10131b)}}
main{{padding:clamp(20px,5vw,36px);background:light-dark(white,#191e29);border:1px solid var(--border);
border-radius:16px;box-shadow:0 8px 32px #1c29440d;width:min(444px,100%);overflow-wrap:anywhere}}
h1{{font-size:24px;margin:16px 0 4px;letter-spacing:-.5px}}p{{color:light-dark(#485570,#bbc5d8);margin:0 0 10px}}
strong,a{{color:light-dark(#394dbd,#acbaff)}}a{{display:block;text-align:center;font-size:14px;text-underline-offset:4px}}
code{{font-size:13px}}main>code{{display:block;padding:10px 12px;border-radius:8px;background:light-dark(#eef1f7,#222836)}}
form{{margin:24px 0 14px}}label{{font-weight:600}}input,button{{display:block;width:100%;border-radius:8px;
border:1px solid var(--border);font:inherit;padding:9px 12px}}input{{margin:6px 0 14px;background:transparent}}
button{{background:#4456d6;color:white;cursor:pointer;border:0;font-weight:600}}button:hover{{background:#394bc3}}
:focus-visible{{outline:2px solid light-dark(#394dbd,#acbaff);outline-offset:2px}}
[role=alert]{{color:light-dark(#a92b3a,#ffabb2);font-size:14px}}
</style></head><body><main><strong>Ajia Harness</strong><h1>{title}</h1>
<p>{hint}</p><code>python3 ctl.py dashboard-url</code>
<form method="POST" action="/approval-login">{fields}
<label for="approval_token">{label}</label>
<input id="approval_token" name="approval_token" type="password" required autocomplete="off"
       {'aria-invalid="true" aria-describedby="login-error"' if invalid else ''}>
{error}<button type="submit">{submit}</button></form><a href="/">{back}</a></main></body></html>"""
            self._send_html(HTTPStatus.FORBIDDEN if invalid else HTTPStatus.OK, page)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw) if raw else {}
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
            return body

        def _handle_outbox(self, action: str) -> None:
            engine = state.engine
            scope = state.origin_host_scope
            token = self.headers.get(DELIVERY_TOKEN_HEADER)
            hook_only = {"binding-ticket", "notice-ticket", "accept-notice"}
            channels = ("hook",) if action in hook_only else ("hook", "sidecar")
            channel = next((name for name in channels if state.authorized_delivery(name, token)), None)
            mcp_receipt = action == "accept-notice" and token is None
            if (not scope or not ipaddress.ip_address(self.client_address[0]).is_loopback
                    or (channel is None and not mcp_receipt)):
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Local delivery credentials required"}, no_store=True)
                return
            try:
                body = self._read_json()
                if mcp_receipt and not isinstance(body.get("notice_receipt_ticket"), str):
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": "Trusted Hook receipt ticket required"}, no_store=True)
                    return
                if body.get("origin_host_scope", scope) != scope:
                    raise ValueError("origin_host_scope does not match this daemon")
                conversation_id = None
                if action != "claim" or channel == "hook" or "conversation_id" in body:
                    conversation_id = _required_delivery_text(body, "conversation_id")
                if action == "binding-ticket":
                    arguments = body.get("arguments")
                    if not isinstance(arguments, dict):
                        raise ValueError("arguments must be a JSON object")
                    ticket = engine.issue_binding_ticket(
                        scope, conversation_id, _required_delivery_text(body, "tool_name"), arguments,
                    )
                    result = {"origin_binding_ticket": ticket, "origin_host_scope": scope}
                elif action == "claim":
                    invocation_num = body.get("invocation_num")
                    if invocation_num is not None and (
                        channel != "hook" or type(invocation_num) is not int or invocation_num < 0
                    ):
                        raise ValueError("invocation_num must be a non-negative integer for Hook claims")
                    result = {"event": engine.claim_outbox(scope, conversation_id, channel, invocation_num=invocation_num)}
                elif action in {"notice-ticket", "accept-notice"}:
                    event_id = _required_delivery_text(body, "event_id")
                    attempt_id = _required_delivery_text(body, "attempt_id")
                    if action == "notice-ticket":
                        engine.validate_notice_attempt(scope, conversation_id, event_id, attempt_id)
                        result = {"notice_receipt_ticket": state.issue_notice_ticket(conversation_id, event_id, attempt_id)}
                    else:
                        if mcp_receipt and not state.valid_notice_ticket(
                            _required_delivery_text(body, "notice_receipt_ticket"), conversation_id, event_id, attempt_id,
                        ):
                            self._send_json(
                                HTTPStatus.FORBIDDEN, {"error": "Invalid or expired Hook receipt ticket"}, no_store=True,
                            )
                            return
                        result = {"receipt": engine.accept_cli_task_notice(scope, conversation_id, event_id, attempt_id)}
                else:
                    event_id = _required_delivery_text(body, "event_id")
                    claim_token = _required_delivery_text(body, "claim_token")
                    if action == "ack":
                        engine.ack_outbox(scope, conversation_id, event_id, channel, claim_token)
                        result = {"ok": True}
                    else:
                        error = _required_delivery_text(body, "error", limit=256)
                        retry_at = engine.nack_outbox(scope, conversation_id, event_id, channel, claim_token, error)
                        result = {"ok": True, "next_attempt_at": retry_at}
            except KeyError:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Outbox event not found for this conversation"}, no_store=True)
            except DeliveryConflict as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)}, no_store=True)
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, no_store=True)
            except (OSError, StateCommitError) as exc:
                state.dlog.log("outbox_persistence_failed", operation=action, errno=getattr(exc.__cause__ or exc, "errno", None))
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Outbox state could not be committed"}, no_store=True)
            else:
                self._send_json(HTTPStatus.OK, result, no_store=True)

        def _redirect(self, location: str = "/", *, session_id: str | None = None) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            if session_id:
                self.send_header(
                    "Set-Cookie",
                    f"approval_session={session_id}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL_SEC}",
                )
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _header_token(self) -> str | None:
            direct = self.headers.get("X-Approval-Token")
            if direct and direct.strip():
                return direct.strip()
            auth = self.headers.get("Authorization") or ""
            if auth.lower().startswith("bearer "):
                return auth[7:].strip()
            return None

        def _session_cookie(self) -> str | None:
            raw_cookie = self.headers.get("Cookie")
            if not raw_cookie:
                return None
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
            except Exception:
                return None
            morsel = jar.get("approval_session")
            return morsel.value if morsel else None

        def _is_authorized_approval(self, body_token: Any = None) -> bool:
            if state.is_valid_token(self._header_token()):
                return True
            if isinstance(body_token, str) and state.is_valid_token(body_token):
                return True
            if state.is_valid_session(self._session_cookie()):
                return True
            return False

        def _read_form(self, *, keep_blank_values: bool = False) -> dict[str, str]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
            parsed = parse_qs(raw, keep_blank_values=keep_blank_values)
            return {k: v[0] for k, v in parsed.items() if v}

        @staticmethod
        def _approval_form_fields(task_id: str, approval_id: str) -> str:
            return (
                f'<input type="hidden" name="task_id" value="{html.escape(task_id)}">'
                f'<input type="hidden" name="approval_id" value="{html.escape(approval_id)}">'
            )

        def _merge_rework_form(self, task_id: str, approval_id: str, error: str) -> str:
            feedback = html.escape("请修复合入失败的原因。\n" + error)
            return (
                '<form method="POST" action="/approve-form">'
                + self._approval_form_fields(task_id, approval_id)
                + f'<input type="hidden" name="steer_note" value="{feedback}">'
                + '<button class="btn" type="submit" name="decision" value="rework">带失败原因打回返工</button></form>'
            )

        def _approval_payload(self, rec: dict[str, Any], *, include_diff: bool = True) -> dict[str, Any]:
            apr = rec["approval"]
            has_diff = bool(apr.get("diff_preview") or apr.get("changed_files"))
            if include_diff:
                return {
                    "task": rec,
                    "approval": {**apr, **approval_timing(rec)},
                    "parsed_diff": parse_unified_diff(apr.get("diff_preview") or "", apr.get("changed_files")),
                }
            slim_apr = {k: v for k, v in apr.items() if k != "diff_preview"}
            slim_apr.update({
                **approval_timing(rec),
                "has_diff": has_diff,
                "diff_preview_chars": len(apr.get("diff_preview") or ""),
            })
            slim_task = {
                **rec, "approval": slim_apr, "worktree_exists": WorktreeManager.has_worktree(rec.get("worktree_path")),
            }
            return {
                "task": slim_task,
                "approval": slim_apr,
                "parsed_diff": None,
                "has_diff": has_diff,
                "ui_preferences": state.get_ui_preferences(),
            }

        def _dashboard_payload(self, status_filter: str | None = None) -> dict[str, Any]:
            tasks = state.engine.list_tasks(include_events=False)
            counts = task_counts(tasks)
            filtered = [t for t in tasks if status_filter is None or t["status"] == status_filter]
            return {
                "view": "dashboard",
                "mode": "b_daemon",
                "daemon": {
                    "pid": os.getpid(),
                    "base_url": state.base_url,
                    "uptime_sec": max(0.0, time.time() - state.started_at),
                },
                "counts": counts,
                "tasks": [compact_task(t, include_events=False) for t in filtered],
                "ui_preferences": state.get_ui_preferences(),
            }

        def _brief_payload(self, rec: dict[str, Any]) -> dict[str, Any]:
            compact = compact_task(rec, include_events=True)
            apr = compact.get("approval")
            return {
                "view": "brief",
                "mode": "b_daemon",
                "task": compact,
                "approval": apr,
                "has_diff": bool(isinstance(apr, dict) and apr.get("has_diff")),
                "daemon_url": state.base_url,
                "ui_preferences": state.get_ui_preferences(),
            }

        @staticmethod
        def _render_web_app(bootstrap_payload: dict[str, Any]) -> str | None:
            app_html = WEB_DIR / "mcp_app.html"
            if not app_html.is_file():
                return None
            page = app_html.read_text(encoding="utf-8")
            payload_json = json.dumps(bootstrap_payload, ensure_ascii=False).replace("</", "<\\/")
            injection = (
                '<meta name="ajia-harness-runtime" content="web" />'
                f'<script id="ajia-web-bootstrap" type="application/json">{payload_json}</script>'
            )
            if "</head>" in page:
                return page.replace("</head>", injection + "</head>", 1)
            return injection + page

        def _serve_static(self, path: str) -> None:
            relative = unquote(path[len("/web/"):])
            try:
                root = WEB_DIR.resolve()
                target = (root / relative).resolve()
                if (Path(relative).is_absolute() or ".." in Path(relative).parts or "\\" in relative or target == root
                        or not target.is_relative_to(root) or not target.is_file()):
                    raise ValueError("Invalid static path")
                body = target.read_bytes()
            except (OSError, ValueError, RuntimeError):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Static file not found"})
                return
            mime = {".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8",
                    ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml",
                    ".json": "application/json; charset=utf-8"}.get(target.suffix.lower(), "application/octet-stream")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query, keep_blank_values=path.startswith("/api/"))

            if path.startswith("/web/"):
                self._serve_static(path)
                return

            if path == "/approval-login":
                task_id = qs.get("task_id", [""])[0]
                approval_id = qs.get("approval_id", [""])[0]
                self._approval_login(task_id, approval_id)
                return

            if path == "/api/ui-preferences":
                self._send_json(HTTPStatus.OK, {"ok": True, "ui_preferences": state.get_ui_preferences()}, no_store=True)
                return

            if path == "/api/tasks":
                status = qs.get("status", [None])[0]
                self._send_json(HTTPStatus.OK, self._dashboard_payload(status))
                return

            if path == "/api/brief":
                task_id = qs.get("task_id", [""])[0].strip()
                if not task_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "task_id is required"})
                    return
                rec = state.engine.get_task(task_id)
                if not rec:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Task not found: {task_id}"})
                    return
                self._send_json(HTTPStatus.OK, self._brief_payload(rec))
                return

            parts = path.strip("/").split("/")
            if path == "/api/approve" or (len(parts) == 4 and parts[:2] == ["api", "tasks"]
                                          and parts[3] == "approval"):
                task_id = qs.get("task_id", [""])[0] if path == "/api/approve" else unquote(parts[2])
                if not task_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "task_id is required"})
                    return
                rec = state.engine.get_task(task_id)
                if not rec:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Task not found: {task_id}"})
                    return
                apr = rec.get("approval")
                approval_id = qs.get("approval_id", [None])[0]
                if not apr or (approval_id is not None and apr.get("approval_id") != approval_id):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Approval ID mismatch or missing"})
                    return
                if qs.get("timeout_only") == ["1"]:
                    self._send_json(HTTPStatus.OK, {"approval_timeout_sec": _approval_timeout_budget(rec)})
                    return
                include_diff = qs.get("include_diff", ["1"])[0] not in {"0", "false", "False"}
                self._send_json(HTTPStatus.OK, self._approval_payload(rec, include_diff=include_diff))
                return

            if path == "/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "mode": "b_daemon",
                        "version": APP_VERSION,
                        "data_dir": str(state.data_dir),
                        "pid": os.getpid(),
                        "uptime_sec": round(time.time() - state.started_at, 2),
                        "base_url": state.base_url,
                        "conversation_outbox": 1 if state.origin_host_scope else 0,
                    },
                )
                return

            if path == "/tasks":
                status = qs.get("status", [None])[0]
                self._send_json(HTTPStatus.OK, {"tasks": state.engine.list_tasks(status=status)})
                return

            if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "status":
                status = state.engine.get_task_status(unquote(parts[1]))
                self._send_json(HTTPStatus.OK if status else HTTPStatus.NOT_FOUND, status or {"error": "Task not found"})
                return

            if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "inspect":
                task_id = unquote(parts[1])
                rec = state.engine.get_task(task_id)
                if not rec:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Task not found: {task_id}"})
                    return
                mode = qs.get("mode", ["diff"])[0]
                file_path = qs.get("file_path", [None])[0]
                try:
                    start_line = int(qs["start_line"][0]) if qs.get("start_line") else None
                    end_line = int(qs["end_line"][0]) if qs.get("end_line") else None
                    offset = int(qs.get("offset", ["0"])[0])
                    max_chars = int(qs.get("max_chars", ["30000"])[0])
                    round_num = int(qs["round"][0]) if "round" in qs else None
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid integer parameter in inspect query"})
                    return
                ok, result = WorktreeManager.inspect_task_content(
                    rec,
                    mode=mode,
                    file_path=file_path,
                    start_line=start_line,
                    end_line=end_line,
                    offset=offset,
                    max_chars=max_chars,
                    round_num=round_num,
                )
                want_parsed = qs.get("parsed", ["0"])[0] in {"1", "true", "True"}
                if ok and isinstance(result, dict):
                    if want_parsed and mode == "diff":
                        result = {
                            **result,
                            "parsed_diff": parse_unified_diff(
                                result.get("diff") or "",
                                [file_path] if file_path else result.get("changed_files"),
                            ),
                        }
                    self._send_json(HTTPStatus.OK, result)
                elif round_num is None and want_parsed and mode == "diff" and (rec.get("approval") or {}).get("diff_preview") is not None:
                    apr = rec["approval"]
                    self._send_json(HTTPStatus.OK, {
                        "task_id": task_id,
                        "mode": "diff",
                        **read_approval_diff_preview(
                            apr["diff_preview"] or "", apr.get("changed_files") or [], file_path, offset, max_chars,
                        ),
                    })
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": result})
                return

            if path.startswith("/tasks/"):
                task_id = path.split("/", 2)[2]
                after_seq = int(qs.get("after_seq", ["0"])[0])
                try:
                    wait_sec = float(qs.get("wait_sec", ["0"])[0])
                    if not math.isfinite(wait_sec) or not 0 <= wait_sec <= 300:
                        raise ValueError
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "wait_sec must be between 0 and 300"})
                    return
                if wait_sec > 0:
                    status_values = parse_qs(parsed.query, keep_blank_values=True).get("statuses")
                    statuses = ({status.strip() for status in status_values[0].split(",") if status.strip()}
                                if status_values is not None else None)
                    ok, result = state.engine.wait_for_task(
                        task_id, target_statuses=statuses, after_seq=after_seq, timeout_sec=wait_sec,
                    )
                    if ok and qs.get("include_worktree") == ["1"]:
                        task = result["task"]
                        task["worktree_exists"] = WorktreeManager.has_worktree(task.get("worktree_path"))
                    self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND,
                                    result if ok else {"error": result})
                    return
                rec = state.engine.get_task(task_id, after_seq=after_seq)
                if not rec:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Task not found: {task_id}"})
                    return
                if qs.get("include_worktree") == ["1"]:
                    rec["worktree_exists"] = WorktreeManager.has_worktree(rec.get("worktree_path"))
                payload: dict[str, Any] = {"task": rec}
                if qs.get("include_ui_preferences") == ["1"]:
                    payload["ui_preferences"] = state.get_ui_preferences()
                self._send_json(HTTPStatus.OK, payload)
                return

            if path == "/roles":
                self._send_json(HTTPStatus.OK, cli_roles_payload(full=qs.get("detail") == ["full"]))
                return

            if path == "/":
                ticket = qs.get("ticket", [""])[0].strip()
                if ticket:
                    sid = state.redeem_ticket(ticket)
                    if sid:
                        clean_url = self._approval_url(qs.get("task_id", [""])[0].strip())
                        self._redirect(clean_url, session_id=sid)
                        return
                task_id_q = qs.get("task_id", [""])[0].strip()
                if task_id_q:
                    rec_q = state.engine.get_task(task_id_q)
                    bootstrap = (
                        self._brief_payload(rec_q)
                        if rec_q
                        else {
                            "view": "brief",
                            "mode": "b_daemon",
                            "error": f"Task not found: {task_id_q}",
                            "ui_preferences": state.get_ui_preferences(),
                        }
                    )
                else:
                    bootstrap = self._dashboard_payload()
                rendered = self._render_web_app(bootstrap)
                if rendered is not None:
                    self._send_html(HTTPStatus.OK, rendered)
                    return
                tasks = state.engine.list_tasks()
                rows = []
                for t in tasks:
                    tid = html.escape(t["task_id"])
                    lbl = html.escape(t["label"])
                    kind = html.escape(t.get("kind", "mock"))
                    st = html.escape(t["status"])
                    error_html = ""
                    retry_html = ""
                    if t["status"] in {"failed", "cancelled"}:
                        if t.get("error"):
                            error_html = f'<div class="error">{html.escape(t["error"])}</div>'
                        if t.get("kind") == "cli_exec":
                            buttons = [
                                '<form method="POST" action="/retry-form" style="display:inline;margin-right:6px;">'
                                f'<input type="hidden" name="task_id" value="{tid}">'
                                '<button type="submit">Retry</button></form>'
                            ]
                            if t.get("worktree_path") or t.get("thread_id"):
                                buttons.append(
                                    '<form method="POST" action="/resume-form" style="display:inline;">'
                                    f'<input type="hidden" name="task_id" value="{tid}">'
                                    '<button type="submit">Resume in Worktree</button></form>'
                                )
                            retry_html = '<div style="margin-top:6px;">' + "".join(buttons) + "</div>"
                    pct = int(t["progress"] * 100)
                    apr = t.get("approval")
                    apr_html = ""
                    if approval_is_pending(t):
                        aid = html.escape(apr["approval_id"])
                        url = html.escape(self._approval_url(t["task_id"], apr["approval_id"]))
                        apr_html = f'<a href="{url}">Review Approval ({aid})</a>'
                    elif apr:
                        apr_html = f'Approval: {html.escape(apr.get("status", ""))} ({html.escape(str(apr.get("resolution_source", "")))})'
                    extra_parts: list[str] = []
                    if t.get("worktree_branch"):
                        extra_parts.append(f"branch: <code>{html.escape(t['worktree_branch'])}</code>")
                    if int(t.get("rework_count") or 0) > 0:
                        extra_parts.append(f"rework: <b>#{int(t['rework_count'])}</b>")
                    if t.get("depends_on"):
                        deps_txt = ", ".join(html.escape(d) for d in t["depends_on"])
                        extra_parts.append(f"depends_on: <code>{deps_txt}</code>")
                    extra = "<br><small>" + " | ".join(extra_parts) + "</small>" if extra_parts else ""
                    rows.append(
                        f'<tr data-status="{st}"><td><code>{tid}</code></td><td>{lbl}<br><small>{kind}</small></td>'
                        f'<td class="status-badge"><b>{st}</b>{error_html}{extra}{retry_html}</td>'
                        f"<td>{t['current_step']}/{t['total_steps']} ({pct}%)</td><td>{apr_html}</td></tr>"
                    )
                page = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>ajia_harness MCP Daemon (Mode B)</title>
<style>body{{font-family:sans-serif;margin:24px;}} table{{border-collapse:collapse;width:100%;}}
th,td{{border:1px solid #ccc;padding:8px;text-align:left;}}
.error{{color:#b42318;white-space:pre-wrap;overflow-wrap:anywhere;margin-top:4px;}}</style></head>
<body>
<main class="dash-shell"><header class="dash-header"><div><h2>ajia_harness Local CLI Daemon (Mode B) — Localhost Only</h2>
<p>PID: <code>{os.getpid()}</code> | URL: <code>{html.escape(state.base_url)}</code></p></div></header>
<form method="POST" action="/prune-form"><button type="submit">Clear Finished Tasks</button></form>
<div class="table-card"><table class="task-table"><thead><tr><th>Task ID</th><th>Label / Kind</th><th>Status</th><th>Progress</th><th>Approval</th></tr></thead><tbody>
{''.join(rows) or '<tr><td colspan="5">No tasks yet.</td></tr>'}
</tbody></table></div></main></body></html>"""
                self._send_html(HTTPStatus.OK, page)
                return

            if path == "/approve":
                task_id = qs.get("task_id", [""])[0]
                approval_id = qs.get("approval_id", [""])[0]
                ticket = qs.get("ticket", [""])[0].strip()
                if ticket:
                    sid = state.redeem_ticket(ticket)
                    if sid:
                        self._redirect(self._approval_url(task_id, approval_id), session_id=sid)
                        return
                rec = state.engine.get_task(task_id)
                if not rec:
                    self._send_html(HTTPStatus.NOT_FOUND, f"<h3>Task not found: {html.escape(task_id)}</h3>")
                    return
                apr = rec.get("approval")
                if not apr or apr.get("approval_id") != approval_id:
                    current_url = html.escape(self._approval_url(task_id, (apr or {}).get("approval_id", "")))
                    self._send_html(
                        HTTPStatus.BAD_REQUEST,
                        f'<h3>审批单已更新或不存在</h3><p><a href="{current_url}">查看当前任务简报</a></p>',
                    )
                    return
                rendered = self._render_web_app(self._brief_payload(rec))
                if rendered is not None:
                    self._send_html(HTTPStatus.OK, rendered)
                    return
                if not approval_is_pending(rec):
                    self._send_html(HTTPStatus.OK, '<p>Approval is no longer pending. <a href="/">Back to task list</a></p>')
                    return
                fields = self._approval_form_fields(task_id, approval_id)
                subject_input = ""
                if isinstance(apr.get("commit_subject"), str):
                    subject_input = (
                        '<label class="label" for="commit-subject">Squash 提交主题</label> '
                        f'<input type="text" id="commit-subject" name="commit_subject" value="{html.escape(apr["commit_subject"])}">'
                    )
                merge_failure = ""
                if rec.get("merge_error") and apr["status"] == "pending" and apr["expires_at"] > time.time():
                    merge_failure = (
                        f'<div class="alert alert-danger"><pre>{html.escape(rec["merge_error"])}</pre>'
                        + self._merge_rework_form(task_id, approval_id, rec["merge_error"]) + "</div>"
                    )
                remaining = max(0, int(apr["expires_at"] - time.time()))
                review_warning = continue_button = ""
                approve_label = "Approve (Trusted Local User)"
                if apr.get("review_bypassed"):
                    missing = "、".join(_REVIEW_GATE_LABELS.get(gate, gate) for gate in apr["missing_gates"])
                    review_warning = f'<p class="review-warning" role="alert">当前改动因前置策略拦截，尚未经过：{html.escape(missing)}。</p>'
                    approve_label = "跳过审查直接合并"
                    if apr.get("can_continue_review"):
                        continue_button = '<button class="continue-review" type="submit" name="decision" value="continue_review">放行并继续验证/审查</button>'
                diff_section = ""
                if rec.get("kind") == "cli_exec":
                    files_li = "".join(
                        f"<li><code>{html.escape(f)}</code></li>" for f in (apr.get("changed_files") or [])
                    )
                    stat_txt = html.escape(apr.get("diff_stat") or "(no stat)")
                    preview_txt = html.escape(apr.get("diff_preview") or "(no diff)")
                    branch_txt = html.escape(str(rec.get("worktree_branch") or ""))
                    rework_cnt = int(rec.get("rework_count") or 0)
                    steers = rec.get("steering_messages") or []
                    steer_li = "".join(
                        f"<li>#{s.get('seq')}: {html.escape(str(s.get('instruction', '')))}</li>" for s in steers
                    )
                    steer_html = f"<p><b>Steering History:</b></p><ul>{steer_li}</ul>" if steer_li else ""
                    diff_section = f"""
<p><b>Worktree Branch:</b> <code>{branch_txt}</code> | <b>Rework Count:</b> {rework_cnt}</p>
{steer_html}
<p><b>Changed Files:</b></p><ul>{files_li}</ul>
<p><b>Diff Stat:</b></p><pre>{stat_txt}</pre>
<p><b>Diff Preview:</b></p><pre class="diff">{preview_txt}</pre>"""
                rework_controls = ""
                if rec.get("kind") == "cli_exec":
                    rework_controls = """
  <div style="margin-top:12px;">
    <label for="steer_note"><b>Rework Steering Note (optional, for Rework):</b></label><br/>
    <textarea id="steer_note" name="steer_note" rows="3" style="width:100%;margin:6px 0;"
      placeholder="Describe adjustments; worker will continue in the same worktree"></textarea>
    <button type="submit" name="decision" value="rework">Request Rework (Keep Worktree)</button>
  </div>"""
                page = f"""<!doctype html>
<html><head><meta charset="utf-8"><title>Local Task Approval Gate</title>
<style>body{{font-family:sans-serif;margin:24px;max-width:900px;}}
.box{{border:1px solid #ccc;padding:16px;border-radius:6px;}}
pre{{background:#f6f8fa;padding:10px;border-radius:4px;overflow-x:auto;font-size:12px;}}
pre.diff{{max-height:420px;overflow-y:auto;}}
.review-warning{{background:#fff4dc;padding:12px;border-left:4px solid #a36200;color:#6b4100;}}
.continue-review{{background:#18723e;color:white;}}
button{{padding:8px 16px;margin-right:8px;cursor:pointer;}}</style></head>
<body>
<h2>Localhost Approval Gate</h2>
<div class="box">
<p><b>Task ID:</b> <code>{html.escape(task_id)}</code> (<code>{html.escape(rec.get('kind', 'mock'))}</code>)</p>
<p><b>Task Label:</b> {html.escape(rec['label'])}</p>
<p><b>Approval ID:</b> <code>{html.escape(approval_id)}</code></p>
<p><b>Status:</b> {html.escape(apr['status'])} (expires in {remaining}s)</p>
<p><b>Operation:</b> {html.escape(apr['operation'])}</p>
{review_warning}
{diff_section}
<form method="POST" action="/approve-form">
  {fields}
  {subject_input}
  {continue_button}
  <button type="submit" name="decision" value="approve">{approve_label}</button>
  <button type="submit" name="decision" value="reject">Reject (Stop &amp; Discard)</button>
  {rework_controls}
</form>
{merge_failure}
</div>
<p><a href="/">Back to task list</a></p>
</body></html>"""
                self._send_html(HTTPStatus.OK, page)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown path: {path}"})

        def do_POST(self) -> None:
            try:
                self._handle_post()
            except StateCommitError as exc:
                state.dlog.log("cli_task_persistence_failed", errno=getattr(exc.__cause__ or exc, "errno", None))
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"ok": False, "error": "Task state could not be committed"}, no_store=True,
                )

        def _handle_post(self) -> None:
            if state.stop_event.is_set():
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Daemon is shutting down"}, no_store=True)
                return
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith(OUTBOX_PREFIX):
                action = path.removeprefix(OUTBOX_PREFIX)
                if action in {"binding-ticket", "notice-ticket", "claim", "ack", "nack", "accept-notice"}:
                    self._handle_outbox(action)
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown Outbox operation"}, no_store=True)
                return

            if path in {"/tasks/prune", "/prune-form", "/shutdown"} and not self._is_authorized_approval():
                if path == "/prune-form":
                    self._send_html(HTTPStatus.FORBIDDEN, '<p><a href="/approval-login">Sign in to clear finished tasks</a></p>')
                else:
                    self._send_json(HTTPStatus.FORBIDDEN, {
                        "ok": False, "error": "Valid approval token or session required. Open /approval-login to sign in.",
                    }, no_store=True)
                return

            if path == "/approval-login":
                form = self._read_form()
                task_id = form.get("task_id", "")
                approval_id = form.get("approval_id", "")
                if not state.is_valid_token(form.get("approval_token")):
                    self._approval_login(task_id, approval_id, invalid=True)
                    return
                sid = state.create_session()
                self._redirect(self._approval_url(task_id, approval_id), session_id=sid)
                return

            if path == "/api/ui-preferences":
                try:
                    body = self._read_json()
                    prefs = state.set_ui_preferences(body)
                except (ValueError, TypeError, UnicodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)}, no_store=True)
                    return
                except OSError as exc:
                    state.dlog.log("ui_preferences_persistence_failed", errno=getattr(exc, "errno", None))
                    self._send_json(
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"ok": False, "error": "UI preferences could not be saved"},
                        no_store=True,
                    )
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "ui_preferences": prefs}, no_store=True)
                return

            if path == "/api/approval-ticket":
                if not state.is_valid_token(self._header_token()):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "Invalid or missing approval token"},
                        no_store=True,
                    )
                    return
                self._send_json(HTTPStatus.OK, {"ok": True, "ticket": state.create_ticket()}, no_store=True)
                return

            parts = path.strip("/").split("/")
            if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "watch-notice":
                self._send_json(HTTPStatus.GONE, {"error": "Pane notification claims are retired. Refresh the sidebar."})
                return
            if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "rollback":
                try:
                    body = self._read_json()
                except (ValueError, UnicodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                if not self._is_authorized_approval(body.get("approval_token")):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "Unauthorized: valid approval token or session required"},
                        no_store=True,
                    )
                    return
                try:
                    task_id = unquote(parts[2])
                    if not task_id.strip():
                        raise ValueError("task_id must be a non-empty string")
                    target_round, mode = body.get("target_round"), body.get("mode")
                    steer_note = body.get("steer_note")
                    request_id, expected_seq = body.get("request_id"), body.get("expected_event_seq")
                    error = rollback_request_error(target_round, mode, steer_note, request_id, expected_seq)
                    if error:
                        raise ValueError(error)
                    source = body.get("source", "localhost_web_ui")
                    if source not in ("localhost_web_ui", "mcp_app_ui"):
                        raise ValueError("source must be 'localhost_web_ui' or 'mcp_app_ui'")
                    protocol = body.get("protocol_version")
                    if source == "mcp_app_ui" and (type(protocol) is not int or protocol != 2):
                        raise ValueError("请刷新 Ajia Harness 侧边栏后重试。")
                except (ValueError, UnicodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return

                ok, res = state.dispatcher.rollback_round(
                    task_id, target_round, mode=mode, steer_note=steer_note, source=source,
                    request_id=request_id, expected_event_seq=expected_seq, dispatch_rework=True,
                )
                if ok:
                    self._send_json(HTTPStatus.OK, {"ok": True, "task": res})
                else:
                    status = HTTPStatus.CONFLICT if res == ROLLBACK_VERSION_CONFLICT else HTTPStatus.BAD_REQUEST
                    self._send_json(status, {"ok": False, "error": str(res)})
                return

            path_task_id = (
                unquote(parts[2])
                if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "approve"
                else None
            )
            if path == "/api/approve" or path_task_id is not None:
                try:
                    body = self._read_json()
                except (ValueError, UnicodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                if not self._is_authorized_approval(body.get("approval_token")):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "Unauthorized: valid approval token or session required. Open /approval-login or run ctl.py dashboard-url."},
                        no_store=True,
                    )
                    return
                try:
                    task_id = body.get("task_id", path_task_id)
                    if path_task_id is not None and task_id != path_task_id:
                        raise ValueError("task_id must match the request path")
                    approval_id = body.get("approval_id")
                    decision = body.get("decision")
                    for field, value in (("task_id", task_id), ("approval_id", approval_id), ("decision", decision)):
                        if not isinstance(value, str) or not value.strip():
                            raise ValueError(f"{field} must be a non-empty string")
                    if body.get("steer_note") is not None and not isinstance(body["steer_note"], str):
                        raise ValueError("steer_note must be a string or null")
                    subject_args = {}
                    if body.get("commit_subject") is not None:
                        if decision.strip().lower() not in {"approve", "approved"}:
                            raise ValueError("只有批准合入时可以覆写 Squash 提交主题")
                        subject_args["commit_subject"] = validate_commit_subject(body["commit_subject"])
                    if "confirm_skip_review" in body:
                        if decision.strip().lower() not in {"approve", "approved"} or type(body["confirm_skip_review"]) is not bool:
                            raise ValueError("confirm_skip_review must be a boolean for approval")
                        subject_args["confirm_skip_review"] = body["confirm_skip_review"]
                    raw_source = body.get("source")
                    if raw_source is None:
                        approval_source = "localhost_web_ui"
                    elif isinstance(raw_source, str) and raw_source in {"localhost_web_ui", "mcp_app_ui"}:
                        approval_source = raw_source
                    else:
                        raise ValueError("source must be 'localhost_web_ui' or 'mcp_app_ui'")
                    protocol = body.get("protocol_version")
                    if approval_source == "mcp_app_ui" and (type(protocol) is not int or protocol != 2):
                        raise ValueError("请刷新 Ajia Harness 侧边栏后重试。")
                except (ValueError, UnicodeError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(exc)})
                    return
                ok, res = state.dispatcher.resolve_approval(
                    task_id=task_id, approval_id=approval_id, decision=decision,
                    source=approval_source, trusted=True, steer_note=body.get("steer_note"),
                    **subject_args,
                )
                if ok:
                    state.dispatcher.poll_and_dispatch()
                    self._send_json(HTTPStatus.OK, {"ok": True, "task": res})
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": str(res)})
                return

            if path in {"/tasks/prune", "/prune-form"}:
                pruned = state.prune_terminal_tasks()
                if path == "/prune-form":
                    self._redirect()
                else:
                    self._send_json(HTTPStatus.OK, {"pruned": pruned})
                return

            if path == "/retry-form":
                form = self._read_form()
                ok, res = state.engine.retry_cli_task(form.get("task_id", ""))
                if ok:
                    state.dispatcher.poll_and_dispatch()
                    self._redirect()
                else:
                    self._send_html(
                        HTTPStatus.BAD_REQUEST,
                        f"<h3>Retry rejected</h3><p>{html.escape(str(res))}</p><p><a href='/'>Back</a></p>",
                    )
                return

            if path == "/resume-form":
                form = self._read_form()
                ok, res = state.dispatcher.resume_cli_task(
                    form.get("task_id", ""),
                    instruction=form.get("instruction") or None,
                    source="localhost_web_ui",
                )
                if ok:
                    state.dispatcher.poll_and_dispatch()
                    self._redirect()
                else:
                    self._send_html(
                        HTTPStatus.BAD_REQUEST,
                        f"<h3>Resume rejected</h3><p>{html.escape(str(res))}</p><p><a href='/'>Back</a></p>",
                    )
                return

            if path == "/tasks":
                try:
                    body = self._read_json()
                    if not isinstance(body.get("label", ""), str):
                        raise ValueError("label must be a string")
                    if not isinstance(body.get("require_approval", False), bool):
                        raise ValueError("require_approval must be a boolean")
                    options = {}
                    for field in ("duration_sec", "total_steps", "approval_step", "fail_at_step", "max_runtime_sec"):
                        if field not in body or (field == "fail_at_step" and body[field] is None):
                            continue
                        if type(body[field]) is not int:
                            raise ValueError(f"{field} must be an integer")
                        options[field] = body[field]
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                rec = state.engine.start_task(
                    label=body.get("label", "mock-job"), require_approval=body.get("require_approval", False), **options,
                )
                state.dlog.log("task_started", task_id=rec["task_id"], label=rec["label"])
                self._send_json(HTTPStatus.CREATED, {"task": rec, "dashboard_url": state.base_url})
                return

            if path == "/cli-tasks":
                try:
                    body = self._read_json()
                    bound = body.get("origin_binding_ticket") is not None
                    if not bound:
                        rec = state.engine.start_cli_task(**_cli_task_options(body))
                        created = True
                    else:
                        nonce = _required_delivery_text(body, "origin_binding_ticket")
                        conversation_id = _required_delivery_text(body, "origin_conversation_id")
                        rec, created = state.engine.start_bound_cli_task(
                            nonce, state.origin_host_scope, conversation_id, body, _cli_task_options,
                        )
                except (TypeError, ValueError, OverflowError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)}, no_store=True)
                    return
                if created:
                    state.dispatcher.poll_and_dispatch()
                    state.dlog.log("cli_task_started", task_id=rec["task_id"], label=rec["label"],
                                   role=(rec["cli_spec"] or {}).get("role"))
                self._send_json(HTTPStatus.CREATED if created else HTTPStatus.OK,
                                {"task": rec, "dashboard_url": state.base_url, "conversation_delivery_bound": bound})
                return

            if path == "/approve-form":
                form = self._read_form(keep_blank_values=True)
                decision = form.get("decision", "")
                task_id = form.get("task_id", "")
                approval_id = form.get("approval_id", "")
                if not self._is_authorized_approval(form.get("approval_token")):
                    login_qs = urlencode({k: v for k, v in (("task_id", task_id), ("approval_id", approval_id)) if v})
                    login_url = f"/approval-login?{login_qs}" if login_qs else "/approval-login"
                    self._send_html(
                        HTTPStatus.FORBIDDEN,
                        f'<h3>Approval requires local sign-in</h3><p><a href="{html.escape(login_url)}">Sign in with approval.token</a></p>',
                    )
                    return
                approving = decision.strip().lower() in {"approve", "approved"}
                if approving and form.get("confirm_skip_review") != approval_id:
                    current = state.engine.get_task(task_id) or {}
                    approval = current.get("approval") or {}
                    if approval.get("approval_id") == approval_id and approval.get("review_bypassed"):
                        ok, _ = state.engine.validate_pending_approval(task_id, approval_id, trusted=True)
                        if ok:
                            fields = self._approval_form_fields(task_id, approval_id)
                            if "commit_subject" in form:
                                fields += f'<input type="hidden" name="commit_subject" value="{html.escape(form["commit_subject"])}">'
                            back = html.escape(self._approval_url(task_id, approval_id))
                            self._send_html(
                                HTTPStatus.OK,
                                '<h3>警告：将跳过剩余验证与审查直接合入</h3>'
                                '<form method="POST" action="/approve-form">' + fields
                                + f'<input type="hidden" name="confirm_skip_review" value="{html.escape(approval_id)}">'
                                '<button type="submit" name="decision" value="approve">确认跳过审查直接合并</button>'
                                f'</form><p><a href="{back}">返回审批</a></p>',
                            )
                            return
                subject_args = (
                    {"commit_subject": form["commit_subject"]}
                    if approving and "commit_subject" in form else {}
                )
                if approving and approval_id and form.get("confirm_skip_review") == approval_id:
                    subject_args["confirm_skip_review"] = True
                ok, res = state.dispatcher.resolve_approval(
                    task_id=task_id,
                    approval_id=approval_id,
                    decision=decision,
                    source="localhost_web_ui",
                    trusted=True,
                    steer_note=form.get("steer_note"),
                    **subject_args,
                )
                if ok and isinstance(res, dict):
                    state.dispatcher.poll_and_dispatch()
                    self._send_html(
                        HTTPStatus.OK,
                        f"<h3>Decision recorded</h3><p>Task status: <b>{html.escape(res['status'])}</b></p><p><a href='/'>Back</a></p>",
                    )
                else:
                    current = state.engine.get_task(task_id) or {}
                    approval = current.get("approval") or {}
                    approval_id = approval.get("approval_id", "")
                    current_url = html.escape(self._approval_url(task_id, approval_id))
                    rework = ""
                    if current.get("merge_error") and form.get("approval_id") == approval_id:
                        rework = self._merge_rework_form(task_id, approval_id, current["merge_error"])
                    self._send_html(
                        HTTPStatus.BAD_REQUEST,
                        f'<h3>Approval rejected</h3><pre>{html.escape(str(res))}</pre>{rework}<p><a href="{current_url}">查看当前任务简报</a></p>',
                    )
                return

            if path == "/shutdown":
                state.dlog.log("shutdown_requested_via_http")
                self._send_json(HTTPStatus.OK, {"ok": True, "message": "Shutting down daemon"})
                threading.Thread(target=lambda: (time.sleep(0.1), state.stop_event.set(), state.server and state.server.shutdown()), daemon=True).start()
                return

            if len(parts) == 3 and parts[0] == "tasks":
                task_id, action = unquote(parts[1]), parts[2]
                try:
                    body = self._read_json()
                    if action in {"approve", "rework"}:
                        if "source" in body and (not isinstance(body["source"], str) or not body["source"].strip()):
                            raise ValueError("source must be a non-empty string")
                        if body.get("steer_note") is not None and not isinstance(body["steer_note"], str):
                            raise ValueError("steer_note must be a string or null")
                    if action == "steer" or (action == "fail" and "error" in body):
                        field = "instruction" if action == "steer" else "error"
                        if not isinstance(body.get(field), str) or not body[field].strip():
                            raise ValueError(f"{field} must be a non-empty string")
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                if action == "cancel":
                    try:
                        reason = normalize_cancel_reason(body.get("reason"))
                    except ValueError as exc:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                        return
                    ok, res = state.dispatcher.cancel_and_cleanup(task_id, reason=reason)
                elif action == "steer":
                    ok, res = state.engine.steer_task(task_id, instruction=body.get("instruction", ""))
                elif action == "advance":
                    ok, res = state.engine.advance_task(task_id)
                elif action == "fail":
                    ok, res = state.engine.fail_task(task_id, error=body.get("error", "controller_forced_failure"))
                elif action == "retry":
                    ok, res = state.engine.retry_cli_task(task_id)
                    if ok:
                        state.dispatcher.poll_and_dispatch()
                elif action == "resume":
                    ok, res = state.dispatcher.resume_cli_task(
                        task_id,
                        instruction=body.get("instruction"),
                        timeout_sec=body.get("timeout_sec"),
                        source=body.get("source", "local_api"),
                    )
                    if ok:
                        state.dispatcher.poll_and_dispatch()
                elif action == "approve":
                    task = state.engine.get_task(task_id)
                    decision = body.get("decision", "")
                    if not isinstance(decision, str):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "decision must be a string"})
                        return
                    if task and task["kind"] == "cli_exec" and decision.strip().lower() in {
                        "approve", "approved", "reject", "rejected", "continue_review",
                    }:
                        self._send_json(HTTPStatus.FORBIDDEN, {"error": "Use the Web UI for trusted CLI decisions"})
                        return
                    ok, res = state.dispatcher.resolve_approval(
                        task_id=task_id,
                        approval_id=body.get("approval_id", ""),
                        decision=decision,
                        source=body.get("source", "local_api"),
                        trusted=bool(task and task["kind"] != "cli_exec" and body.get("trusted") is True),
                        steer_note=body.get("steer_note"),
                    )
                    if ok:
                        state.dispatcher.poll_and_dispatch()
                elif action == "rework":
                    feedback = body.get("feedback", body.get("instruction") or body.get("steer_note"))
                    approval_id = body.get("approval_id")
                    if not isinstance(feedback, str) or not feedback.strip():
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "feedback must be a non-empty string"})
                        return
                    if approval_id is not None and (not isinstance(approval_id, str) or not approval_id.strip()):
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "approval_id must be a non-empty string or null"})
                        return
                    ok, res = state.dispatcher.resolve_approval(
                        task_id=task_id,
                        approval_id=approval_id,
                        decision="rework",
                        source=body.get("source", "local_api"),
                        trusted=False,
                        steer_note=feedback,
                    )
                    if ok:
                        state.dispatcher.poll_and_dispatch()
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown action: {action}"})
                    return

                if ok:
                    self._send_json(HTTPStatus.OK, {"task": res})
                else:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": res})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown path: {path}"})

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="ajia_harness MCP Mode B Daemon")
    parser.add_argument("--host", default=DEFAULT_HOST)
    port = os.environ.get("AJIA_HARNESS_PORT") or DEFAULT_PORT
    parser.add_argument("--port", type=int, default=port)
    parser.add_argument("--state-file", default=str(RUNTIME_DIR / "daemon_state.json"))
    parser.add_argument("--pid-file", default=str(RUNTIME_DIR / "daemon.pid"))
    parser.add_argument("--log-dir", default=str(LOG_DIR))
    parser.add_argument("--approval-token")
    parser.add_argument("--approval-token-file", default=None)
    args = parser.parse_args()

    if args.host not in {"127.0.0.1", "localhost", "::1"}:
        print("Refusing to bind non-localhost address", file=sys.stderr)
        return 2

    state_path = Path(args.state_file).expanduser().resolve()
    # The snapshot inode changes on every commit. Keep a stable companion lock
    # inode and let the OS release it when the daemon closes the descriptor.
    lock_path = state_path.with_name(f"{state_path.name}.lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = open_without_following(lock_path, create=True)
    except OSError as exc:
        print(f"Cannot open daemon state lock {lock_path}: {exc}", file=sys.stderr)
        return 2
    try:
        try:
            lock_exclusive(lock_fd)
        except BlockingIOError:
            print(f"Another daemon is already using state file {state_path}", file=sys.stderr)
            return 2
        except OSError as exc:
            print(f"Cannot acquire daemon state lock {lock_path}: {exc}", file=sys.stderr)
            return 2
        return _serve_daemon(args, state_path)
    finally:
        os.close(lock_fd)


def _atomic_write_file(target: Path, content: str, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if mode is not None and os.name != "nt":
                os.fchmod(stream.fileno(), mode)
            stream.write(content)
        os.replace(tmp_name, target)
    finally:
        with suppress(OSError):
            os.unlink(tmp_name)


def _serve_daemon(args: argparse.Namespace, state_path: Path) -> int:
    dlog = DaemonLogger(Path(args.log_dir))
    token_path = Path(args.approval_token_file) if args.approval_token_file else (state_path.parent / "approval.token")
    pid_path = Path(args.pid_file)
    engine = DaemonTaskEngine(mode="mode_b_daemon", state_file=state_path, on_event=dlog.log_event)
    pid_written = False

    def remove_pid_file() -> None:
        if pid_written:
            with suppress(FileNotFoundError):
                if pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    pid_path.unlink()

    # Keep the listener open until the old engine and dispatcher have stopped
    # writing. The state lock also remains held through server_close().
    with ExitStack() as listener, ExitStack() as cleanup:
        cleanup.callback(dlog.log, "daemon_stopped")
        cleanup.callback(remove_pid_file)
        cleanup.callback(engine.close_writes)
        dispatcher = CliTaskDispatcher(engine=engine, worktree_root=state_path.parent / "worktrees")
        cleanup.callback(dispatcher.shutdown, wait=True)
        state = DaemonState(
            engine=engine,
            dispatcher=dispatcher,
            dlog=dlog,
            host=args.host,
            port=args.port,
            approval_token=args.approval_token,
            data_dir=state_path.parent.parent if state_path.parent.name == "runtime" else get_data_dir(),
        )
        server = ThreadingHTTPServer((args.host, args.port), make_handler(state))
        if not args.port:
            state.port = server.server_port
        state.server = server
        listener.callback(server.server_close)

        dispatcher.reconcile_pending_merges()
        recovered = engine.recover_orphaned_cli_tasks()
        dispatcher.retry_pending_cleanups()
        if recovered:
            dlog.log("recovered_orphaned_cli_tasks", task_ids=recovered)

        try:
            _atomic_write_file(token_path, state.approval_token, mode=0o600)
        except OSError as exc:
            dlog.log("approval_token_write_failed", errno=exc.errno)
        try:
            _atomic_write_file(state_path.with_suffix(".delivery-credentials.json"), json.dumps({
                "daemon_url": state.base_url,
                "origin_host_scope": state.origin_host_scope,
                "tokens": state.delivery_tokens,
            }), mode=0o600)
        except OSError as exc:
            dlog.log("delivery_credentials_write_failed", errno=exc.errno)
        _atomic_write_file(pid_path, str(os.getpid()))
        pid_written = True
        dlog.log("daemon_started", host=args.host, port=state.port, state_file=str(state_path))

        def ticker() -> None:
            while not state.stop_event.is_set():
                try:
                    engine.tick()
                    dispatcher.poll_and_dispatch()
                except Exception as exc:
                    dlog.log("ticker_error", error=repr(exc))
                state.stop_event.wait(0.5)

        def handle_sig(signum: int, _frame: Any) -> None:
            dlog.log("daemon_signal", signum=signum)
            state.stop_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

        signal.signal(signal.SIGTERM, handle_sig)
        signal.signal(signal.SIGINT, handle_sig)

        ticker_thread = threading.Thread(target=ticker, daemon=True)
        ticker_thread.start()
        cleanup.callback(ticker_thread.join)
        cleanup.callback(state.stop_event.set)

        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
