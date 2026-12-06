"""Coverage for thinking settings in Gemini launch tests."""

import json
import subprocess
from pathlib import Path

import pytest

from tests import test_e2e
from tests.owners import TestOwner
from tests.test_e2e import _configure_gemini_minimal_thinking
from ucode.agents import gemini


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_launch_thinking_defaults_to_low_with_older_model_overrides(tmp_path):
    path = tmp_path / "settings.json"
    settings = {
        "security": {"auth": {"selectedType": "gemini-api-key"}},
        "modelConfigs": {"customOverrides": [{"match": {"model": "other"}, "modelConfig": {}}]},
    }
    path.write_text(json.dumps(settings), encoding="utf-8")

    _configure_gemini_minimal_thinking(path)

    actual = json.loads(path.read_text(encoding="utf-8"))
    assert actual["security"] == settings["security"]
    assert actual["modelConfigs"]["customOverrides"] == [
        *settings["modelConfigs"]["customOverrides"],
        {
            "match": {"overrideScope": "core"},
            "modelConfig": {"generateContentConfig": {"thinkingConfig": {"thinkingLevel": "LOW"}}},
        },
        {
            "match": {"model": "system.ai.gemini-3-5-flash"},
            "modelConfig": {
                "generateContentConfig": {"thinkingConfig": {"thinkingLevel": "MINIMAL"}}
            },
        },
        {
            "match": {"model": "system.ai.gemini-3-1-flash-lite"},
            "modelConfig": {
                "generateContentConfig": {"thinkingConfig": {"thinkingLevel": "MINIMAL"}}
            },
        },
    ]


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_unknown_model_launch_uses_low_default(tmp_path, monkeypatch):
    model = "custom.schema.future-gemini"
    workspace = "https://example.invalid"
    calls = []
    monkeypatch.setattr(test_e2e, "_require_binary", lambda binary: None)
    monkeypatch.setattr(gemini, "too_new_version", lambda: None)
    # Persistence is outside this test and must not touch the developer's state.
    monkeypatch.setattr(gemini, "save_state", lambda state: None)

    # Unit workers need not have the native CLI; its interpretation is checked separately.
    def run(cmd, *, env, timeout):
        settings_path = Path(env["GEMINI_CLI_HOME"]) / ".gemini" / "settings.json"
        overrides = json.loads(settings_path.read_text(encoding="utf-8"))["modelConfigs"][
            "customOverrides"
        ]
        default = next(rule for rule in overrides if rule["match"] == {"overrideScope": "core"})
        assert (
            default["modelConfig"]["generateContentConfig"]["thinkingConfig"]["thinkingLevel"]
            == "LOW"
        )
        assert not any(rule["match"].get("model") == model for rule in overrides)
        assert env["GEMINI_MODEL"] == model
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(test_e2e, "_run_agent", run)
    test_e2e.TestGeminiLaunch().test_launch_gemini_per_model(
        model_case=model,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        e2e_state={"workspace": workspace},
        e2e_workspace=workspace,
        e2e_token="synthetic-token",
        _launch_case_tag="1234567890abcdef12345678",
    )
    assert len(calls) == 1


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_launch_thinking_creates_model_config_when_absent(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"security":{"auth":{"selectedType":"gemini-api-key"}}}', encoding="utf-8")

    _configure_gemini_minimal_thinking(path)

    actual = json.loads(path.read_text(encoding="utf-8"))
    assert actual["security"]["auth"]["selectedType"] == "gemini-api-key"
    assert len(actual["modelConfigs"]["customOverrides"]) == 3
