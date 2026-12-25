"""Offline checks for repository-local links, installation and bilingual examples."""
from __future__ import annotations

import ast
import re
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
MIN_PYTHON = PROJECT["requires-python"].removeprefix(">=")
READMES = [ROOT / name for name in ("README.md", "README.en.md")]

# Inline links, reference definitions and the HTML navigation/images used by the READMEs.
LINK = re.compile(
    r"""\]\(\s*<?([^>\s)]+)|^ {0,3}\[[^\]\n]+\]:\s*<?([^>\s]+)|\b(?:href|src)\s*=\s*["']([^"']+)["']""",
    re.M | re.I,
)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\1[ \t]*$", re.M | re.S)


def prose(path: Path) -> str:
    """Keep source line numbers when removing examples."""
    text = path.read_text(encoding="utf-8")
    return FENCE.sub(lambda match: "\n" * match[0].count("\n"), text)


def heading_ids(text: str) -> set[str]:
    ids = set(re.findall(r"""<(?:a|h[1-6])\s+(?:name|id)=["']([^"']+)["']""", text))
    for heading in re.findall(r"^#{1,6}\s+(.+)$", text, re.M):
        base = re.sub(r"[^\w -]", "", heading.strip().lower()).replace(" ", "-")
        slug = base
        number = 0
        while slug in ids:
            number += 1
            slug = f"{base}-{number}"
        ids.add(slug)
    return ids


def link_errors(root: Path, path: Path) -> list[str]:
    text = re.sub(r"`+[^`\n]+`+", "", prose(path))
    errors = []
    for match in LINK.finditer(text):
        href = next(value for value in match.groups() if value is not None)
        link = urlsplit(href)
        if link.scheme in {"https", "http", "mailto"} or link.netloc:
            continue
        target = (path.parent / unquote(link.path)).resolve() if link.path else path
        anchor = unquote(link.fragment)
        if link.scheme or not target.is_relative_to(root) or not target.exists():
            reason = "missing or outside repository"
        elif anchor and target.suffix == ".md" and anchor not in heading_ids(prose(target)):
            reason = "unknown heading"
        elif lines := re.fullmatch(r"L(\d+)(?:-L(\d+))?", anchor):
            start, end = int(lines[1]), int(lines[2] or lines[1])
            if target.is_file() and 1 <= start <= end <= len(target.read_bytes().splitlines()):
                continue
            reason = "invalid line range"
        else:
            continue
        line = text.count("\n", 0, match.start()) + 1
        errors.append(f"{path.relative_to(root)}:{line}: {href} ({reason})")
    return errors


def test_documentation_links():
    if (ROOT / ".git").exists():
        # Include new docs in a worktree, but ignore local notes and dependency folders.
        names = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "*.md"],
            cwd=ROOT, text=True, encoding="utf-8",
        )
        docs = {ROOT / name for name in names.split("\0") if name}
    else:  # Source archives have no Git metadata.
        docs = set(ROOT.glob("*.md"))
        for dirname in ("docs", "rules", "skills"):
            docs.update((ROOT / dirname).rglob("*.md"))
    errors = [error for path in sorted(docs) for error in link_errors(ROOT, path)]
    assert not errors, "\n" + "\n".join(errors)


def test_link_guard_covers_images_fragments_references_and_fenced_examples(tmp_path):
    page = tmp_path / "page.md"
    page.write_text(
        "# 快速开始\n[中文](#快速开始) [other](#missing)\n![image](lost.png)\n"
        "```md\n[ignore](example.md)\n```\n"
        '<a href="other%20page.md#install">Install</a>\n'
        "[code]: module.py#L1-L3\n[escape](../outside)\n", encoding="utf-8",
    )
    (tmp_path / "other page.md").write_text("# Install\n", encoding="utf-8")
    (tmp_path / "module.py").write_text("pass\n", encoding="utf-8")
    assert [issue.split(" (")[0] for issue in link_errors(tmp_path, page)] == [
        "page.md:2: #missing", "page.md:3: lost.png", "page.md:8: module.py#L1-L3", "page.md:9: ../outside",
    ]


def test_python_baseline_matches_bootstrap_installation_and_ci():
    minimum = tuple(map(int, MIN_PYTHON.split(".")))
    assert minimum == (3, 11), "Review supported versions before changing the installation floor"
    for path in [*READMES, ROOT / "docs/install-antigravity.md", ROOT / "scripts/run-python.sh",
                 ROOT / "scripts/bootstrap-python.py"]:
        text = path.read_text(encoding="utf-8")
        versions = re.findall(r"Python (\d+\.\d+)(?:\+| or later)", text)
        assert set(versions) == {MIN_PYTHON}, path
    bootstrap = ast.parse((ROOT / "scripts/bootstrap-python.py").read_text(encoding="utf-8"))
    assert any(isinstance(node, ast.Compare) and ast.unparse(node) == f"sys.version_info < {minimum}"
               for node in ast.walk(bootstrap))
    workflow = (ROOT / ".github/workflows/quality.yml").read_text(encoding="utf-8")
    versions = re.search(r"^\s*python: (\[.*\])$", workflow, re.M)
    assert versions and set(ast.literal_eval(versions[1])) >= {"3.11", "3.12", "3.13", "3.14"}


def test_bilingual_install_and_development_instructions():
    commands = []
    for path in READMES:
        text = path.read_text(encoding="utf-8")
        assert "Bash" in text and "Git" in text
        assert f"agy plugin install {PROJECT['urls']['Repository']}" in text
        for link in ("docs/install-antigravity.md", "agents.example.json", "PRIVACY.md"):
            assert f"]({link}" in text
        shell = re.findall(r"^```bash\n(.*?)^```", text, re.M | re.S)
        assert any("node mcp_app/build.mjs --check" in block for block in shell)
        commands.append((shell, re.findall(r"`((?:python3? |node |pnpm ).+?)`", text)))
    assert commands[0] == commands[1]
