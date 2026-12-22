"""Skip tests listed in the CI quarantine file, failing open.

Quarantined tests are marked skip, not deselected, so every collected case still appears exactly
once in JUnit reports that count cases. The file is UG_QUARANTINE_FILE, else the artifact the
`quarantine-list` CI job downloads to $RUNNER_TEMP/quarantine/. Every run type applies the
list; quarantined tests run for real only in the Scheduled Flaky Test Runs workflow, which sets
UG_QUARANTINE_ONLY to invert the plugin: everything not quarantined is deselected and the
quarantined cases run without skip markers, producing real PASS/FAIL outcomes. The inverted
mode applies only to that session pytest run (its xdist workers included): the plugin claims
UG_QUARANTINE_ONLY at configure time and removes it from os.environ, and hands the decision
to its xdist workers through workerinput, so nested pytest processes a test starts never
inherit it and keep the default skip policy. Every pytest root loads this module: the root
conftest.py, tests/integration/conftest.py and tests/e2e_cuj/conftest.py.
See docs/flaky-test-quarantine.md.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path

import pytest

REASON_PREFIX = "quarantined (flaky)"
ONLY_ENV = "UG_QUARANTINE_ONLY"
# The workerinput key carrying the controller's inverted-mode decision to an xdist worker.
_ONLY_WORKER_KEY = "ug_quarantine_only"
_ONLY_SESSION = pytest.StashKey[bool]()
_DESELECTED = pytest.StashKey[list[str]]()


@functools.cache
def _root_for(directory: str) -> Path | None:
    """The checkout root for one directory: the nearest ancestor with pyproject.toml and tests/."""
    for parent in Path(directory).parents:
        if (parent / "pyproject.toml").is_file() and (parent / "tests").is_dir():
            return parent
    return None


def repo_root(path: Path) -> Path | None:
    """Cached per parent directory so collecting a full shard stats the ancestors once per
    directory, not once per collected test."""
    return _root_for(str(path.resolve().parent))


def canonical_test_id(item: pytest.Item) -> str:
    """Repo-relative posix path + node tail, whatever the pytest rootdir or confcutdir is."""
    tail = item.nodeid.split("::", 1)[1] if "::" in item.nodeid else ""
    path = Path(str(item.path))
    root = repo_root(path)
    if root is not None:
        relative = path.resolve().relative_to(root).as_posix()
    else:
        relative = item.nodeid.split("::", 1)[0].replace("\\", "/")
    return f"{relative}::{tail}" if tail else relative


def quarantine_path() -> str | None:
    explicit = os.environ.get("UG_QUARANTINE_FILE")
    if explicit:
        return explicit
    temp = os.environ.get("RUNNER_TEMP")
    return str(Path(temp) / "quarantine" / "quarantine.json") if temp else None


def load_quarantine(path: str | None) -> dict[str, str]:
    """Map test_id -> reason. Any problem with the file yields an empty mapping."""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return {
            entry["test_id"]: str(entry.get("reason") or "no reason recorded")
            for entry in data["tests"]
        }
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def pytest_configure(config):
    """Claim inverted mode for this session only: a nested pytest that inherited the var would
    deselect its own targets (exit 5), and xdist workers spawn from the cleaned env, so they
    get the decision through workerinput instead."""
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        only = bool(workerinput.get(_ONLY_WORKER_KEY))
        # The controller cleans the environment before spawning workers; scrub the var
        # here too so it can never escape a worker into a test's subprocess.
        os.environ.pop(ONLY_ENV, None)
    else:
        only = bool(os.environ.get(ONLY_ENV))
        if only:
            os.environ.pop(ONLY_ENV, None)
    if only:
        config.stash[_ONLY_SESSION] = True


# Optional: the hook exists only when xdist is loaded; pluggy rejects it otherwise.
@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    """Forward the controller's inverted-mode decision to the worker being configured."""
    if node.config.stash.get(_ONLY_SESSION, False):
        node.workerinput[_ONLY_WORKER_KEY] = True


def pytest_collection_modifyitems(config, items):
    quarantined = load_quarantine(quarantine_path())
    if config.stash.get(_ONLY_SESSION, False):
        # Inverted mode (Scheduled Flaky Test Runs): run exactly the quarantined cases
        # for real — no skip markers — and deselect everything else. An empty list runs
        # nothing, which pytest reports as "no tests ran" rather than a green full pass.
        kept = [item for item in items if canonical_test_id(item) in quarantined]
        deselected = [item for item in items if canonical_test_id(item) not in quarantined]
        items[:] = kept
        if deselected:
            config.hook.pytest_deselected(items=deselected)
        return
    if not quarantined:
        return
    for item in items:
        reason = quarantined.get(canonical_test_id(item))
        if reason is not None:
            item.add_marker(pytest.mark.skip(reason=f"{REASON_PREFIX}: {reason}"))


def pytest_deselected(items):
    if not items or not items[0].config.stash.get(_ONLY_SESSION, False):
        return
    quarantined = load_quarantine(quarantine_path())
    dropped = [canonical_test_id(item) for item in items if canonical_test_id(item) in quarantined]
    items[0].config.stash.setdefault(_DESELECTED, []).extend(dropped)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    dropped = getattr(node, "workeroutput", {}).get("ug_quarantine_deselected", [])
    node.config.stash.setdefault(_DESELECTED, []).extend(dropped)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    config = session.config
    if not config.stash.get(_ONLY_SESSION, False):
        return
    dropped = config.stash.get(_DESELECTED, [])
    if hasattr(config, "workerinput"):
        config.workeroutput["ug_quarantine_deselected"] = dropped
        return
    if exitstatus != pytest.ExitCode.OK:
        return
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if reporter is None:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        return
    if dropped:
        reporter.write_line(
            f"Quarantined recovery tests were deselected: {', '.join(sorted(set(dropped)))}"
        )
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        return
    stats = reporter.stats
    if (
        stats.get("skipped")
        or stats.get("xfailed")
        or not (stats.get("passed") or stats.get("xpassed"))
    ):
        reporter.write_line("Recovery requires executed tests and no skipped tests.")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_terminal_summary(terminalreporter):
    skipped = [
        report
        for report in terminalreporter.stats.get("skipped", [])
        if isinstance(report.longrepr, tuple) and REASON_PREFIX in str(report.longrepr[2])
    ]
    if skipped:
        terminalreporter.write_line(f"quarantine: skipped {len(skipped)} quarantined test(s)")
        for report in skipped:
            terminalreporter.write_line(f"  {report.nodeid}")
