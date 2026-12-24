"""Real subprocess checks for Linux CUJ12's diagnostics-only account observer."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.e2e_cuj.helpers.mdm_diagnostics import _local_account_identity, run_account_command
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
    assert {"GITHUB_SHA", "UG_REF"} <= finish["ci"].keys()
    evidence = "".join(path.read_text() for path in session.artifacts.iterdir())
    assert secret not in evidence
    assert code not in evidence


def test_account_snapshot_failure_is_recorded_without_masking_the_command(tmp_path):
    session = _session(tmp_path)
    result = run_account_command(
        session,
        "mkdir",
        "ug-cuj-dev",
        session.home / "invalid\x00home",
        [sys.executable, "-I", "-c", "pass"],
        timeout=10,
    )
    assert result.returncode == 0
    finish = json.loads((session.artifacts / "account-mkdir-finish.json").read_text())
    assert finish["outcome"] == "completed"
    assert finish["snapshot_error"] == "ValueError"
    assert "invalid" not in json.dumps(finish)


def test_missing_storage_and_closed_stdout_do_not_prevent_the_command(tmp_path):
    code = """
import subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests.e2e_cuj.helpers.mdm_diagnostics import run_account_command
from tests.e2e_cuj.helpers.session import UserSession
root = Path(sys.argv[2])
session = UserSession(root, Path(sys.executable), root / "artifacts", "inert-bearer")
session.artifacts.rmdir()
sys.stdout.close()
try:
    run_account_command(session, "mkdir", "ug-cuj-dev", session.home,
                        [sys.executable, "-I", "-c", "import sys; sys.exit(9)"], timeout=10)
except subprocess.CalledProcessError as error:
    (root / "observed-exit").write_text(str(error.returncode))
"""
    subprocess.run(
        [sys.executable, "-I", "-c", code, str(Path(__file__).resolve().parents[1]), str(tmp_path)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    assert (tmp_path / "observed-exit").read_text() == "9"


def test_process_metadata_includes_matching_observer_without_its_arguments(tmp_path):
    code = """
import ctypes, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests.e2e_cuj.helpers.mdm_diagnostics import run_account_command
from tests.e2e_cuj.helpers.session import UserSession
root = Path(sys.argv[2])
session = UserSession(root, Path(sys.executable), root / "artifacts", "inert-bearer")
# Set this component child's native comm name, without replacing an account executable.
assert ctypes.CDLL(None).prctl(15, b"useradd", 0, 0, 0) == 0
run_account_command(session, "useradd", "ug-cuj-dev", session.home,
                    [sys.executable, "-I", "-c", "pass"], timeout=10)
print(os.getpid())
"""
    tested_sha, event_sha = "1" * 40, "2" * 40
    secret = "inert-private-child-argument"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            code,
            str(Path(__file__).resolve().parents[1]),
            str(tmp_path),
            secret,
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
        env={**os.environ, "UG_REF": tested_sha, "GITHUB_SHA": event_sha},
    )
    evidence = (tmp_path / "artifacts/account-useradd-finish.json").read_text()
    finish = json.loads(evidence)
    child = next(row for row in finish["processes"] if row["pid"] == int(result.stdout))
    assert child["command_name"] == "useradd"
    assert child["uid"] == os.getuid()
    assert finish["ci"]["UG_REF"] == tested_sha
    assert finish["ci"]["GITHUB_SHA"] == event_sha
    assert secret not in evidence
    assert code not in evidence


@pytest.mark.parametrize("user", ["ug-cuj-dev", "missing"])
def test_local_account_identity_selects_only_numeric_identity_and_home(user):
    text = (
        "unrelated:private-password-field:1000:1000:Private Name:/home/unrelated:/bin/sh\n"
        "malformed\n"
        "ug-cuj-dev:another-password-field:1001:1002:Private Name:/home/ug-cuj-dev:/bin/bash\n"
    )
    identity = _local_account_identity(user, text)
    assert identity == (
        {"uid": 1001, "gid": 1002, "home": "/home/ug-cuj-dev"} if user == "ug-cuj-dev" else None
    )
