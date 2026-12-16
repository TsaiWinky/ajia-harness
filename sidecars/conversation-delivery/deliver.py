"""Antigravity Sidecar for the local Ajia Harness conversation outbox."""

import hashlib
import http.client
import ipaddress
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit


REQUEST_TIMEOUT_SEC = 2
METADATA_TIMEOUT_SEC = 10
SEND_TIMEOUT_SEC = 20
MAX_JSON_BYTES = 64 * 1024
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,512}")
RECIPIENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
ATTEMPT_ID = re.compile(r"att_[A-Za-z0-9_-]{1,100}")
EVENT_ID = re.compile(r"v1:(task_[A-Za-z0-9_-]{1,100}):[1-9][0-9]{0,19}")
NOTICE_KINDS = {
    "ai_auto_approved": "AI 自动合入",
    "ai_auto_rework": "自动返工",
    "approval_expired": "审批过期",
    "approval_granted": "已批准合入",
    "approval_rejected": "已驳回",
    "cancelled": "已取消",
    "completed": "已完成",
    "failed": "执行失败",
    "review_gate_authorized": "门禁通过",
    "rework_requested": "人工返工",
    "round_rolled_back": "已回退轮次",
    "waiting_for_approval": "待你定夺",
}
UNMERGED_APPROVAL_LABELS = {"approval_granted": "已批准", "ai_auto_approved": "AI 自动批准"}


class DeliveryError(Exception):
    """A fixed diagnostic code safe for logs, optionally with an HTTP status."""

    def __init__(self, reason, status=None):
        super().__init__(reason)
        self.status = status


class Credentials(NamedTuple):
    scope: str
    host: str
    port: int
    token: str


def state_path(env):
    data_dir = env.get("PLUGIN_DATA") or env.get("AJIA_HARNESS_DATA_DIR")
    try:
        root = Path(data_dir).expanduser() if data_dir else Path(__file__).resolve().parents[2]
    except (OSError, RuntimeError):
        raise DeliveryError("invalid_data_dir") from None
    return root / "runtime" / "daemon_state.json"


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def json_object(raw):
    if len(raw) > MAX_JSON_BYTES:
        raise ValueError("JSON size limit exceeded")
    result = json.loads(raw)
    if not isinstance(result, dict):
        raise ValueError("Expected a JSON object")
    return result


def read_credentials(path):
    try:
        resolved = path.resolve()
        with resolved.with_suffix(".delivery-credentials.json").open("rb") as handle:
            config = json_object(handle.read(MAX_JSON_BYTES + 1))
        scope = hashlib.sha256(os.fsencode(resolved)).hexdigest()
        if config["origin_host_scope"] != scope:
            raise ValueError("Unexpected host scope")
        token = config["tokens"]["sidecar"]
        if not matches(TOKEN, token):
            raise ValueError("Invalid Sidecar token")
        raw_url = config["daemon_url"]
        if not isinstance(raw_url, str) or not re.fullmatch(r"[!-~]+", raw_url):
            raise ValueError("Invalid daemon URL")
        url = urlsplit(raw_url)
        host = "127.0.0.1" if url.hostname == "localhost" else url.hostname
        if (url.scheme != "http" or url.path not in ("", "/") or url.username is not None
                or "?" in raw_url or "#" in raw_url or not url.port or not host
                or not ipaddress.ip_address(host).is_loopback):
            raise ValueError("Expected a loopback HTTP origin")
        return Credentials(scope, host, url.port, token)
    except OSError:
        raise DeliveryError("credentials_unavailable") from None
    except (KeyError, TypeError, ValueError, RuntimeError):
        raise DeliveryError("credentials_invalid") from None


def post_local(credentials, action, body):
    # Direct HTTP avoids proxy settings and never follows redirects with the token.
    connection = http.client.HTTPConnection(credentials.host, credentials.port, timeout=REQUEST_TIMEOUT_SEC)
    try:
        connection.request("POST", f"/internal/outbox/{action}",
                           json.dumps({**body, "origin_host_scope": credentials.scope}), {
                               "Content-Type": "application/json",
                               "X-Harness-Delivery-Token": credentials.token,
                           })
        response = connection.getresponse()
        if response.status != 200:
            raise DeliveryError(f"{action}_http_{response.status}", response.status)
        return json_object(response.read(MAX_JSON_BYTES + 1))
    except (OSError, http.client.HTTPException):
        raise DeliveryError(f"{action}_connection_error") from None
    except (ValueError, RecursionError):
        raise DeliveryError(f"{action}_invalid_response") from None
    finally:
        connection.close()


def log(result, ids=None, **details):
    print(json.dumps({"result": result, **(ids or {}), **details}), file=sys.stderr, flush=True)


