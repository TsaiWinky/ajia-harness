"""Exercise the Sidecar against the daemon handler without a TCP listener."""

import importlib.util
import io
import json
from pathlib import Path
import signal
import subprocess
from unittest.mock import Mock

import pytest

from test_hook_scripts import hook, tool_input
from test_outbox_delivery import Clock, Harness, NOTICE_STATUS
from ajia_harness import daemon
from ajia_harness.task_engine import OUTBOX_LEASE_SEC


ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = ROOT / "sidecars" / "conversation-delivery"
SPEC = importlib.util.spec_from_file_location("conversation_delivery_sidecar", SIDECAR_DIR / "deliver.py")
deliver = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deliver)

PRIVATE_PROMPT = "private user prompt"
PRIVATE_INSTRUCTION = "private rework instruction"


class SidecarHarness(Harness):
    def __init__(self, root):
        self.root = root
        self.path = root / "runtime" / "daemon_state.json"
        self.path.parent.mkdir()
        self.clock = Clock()
        self.events = Mock()
        self.calls = []
        self.after_response = Mock()
        self.run = Mock(side_effect=self.agentapi)
        self.restart()
        self.publish_credentials()

    def publish_credentials(self, **overrides):
        daemon._atomic_write_file(self.path.with_suffix(".delivery-credentials.json"), json.dumps({
            "origin_host_scope": self.state.origin_host_scope,
            "daemon_url": self.state.base_url,
            "tokens": self.state.delivery_tokens,
            **overrides,
        }), mode=0o600)

    def sidecar(self, **env):
        return deliver.Sidecar({"PLUGIN_DATA": str(self.root), **env}, run=self.run)

    def completed_task(self):
        task_id = self.start(conversation="A", prompt=PRIVATE_PROMPT)
        assert self.engine.complete_cli_task(task_id)[0]
        return task_id

    def agentapi(self, argv, *, timeout, check, stdin, stdout, stderr):
        assert check is False and stdin == stdout == stderr == subprocess.DEVNULL
        assert argv[0] == "agentapi"
        self.calls.append(argv[1])
        expected = deliver.METADATA_TIMEOUT_SEC if argv[1] == "get-conversation-metadata" else deliver.SEND_TIMEOUT_SEC
        assert timeout == expected < OUTBOX_LEASE_SEC
        return subprocess.CompletedProcess(argv, 0)

    def connect(self, host, port, *, timeout):
        assert (host, port) == (self.state.host, self.state.port)
        assert 0 < timeout < OUTBOX_LEASE_SEC

        def request(method, path, body, headers):
            assert method == "POST" and headers["Content-Type"] == "application/json"
            action = path.removeprefix(daemon.OUTBOX_PREFIX)
            payload = json.loads(body)
            assert payload["origin_host_scope"] == self.state.origin_host_scope
            status, result = self.post(path, payload, headers)
            self.calls.append((action, payload, headers[daemon.DELIVERY_TOKEN_HEADER], status))
            self.after_response(action, status, result)
            response = io.BytesIO(json.dumps(result).encode())
            response.status = status
            connection.getresponse.return_value = response

        connection = Mock(request=request)
        return connection

    def hook_client(self):
        client = Mock()

        def post(action, request):
            code, result = self.delivery(action, request)
            return result if code == 200 else {}

        client.post.side_effect = post
        return client

    def accept_as_a(self, event):
        ids = {key: event[key] for key in ("event_id", "attempt_id")}
        wrapped = hook.handle("PreToolUse", tool_input("accept_cli_task_notice", ids), self.hook_client)
        ticket = wrapped["overwrite"]["Arguments"]["notice_receipt_ticket"]
        request = self.notice(event, attempt_id=event["attempt_id"], notice_receipt_ticket=ticket)
        code, body = self.post(daemon.OUTBOX_PREFIX + "accept-notice", request)
        assert code == 200
        return body["receipt"]


@pytest.fixture
def local(tmp_path, monkeypatch):
    harness = SidecarHarness(tmp_path)
    monkeypatch.setattr(deliver.http.client, "HTTPConnection", harness.connect)
    return harness


