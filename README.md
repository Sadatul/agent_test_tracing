# test-call-mapper

Finds every test function in a Python project, follows the calls that it and its pytest
fixtures make through the project's own code, and writes them to a CSV with where each
called function is defined.

[Tree-sitter](https://tree-sitter.github.io/tree-sitter/) finds the tests, calls and
line counts. [Jedi](https://jedi.readthedocs.io/) works out which definition each call
refers to (for example, that `parser(...)` runs `FunctionCallingParser.__call__`).
The analyzed project is only read: its tests are not run and it need not be installed.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and git. From this directory:

```bash
uv sync
git clone https://github.com/SWE-agent/SWE-agent.git targets/SWE-agent
git -C targets/SWE-agent checkout 3ea751c087f32b16e039a2233dd6eefecef325d5
```

The checkout pins the SWE-agent version so that line numbers are reproducible.

## Smoke test (one file)

```bash
uv run test-call-mapper targets/SWE-agent --test-file tests/test_parsing.py -o output/smoke
```

## Full run (whole SWE-agent test suite)
```bash
uv run test-call-mapper targets/SWE-agent --source-path tools/windowed/lib -o output/swe-agent
```

`--source-path` adds an import root. SWE-agent's `tests/tools/` loads modules from
`tools/windowed/lib` at runtime, which static analysis cannot discover by itself.

## Output

The tool writes one file, `recursive_calls.csv`. It starts from each test and keeps
following calls through the project's own code. Any call that does not lead to a
definition in the project is listed as a library call and not followed.

| Column | Meaning |
| --- | --- |
| `test_func`, `test_path` | Test function the trace started from, and its file |
| `depth` | 1 = called by the test itself, 2 = called by one of those functions, and so on |
| `caller_func`, `caller_path` | Function containing the call, and its file |
| `line_number` | Line of the call in `caller_path` |
| `call_type` | `project` (followed) or `library` (recorded only) |
| `path` | File defining the called function or class; empty for library calls |
| `called_func` | Called function (`__call__` when an object is called, `ClassName.__init__` when one is created); for library calls, the call as written, e.g. `pytest.raises` |
| `starting_line` | Line of its `def` or `class`; empty for library calls |
| `total_line_number` | Number of lines in the definition, excluding decorators; empty for library calls |
| `reason` | For library calls, `external` or `unresolved` (explained below) |
| `note` | `fixture` if only the test's fixtures reach this call; otherwise empty |

Only the test's own calls: filter on `depth = 1` and an empty `note`. Only project code: filter on
`call_type = project`.

Creating an object lists the constructor that runs, as `ClassName.__init__` (or `__new__`,
`__post_init__`, `model_post_init`; one row each if the class has several). `ClassName` is
the class being created, even if it inherits the constructor. If the project defines no
constructor for it, the class itself is listed instead. Each function is followed once per test,
at its smallest depth, so recursive functions do not loop.

For library calls, `reason` is `external` (standard library or third-party, when Jedi
can identify it) or `unresolved` (no definition found). Uninstalled packages are
`unresolved`, as are project calls that Jedi cannot infer, so check those rows before
treating the results as complete.

Fixtures get a row at depth 1, with the test as the caller and the line of the parameter
that asks for them. Their calls, including teardown after `yield`, follow from depth 2.
A function that the test also reaches by itself is followed there, not under the fixture.
pytest's own fixtures, such as `tmp_path`, are `library` rows.

## Limitations

- Fixtures from `getfixturevalue(...)`, `pytest_plugins`, installed plugins or a base test
  class are not followed, nor are hooks such as `setup_method`.
- Calls made by decorators, property access or `with`/operator methods are not
  followed.
- A call through an abstract base class leads to the base method, not its overrides.
- A project call that Jedi cannot resolve is listed as `library` with reason `unresolved`,
  and the trace ends there.
- Resolution is static. If a call has several possible targets, the first by
  file and line is used.

## Layout

For a step-by-step walkthrough of the code, see [guide.md](guide.md).

```
src/test_call_mapper/
  syntax.py    tree-sitter: test discovery, calls, line counts
  resolver.py  Jedi: call -> definition
  fixtures.py  pytest rules: fixture name -> fixture
  trace.py     recursive tracing from each test
  cli.py       command line and CSV output
tests/         run with `uv run python -m unittest discover tests`
```
