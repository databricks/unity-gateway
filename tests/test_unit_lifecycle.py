import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import unit_lifecycle

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("workers", "capture"),
    [
        (0, "enabled"),
        (2, "enabled"),
        (0, "invalid"),
        (0, "append_failure"),
        (0, "disabled"),
        (0, "existing"),
        (0, "success"),
    ],
)
def test_shard_preserves_private_lifecycle_evidence(tmp_path, workers, capture):
    case = tmp_path / "test_case.py"
    count = 2 if workers else 1
    values = ["private-prompt-not-for-artifacts"] * count
    body = (
        "    path = Path(os.environ['UG_UNIT_LIFECYCLE_PATH'])\n"
        "    path.unlink()\n"
        "    path.mkdir()\n"
        "    assert False\n"
        if capture == "append_failure"
        else f"    assert {capture == 'success'}\n"
    )
    case.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "import pytest\n"
        f"@pytest.mark.parametrize('value', {values!r})\n"
        "def test_case(value):\n" + body,
        encoding="utf-8",
    )
    evidence = tmp_path / "lifecycle.jsonl"
    if capture == "existing":
        evidence.write_text("owned-by-parent\n", encoding="utf-8")
    capture_path = {
        "enabled": str(evidence),
        "append_failure": str(evidence),
        "success": str(evidence),
        "existing": str(evidence),
        "invalid": str(tmp_path),
        "disabled": "",
    }[capture]
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "PYTEST_ADDOPTS": "",
        "UG_UNIT_LIFECYCLE_PATH": capture_path,
        "UG_TEST_SHARD": "",
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_JOB": "unit-windows",
        "GITHUB_SHA": "a" * 40,
        "GITHUB_REPOSITORY": "example/repository",
        "GITHUB_TOKEN": "private-token-not-for-artifacts",
    }
    env.pop("PYTEST_XDIST_WORKER", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.unit_lifecycle",
            "-c",
            os.devnull,
            "--rootdir",
            str(tmp_path),
            f"--confcutdir={tmp_path}",
            "-n",
            str(workers),
            "--reruns",
            "0",
            "-q",
            str(case),
        ],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )
    expected_exit = 0 if capture == "success" else 1
    assert result.returncode == expected_exit, result.stdout + result.stderr
    assert (f"{count} passed" if expected_exit == 0 else f"{count} failed") in result.stdout
    if capture not in ("enabled", "success"):
        if capture == "append_failure":
            assert evidence.is_dir()
            assert result.stderr.count("Unit lifecycle capture unavailable:") == 1
            assert str(tmp_path) not in result.stderr
            return
        if capture == "existing":
            assert evidence.read_text(encoding="utf-8") == "owned-by-parent\n"
        else:
            assert not evidence.exists()
        if capture == "invalid":
            assert "Unit lifecycle capture unavailable:" in result.stderr
            assert str(tmp_path) not in result.stderr
        return
    text = evidence.read_text(encoding="utf-8")
    assert "private-prompt-not-for-artifacts" not in text
    assert "private-token-not-for-artifacts" not in text
    events = [json.loads(line) for line in text.splitlines()]
    assert events[0]["event"] == "session_start"
    assert events[0]["run_id"] == "12345"
    assert events[0]["run_attempt"] == "2"
    assert events[0]["job"] == "unit-windows"
    assert events[0]["commit"] == "a" * 40
    assert events[0]["run_url"] == "https://github.com/example/repository/actions/runs/12345"
    assert events[-1]["event"] == "session_finish"
    assert events[-1]["exit_code"] == expected_exit
    assert events[-1]["started_events"] == count
    assert events[-1]["finished_events"] == count
    assert (
        events[0]["monotonic_ns"]
        <= events[-1]["last_test_finished_ns"]
        <= events[-1]["monotonic_ns"]
    )
    assert [event["monotonic_ns"] for event in events] == sorted(
        event["monotonic_ns"] for event in events
    )
    kinds = {event["event"] for event in events}
    assert {"session_start", "first_test_start", "first_test_finish", "session_finish"} <= kinds
    if count > 1:
        first_finish = next(event for event in events if event["event"] == "first_test_finish")
        assert events[-1]["last_test_finished_ns"] >= first_finish["monotonic_ns"]
    assert ("worker_ready" in kinds) == bool(workers)
    assert ("worker_collection" in kinds) == bool(workers)
    assert events[-1]["worker_ready"] == workers
    assert events[-1]["worker_collections"] == workers
    starts = [event for event in events if event["event"] == "test_start"]
    phases = [event for event in events if event["event"] == "test_phase"]
    ends = [event for event in events if event["event"] == "test_end"]
    assert len(starts) == len(ends) == count
    assert len(phases) == 2 * count
    assert {event["test_name"] for event in starts} == {"test_case.py::test_case"}
    assert {event["phase"] for event in starts} == {"setup"}
    assert {event["phase"] for event in phases} == {"call", "teardown"}
    assert {event["test_id"] for event in starts} == {event["test_id"] for event in ends}
    assert events[-1]["active_test_count"] == 0
    assert events[-1]["test_tracking_unavailable"] is False


