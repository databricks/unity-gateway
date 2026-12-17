"""Cleanup failure artifacts retain process metadata without command arguments."""

import json
import os
import runpy
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos"
process_group_members = runpy.run_path(str(SCRIPTS / "diagnostics.py"))["process_group_members"]


def test_process_group_snapshot_filters_and_bounds_private_metadata():
    rows = ["1 0 1 0 0 S /private/unrelated-secret"]
    rows += [" ", "2 0 42 501 501 Z", "3 0 invalid 501 501 S private-secret"]
    rows += [f"{pid} 3 42 501 502 Z+ /private/secret/screencapture" for pid in range(100, 140)]
    result = process_group_members("\n".join(rows), 42)
    assert result["member_count"] == 40
    assert result["unparsed_rows"] == 3
    assert len(result["members"]) == 32
    assert result["members"][0] == {
        "pid": 100,
        "ppid": 3,
        "pgid": 42,
        "uid": 501,
        "ruid": 502,
        "state": "Z+",
        "executable": "screencapture",
    }
    assert "secret" not in json.dumps(result)
    unknown = process_group_members("5 3 42 501 501 S /private/secret executable", 42)
    assert unknown["members"][0]["executable"] == "other"
    assert "secret" not in json.dumps(unknown)
    assert process_group_members(rows[0], 42) == {
        "members": [],
        "member_count": 0,
        "unparsed_rows": 0,
    }


@pytest.mark.skipif(os.name != "posix", reason="Native probe cleanup uses POSIX process groups")
@pytest.mark.parametrize("capability", ["inference", "skill"])
@pytest.mark.parametrize("failure", ["signal", "inspection", "artifact"])
def test_cleanup_failure_retains_real_process_snapshot_without_changing_failure(
    tmp_path, capability, failure
):
    child = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import terminal
private = Path(sys.argv[2]) / 'private'
private.mkdir()
failure = sys.argv[4]
(private / 'pid.txt').write_text('invalid' if failure == 'inspection' else str(os.getpgrp()))
(private / 'status.txt').write_text('0')
(private / 'output.txt').write_text('original output')
evidence = Path(sys.argv[2]) / 'macos-cowork-evidence'
if sys.argv[3] != 'inference':
    evidence /= sys.argv[3]
if failure == 'artifact':
    (evidence / 'cleanup-processes.json').mkdir(parents=True)
errors = terminal.cleanup(private, 'original failure', sys.argv[3])
assert len(errors) == 1 and errors[0].startswith('Stop probe process group: ')
if failure != 'inspection':
    assert errors == ['Stop probe process group: Refusing to terminate the runner process group']
assert not private.exists()
if failure != 'artifact':
    snapshot = json.loads((evidence / 'cleanup-processes.json').read_text())
    assert snapshot['runner_uid'] == os.getuid()
    assert snapshot['time_unix'] > 0
    if failure == 'inspection':
        assert snapshot['inspection_error'] == 'ValueError'
    else:
        assert snapshot['probe_pgid'] == os.getpgrp()
        member = next(p for p in snapshot['members'] if p['pid'] == os.getpid())
        assert member['uid'] == os.geteuid() and member['ruid'] == os.getuid()
    assert 'secret-argument' not in json.dumps(snapshot)
assert 'original failure' in (evidence / 'terminal.txt').read_text()
assert 'original output' in (evidence / 'terminal.txt').read_text()
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(SCRIPTS),
            str(tmp_path),
            capability,
            failure,
            "secret-argument",
        ],
        env={**os.environ, "RUNNER_TEMP": str(tmp_path)},
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, result.stderr
