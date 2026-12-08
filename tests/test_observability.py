"""Socket-free coverage for CLI activity, usage ledgers and the bundled MCP App."""
from __future__ import annotations

import io
import json
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ajia_harness import cli_orchestrator
from ajia_harness import cli_spec
from ajia_harness import task_engine
from ajia_harness.cli_orchestrator import CliTaskDispatcher, WorktreeManager
from ajia_harness.cli_spec import extract_cli_activity, extract_cli_usage
from ajia_harness.task_engine import TaskEngine


@pytest.mark.parametrize(
    "event,kind,target",
    [
        ({"type": "item.started", "item": {"type": "command_execution", "command": "rg --files"}}, "command", "rg --files"),
        ({"type": "item.completed", "item": {"type": "file_change", "changes": [
            None, {"path": "src/app.py"}, {"path": "tests/test_app.py"},
        ]}}, "edit", "src/app.py"),
        ({"type": "item.completed", "item": {"type": "agent_message", "text": "正在检查结果"}}, "message", None),
        ({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "docs", "tool": "lookup"}}, "tool", "docs/lookup"),
        ({"type": "item.completed", "item": {"type": "web_search", "query": "docs"}}, "search", "docs"),
        ({"type": "item.completed", "item": {"type": "reasoning", "text": "internal"}}, "message", None),
        ({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Reading"}, {"type": "tool_use", "name": "Read", "input": {"file_path": "app.py"}},
        ]}}, "read", "app.py"),
        ({"type": "content_block_start", "content_block": {
            "type": "tool_use", "name": "Bash", "input": {"command": "git status"},
        }}, "command", "git status"),
        ({"type": "stream_event", "event": {"type": "content_block_start", "content_block": {
            "type": "text", "text": "继续验证",
        }}}, "message", None),
        ({"type": "tool_use", "name": "Write", "input": {"file_path": "new.txt"}}, "edit", "new.txt"),
        ({"type": "tool_use", "name": "MultiEdit", "input": {"file_path": "app.py"}}, "edit", "app.py"),
        ({"type": "tool_use", "name": "Grep", "input": {"pattern": "main"}}, "search", "main"),
        ({"type": "tool_use", "name": "Glob", "input": {"pattern": "**/*.py"}}, "search", "**/*.py"),
        ({"type": "tool_use", "name": "OtherTool", "input": []}, "tool", None),
    ],
)
def test_extract_cli_activity(event, kind, target):
    activity = extract_cli_activity(event)
    assert activity is not None
    summary = activity["summary"]
    assert activity == {"kind": kind, "summary": summary, "target": target, "phase": "coding"}
    assert summary and "internal" not in summary


@pytest.mark.parametrize("event", [
    {}, {"type": "thread.started"}, {"type": "turn.started"}, {"type": "item.started", "item": 12},
    {"type": "assistant", "message": {"content": [None, {"type": "text", "text": {}}]}},
    {"type": "content_block_start", "content_block": {"type": "tool_use", "name": ["Read"]}},
])
def test_extract_cli_activity_ignores_heartbeat_and_malformed_events(event):
    assert extract_cli_activity(event) is None


def test_activity_is_compact_and_identifies_review_messages():
    command = "one\n" + "字" * 300
    for event in (
        {"type": "item.started", "item": {"type": "command_execution", "command": command}},
        {"type": "tool_use", "name": "Bash", "input": {"command": command}},
    ):
        activity = extract_cli_activity(event)
        assert len(activity["summary"]) == 120
        assert "\n" not in activity["summary"]
        assert activity["summary"].endswith("…")
    assert extract_cli_activity(
        {"type": "item.completed", "item": {"type": "agent_message", "text": "审查通过"}}, reviewer=True,
    ) == {"kind": "review", "summary": "审查通过", "target": None, "phase": "reviewing"}


