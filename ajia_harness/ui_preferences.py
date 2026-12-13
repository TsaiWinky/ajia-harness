"""Persistent console UI preferences (e.g. display language) shared across runtimes."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

from .paths import get_runtime_dir
from .platform_support import open_without_following

PREFERENCES_FILENAME = "ui_preferences.json"
VALID_LOCALES = ("zh", "en")

_PREFERENCES_LOCK = threading.Lock()


def parse_locale(value: Any) -> str | None:
    """Return normalized locale ('zh' or 'en') or None if invalid."""
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in VALID_LOCALES else None


def validate_ui_preferences_update(raw: Any) -> dict[str, str]:
    """Validate an incoming UI preferences update payload."""
    if not isinstance(raw, dict):
        raise ValueError("Expected a JSON object")
    locale = parse_locale(raw.get("locale"))
    if locale is None:
        raise ValueError("locale must be 'zh' or 'en'")
    return {"locale": locale}


def default_ui_preferences_path() -> Path:
    return get_runtime_dir() / PREFERENCES_FILENAME


def _read_unlocked(target: Path) -> dict[str, str]:
    try:
        fd = open_without_following(target)
    except OSError:
        return {}
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, UnicodeError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    prefs: dict[str, str] = {}
    locale = parse_locale(raw.get("locale"))
    if locale is not None:
        prefs["locale"] = locale
    return prefs


def read_ui_preferences(path: Path | None = None) -> dict[str, str]:
    """Read persisted UI preferences, returning an empty dict if missing or invalid."""
    target = path or default_ui_preferences_path()
    with _PREFERENCES_LOCK:
        return _read_unlocked(target)


def write_ui_preferences(updates: Any, path: Path | None = None) -> dict[str, str]:
    """Validate and atomically persist UI preferences."""
    validated = validate_ui_preferences_update(updates)
    target = path or default_ui_preferences_path()
    with _PREFERENCES_LOCK:
        merged = {**_read_unlocked(target), **validated}
        payload = (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        directory = None if os.name == "nt" else os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        temp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=target.parent,
                prefix=f".{target.name}.",
                delete=False,
            ) as temp:
                temp_path = Path(temp.name)
                temp.write(payload)
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(temp_path, target)
            temp_path = None
            if directory is not None:
                os.fsync(directory)
        finally:
            if directory is not None:
                with suppress(OSError):
                    os.close(directory)
            if temp_path is not None:
                with suppress(OSError):
                    temp_path.unlink()
        return dict(merged)
