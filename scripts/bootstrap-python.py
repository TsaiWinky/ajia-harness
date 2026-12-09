"""Create the persistent plugin environment and serialize concurrent first starts."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import venv
from datetime import datetime
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

from ajia_harness.platform_support import lock_exclusive, open_without_following

INSTALL_TIMEOUT_SEC = 300


def log(message: str) -> None:
    print(f"[{datetime.now().astimezone().isoformat(timespec='seconds')}] {message}", flush=True)


def bootstrap(data_dir: Path) -> None:
    if sys.version_info < (3, 11):
        raise RuntimeError(f"Python 3.11+ is required, found {sys.version.split()[0]}")
    venv_dir = data_dir / ".venv"
    executable = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    stamp = venv_dir / ".deps_installed"
    fd = open_without_following(data_dir / ".bootstrap.lock", create=True)
    try:
        deadline = time.monotonic() + INSTALL_TIMEOUT_SEC + 30
        while True:
            try:
                lock_exclusive(fd)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Another Ajia Harness process is still installing dependencies")
                time.sleep(0.2)

        if executable.is_file() and stamp.is_file():
            return
        uv = shutil.which("uv")
        if not executable.is_file():
            log(f"Creating Python virtual environment in {venv_dir}")
            venv.EnvBuilder(with_pip=not uv).create(venv_dir)

        requirements = ["-r", str(PLUGIN_ROOT / "requirements.txt")]
        if uv:
            log("Installing dependencies with uv")
            env = {**os.environ, "UV_HTTP_TIMEOUT": os.environ.get("UV_HTTP_TIMEOUT", "15"),
                   "UV_HTTP_RETRIES": os.environ.get("UV_HTTP_RETRIES", "1")}
            subprocess.run([uv, "pip", "install", "--python", str(executable), *requirements],
                           env=env, check=True, timeout=INSTALL_TIMEOUT_SEC)
        else:
            log("Installing dependencies with pip")
            probe = subprocess.run([str(executable), "-m", "pip", "--version"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            if probe.returncode:
                subprocess.run([str(executable), "-m", "ensurepip"], check=True, timeout=30)
            subprocess.run([str(executable), "-m", "pip", "--disable-pip-version-check", "--timeout", "15",
                            "--retries", "1", "install", *requirements], check=True, timeout=INSTALL_TIMEOUT_SEC)
        stamp.touch()
        log("Bootstrap complete")
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        bootstrap(Path(sys.argv[1]).resolve())
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f"Dependency setup timed out after {exc.timeout:g} seconds") from None
