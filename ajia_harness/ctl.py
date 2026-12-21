"""Independent test controller & Mode B daemon lifecycle CLI."""

from __future__ import annotations

import argparse
import http.client
import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .paths import BASE_DIR, get_log_dir, get_runtime_dir
from .platform_support import is_pid_alive

_LOCAL_VENV_PYTHON = BASE_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
VENV_PYTHON = _LOCAL_VENV_PYTHON if _LOCAL_VENV_PYTHON.is_file() else Path(sys.executable)
DAEMON_SCRIPT = BASE_DIR / "daemon.py"
RUNTIME_DIR = get_runtime_dir()
LOG_DIR = get_log_dir()
PID_FILE = RUNTIME_DIR / "daemon.pid"
STATE_FILE = RUNTIME_DIR / "daemon_state.json"
DEFAULT_URL = (
    os.environ.get("AJIA_HARNESS_URL")
    or f"http://127.0.0.1:{(os.environ.get('AJIA_HARNESS_PORT') or '18923').strip()}"
)


def http_req(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
    raise_on_refused: bool = False,
    timeout: float = 3.0,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request_headers = {"Content-Type": "application/json"} if data is not None else {}
    request_headers.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=request_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8")
        try:
            return err.code, json.loads(raw) if raw else {"error": str(err)}
        except Exception:
            return err.code, {"error": raw or str(err)}
    except urllib.error.URLError as err:
        if raise_on_refused and isinstance(err.reason, ConnectionRefusedError):
            raise err.reason from err
        return 503, {"error": str(err.reason)}
    except (http.client.HTTPException, OSError) as err:
        return 503, {"error": str(err)}


def cmd_daemon_start(url: str) -> int:
    code, health = http_req("GET", f"{url}/health")
    if code == 200 and health.get("ok"):
        print(json.dumps({"status": "already_running", **health}, indent=2))
        return 0
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    err_log = (LOG_DIR / "daemon_stderr.log").open("a", encoding="utf-8")
    proc = subprocess.Popen(
        [str(VENV_PYTHON), str(DAEMON_SCRIPT)],
        cwd=str(BASE_DIR),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=err_log,
        start_new_session=True,
    )
    for _ in range(30):
        time.sleep(0.1)
        code, health = http_req("GET", f"{url}/health")
        if code == 200 and health.get("ok"):
            print(json.dumps({"status": "started", **health}, indent=2))
            return 0
    print(json.dumps({"status": "failed_to_start", "spawned_pid": proc.pid}), file=sys.stderr)
    return 1


def cmd_daemon_status(url: str) -> int:
    pid_val = int(PID_FILE.read_text().strip()) if PID_FILE.exists() else None
    pid_alive = is_pid_alive(pid_val) if pid_val else False
    code, health = http_req("GET", f"{url}/health")
    print(
        json.dumps(
            {
                "pid_file": str(PID_FILE),
                "pid": pid_val,
                "pid_alive": pid_alive,
                "http_reachable": code == 200,
                "health": health,
            },
            indent=2,
        )
    )
    return 0 if (code == 200) else 1


def cmd_daemon_stop(url: str, token_file: Path | None = None) -> int:
    try:
        code, health = http_req("GET", f"{url}/health", raise_on_refused=True)
    except ConnectionRefusedError:
        try:
            pid = int(PID_FILE.read_text().strip())
        except FileNotFoundError:
            pid = None
        except (OSError, ValueError) as err:
            print(json.dumps({"error": f"Cannot verify daemon PID: {err}"}), file=sys.stderr)
            return 1
        if pid is None or not is_pid_alive(pid):
            print(json.dumps({"status": "not_running"}))
            return 0
        print(json.dumps({"error": "Daemon PID is still alive", "pid": pid}), file=sys.stderr)
        return 1
    if code != 200:
        print(json.dumps(health), file=sys.stderr)
        return 1

    token = read_approval_token(token_file or RUNTIME_DIR / "approval.token")
    if not token:
        return 1
    code, body = http_req("POST", f"{url}/shutdown", {}, headers={"X-Approval-Token": token})
    if code != 200:
        print(json.dumps(body), file=sys.stderr)
        return 1
    for _ in range(20):
        time.sleep(0.1)
        try:
            http_req("GET", f"{url}/health", raise_on_refused=True)
        except ConnectionRefusedError:
            print(json.dumps({"status": "stopped_gracefully"}))
            return 0
    print(json.dumps({"error": "Could not confirm daemon shutdown"}), file=sys.stderr)
    return 1


def cmd_daemon_cleanup(url: str, token_file: Path | None = None) -> int:
    if cmd_daemon_stop(url, token_file) != 0:
        return 1
    for p in (PID_FILE, STATE_FILE):
        if p.exists():
            p.unlink()
    print(json.dumps({"status": "cleaned_runtime_files"}))
    return 0


def read_approval_token(token_file: Path) -> str | None:
    try:
        return token_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as err:
        print(json.dumps({"error": f"Could not read approval token file {token_file}: {err}"}))
        return None


def cmd_dashboard_url(url: str, task_id: str | None, token_file: Path) -> int:
    token = read_approval_token(token_file)
    if token is None:
        return 1

    url = url.rstrip("/")
    path = "/"
    params = {}
    if task_id is not None:
        task_path = urllib.parse.quote(task_id, safe="")
        code, body = http_req("GET", f"{url}/tasks/{task_path}")
        if code != 200:
            print(json.dumps(body))
            return 1
        approval = body.get("task", {}).get("approval") or {}
        approval_id = approval.get("approval_id")
        if approval.get("status") != "pending" or not approval_id:
            print(json.dumps({"error": "No pending approval", "task_id": task_id}))
            return 1
        path = "/approve"
        params = {"task_id": task_id, "approval_id": approval_id}

    t_code, t_body = http_req("POST", f"{url}/api/approval-ticket", {}, headers={"X-Approval-Token": token})
    if t_code != 200 or not isinstance(t_body.get("ticket"), str) or not t_body["ticket"].strip():
        print(json.dumps(t_body if isinstance(t_body, dict) and t_body else {"error": "Failed to issue login ticket"}))
        return 1
    params["ticket"] = t_body["ticket"].strip()
    print(json.dumps({"url": f"{url}{path}?{urllib.parse.urlencode(params)}"}))
    return 0


def cmd_watch(url: str, task_id: str, interval: float = 0.5) -> int:
    """Poll incremental task events until completion, failure, or an approval gate."""
    seq = 0
    while True:
        code, body = http_req("GET", f"{url}/tasks/{task_id}?after_seq={seq}")
        if code >= 400:
            print(json.dumps(body, ensure_ascii=False), flush=True)
            return 1
        task = body["task"]
        for event in task.get("events", []):
            if event["seq"] > seq:
                print(json.dumps(event, ensure_ascii=False), flush=True)
                seq = event["seq"]

        status = task["status"]
        if status in {"completed", "waiting_for_approval", "failed", "cancelled"}:
            print(f"Task {task_id}: {status}", flush=True)
            if status == "waiting_for_approval":
                approval_id = task["approval"]["approval_id"]
                print(f"{url}/approve?task_id={task_id}&approval_id={approval_id}", flush=True)
                if task.get("kind") != "cli_exec":
                    print(shlex.join([
                        str(VENV_PYTHON), str(BASE_DIR / "ctl.py"), "--url", url,
                        "approve", task_id, approval_id,
                    ]), flush=True)
            return 1 if status in {"failed", "cancelled"} else 0
        time.sleep(interval)


def main() -> int:
    parser = argparse.ArgumentParser(description="ajia_harness Mode B Daemon & Task Controller")
    parser.add_argument("--url", default=DEFAULT_URL)
    sub = parser.add_subparsers(dest="cmd", required=True)
    default_token_file = RUNTIME_DIR / "approval.token"

    sub.add_parser("daemon-start")
    sub.add_parser("daemon-status")
    for command in ("daemon-stop", "daemon-cleanup"):
        sub.add_parser(command).add_argument("--token-file", type=Path, default=default_token_file)
    sub.add_parser("list")
    p_prune = sub.add_parser("prune")
    p_prune.add_argument("--token-file", type=Path, default=default_token_file)
    sub.add_parser("roles")

    p_dashboard = sub.add_parser("dashboard-url")
    p_dashboard.add_argument("--task-id")
    p_dashboard.add_argument("--token-file", type=Path, default=default_token_file)

    p_cli = argparse.ArgumentParser(add_help=False)
    p_cli.add_argument("--role", default=None)
    p_cli.add_argument("--agent", choices=["codex", "claude"], default=None)
    p_cli.add_argument("--sandbox", choices=["read-only", "workspace-write"], default=None)
    p_cli.add_argument("--repo-root", default=str(BASE_DIR))
    p_cli.add_argument("--label", default=None)
    p_cli.add_argument("--model", default=None)
    p_cli.add_argument("--effort", choices=["low", "medium", "high", "xhigh"], default=None)
    p_cli.add_argument("--depends-on", action="append", default=[])
    p_cli.add_argument("--handoff-mode", choices=["summary", "none"], help="Upstream result summaries or execution order only")
    p_cli.add_argument("--acceptance-criterion", dest="acceptance_criteria", action="append", help="Acceptance check (repeatable)")

    sub.add_parser("start-cli", parents=[p_cli]).add_argument("--prompt", required=True)
    preview = sub.add_parser("preflight", parents=[p_cli], help="Check dispatch conditions without starting a task")
    preview.add_argument("--check-auth", action="store_true", help="Probe CLI login status")

    p_get = sub.add_parser("get")
    p_get.add_argument("task_id")

    p_watch = sub.add_parser("watch")
    p_watch.add_argument("task_id")
    p_watch.add_argument("--interval", type=float, default=0.5)

    p_adv = sub.add_parser("advance")
    p_adv.add_argument("task_id")

    p_fail = sub.add_parser("fail")
    p_fail.add_argument("task_id")
    p_fail.add_argument("--error", default="controller_forced_failure")

    for decision in ("approve", "reject"):
        p_decision = sub.add_parser(decision)
        p_decision.add_argument("task_id")
        p_decision.add_argument("approval_id")
        p_decision.add_argument("--token-file", type=Path, default=default_token_file)

    p_rew = sub.add_parser("rework")
    p_rew.add_argument("task_id")
    p_rew.add_argument("approval_id")
    p_rew.add_argument("--note", required=True)

    p_res = sub.add_parser("resume")
    p_res.add_argument("task_id")
    p_res.add_argument("--note", default=None)
    p_res.add_argument("--timeout", type=int, default=None)

    args = parser.parse_args()
    url = args.url

    if args.cmd == "daemon-start":
        return cmd_daemon_start(url)
    if args.cmd == "daemon-status":
        return cmd_daemon_status(url)
    if args.cmd == "daemon-stop":
        return cmd_daemon_stop(url, args.token_file)
    if args.cmd == "daemon-cleanup":
        return cmd_daemon_cleanup(url, args.token_file)
    if args.cmd == "dashboard-url":
        return cmd_dashboard_url(url, args.task_id, args.token_file)
    if args.cmd == "roles":
        code, body = http_req("GET", f"{url}/roles")
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd in {"preflight", "start-cli"}:
        options = {
            key: getattr(args, key) for key in (
                "role", "agent", "sandbox", "repo_root", "label", "model", "effort", "depends_on",
                "handoff_mode", "acceptance_criteria",
            )
        }
        if args.cmd == "preflight":
            options["repo_root"] = str(Path(args.repo_root).expanduser().resolve())
            options["check_auth"] = args.check_auth
            code, body = http_req("POST", f"{url}/roles/preflight", options, timeout=15.0)
            report = body.get("preflight", body)
            print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0 if code == 200 and report.get("can_dispatch") is True else 1
        code, body = http_req("POST", f"{url}/cli-tasks", {"prompt": args.prompt, **options})
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code in {200, 201} else 1
    if args.cmd == "list":
        code, body = http_req("GET", f"{url}/tasks")
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd == "get":
        code, body = http_req("GET", f"{url}/tasks/{args.task_id}")
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd == "watch":
        if not 0 < args.interval < float("inf"):
            parser.error("--interval must be a positive finite number")
        return cmd_watch(url, args.task_id, args.interval)
    if args.cmd == "prune":
        token = read_approval_token(args.token_file)
        if token is None:
            return 1
        code, body = http_req("POST", f"{url}/tasks/prune", {}, headers={"X-Approval-Token": token})
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd == "advance":
        code, body = http_req("POST", f"{url}/tasks/{args.task_id}/advance", {})
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd == "fail":
        code, body = http_req("POST", f"{url}/tasks/{args.task_id}/fail", {"error": args.error})
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd in {"approve", "reject"}:
        token = read_approval_token(args.token_file)
        if token is None:
            return 1
        code, body = http_req(
            "POST",
            f"{url.rstrip('/')}/api/approve",
            {
                "task_id": args.task_id,
                "approval_id": args.approval_id,
                "decision": args.cmd,
            },
            headers={"X-Approval-Token": token},
        )
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd == "rework":
        code, body = http_req(
            "POST",
            f"{url}/tasks/{args.task_id}/rework",
            {
                "approval_id": args.approval_id,
                "instruction": args.note,
                "source": "ctl_cli_trusted_operator",
                "trusted": True,
            },
        )
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    if args.cmd == "resume":
        code, body = http_req(
            "POST",
            f"{url}/tasks/{args.task_id}/resume",
            {
                "instruction": args.note,
                "timeout_sec": args.timeout,
                "source": "ctl_cli_trusted_operator",
            },
        )
        print(json.dumps(body, indent=2, ensure_ascii=False))
        return 0 if code == 200 else 1
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
