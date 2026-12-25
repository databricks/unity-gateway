"""Exercise the native Desktop hook's opt-in, privacy-safe handoff diagnostics."""

import json
import os
import subprocess
import sys

from ucode.smart_routing import codex_admin
from ucode.smart_routing.session_env import SESSION_ENV_VAR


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
    # An absent transcript path makes the real hook fail before selecting a model.
    payload = {
        "session_id": "01a2aceb-938a-7220-ae3e-08b5189d4b3f",
        "tool_use_id": "call_Example123",
        "hook_event_name": "PreToolUse",
        "tool_name": "spawn_agent",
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
    assert record["stage"] == "checking_spawn"
    assert record["exception_type"] == "KeyError"
    assert record["stdout_flushed"] is False
    assert record["github_run_id"] == "12345"
    assert record["github_run_attempt"] == "2"
    assert record["github_job"] == "codex-routing-windows"
    assert record["github_sha"] == "a" * 40
    assert record["started_at"] <= record["finished_at"]

    nonspawn = {**payload, "tool_name": "not_a_spawn"}
    subprocess.run(
        [sys.executable, "-I", "-m", "ucode.agents.desktop.codex_routing"],
        input=json.dumps(nonspawn),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=True,
    )
    normal_record = json.loads(artifact.read_text(encoding="utf-8").splitlines()[-1])
    assert normal_record["stage"] == "not_desktop_spawn"
    assert "exception_type" not in normal_record

    env["UG_CODEX_DESKTOP_DIAGNOSTICS_PATH"] = str(tmp_path)
    without_artifact = subprocess.run(
        [sys.executable, "-I", "-m", "ucode.agents.desktop.codex_routing"],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=True,
    )
    assert without_artifact.stdout == result.stdout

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
