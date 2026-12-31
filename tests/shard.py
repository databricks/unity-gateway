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
import dataclasses
import heapq
import json
import math
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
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
# Class decorators that give a class a constructor, so pytest won't collect it as a Test class:
# dataclasses and attrs.
CONSTRUCTOR_DECORATORS = {"dataclass", "define", "frozen", "mutable", "attrs", "s"}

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
    """Length of a literal list, tuple or set, or of a module-level name bound to one.

    An unpacked ``*NAME`` adds that name's length; anything else unpacked counts as one, the
    least it is likely to hold.
    """
    if isinstance(values, (ast.List, ast.Tuple, ast.Set)):
        count = 0
        for element in values.elts:
            length = (
                _case_count(element.value, constants) if isinstance(element, ast.Starred) else 1
            )
            count += 1 if length is None else length
        return count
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


COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _bound_names(node: ast.AST) -> Iterator[str]:
    """Names a statement binds or deletes in its own scope: not those inside its functions,
    classes, lambdas or comprehensions, save what a comprehension's ``:=`` binds."""
    # A stack, not recursion: an expression the parser accepts can nest deeper than Python's
    # recursion limit.
    pending: list[tuple[ast.AST, bool]] = [(node, False)]
    while pending:
        current, in_comprehension = pending.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield current.name
        elif isinstance(current, (ast.Import, ast.ImportFrom)):
            for alias in current.names:
                yield (alias.asname or alias.name).split(".")[0]
        elif isinstance(current, ast.NamedExpr):
            if isinstance(current.target, ast.Name):
                yield current.target.id
            pending.append((current.value, in_comprehension))
        elif isinstance(current, ast.AnnAssign) and current.value is None:
            # A bare annotation binds nothing.
            continue
        elif not isinstance(current, ast.Lambda):
            if (
                isinstance(current, ast.Name)
                and isinstance(current.ctx, (ast.Store, ast.Del))
                and not in_comprehension
            ):
                yield current.id
            nested = in_comprehension or isinstance(current, COMPREHENSIONS)
            pending.extend((child, nested) for child in ast.iter_child_nodes(current))


def _literal_lengths(body: list[ast.stmt], outer: dict[str, int]) -> dict[str, int]:
    """``{name: length}`` for the names a module or class body last binds to a literal list, tuple
    or set, along with the ``outer`` (module) ones the body doesn't rebind.

    Unpacking may refer to names bound earlier, and ``NAME += [...]`` adds to a sized name. A
    name bound any other way (unpacked, imported, defined, or inside a block) can't be sized,
    nor can any name after ``from ... import *``. Mutating calls such as ``NAME.pop()`` aren't
    followed.
    """
    lengths = dict(outer)
    for node in body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            length = _case_count(node.value, lengths)
            if length is not None and all(isinstance(target, ast.Name) for target in targets):
                lengths.update(dict.fromkeys((target.id for target in targets), length))
                continue
        elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
            known = lengths.get(node.target.id)
            extra = _case_count(node.value, lengths)
            if isinstance(node.op, ast.Add) and known is not None and extra is not None:
                lengths[node.target.id] = known + extra
                continue
        elif isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names):
            lengths.clear()
            continue
        for name in _bound_names(node):
            lengths.pop(name, None)
    return lengths


def _decorator_name(decorator: ast.expr) -> str:
    """``dataclass`` for ``@dataclass``, ``@dataclasses.dataclass`` or ``@dataclass(...)``."""
    func = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(func, ast.Attribute):
        return func.attr
    return func.id if isinstance(func, ast.Name) else ""


def _is_fixture(decorator: ast.expr) -> bool:
    """``@pytest.fixture`` or ``@pytest.fixture(...)``, by attribute or bare name."""
    return _decorator_name(decorator) == "fixture"


def _parametrized_names(decorators: list[ast.expr]) -> set[str]:
    """Argument names the ``parametrize`` decorators supply, which override same-named fixtures."""
    names: set[str] = set()
    for decorator in decorators:
        call = _decorator_call(decorator, "parametrize")
        if call is None:
            continue
        argnames = call.args[0] if call.args else None
        for keyword in call.keywords:
            if keyword.arg == "argnames":
                argnames = keyword.value
        if isinstance(argnames, ast.Constant) and isinstance(argnames.value, str):
            names.update(name.strip() for name in argnames.value.split(","))
        elif isinstance(argnames, (ast.List, ast.Tuple)):
            names.update(
                element.value
                for element in argnames.elts
                if isinstance(element, ast.Constant) and isinstance(element.value, str)
            )
    return names


