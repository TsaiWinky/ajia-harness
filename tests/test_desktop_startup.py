"""Bounded smoke test for the Windows-compatible daemon and MCP stdio entry."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ajia_harness.platform_support import is_pid_alive, start_isolated_process, terminate_process_group


ROOT = Path(__file__).resolve().parents[1]


def test_desktop_daemon_and_mcp_exit_within_deadline(tmp_path):
    runtime = tmp_path / "runtime"
    logs = tmp_path / "logs"
    env = {**os.environ, "AJIA_HARNESS_DATA_DIR": str(tmp_path)}
    daemon = start_isolated_process(
        [sys.executable, str(ROOT / "daemon.py"), "--port", "0"], env=env,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
    )
    try:
        daemon_log = logs / "daemon.log"
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            assert daemon.poll() is None, "Daemon exited before startup"
            records = daemon_log.read_text(encoding="utf-8").splitlines() if daemon_log.exists() else []
            if records and "daemon_started" in records[-1]:
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Daemon did not start within 10 seconds")

        port = json.loads(records[-1].split(" daemon_started ", 1)[1])["port"]
        assert port > 0
        pid = int((runtime / "daemon.pid").read_text(encoding="utf-8"))
        assert is_pid_alive(pid)
        assert (runtime / "approval.token").stat().st_size > 0

        async def smoke():
            params = StdioServerParameters(
                command=sys.executable,
                args=[str(ROOT / "server.py"), "--mode", "b", "--cli-only",
                      "--daemon-url", f"http://127.0.0.1:{port}", "--log-dir", str(logs)],
                env=env,
            )
            with anyio.fail_after(15):
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        result = await session.call_tool("list_cli_roles", {})
                        assert not result.is_error
            assert is_pid_alive(pid)

        anyio.run(smoke)
    finally:
        terminate_process_group(daemon)
        daemon.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object cleanup")
def test_isolated_process_closes_descendant_pipe_after_leader_exits():
    child = "import time; time.sleep(60)"
    launcher = f"import subprocess, sys; subprocess.Popen([sys.executable, '-c', {child!r}]); print('done')"
    proc = start_isolated_process([sys.executable, "-c", launcher], stdout=subprocess.PIPE, text=True)
    try:
        output, _ = proc.communicate(timeout=10)
        assert output.strip() == "done"
        assert proc.returncode == 0
    finally:
        terminate_process_group(proc)
        proc.wait(timeout=5)
