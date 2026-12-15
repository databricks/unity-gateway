"""Contract for the native mod's orchestrator-root recorder command."""

import json
import os
import subprocess
import sys

from ucode.smart_routing import orchestrator


def test_native_root_recorder_command_records_session_model(tmp_path, monkeypatch):
    controls = tmp_path / "session.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "1"}), encoding="utf-8")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    monkeypatch.delenv(orchestrator.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, raising=False)
    payload = {"session_id": "native-root-contract"}
    model = "system.ai.claude-sonnet-5"

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ucode.smart_routing.orchestrator",
            "--agent",
            "claude",
            "--record-root-model",
            model,
        ],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=os.environ.copy(),
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert orchestrator._session_root_model(payload, orchestrator.AGENT_CLAUDE) == model
