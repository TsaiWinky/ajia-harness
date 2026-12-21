"""Portable path and binary resolution for Ajia Harness."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]


def compute_code_fingerprint() -> str:
    """Hash the package sources independently of their installation path."""
    digest = hashlib.sha256()
    for source in sorted((BASE_DIR / "ajia_harness").glob("*.py")):
        digest.update(source.relative_to(BASE_DIR).as_posix().encode("utf-8", "surrogateescape"))
        digest.update(b"\0")
        try:
            content = source.read_bytes()
        except OSError:
            digest.update(b"unreadable\0")
            continue
        digest.update(str(len(content)).encode("ascii") + b"\0")
        digest.update(content)
    return digest.hexdigest()[:16]


def get_data_dir() -> Path:
    """Return the persistent data directory (defaults to repo root when unset)."""
    override = os.environ.get("AJIA_HARNESS_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return BASE_DIR


def get_runtime_dir() -> Path:
    return get_data_dir() / "runtime"


def get_log_dir() -> Path:
    return get_data_dir() / "logs"


def resolve_roles_file(roles_file: str | Path | None = None) -> Path:
    """Resolve trusted agents.json path: explicit -> CLI_ROLES_FILE -> data_dir -> repo default."""
    if roles_file is not None:
        return Path(roles_file)
    env_path = os.environ.get("CLI_ROLES_FILE", "").strip()
    if env_path:
        return Path(env_path).expanduser()
    data_cfg = get_data_dir() / "agents.json"
    if data_cfg.is_file():
        return data_cfg
    return BASE_DIR / "agents.json"


def resolve_cli_bin(agent: str) -> str:
    """Use the same executable for dispatch and preflight, including GUI launches."""
    if agent not in {"codex", "claude"}:
        raise ValueError("Unsupported CLI")
    override = os.environ.get(f"{agent.upper()}_BIN", "").strip()
    if override:
        path = os.path.expanduser(override)
        return os.path.abspath(path) if os.path.dirname(path) else path
    found = shutil.which(agent)
    if found:
        return os.path.abspath(found)
    home = Path.home()
    dirs = [home / ".local/bin", home / ".volta/bin", home / ".npm-global/bin"]
    if os.name != "nt":
        dirs.extend([
            Path("/opt/homebrew/bin"), Path("/usr/local/bin"), home / ".nvm/current/bin",
            home / ".local/share/fnm/aliases/default/bin", home / "Library/Application Support/fnm/aliases/default/bin",
        ])
        # Desktop launches often lack the PATH additions made by interactive shell startup files.
        versions = home / ".nvm/versions/node"
        try:
            installed = [p for p in versions.iterdir() if re.fullmatch(r"v\d+\.\d+\.\d+", p.name)]
        except OSError:
            installed = []
        for version in sorted(installed, key=lambda p: tuple(map(int, p.name[1:].split("."))), reverse=True):
            dirs.append(version / "bin")
    return shutil.which(agent, path=os.pathsep.join(map(str, dirs))) or agent


def cli_environment(executable: str) -> dict[str, str] | None:
    """Let npm launchers find a sibling Node runtime without changing the daemon's PATH."""
    if os.name == "nt" or not os.path.isabs(executable) or shutil.which("node"):
        return None
    directory = os.path.dirname(executable)
    if not shutil.which("node", path=directory):
        return None
    path = os.environ.get("PATH", os.defpath)
    return {**os.environ, "PATH": os.pathsep.join(filter(None, [path, directory]))}


def resolve_codex_bin() -> str:
    return resolve_cli_bin("codex")