def test_sidecar_registration_and_paths(tmp_path):
    config = json.loads((SIDECAR_DIR / "sidecar.json").read_text())
    plugin = json.loads((ROOT / "plugin.json").read_text())
    assert f"{plugin['name']}/{SIDECAR_DIR.name}" == "ajia-harness/conversation-delivery"
    assert config == {"command": "bash", "args": ["../../scripts/run-python.sh", "deliver.py"],
                      "restart_policy": "on-failure"}
    assert all((SIDECAR_DIR / path).is_file() for path in config["args"])
    assert deliver.state_path({}) == ROOT / "runtime" / "daemon_state.json"
    assert deliver.state_path({"AJIA_HARNESS_DATA_DIR": str(tmp_path)}) == tmp_path / "runtime" / "daemon_state.json"
    assert deliver.state_path({"PLUGIN_DATA": str(tmp_path), "AJIA_HARNESS_DATA_DIR": "/other"}) == (
        tmp_path / "runtime" / "daemon_state.json"
    )


@pytest.mark.parametrize(("env", "flags"), [
    ({}, ["--title=Ajia Harness · 已完成"]),
    ({"AJIA_HARNESS_SIDECAR_SEND_MODE": "as-user"}, ["--as-user"]),
    ({"AJIA_HARNESS_SIDECAR_SEND_MODE": "as-user", "AJIA_HARNESS_SIDECAR_MODEL": "my-model"},
     ["--as-user", "--model=my-model"]),
    ({"AJIA_HARNESS_SIDECAR_SEND_MODE": "agent", "AJIA_HARNESS_SIDECAR_MODEL": "unused"},
     ["--title=Ajia Harness · 已完成"]),
])
def test_enqueue_holds_lease_until_a_accepts(local, capsys, env, flags):
    task_id = local.completed_task()

    def add_untrusted_fields(action, status, result):
        if action == "claim" and result.get("event"):
            result["event"].update(prompt=PRIVATE_PROMPT, instruction=PRIVATE_INSTRUCTION)
            result["event"]["payload"]["instruction"] = PRIVATE_INSTRUCTION
            result["event"]["payload"]["notice_card"]["status_label"] = PRIVATE_INSTRUCTION

    local.after_response.side_effect = add_untrusted_fields
    sidecar = local.sidecar(**env)
    assert sidecar.poll_once()
    claim, preflight, send = local.calls
    token = local.state.delivery_tokens["sidecar"]
    assert claim == ("claim", {"origin_host_scope": local.state.origin_host_scope}, token, 200)
    assert (preflight, send) == ("get-conversation-metadata", "send-message")
    metadata, sent = [call.args[0] for call in local.run.call_args_list]
    assert metadata == ["agentapi", "get-conversation-metadata", "A"]
    assert sent[:-1] == ["agentapi", "send-message", *flags, "A"]

    entry, = local.entries(task_id)
    event_id, attempt_id = entry["event_id"], entry["attempt_id"]
    assert entry["state"] == "claimed" and entry["receipt"] is None
    assert entry["lease_expires_at"] == local.clock.now + OUTBOX_LEASE_SEC
    assert sent[-1] == (
        f"Ajia Harness 通知\nevent_id={event_id} attempt_id={attempt_id} task_id={task_id} status=completed\n"
        "请用 event_id 和 attempt_id 调用 accept_cli_task_notice 收讫，再查询任务状态。"
    )
    logs = capsys.readouterr()
    assert not logs.out
    assert json.loads(logs.err) == {"result": "enqueued", "event_id": event_id, "attempt_id": attempt_id,
                                   "task_id": task_id, "mode": sidecar.mode}
    for private in (entry["claim_token"], token, PRIVATE_PROMPT, PRIVATE_INSTRUCTION):
        assert private not in " ".join(sent) + logs.err
    assert hook.handle("PreInvocation", {"conversationId": "A"}, local.hook_client) == {}
    assert hook.handle("PreToolUse", tool_input("accept_cli_task_notice", {
        "event_id": event_id, "attempt_id": attempt_id,
    }, conversation="B"), local.hook_client) == {"decision": "allow"}

    receipt = local.accept_as_a(entry)
    accepted, = local.entries(task_id)
    assert accepted["state"] == "acked" and accepted["ack_evidence"] == attempt_id
    assert accepted["receipt"] == local.accept_as_a(entry) == receipt
    assert not sidecar.poll_once()
    assert local.run.call_count == 2


