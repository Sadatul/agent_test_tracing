"""Tree-sitter layer: find tests, fixtures, the calls inside them, and definition spans."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Node, Parser

_PARSER = Parser(Language(tree_sitter_python.language()))
_SKIPPED_DIRS = {"node_modules", "__pycache__", "venv", "site-packages"}
# Code in these runs as part of the module or class around them.
_TRANSPARENT_BLOCKS = {
    "block", "if_statement", "elif_clause", "else_clause", "try_statement", "except_clause",
}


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
class FixtureRequest:
    """A fixture name used by a test or another fixture, usually as a parameter."""

    line: int
    column: int
    text: str


@dataclass(frozen=True)
class TestFunction:
    name: str
    path: Path
    starting_line: int
    calls: tuple[Call, ...]
    classes: tuple[str, ...]
    requests: tuple[FixtureRequest, ...]
    # Names `parametrize` gives values to. They replace fixtures of the same name.
    parametrized: frozenset[str]


@dataclass(frozen=True)
class FixtureFunction:
    # The name tests use, which `@pytest.fixture(name=...)` can make differ from the function's.
    name: str
    function_name: str
    path: Path
    starting_line: int
    total_lines: int
    classes: tuple[str, ...]
    autouse: bool
    requests: tuple[FixtureRequest, ...]


@dataclass(frozen=True)
class ImportedName:
    """A name from a module-level `from ... import`. For `*`, the position is the module's."""

    line: int
    column: int
    name: str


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
    """Return the tests in `path` with their calls and the fixtures they ask for."""
    source = path.read_bytes()
    lines = source.split(b"\n")
    module = _PARSER.parse(source).root_node
    tests = []
    for function in filter(_is_test, _functions(module)):
        requests, parametrized = [], set()
        # Marks can ask for fixtures by name, or supply values that take a fixture's place.
        for mark in _marks(function, module):
            if _last_name(mark) == "usefixtures":
                requests += [
                    _request(n, _string_value(n), lines)
                    for n in _arguments(mark)[0]
                    if n.type == "string"
                ]
            elif _last_name(mark) == "parametrize":
                parametrized |= _parametrized_names(mark)
        # `@patch` fills the first parameters with mocks, so fixtures start after those.
        requests += list(_parameters(function, lines))[_mock_count(function):]
        tests.append(
            TestFunction(
                name=function.name,
                path=path,
                starting_line=function.node.start_point.row + 1,
                calls=tuple(_calls_in(function.node, lines)),
                classes=function.class_names,
                requests=tuple(requests),
                parametrized=frozenset(parametrized),
            )
        )
    return tests


def find_fixtures(path: Path) -> list[FixtureFunction]:
    """Return the fixtures defined in `path`, not the ones it imports."""
    source = path.read_bytes()
    lines = source.split(b"\n")
    fixtures = []
    for function in _functions(_PARSER.parse(source).root_node):
        decorator = _fixture_decorator(function)
        if decorator is None:
            continue
        # Keywords such as `name=` and `autouse=`. A bare `@pytest.fixture` has none.
        options = _arguments(decorator)[1] if decorator.type == "call" else {}
        start, end = function.node.start_point.row + 1, function.node.end_point.row + 1
        fixtures.append(
            FixtureFunction(
                name=_string_value(options["name"]) if "name" in options else function.name,
                function_name=function.name,
                path=path,
                starting_line=start,
                total_lines=end - start + 1,
                classes=function.class_names,
                autouse="autouse" in options and options["autouse"].type == "true",
                requests=tuple(_parameters(function, lines)),
            )
        )
    return fixtures


def find_imported_names(path: Path) -> list[ImportedName]:
    """Return every name `path` imports with `from ... import`, whether a fixture or not.

    Plain `import module` is left out, as it does not make a fixture available by name.
    """
    source = path.read_bytes()
    lines = source.split(b"\n")
    found = []
    for node in _module_imports(_PARSER.parse(source).root_node):
        for imported in node.children_by_field_name("name"):
            alias = imported.child_by_field_name("alias")
            # With `x as y`, tests use `y`, but the position must be on `x` for Jedi to find it.
            original = imported.child_by_field_name("name") or imported
            position = _position(original.named_children[-1].start_point, lines)
            found.append(ImportedName(*position, _text(alias or original)))
        if any(c.type == "wildcard_import" for c in node.children):
            # `*` has no name to look up, so point at the last part of the module: `b` in `a.b`.
            module_name = node.child_by_field_name("module_name")
            module = [n for n in _walk(module_name) if n.type == "identifier"]
            if module:
                found.append(ImportedName(*_position(module[-1].start_point, lines), "*"))
    return found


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


@dataclass(frozen=True)
class _Scoped:
    """A function or class with its decorators and the classes around it, outermost first."""

    node: Node
    decorators: tuple[Node, ...]
    classes: tuple[_Scoped, ...]

    @property
    def name(self) -> str:
        return _field_text(self.node, "name")

    @property
    def class_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.classes)


def _functions(scope: Node, classes: tuple[_Scoped, ...] = ()) -> Iterator[_Scoped]:
    """Yield functions at module level (also under if/try) and in classes, not nested ones."""
    for child in scope.named_children:
        decorators: tuple[Node, ...] = ()
        if child.type == "decorated_definition":
            # Tree-sitter wraps a decorated function or class in an extra node; unwrap it.
            decorators = tuple(c for c in child.children if c.type == "decorator")
            child = child.child_by_field_name("definition")
        if child.type == "function_definition":
            yield _Scoped(child, decorators, classes)
        elif child.type == "class_definition":
            around = (*classes, _Scoped(child, decorators, classes))
            yield from _functions(child.child_by_field_name("body"), around)
        elif child.type in _TRANSPARENT_BLOCKS:
            yield from _functions(child, classes)


