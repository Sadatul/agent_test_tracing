"""Follow calls recursively from a test through the project's own code."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .resolver import Definition, Resolution, Resolver
from .syntax import Call, TestFunction, calls_in_definition


@dataclass(frozen=True)
class Step:
    """One call found while tracing. Depth 1 is a call written in the test itself."""

    depth: int
    caller: str
    caller_path: Path
    call: Call
    resolution: Resolution


class Tracer:
    def __init__(self, resolver: Resolver):
        self._resolver = resolver
        # Many tests reach the same functions, so each one is only analyzed once.
        self._callees_of = lru_cache(maxsize=None)(self._analyze)

    def trace(self, test: TestFunction) -> Iterator[Step]:
        """Yield every call reachable from `test` through project code, nearest first.

        Calls without a project definition are library calls: they are yielded but not
        followed. Each function is entered once per test, which makes recursion safe.
        """
        queue = deque([(1, test.name, test.path, self._resolve_all(test.path, test.calls))])
        entered: set[Definition] = set()
        seen_sites = set()
        while queue:
            depth, caller, caller_path, callees = queue.popleft()
            for call, resolution in callees:
                definition = resolution.definition
                # A nested function's calls also appear in the function around it.
                site = (caller_path, call.line, call.column, definition)
                if site in seen_sites:
                    continue
                seen_sites.add(site)
                yield Step(depth, caller, caller_path, call, resolution)
                if definition is not None and definition not in entered:
                    entered.add(definition)
                    queue.append(
                        (depth + 1, definition.name, definition.path, self._callees_of(definition))
                    )

    def _analyze(self, definition: Definition) -> list[tuple[Call, Resolution]]:
        if definition.is_class:
            return []  # Creating an object runs its constructor, which is listed separately.
        calls = calls_in_definition(definition.path, definition.starting_line)
        return self._resolve_all(definition.path, calls)

    def _resolve_all(self, path: Path, calls) -> list[tuple[Call, Resolution]]:
        found = []
        for call in calls:
            resolution = self._resolver.resolve(path, call)
            found.append((call, resolution))
            if resolution.definition and resolution.definition.is_class:
                constructors = self._resolver.constructors(path, call)
                found += [(call, Resolution(c)) for c in constructors]
        return found