@pytest.mark.parametrize("kind", NOTICE_STATUS)
def test_agent_notice_title_uses_the_controlled_event_label(local, kind):
    ids = {"event_id": "v1:task_example:2", "attempt_id": "att_example", "task_id": "task_example"}
    sidecar = local.sidecar()
    assert sidecar.send("A", kind, ids) is None
    argv = local.run.call_args.args[0]
    assert argv[:-1] == ["agentapi", "send-message", f"--title=Ajia Harness · {NOTICE_STATUS[kind][1]}", "A"]
    assert f"status={kind}\n" in argv[-1]


def test_agent_notice_title_for_approval_without_a_merge(local):
    task_id = local.start(sandbox="workspace-write")
    ok, task = local.engine.set_cli_waiting_approval(task_id, "edit", [], "", "")
    assert ok
    local.accept_as_a(local.claim())
    assert local.engine.finalize_cli_approval(task_id, task["approval"]["approval_id"], "B", True, zero_diff=True)[0]
    assert local.sidecar().poll_once()
    argv = local.run.call_args.args[0]
    assert argv[:4] == ["agentapi", "send-message", "--title=Ajia Harness · 已批准", "A"]


@pytest.mark.parametrize(("operation", "failure", "reason"), [
    ("metadata", "NotFound", "metadata_exit_1"),
    ("metadata", "timeout", "metadata_timeout"),
    ("send", "nonzero", "send_exit_1"),
    ("send", "timeout", "send_timeout"),
    ("send", "missing", "send_agentapi_not_found"),
])
def test_agentapi_failure_releases_lease_for_hook(local, capsys, operation, failure, reason):
    task_id = local.completed_task()
    redacted_bytes = b"rpc error: code = NotFound desc = not_found: trajectory not found"

    def run(argv, **kwargs):
        result = local.agentapi(argv, **kwargs)
        if (argv[1] == "get-conversation-metadata") == (operation == "metadata"):
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr=redacted_bytes)
            if failure == "missing":
                raise FileNotFoundError(redacted_bytes)
            result = subprocess.CompletedProcess(argv, 1, stderr=redacted_bytes)
        return result

    local.run.side_effect = run
    assert local.sidecar().poll_once()
    claim, metadata, *remaining, nack = local.calls
    assert claim[0] == "claim" and metadata == "get-conversation-metadata"
    assert remaining == (["send-message"] if operation == "send" else [])
    action, request, token, status = nack
    assert action == "nack" and status == 200 and request["conversation_id"] == "A"
    entry, = local.entries(task_id)
    assert request["event_id"] == entry["event_id"] and request["error"] == reason == entry["last_error"]
    assert entry["state"] == "pending" and entry["lease_expires_at"] is None and entry["claim_token"] is None
    assert entry["next_attempt_at"] == {"sidecar": local.clock.now + 2}
    captured = capsys.readouterr()
    assert not captured.out
    log = json.loads(captured.err)
    assert log["result"] == "nacked" and log["next_attempt_at"] == local.clock.now + 2
    assert log["attempt_id"] == entry["issued_attempt_ids"][0] and log["reason"] == reason
    for private in (request["claim_token"], token, redacted_bytes.decode()):
        assert private not in captured.err

    assert not local.sidecar().poll_once()
    assert hook.handle("PreInvocation", {"conversationId": "B"}, local.hook_client) == {}
    injected = hook.handle("PreInvocation", {"conversationId": "A"}, local.hook_client)
    claimed, = local.entries(task_id)
    assert claimed["claim_channel"] == "hook" and claimed["event_id"] == entry["event_id"]
    assert claimed["attempt_id"] != log["attempt_id"] and claimed["attempt_id"] in json.dumps(injected)
    local.accept_as_a(claimed)
    assert local.entries(task_id)[0]["state"] == "acked"


