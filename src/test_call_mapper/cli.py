"""Command line entry point."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

from .resolver import Resolver
from .syntax import find_test_files, find_test_functions
from .trace import Tracer

COLUMNS = [
    "test_func", "test_path", "depth", "caller_func", "caller_path", "line_number",
    "call_type", "path", "called_func", "starting_line", "total_line_number", "reason",
    "note",
]


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    root = args.project.resolve()
    if not root.is_dir():
        raise SystemExit(f"error: not a directory: {root}")
    test_files = [_inside(root, f) for f in args.test_file] or find_test_files(root)
    resolver = Resolver(root, [_inside(root, p) for p in args.source_path])

    tracer = Tracer(resolver)

    rows, n_tests = [], 0
    for i, path in enumerate(test_files, 1):
        test_path = path.relative_to(root).as_posix()
        print(f"[{i}/{len(test_files)}] {test_path}", flush=True)
        for test in find_test_functions(path):
            n_tests += 1
            for step in tracer.trace(test):
                prefix = [
                    test.name, test_path, step.depth,
                    step.caller, step.caller_path.relative_to(root).as_posix(), step.call.line,
                ]
                if d := step.resolution.definition:
                    definition_path = d.path.relative_to(root).as_posix()
                    target = [
                        "project", definition_path, step.resolution.name,
                        d.starting_line, d.total_lines, "",
                    ]
                else:
                    target = ["library", "", step.call.text, "", "", step.resolution.reason]
                rows.append([*prefix, *target, step.note])

    args.output_dir.mkdir(parents=True, exist_ok=True)
    output = args.output_dir / "recursive_calls.csv"
    _write_csv(output, COLUMNS, rows)
    n_library = sum(row[COLUMNS.index("call_type")] == "library" for row in rows)
    n_fixture = sum(row[COLUMNS.index("note")] == "fixture" for row in rows)
    print(
        f"{n_tests} tests in {len(test_files)} files: {len(rows) - n_library} project calls "
        f"(followed), {n_library} library calls (recorded, not followed). "
        f"{n_fixture} of these come from fixtures. Written to {output}"
    )


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="test-call-mapper", description=__doc__)
    parser.add_argument("project", type=Path, help="root of the Python project to analyze")
    parser.add_argument("-o", "--output-dir", type=Path, default=Path("output"))
    parser.add_argument(
        "--test-file", action="append", default=[], metavar="PATH",
        help="analyze only this file, relative to the project (repeatable)",
    )
    parser.add_argument(
        "--source-path", action="append", default=[], metavar="DIR",
        help="extra import root, relative to the project (repeatable)",
    )
    return parser.parse_args(argv)


def _inside(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.exists() or not path.is_relative_to(root):
        raise SystemExit(f"error: {relative} does not exist inside {root}")
    return path


def _write_csv(path: Path, header: list[str], rows: list[list]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(header)
        writer.writerows(rows)
