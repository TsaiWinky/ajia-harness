"""Configuration and in-memory entry point tests for disabling CLI agents and roles."""

import json
from contextlib import asynccontextmanager
from unittest.mock import Mock
from urllib.parse import urlsplit

import anyio
import pytest
from mcp import ClientSession

from test_approval_api import in_memory_requests
from ajia_harness import daemon, server
from ajia_harness.cli_spec import cli_roles_payload, load_roles, resolve_cli_spec
from ajia_harness.model_view import summarize_tool_result
from ajia_harness.paths import BASE_DIR
from ajia_harness.review_policy import load_review_policy, resolve_verify_commands
from ajia_harness.task_engine import TaskEngine


@pytest.fixture
def plugin_config(tmp_path, monkeypatch):
    monkeypatch.setenv("AJIA_HARNESS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CLI_ROLES_FILE", raising=False)
    monkeypatch.delenv("AJIA_HARNESS_DISABLED_AGENTS", raising=False)
    return tmp_path / "agents.json"


@pytest.mark.parametrize("flag", [{"enabled": False}, {"disabled": True}])
def test_agent_only_plugin_config_inherits_roles_and_policy(plugin_config, flag):
    bundled = BASE_DIR / "agents.json"
    root = str(plugin_config.parent)
    assert resolve_cli_spec("edit", root, role="claude_coder", roles_file=bundled)[0]
    plugin_config.write_text(json.dumps({"agents": {"claude": flag}}))
    assert load_roles() == load_roles(bundled)
    for options in ({"role": "claude_coder"}, {"agent": "claude"},
                    {"role": "claude_coder", "agent": "codex"}, {"role": "coder", "agent": "claude"}):
        assert resolve_cli_spec("edit", root, **options) == (False, "Agent 'claude' is disabled")
    ok, spec = resolve_cli_spec("edit", root, role="coder")
    assert ok and spec["review_policy"] == load_review_policy(bundled)


@pytest.mark.parametrize("agents", [{}, {"agents": {"claude": {"enabled": False}}}])
def test_partial_plugin_review_policy_inherits_bundled_defaults(plugin_config, agents):
    repo = str(plugin_config.parent)
    commands = [["pytest", "-q"]]
    plugin_config.write_text(json.dumps({
        **agents, "review_policy": {"repo_verify_commands": {repo: commands}},
    }))

    payload = cli_roles_payload(full=True)
    assert payload["roles"] == load_roles(BASE_DIR / "agents.json")
    if agents:
        assert payload["agents"]["claude"] == {"enabled": False}
        assert payload["disabled_agents"] == ["claude"]
        assert resolve_cli_spec("edit", repo, role="claude_coder") == (False, "Agent 'claude' is disabled")

    ok, spec = resolve_cli_spec("edit", repo, role="coder", verify_commands=commands)
    assert ok, spec
    for policy in (payload["review_policy"], spec["review_policy"]):
        assert policy["max_diff_lines"] == 800
        assert "ajia_harness/" in policy["protected_paths"]
        assert policy["repo_verify_commands"][repo] == commands
        assert resolve_verify_commands(policy, repo, role="coder") == commands


def test_repo_prechecks_only_plugin_config_inherits_roles(plugin_config):
    plugin_config.write_text(json.dumps({"repo_prechecks": {str(plugin_config.parent): []}}))

    assert load_roles() == load_roles(BASE_DIR / "agents.json")


@pytest.mark.parametrize("flag", [{"enabled": False}, {"disabled": True}])
def test_disabled_role_rejects_dispatch_but_keeps_its_agent_available(plugin_config, flag):
    plugin_config.write_text(json.dumps({"roles": {"local_edit": {"agent": "codex", **flag}}}))
    root = str(plugin_config.parent)
    assert resolve_cli_spec("edit", root, role="local_edit") == (False, "Role 'local_edit' is disabled")
    assert resolve_cli_spec("inspect", root, agent="codex")[0]


