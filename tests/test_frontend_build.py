"""Keep the embedded MCP app in sync without writing to a checkout under review."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def check_build(root: Path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is needed for the frontend build check")
    env = os.environ.copy()
    if root != ROOT:
        env["PATH"] = str(ROOT / "mcp_app/node_modules/.bin") + os.pathsep + env.get("PATH", "")
    result = subprocess.run(
        [node, "mcp_app/build.mjs", "--check"], cwd=root, env=env, timeout=30,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if result.returncode == 77:
        pytest.skip(result.stdout.strip())
    return result


def test_committed_app_matches_build():
    result = check_build(ROOT)
    assert result.returncode == 0, result.stdout


def test_check_rejects_stale_html_without_overwriting_it(tmp_path):
    app = tmp_path / "mcp_app"
    (app / "src").mkdir(parents=True)
    shutil.copyfile(ROOT / "mcp_app/build.mjs", app / "build.mjs")
    (app / "src/main.ts").write_text("console.log('new')", encoding="utf-8")
    (app / "src/styles.css").write_text("body {}", encoding="utf-8")
    bundle = tmp_path / "web/mcp_app.html"
    bundle.parent.mkdir()
    bundle.write_bytes(b"old")
    result = check_build(tmp_path)
    assert result.returncode == 1 and "out of date" in result.stdout, result.stdout
    assert bundle.read_bytes() == b"old"