def _fixture_params(
    module: ast.Module, constants: dict[str, int]
) -> tuple[dict[str, int], set[str]]:
    """``{fixture: cases}`` for the module's fixtures with sized ``params``, and which of them
    are ``autouse``."""
    params: dict[str, int] = {}
    autouse: set[str] = set()
    # The module attribute holding each fixture: rebinding it, to anything, drops the fixture.
    holder: dict[str, str] = {}
    for node in module.body:
        names = set(_bound_names(node))
        if "*" in names:
            params.clear()
            autouse.clear()
            holder.clear()
        for name in names:
            for fixture in [fixture for fixture, held in holder.items() if held == name]:
                params.pop(fixture, None)
                autouse.discard(fixture)
                del holder[fixture]
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not _is_fixture(decorator):
                continue
            call = _decorator_call(decorator, "fixture")
            keywords = {keyword.arg: keyword.value for keyword in call.keywords} if call else {}
            count = _case_count(keywords.get("params"), constants)
            name = keywords.get("name")
            fixture = name.value if isinstance(name, ast.Constant) else node.name
            # A later fixture of the same name replaces an earlier one, params and all.
            params.pop(fixture, None)
            autouse.discard(fixture)
            if not count:
                continue
            params[fixture] = count
            holder[fixture] = node.name
            used = keywords.get("autouse")
            if isinstance(used, ast.Constant) and used.value is True:
                autouse.add(fixture)
    return params, autouse


def _opts_out(statement: ast.stmt) -> bool:
    """``__test__ = False``, plain or annotated, which stops pytest collecting the class or
    module."""
    if isinstance(statement, ast.Assign):
        targets = statement.targets
    elif isinstance(statement, ast.AnnAssign):
        targets = [statement.target]
    else:
        return False
    return (
        any(isinstance(target, ast.Name) and target.id == "__test__" for target in targets)
        and isinstance(statement.value, ast.Constant)
        and not statement.value.value
    )


def _test_class_kind(node: ast.ClassDef) -> str | None:
    """``"unittest"`` for a ``unittest.TestCase`` subclass, which pytest collects by any name;
    ``"pytest"`` for a ``Test`` class without ``__init__`` or ``__new__``, written or generated
    by a decorator such as ``dataclass``; else None.
    ``__test__ = False`` opts either out.

    A ``TestCase`` subclass is recognized by a base whose name ends in ``TestCase``; same-file
    bases aren't followed, for their name, ``__init__`` or ``__test__``.
    """
    if any(_opts_out(statement) for statement in node.body):
        return None
    bases = [
        base.attr if isinstance(base, ast.Attribute) else getattr(base, "id", "")
        for base in node.bases
    ]
    if any(base.endswith("TestCase") for base in bases):
        return "unittest"
    has_constructor = any(
        isinstance(statement, ast.FunctionDef) and statement.name in ("__init__", "__new__")
        for statement in node.body
    ) or any(
        _decorator_name(decorator) in CONSTRUCTOR_DECORATORS for decorator in node.decorator_list
    )
    return "pytest" if node.name.startswith("Test") and not has_constructor else None


@dataclasses.dataclass(frozen=True)
class _Scope:
    """What a block's tests are counted against: the case lists its decorators see and the
    module's, the module's fixtures, the names an enclosing class parametrizes, and whether the
    block is a ``TestCase`` body."""

    constants: dict[str, int]
    module_constants: dict[str, int]
    fixtures: dict[str, int]
    autouse: set[str]
    parametrized: frozenset[str] = frozenset()
    unittest: bool = False


def _function_cases(node: ast.FunctionDef | ast.AsyncFunctionDef, scope: _Scope) -> int:
    if scope.unittest:
        # pytest runs TestCase methods as unittest does: no parametrize, no fixture params.
        return 1
    cases = _parametrize_cases(node.decorator_list, scope.constants)
    overridden = scope.parametrized | _parametrized_names(node.decorator_list)
    # pytest passes fixtures only to arguments without a default.
    positional = node.args.posonlyargs + node.args.args
    requested = positional[: len(positional) - len(node.args.defaults)]
    requested += [
        argument
        for argument, default in zip(node.args.kwonlyargs, node.args.kw_defaults, strict=True)
        if default is None
    ]
    for fixture in {argument.arg for argument in requested} | scope.autouse:
        if fixture not in overridden:
            cases *= scope.fixtures.get(fixture, 1)
    return cases


