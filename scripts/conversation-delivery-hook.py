"""Antigravity's local Hook client for conversation-scoped delivery."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

REQUEST_TIMEOUT_SEC = 0.25
MAX_CLAIMS = 3
MAX_RESPONSE_BYTES = 64 * 1024
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")
HARNESS_SERVERS = ("ajia-harness_ajia-harness", "ajia-harness")
DELIVERY_TOOLS = ("start_cli_task", "accept_cli_task_notice")
EAGER_DELIVERY_TOOLS = {f"mcp_{server}_{tool}": tool for server in HARNESS_SERVERS for tool in DELIVERY_TOOLS}
TASK_ID = re.compile(r"task_[A-Za-z0-9_-]{1,100}")
ATTEMPT_ID = re.compile(r"att_[A-Za-z0-9_-]{1,100}")
NOTICE_ALERTS = {"info": "NOTE", "warn": "WARNING", "ok": "TIP", "danger": "CAUTION"}


def nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _notice_text(value):
    if not isinstance(value, str):
        return ""
    return " ".join("".join(char if char.isprintable() else " " for char in value).split())


def _escape_notice_text(value):
    escaped = re.sub(r"([\\`*_~\[\]<>&|])", r"\\\1", value)
    return re.sub(r"^([0-9]{1,9})?([-+#=.)])", r"\1\\\2", escaped)


def _notice_code(value):
    return f"`{value.replace('`', '｀')}`"


def format_notice_markdown(card: dict) -> str:
    """Render a notice snapshot as a single GFM alert or blockquote."""
    if not isinstance(card, dict):
        return ""
    headline, status, summary, task_title, task_id, meta = (
        _notice_text(card.get(key)) for key in ("headline", "status_label", "summary", "task_title", "task_id", "meta")
    )
    created_at = card.get("created_at")
    if not headline or not task_id or type(created_at) not in (int, float):
        return ""
    try:
        local_time = datetime.fromtimestamp(created_at).strftime("%H:%M")
    except (OSError, OverflowError, ValueError):
        return ""

    alert = NOTICE_ALERTS.get(_notice_text(card.get("tone")))
    lines = [f"> [!{alert}]"] if alert else []
    heading = f"> **{_escape_notice_text(headline)}**"
    if status and status != headline:
        heading += f" · {_notice_code(status)}"
    lines.append(heading + "  ")
    if summary:
        lines.append(f"> {_escape_notice_text(summary)}  ")
    footer = [
        "Ajia Harness", _escape_notice_text(task_title), _notice_code(task_id), _escape_notice_text(meta), f"`{local_time}`",
    ]
    lines.append("> " + " · ".join(part for part in footer if part))
    return "\n".join(lines)


class OutboxClient:
    def __init__(self):
        data_dir = os.environ.get("PLUGIN_DATA") or os.environ.get("AJIA_HARNESS_DATA_DIR")
        root = Path(data_dir).expanduser() if data_dir else Path(__file__).resolve().parents[1]
        state_path = (root / "runtime" / "daemon_state.json").resolve()
        path = state_path.with_suffix(".delivery-credentials.json")
        config = json.loads(path.read_text(encoding="utf-8"))
        self.scope = config["origin_host_scope"]
        self.token = config["tokens"]["hook"]
        url = urlsplit(config["daemon_url"])
        if (not nonempty_text(self.scope) or not nonempty_text(self.token)
                or url.scheme != "http" or url.hostname not in LOCAL_HOSTS or url.port is None
                or url.username is not None or url.password is not None or url.path not in ("", "/")
                or url.query or url.fragment):
            raise ValueError("Invalid local Hook credentials")
        self.host, self.port = url.hostname, url.port

    def post(self, action, body):
        # Direct HTTPConnection avoids proxy settings and never follows redirects.
        connection = http.client.HTTPConnection(self.host, self.port, timeout=REQUEST_TIMEOUT_SEC)
        try:
            connection.request("POST", f"/internal/outbox/{action}",
                               json.dumps({**body, "origin_host_scope": self.scope}), {
                                   "Content-Type": "application/json",
                                   "X-Harness-Delivery-Token": self.token,
                               })
            response = connection.getresponse()
            if response.status == 200:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) <= MAX_RESPONSE_BYTES:
                    result = json.loads(raw)
                    if isinstance(result, dict):
                        return result
        except (OSError, http.client.HTTPException, ValueError):
            pass
        finally:
            connection.close()
        return {}


def pre_tool_use(data, client_factory):
    allow = {"decision": "allow"}
    conversation = data.get("conversationId")
    call = data.get("toolCall")
    if not nonempty_text(conversation) or not isinstance(call, dict):
        return allow
    name, arguments = call.get("name"), call.get("args")
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return allow
    wrapped = name == "call_mcp_tool"
    if wrapped:
        if arguments.get("ServerName") not in HARNESS_SERVERS:
            return allow
        name, arguments = arguments.get("ToolName"), arguments.get("Arguments")
    else:
        # A bare tool name does not identify the owning MCP server.
        name = EAGER_DELIVERY_TOOLS.get(name)
    if name not in DELIVERY_TOOLS or not isinstance(arguments, dict):
        return allow

    request = {"conversation_id": conversation}
    if name == "start_cli_task":
        action, field = "binding-ticket", "origin_binding_ticket"
        request.update(tool_name=name, arguments=arguments)
    else:
        action, field = "notice-ticket", "notice_receipt_ticket"
        for key in ("event_id", "attempt_id"):
            if not nonempty_text(arguments.get(key)):
                return allow
            request[key] = arguments[key]
    ticket = client_factory().post(action, request).get(field)
    if not nonempty_text(ticket):
        return allow

    injected = {"origin_conversation_id": conversation, field: ticket}
    # Antigravity shallow-merges toolCall.args. Wrapped calls need a full copy of Arguments.
    overwrite = {"Arguments": {**arguments, **injected}} if wrapped else injected
    return {**allow, "overwrite": overwrite}


def pre_invocation(data, client_factory):
    conversation = data.get("conversationId")
    if not nonempty_text(conversation):
        return {}
    client = client_factory()
    steps = []
    display_events = client.post("display-notices", {"conversation_id": conversation}).get("events")
    if isinstance(display_events, list):
        for event in display_events:
            if isinstance(event, dict) and (markdown := format_notice_markdown(event.get("notice_card"))):
                steps.append({"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": markdown}}})

    request = {"conversation_id": conversation}
    invocation_num = data.get("invocationNum")
    if type(invocation_num) is int and invocation_num >= 0:
        request["invocation_num"] = invocation_num
    for _ in range(MAX_CLAIMS):
        event = client.post("claim", request).get("event")
        if not isinstance(event, dict) or event.get("origin_conversation_id") != conversation:
            break
        event_id, attempt_id, task_id = (event.get(key) for key in ("event_id", "attempt_id", "task_id"))
        if (not all(isinstance(value, str) for value in (event_id, attempt_id, task_id))
                or not TASK_ID.fullmatch(task_id) or not ATTEMPT_ID.fullmatch(attempt_id)
                or not re.fullmatch(rf"v1:{re.escape(task_id)}:[0-9]{{1,20}}", event_id)):
            break
        message = (
            f"Ajia Harness 通知。event_id={event_id}，attempt_id={attempt_id}，task_id={task_id}。"
            "请先用上述 event_id 和 attempt_id 调用 accept_cli_task_notice 显式收讫，再查询当前任务状态。"
        )
        system_message = {"systemMessage": message}
        if event.get("should_display_markdown") is True and (markdown := format_notice_markdown(event.get("notice_card"))):
            system_message["metadata"] = {"user_markdown": markdown}
        steps.append({"systemMessage": system_message})
    # A lease remains outstanding until the originating conversation explicitly accepts the notice.
    return {"injectSteps": steps} if steps else {}


def handle(event_name, data, client_factory=OutboxClient):
    fallback = {"decision": "allow"} if event_name == "PreToolUse" else {}
    if not isinstance(data, dict):
        return fallback
    try:
        if event_name == "PreToolUse":
            return pre_tool_use(data, client_factory)
        if event_name == "PreInvocation":
            return pre_invocation(data, client_factory)
    except (OSError, KeyError, TypeError, ValueError):
        # A missing or stale daemon must not block a tool call or model invocation.
        pass
    return fallback


if __name__ == "__main__":
    try:
        data = json.load(sys.stdin.buffer)
    except (OSError, ValueError):
        data = None
    print(json.dumps(handle(sys.argv[1], data), ensure_ascii=True))
