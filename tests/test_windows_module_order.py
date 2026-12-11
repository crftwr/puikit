"""The Windows-only modules bind every name their top level reads.

windows_backend.py cannot be imported off Windows (_win32_native calls
ctypes.WinDLL at import), so a module-level line that reads a name before
the import binding it passes every test on macOS and Linux and fails only
on Windows, at import: PuiKit 1.53.0 and 1.54.0 shipped `_SCENES = (Shader,
Scene)` above `from ..background import Scene, Shader, ...`, and the Windows
backend could not be loaded at all. This reads the source instead of
importing it.
"""

import ast
import builtins
import pathlib

import pytest

BACKENDS = pathlib.Path(__file__).resolve().parent.parent / "puikit" / "backends"
WINDOWS_ONLY = sorted(
    [BACKENDS / "windows_backend.py"]
    + [p for p in BACKENDS.glob("_win32_*.py")]
    + [p for p in BACKENDS.glob("_d3d_*.py")]
)


def _reads(stmt):
    """Names read when a top-level statement runs (not inside a def, class body
    other than its bases/decorators, lambda or comprehension)."""
    found = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node):
            for expr in node.decorator_list + node.args.defaults + node.args.kw_defaults:
                if expr is not None:
                    self.visit(expr)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, node):
            for expr in node.bases + node.decorator_list:
                self.visit(expr)

        def visit_Lambda(self, node):
            pass

        def visit_ListComp(self, node):
            pass

        visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp

        def visit_AnnAssign(self, node):
            if node.value is not None:
                self.visit(node.value)

        def visit_Name(self, node):
            if isinstance(node.ctx, ast.Load):
                found.append(node)

    Visitor().visit(stmt)
    return found


def _binds(stmt):
    names = set()
    for node in ast.walk(stmt):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((a.asname or a.name).split(".")[0] for a in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names


@pytest.mark.parametrize("path", WINDOWS_ONLY, ids=lambda p: p.name)
def test_top_level_reads_only_bound_names(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    bound = set(dir(builtins)) | {"__file__", "__name__", "__doc__", "__spec__"}
    early = []
    for stmt in tree.body:
        # A conditional block (if / try) may bind and read in its own order;
        # count what it binds as bound for what it reads.
        own = _binds(stmt) if isinstance(stmt, (ast.If, ast.Try)) else set()
        for name in _reads(stmt):
            if name.id not in bound and name.id not in own:
                early.append(f"line {name.lineno}: {name.id}")
        bound |= _binds(stmt)
    assert not early, f"{path.name} reads before binding: {early}"
