"""Follow calls recursively from a test and its fixtures through the project's own code."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .fixtures import BUILTIN_FIXTURES, FixtureFinder
from .resolver import Definition, Resolution, Resolver
from .syntax import Call, FixtureFunction, FixtureRequest, TestFunction, calls_in_definition


@dataclass(frozen=True)
class Step:
    """One call found while tracing. Depth 1 is a call written in the test itself."""

    depth: int
    caller: str
    caller_path: Path
    call: Call | FixtureRequest
    resolution: Resolution
    note: str = ""  # "fixture" if only the test's fixtures reach this call


@dataclass(frozen=True)
class _Callee:
    """Something to list and maybe follow: a call in the code, or a fixture pytest runs."""

    call: Call | FixtureRequest
    resolution: Resolution
    fixture: FixtureFunction | None = None  # set only for project fixtures


class Tracer:
    def __init__(self, resolver: Resolver):
        self._resolver = resolver
        self._finder = FixtureFinder(resolver)
        # Many tests reach the same functions, so each one is only analyzed once.
        self._callees_of = lru_cache(maxsize=None)(self._analyze)

    def trace(self, test: TestFunction) -> Iterator[Step]:
        """Yield every call reachable from `test` through project code, nearest first.

        The test's own calls come first, then what only its fixtures reach. Calls without a
        project definition are library calls: they are yielded but not followed. Each
        function is entered once per test, which makes recursion safe.
        """
        # Shared by both searches below, so that functions the test reaches are not
        # followed again from its fixtures.
        entered: set[Definition] = set()
        seen_sites = set()
        body = [_Callee(*c) for c in self._resolve_all(test.path, test.calls)]
        fixtures = self._fixtures(test, self._finder.requests(test))
        # Two breadth-first searches: first from the test's body, then from its fixtures.
        for callees, note in ((body, ""), (fixtures, "fixture")):
            queue = deque([(1, test.name, test.path, callees)])
            while queue:
                depth, caller, caller_path, callees = queue.popleft()
                for callee in callees:
                    call, resolution = callee.call, callee.resolution
                    definition = resolution.definition
                    # A nested function's calls also appear in the function around it.
                    site = (caller_path, call.line, call.column, definition)
                    if site in seen_sites:
                        continue
                    seen_sites.add(site)
                    yield Step(depth, caller, caller_path, call, resolution, note)
                    if definition is not None and definition not in entered:
                        entered.add(definition)
                        inner = [_Callee(*c) for c in self._callees_of(definition)]
                        # A fixture also runs the fixtures it asks for, before its own body.
                        if callee.fixture:
                            requests = callee.fixture.requests
                            inner = self._fixtures(test, requests, callee.fixture) + inner
                        queue.append((depth + 1, resolution.name, definition.path, inner))

    def _fixtures(
        self,
        test: TestFunction,
        requests: Iterable[FixtureRequest],
        requester: FixtureFunction | None = None,
    ) -> list[_Callee]:
        """Match each requested name to its fixture.

        `requester` is the fixture that is asking, or None when the test itself is.
        """
        found = []
        for request in requests:
            if request.text in test.parametrized:
                continue  # The test supplies the value, so no fixture runs.
            fixture = self._finder.find(test, request.text, requester)
            if fixture:
                definition = Definition(
                    fixture.path, fixture.function_name,
                    fixture.starting_line, fixture.total_lines, is_class=False,
                )
                found.append(_Callee(request, Resolution(definition), fixture))
            else:
                # Nothing in the project to follow: pytest's own fixture, or an unknown name.
                reason = "external" if request.text in BUILTIN_FIXTURES else "unresolved"
                found.append(_Callee(request, Resolution(None, reason)))
        return found

    def _analyze(self, definition: Definition) -> list[tuple[Call, Resolution]]:
        if definition.is_class:
            return []  # No project constructor, so creating the object runs no project code.
        calls = calls_in_definition(definition.path, definition.starting_line)
        return self._resolve_all(definition.path, calls)

    def _resolve_all(self, path: Path, calls) -> list[tuple[Call, Resolution]]:
        found = []
        for call in calls:
            resolution = self._resolver.resolve(path, call)
            called = resolution.definition
            constructors = []
            if called and called.is_class:
                constructors = self._resolver.constructors(path, call)
            if constructors:
                # Creating an object runs these, so they are listed instead of the class.
                found += [
                    (call, Resolution(c, label=f"{called.name}.{c.name}")) for c in constructors
                ]
            else:
                found.append((call, resolution))
        return found
