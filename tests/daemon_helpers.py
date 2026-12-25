"""Launch each integration daemon on its own OS-assigned loopback port."""
import json
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def wait_for_daemon(proc, log_dir: Path) -> str:
    # The daemon writes this record after binding the socket and publishing its credentials.
    log = log_dir / "daemon.log"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        assert proc.poll() is None, f"Daemon exited before startup ({proc.returncode})"
        if log.exists():
            for line in log.read_text(encoding="utf-8").splitlines(keepends=True):
                if " daemon_started " not in line or not line.endswith("\n"):
                    continue
                port = json.loads(line.split(" daemon_started ", 1)[1])["port"]
                assert port > 0
                url = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(f"{url}/health", timeout=2) as response:
                    health = json.load(response)
                assert health["ok"] and health["base_url"] == url
                return url
        time.sleep(0.05)
    raise AssertionError(f"Daemon failed to start within 10 seconds, see {log}")


@contextmanager
def running_daemon(tmp_path: Path, env: dict[str, str]):
    logs = tmp_path / "daemon_logs"
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "daemon.py"), "--host", "127.0.0.1", "--port", "0",
         "--state-file", str(tmp_path / "daemon_state.json"), "--pid-file", str(tmp_path / "daemon.pid"),
         "--log-dir", str(logs)],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        yield wait_for_daemon(proc, logs)
    finally:
        proc.terminate()
        proc.wait(timeout=5)
