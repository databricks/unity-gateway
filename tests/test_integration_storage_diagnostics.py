"""Storage diagnostics must survive the volume that held the evidence."""

import errno
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.integration.utils import harness
from tests.owners import TestOwner


@pytest.fixture
def session(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    user = harness.UserSession(tmp_path / "case", project, tmp_path / "ug", tmp_path / "evidence")
    user.env["DATABRICKS_BEARER"] = "private-storage-test-token"
    return user


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_successful_record_keeps_redaction_and_does_not_inspect_storage(session, monkeypatch):
    def unexpected(*args):
        pytest.fail("Storage inspection must only run after an I/O failure")

    monkeypatch.setattr(session, "_report_storage_error", unexpected)
    session.record("evidence.json", {"message": "private-storage-test-token"})
    assert json.loads((session.artifacts / "evidence.json").read_text()) == {
        "message": "<redacted>"
    }


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_failed_report_does_not_mask_original_error(session, monkeypatch, capsys):
    path = session.artifacts / "evidence.json"
    failure = PermissionError(errno.EACCES, "locked", str(path))
    real_write = Path.write_text

    def write(target, *args, **kwargs):
        if target == path:
            raise failure
        return real_write(target, *args, **kwargs)

    def broken_report(*args, **kwargs):
        raise RuntimeError("report exploded private-storage-test-token")

    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(session, "_report_storage_error", broken_report)
    with pytest.raises(PermissionError) as caught:
        session.record("evidence.json", {"status": "failed"})
    assert caught.value is failure
    output = capsys.readouterr().out
    assert "Integration storage report failed" in output
    assert "<redacted>" in output and "private-storage-test-token" not in output


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_broken_stdout_does_not_mask_original_error(session, monkeypatch):
    path = session.artifacts / "evidence.json"
    failure = PermissionError(errno.EACCES, "locked", str(path))
    real_write = Path.write_text

    def write(target, *args, **kwargs):
        if target == path:
            raise failure
        return real_write(target, *args, **kwargs)

    def broken_print(*args, **kwargs):
        raise OSError(errno.EBADF, "stdout is gone")

    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(harness, "print", broken_print, raising=False)
    with pytest.raises(PermissionError) as caught:
        session.record("evidence.json", {"status": "failed"})
    assert caught.value is failure


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_repeated_failures_report_storage_state_once(session, monkeypatch, capsys):
    path = session.artifacts / "evidence.json"
    failure = OSError(errno.EIO, "io error", str(path))
    real_write = Path.write_text
    calls = []

    def write(target, *args, **kwargs):
        if target == path:
            raise failure
        return real_write(target, *args, **kwargs)

    def inspect(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(harness.subprocess, "run", inspect)
    monkeypatch.setattr(harness, "os", SimpleNamespace(name="nt", environ=os.environ))
    for attempt in range(2):
        with pytest.raises(OSError) as caught:
            session.record("evidence.json", {"attempt": attempt})
        assert caught.value is failure
    output = capsys.readouterr().out
    assert len(calls) == 1
    assert output.count("Integration storage failure:") == 1
    assert output.count("Unwritten integration evidence") == 2


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_failed_write_keeps_real_local_disk_state(session, monkeypatch, capsys):
    path = session.artifacts / "evidence.json"
    failure = PermissionError(errno.EACCES, "locked", str(path))
    real_write = Path.write_text

    def write(target, *args, **kwargs):
        if target == path:
            raise failure
        return real_write(target, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(harness, "os", SimpleNamespace(name="posix", environ=os.environ))
    with pytest.raises(PermissionError) as caught:
        session.record("evidence.json", {"status": "failed"})
    assert caught.value is failure
    output = capsys.readouterr().out
    line = next(line for line in output.splitlines() if line.startswith("Integration storage"))
    state = json.loads(line.split(": ", 1)[1])
    assert state["volume"]["total"] > 0 and state["volume"]["free"] >= 0
    parent = next(entry for entry in state["paths"] if entry["path"] == str(path.parent))
    assert "device" in parent and "mode" in parent
    assert "Windows storage inspection" not in output


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("inspection", ["success", "exit", "unavailable", "timeout"])
def test_failed_write_logs_path_volume_and_windows_events_without_masking_error(
    session, monkeypatch, capsys, inspection
):
    path = session.artifacts / "windows-mcp-proxy-diagnostics.json"
    failure = OSError(errno.EINVAL, "device unavailable private-storage-test-token", str(path))
    failure.winerror = 433
    real_write = Path.write_text
    real_stat = Path.stat
    writes = []
    calls = []

    def write(target, *args, **kwargs):
        if target == path:
            writes.append(target)
            raise failure
        return real_write(target, *args, **kwargs)

    def stat(target, *args, **kwargs):
        if target == session.home:
            raise failure
        return real_stat(target, *args, **kwargs)

    def inspect(args, **kwargs):
        calls.append((args, kwargs))
        assert Path(args[0]).is_absolute()
        assert kwargs["cwd"] == Path(session.env["SYSTEMROOT"])
        assert kwargs["env"] == os.environ and kwargs["env"] is not session.env
        assert kwargs["timeout"] == 15
        assert kwargs["stdin"] == subprocess.DEVNULL
        for command in ("Get-Volume", "Get-Disk", "Get-WinEvent"):
            assert command in args[-1]
        if inspection == "unavailable":
            raise OSError("inspection unavailable private-storage-test-token")
        if inspection == "timeout":
            raise subprocess.TimeoutExpired(args, 15)
        return subprocess.CompletedProcess(
            args,
            1 if inspection == "exit" else 0,
            stdout="disk event private-storage-test-token",
            stderr="inspection stderr",
        )

    def unavailable_volume(*args):
        raise failure

    session.env["SYSTEMROOT"] = str(session.home.parent / "Windows")
    # Only unavailable filesystem/Windows command boundaries are injected; reporting stays real.
    monkeypatch.setattr(Path, "write_text", write)
    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(harness.shutil, "disk_usage", unavailable_volume)
    monkeypatch.setattr(harness.subprocess, "run", inspect)
    monkeypatch.setattr(harness, "os", SimpleNamespace(name="nt", environ=os.environ))
    with pytest.raises(OSError) as caught:
        session.record(
            "windows-mcp-proxy-diagnostics.json", {"stdout": "private-storage-test-token"}
        )
    assert caught.value is failure
    assert writes == [path] and len(calls) == 1
    output = capsys.readouterr().out
    assert "private-storage-test-token" not in output
    assert "<redacted>" in output and "Unwritten integration evidence" in output
    line = next(line for line in output.splitlines() if line.startswith("Integration storage"))
    state = json.loads(line.split(": ", 1)[1])
    assert state["write"]["errno"] == errno.EINVAL and state["write"]["winerror"] == 433
    assert state["paths"][0]["length"] == len(str(path))
    home = next(entry for entry in state["paths"] if entry["path"] == str(session.home))
    assert home["winerror"] == 433 and state["volume"]["winerror"] == 433
    assert (
        "inspection stderr" in output
        if inspection in {"success", "exit"}
        else "inspection failed" in output
    )
    assert ("Windows storage inspection: 1" in output) == (inspection == "exit")
