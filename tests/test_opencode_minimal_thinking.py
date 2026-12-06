"""Offline coverage for the OpenCode launch thinking cap in test_e2e."""

import json

import pytest

from tests.owners import TestOwner
from tests.test_e2e import _configure_opencode_minimal_thinking


def _write(path, providers):
    path.write_text(json.dumps({"provider": providers}), encoding="utf-8")


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_gemini_entries_get_low_or_minimal_and_unrelated_values_survive(tmp_path):
    path = tmp_path / "opencode.json"
    _write(
        path,
        {
            "databricks-google": {
                "models": {
                    "system.ai.gemini-4-argon": {},
                    "system.ai.gemini-3-5-flash": {"limit": {"context": 1}},
                    "system.ai.gemini-3-6-flash-image": {},
                }
            }
        },
    )

    _configure_opencode_minimal_thinking(path)

    models = json.loads(path.read_text())["provider"]["databricks-google"]["models"]
    assert models["system.ai.gemini-4-argon"]["options"]["thinkingConfig"] == {
        "thinkingLevel": "low"
    }
    assert models["system.ai.gemini-3-5-flash"]["options"]["thinkingConfig"] == {
        "thinkingLevel": "minimal"
    }
    assert "options" not in models["system.ai.gemini-3-6-flash-image"]
    assert models["system.ai.gemini-3-5-flash"]["limit"] == {"context": 1}


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_anthropic_and_oss_providers_are_untouched(tmp_path):
    path = tmp_path / "opencode.json"
    _write(
        path,
        {
            "databricks-anthropic": {
                "models": {"claude-sonnet": {"options": {"toolStreaming": False}}}
            },
            "databricks-oss": {"models": {"system.ai.gpt-5-4": {}}},
        },
    )

    _configure_opencode_minimal_thinking(path)

    providers = json.loads(path.read_text())["provider"]
    options = providers["databricks-anthropic"]["models"]["claude-sonnet"]["options"]
    assert "thinking" not in options and options["toolStreaming"] is False
    assert "options" not in providers["databricks-oss"]["models"]["system.ai.gpt-5-4"]
