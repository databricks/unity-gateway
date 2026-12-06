"""Tests for launch failure evidence and rerun reporting."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from tests.e2e_diagnostics import sanitize
from tests.owners import TestOwner


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_sanitize_known_secrets_and_unrecognized_secret_fields():
    text = 'token="unknown" Bearer-env-value key=unrelated '
    text += 'authorization: Bearer another-token a-secret-with-"quote'
    actual = sanitize(
        text,
        {"DATABRICKS_BEARER": "Bearer-env-value", "OTHER_CLIENT_SECRET": 'a-secret-with-"quote'},
    )
    assert "unknown" not in actual
    assert "Bearer-env-value" not in actual
    assert "another-token" not in actual
    assert 'a-secret-with-"quote' not in actual
    assert "key=unrelated" in actual


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_sanitize_escaped_and_explicit_secrets():
    secret = 'synthetic"credential\\path'
    import json

    actual = sanitize(f"{secret} {json.dumps(secret)[1:-1]} {secret!r}", {}, (secret,))
    assert secret not in actual
    assert json.dumps(secret)[1:-1] not in actual
    assert actual.count("<redacted>") == 3


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_sanitize_full_authorization_and_quoted_multiword_values():
    text = 'Authorization: Basic dXNlcjpwYXNz\n"authorization": "Bearer multi word cred"'
    text += ', password: "my pass phrase"'
    actual = sanitize(text, {})
    assert "dXNlcjpwYXNz" not in actual
    assert "multi word cred" not in actual
    assert "my pass phrase" not in actual
    assert actual.count("<redacted>") == 3


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_sanitize_strips_ansi_before_matching():
    credential = "super-secret-credential-value"
    ansi_text = f"error: {credential[:6]}\x1b[0m{credential[6:]} done"
    actual = sanitize(ansi_text, {"SOME_CLIENT_TOKEN": credential})
    assert credential not in actual
    assert "\x1b" not in actual
    assert actual.count("<redacted>") == 1


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_sanitize_authorization_does_not_redact_across_lines():
    text = "Authorization: Basic dXNlcjpwYXNz\nrc=1 ug_ci_case=0123456789abcdef012345 keep"
    actual = sanitize(text, {})
    assert "dXNlcjpwYXNz" not in actual
    assert "ug_ci_case=0123456789abcdef012345 keep" in actual


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_sanitize_ignores_short_and_numeric_env_values():
    text = "case rc=0 ttl=3600000ms retry-after 86400000"
    actual = sanitize(
        text,
        {"API_KEY_HELPER_TTL_MS": "3600000", "MAX_AGE_DAYS_TOKEN": "86400000", "FOO_TOKEN": "1"},
    )
    assert actual == text


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_rerun_reports_first_timeout_with_redacted_partial_streams(tmp_path):
    script = tmp_path / "test_launch.py"
    script.write_text(
        """import json
import os
import sys
from pathlib import Path
from tests.test_e2e import _launch_case_tag, _run_agent

def test_launch_pi_per_model(_launch_case_tag):
    assert json.loads(os.environ["AI_GATEWAY_REQUEST_TAGS"])["ug_ci_case"] == _launch_case_tag
    marker = Path(os.environ["MARKER"])
    first_tag_file = Path(os.environ["FIRST_TAG_FILE"])
    if not marker.exists():
        marker.touch()
        first_tag_file.write_text(_launch_case_tag)
        _run_agent([sys.executable, "-c", "import sys,time; print('partial out secret-value', flush=True); print('partial err secret-value', file=sys.stderr, flush=True); time.sleep(5)"], timeout=1)
    else:
        assert _launch_case_tag != first_tag_file.read_text()
""",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            os.devnull,
            "-p",
            "tests.e2e_diagnostics",
            str(script),
            "-v",
            "-rR",
            "--reruns",
            "1",
            "--only-rerun",
            "TimeoutExpired",
            "--rerun-show-tracebacks",
        ],
        cwd=root,
        env={
            **os.environ,
            "DATABRICKS_BEARER": "secret-value",
            "MARKER": str(tmp_path / "marker"),
            "FIRST_TAG_FILE": str(tmp_path / "first-tag"),
            "UG_E2E_DIAGNOSTICS": "1",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "RERUN" in output and "PASSED" in output
    assert "TimeoutExpired" in output
    assert re.search(r"ug_ci_case=[0-9a-f]{24}", output)
    assert "partial out <redacted>" in output and "partial err <redacted>" in output
    assert "secret-value" not in output


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_non_retryable_failure_stays_failed_with_redacted_message(tmp_path):
    script = tmp_path / "test_launch.py"
    script.write_text(
        """import os
import sys
from tests.test_e2e import _run_agent

def test_launch_pi_per_model():
    result = _run_agent([sys.executable, "-c", "print('boom secret-value', flush=True); raise SystemExit(3)"])
    assert result.returncode == 0, f"launch failed: {result.stdout}"
""",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            os.devnull,
            "-p",
            "tests.e2e_diagnostics",
            str(script),
            "-v",
            "--reruns",
            "1",
            "--only-rerun",
            "TimeoutExpired",
            "--rerun-show-tracebacks",
        ],
        cwd=root,
        env={**os.environ, "DATABRICKS_BEARER": "secret-value", "UG_E2E_DIAGNOSTICS": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "RERUN" not in output
    assert "1 failed" in output
    assert "secret-value" not in output, output


@pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
def test_non_e2e_failure_report_left_unredacted(tmp_path):
    script = tmp_path / "test_other.py"
    script.write_text(
        """def test_other():
    print("captured-out secret-value", flush=True)
    raise AssertionError("boom secret-value")
""",
        encoding="utf-8",
    )
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            os.devnull,
            "-p",
            "tests.e2e_diagnostics",
            str(script),
            "-v",
        ],
        cwd=root,
        env={**os.environ, "DATABRICKS_BEARER": "secret-value"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    # The plugin is loaded but scoped out: outside the e2e suite (and without
    # the opt-in) reports stay raw.
    assert "boom secret-value" in output
    assert "captured-out secret-value" in output
