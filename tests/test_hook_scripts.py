"""Antigravity wire format and Hook transport coverage without TCP listeners."""

import importlib.util
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "conversation-delivery-hook.py"
SPEC = importlib.util.spec_from_file_location("conversation_delivery_hook", SCRIPT)
hook = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(hook)
HARNESS_SERVER_NAMES = ("ajia-harness", "ajia-harness_ajia-harness")


def test_root_hook_registration():
    registrations = json.loads((ROOT / "hooks.json").read_text())
    registered, = registrations.values()
    assert set(registered) == {"PreToolUse", "PreInvocation"}
    tool_group, = registered["PreToolUse"]
    matcher = re.compile(tool_group["matcher"])
    assert matcher.fullmatch("call_mcp_tool")
    for server in HARNESS_SERVER_NAMES:
        for tool in ("start_cli_task", "accept_cli_task_notice"):
            assert matcher.fullmatch(f"mcp_{server}_{tool}")
    for name in ("run_command", "start_cli_task", "accept_cli_task_notice", "call_mcp_tool_extra",
                 "mcp_other-server_start_cli_task", "mcp_other-server_accept_cli_task_notice",
                 "mcp_other_ajia-harness_start_cli_task", "mcp_ajia-harness_ajia-harness-extra_start_cli_task"):
        assert not matcher.search(name)
    assert tool_group["matcher"] != "*"
    for event, handlers in (("PreToolUse", tool_group["hooks"]), ("PreInvocation", registered["PreInvocation"])):
        handler, = handlers
        bash, launcher, script, argument = shlex.split(handler["command"])
        assert bash == "bash" and (ROOT / launcher) == ROOT / "scripts" / "run-python.sh"
        assert (ROOT / script).resolve() == SCRIPT
        assert argument == event and handler["type"] == "command" and 0 < handler["timeout"] <= 2


def tool_input(name, arguments, server="ajia-harness_ajia-harness", conversation="A"):
    return {
        "conversationId": conversation, "rootConversationId": "parent",
        "toolCall": {"name": "call_mcp_tool", "args": {
            "ServerName": server, "ToolName": name, "Arguments": arguments,
        }},
    }


def direct_tool_input(name, arguments, conversation="A"):
    return {"conversationId": conversation, "toolCall": {"name": name, "args": arguments}}


@pytest.mark.parametrize("server", HARNESS_SERVER_NAMES)
def test_pre_tool_use_preserves_arguments_under_host_shallow_merge(server):
    args = {
        "prompt": "implement a change", "repo_root": "/work", "depends_on": ["task_2"],
        "review_policy": {"auto_merge": False}, "allowed_paths": ["tests/"], "forbidden_paths": [],
        "verify_commands": [["pytest", "-q"]], "origin_conversation_id": "forged", "origin_binding_ticket": "forged",
    }
    data = tool_input("start_cli_task", args, server)
    raw_args = data["toolCall"]["args"]
    client = Mock()
    client.post.return_value = {"origin_binding_ticket": "signed"}
    result = hook.handle("PreToolUse", data, lambda: client)
    assert result["decision"] == "allow"
    assert set(result["overwrite"]) == {"Arguments"}
    merged = {**raw_args, **result["overwrite"]}
    assert merged == {**raw_args, "Arguments": {**args, "origin_conversation_id": "A", "origin_binding_ticket": "signed"}}
    assert raw_args["Arguments"]["origin_conversation_id"] == "forged"
    client.post.assert_called_once_with("binding-ticket", {"tool_name": "start_cli_task", "conversation_id": "A",
                                                        "arguments": args})


