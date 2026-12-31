"""Split the unit suite into time-balanced CI shards.

The units are each test slower than two seconds, on its own, and the rest of every test file,
split into interleaved chunks when slower than one chunk: chunk ``j`` of ``k`` keeps every
``k``-th of the file's remaining tests, starting at test ``j``. Units go slowest first to the
least-loaded shard. Each shard is given only its own files, so it imports and collects only what
it runs, and the shards together cover every unit test exactly once.

Weights come from tests/unit_test_times.json, measured on hosted runners for each OS: per file
``[seconds, tests]`` and per slow test seconds. Main records fresh measurements on every full run
(the `unit-test-times` artifact); commit them here when shards drift past their budget. A file
with no recorded weight yet is estimated as the tests its source defines times the recorded
seconds per test, so a large new file still splits into chunks instead of landing on one shard.

``python -m tests.shard files <index>/<total>`` prints the shard's test files.
"""

from __future__ import annotations

import ast
import heapq
import json
import math
import sys
from pathlib import Path

TESTS = Path(__file__).parent
TIMES = TESTS / "unit_test_times.json"
# The live E2E suite runs in its own CI jobs.
EXCLUDED = {"tests/test_e2e.py"}
# Tests at least this slow are scheduled individually.
SLOW_SECONDS = 2.0
# The rest of a file slower than this splits into chunks.
CHUNK_SECONDS = 4.0
# Weight for a file the timings do not know yet when no estimate is given, and the least an
# estimate gives, since importing and collecting a file costs time even with few tests.
UNKNOWN_FILE_SECONDS = 1.0
# Seconds per test for estimating an unrecorded file when the timings record no tests at all.
UNKNOWN_TEST_SECONDS = 0.1

# ("test", nodeid) or ("chunk", file, chunk, chunks); chunks count from 1.
Unit = tuple


def parse(spec: str) -> tuple[int, int]:
    """``"3/8"`` -> ``(3, 8)``; shards count from 1."""
    index, total = (int(part) for part in spec.split("/"))
    if not 1 <= index <= total:
        raise ValueError(f"shard {spec!r} is out of range")
    return index, total


def test_files() -> list[str]:
    paths = (f"tests/{path.name}" for path in TESTS.glob("test_*.py"))
    return sorted(path for path in paths if path not in EXCLUDED)


def file_of(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def _case_count(values: ast.expr | None, constants: dict[str, int]) -> int | None:
    """Length of a literal list, tuple or set, or of a module-level name bound to one."""
    if isinstance(values, (ast.List, ast.Tuple, ast.Set)):
        return len(values.elts)
    if isinstance(values, ast.Name):
        return constants.get(values.id)
    return None


def _decorator_call(decorator: ast.expr, name: str) -> ast.Call | None:
    """The decorator as a call to ``...name(...)``, such as ``pytest.mark.parametrize``."""
    if isinstance(decorator, ast.Call):
        func = decorator.func
        if (isinstance(func, ast.Attribute) and func.attr == name) or (
            isinstance(func, ast.Name) and func.id == name
        ):
            return decorator
    return None


def _parametrize_cases(decorators: list[ast.expr], constants: dict[str, int]) -> int:
    """How many cases ``parametrize`` decorators make; a list it can't size counts as one."""
    cases = 1
    for decorator in decorators:
        call = _decorator_call(decorator, "parametrize")
        if call is None:
            continue
        values = call.args[1] if len(call.args) > 1 else None
        for keyword in call.keywords:
            if keyword.arg == "argvalues":
                values = keyword.value
        cases *= max(_case_count(values, constants) or 1, 1)
    return cases


def _literal_lengths(module: ast.Module) -> dict[str, int]:
    """``{name: length}`` for module-level names assigned a literal list, tuple or set."""
    lengths = {}
    for node in module.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            length = _case_count(node.value, {})
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if length is not None and isinstance(target, ast.Name):
                    lengths[target.id] = length
    return lengths


def _fixture_params(module: ast.Module, constants: dict[str, int]) -> dict[str, int]:
    """``{fixture: cases}`` for the module's fixtures with sized ``params``."""
    params = {}
    for node in module.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            call = _decorator_call(decorator, "fixture")
            keywords = {keyword.arg: keyword.value for keyword in call.keywords} if call else {}
            count = _case_count(keywords.get("params"), constants)
            name = keywords.get("name")
            if count:
                params[name.value if isinstance(name, ast.Constant) else node.name] = count
    return params


def _is_test_class(node: ast.ClassDef) -> bool:
    """A ``Test`` class, or a ``unittest.TestCase`` subclass, which pytest collects by any name.

    pytest skips a ``Test`` class that defines ``__init__``, and any class setting
    ``__test__ = False``.
    """
    for statement in node.body:
        if isinstance(statement, ast.FunctionDef) and statement.name == "__init__":
            return False
        if (
            isinstance(statement, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "__test__" for t in statement.targets)
            and isinstance(statement.value, ast.Constant)
            and not statement.value.value
        ):
            return False
    bases = [
        base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
        for base in node.bases
    ]
    return node.name.startswith("Test") or any(base.endswith("TestCase") for base in bases)


def _nested_bodies(node: ast.stmt) -> list[list[ast.stmt]]:
    """The blocks of an ``if``, ``try`` or ``with`` statement, whose definitions pytest sees."""
    if isinstance(node, ast.If):
        return [node.body, node.orelse]
    if isinstance(node, (ast.Try, ast.TryStar)):
        handlers = [handler.body for handler in node.handlers]
        return [node.body, *handlers, node.orelse, node.finalbody]
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [node.body]
    return []


def _defined_tests(
    body: list[ast.stmt], constants: dict[str, int], fixtures: dict[str, int]
) -> int:
    count = 0
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
            "test"
        ):
            cases = _parametrize_cases(node.decorator_list, constants)
            arguments = node.args.posonlyargs + node.args.args + node.args.kwonlyargs
            for argument in arguments:
                cases *= fixtures.get(argument.arg, 1)
            count += cases
        elif isinstance(node, ast.ClassDef) and _is_test_class(node):
            count += _defined_tests(node.body, constants, fixtures) * _parametrize_cases(
                node.decorator_list, constants
            )
        else:
            for block in _nested_bodies(node):
                count += _defined_tests(block, constants, fixtures)
    return count