def test_environment_disables_agents_in_union_with_config(plugin_config, monkeypatch):
    plugin_config.write_text(json.dumps({"agents": {"claude": {"disabled": True}, "codex": {"enabled": True}}}))
    monkeypatch.setenv("AJIA_HARNESS_DISABLED_AGENTS", " , codex , codex, ")
    root = str(plugin_config.parent)
    assert resolve_cli_spec("edit", root, role="coder") == (False, "Agent 'codex' is disabled")
    assert resolve_cli_spec("edit", root, role="claude_coder") == (False, "Agent 'claude' is disabled")
    assert resolve_cli_spec("inspect", root) == (False, "Agent 'codex' is disabled")
    state = daemon.DaemonState(TaskEngine("test", plugin_config.parent / "state.json"), Mock(), Mock(), "127.0.0.1", 18923)
    code, _, raw = in_memory_requests(state)("GET", "/roles")
    assert code == 200
    payload = json.loads(raw)
    assert payload["roles"] == {} and payload["disabled_agents"] == ["claude", "codex"]
    assert payload["review_policy"] == load_review_policy(BASE_DIR / "agents.json")


@pytest.mark.parametrize("mode", ["a", "b"])
def test_list_cli_roles_and_rejected_dispatch_in_memory(plugin_config, monkeypatch, mode):
    config = {"agents": {"claude": {"enabled": False}}, "roles": {
        "coder": {"agent": "codex", "prompt_prefix": "Edit carefully."},
        "claude_coder": {"agent": "claude"},
        "local_edit": {"disabled": True},
    }}
    plugin_config.write_text(json.dumps(config))
    engine = TaskEngine("test", plugin_config.parent / "state.json")
    dispatcher = Mock()
    state = daemon.DaemonState(engine, dispatcher, Mock(), "127.0.0.1", 18923)
    request = in_memory_requests(state)

    def http(method, url, payload=None):
        parsed = urlsplit(url)
        path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        code, _, raw = request(method, path, json.dumps(payload).encode() if payload else b"")
        return code, json.loads(raw)

    async def run_sync(function, *args):
        return function(*args)

    monkeypatch.setattr(server, "_http_json", http)
    monkeypatch.setattr(server.anyio.to_thread, "run_sync", run_sync)
    monkeypatch.setattr(server, "TaskEngine", lambda **_: engine)
    monkeypatch.setattr(server, "CliTaskDispatcher", lambda **_: dispatcher)
    monkeypatch.setattr(server.signal, "signal", Mock())

    async def run():
        client_write, server_read = anyio.create_memory_object_stream(10)
        server_write, client_read = anyio.create_memory_object_stream(10)

        @asynccontextmanager
        async def stdio_streams():
            yield server_read, server_write

        monkeypatch.setattr(server, "stdio_server", stdio_streams)
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(server.run_server, mode, server.DEFAULT_DAEMON_URL, plugin_config.parent)
                async with client_write, client_read, ClientSession(client_read, client_write) as session:
                    await session.initialize()
                    summary_result = await session.call_tool("list_cli_roles", {})
                    full_result = await session.call_tool("list_cli_roles", {"detail": "full"})
                    assert not summary_result.is_error and not full_result.is_error
                    summary = json.loads(summary_result.content[0].text)
                    full = json.loads(full_result.content[0].text)
                    assert set(summary["roles"]) == {"coder", "researcher", "reviewer"}
                    assert summary["roles"]["coder"] == {"agent": "codex"}
                    assert summary["disabled_agents"] == full["disabled_agents"] == ["claude"]
                    assert full["agents"] == {"codex": {"enabled": True}, **config["agents"]}
                    for name, preset in config["roles"].items():
                        assert full["roles"][name] == preset
                    assert summarize_tool_result("list_cli_roles", full)["roles"] == summary["roles"]
                    assert "preflight" not in summary and "preflight" not in full
                    preview_result = await session.call_tool("list_cli_roles", {
                        "role": "claude_coder", "repo_root": str(plugin_config.parent),
                    })
                    assert not preview_result.is_error
                    preview = json.loads(preview_result.content[0].text)
                    assert preview["roles"] == summary["roles"]
                    assert preview["preflight"]["can_dispatch"] is False
                    assert preview["preflight"]["issues"][0]["code"] == "role_unavailable"
                    assert "Edit carefully." not in preview_result.content[0].text
                    for args, error in [({"agent": "claude"}, "Agent 'claude' is disabled"),
                                        ({"role": "local_edit"}, "Role 'local_edit' is disabled")]:
                        rejected = await session.call_tool("start_cli_task", {"prompt": "edit", **args})
                        assert rejected.is_error and json.loads(rejected.content[0].text)["error"] == error

    anyio.run(run)
    assert engine.list_tasks() == []
    if mode == "b":
        dispatcher.poll_and_dispatch.assert_not_called()