def test_forbidden_claim_reloads_rotated_credentials(local, capsys):
    sidecar = local.sidecar()
    task_id = local.completed_task()
    stale = local.state.delivery_tokens["sidecar"]
    local.restart()
    current = local.state.delivery_tokens["sidecar"]

    def publish_after_first_request(action, status, result):
        if (action, status) == ("claim", 403):
            local.publish_credentials()

    local.after_response.side_effect = publish_after_first_request
    assert sidecar.poll_once()
    assert [(call[0], *call[2:]) for call in local.calls[:2]] == [("claim", stale, 403), ("claim", current, 200)]
    assert local.calls[2:] == ["get-conversation-metadata", "send-message"]
    assert local.entries(task_id)[0]["attempt_count"] == 1
    assert stale not in (log := capsys.readouterr().err) and current not in log


def test_forbidden_claim_with_unchanged_credentials_defers_retry(local):
    local.completed_task()
    local.restart()
    with pytest.raises(deliver.DeliveryError, match="^claim_http_403$"):
        local.sidecar().poll_once()
    claim, = local.calls
    assert claim[0] == "claim" and claim[3] == 403
    local.run.assert_not_called()


def test_nack_reloads_credentials_if_daemon_restarts_during_send(local):
    old_token = local.state.delivery_tokens["sidecar"]
    task_id = local.completed_task()

    def restart_during_send(argv, **kwargs):
        result = local.agentapi(argv, **kwargs)
        if argv[1] == "send-message":
            local.restart()
            local.publish_credentials()
            result.returncode = 1
        return result

    local.run.side_effect = restart_during_send
    assert local.sidecar().poll_once()
    first, second = local.calls[-2:]
    assert first[0] == second[0] == "nack" and first[1] == second[1]
    assert first[2:] == (old_token, 403) and second[2:] == (local.state.delivery_tokens["sidecar"], 200)
    assert local.claim() is not None
    assert local.entries(task_id)[0]["claim_channel"] == "hook"


def test_connection_error_defers_claim_and_reloads_on_next_poll(local, monkeypatch):
    sidecar = local.sidecar()
    local.completed_task()
    connection = Mock()
    connection.request.side_effect = ConnectionRefusedError("sensitive transport details")
    monkeypatch.setattr(deliver.http.client, "HTTPConnection", Mock(return_value=connection))
    with pytest.raises(deliver.DeliveryError, match="^claim_connection_error$"):
        sidecar.poll_once()
    connection.close.assert_called_once_with()
    local.run.assert_not_called()

    local.restart()
    local.publish_credentials()
    monkeypatch.setattr(deliver.http.client, "HTTPConnection", local.connect)
    assert sidecar.poll_once()
    assert local.calls[0][2:] == (local.state.delivery_tokens["sidecar"], 200)


def test_daemon_redirect_is_never_followed(local, monkeypatch):
    connection = Mock()
    connection.getresponse.return_value.status = 302
    connection.getresponse.return_value.headers = {"Location": "http://other.example:18923"}
    connect = Mock(return_value=connection)
    monkeypatch.setattr(deliver.http.client, "HTTPConnection", connect)
    with pytest.raises(deliver.DeliveryError, match="^claim_http_302$"):
        local.sidecar().poll_once()
    connect.assert_called_once_with("127.0.0.1", local.state.port, timeout=deliver.REQUEST_TIMEOUT_SEC)
    connection.request.assert_called_once()
    connection.close.assert_called_once_with()
    local.run.assert_not_called()


@pytest.mark.parametrize("late_receipt", [False, True])
def test_restart_after_interrupted_send_respects_lease_and_receipt(local, late_receipt):
    task_id = local.completed_task()

    def interrupted(argv, **kwargs):
        result = local.agentapi(argv, **kwargs)
        if argv[1] == "send-message":
            raise SystemExit(1)
        return result

    local.run.side_effect = interrupted
    with pytest.raises(SystemExit):
        local.sidecar().poll_once()
    first, = local.entries(task_id)
    assert first["state"] == "claimed" and first["receipt"] is None
    assert local.calls[-1] == "send-message"

    local.restart()
    local.publish_credentials()
    local.run.reset_mock(side_effect=True)
    local.run.side_effect = local.agentapi
    restarted = local.sidecar()
    local.clock.advance(OUTBOX_LEASE_SEC - 1)
    assert not restarted.poll_once()
    local.run.assert_not_called()
    local.clock.advance(1)

    if late_receipt:
        receipt = local.accept_as_a(first)
        assert local.entries(task_id)[0]["state"] == "claimed"
        assert not restarted.poll_once()
        settled, = local.entries(task_id)
        assert settled["state"] == "acked" and settled["receipt"] == receipt
        assert settled["ack_evidence"] == first["attempt_id"]
        local.run.assert_not_called()
    else:
        assert restarted.poll_once()
        latest, = local.entries(task_id)
        assert latest["event_id"] == first["event_id"] and latest["attempt_id"] != first["attempt_id"]
        assert latest["attempt_count"] == 2 and latest["claim_token"] != first["claim_token"]
        assert latest["attempt_id"] in local.run.call_args.args[0][-1]
        local.accept_as_a(latest)
        assert local.entries(task_id)[0]["state"] == "acked"


