# Tests for rules that the source files themselves have to follow
import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from confluence_tool import __version__

ROOT = Path(__file__).parent.parent
MODULES = [ROOT / "main.py", *sorted((ROOT / "confluence_tool").glob("*.py"))]


def strings(tree: ast.AST) -> Iterator[ast.Constant]:
    """Yield every string in a module except the docstrings."""
    docstrings = {
        id(node.body[0].value) for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef))
        and node.body and isinstance(node.body[0], ast.Expr)
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) \
                and id(node) not in docstrings:
            yield node


@pytest.mark.parametrize("path", MODULES, ids=lambda path: path.name)
def test_messages_are_ascii(path: Path) -> None:
    """A console or job log with another code page shows anything else as garbage."""
    found = [
        f"line {node.lineno}: {node.value!r}"
        for node in strings(ast.parse(path.read_text(encoding="utf-8")))
        if not node.value.isascii()
        # The end of a cut preview in a CSV file, and what a repaired line is joined with.
        and node.value not in ("\u2026", "\u2028")
    ]
    assert found == []


@pytest.mark.parametrize(
    "path", [*MODULES, *sorted((ROOT / "tests").glob("*.py"))], ids=lambda path: path.name,
)
def test_version_in_the_header_is_the_version_of_the_package(path: Path) -> None:
    header = re.search(r"^# Version: (.*)$", path.read_text(encoding="utf-8"), re.M)
    if path in MODULES or header:
        assert header and header[1] == __version__
