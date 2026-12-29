"""Exercise the native Desktop hook's opt-in, privacy-safe handoff diagnostics."""

import json
import os
import subprocess
import sys
from pathlib import Path

from ucode.smart_routing import codex_admin
from ucode.smart_routing.session_env import SESSION_ENV_VAR


def test_macos_environment_records_hook_failure_in_artifacts(tmp_path):
    artifacts = tmp_path / "artifacts"
    env = {
        **os.environ,
        "CODEX_HOME": str(tmp_path / ".codex"),
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_JOB": "codex-routing-macos",
        "GITHUB_SHA": "a" * 40,
    }
    env.pop(SESSION_ENV_VAR, None)
    env.pop(codex_admin.LAUNCH_ENV, None)
    env.pop("UG_CODEX_DESKTOP_DIAGNOSTICS_PATH", None)
    # A separate process gives the harness real CI variables without changing pytest's environment.
    runner = """
import os, subprocess, sys
from pathlib import Path
from tests.integration.utils.macos_app import app_environment
result = subprocess.run(
    [sys.executable, '-I', '-m', 'ucode.agents.desktop.codex_routing'],
    input=sys.stdin.read(), text=True, capture_output=True,
    env=app_environment(dict(os.environ), Path(sys.argv[1])), timeout=30, check=True,
)
sys.stdout.write(result.stdout)
sys.stderr.write(result.stderr)
"""
    result = subprocess.run(
        [sys.executable, "-c", runner, str(artifacts)],
        cwd=Path(__file__).resolve().parents[1],
        input='{"private prompt must not appear"',
        text=True,
        capture_output=True,
        env=env,
        timeout=60,
        check=True,
    )
    text = (artifacts / "codex-desktop-routing-handoff.jsonl").read_text(encoding="utf-8")
    record = json.loads(text)
    assert result.stdout == ""
    assert record["stage"] == "reading_payload"
    assert record["exception_type"] == "JSONDecodeError"
    assert record["github_run_id"] == "12345"
    assert record["github_run_attempt"] == "2"
    assert record["github_job"] == "codex-routing-macos"
    assert record["github_sha"] == "a" * 40
    assert "private prompt" not in text


def test_desktop_hook_records_a_bounded_handoff_without_copying_the_payload(tmp_path):
    assert sys.executable
    artifact = tmp_path / "artifacts" / "handoff.jsonl"
    env: dict[str, str] = {
        **os.environ,
        "CODEX_HOME": str(tmp_path / ".codex"),
        "UG_CODEX_DESKTOP_DIAGNOSTICS_PATH": str(artifact),
        "GITHUB_RUN_ID": "12345",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_JOB": "codex-routing-windows",
        "GITHUB_SHA": "a" * 40,
    }
    env.pop(SESSION_ENV_VAR, None)
    env.pop(codex_admin.LAUNCH_ENV, None)
    payload = {
        "session_id": "01a2aceb-938a-7220-ae3e-08b5189d4b3f",
        "tool_use_id": "call_Example123",
        "hook_event_name": "PreToolUse",
        "tool_name": "not_a_spawn",
        "tool_input": {"message": "private prompt must not appear"},
    }
    result = subprocess.run(
        [sys.executable, "-I", "-m", "ucode.agents.desktop.codex_routing"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=True,
    )
    assert result.stdout == ""
    text = artifact.read_text(encoding="utf-8")
    record = json.loads(text)
    assert "private prompt" not in text
    assert record["session_id"] == payload["session_id"]
    assert record["tool_use_id"] == payload["tool_use_id"]
    assert record["stage"] == "not_desktop_spawn"
    assert "exception_type" not in record
    assert record["stdout_flushed"] is False
    assert record["github_run_id"] == "12345"
    assert record["github_run_attempt"] == "2"
    assert record["github_job"] == "codex-routing-windows"
    assert record["github_sha"] == "a" * 40
    assert record["started_at"] <= record["finished_at"]

    # Invalid JSON exercises the hook's failure path without relying on internal payload handling.
    invalid_input = '{"private prompt must not appear"'
    failed = subprocess.run(
        [sys.executable, "-I", "-m", "ucode.agents.desktop.codex_routing"],
        input=invalid_input,
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=True,
    )
    failed_text = artifact.read_text(encoding="utf-8").splitlines()[-1]
    failed_record = json.loads(failed_text)
    assert "private prompt" not in failed_text
    assert failed_record["stage"] == "reading_payload"
    assert failed_record["exception_type"] == "JSONDecodeError"
    assert failed_record["session_id"] is None and failed_record["tool_use_id"] is None

    env["UG_CODEX_DESKTOP_DIAGNOSTICS_PATH"] = str(tmp_path)
    without_artifact = subprocess.run(
        [sys.executable, "-I", "-m", "ucode.agents.desktop.codex_routing"],
        input=invalid_input,
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=True,
    )
    assert without_artifact.stdout == failed.stdout == ""
    assert without_artifact.stderr == failed.stderr == ""

    env["UG_CODEX_DESKTOP_DIAGNOSTICS_PATH"] = str(artifact)
    artifact.write_text("x" * 65536, encoding="utf-8")
    subprocess.run(
        [sys.executable, "-I", "-m", "ucode.agents.desktop.codex_routing"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=True,
    )
    assert artifact.stat().st_size == 65536
