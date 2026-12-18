"""Command line entry point."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

from .resolver import Resolver
from .syntax import find_test_files, find_test_functions
from .trace import Tracer

CALL_COLUMNS = [
    "test_func", "test_path", "line_number",
    "path", "called_func", "starting_line", "total_line_number",
]
RECURSIVE_COLUMNS = [
    "test_func", "test_path", "depth", "caller_func", "caller_path", "line_number",
    "call_type", "path", "called_func", "starting_line", "total_line_number", "reason",
]
CALL_TYPE = RECURSIVE_COLUMNS.index("call_type")
SKIPPED_COLUMNS = ["test_func", "test_path", "line_number", "call", "reason"]


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    root = args.project.resolve()
    if not root.is_dir():
        raise SystemExit(f"error: not a directory: {root}")
    test_files = [_inside(root, f) for f in args.test_file] or find_test_files(root)
    resolver = Resolver(root, [_inside(root, p) for p in args.source_path])

    tracer = Tracer(resolver)

    calls, recursive, skipped, n_tests = [], [], [], 0
    for i, path in enumerate(test_files, 1):
        test_path = path.relative_to(root).as_posix()
        print(f"[{i}/{len(test_files)}] {test_path}", flush=True)
        for test in find_test_functions(path):
            n_tests += 1
            for call in test.calls:
                prefix = [test.name, test_path, call.line]
                result = resolver.resolve(path, call)
                if d := result.definition:
                    definition_path = d.path.relative_to(root).as_posix()
                    calls.append([*prefix, definition_path, d.name, d.starting_line, d.total_lines])
                else:
                    skipped.append([*prefix, call.text, result.reason])
            for step in tracer.trace(test):
                prefix = [
                    test.name, test_path, step.depth,
                    step.caller, step.caller_path.relative_to(root).as_posix(), step.call.line,
                ]
                if d := step.resolution.definition:
                    definition_path = d.path.relative_to(root).as_posix()
                    target = ["project", definition_path, d.name, d.starting_line, d.total_lines, ""]
                else:
                    target = ["library", "", step.call.text, "", "", step.resolution.reason]
                recursive.append([*prefix, *target])

    args.output_dir.mkdir(parents=True, exist_ok=True)
    _write_csv(args.output_dir / "test_calls.csv", CALL_COLUMNS, calls)
    _write_csv(args.output_dir / "recursive_calls.csv", RECURSIVE_COLUMNS, recursive)
    _write_csv(args.output_dir / "skipped_calls.csv", SKIPPED_COLUMNS, skipped)
    n_library = sum(row[CALL_TYPE] == "library" for row in recursive)
    print(
        f"{n_tests} tests in {len(test_files)} files: {len(calls)} direct project calls, "
        f"{len(recursive) - n_library} including recursive calls, "
        f"{n_library} library calls recorded but not followed. "
        f"CSVs written to {args.output_dir}/"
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