@pytest.mark.parametrize("event,expected", [
    ({"type": "turn.completed", "usage": {"input_tokens": 120, "cached_input_tokens": 90, "output_tokens": 8}},
     (120, 90, 8, None)),
    ({"type": "assistant", "message": {"usage": {
        "input_tokens": 20, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 5, "output_tokens": 9,
    }}}, (125, 100, 9, None)),
    ({"type": "result", "usage": {"input_tokens": 2, "cache_read_input_tokens": 3, "total_cost_usd": 0.12}},
     (5, 3, 0, 0.12)),
    ({"type": "result", "cost_usd": 0}, (0, 0, 0, 0.0)),
    ({"type": "result", "total_cost_usd": 0.15, "cost_usd": 1}, (0, 0, 0, 0.15)),
    ({"type": "turn.completed", "usage": {"input_tokens": -1, "cached_input_tokens": 5, "output_tokens": True}},
     (0, 5, 0, None)),
    ({"type": "result", "usage": {"input_tokens": "2", "output_tokens": 3.5}, "cost_usd": float("nan")}, None),
    ({"type": "result", "usage": [1], "total_cost_usd": float("inf")}, None),
    ({"type": "result", "cost_usd": 10**400}, None),
    ({"type": "result", "cost_usd": -1}, None),
    ({"type": "turn.started", "usage": {"input_tokens": 2}}, None),
    ({"type": "assistant", "message": {"usage": None}}, None),
])
def test_extract_cli_usage(event, expected):
    usage = extract_cli_usage(event)
    if expected is None:
        assert usage is None
    else:
        assert usage == dict(zip(("input_tokens", "cached_input_tokens", "output_tokens", "cost_usd"), expected))


