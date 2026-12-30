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
        self._write("collection_finish", collected=session.testscollected)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodeready(self, node) -> None:
        self.worker_ready += 1
        if self.worker_ready <= 64:
            self._write("worker_ready", worker=_matching(node.gateway.id, r"gw[0-9]{1,4}"))

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids: list[str]) -> None:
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

    def pytest_runtest_logfinish(self, nodeid: str, location: tuple) -> None:
        self.finished += 1
        self.last_finished_ns = monotonic_ns()
        if self.finished == 1:
            self._write("first_test_finish")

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
