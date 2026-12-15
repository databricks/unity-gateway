"""Exercise OpenCode diagnostic collection with real child processes."""

import json
import os
import subprocess
import sys

import pytest

from tests.opencode_diagnostics import _native_events, opencode_succeeded, run_opencode


def _environment(directory):
    return {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_TEMP": str(directory),
        "GITHUB_RUN_ID": "1234",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "example/project",
        "GITHUB_SHA": "a" * 40,
        "UG_CI_OPENCODE_VERSION": "1.19.6",
        "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "b" * 24}),
        "DATABRICKS_BEARER": "private-credential",
    }


def test_native_event_parser_bounds_fields_and_event_count():
    valid = "timestamp=2026-12-11T05:20:01.683Z level=INFO run=f058fc3f message=loop"
    oversized = f"timestamp={'1' * 1000} level=INFO run=f058fc3f message=loop"
    events = _native_events("\n".join([oversized, valid] + [valid] * 100))
    assert len(events) == 50
    assert all(event["at"] == "2026-12-11T05:20:01.683Z" for event in events)


def test_timeout_artifact_records_allowlisted_lifecycle_without_output(tmp_path):
    env = _environment(tmp_path)
    command = [
        sys.executable,
        "-c",
        "import sys,time; "
        "print('timestamp=2026-12-11T05:20:01.459Z level=INFO run=f058fc3f "
        "message=created id=ses_abc123 title=private-prompt',file=sys.stderr,flush=True); "
        "print('timestamp=2026-12-11T05:20:01.683Z level=INFO run=f058fc3f "
        "message=loop session.id=ses_abc123 step=0',file=sys.stderr,flush=True); "
        "print('private-credential private-response',flush=True); time.sleep(10)",
    ]
    with pytest.raises(subprocess.TimeoutExpired):
        run_opencode(command, env, 3, "gemini", "system.ai.gemini-4-argon")

    artifact = (tmp_path / "opencode-launch-diagnostics.jsonl").read_text()
    row = json.loads(artifact)
    assert row["outcome"] == "timeout"
    assert row["case_id"] == "b" * 24
    assert row["opencode_version"] == "1.19.6"
    assert row["run_url"] == "https://github.com/example/project/actions/runs/1234"
    assert row["run_attempt"] == "2"
    assert {"dispatch", "first_response", "request_id", "trace_id"} <= set(row["unavailable"])
    assert [event["event"] for event in row["native_events"]] == ["created", "loop"]
    assert all(event["session_id"] == "ses_abc123" for event in row["native_events"])
    assert all(
        secret not in artifact
        for secret in ("private-credential", "private-response", "private-prompt")
    )


def test_log_only_and_nonzero_exits_fail_while_response_succeeds(tmp_path):
    env = _environment(tmp_path)
    logs_only = run_opencode(
        [sys.executable, "-c", "import sys; print('native log', file=sys.stderr)"],
        env,
        5,
        "gemini",
        "system.ai.gemini-4-argon",
    )
    assert not opencode_succeeded(logs_only)
    nonzero = run_opencode(
        [sys.executable, "-c", "print('reply'); raise SystemExit(3)"],
        env,
        5,
        "gemini",
        "system.ai.gemini-4-argon",
    )
    assert not opencode_succeeded(nonzero)
    success = run_opencode(
        [sys.executable, "-c", "print('reply')"],
        env,
        5,
        "gemini",
        "system.ai.gemini-4-argon",
    )
    assert opencode_succeeded(success)
    rows = (tmp_path / "opencode-launch-diagnostics.jsonl").read_text().splitlines()
    assert [json.loads(row)["outcome"] for row in rows] == ["failed", "failed"]


def test_local_failure_prints_safe_diagnostics_without_artifact(tmp_path, capsys):
    env = {**_environment(tmp_path), "GITHUB_ACTIONS": "false"}
    result = run_opencode(
        [
            sys.executable,
            "-c",
            "import sys; print('timestamp=2026-12-11T05:20:01.687Z level=ERROR "
            'run=f058fc3f message=failed error=\\"ProviderModelNotFoundError: '
            "private-credential\\\"', file=sys.stderr); raise SystemExit(1)",
        ],
        env,
        5,
        "gemini",
        "system.ai.gemini-4-argon",
    )
    assert not opencode_succeeded(result)
    output = capsys.readouterr().err
    assert "ProviderModelNotFoundError" in output
    assert "private-credential" not in output
    assert not (tmp_path / "opencode-launch-diagnostics.jsonl").exists()


def test_artifact_write_error_does_not_replace_timeout(tmp_path):
    unavailable = tmp_path / "not-a-directory"
    unavailable.write_text("unavailable")
    with pytest.raises(subprocess.TimeoutExpired):
        run_opencode(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            _environment(unavailable),
            0.2,
            "gemini",
            "system.ai.gemini-4-argon",
        )