def test_claude_result_with_cost_only_preserves_streamed_counts():
    stream = cli_spec.CliUsageStream()
    stream.record({"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 2, "output_tokens": 3}}})
    snapshot, replace = stream.record({"type": "result", "total_cost_usd": 0.03, "num_turns": 1})
    assert replace and snapshot == {
        "input_tokens": 2, "cached_input_tokens": 0, "output_tokens": 3, "turns": 1, "cost_usd": 0.03,
    }


def test_legacy_state_and_multiple_rounds(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    tid = engine.start_cli_task("test", str(tmp_path))["task_id"]
    legacy_id = engine.start_cli_task("legacy failed", str(tmp_path))["task_id"]
    engine.mark_cli_running(legacy_id)
    now += 4
    engine.fail_cli_task(legacy_id, "legacy failure")
    old_state = json.loads(state.read_text())
    for task in old_state["tasks"]:
        del task["live_activity"], task["usage"], task["approval_history"]
        for round_data in task["rounds"]:
            del round_data["usage"], round_data["duration_sec"], round_data["stage_finished_at"]
    state.write_text(json.dumps(old_state))

    engine = TaskEngine("test", state_file=state)
    legacy = engine.get_task(legacy_id)
    assert legacy["live_activity"] == {
        "phase": "failed", "phase_started_at": None, "current_action": None, "recent": [],
    }
    assert legacy["usage"]["total"]["cache_hit_rate"] is None
    assert legacy["rounds"][0]["usage"] == legacy["usage"]
    assert legacy["rounds"][0]["duration_sec"] == 4.0
    assert "stage_finished_at" not in legacy["rounds"][0]
    assert legacy["approval_history"] == []
    assert engine.get_task(tid)["live_activity"]["phase"] == "queued"

    now = 1010.0
    engine.record_cli_activity(tid, phase="creating_worktree", role="system",
                               activity={"kind": "command", "summary": "创建隔离工作区"})
    now += 2
    engine.mark_cli_running(tid)
    engine.record_cli_activity(tid, usage_delta={"input_tokens": 10, "cached_input_tokens": 14, "turns": 1},
                               duration_sec=2.5)
    engine.record_cli_activity(tid, phase="reviewing", role="reviewer",
                               usage_delta={"input_tokens": 0, "output_tokens": 4, "turns": 1}, duration_sec=1.5)
    assert engine.get_task(tid)["usage"]["coder"]["cache_hit_rate"] == 1.0
    assert engine.get_task(tid)["usage"]["reviewer"]["cache_hit_rate"] is None
    now += 8
    assert engine.auto_rework_cli_task(tid, "再试一次")[0]
    queued = engine.get_task(tid)
    assert queued["live_activity"]["phase"] == "queued"
    first = queued["rounds"][0]
    assert first["duration_sec"] == 10.0
    assert first["stage_finished_at"]["decision"] == first["finished_at"]
    assert first["usage"] == queued["usage"]
    assert first["usage"]["total"] == {
        "input_tokens": 10, "cached_input_tokens": 14, "output_tokens": 4,
        "cache_hit_rate": 1.0, "duration_sec": 4.0, "turns": 2,
    }

    now += 5
    engine.mark_cli_running(tid)
    engine.record_cli_activity(tid, usage_delta={"input_tokens": 30, "cached_input_tokens": 6, "turns": 1},
                               duration_sec=3.0)
    engine.record_cli_activity(tid, role="reviewer", duration_sec=4.0, usage_delta={
        "input_tokens": 10, "output_tokens": 3, "cost_usd": 0.25, "turns": 1,
    })
    in_progress = engine.get_task(tid)
    assert TaskEngine("test", state_file=state).get_task(tid) == in_progress
    assert in_progress["active_round_usage"]["total"]["input_tokens"] == 40
    assert in_progress["active_round_stage_finished_at"]["dispatch"] == first["finished_at"]
    now += 9
    ok, final = engine.complete_cli_task(tid)
    assert ok and final["live_activity"]["phase"] == "completed"
    assert final["rounds"][0] == first
    assert final["rounds"][1]["duration_sec"] == 9.0
    assert final["rounds"][1]["usage"]["total"]["cache_hit_rate"] == pytest.approx(0.15)
    assert final["rounds"][1]["usage"]["coder"]["duration_sec"] == 3.0
    assert final["rounds"][1]["usage"]["reviewer"]["duration_sec"] == 4.0
    assert final["usage"]["total"] == {
        "input_tokens": 50, "cached_input_tokens": 20, "output_tokens": 7, "cache_hit_rate": 0.4,
        "duration_sec": 11.0, "turns": 4, "cost_usd": 0.25,
    }
    assert TaskEngine("test", state_file=state).get_task(tid) == final


def test_active_round_stage_times_follow_process_and_event_completion(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    task = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")
    tid = task["task_id"]
    now += 10
    engine.record_cli_activity(tid, phase="creating_worktree", role="system")
    assert engine.get_task(tid)["active_round_stage_finished_at"] == {"dispatch": task["created_at"]}
    now += 10
    engine.mark_cli_running(tid)
    now += 10
    engine.record_cli_activity(tid, duration_sec=9.0, process_finished_at=now - 1)
    expected = {"dispatch": task["created_at"], "coder": now - 1}
    now += 1
    engine.record_cli_event(tid, "precheck_started", "start", phase="prechecking")
    for event, stage in (
        ("precheck_completed", "precheck"),
        ("commit_preflight_completed", "commit_preflight"),
        ("host_verify_completed", "verify"),
        ("commit_preflight_completed", "commit_preflight"),
    ):
        now += 2
        engine.record_cli_event(tid, event, "done")
        current = engine.get_task(tid)
        expected[stage] = current["events"][-1]["timestamp"]
        assert current["active_round_stage_finished_at"] == expected
    now += 5
    engine.record_cli_activity(tid, role="reviewer", duration_sec=3.0)
    expected["reviewer"] = now
    current = engine.get_task(tid)
    assert current["active_round_stage_finished_at"] == expected
    assert TaskEngine("test", state_file=state).get_task(tid) == current
    current["active_round_stage_finished_at"].clear()
    assert engine.get_task(tid)["active_round_stage_finished_at"] == expected

    now += 1
    ok, waiting = engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    assert "active_round_stage_finished_at" not in waiting
    assert waiting["rounds"][0]["stage_finished_at"] == expected
    assert TaskEngine("test", state_file=state).get_task(tid) == waiting


@pytest.mark.parametrize("decision,status,source,trusted", [
    ("approve", "approved", "test", True),
    ("submit_approve", "approved", "test", True),
    ("reject", "rejected", "test", True),
    ("rework", "rework", "coordinator", False),
    ("expire", "expired", None, False),
    ("expire_on_submit", "expired", None, False),
    ("rollback", "rework", "mcp_app_ui", False),
])
def test_approval_resolution_preserves_finished_round(tmp_path, monkeypatch, decision, status, source, trusted):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state, cli_approval_ttl_sec=10)
    tid = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")["task_id"]
    engine.mark_cli_running(tid)
    now += 5
    engine.record_cli_event(tid, "precheck_started", "start", phase="prechecking")
    now += 5
    ok, waiting = engine.set_cli_waiting_approval(
        tid, "edit", [], "", "", ai_review={"summary": "需要人工检查"},
    )
    assert ok
    first = waiting["rounds"][0]
    assert first["stage_finished_at"] == {"dispatch": 1000.0, "coder": 1005.0, "reviewer": now}
    aid = waiting["approval"]["approval_id"]

    engine = TaskEngine("test", state_file=state)
    now += 11 if decision.startswith("expire") else 3
    if decision == "approve":
        assert engine.finalize_cli_approval(tid, aid, source="test", trusted=True)[0]
    elif decision in {"submit_approve", "reject", "expire_on_submit"}:
        action = "approve" if decision == "submit_approve" else "reject"
        assert engine.submit_approval(tid, aid, action, source="test", trusted=True)[0] == (decision != "expire_on_submit")
    elif decision == "rework":
        assert engine.rework_cli_task(tid, "再试一次", aid)[0]
    elif decision == "rollback":
        assert engine.rollback_cli_task_for_rework(tid, 1, "回退后返工", checkpoint_ref="ref")[0]
    else:
        assert engine.advance_task(tid)[0]

    saved = TaskEngine("test", state_file=state).get_task(tid)
    assert saved["rounds"] == waiting["rounds"]
    assert saved["approval_history"] == [dict(
        approval_id=aid, round=1, status=status, resolved_at=now,
        resolution_source=source, trusted=trusted, created_at=waiting["approval"]["created_at"],
    )]
    if saved["approval"]:
        assert saved["approval"]["resolved_at"] == now
    if decision in {"rework", "rollback"}:
        requested_at = now
        now += 1
        engine.steer_task(tid, "补充说明")
        now += 4
        engine.mark_cli_running(tid)
        assert engine.get_task(tid)["active_round_stage_finished_at"] == {"dispatch": requested_at}


def test_rollback_approval_targets_the_restored_round(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    tid = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")["task_id"]
    engine.mark_cli_running(tid)
    now += 5
    assert engine.auto_rework_cli_task(tid, "再试一次")[0]
    engine.mark_cli_running(tid)
    now += 5
    ok, original = engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    previous = original["approval"]
    now += 5
    ok, waiting = engine.rollback_cli_task_for_approval(
        tid, 1, "edit", changed_files=[], diff_stat="", diff_preview="",
        snapshot=("base", "tree"), checkpoint_ref="ref",
    )
    assert ok
    assert waiting["rounds"] == original["rounds"]
    assert waiting["approval_history"] == [dict(
        approval_id=previous["approval_id"], round=2, status="superseded", resolved_at=now,
        resolution_source="mcp_app_ui", trusted=False, created_at=previous["created_at"],
    )]

    now += 5
    restored = waiting["approval"]
    assert engine.finalize_cli_approval(tid, restored["approval_id"], source="test", trusted=True)[0]
    saved = TaskEngine("test", state_file=state).get_task(tid)
    assert saved["rounds"] == original["rounds"]
    assert saved["approval_history"] == [*waiting["approval_history"], dict(
        approval_id=restored["approval_id"], round=1, status="approved", resolved_at=now,
        resolution_source="test", trusted=True, created_at=restored["created_at"],
    )]


def test_changed_approval_snapshot_supersedes_pending_approval(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    tid = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")["task_id"]
    engine.mark_cli_running(tid)
    request = (tid, "edit", ["example.txt"], "stat", "diff")
    ok, first = engine.set_cli_waiting_approval(*request, snapshot=("base", "tree"))
    assert ok

    now += 5
    ok, repeated = engine.set_cli_waiting_approval(*request, snapshot=["base", "tree"], merge_error="try again")
    assert ok and repeated["approval"] == first["approval"]
    assert repeated["merge_error"] == "try again"
    assert repeated["approval_history"] == []
    assert repeated["rounds"] == first["rounds"]

    now += 5
    ok, replaced = engine.set_cli_waiting_approval(*request, snapshot=("base", "updated_tree"))
    assert ok
    old_id = first["approval"]["approval_id"]
    new_id = replaced["approval"]["approval_id"]
    assert new_id != old_id
    assert replaced["approval"]["snapshot"] == ["base", "updated_tree"]
    assert replaced["rounds"] == first["rounds"]
    assert replaced["approval_history"] == [dict(
        approval_id=old_id, round=1, status="superseded", resolved_at=now,
        resolution_source="task_engine", trusted=False, created_at=first["approval"]["created_at"],
    )]
    restarted = TaskEngine("test", state_file=state)
    assert restarted.get_task(tid) == replaced
    assert not restarted.finalize_cli_approval(tid, old_id, source="test", trusted=True)[0]
    assert restarted.finalize_cli_approval(tid, new_id, source="test", trusted=True)[0]


@pytest.mark.parametrize("restore_first", [False, True])
def test_resume_supersedes_pending_approval_in_its_original_round(tmp_path, monkeypatch, restore_first):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    tid = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")["task_id"]
    assert engine.mark_cli_running(tid, worktree_path=str(tmp_path))[0]
    if restore_first:
        now += 5
        assert engine.auto_rework_cli_task(tid, "try again")[0]
        assert engine.mark_cli_running(tid)[0]
    now += 5
    ok, waiting = engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    if restore_first:
        now += 5
        ok, waiting = engine.rollback_cli_task_for_approval(
            tid, 1, "edit", changed_files=[], diff_stat="", diff_preview="",
            snapshot=("base", "tree"), checkpoint_ref="ref",
        )
        assert ok
        assert waiting["approval"]["checkpoint_round"] == 1

    assert engine.cancel_task(tid)[0]
    now += 5
    ok, resumed = engine.resume_cli_task(tid, "finish the task", source="mcp_app_ui")
    assert ok and resumed["status"] == "queued"
    assert resumed["rework_count"] == waiting["rework_count"] + 1
    assert resumed["approval"] is None
    assert resumed["rounds"] == waiting["rounds"]
    pending = waiting["approval"]
    assert resumed["approval_history"] == [*waiting["approval_history"], dict(
        approval_id=pending["approval_id"], round=1, status="superseded", resolved_at=now,
        resolution_source="mcp_app_ui", trusted=False, created_at=pending["created_at"],
    )]
    assert TaskEngine("test", state_file=state).get_task(tid) == resumed


def test_loading_invalid_approval_history_preserves_pending_task(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    tid = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")["task_id"]
    engine.mark_cli_running(tid)
    ok, first = engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    assert engine.rework_cli_task(tid, "try again", first["approval"]["approval_id"])[0]
    engine.mark_cli_running(tid)
    now += 5
    ok, waiting = engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    old_entry, = waiting["approval_history"]
    raw = json.loads(state.read_text())
    raw["tasks"][0]["approval_history"] = [
        {}, None, "invalid", {"approval_id": "id-only"}, old_entry,
        {**old_entry, "resolved_at": now},
        {**old_entry, "approval_id": "invalid-round", "round": True},
        {**old_entry, "approval_id": "invalid-status", "status": []},
        {**old_entry, "approval_id": "invalid-time", "resolved_at": "yesterday"},
        {**old_entry, "approval_id": "overflow-time", "resolved_at": 10**400},
    ]
    state.write_text(json.dumps(raw))

    restarted = TaskEngine("test", state_file=state)
    assert restarted.get_task(tid) == waiting
    aid = waiting["approval"]["approval_id"]
    now += 5
    ok, approved = restarted.finalize_cli_approval(tid, aid, source="test", trusted=True)
    assert ok and approved["status"] == "completed"
    assert approved["rounds"] == waiting["rounds"]
    assert approved["approval_history"] == [old_entry, dict(
        approval_id=aid, round=2, status="approved", resolved_at=now,
        resolution_source="test", trusted=True, created_at=waiting["approval"]["created_at"],
    )]
    assert TaskEngine("test", state_file=state).get_task(tid) == approved


def test_rework_then_approve_restored_round_keeps_each_decision(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    tid = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")["task_id"]
    engine.mark_cli_running(tid)
    now += 5
    ok, first = engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    first_id = first["approval"]["approval_id"]
    rework_at = now = 1010.0
    assert engine.rework_cli_task(tid, "再试一次", first_id, source="test", trusted=True)[0]
    engine.mark_cli_running(tid)
    now += 5
    ok, second = engine.set_cli_waiting_approval(tid, "edit", [], "", "")
    assert ok
    assert second["rounds"][0] == first["rounds"][0]

    superseded_at = now = 1020.0
    ok, restored = engine.rollback_cli_task_for_approval(
        tid, 1, "edit", changed_files=[], diff_stat="", diff_preview="",
        snapshot=("base", "tree"), checkpoint_ref="ref",
    )
    assert ok and restored["rounds"] == second["rounds"]
    approved_at = now = 1030.0
    restored_id = restored["approval"]["approval_id"]
    assert engine.finalize_cli_approval(tid, restored_id, source="test", trusted=True)[0]
    now += 5
    assert not engine.finalize_cli_approval(tid, restored_id, source="test", trusted=True)[0]

    expected = [
        (first_id, 1, "rework", rework_at),
        (second["approval"]["approval_id"], 2, "superseded", superseded_at),
        (restored_id, 1, "approved", approved_at),
    ]
    saved = TaskEngine("test", state_file=state).get_task(tid)
    assert saved["rounds"] == second["rounds"]
    assert [(a["approval_id"], a["round"], a["status"], a["resolved_at"]) for a in saved["approval_history"]] == expected
    assert saved["approval"]["resolved_at"] == approved_at
    view = engine.get_task(tid)
    assert view["approval_history"] == saved["approval_history"]
    view["approval_history"][0]["resolved_at"] = now
    assert engine.get_task(tid)["approval_history"] == saved["approval_history"]


def test_continued_and_auto_approved_decisions_are_recorded(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: now))
    state = tmp_path / "daemon_state.json"
    engine = TaskEngine("test", state_file=state)
    tid = engine.start_cli_task("test", str(tmp_path), sandbox="workspace-write")["task_id"]
    engine.mark_cli_running(tid)
    snapshot = ("base", "tree")
    ok, waiting = engine.set_cli_waiting_approval(
        tid, "edit", [], "", "", snapshot=snapshot, missing_gates=["ai_review"], review_gate_blocks=["path:example.txt"],
    )
    assert ok

    continued_at = now = 1005.0
    pending = waiting["approval"]
    assert engine.continue_cli_review(tid, pending["approval_id"], "test", True, snapshot)[0]
    engine.mark_cli_running(tid)
    now += 5
    assert engine.finalize_ai_auto_approval(tid, "edit", [], "", "", {"verdict": "approve"})[0]

    saved = TaskEngine("test", state_file=state).get_task(tid)
    auto = saved["approval"]
    assert auto["approval_id"] != pending["approval_id"]
    assert saved["approval_history"] == [
        dict(approval_id=pending["approval_id"], round=1, status="continued", resolved_at=continued_at,
             resolution_source="test", trusted=True, created_at=pending["created_at"]),
        dict(approval_id=auto["approval_id"], round=1, status="approved", resolved_at=now,
             resolution_source="ai_policy_gate", trusted=True, created_at=now),
    ]


def test_activity_bound_and_cancellation_settles_elapsed_time(monkeypatch):
    monkeypatch.setattr(task_engine, "time", SimpleNamespace(time=lambda: 200.0, monotonic=lambda: 30.0))
    engine = TaskEngine("test")
    tid = engine.start_cli_task("test", ".")["task_id"]
    engine.mark_cli_running(tid)
    engine.record_cli_activity(tid, process_started_at=27.5)

    def record(i):
        return engine.record_cli_activity(tid, activity={"kind": "read", "summary": f"读取 {i}"})

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(record, range(30)))
    active = engine.get_task(tid)["live_activity"]
    assert [item["seq"] for item in active["recent"]] == list(range(11, 31))
    assert active["current_action"] == active["recent"][-1]["summary"]
    active["recent"].clear()
    assert len(engine.get_task(tid)["live_activity"]["recent"]) == 20

    ok, cancelled = engine.cancel_task(tid)
    assert ok and cancelled["live_activity"]["phase"] == "cancelled"
    assert cancelled["rounds"][0]["usage"]["coder"]["duration_sec"] == 2.5
    assert cancelled["rounds"][0]["stage_finished_at"] == {"dispatch": 200.0, "reviewer": 200.0, "decision": 200.0}
    assert not engine.record_cli_activity(tid, duration_sec=4.0)
    assert engine.get_task(tid) == cancelled


def test_dispatcher_live_phases_and_streamed_tokens(tmp_path, monkeypatch):
    engine = TaskEngine("test")
    roles_file = tmp_path / "roles.json"
    roles_file.write_text('{"roles": {"reviewer": {"agent": "codex"}}}')
    monkeypatch.setenv("CLI_ROLES_FILE", str(roles_file))
    task = engine.start_cli_task("test", str(tmp_path), agent="claude", sandbox="workspace-write", auto_review=True)
    tid = task["task_id"]
    seen = {}
    changes = {
        "has_changes": True, "changed_files": ["app.txt"], "diff_stat": "app.txt | 1 +",
        "diff_preview": "", "snapshot": ("base", "tree"),
    }

    def create(*args):
        seen["worktree"] = engine.get_task(tid)
        return tmp_path / "worktree", "task/branch", "main", "base"

    def verify(*args, **kwargs):
        seen["verify"] = engine.get_task(tid)
        return {"all_passed": True, "passed_count": 1, "total": 1, "results": []}

    def assistant(message_id, usage, kind, **content):
        return {"type": "assistant", "session_id": "coder-thread", "message": {
            "id": message_id, "usage": usage, "content": [{"type": kind, **content}],
        }}

    coder_events = [
        ("malformed", None),
        ("read", assistant("msg1", {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 4},
                           "tool_use", name="Read", input={"file_path": "app.txt"})),
        ("edit", assistant("msg1", {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 6},
                           "tool_use", name="Edit", input={"file_path": "app.txt"})),
        ("message", assistant("msg2", {"input_tokens": 20, "output_tokens": 12}, "text", text="修改完成")),
        ("coder_result", {"type": "result", "usage": {"input_tokens": 25, "cache_read_input_tokens": 90,
                                                     "cache_creation_input_tokens": 15, "output_tokens": 19},
                          "num_turns": 3, "total_cost_usd": 0.12, "result": "修改完成"}),
    ]
    reviewer_events = [
        ("review_command", {"type": "item.started", "item": {"type": "command_execution", "command": "git diff"}}),
        ("review_message", {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({
            "verdict": "escalate", "risk_level": "medium", "tests_passed": True, "summary": "请求人工批准",
            "rework_instruction": "", "escalation_reason": "需要复核",
        })}}),
        ("review_result", {"type": "turn.completed", "usage": {
            "input_tokens": 50, "cached_input_tokens": 40, "output_tokens": 10,
        }}),
    ]

    class MockProcess:
        pid = 12345

        def __init__(self, cmd, **kwargs):
            self.stderr = io.StringIO()
            self.stdout = self.events(coder_events if "--output-format" in cmd else reviewer_events)

        @staticmethod
        def events(events):
            for key, event in events:
                yield json.dumps(event) + "\n"
                seen[key] = engine.get_task(tid)

        def wait(self):
            return 0

    monkeypatch.setattr(WorktreeManager, "create", create)
    monkeypatch.setattr(WorktreeManager, "inspect_changes", lambda *args, **kwargs: changes)
    monkeypatch.setattr(cli_orchestrator, "resolve_verify_commands", lambda *args: [["verify"]])
    monkeypatch.setattr(cli_orchestrator, "run_host_verifications", verify)
    ticks = iter((20.0, 22.25, 30.0, 31.75))
    monkeypatch.setattr(cli_orchestrator, "time", SimpleNamespace(monotonic=lambda: next(ticks), time=time.time))
    monkeypatch.setattr(cli_spec, "subprocess", SimpleNamespace(Popen=MockProcess, DEVNULL=-3, PIPE=-1))

    dispatcher = CliTaskDispatcher(engine)
    try:
        assert dispatcher.poll_and_dispatch() == 1
        ok, result = engine.wait_for_task(tid, timeout_sec=3)
        assert ok and not result["timed_out"]
    finally:
        dispatcher.shutdown()

    final = result["task"]
    assert final["status"] == "waiting_for_approval"
    assert final["ai_review"]["escalation_reason"] == "需要复核"
    assert final["live_activity"]["phase"] == "waiting_for_approval"
    assert final["thread_id"] == "coder-thread"
    assert seen["malformed"]["events"][-1]["data"]["event_type"] == "raw_line"
    for milestone, phase, kind, source in (
        ("worktree", "creating_worktree", "command", "system"),
        ("read", "coding", "read", "coder"),
        ("edit", "coding", "edit", "coder"),
        ("verify", "verifying", "command", "system"),
        ("review_command", "reviewing", "command", "reviewer"),
        ("review_message", "reviewing", "review", "reviewer"),
    ):
        activity = seen[milestone]["live_activity"]
        assert activity["phase"] == phase
        assert activity["phase_started_at"] <= activity["recent"][-1]["ts"]
        assert activity["recent"][-1]["kind"] == kind
        assert activity["recent"][-1]["source"] == source
        assert activity["current_action"] == activity["recent"][-1]["summary"]
    assert seen["read"]["live_activity"]["phase_started_at"] == seen["edit"]["live_activity"]["phase_started_at"]
    assert seen["edit"]["usage"]["coder"]["input_tokens"] == 100
    assert seen["message"]["usage"]["coder"]["output_tokens"] == 18
    assert seen["coder_result"]["usage"]["coder"]["input_tokens"] == 130
    assert seen["review_message"]["live_activity"]["current_action"] == "请求人工批准"
    assert final["usage"]["coder"]["duration_sec"] == 2.25
    assert final["usage"]["reviewer"]["duration_sec"] == 1.75
    assert final["usage"]["reviewer"]["cache_hit_rate"] == 0.8
    assert final["usage"]["total"] == {
        "input_tokens": 180, "cached_input_tokens": 130, "output_tokens": 29,
        "cache_hit_rate": pytest.approx(130 / 180), "duration_sec": 4.0, "turns": 4, "cost_usd": 0.12,
    }
    assert final["rounds"][0]["usage"] == final["usage"]
    stages = final["rounds"][0]["stage_finished_at"]
    verify_finished = next(event for event in final["events"] if event["event_type"] == "host_verify_completed")
    assert stages["dispatch"] == task["created_at"]
    assert stages["coder"] <= seen["verify"]["live_activity"]["phase_started_at"]
    assert stages["verify"] == verify_finished["timestamp"]
    assert verify_finished["timestamp"] <= stages["reviewer"] <= final["rounds"][0]["finished_at"]
    assert "decision" not in stages


def test_dispatcher_read_only_records_reviewer_without_coder(tmp_path, monkeypatch):
    engine = TaskEngine("test")
    task = engine.start_cli_task("review", str(tmp_path), role="reviewer", sandbox="read-only")
    tid = task["task_id"]

    def run(*args, on_event, **kwargs):
        on_event(1, {"type": "thread.started"}, "", "review-thread", None)
        return "审查完成"

    monkeypatch.setattr(cli_spec, "run_cli_subprocess", run)
    dispatcher = CliTaskDispatcher(engine)
    try:
        dispatcher._run_task(tid)
    finally:
        dispatcher.shutdown()
    result = engine.get_task(tid)
    assert result["status"] == "completed"
    assert result["thread_id"] == "review-thread"
    assert result["final_message"] == "审查完成"
    finished = result["rounds"][0]
    stages = finished["stage_finished_at"]
    assert set(stages) == {"dispatch", "reviewer", "decision"}
    assert stages["dispatch"] == task["created_at"]
    assert finished["started_at"] <= stages["reviewer"] <= stages["decision"] == finished["finished_at"]


def test_mcp_app_bundle_contains_observability_without_external_assets():
    bundle = ROOT / "web" / "mcp_app.html"
    html = bundle.read_text(encoding="utf-8")
    assert bundle.stat().st_size < 10 * 1024 * 1024
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    for marker in (
        "实时活动流", "宿主机验证中", "live-event-list", "data-phase-started-at",
        "cache_hit_rate", "active_round_usage", "usage-ledger", "cost_usd",
    ):
        assert marker in script or json.dumps(marker)[1:-1].lower() in script.lower()
    assert not re.search(r"<(?:script|link)[^>]*\s(?:src|href)\s*=|@import", html)
    # Only the guarded locale preference helper in i18n.ts may touch localStorage.
    storage_files = [
        p.relative_to(ROOT).as_posix()
        for p in sorted((ROOT / "mcp_app" / "src").rglob("*.ts"))
        if "localStorage" in p.read_text(encoding="utf-8")
    ]
    assert storage_files == ["mcp_app/src/i18n.ts"]
