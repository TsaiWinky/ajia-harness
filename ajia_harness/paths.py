"""Portable path and binary resolution for Ajia Harness."""

from __future__ import annotations

import hashlib
import os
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


def resolve_codex_bin() -> str:
    """Resolve the codex CLI binary without hardcoded user paths."""
    override = os.environ.get("CODEX_BIN", "").strip()
    if override:
        return override
    found = shutil.which("codex")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "codex"
    if local_bin.is_file():
        return str(local_bin)
    return "codex"
