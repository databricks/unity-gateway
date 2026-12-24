"""Record bounded pytest phase timing for CI unit-shard investigations."""

from __future__ import annotations

import json
import os
import platform
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic_ns

import pytest

MAX_TEST_EVENTS = 4096
MAX_ACTIVE_TESTS = 64
MAX_PLANNED_NAMES = 8192


def _test_name(nodeid: str) -> str | None:
    name = nodeid.partition("[")[0]
    parts = name.split("::")[0].split("/")
    if len(name) > 500 or any(part in {"", ".", ".."} for part in parts):
        return None
    if len(parts) > 1 and parts[0] != "tests":
        return None
    return _matching(name, r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.py(?:::[A-Za-z_][A-Za-z0-9_]*)+")


def _matching(value: str | None, pattern: str) -> str | None:
    return value if value and re.fullmatch(pattern, value) else None


def _capture_error(exc: Exception) -> None:
    try:
        print(f"Unit lifecycle capture unavailable: {type(exc).__name__}", file=sys.stderr)
    except (OSError, ValueError):
        pass


class UnitLifecycle:
    def __init__(self, path: str) -> None:
        self.path: Path | None = Path(path)
        self.started = 0
        self.finished = 0
        self.last_finished_ns: int | None = None
        self.worker_ready = 0
        self.worker_collections = 0
        self.planned_names: set[str] = set()
        self.active: dict[str, dict] = {}
        self.test_events = 0
        self.tracking_unavailable = False

    def _stop_tracking(self, reason: str) -> None:
        if self.tracking_unavailable:
            return
        self.tracking_unavailable = True
        self.active.clear()
        self._write(
            "test_tracking_unavailable", reason=reason, recorded_test_events=self.test_events
        )

    def _plan(self, ids) -> None:
        if self.tracking_unavailable:
            return
        for nodeid in ids:
            name = _test_name(nodeid)
            if name is None or name in self.planned_names:
                continue
            if len(self.planned_names) >= MAX_PLANNED_NAMES:
                self._stop_tracking("planned_limit")
                return
            self.planned_names.add(name)

    def _test_event(self, event: str, fields: dict, **reported: str) -> None:
        if self.tracking_unavailable:
            return
        if self.test_events >= MAX_TEST_EVENTS:
            self._stop_tracking("event_limit")
            return
        self.test_events += 1
        self._write(event, **fields, **reported)

    def _finish_test(self, nodeid: str, source: str, **reported: str) -> None:
        fields = self.active.pop(nodeid, None)
        if fields is not None:
            self._test_event("test_end", fields, completion_source=source, **reported)

    def _write(self, event: str, **fields: object) -> None:
        if self.path is None:
            return
        try:
            row = {
                "event": event,
                "at": datetime.now(UTC).isoformat(),
                "monotonic_ns": monotonic_ns(),
                **fields,
            }
            with self.path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(row, separators=(",", ":")) + "\n")
        except Exception as exc:
            self.path = None
            _capture_error(exc)

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionstart(self, session: pytest.Session) -> None:
        run_id = _matching(os.environ.get("GITHUB_RUN_ID"), r"[0-9]{1,20}")
        repository = _matching(
            os.environ.get("GITHUB_REPOSITORY"), r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}"
        )
        self._write(
            "session_start",
            run_id=run_id,
            run_attempt=_matching(os.environ.get("GITHUB_RUN_ATTEMPT"), r"[0-9]{1,10}"),
            job=_matching(os.environ.get("GITHUB_JOB"), r"[A-Za-z0-9_-]{1,100}"),
            commit=_matching(os.environ.get("GITHUB_SHA"), r"[A-Fa-f0-9]{40}"),
            shard=_matching(os.environ.get("UG_TEST_SHARD"), r"[0-9]{1,5}/[0-9]{1,5}"),
            run_url=(
                f"https://github.com/{repository}/actions/runs/{run_id}"
                if repository and run_id
                else None
            ),
            job_url=None,
            platform=sys.platform,
            python_version=platform.python_version(),
            pytest_version=pytest.__version__,
        )

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        self._plan(item.nodeid for item in session.items)
        self._write("collection_finish", collected=session.testscollected)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodeready(self, node) -> None:
        self.worker_ready += 1
        if self.worker_ready <= 64:
            self._write("worker_ready", worker=_matching(node.gateway.id, r"gw[0-9]{1,4}"))

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids: list[str]) -> None:
        self._plan(ids)
        self.worker_collections += 1
        if self.worker_collections <= 64:
            self._write(
                "worker_collection",
                worker=_matching(node.gateway.id, r"gw[0-9]{1,4}"),
                collected=len(ids),
            )

    def pytest_runtest_logstart(self, nodeid: str, location: tuple) -> None:
        self.started += 1
        if self.started == 1:
            self._write("first_test_start")
        if self.tracking_unavailable:
            return
        if len(self.active) >= MAX_ACTIVE_TESTS:
            self._stop_tracking("active_limit")
            return
        name = _test_name(nodeid)
        fields = {
            "test_id": self.started,
            "phase": "setup",
            "name_available": name in self.planned_names,
        }
        if name in self.planned_names:
            fields["test_name"] = name
        self.active[nodeid] = fields
        self._test_event("test_start", fields)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        fields = self.active.get(report.nodeid)
        if fields is None or report.when not in {"setup", "call", "teardown"}:
            return
        worker = _matching(
            getattr(getattr(getattr(report, "node", None), "gateway", None), "id", None),
            r"gw[0-9]{1,4}",
        )
        if worker is not None:
            fields["worker"] = worker
        reported = {
            "reported_phase": report.when,
            "reported_outcome": report.outcome
            if report.outcome in {"passed", "failed", "skipped"}
            else "other",
        }
        if report.when == "teardown":
            self._finish_test(report.nodeid, "teardown_report", **reported)
            return
        fields["phase"] = (
            "call" if report.when == "setup" and report.outcome == "passed" else "teardown"
        )
        self._test_event("test_phase", fields, **reported)

    def pytest_runtest_logfinish(self, nodeid: str, location: tuple) -> None:
        self.finished += 1
        self.last_finished_ns = monotonic_ns()
        if self.finished == 1:
            self._write("first_test_finish")
        self._finish_test(nodeid, "logfinish")

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session: pytest.Session, exitstatus: int) -> None:
        self._write(
            "session_finish",
            exit_code=int(exitstatus),
            started_events=self.started,
            finished_events=self.finished,
            last_test_finished_ns=self.last_finished_ns,
            worker_ready=self.worker_ready,
            worker_ready_dropped=max(self.worker_ready - 64, 0),
            worker_collections=self.worker_collections,
            worker_collections_dropped=max(self.worker_collections - 64, 0),
            active_test_count=None if self.tracking_unavailable else len(self.active),
            recorded_test_events=self.test_events,
            test_tracking_unavailable=self.tracking_unavailable,
        )


def pytest_configure(config: pytest.Config) -> None:
    path = os.environ.get("UG_UNIT_LIFECYCLE_PATH")
    if not path or hasattr(config, "workerinput") or os.environ.get("PYTEST_XDIST_WORKER"):
        return
    try:
        with Path(path).open("x", encoding="utf-8"):
            pass
    except FileExistsError as exc:
        if Path(path).is_dir():
            _capture_error(exc)
        return
    except Exception as exc:
        _capture_error(exc)
        return
    try:
        config.pluginmanager.register(UnitLifecycle(path), "ug-unit-lifecycle-recorder")
    except Exception as exc:
        _capture_error(exc)
