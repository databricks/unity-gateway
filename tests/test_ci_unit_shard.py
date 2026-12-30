"""Checkpoint retention does not depend on completing test-process cleanup."""

import builtins
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import ci_unit_shard as shard

SECRET = "private-checkpoint-sentinel"
SOURCE = "tests/test_ci_unit_shard.py"


def state(directory, **changes):
    directory.mkdir(exist_ok=True)
    value = {
        "version": 1,
        "phase": "launching",
        "deadline": time.time() + 5,
        "worker": None,
        "child": None,
        "exit_code": None,
    }
    value.update(changes)
    shard.atomic_write_json(directory / "state.json", value)
    return value


def test_state_reader_allows_replacement_while_its_snapshot_is_open(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    before = state(directory)
    path = directory / "state.json"
    after = {**before, "phase": "failed", "exit_code": 1}
    replaced = []

    def replace_during_read(original_open):
        def open_snapshot(file, mode="r", *args, **kwargs):
            stream = original_open(file, mode, *args, **kwargs)
            if file == path and mode == "rb":
                try:
                    shard.atomic_write_json(path, after)
                    replaced.append(True)
                except BaseException:
                    stream.close()
                    raise
            return stream

        return open_snapshot

    # Hold a real reader open across the writer's atomic replacement on every OS.
    monkeypatch.setattr(builtins, "open", replace_during_read(builtins.open))
    monkeypatch.setattr(io, "open", replace_during_read(io.open))
    assert shard.read_state(directory) == before
    assert replaced == [True]
    assert json.loads(path.read_text()) == after


def test_worker_records_atomic_writer_runtime_failure(tmp_path, monkeypatch):
    directory = tmp_path / "private"
    state(directory)
    write_json = shard.atomic_write_json
    writes = []

    def fail_first_write(path, value):
        writes.append(value.copy())
        if len(writes) == 1:
            raise RuntimeError("atomic state write failed")
        write_json(path, value)

    # config_io wraps an OS write failure in RuntimeError at this I/O boundary.
    monkeypatch.setattr(shard, "atomic_write_json", fail_first_write)
    assert shard.worker(directory, [sys.executable, "-c", "raise SystemExit(0)"]) == 0
    result = shard.read_state(directory)
    assert result["phase"] == "failed"
    assert result["exit_code"] == 1


def row(**changes):
    value = {
        "event": "test_phase",
        "at": "2026-12-29T00:00:00+00:00",
        "monotonic_ns": 1,
        "test_id": 1,
        "test_name": SOURCE + "::test_checkpoint_preserves_all_validated_fields",
        "phase": "teardown",
        "reported_phase": "call",
        "reported_outcome": "failed",
        "name_available": True,
        "worker": "gw0",
    }
    return {**value, **changes}


def write_rows(tmp_path, rows, suffix=b""):
    (tmp_path / "unit-lifecycle.jsonl").write_bytes(
        b"".join(json.dumps(item).encode() + b"\n" for item in rows) + suffix
    )


@pytest.mark.parametrize("code", [0, 7])
def test_background_survives_launcher_exit_without_inheriting_output(tmp_path, code):
    directory = tmp_path / "private"
    release = tmp_path / "release"
    child_code = (
        "import sys,time; from pathlib import Path; end=time.time()+10\n"
        "while not Path(sys.argv[1]).exists() and time.time()<end: time.sleep(0.02)\n"
        f"print(123); raise SystemExit({code})"
    )
    launcher = (
        "import sys,time; from pathlib import Path; from scripts import ci_unit_shard as s; "
        f"s.launch(Path(sys.argv[1]), [sys.executable, '-c', {child_code!r}, sys.argv[2]], time.time()+10)"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", launcher, str(directory), str(release)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=3,
            check=False,
        )
        assert result.returncode == 0
        assert result.stdout == result.stderr == b""
        assert shard.read_state(directory)["phase"] not in shard.TERMINAL
        release.touch()
        finished = subprocess.run(
            [sys.executable, str(Path(shard.__file__)), "wait", "--directory", str(directory)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=12,
            check=False,
        )
        assert finished.returncode == code
        assert finished.stdout == finished.stderr == b""
        assert (directory / "stdout.log").read_bytes() == f"123{os.linesep}".encode()
        assert (directory / "stderr.log").read_bytes() == b""
        if os.name != "nt":
            assert directory.stat().st_mode & 0o777 == 0o700
            for name in ("state.json", "stdout.log", "stderr.log"):
                assert (directory / name).stat().st_mode & 0o777 == 0o600
    finally:
        release.touch(exist_ok=True)
        if directory.exists():
            shard.cleanup(directory)


def test_checkpoint_and_deadline_return_while_child_still_needs_cleanup(tmp_path):
    directory = tmp_path / "private"
    heartbeat = tmp_path / "heartbeat"
    code = (
        "import sys,time; from pathlib import Path; p=Path(sys.argv[1]); end=time.time()+6\n"
        "while time.time()<end: p.write_text(str(time.monotonic_ns())); time.sleep(0.02)"
    )
    process = shard.launch(directory, [sys.executable, "-c", code, str(heartbeat)], time.time() + 5)
    try:
        assert shard.wait_status(directory, until=time.time() + 0.3) is None
        saved_deadline = shard.read_state(directory)["deadline"]
        checkpoint = tmp_path / "checkpoint"
        shard.snapshot(directory, checkpoint)
        assert (checkpoint / "snapshot.json").is_file()
        assert shard.wait_status(directory) == 124
        assert shard.read_state(directory)["deadline"] == saved_deadline
        shard.snapshot(directory, tmp_path / "final")
        assert heartbeat.exists()
        before = heartbeat.read_bytes()
        time.sleep(0.1)
        assert heartbeat.read_bytes() != before
        assert (tmp_path / "final" / "snapshot.json").is_file()
        assert shard.cleanup(directory) == 0
        stopped = heartbeat.read_bytes()
        time.sleep(0.1)
        assert heartbeat.read_bytes() == stopped
    finally:
        shard.cleanup(directory)
        process.wait(timeout=3)


def test_checkpoint_preserves_all_validated_fields_and_original_coverage_report(tmp_path):
    directory = tmp_path / "private"
    state(directory)
    rows = [
        row(),
        row(
            event="session_finish",
            active_test_count=None,
            exit_code=1,
            started_events=1,
            finished_events=1,
            last_test_finished_ns=2,
            worker_ready=1,
            worker_ready_dropped=0,
            worker_collections=1,
            worker_collections_dropped=0,
            recorded_test_events=3,
            test_tracking_unavailable=True,
        ),
    ]
    write_rows(tmp_path, rows)
    original = json.dumps(
        {"selected": 1, "collected": {SOURCE: 2}, "units": [["test", SECRET]]}
    ).encode()
    report = tmp_path / "shard-report.json"
    report.write_bytes(original)
    shard.snapshot(directory, tmp_path / "checkpoint")
    actual = [
        json.loads(line)
        for line in (tmp_path / "checkpoint/unit-lifecycle.jsonl").read_text().splitlines()
    ]
    assert actual == rows
    metadata = json.loads((tmp_path / "checkpoint/snapshot.json").read_text())
    assert metadata["tracking_unavailable"] is True
    assert metadata["collected"] == {SOURCE: 2}
    assert metadata["selected"] == 1
    assert report.read_bytes() == original
    assert SECRET not in "".join(p.read_text() for p in (tmp_path / "checkpoint").iterdir())
    assert {p.name for p in (tmp_path / "checkpoint").iterdir()} == {
        "snapshot.json",
        "unit-lifecycle.jsonl",
    }


@pytest.mark.parametrize(
    "bad",
    [
        {"private": SECRET},
        {"test_name": SOURCE + "::test_x[" + SECRET + "]"},
        {"phase": SECRET},
        {"test_name": "tests/not_a_real_file.py::test_x"},
    ],
)
def test_invalid_lifecycle_row_stops_prefix_without_exporting_values(tmp_path, bad):
    directory = tmp_path / "private"
    state(directory)
    write_rows(tmp_path, [row(), row(**bad), row(test_id=2)])
    metadata = shard.snapshot(directory, tmp_path / "checkpoint")
    assert metadata["invalid_rows"] == 1
    assert metadata["rows"] == 1
    assert SECRET not in "".join(p.read_text() for p in (tmp_path / "checkpoint").iterdir())


def test_partial_rows_and_partial_report_are_explicit(tmp_path):
    directory = tmp_path / "private"
    state(directory)
    write_rows(tmp_path, [row()], b'{"private":"' + SECRET.encode())
    (tmp_path / "shard-report.json").write_text('{"units":')
    metadata = shard.snapshot(directory, tmp_path / "checkpoint")
    assert metadata["partial_line"] is True
    assert metadata["rows"] == 1
    assert metadata["report_invalid"] is True
    assert metadata["report_available"] is False


@pytest.mark.parametrize("kind", ["rows", "bytes"])
def test_checkpoint_caps_are_explicit(tmp_path, kind):
    directory = tmp_path / "private"
    state(directory)
    if kind == "rows":
        write_rows(tmp_path, [row()] * (shard.MAX_ROWS + 1))
    else:
        (tmp_path / "unit-lifecycle.jsonl").write_bytes(b"x" * (shard.MAX_BYTES + 1))
    metadata = shard.snapshot(directory, tmp_path / "checkpoint")
    assert metadata["capped"] is True
    assert metadata["rows"] <= shard.MAX_ROWS


def test_malformed_private_state_fails_without_logging_contents(tmp_path):
    directory = tmp_path / "private"
    directory.mkdir()
    (directory / "state.json").write_text(SECRET)
    result = subprocess.run(
        [sys.executable, str(Path(shard.__file__)), "wait", "--directory", str(directory)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=3,
        check=False,
    )
    assert result.returncode == 1
    assert result.stdout == result.stderr == b""


@pytest.mark.parametrize("code", [-1073741819, 3221225477])
def test_native_crash_status_is_preserved_without_normalization(tmp_path, code):
    directory = tmp_path / "private"
    state(directory, phase="exited", exit_code=code)
    assert shard.wait_status(directory) == code
    metadata = shard.snapshot(directory, tmp_path / "checkpoint")
    assert metadata["exit_code"] == code
    assert metadata["gate_exit_code"] == code


@pytest.mark.parametrize("code", [True, -(2**31) - 1, 2**32])
def test_invalid_native_status_is_refused(tmp_path, code):
    directory = tmp_path / "private"
    state(directory, phase="exited", exit_code=code)
    with pytest.raises(ValueError):
        shard.read_state(directory)


@pytest.mark.parametrize("failure", ["gone", "denied", "exit_query", "time_query", "exited"])
def test_windows_identity_query_separates_gone_from_indeterminate(monkeypatch, failure):
    """Native query failures need injection to exercise them without OS privileges."""

    def exit_code(handle, pointer):
        pointer._obj.value = 0 if failure == "exited" else 259
        return failure != "exit_query"

    kernel = SimpleNamespace(
        OpenProcess=Mock(return_value=0 if failure in {"gone", "denied"} else 1),
        GetExitCodeProcess=Mock(side_effect=exit_code),
        GetProcessTimes=Mock(return_value=0 if failure == "time_query" else 1),
        CloseHandle=Mock(),
    )
    monkeypatch.setattr(shard, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(shard.ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    monkeypatch.setattr(
        shard.ctypes, "get_last_error", lambda: 87 if failure == "gone" else 5, raising=False
    )
    if failure in {"gone", "exited"}:
        assert shard.process_identity(123) is None
    else:
        with pytest.raises(OSError):
            shard.process_identity(123)
    assert kernel.CloseHandle.call_count == (0 if failure in {"gone", "denied"} else 1)


def test_procfs_permission_failure_is_not_process_exit(monkeypatch):
    """Procfs access denial cannot be induced reliably for the current process."""
    monkeypatch.setattr(shard, "os", SimpleNamespace(name="posix"))
    with monkeypatch.context() as context:
        context.setattr(Path, "read_text", Mock(side_effect=PermissionError("unavailable")))
        with pytest.raises(PermissionError):
            shard.process_identity(123)
    with monkeypatch.context() as context:
        context.setattr(Path, "read_text", Mock(side_effect=FileNotFoundError()))
        assert shard.process_identity(123) is None


def test_unavailable_identity_fails_worker_and_cleanup(tmp_path, monkeypatch):
    """Worker and cleanup consume the independently tested OS identity boundary."""
    directory = tmp_path / "private"
    state(directory)
    monkeypatch.setattr(shard, "process_identity", Mock(side_effect=PermissionError("unavailable")))
    marker = tmp_path / "started"
    assert (
        shard.worker(
            directory,
            [
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
                str(marker),
            ],
        )
        == 0
    )
    assert shard.read_state(directory)["phase"] == "failed"
    assert shard.wait_status(directory) == 1
    assert not marker.exists()
    state(directory, child={"pid": 123, "created": "1"})
    assert shard.cleanup(directory) == 1


def test_replay_refuses_nonregular_output(tmp_path):
    directory = tmp_path / "private"
    state(directory, phase="exited", exit_code=0)
    assert shard.wait_status(directory) == 0
    (directory / "stdout.log").mkdir()
    with pytest.raises(ValueError):
        shard.replay(directory)


def test_cleanup_accepts_confirmed_exit_between_validation_and_termination(tmp_path, monkeypatch):
    """The owned process can exit while the native termination command starts."""
    directory = tmp_path / "private"
    identity = {"pid": 123, "created": "1"}
    state(directory, child=identity)
    monkeypatch.setattr(shard, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(shard, "process_identity", Mock(side_effect=[identity, None]))
    monkeypatch.setattr(
        shard.subprocess_cross_os, "popen", Mock(return_value=Mock(wait=Mock(return_value=128)))
    )
    assert shard.cleanup(directory) == 0


def test_cleanup_refuses_reused_identity(tmp_path):
    directory = tmp_path / "private"
    process = shard.launch(
        directory, [sys.executable, "-c", "import time; time.sleep(5)"], time.time() + 4
    )
    try:
        ready_by = time.monotonic() + 3
        while shard.read_state(directory)["child"] is None and time.monotonic() < ready_by:
            time.sleep(0.05)
        original = shard.read_state(directory)
        assert original["child"] is not None
        forged = {
            **original,
            "worker": None,
            "child": {**original["child"], "created": original["child"]["created"] + "0"},
        }
        shard.atomic_write_json(directory / "state.json", forged)
        assert shard.cleanup(directory) == 1
        assert shard.process_identity(original["child"]["pid"]) == original["child"]
        shard.atomic_write_json(directory / "state.json", original)
    finally:
        shard.cleanup(directory)
        process.wait(timeout=3)


def test_public_launch_preserves_full_report_and_pytest_arguments(tmp_path):
    directory = tmp_path / "private"
    environment = {
        **os.environ,
        "UG_UNIT_DEADLINE": str(time.time() + 20),
        "UG_TEST_SHARD": "1/1",
        "UG_TEST_SHARD_REPORT": str(tmp_path / "shard-report.json"),
        "UG_UNIT_LIFECYCLE_PATH": str(tmp_path / "unit-lifecycle.jsonl"),
    }
    try:
        result = subprocess.run(
            [
                sys.executable,
                str(Path(shard.__file__)),
                "launch",
                "--directory",
                str(directory),
                "--",
                "tests/test_failure_log.py",
                "-q",
                "-n",
                "0",
                "--reruns",
                "0",
                "-o",
                "faulthandler_timeout=60",
                "--junitxml=" + str(tmp_path / "junit.xml"),
            ],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=25,
            check=False,
        )
        assert result.returncode == 0
        assert result.stdout == result.stderr == b""
        assert shard.wait_status(directory) == 0
        original = (tmp_path / "shard-report.json").read_bytes()
        full = json.loads(original)
        assert full["units"]
        assert full["selected"] == 1
        snapshot = json.loads((tmp_path / "unit-checkpoint/snapshot.json").read_text())
        assert snapshot["selected"] == full["selected"]
        assert snapshot["collected"] == full["collected"]
        assert "units" not in snapshot
        assert snapshot["invalid_rows"] == 0
        shard.snapshot(directory, tmp_path / "final")
        assert (tmp_path / "shard-report.json").read_bytes() == original
        assert (tmp_path / "junit.xml").is_file()
    finally:
        if directory.exists():
            shard.cleanup(directory)