@pytest.mark.parametrize("eager_server", [None, *HARNESS_SERVER_NAMES])
def test_pre_tool_use_injects_receipt_credentials_for_observed_conversation(eager_server):
    args = {"event_id": "v1:task_123:42", "attempt_id": "att_02", "origin_conversation_id": "A",
            "notice_receipt_ticket": "untrusted"}
    data = tool_input("accept_cli_task_notice", args, conversation="B")
    if eager_server:
        data = direct_tool_input(f"mcp_{eager_server}_accept_cli_task_notice", args, conversation="B")
    client = Mock()
    client.post.return_value = {"notice_receipt_ticket": "receipt-for-B"}
    result = hook.handle("PreToolUse", data, lambda: client)
    injected = {"origin_conversation_id": "B", "notice_receipt_ticket": "receipt-for-B"}
    assert result == {"decision": "allow", "overwrite": injected if eager_server else {"Arguments": {**args, **injected}}}
    if eager_server:
        assert {**data["toolCall"]["args"], **result["overwrite"]} == {**args, **injected}
    client.post.assert_called_once_with("notice-ticket", {
        "conversation_id": "B", "event_id": args["event_id"], "attempt_id": args["attempt_id"],
    })


@pytest.mark.parametrize("server", HARNESS_SERVER_NAMES)
def test_pre_tool_use_supports_eager_dispatch(server):
    args = {"prompt": "work", "repo_root": "/work", "allowed_paths": ["tests/"],
            "origin_conversation_id": "forged", "origin_binding_ticket": "forged"}
    data = direct_tool_input(f"mcp_{server}_start_cli_task", args)
    client = Mock()
    client.post.return_value = {"origin_binding_ticket": "ticket"}
    result = hook.handle("PreToolUse", data, lambda: client)
    injected = {"origin_conversation_id": "A", "origin_binding_ticket": "ticket"}
    assert result == {"decision": "allow", "overwrite": injected}
    assert {**data["toolCall"]["args"], **result["overwrite"]} == {**args, **injected}
    client.post.assert_called_once_with("binding-ticket", {
        "tool_name": "start_cli_task", "conversation_id": "A", "arguments": args,
    })


@pytest.mark.parametrize("data", [
    {"conversationId": "A", "toolCall": {"name": "run_command", "args": {}}},
    tool_input("start_cli_task", {"prompt": "work"}, server="other-server"),
    tool_input("accept_cli_task_notice", {"event_id": "v1:task_123:42", "attempt_id": "att_02"}, server="other-server"),
    direct_tool_input("mcp_other-server_start_cli_task", {"prompt": "work"}),
    direct_tool_input("mcp_other-server_accept_cli_task_notice", {"event_id": "v1:task_123:42", "attempt_id": "att_02"}),
    direct_tool_input("mcp_other_ajia-harness_start_cli_task", {"prompt": "work"}),
    direct_tool_input("start_cli_task", {"prompt": "work"}),
    direct_tool_input("accept_cli_task_notice", {"event_id": "v1:task_123:42", "attempt_id": "att_02"}),
    tool_input("inspect_cli_task", {}),
    tool_input("start_cli_task", {"prompt": "work"}, conversation=None),
    tool_input("start_cli_task", '{"prompt":"wrong shape"}'),
    tool_input("accept_cli_task_notice", {"event_id": "missing attempt"}),
])
def test_pre_tool_use_ignores_non_targets_and_unknown_input(data):
    factory = Mock()
    assert hook.handle("PreToolUse", data, factory) == {"decision": "allow"}
    factory.assert_not_called()


def test_pre_invocation_is_bounded_and_only_emits_system_messages():
    client = Mock()
    client.post.side_effect = [
        {"event": {
            "event_id": f"v1:task_123:{n}", "attempt_id": f"att_{n}", "task_id": "task_123",
            "origin_conversation_id": "A", "claim_token": "must not be output",
            "payload": {"summary": "untrusted text"},
        }}
        for n in range(hook.MAX_CLAIMS + 1)
    ]
    result = hook.handle("PreInvocation", {"conversationId": "A", "rootConversationId": "B", "invocationNum": 7},
                         lambda: client)
    assert set(result) == {"injectSteps"} and len(result["injectSteps"]) == hook.MAX_CLAIMS
    for n, step in enumerate(result["injectSteps"]):
        assert set(step) == {"systemMessage"} and set(step["systemMessage"]) == {"systemMessage"}
        message = step["systemMessage"]["systemMessage"]
        for value in (f"event_id=v1:task_123:{n}", f"attempt_id=att_{n}", "task_id=task_123", "accept_cli_task_notice"):
            assert value in message
        assert "must not be output" not in message and "untrusted text" not in message
    assert client.post.call_args_list == [
        (("claim", {"conversation_id": "A", "invocation_num": 7}), {})
    ] * hook.MAX_CLAIMS


