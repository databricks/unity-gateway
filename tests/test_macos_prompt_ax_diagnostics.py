import json
import os
import runpy
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos"
record_prompt_failure = runpy.run_path(str(SCRIPTS / "diagnostics.py"))["record_prompt_failure"]


@pytest.mark.parametrize(("sheets", "title_seen"), [(0, True), (1, False)])
def test_prompt_failure_metadata_excludes_ui_text_and_credentials(tmp_path, sheets, title_seen):
    evidence = tmp_path / "skill"
    evidence.mkdir()
    (tmp_path / "version.txt").write_text("4.23118.0\n")
    payload = {
        "appPid": 123,
        "windows": 1,
        "nodes": 12,
        "sheets": sheets,
        "textAreas": 0,
        "activeNewTaskTitleSeen": title_seen,
        "childStatuses": {"0": 8, "-25204": 2},
        "descriptionStatuses": {"0": 5},
        "prompt": "private-prompt",
        "token": "private-token",
    }
    record_prompt_failure(json.dumps(payload), evidence, tmp_path, "skill")
    text = (evidence / "prompt-ax-failures.jsonl").read_text()
    event = json.loads(text)
    assert event["captureStatus"] == "available"
    assert event["capability"] == "skill"
    assert event["desktopVersion"] == "4.23118.0"
    assert (event["appPid"], event["windows"], event["nodes"], event["textAreas"]) == (
        123,
        1,
        12,
        0,
    )
    assert datetime.fromisoformat(event["at"]).utcoffset().total_seconds() == 0
    assert event["sheets"] == sheets and event["activeNewTaskTitleSeen"] is title_seen
    assert event["childStatuses"] == {"0": 8, "-25204": 2}
    assert event["descriptionStatuses"] == {"0": 5}
    assert "private" not in text


@pytest.mark.parametrize("output", ['{"nodes": "private-prompt"}', "x" * 8193, "not json"])
def test_prompt_failure_invalid_metadata_is_reported_without_raw_output(tmp_path, output):
    evidence = tmp_path / "skill"
    evidence.mkdir()
    record_prompt_failure(output, evidence, tmp_path, "skill")
    text = (evidence / "prompt-ax-failures.jsonl").read_text()
    assert json.loads(text)["captureStatus"] == "unavailable"
    assert "private" not in text and "x" * 50 not in text
    # Evidence storage can fail without changing the original probe failure.
    record_prompt_failure("not json", tmp_path / "missing" / "directory", tmp_path, None)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("nodes", -1),
        ("windows", True),
        ("childStatuses", {"private-token": 1}),
        ("descriptionStatuses", {"0": "private-token"}),
    ],
)
def test_prompt_failure_rejects_invalid_counts_and_statuses(tmp_path, field, value):
    payload = {
        "appPid": 123,
        "windows": 1,
        "nodes": 12,
        "sheets": 0,
        "textAreas": 0,
        "activeNewTaskTitleSeen": True,
        "childStatuses": {"0": 8},
        "descriptionStatuses": {"0": 5},
    }
    payload[field] = value
    record_prompt_failure(json.dumps(payload), tmp_path, tmp_path, "skill")
    text = (tmp_path / "prompt-ax-failures.jsonl").read_text()
    assert json.loads(text)["captureStatus"] == "unavailable"
    assert "private-token" not in text


@pytest.mark.skipif(os.name != "posix", reason="macOS driver uses POSIX executable semantics")
@pytest.mark.parametrize(
    ("error", "captured", "storage_failure"),
    [
        ("Control unavailable: Write your prompt to Claude", True, False),
        ("Control unavailable: Write your prompt to Claude", False, True),
        ("AXValue failed for Write your prompt to Claude: -25204", False, False),
    ],
)
def test_prompt_failure_records_evidence_without_changing_native_error(
    tmp_path, error, captured, storage_failure
):
    driver = tmp_path / "desktop-ui"
    snapshot = [["AXTextArea", "", "Write your prompt to Claude", "", "", "1", "0"]]
    payload = {
        "appPid": 123,
        "windows": 1,
        "nodes": 12,
        "sheets": 0,
        "textAreas": 0,
        "activeNewTaskTitleSeen": True,
        "childStatuses": {"0": 8, "-25204": 2},
        "descriptionStatuses": {"0": 5},
        "untrusted": "private-prompt",
    }
    # The external macOS AX driver is unavailable; exercise the real Python failure boundary.
    driver.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"snapshot = {snapshot!r}\n"
        f"payload = {payload!r}\n"
        "if sys.argv[1] == 'snapshot': print(json.dumps(snapshot))\n"
        "else:\n"
        "    print(json.dumps(payload))\n"
        f"    print({error!r}, file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    driver.chmod(0o755)
    evidence = tmp_path / "macos-cowork-evidence"
    evidence.mkdir()
    if storage_failure:
        (evidence / "prompt-ax-failures.jsonl").mkdir()
    script = """
import sys
sys.path.insert(0, sys.argv[1])
import probe
try:
    probe.ui("type", "Write your prompt to Claude", "private-prompt")
except RuntimeError as error:
    assert str(error) == sys.argv[2]
else:
    raise AssertionError("native error was swallowed")
"""
    env = {
        **os.environ,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_JOB": "cowork-inference-macos",
        "GITHUB_SHA": "a" * 40,
    }
    result = subprocess.run(
        [sys.executable, "-c", script, str(SCRIPTS), error],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    artifact = evidence / "prompt-ax-failures.jsonl"
    assert artifact.is_file() is captured
    if not captured:
        return
    text = artifact.read_text()
    event = json.loads(text)
    assert event["captureStatus"] == "available"
    assert event["runId"] == "12345" and event["runAttempt"] == "2"
    assert event["job"] == "cowork-inference-macos" and event["commit"] == "a" * 40
    assert event["sessionId"] is None and event["jobUrl"] is None
    assert "private-prompt" not in text


@pytest.mark.skipif(os.name != "posix", reason="macOS diagnostics use POSIX signals and FIFOs")
@pytest.mark.parametrize("stage", ["version", "artifact"])
def test_prompt_failure_preserves_stop_during_diagnostic_io(tmp_path, stage):
    evidence = tmp_path / "macos-cowork-evidence"
    evidence.mkdir()
    blocked = evidence / ("version.txt" if stage == "version" else "prompt-ax-failures.jsonl")
    os.mkfifo(blocked)
    driver = tmp_path / "desktop-ui"
    # The external macOS AX driver is unavailable; the signal and blocked I/O are real.
    driver.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "print('Control unavailable: Write your prompt to Claude', file=sys.stderr)\n"
        "sys.exit(1)\n"
    )
    driver.chmod(0o755)
    script = """
import signal, sys
sys.path.insert(0, sys.argv[1])
import probe

def stop(signum, frame):
    while frame and frame.f_code.co_name != "record_prompt_failure":
        frame = frame.f_back
    if frame is None:
        raise AssertionError("signal arrived before diagnostic I/O")
    raise probe.ProbeStopped("stopped")

signal.signal(signal.SIGALRM, stop)
signal.setitimer(signal.ITIMER_REAL, 2)
try:
    probe.ui("type", "Write your prompt to Claude", "private", wait_until_enabled=False)
except probe.ProbeStopped as error:
    assert str(error) == "stopped"
else:
    raise AssertionError("diagnostic I/O swallowed the stop")
finally:
    signal.setitimer(signal.ITIMER_REAL, 0)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(SCRIPTS)],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
