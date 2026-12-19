"""Pytest layer: find the fixture that a name refers to, using pytest's lookup rules."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from functools import lru_cache
from pathlib import Path

from .resolver import Resolver
from .syntax import (
    FixtureFunction, FixtureRequest, TestFunction, find_fixtures, find_imported_names,
)

# Provided by pytest itself, so they are library code.
BUILTIN_FIXTURES = frozenset({
    "cache", "capfd", "capfdbinary", "caplog", "capsys", "capsysbinary", "capteesys",
    "doctest_namespace", "monkeypatch", "pytestconfig", "pytester", "record_property",
    "record_testsuite_property", "record_xml_attribute", "recwarn", "request", "subtests",
    "testdir", "tmp_path", "tmp_path_factory", "tmpdir", "tmpdir_factory",
})


class FixtureFinder:
    """Match the fixture names a test asks for to the fixtures that pytest would run.

    Nothing is executed: the rules pytest applies at runtime are repeated on the source.
    """

    def __init__(self, resolver: Resolver):
        self._resolver = resolver
        # Many tests share a file or conftest.py, so each file is only read once.
        self._in_file = lru_cache(maxsize=None)(self._find_in_file)

    def requests(self, test: TestFunction) -> list[FixtureRequest]:
        """Return the fixtures pytest sets up for `test`: autouse ones, then requested ones."""
        # Reversed so that conftest.py fixtures come before the test file's own, as in pytest.
        # dict.fromkeys drops repeated names but, unlike a set, keeps the order.
        autouse = dict.fromkeys(f.name for f in reversed(self._visible(test)) if f.autouse)
        # Nothing in the test mentions an autouse fixture, so point at its `def` line.
        return [FixtureRequest(test.starting_line, 0, name) for name in autouse] + [
            *test.requests
        ]

    def find(
        self, test: TestFunction, name: str, requester: FixtureFunction | None = None
    ) -> FixtureFunction | None:
        """Return the fixture called `name` that is nearest to `test`.

        The search starts at the test even when another fixture asks, so a test file can
        override what a conftest.py fixture uses. A fixture asking for its own name gets
        the one it overrides.
        """
        found = [f for f in self._visible(test) if f.name == name]
        # Skip the requester itself and everything nearer to the test than it.
        if requester in found:
            found = found[found.index(requester) + 1:]
        return found[0] if found else None

    def _visible(self, test: TestFunction) -> list[FixtureFunction]:
        """Return the fixtures `test` can use, nearest first."""
        # A fixture in a class is only visible to tests in that class or in classes nested in
        # it, so its classes must be the first ones of the test's. Outside a class there are
        # none, which always matches.
        own = [f for f in self._in_file(test.path) if f.classes == test.classes[: len(f.classes)]]
        # The more classes around a fixture, the nearer it is to the test.
        visible = sorted(own, key=lambda f: -len(f.classes))
        # Then every conftest.py from the test's folder up to the project root.
        for folder in test.path.parents:
            conftest = folder / "conftest.py"
            if conftest.is_file() and conftest != test.path:
                visible += [f for f in self._in_file(conftest) if not f.classes]
            if folder == self._resolver.root:
                break
        return visible

    def _find_in_file(self, path: Path) -> list[FixtureFunction]:
        """Return the fixtures defined in or imported into `path`."""
        # A later definition replaces an earlier one, and any of them replaces an import.
        found = {(f.classes, f.name): f for f in self._imported(path, {path})}
        found |= {(f.classes, f.name): f for f in find_fixtures(path)}
        return list(found.values())

    def _imported(self, path: Path, visited: set[Path]) -> Iterator[FixtureFunction]:
        """Yield the fixtures `path` imports, under the names tests there would use.

        `visited` holds the files already read through `import *`, so that files importing
        each other do not loop forever.
        """
        for imported in find_imported_names(path):
            # Where the name is defined. Empty for names from outside the project.
            for source, line in self._resolver.imported(path, imported.line, imported.column):
                if imported.name != "*":
                    # `from helpers import database`: keep it if a fixture starts on that line.
                    # Otherwise it is an ordinary function or class.
                    for fixture in find_fixtures(source):
                        if fixture.starting_line == line:
                            # `@pytest.fixture(name=...)` wins over `import ... as alias`.
                            has_custom_name = fixture.name != fixture.function_name
                            yield fixture if has_custom_name else replace(
                                fixture, name=imported.name
                            )
                elif source not in visited:
                    # `from helpers import *`: take all its fixtures and those it imports.
                    visited.add(source)
                    inner = [*self._imported(source, visited), *find_fixtures(source)]
                    # `import *` skips names that start with an underscore.
                    yield from (
                        f for f in inner if not f.classes and not f.function_name.startswith("_")
                    )
