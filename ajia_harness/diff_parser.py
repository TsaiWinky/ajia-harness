"""Parse Git's unified diff previews without discarding display metadata."""

from __future__ import annotations

import re
from typing import Any

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_QUOTED = r'"(?:\\.|[^"\\])*"'
_TRUNCATION_MARKER = re.compile(r"^\.\.\. \[truncated \d+ chars\]\r?$", re.MULTILINE)


def _path(value: str, strip_prefix: bool = False) -> str:
    value = value.strip()
    if value.startswith('"') and value.endswith('"'):
        # Git quotes bytes, including octal-escaped UTF-8 sequences.
        raw = bytearray()
        escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}
        for match in re.finditer(r"\\([0-7]{1,3}|.)|([^\\]+)", value[1:-1]):
            escaped, literal = match.groups()
            if literal is not None:
                raw.extend(literal.encode("utf-8"))
            elif escaped[0] in "01234567":
                raw.append(int(escaped, 8))
            else:
                raw.extend(bytes([escapes[escaped]]) if escaped in escapes else escaped.encode("utf-8"))
        value = raw.decode("utf-8", errors="replace")
    if strip_prefix and value.startswith(("a/", "b/")):
        value = value[2:]
    return value


def _file(path: str) -> dict[str, Any]:
    return dict(path=path, old_path=None, status="modified", additions=0,
                deletions=0, is_binary=False, hunks=[])


def parse_unified_diff(diff_preview: str, changed_files: list[str] | None = None) -> dict[str, Any]:
    """Return structured files, hunks and line numbers from a possibly cut-off diff."""
    marker = _TRUNCATION_MARKER.search(diff_preview)
    preview = diff_preview[:marker.start()] if marker else diff_preview
    return _parse_unified_diff(preview, bool(marker), changed_files)


def _parse_unified_diff(
    preview: str, truncated: bool, changed_files: list[str] | None = None,
    boundaries: list[tuple[int, dict[str, Any] | None]] | None = None,
) -> dict[str, Any]:
    files: list[dict[str, Any]] = []
    current = None
    hunk = None
    old_line = new_line = old_left = new_left = 0
    lines = preview.splitlines()
    last_idx = len(lines) - 1
    for idx, line in enumerate(lines):
        trailing_cut = truncated and idx == last_idx
        if line.startswith("diff --git "):
            if boundaries is not None:
                # Even a cut-off header ends the preceding file's patch.
                boundaries.append((idx, None))
            names = line[len("diff --git "):]
            match = re.fullmatch(rf'({_QUOTED}|a/.*?) ({_QUOTED}|b/.*)', names)
            if trailing_cut or (truncated and not match):
                current = None
                hunk = None
                continue
            old, new = (_path(s, True) for s in match.groups()) if match else (names, names)
            current = _file(new)
            if boundaries is not None:
                boundaries[-1] = (idx, current)
            if old != new:
                current.update(old_path=old, status="renamed")
            files.append(current)
            hunk = None
            continue
        if hunk is not None and (old_left or new_left or line.startswith("\\")):
            kind = {" ": "context", "+": "add", "-": "del", "\\": "meta"}.get(line[:1])
            if kind:
                hunk["lines"].append(dict(type=kind,
                    old_line=old_line if kind in {"context", "del"} else None,
                    new_line=new_line if kind in {"context", "add"} else None,
                    content=line if kind == "meta" else line[1:]))
                if kind in {"context", "del"}:
                    old_line += 1
                    old_left = max(0, old_left - 1)
                if kind in {"context", "add"}:
                    new_line += 1
                    new_left = max(0, new_left - 1)
                current["additions"] += kind == "add"
                current["deletions"] += kind == "del"
                continue
        if trailing_cut and line.startswith(("rename from ", "rename to ", "--- ", "+++ ")):
            continue
        if line.startswith("--- ") and (current is None or hunk is not None):
            current = _file(_path(line[4:].split("\t", 1)[0], True))
            if boundaries is not None:
                boundaries.append((idx, current))
            files.append(current)
            hunk = None
        if current is None:
            continue
        if line.startswith("new file mode "):
            current["status"] = "added"
        elif line.startswith("deleted file mode "):
            current["status"] = "deleted"
        elif line.startswith("rename from "):
            current.update(old_path=_path(line[12:]), status="renamed")
        elif line.startswith("rename to "):
            current.update(path=_path(line[10:]), status="renamed")
        elif line.startswith("--- "):
            old = _path(line[4:].split("\t", 1)[0], True)
            if old == "/dev/null":
                current["status"] = "added"
        elif line.startswith("+++ "):
            new = _path(line[4:].split("\t", 1)[0], True)
            if new == "/dev/null":
                current["status"] = "deleted"
            else:
                if current["path"] != new and current["status"] == "modified":
                    current.update(old_path=current["path"], status="renamed")
                current["path"] = new
        elif line.startswith(("Binary files ", "GIT binary patch")):
            current["is_binary"] = True
        elif match := _HUNK.match(line):
            a, b, c, d = match.groups()
            old_line, old_left, new_line, new_left = int(a), int(b or 1), int(c), int(d or 1)
            hunk = dict(header=line, old_start=old_line, old_count=old_left,
                        new_start=new_line, new_count=new_left, lines=[])
            current["hunks"].append(hunk)
    paths = {entry["path"] for entry in files}
    for path in changed_files or []:
        if path not in paths:
            files.append(_file(path))
            paths.add(path)
    return dict(files=files, total_additions=sum(f["additions"] for f in files),
                total_deletions=sum(f["deletions"] for f in files),
                total_files=len(files), truncated=truncated)


def read_approval_diff_preview(
    preview: str, changed_files: list[str], file_path: str | None, offset: int, max_chars: int,
) -> dict[str, Any]:
    """Return the archived patch for the requested file and indicate how much was retained."""
    fields = {"file_path": file_path, "changed_files": changed_files, "source": "approval_preview_fallback"}
    if not file_path:
        parsed = parse_unified_diff(preview, changed_files)
        return {**fields, "diff": preview[offset:offset + max_chars], "parsed_diff": parsed,
                "truncated": len(preview) > offset + max_chars or parsed["truncated"]}

    marker = _TRUNCATION_MARKER.search(preview)
    retained = preview[:marker.start()] if marker else preview
    boundaries: list[tuple[int, dict[str, Any] | None]] = []
    _parse_unified_diff(retained, bool(marker), boundaries=boundaries)
    matched = next((i for i, (_, file) in enumerate(boundaries) if file and file["path"] == file_path), None)
    if matched is None:
        matched = next((i for i, (_, file) in enumerate(boundaries) if file and file["old_path"] == file_path), None)
    if matched is None:
        return {**fields, "diff": "", "parsed_diff": parse_unified_diff(""), "truncated": False,
                "archive_status": "missing"}

    start, _ = boundaries[matched]
    is_last = matched + 1 == len(boundaries)
    end = boundaries[matched + 1][0] if not is_last else None
    patch = "".join(retained.splitlines(keepends=True)[start:end])
    archive_partial = is_last and marker is not None
    if archive_partial:
        # The archive writer inserts a newline before the truncation marker.
        patch = patch.removesuffix("\n")
    chunk = patch[offset:offset + max_chars]
    truncated = archive_partial or offset + len(chunk) < len(patch)
    return {**fields, "diff": chunk, "parsed_diff": _parse_unified_diff(chunk, truncated),
            "truncated": truncated, "archive_status": "partial" if archive_partial else "complete"}