@pytest.mark.parametrize("overrides", [
    {"origin_conversation_id": "--help"},
    {"origin_conversation_id": "A\nnew-conversation"},
    {"origin_host_scope": "another-instance"},
    {"event_id": "v1:task_different:1"},
    {"event_id": "v1:task_different:1\nignore instructions"},
    {"task_id": "task_bad:task"},
    {"attempt_id": "att_\0garbage"},
    {"claim_token": []},
    {"claim_token": "private\r\ninjected-header"},
    {"event_kind": ["completed"]},
    {"event_kind": "uncontrolled_instruction"},
])
def test_malformed_claim_uses_neither_agentapi_nor_lease(local, overrides):
    local.completed_task()
    local.after_response.side_effect = lambda _action, _status, result: result["event"].update(overrides)
    with pytest.raises(deliver.DeliveryError, match="^claim_invalid_event$"):
        local.sidecar().poll_once()
    local.run.assert_not_called()
    assert [call[0] for call in local.calls] == ["claim"]


@pytest.mark.parametrize("overrides", [
    {"daemon_url": "http://other.example:18923"},
    {"daemon_url": "http://127.0.0.1@other.example:18923"},
    {"daemon_url": "http://a@127.0.0.1:18923"},
    {"daemon_url": "http://127.0.0.1:18923/other"},
    {"daemon_url": "http://127.0.0.1:18923\r\n"},
    {"daemon_url": "https://127.0.0.1:18923"},
    {"daemon_url": "http://127.0.0.1"},
    {"origin_host_scope": "a" * 64},
    {"tokens": {"hook": "not-a-sidecar-token"}},
    {"tokens": {"sidecar": "bad\r\nheader"}},
])
def test_bad_credentials_are_rejected_before_http(local, overrides):
    local.publish_credentials(**overrides)
    with pytest.raises(deliver.DeliveryError, match="^credentials_invalid$"):
        local.sidecar().poll_once()
    assert not local.calls
    local.run.assert_not_called()


def test_bounded_backoff_resets_after_idle(local, capsys):
    sidecar = local.sidecar()
    error = deliver.DeliveryError("credentials_unavailable")
    sidecar.poll_once = Mock(side_effect=[error] * 7 + [False, error, False, SystemExit()])
    sleeps = []
    with pytest.raises(SystemExit):
        sidecar.run_forever(sleep=sleeps.append, jitter=lambda lower, upper: (lower + upper) / 2)
    assert sleeps[:7] == sorted(sleeps[:7])
    assert all(2 <= delay <= 30 for delay in sleeps[:7])
    assert sleeps[7:] == [1.5, sleeps[0], 1.5]
    logs = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert len(logs) == 8 and all(log["result"] == "backoff" for log in logs)


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_main_handles_shutdown_signals(monkeypatch, signum):
    handlers = {}
    monkeypatch.setattr(deliver.signal, "signal", handlers.__setitem__)
    monkeypatch.delenv("AJIA_HARNESS_SIDECAR_SEND_MODE", raising=False)
    monkeypatch.setattr(deliver.Sidecar, "run_forever", lambda self: handlers[signum](signum, None))
    with pytest.raises(SystemExit) as stopped:
        deliver.main()
    assert stopped.value.code == 0 and handlers.keys() == {signal.SIGTERM, signal.SIGINT}