@pytest.mark.parametrize(
    "setup_outcome,expected_phase",
    [("passed", "call"), ("failed", "teardown"), ("skipped", "teardown")],
)
def test_active_phase_tracks_pending_fixture_or_call_without_private_data(
    tmp_path, setup_outcome, expected_phase
):
    path = tmp_path / "lifecycle.jsonl"
    recorder = unit_lifecycle.UnitLifecycle(str(path))
    nodeid = "tests/test_example.py::TestCase::test_work[private-parameter]"
    recorder.pytest_collection_finish(
        SimpleNamespace(items=[SimpleNamespace(nodeid=nodeid)], testscollected=1)
    )
    recorder.pytest_runtest_logstart(nodeid, ())
    recorder.pytest_runtest_logreport(
        SimpleNamespace(
            nodeid=nodeid,
            when="setup",
            outcome=setup_outcome,
            node=SimpleNamespace(gateway=SimpleNamespace(id="gw2")),
            longrepr="private-report",
        )
    )

    text = path.read_text()
    row = json.loads(text.splitlines()[-1])
    assert row["event"] == "test_phase"
    assert row["test_name"] == "tests/test_example.py::TestCase::test_work"
    assert row["phase"] == expected_phase
    assert row["worker"] == "gw2"
    assert row["reported_outcome"] == setup_outcome
    assert "private-" not in text


@pytest.mark.parametrize(
    "nodeid",
    [
        "tests/test_secret.py::test_private[private-param]",
        "/private-home/test_example.py::test_work",
        "../private-home/test_example.py::test_work",
    ],
)
def test_active_names_require_planned_safe_source_name(tmp_path, nodeid):
    path = tmp_path / "lifecycle.jsonl"
    recorder = unit_lifecycle.UnitLifecycle(str(path))
    recorder.pytest_collection_finish(SimpleNamespace(items=[], testscollected=0))
    recorder.pytest_runtest_logstart(nodeid, ())

    row = json.loads(path.read_text().splitlines()[-1])
    assert row["name_available"] is False
    assert "test_name" not in row
    assert "private" not in path.read_text()


@pytest.mark.parametrize(
    "nodeid",
    [
        "private-home/test_example.py::test_work",
        "/private-home/test_example.py::test_work",
        "../private-home/test_example.py::test_work",
    ],
)
def test_collected_paths_outside_public_test_tree_are_withheld(tmp_path, nodeid):
    path = tmp_path / "lifecycle.jsonl"
    recorder = unit_lifecycle.UnitLifecycle(str(path))
    recorder.pytest_collection_finish(
        SimpleNamespace(items=[SimpleNamespace(nodeid=nodeid)], testscollected=1)
    )
    recorder.pytest_runtest_logstart(nodeid, ())

    row = json.loads(path.read_text().splitlines()[-1])
    assert row["name_available"] is False
    assert "test_name" not in row
    assert "private" not in path.read_text()


@pytest.mark.parametrize(
    "limit,reason",
    [
        ("MAX_TEST_EVENTS", "event_limit"),
        ("MAX_ACTIVE_TESTS", "active_limit"),
        ("MAX_PLANNED_NAMES", "planned_limit"),
    ],
)
def test_active_tracking_limits_mark_state_unavailable_and_keep_existing_counts(
    tmp_path, monkeypatch, limit, reason
):
    monkeypatch.setattr(unit_lifecycle, limit, 1)
    path = tmp_path / "lifecycle.jsonl"
    recorder = unit_lifecycle.UnitLifecycle(str(path))
    nodes = [
        "tests/test_example.py::test_one[private-one]",
        "tests/test_example.py::test_two[private-two]",
    ]
    recorder.pytest_collection_finish(
        SimpleNamespace(items=[SimpleNamespace(nodeid=n) for n in nodes], testscollected=2)
    )
    recorder.pytest_runtest_logstart(nodes[0], ())
    recorder.pytest_runtest_logstart(nodes[1], ())
    recorder.pytest_runtest_logfinish(nodes[0], ())
    recorder.pytest_runtest_logfinish(nodes[1], ())
    recorder.pytest_sessionfinish(SimpleNamespace(), 0)

    text = path.read_text()
    rows = [json.loads(line) for line in text.splitlines()]
    unavailable = [row for row in rows if row["event"] == "test_tracking_unavailable"]
    assert len(unavailable) == 1 and unavailable[0]["reason"] == reason
    assert recorder.active == {}
    assert rows[-1]["started_events"] == rows[-1]["finished_events"] == 2
    assert rows[-1]["test_tracking_unavailable"] is True
    assert rows[-1]["active_test_count"] is None
    assert "private-" not in text
