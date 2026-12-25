"""Check runtime dependencies without importing or starting any service."""
from __future__ import annotations

import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
from pathlib import Path

import pytest


PACKAGE = Path(__file__).resolve().parents[1] / "ajia_harness"
# Dependencies may stay within a layer or point down the list. Classify new modules explicitly.
LAYERS = (
    {"server", "daemon", "ctl"},
    {"preflight", "model_view", "ui_payload", "ui_preferences"},
    {"cli_orchestrator", "lifecycle_hooks", "task_engine"},
    {"worktree_manager", "cli_spec", "handoff", "review_policy"},
    {"paths", "platform_support", "diff_parser", "wire_logger", "__init__"},
)


class Imports(ast.NodeVisitor):
    """Collect internal imports, including imports inside functions and conditional fallbacks."""

    def __init__(self, package: str, modules: set[str]):
        self.package = package
        self.modules = modules
        self.edges: dict[str, int] = {}
        self.typing: set[str] = set()
        self.type_flags: set[str] = set()

    def visit_If(self, node: ast.If) -> None:
        test = node.test
        inverted = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
        if inverted:
            test = test.operand
        if (isinstance(test, ast.Name) and test.id in self.type_flags) or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
            and isinstance(test.value, ast.Name) and test.value.id in self.typing
        ):
            for child in node.body if inverted else node.orelse:
                self.visit(child)
        else:
            self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "typing":
                self.typing.add(alias.asname or alias.name)
            if alias.name in self.modules:
                self.edges.setdefault(alias.name, node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        base = resolve_name("." * node.level + (node.module or ""), self.package)
        for alias in node.names:
            if base == "typing" and alias.name == "TYPE_CHECKING":
                self.type_flags.add(alias.asname or alias.name)
            # "from . import paths" loads a module, "from .paths import BASE_DIR" loads a symbol.
            child = f"{base}.{alias.name}"
            target = child if child in self.modules else base
            if target in self.modules:
                self.edges.setdefault(target, node.lineno)


def dependencies(root: Path) -> dict[str, dict[str, int]]:
    files = {}
    for path in root.rglob("*.py"):
        name = ".".join(path.relative_to(root.parent).with_suffix("").parts).removesuffix(".__init__")
        files[name] = path
    graph = {}
    for name, path in files.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        imports = Imports(package, set(files))
        imports.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        graph[name] = imports.edges
    return graph


def check_cycles(graph: dict[str, dict[str, int]]) -> None:
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        path = list(reversed(error.args[1]))  # graphlib reports successors, show imports instead.
        edges = [f"{a}:{graph[a][b]}" for a, b in zip(path, path[1:])]
        raise AssertionError("Runtime import cycle: " + " -> ".join([*edges, path[-1]])) from None


def test_runtime_imports_are_acyclic_and_respect_layers():
    graph = dependencies(PACKAGE)
    check_cycles(graph)
    layers = {"ajia_harness" if name == "__init__" else f"ajia_harness.{name}": i
              for i, names in enumerate(LAYERS) for name in names}
    assert set(graph) == set(layers), "Classify new modules and remove stale entries in LAYERS"
    violations = [
        f"{src}:{line} imports {dst}" for src, imports in graph.items()
        for dst, line in imports.items() if layers[src] > layers[dst]
    ]
    assert not violations, "Reverse dependencies:\n" + "\n".join(violations)


def test_import_check_distinguishes_runtime_edges_from_type_hints(tmp_path):
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "a.py").write_text("from . import b as dep\n", encoding="utf-8")
    (root / "b.py").write_text("def run():\n    import pkg.c as c\n", encoding="utf-8")
    hints = (
        "import typing as t\nfrom typing import TYPE_CHECKING as TC\n"
        "if TC:\n    from . import a\nif t.TYPE_CHECKING:\n    import pkg.b\n"
    )
    (root / "c.py").write_text(hints, encoding="utf-8")
    assert dependencies(root) == {"pkg.a": {"pkg.b": 1}, "pkg.b": {"pkg.c": 2}, "pkg.c": {}}
    (root / "c.py").write_text(hints + "else:\n    from pkg.a import run\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="Runtime import cycle:") as error:
        check_cycles(dependencies(root))
    assert all(edge in str(error.value) for edge in ["pkg.a:1", "pkg.b:2", "pkg.c:8"])
