"""Cross-file contracts of the shipped plugin. Never load a developer's plugin data."""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from ajia_harness import __version__, cli_spec, review_policy, server
from ajia_harness.task_engine import CLI_START_ARGUMENTS


ROOT = Path(__file__).resolve().parents[1]
README = ("README.md", "README.en.md")
ROLE_MODES = {
    "researcher": ("codex", "read-only"),
    "reviewer": ("codex", "read-only"),
    "coder": ("codex", "workspace-write"),
    "claude_coder": ("claude", "workspace-write"),
}


def read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def distinct_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate configuration key {key!r}")
        result[key] = value
    return result


def config(name):
    return json.loads(read(name), object_pairs_hook=distinct_fields)


def test_plugin_and_distribution_metadata_agree():
    plugin = config("plugin.json")
    project = tomllib.loads(read("pyproject.toml"))["project"]
    assert plugin["version"] == project["version"] == __version__
    assert plugin["name"] == project["name"]
    assert plugin["repository"] == project["urls"]["Repository"]
    assert (ROOT / plugin["logo"]).is_file()
    launcher = config("mcp_config.json")["mcpServers"][plugin["name"]]
    assert launcher["command"] == "bash" and "--cli-only" in launcher["args"]
    assert launcher["args"][0] == "${PLUGIN_ROOT}/scripts/start-mcp.sh"
    assert (ROOT / "scripts/start-mcp.sh").is_file()


def test_production_tool_visibility_and_instructions():
    tools = server.build_tools(cli_only=True)
    visible = set()
    for tool in tools:
        assert tool.name in server.TOOL_HANDLERS
        visibility = (tool.meta or {}).get("ui", {}).get("visibility")
        if tool.name.startswith("app_"):
            assert visibility == ["app"], tool.name
        else:
            assert visibility is None or "model" in visibility, tool.name
            visible.add(tool.name)
    assert visible and visible.isdisjoint({"steer_cli_task", "cancel_cli_task"})
    for path in ("rules/AGENTS.md", "skills/ajia-harness/SKILL.md", *README, "docs/install-antigravity.md"):
        references = set(re.findall(r"\b(?:\w+_cli_\w+|open_harness_ui|app_\w+)\b", read(path)))
        assert not references - visible, f"{path} references unavailable tools: {references - visible}"
        if path.startswith(("rules/", "skills/")):
            assert visible == references, f"Update the production tool list in {path}"


def test_mcp_schemas_and_dispatch_preflight_parity():
    schemas = {t.name: t.input_schema for t in server.build_tools()}
    for name, schema in schemas.items():
        Draft202012Validator.check_schema(schema)
        assert set(schema.get("required", ())) <= schema["properties"].keys(), name
        for key, field in schema["properties"].items():
            if "default" in field:
                Draft202012Validator(field).validate(field["default"])
    start = schemas["start_cli_task"]["properties"]
    preview = schemas["list_cli_roles"]["properties"]
    public = set(CLI_START_ARGUMENTS) - {"max_runtime_sec"}
    assert set(start) == public | {"detail", "origin_conversation_id", "origin_binding_ticket"}
    assert set(preview) == (public - {"prompt"}) | {"detail", "check_auth"}
    for name in public - {"prompt"}:
        assert preview[name] == {k: v for k, v in start[name].items() if k != "default"}, name
    assert not schemas["list_cli_roles"].get("required")


def test_readme_examples_match_both_languages_and_mcp(monkeypatch):
    monkeypatch.setenv("CLI_ROLES_FILE", str(ROOT / "agents.json"))
    monkeypatch.delenv("AJIA_HARNESS_DISABLED_AGENTS", raising=False)
    schemas = {t.name: t.input_schema for t in server.build_tools(cli_only=True)}
    examples = []
    for path in README:
        inputs = []
        for block in re.findall(r"^```json\s*\n(.*?)^```", read(path), re.M | re.S):
            args = json.loads(block, object_pairs_hook=distinct_fields)
            name = "start_cli_task" if "prompt" in args else "list_cli_roles"
            schema = schemas[name]
            assert not args.keys() - schema["properties"].keys(), (path, name)
            Draft202012Validator(schema).validate(args)
            assert args.get("repo_root") and args.get("role")
            cli_spec.cli_task_options({"prompt": "preview", **args})
            inputs.append((name, {k: v for k, v in args.items() if k != "prompt"}))
        assert {n for n, _ in inputs} == {"start_cli_task", "list_cli_roles"}, path
        examples.append(inputs)
    assert examples[0] == examples[1]


@pytest.mark.parametrize("filename", ["agents.json", "agents.example.json"])
def test_shipped_roles_and_review_settings(filename, monkeypatch):
    monkeypatch.delenv("AJIA_HARNESS_DISABLED_AGENTS", raising=False)
    path = ROOT / filename
    raw = config(filename)
    assert set(raw) <= {"agents", "roles", "review_policy", "repo_prechecks"}
    assert set(raw["roles"]) == set(ROLE_MODES)
    for agent, entry in raw.get("agents", {}).items():
        assert agent in {"claude", "codex"} and entry == {"enabled": True}
    for role, (agent, mode) in ROLE_MODES.items():
        preset = raw["roles"][role]
        assert set(preset) <= {
            "agent", "model", "sandbox", "allow_sandbox_override", "effort", "timeout_sec",
            "prompt_prefix", "auto_review", "review_policy",
        }, role
        assert (preset["agent"], preset["sandbox"]) == (agent, mode)
        ok, spec = cli_spec.resolve_cli_spec("check", str(ROOT), role=role, roles_file=path)
        assert ok, (filename, role)
        assert (spec["agent"], spec["sandbox"]) == (agent, mode)
        if mode == "read-only":
            assert preset["allow_sandbox_override"] is False
            assert not cli_spec.resolve_cli_spec(
                "check", str(ROOT), role=role, roles_file=path, sandbox="workspace-write",
            )[0]
        else:
            assert preset["auto_review"] is True and spec["auto_review"] is True

    defaults = review_policy.DEFAULT_REVIEW_POLICY
    configured = raw["review_policy"]
    assert not configured.keys() - defaults.keys(), filename
    for key, value in configured.items():
        if defaults[key] is not None:
            assert type(value) is type(defaults[key]), (filename, key)
    policy = review_policy.load_review_policy(path)
    assert policy["enabled"] is True and policy["require_tests_passed"] is True
    assert policy["allow_deletions"] is False and policy["verify_timeout_sec"] > 0
    assert ROLE_MODES[policy["reviewer_role"]] == ("codex", "read-only")
    assert set(defaults["protected_paths"]) <= set(policy["protected_paths"])
    for repo, commands in configured["repo_verify_commands"].items():
        assert repo != "*" and commands
        assert all(isinstance(cmd, list) and cmd and all(isinstance(arg, str) and arg for arg in cmd)
                   for cmd in commands), "Ship verification examples as argv arrays"
        assert review_policy.resolve_verify_commands(policy, repo, roles_file=path) == commands
        assert review_policy.authorize_verify_commands(commands, repo, roles_file=path)[0]
        assert not review_policy.authorize_verify_commands(commands, str(ROOT / "unrelated"), roles_file=path)[0]
    for repo, rules in raw["repo_prechecks"].items():
        for rule in rules:
            assert set(rule) <= {"name", "match", "command", "timeout_sec", "on_fail"}
        assert len(review_policy.load_trusted_prechecks(repo, roles_file=path)) == len(rules)