def defined_tests(path: str) -> int:
    """About how many tests the file at repository-relative ``path`` collects, read from its source.

    Counts test functions and test class methods, times their ``parametrize`` cases and the
    ``params`` of fixtures in the same file that they take, when those lists are literals or
    module-level names bound to literals. It misses cases it can't size from the source
    (computed lists, inherited methods, fixtures from conftest, ``pytestmark``) and counts
    tests that ``skipif`` skips on this OS; the audit's stale-weight warning asks for a measured
    weight either way. An unreadable file counts as none. Every shard parses the same source, so
    all agree.
    """
    try:
        module = ast.parse((TESTS.parent / path).read_text(encoding="utf-8-sig"))
    except (OSError, SyntaxError, ValueError, RecursionError):
        return 0
    constants = _literal_lengths(module)
    return _defined_tests(module.body, constants, _fixture_params(module, constants))


def unrecorded_seconds(files: list[str], times: dict) -> dict[str, float]:
    """Estimated seconds for each of ``files`` the timings lack: its tests times seconds per test."""
    recorded = times["files"]
    unknown = [path for path in files if path not in recorded]
    if not unknown:
        return {}
    seconds = sum(seconds for seconds, _ in recorded.values())
    tests = sum(count for _, count in recorded.values())
    per_test = seconds / tests if seconds and tests else UNKNOWN_TEST_SECONDS
    return {path: max(defined_tests(path) * per_test, UNKNOWN_FILE_SECONDS) for path in unknown}


def plan(
    files: list[str], total: int, times: dict, unrecorded: dict[str, float] | None = None
) -> list[list[Unit]]:
    """Units per shard: slowest first onto the least-loaded shard.

    ``unrecorded`` gives seconds for files the timings lack (see ``unrecorded_seconds``); any
    other unrecorded file weighs ``UNKNOWN_FILE_SECONDS``.
    """
    slow = {
        nodeid: seconds for nodeid, seconds in times["slow"].items() if file_of(nodeid) in files
    }
    units = [(("test", nodeid), seconds) for nodeid, seconds in slow.items()]
    for path in files:
        seconds = file_seconds(path, times, unrecorded)
        rest = max(seconds - sum(s for nodeid, s in slow.items() if file_of(nodeid) == path), 0.0)
        chunks = max(1, math.ceil(rest / CHUNK_SECONDS))
        units += [(("chunk", path, chunk, chunks), rest / chunks) for chunk in range(1, chunks + 1)]
    shards: list[list[Unit]] = [[] for _ in range(total)]
    loads = [(0.0, shard) for shard in range(total)]
    for unit, seconds in sorted(units, key=lambda entry: (-entry[1], entry[0])):
        load, shard = heapq.heappop(loads)
        shards[shard].append(unit)
        heapq.heappush(loads, (load + seconds, shard))
    return shards


def file_seconds(path: str, times: dict, unrecorded: dict[str, float] | None = None) -> float:
    """The file's recorded seconds, else its estimate in ``unrecorded``, else the default."""
    if path in times["files"]:
        return times["files"][path][0]
    return (unrecorded or {}).get(path, UNKNOWN_FILE_SECONDS)


def runner_os() -> str:
    return "Windows" if sys.platform == "win32" else "Linux"


def load_times(system: str | None = None) -> dict:
    """``{"files": {path: [seconds, tests]}, "slow": {nodeid: seconds}}`` for this OS's runners."""
    return json.loads(TIMES.read_text(encoding="utf-8"))[system or runner_os()]


def units_for(spec: str) -> list[Unit]:
    index, total = parse(spec)
    files, times = test_files(), load_times()
    return plan(files, total, times, unrecorded_seconds(files, times))[index - 1]


def owned_tests(units: list[Unit], nodeids: list[str], slow: set[str]) -> list[bool]:
    """Whether each collected node id belongs to this shard's units."""
    tests = {unit[1] for unit in units if unit[0] == "test"}
    chunks = {(unit[1], unit[2]) for unit in units if unit[0] == "chunk"}
    count = {unit[1]: unit[3] for unit in units if unit[0] == "chunk"}
    position: dict[str, int] = {}
    owned = []
    for nodeid in nodeids:
        if nodeid in slow:
            owned.append(nodeid in tests)
            continue
        path = file_of(nodeid)
        index = position[path] = position.get(path, -1) + 1
        owned.append(path in count and (path, index % count[path] + 1) in chunks)
    return owned


if __name__ == "__main__":
    command, spec = sys.argv[1:]
    if command != "files":
        raise SystemExit(f"unknown command {command!r}")
    files = {unit[1] if unit[0] == "chunk" else file_of(unit[1]) for unit in units_for(spec)}
    print("\n".join(sorted(files)))