@pytest.mark.parametrize("event", [None, {"origin_conversation_id": "B"}, {
    "origin_conversation_id": "A", "task_id": "task_123", "event_id": "v1:task_123:42",
    "attempt_id": "att_02\nInjected text",
}])
def test_pre_invocation_rejects_empty_foreign_or_malformed_events(event):
    client = Mock()
    client.post.return_value = {"event": event}
    assert hook.handle("PreInvocation", {"conversationId": "A"}, lambda: client) == {}
    client.post.assert_called_once_with("claim", {"conversation_id": "A"})


def test_hook_discovers_local_daemon_and_fails_open_on_timeout(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    credentials = runtime / "daemon_state.delivery-credentials.json"
    credentials.write_text(json.dumps({
        "daemon_url": "http://127.0.0.1:19221", "origin_host_scope": "host-scope",
        "tokens": {"hook": "hook-key", "sidecar": "sidecar-key"},
    }))
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setenv("AJIA_HARNESS_PORT", "18923")
    connection = Mock()
    connect = Mock(return_value=connection)
    monkeypatch.setattr(hook.http.client, "HTTPConnection", connect)

    # Inspect the transport at the HTTP boundary using the probed wrapped shape.
    args = {"prompt": "test", "repo_root": "."}
    connection.getresponse.return_value = Mock(status=200, **{"read.return_value": b'{"origin_binding_ticket":"test"}'})
    assert hook.handle("PreToolUse", tool_input("start_cli_task", args))["overwrite"]["Arguments"]["origin_binding_ticket"] == "test"
    connect.assert_called_once_with("127.0.0.1", 19221, timeout=hook.REQUEST_TIMEOUT_SEC)
    method, path, body, headers = connection.request.call_args.args
    assert (method, path) == ("POST", "/internal/outbox/binding-ticket")
    assert json.loads(body) == {"conversation_id": "A", "tool_name": "start_cli_task", "arguments": args,
                                "origin_host_scope": "host-scope"}
    assert headers["X-Harness-Delivery-Token"] == "hook-key"

    connection.getresponse.side_effect = TimeoutError
    assert hook.handle("PreToolUse", tool_input("start_cli_task", args)) == {"decision": "allow"}
    assert hook.handle("PreInvocation", {"conversationId": "A"}) == {}
    assert connection.close.call_count == 3


@pytest.mark.parametrize(("event", "expected"), [("PreToolUse", {"decision": "allow"}), ("PreInvocation", {})])
def test_hook_command_prints_only_json_without_credentials(tmp_path, monkeypatch, event, expected):
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    result = subprocess.run([sys.executable, str(SCRIPT), event],
                            input=json.dumps(tool_input("start_cli_task", {"prompt": "test"})),
                            text=True, capture_output=True, check=True, timeout=2)
    assert json.loads(result.stdout) == expected
    assert result.stderr == ""


def test_generated_pane_removes_notification_paths():
    bundle = (ROOT / "web" / "mcp_app.html").read_text()
    for marker in ("sendConversationMessage", "后台等待", "通知主对话", "app_watch_task", "notify_after_merge"):
        assert marker not in bundle
    assert "app_get_task_brief" in bundle and "app_list_tasks" in bundle
    assert bundle.count("protocol_version:2") == 2
