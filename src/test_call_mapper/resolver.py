"""Jedi layer: resolve a call to the project definition that it runs."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import jedi

from .syntax import Call, definition_spans

_PROBE_NAME = "_test_call_mapper_probe.py"  # never written to disk
# Methods that run when an object is created (plain classes, dataclasses, pydantic models).
_CONSTRUCTORS = ("__new__", "__init__", "__post_init__", "model_post_init")


@dataclass(frozen=True)
class Definition:
    path: Path
    name: str
    starting_line: int
    total_lines: int
    is_class: bool


@dataclass(frozen=True)
class Resolution:
    """`definition` is set for project code; otherwise `reason` says why it is not."""

    definition: Definition | None
    reason: str = ""
    # Set for constructors, whose own name does not say which class is being created.
    label: str = ""

    @property
    def name(self) -> str:
        return self.label or self.definition.name


def _source_order(name) -> tuple[str, int, int]:
    """Sort key for Jedi names, which come in a different order on every run."""
    return str(name.module_path or ""), name.line or 0, name.column or 0


class Resolver:
    def __init__(self, root: Path, source_paths: list[Path]):
        self.root = root
        self._project = jedi.Project(root, added_sys_path=[str(p) for p in source_paths])
        self._script = lru_cache(maxsize=32)(
            lambda path: jedi.Script(path=path, project=self._project)
        )
        self._spans = lru_cache(maxsize=None)(definition_spans)

    def resolve(self, path: Path, call: Call) -> Resolution:
        names = self._candidates(path, call)
        for name in names:
            definition = self._project_definition(name, path)
            if definition:
                return Resolution(definition)
        return Resolution(None, "external" if names else "unresolved")

    def _candidates(self, path: Path, call: Call) -> list:
        """Return the functions/classes the callee may refer to."""
        script = self._script(path)
        if call.has_name:
            position = (call.line, call.column)
            # goto() keeps the project's own definition when a decorator hides it from infer().
            lookups = [
                lambda: script.goto(*position, follow_imports=True),
                lambda: script.infer(*position),
            ]
        else:
            lookups = [lambda: script.get_signatures(call.args_line, call.args_column)]
        for lookup in [*lookups, lambda: self._attribute(path, call, "__call__")]:
            found = [n for n in lookup() if n.type in ("function", "class")]
            if found:
                return sorted(found, key=_source_order)
        return []

    def constructors(self, path: Path, call: Call) -> list[Definition]:
        """Return the project methods run by `call`, which creates an object."""
        names = [
            n
            for method in _CONSTRUCTORS
            for n in sorted(self._attribute(path, call, method), key=_source_order)
        ]
        return [d for n in names if (d := self._project_definition(n, path)) and not d.is_class]

    def imported(self, path: Path, line: int, column: int) -> list[tuple[Path, int]]:
        """Return the project file and line that an imported name or module comes from."""
        names = self._script(path).goto(line, column, follow_imports=True)
        return [
            (n.module_path, n.line or 1)
            for n in sorted(names, key=_source_order)
            if n.module_path is not None and self._is_project_file(n.module_path)
        ]

    def _attribute(self, path: Path, call: Call, attribute: str) -> list:
        """Look up `x.<attribute>` for a call `x(...)`, e.g. `x.__call__` on an instance.

        Jedi only reports the class of `x`, so ask it about a copy of the source in which
        the attribute is spelled out. Line numbers are unchanged.
        """
        lines = path.read_text(encoding="utf-8").split("\n")
        row, paren = call.args_line - 1, call.args_column - 1
        lines[row] = f"{lines[row][:paren]}.{attribute}{lines[row][paren:]}"
        # A separate path keeps Jedi's parser cache for the real file intact.
        probe = jedi.Script(
            "\n".join(lines), path=path.with_name(_PROBE_NAME), project=self._project
        )
        return probe.goto(call.args_line, paren + 1, follow_imports=True)

    def _project_definition(self, name, path: Path) -> Definition | None:
        found = name.module_path
        if found is not None and found.name == _PROBE_NAME:
            found = path
        if found is None or name.line is None or not self._is_project_file(found):
            return None
        span = self._spans(found).get(name.line)
        return Definition(found, name.name, *span) if span else None

    def _is_project_file(self, path: Path) -> bool:
        # Hidden folders are excluded, e.g. a .venv inside the target.
        return path.is_relative_to(self.root) and not any(
            part.startswith(".") for part in path.relative_to(self.root).parts
        )