def _defined_tests(body: list[ast.stmt], scope: _Scope) -> dict[str, int]:
    """``{name: cases}`` for the functions and classes a block binds, zero for those that aren't
    tests; a later binding of a name replaces an earlier one, as it does at import, including one
    inside an ``if``, ``try`` or ``with``."""
    tests: dict[str, int] = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_test = node.name.startswith("test") and not any(
                _is_fixture(decorator) for decorator in node.decorator_list
            )
            tests[node.name] = _function_cases(node, scope) if is_test else 0
        elif isinstance(node, ast.ClassDef):
            tests[node.name] = 0
            kind = None if scope.unittest else _test_class_kind(node)
            if kind == "unittest":
                tests[node.name] = sum(
                    _defined_tests(node.body, dataclasses.replace(scope, unittest=True)).values()
                )
            elif kind == "pytest":
                # A class body sees its own names, then the module's, never an enclosing class's;
                # the class's own decorators run in the enclosing scope.
                inner = dataclasses.replace(
                    scope,
                    constants=_literal_lengths(node.body, scope.module_constants),
                    parametrized=scope.parametrized | _parametrized_names(node.decorator_list),
                )
                tests[node.name] = sum(
                    _defined_tests(node.body, inner).values()
                ) * _parametrize_cases(node.decorator_list, scope.constants)
        elif isinstance(node, ast.If):
            # Only one branch runs; count the one defining the most tests.
            branches = [_defined_tests(node.body, scope), _defined_tests(node.orelse, scope)]
            tests.update(max(branches, key=lambda branch: sum(branch.values())))
        elif isinstance(node, (ast.Try, ast.TryStar)):
            # Usually nothing raises, so the body and ``else`` are what pytest sees; a handler
            # counts instead only if it defines more.
            branches = [_defined_tests(node.body + node.orelse, scope)]
            branches += [_defined_tests(handler.body, scope) for handler in node.handlers]
            tests.update(max(branches, key=lambda branch: sum(branch.values())))
            tests.update(_defined_tests(node.finalbody, scope))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            tests.update(_defined_tests(node.body, scope))
        else:
            for name in _bound_names(node):
                tests[name] = 0
    return tests


def defined_tests(path: str) -> int:
    """About how many tests the file at repository-relative ``path`` collects, read from its source.

    Counts test functions and test class methods, times their ``parametrize`` cases and the
    ``params`` of fixtures in the same file that they take or that are ``autouse``, when those
    lists are literals or module-level names bound to literals. A ``unittest.TestCase`` method
    counts once, though a ``TestCase`` nested in a parametrized class is multiplied by it. Of an
    ``if`` or ``try``, it counts the path defining the most tests, even where a platform check
    picks the other. It misses cases it can't size from the source (computed lists, inherited
    methods, fixtures from conftest, test classes or blocks, fixtures reached through other
    fixtures or ``usefixtures``, ``pytestmark``, tests bound by import, assignment or a loop).
    It counts tests that ``skipif`` skips on this OS, and sizes a list that a test takes before
    it is rebound by its last binding. The audit's stale-weight warning asks for a measured weight
    either way. A file that doesn't parse counts as none. Every shard parses the same source, so
    all agree.
    """
    # A read error raises rather than counting as none: it could strike one shard and not the
    # others, which would then plan differently.
    source = (TESTS.parent / path).read_bytes()
    # The parser's recursion limit is shared with the calling thread's stack, which is deeper in
    # pytest's hook than in the planning step. A fresh thread starts every count at the same depth,
    # so a source too deeply nested to parse counts as none everywhere.
    with ThreadPoolExecutor(max_workers=1) as counter:
        return counter.submit(_source_tests, source).result()


def _source_tests(source: bytes) -> int:
    try:
        # From bytes, the parser honors a byte-order mark and a coding line, as import does.
        module = ast.parse(source)
        if any(_opts_out(statement) for statement in module.body):
            return 0
        constants = _literal_lengths(module.body, {})
        fixtures, autouse = _fixture_params(module, constants)
        scope = _Scope(constants, constants, fixtures, autouse)
        return sum(_defined_tests(module.body, scope).values())
    # The parser raises MemoryError, not SyntaxError, for nesting past its own fixed stack.
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return 0


def unrecorded_seconds(files: list[str], times: dict) -> dict[str, float]:
    """Estimated seconds for the ``files`` the timings lack: their tests times seconds per test."""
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
