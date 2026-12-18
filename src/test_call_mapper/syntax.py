"""Tree-sitter layer: find tests, the calls inside them, and definition spans."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Node, Parser

_PARSER = Parser(Language(tree_sitter_python.language()))
_SKIPPED_DIRS = {"node_modules", "__pycache__", "venv", "site-packages"}


@dataclass(frozen=True)
class Call:
    """A call expression. Lines are 1-based; columns are 0-based characters."""

    line: int
    column: int
    text: str
    # Position just inside the opening parenthesis.
    args_line: int
    args_column: int
    # False for callees with no name of their own, e.g. `factory()(x)`.
    has_name: bool


@dataclass(frozen=True)
class TestFunction:
    name: str
    path: Path
    calls: tuple[Call, ...]


def find_test_files(root: Path) -> list[Path]:
    """Return files matching pytest's default patterns, skipping hidden/vendored dirs."""
    files = {*root.rglob("test_*.py"), *root.rglob("*_test.py")}
    return sorted(
        f
        for f in files
        if f.is_file()
        and not any(p.startswith(".") or p in _SKIPPED_DIRS for p in f.relative_to(root).parts)
    )


def find_test_functions(path: Path) -> list[TestFunction]:
    source = path.read_bytes()
    lines = source.split(b"\n")
    return [
        TestFunction(_field_text(node, "name"), path, tuple(_calls_in(node, lines)))
        for node in _test_nodes(_PARSER.parse(source).root_node)
    ]


def calls_in_definition(path: Path, starting_line: int) -> tuple[Call, ...]:
    """Return the calls in the body of the function that starts on `starting_line`."""
    source = path.read_bytes()
    for node in _walk(_PARSER.parse(source).root_node):
        if node.type == "function_definition" and node.start_point.row + 1 == starting_line:
            return tuple(_calls_in(node, source.split(b"\n")))
    return ()


def definition_spans(path: Path) -> dict[int, tuple[int, int, bool]]:
    """Map each def/class line to (starting_line, total_lines, is_class), excluding decorators."""
    spans = {}
    for node in _walk(_PARSER.parse(path.read_bytes()).root_node):
        if node.type in ("function_definition", "class_definition"):
            start, end = node.start_point.row + 1, node.end_point.row + 1
            # Keyed by the name's line, which is what Jedi reports.
            spans[node.child_by_field_name("name").start_point.row + 1] = (
                start, end - start + 1, node.type == "class_definition"
            )
    return spans


def _walk(node: Node) -> Iterator[Node]:
    """Yield `node` and its descendants in source order."""
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _test_nodes(scope: Node) -> Iterator[Node]:
    """Yield test functions at module level (also under if/try) and in test classes."""
    for child in scope.named_children:
        decorators: list[Node] = []
        if child.type == "decorated_definition":
            decorators = [c for c in child.children if c.type == "decorator"]
            child = child.child_by_field_name("definition")
        if child.type == "function_definition":
            # Fixtures may be called `test_*` too, but pytest does not run them as tests.
            if _field_text(child, "name").startswith("test") and not any(
                "fixture" in _text(d) for d in decorators
            ):
                yield child
        elif child.type == "class_definition":
            bases = child.child_by_field_name("superclasses")
            if _field_text(child, "name").startswith("Test") or (
                bases is not None and "TestCase" in _text(bases)
            ):
                yield from _test_nodes(child.child_by_field_name("body"))
        elif child.type in (
            "block", "if_statement", "elif_clause", "else_clause", "try_statement", "except_clause",
        ):
            yield from _test_nodes(child)


def _calls_in(function: Node, lines: list[bytes]) -> Iterator[Call]:
    for node in _walk(function.child_by_field_name("body")):
        if node.type != "call":
            continue
        callee = node.child_by_field_name("function")
        name = callee.child_by_field_name("attribute") if callee.type == "attribute" else callee
        line, column = _position(name.start_point, lines)
        args = node.child_by_field_name("arguments")
        args_line, args_column = _position(args.start_point, lines)
        yield Call(
            line=line,
            column=column,
            text=" ".join(_text(callee).split()),
            args_line=args_line,
            args_column=args_column + 1,
            has_name=name.type == "identifier",
        )


def _position(point, lines: list[bytes]) -> tuple[int, int]:
    """Convert tree-sitter's 0-based row and byte column to a line and character column."""
    return point.row + 1, len(lines[point.row][: point.column].decode("utf-8"))


def _text(node: Node) -> str:
    return node.text.decode("utf-8")


def _field_text(node: Node, field: str) -> str:
    return _text(node.child_by_field_name(field))