def agentapi_error(run, args, operation, timeout):
    try:
        completed = run(["agentapi", *args], timeout=timeout, check=False, stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return f"{operation}_timeout"
    except FileNotFoundError:
        return f"{operation}_agentapi_not_found"
    except OSError:
        return f"{operation}_agentapi_unavailable"
    return f"{operation}_exit_{completed.returncode}" if completed.returncode else None


class Sidecar:
    def __init__(self, env, run=subprocess.run):
        self.state_path = state_path(env)
        self.run = run
        self.mode = env.get("AJIA_HARNESS_SIDECAR_SEND_MODE", "agent")
        self.model = env.get("AJIA_HARNESS_SIDECAR_MODEL")
        if self.mode not in ("as-user", "agent"):
            raise DeliveryError("invalid_send_mode")
        if self.mode == "as-user" and self.model and "\0" in self.model:
            raise DeliveryError("invalid_model")

    def post(self, credentials, action, body):
        try:
            return post_local(credentials, action, body)
        except DeliveryError as exc:
            if exc.status != 403:
                raise
            updated = read_credentials(self.state_path)
            if updated == credentials or updated.scope != credentials.scope:
                raise
        return post_local(updated, action, body)

    def poll_once(self):
        credentials = read_credentials(self.state_path)
        response = self.post(credentials, "claim", {})
        if "event" not in response:
            raise DeliveryError("claim_invalid_response")
        event = response["event"]
        if event is None:
            return False
        if not isinstance(event, dict) or event.get("origin_host_scope") != credentials.scope:
            raise DeliveryError("claim_invalid_event")

        recipient = event.get("origin_conversation_id")
        event_id, attempt_id, task_id = (event.get(key) for key in ("event_id", "attempt_id", "task_id"))
        claim_token, kind = event.get("claim_token"), event.get("event_kind")
        event_match = EVENT_ID.fullmatch(event_id) if isinstance(event_id, str) else None
        if (not matches(RECIPIENT, recipient) or not event_match or event_match[1] != task_id
                or not matches(ATTEMPT_ID, attempt_id)
                or not matches(TOKEN, claim_token) or not isinstance(kind, str) or kind not in NOTICE_KINDS):
            raise DeliveryError("claim_invalid_event")

        ids = {"event_id": event_id, "attempt_id": attempt_id, "task_id": task_id}
        error = agentapi_error(self.run, ["get-conversation-metadata", recipient], "metadata", METADATA_TIMEOUT_SEC)
        if error is None:
            payload = event.get("payload")
            merged = payload.get("merged") if isinstance(payload, dict) else None
            error = self.send(recipient, kind, ids, merged=merged)
        if error is None:
            # Exit 0 only means enqueued. Only A's verified receipt can settle this lease.
            log("enqueued", ids, mode=self.mode)
            return True

        try:
            result = self.post(credentials, "nack", {
                "conversation_id": recipient, "event_id": event_id, "claim_token": claim_token, "error": error,
            })
            retry_at = result.get("next_attempt_at")
            if result.get("ok") is not True or type(retry_at) not in (int, float) or not 0 <= retry_at < 2**53:
                raise DeliveryError("nack_invalid_response")
        except DeliveryError as exc:
            log("nack_failed", ids, reason=error, daemon_error=str(exc))
            raise
        log("nacked", ids, reason=error, next_attempt_at=retry_at)
        return True

    def send(self, recipient, kind, ids, *, merged=None):
        content = (
            f"Ajia Harness 通知\nevent_id={ids['event_id']} attempt_id={ids['attempt_id']} "
            f"task_id={ids['task_id']} status={kind}\n"
            "请用 event_id 和 attempt_id 调用 accept_cli_task_notice 收讫，再查询任务状态。"
        )
        if self.mode == "as-user":
            flags = ["--as-user"]
            if self.model:
                flags.append(f"--model={self.model}")
        else:
            label = NOTICE_KINDS[kind]
            if merged is False:
                label = UNMERGED_APPROVAL_LABELS.get(kind, label)
            flags = [f"--title=Ajia Harness · {label}"]
        return agentapi_error(self.run, ["send-message", *flags, recipient, content], "send", SEND_TIMEOUT_SEC)

    def run_forever(self, sleep=time.sleep, jitter=random.uniform):
        failures = 0
        while True:
            try:
                handled = self.poll_once()
            except DeliveryError as exc:
                failures = min(failures + 1, 5)
                backoff = min(30, 2 ** failures)
                delay = jitter(max(2, backoff * 0.8), min(30, backoff * 1.2))
                log("backoff", reason=str(exc), delay_sec=delay)
                sleep(delay)
            else:
                failures = 0
                if not handled:
                    sleep(jitter(1, 2))


def stop(_signum, _frame):
    # Interrupt sleep, HTTP, and subprocess.run. An outstanding lease can expire safely.
    raise SystemExit(0)


def main():
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, stop)
    try:
        sidecar = Sidecar(os.environ)
    except DeliveryError as exc:
        log("configuration_error", reason=str(exc))
        return 2
    sidecar.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())
