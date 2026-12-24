"""Real subprocess checks for Linux CUJ12's diagnostics-only account observer."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.e2e_cuj.helpers.mdm_diagnostics import run_account_command
from tests.e2e_cuj.helpers.session import UserSession

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux MDM account evidence")


def _session(tmp_path):
    return UserSession(tmp_path, Path(sys.executable), tmp_path / "artifacts", "inert-bearer")


@pytest.mark.parametrize("outcome", ["success", "exit", "timeout", "unchecked_exit"])
def test_account_command_records_real_child_outcomes_without_changing_them(tmp_path, outcome):
    import pwd

    session = _session(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    secret = "inert-command-and-output-secret"
    code = {
        "success": "import sys; print(sys.argv[1])",
        "exit": "import sys; sys.exit(7)",
        "unchecked_exit": "import sys; sys.exit(7)",
        "timeout": "import time; time.sleep(30)",
    }[outcome]

    def run():
        return run_account_command(
            session,
            "useradd",
            user,
            session.home,
            [sys.executable, "-I", "-c", code, secret],
            timeout=0.2 if outcome == "timeout" else 10,
            check=outcome != "unchecked_exit",
        )

    if outcome in ("success", "unchecked_exit"):
        result = run()
        assert result.returncode == (0 if outcome == "success" else 7)
        expected = "completed"
    elif outcome == "exit":
        with pytest.raises(subprocess.CalledProcessError) as failure:
            run()
        assert failure.value.returncode == 7
        expected = "CalledProcessError"
    else:
        with pytest.raises(subprocess.TimeoutExpired) as failure:
            run()
        assert failure.value.cmd[-1] == secret
        expected = "TimeoutExpired"

    start = json.loads((session.artifacts / "account-useradd-start.json").read_text())
    finish = json.loads((session.artifacts / "account-useradd-finish.json").read_text())
    assert start["outcome"] == "started"
    assert finish["outcome"] == expected
    assert (
        finish["returncode"]
        == {
            "success": 0,
            "exit": 7,
            "unchecked_exit": 7,
            "timeout": None,
        }[outcome]
    )
    assert start["timestamp"] <= finish["timestamp"]
    assert finish["elapsed_seconds"] >= start["elapsed_seconds"] >= 0
    assert finish["identity"]["uid"] == os.getuid()
    assert finish["paths"][str(session.home)]["mode"] == oct(session.home.lstat().st_mode)
    assert len(finish["processes"]) <= 50
    assert all(len(row) == 6 for row in finish["processes"])
    assert set(finish["ci"]) == {
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
        "GITHUB_JOB",
        "GITHUB_SHA",
    }
    evidence = "".join(path.read_text() for path in session.artifacts.iterdir())
    assert secret not in evidence
    assert "inert-bearer" not in evidence
    assert code not in evidence


def test_account_command_preserves_failure_when_artifact_storage_is_missing(tmp_path, capsys):
    session = _session(tmp_path)
    session.artifacts.rmdir()
    with pytest.raises(subprocess.CalledProcessError) as failure:
        run_account_command(
            session,
            "mkdir",
            "ug-cuj-dev",
            session.home,
            [sys.executable, "-I", "-c", "import sys; sys.exit(9)"],
            timeout=10,
        )
    assert failure.value.returncode == 9
    assert "MDM account evidence unavailable (FileNotFoundError)" in capsys.readouterr().out


def test_account_snapshot_failure_is_recorded_without_masking_the_command(tmp_path):
    session = _session(tmp_path)
    result = run_account_command(
        session,
        "mkdir",
        "invalid\x00account",
        session.home,
        [sys.executable, "-I", "-c", "pass"],
        timeout=10,
    )
    assert result.returncode == 0
    finish = json.loads((session.artifacts / "account-mkdir-finish.json").read_text())
    assert finish["outcome"] == "completed"
    assert finish["snapshot_error"] == "ValueError"
    assert "invalid" not in json.dumps(finish)