def _module_imports(scope: Node) -> Iterator[Node]:
    """Yield `from ... import` statements at module level, not those inside functions."""
    for child in scope.named_children:
        if child.type == "import_from_statement":
            yield child
        elif child.type in _TRANSPARENT_BLOCKS:
            yield from _module_imports(child)


def _is_test(function: _Scoped) -> bool:
    # Fixtures may be called `test_*` too, but pytest does not run them as tests.
    return (
        function.name.startswith("test")
        and all(_is_test_class(c) for c in function.classes)
        and _fixture_decorator(function) is None
    )


def _is_test_class(scoped: _Scoped) -> bool:
    bases = scoped.node.child_by_field_name("superclasses")
    return scoped.name.startswith("Test") or (bases is not None and "TestCase" in _text(bases))


def _fixture_decorator(function: _Scoped) -> Node | None:
    """Return the expression in `@pytest.fixture` or `@pytest.fixture(...)`, if there is one."""
    for decorator in function.decorators:
        expression = decorator.named_children[0]
        if _last_name(expression) == "fixture":
            return expression
    return None


def _parameters(function: _Scoped, lines: list[bytes]) -> Iterator[FixtureRequest]:
    """Yield the parameters pytest fills in: those without a default, except self/cls."""
    names = []
    for node in function.node.child_by_field_name("parameters").named_children:
        # `x: int` wraps the name `x`. Defaults, `*args` and `**kwargs` are other node types,
        # so they are skipped.
        if node.type == "typed_parameter":
            node = node.named_children[0]
        if node.type == "identifier":
            names.append(node)
    is_static = any(_text(d.named_children[0]) == "staticmethod" for d in function.decorators)
    if function.classes and not is_static:
        # Drop self/cls.
        names = names[1:]
    for node in names:
        yield _request(node, _text(node), lines)


def _mock_count(function: _Scoped) -> int:
    """Count the mocks that `@patch` decorators pass in before any fixture."""
    count = 0
    for decorator in function.decorators:
        call = decorator.named_children[0]
        if call.type != "call":
            continue
        callee = _text(call.child_by_field_name("function"))
        # `patch(target, new)` and `patch.object(target, name, new)` pass nothing in.
        if callee == "patch" or callee.endswith(".patch"):
            position_of_new = 1
        elif callee == "patch.object" or callee.endswith(".patch.object"):
            position_of_new = 2
        else:
            continue
        positional, keywords = _arguments(call)
        # Without a replacement value, `patch` creates a mock and passes it to the test.
        count += len(positional) <= position_of_new and "new" not in keywords
    return count


def _marks(function: _Scoped, module: Node) -> Iterator[Node]:
    """Yield the mark calls that apply to a test: on its module, its classes and itself."""
    # Marks assigned to `pytestmark`, alone or in a list, in the module or a class body.
    for scope in (module, *(c.node.child_by_field_name("body") for c in function.classes)):
        for statement in scope.named_children:
            assignment = statement.named_children[0] if statement.named_children else None
            if (
                statement.type == "expression_statement"
                and assignment.type == "assignment"
                and _field_text(assignment, "left") == "pytestmark"
            ):
                value = assignment.child_by_field_name("right")
                if value is not None:
                    marks = value.named_children if value.type in ("list", "tuple") else [value]
                    yield from (m for m in marks if m.type == "call")
    # Marks written as decorators. Other decorators are yielded too; callers check the name.
    for scoped in (*function.classes, function):
        for decorator in scoped.decorators:
            if decorator.named_children[0].type == "call":
                yield decorator.named_children[0]


def _parametrized_names(mark: Node) -> set[str]:
    """Return the names that `parametrize` gives values to directly, not through a fixture."""
    positional, keywords = _arguments(mark)
    argnames = positional[0] if positional else keywords.get("argnames")
    if argnames is None:
        return set()
    # Either `"a, b"` or `["a", "b"]`.
    if argnames.type == "string":
        names = {n.strip() for n in _string_value(argnames).split(",")}
    else:
        names = {_string_value(n) for n in argnames.named_children if n.type == "string"}
    # `indirect` names are passed to the fixture, so it still runs: either a list of names,
    # or True for all of them.
    indirect = positional[2] if len(positional) > 2 else keywords.get("indirect")
    if indirect is None:
        return names
    if indirect.type in ("list", "tuple"):
        return names - {_string_value(n) for n in indirect.named_children if n.type == "string"}
    return set() if indirect.type == "true" else names


def _arguments(call: Node) -> tuple[list[Node], dict[str, Node]]:
    """Split a call's arguments into positional ones and keywords."""
    positional, keywords = [], {}
    for argument in call.child_by_field_name("arguments").named_children:
        if argument.type == "keyword_argument":
            keywords[_field_text(argument, "name")] = argument.child_by_field_name("value")
        elif argument.type != "comment":
            positional.append(argument)
    return positional, keywords


def _last_name(expression: Node) -> str:
    """Return `c` for the expressions `c`, `a.b.c` and `a.b.c(...)`."""
    if expression.type == "call":
        expression = expression.child_by_field_name("function")
    return _text(expression).rpartition(".")[2]


def _request(node: Node, name: str, lines: list[bytes]) -> FixtureRequest:
    """Build a request for the fixture `name`, located at `node`."""
    return FixtureRequest(*_position(node.start_point, lines), name)


def _string_value(node: Node) -> str:
    """Return the text of a string literal without its quotes."""
    return "".join(_text(c) for c in node.named_children if c.type == "string_content")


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
