"""Component coverage for supported versioned smart-routing configuration."""

from __future__ import annotations

import json
import os

import pytest

from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
    ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR,
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    ROUTER_POLICIES_VERSION_ENV_VAR,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTING_CONFIG_KEYS,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.smart_routing import config, orchestrator, session_env, v2

_EXPECTED_PRESETS = {
    config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ONLY_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ONLY_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ORCH_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
    },
    config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
    },
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
    },
}
# Claude's Auto mapping uses the V0 routing flags and hides model details.
_EXPECTED_PRESETS[config.SUBAGENT_AUTO_V0_CLAUDE_ONLY] = {
    ENABLE_SMART_ROUTING_ENV_VAR: "0",
    ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "1",
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
}
_EXPECTED_PRESETS[config.SUBAGENT_AUTO_V0] = _EXPECTED_PRESETS[config.SUBAGENT_AUTO_V0_CLAUDE_ONLY]
_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY] = _EXPECTED_PRESETS[
    config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0
]
# subagent_orch_v2 is an alias of subagent_orch_v1 for both agents: the Codex
# orchestration runtime relay it selected was removed. The precedence grid above asserts
# the v1 flag set for every agent under the v2 selector.
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V2] = _EXPECTED_PRESETS[config.SUBAGENT_ORCH_V1]
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_CLAUDE_ONLY] = _EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0]


_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY] = _EXPECTED_PRESETS[
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL
]
_EXPECTED_PRESETS[config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_AUTO_V0_CLAUDE_ONLY],
}
_EXPECTED_PRESETS[config.SUBAGENT_AUTO_SAVINGS_V0] = _EXPECTED_PRESETS[
    config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY
]
# The policy layer is internal: every preset resolves it explicitly (empty unless
# the preset opts in), so a value exported in a user's shell is never inherited.
for _preset in _EXPECTED_PRESETS.values():
    _preset.setdefault(ROUTER_POLICIES_VERSION_ENV_VAR, "")
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}
_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1] = {
    **_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}
# The routed-effort and per-prompt-route flags are off for existing versions
# (their behavior is unchanged) and on only for their revisions, matching the
# version registry.
for _preset in _EXPECTED_PRESETS.values():
    _preset.setdefault(ENABLE_SMART_ROUTING_EFFORT_ENV_VAR, "0")
    _preset.setdefault(ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR, "0")
    _preset.setdefault(ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR, "0")
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0],
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0] = {
    **_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V3] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ONLY_V2] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ONLY_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2],
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2],
}
_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1] = {
    **_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}

_EXPECTED_CODEX_ROUTING_OFF = {
    **dict.fromkeys(SMART_ROUTING_CONFIG_KEYS, "0"),
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    ROUTER_POLICIES_VERSION_ENV_VAR: "",
}
_EXPECTED_CODEX_PRESETS = {
    **_EXPECTED_PRESETS,
    config.SUBAGENT_ORCH_V0_CLAUDE_ONLY: _EXPECTED_CODEX_ROUTING_OFF,
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY: _EXPECTED_CODEX_ROUTING_OFF,
    config.SUBAGENT_AUTO_V0_CLAUDE_ONLY: _EXPECTED_CODEX_ROUTING_OFF,
    config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY: _EXPECTED_CODEX_ROUTING_OFF,
    config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY: _EXPECTED_CODEX_ROUTING_OFF,
}

# Versions whose mapping hides subagent model details in the main TUI, per agent.
_HIDDEN_MODEL_DETAIL_AGENTS = {
    config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0: {
        AGENT_CLAUDE,
        AGENT_CODEX,
    },
    config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1: {
        AGENT_CLAUDE,
        AGENT_CODEX,
    },
    config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY: {AGENT_CLAUDE},
    config.SUBAGENT_AUTO_V0_CLAUDE_ONLY: {AGENT_CLAUDE},
    config.SUBAGENT_AUTO_V0: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_AUTO_SAVINGS_V0: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY: {AGENT_CLAUDE},
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1: {AGENT_CLAUDE, AGENT_CODEX},
}


@pytest.mark.parametrize(
    "selector",
    [
        None,
        "",
        "   ",
        "unsupported_version",
        " unsupported_version ",
        "subagent_orch_v0_router_policies_v3_compact_root_v99",
    ],
)
def test_absent_or_unknown_selector_is_a_no_op(selector):
    applied = {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
        "INHERITED_SETTING": "preserved",
    }
    expected = applied.copy()
    if selector is not None:
        applied[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = selector
    original = applied.copy()

    assert config.resolve_environment(applied, agent=AGENT_CLAUDE) == expected
    assert applied == original
    assert config.apply_config(applied, agent=AGENT_CLAUDE) == {}
    assert applied == original


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    "legacy_values",
    [
        (None, None, None, None, None),
        ("0", "0", "0", "0", "0"),
        ("1", "1", "1", "1", "1"),
        ("1", "0", "1", "1", "0"),
        ("0", "1", "0", "0", "1"),
    ],
    ids=["unset", "disabled", "enabled", "mixed", "mixed-inverse"],
)
@pytest.mark.parametrize(
    "SMART_ROUTER_CONFIG_VERSION",
    [
        None,
        config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0,
        config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0,
        config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0,
        config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY,
        config.SUBAGENT_ONLY_V0,
        config.SUBAGENT_ONLY_V1,
        config.SUBAGENT_ORCH_V0,
        config.SUBAGENT_ORCH_V1,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
        config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
        config.SUBAGENT_ORCH_V2,
        config.SUBAGENT_ORCH_V0_CLAUDE_ONLY,
        config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
        config.SUBAGENT_AUTO_V0,
        config.SUBAGENT_AUTO_SAVINGS_V0,
        config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0,
        config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1,
        config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1,
    ],
)
def test_smart_routing_config_precedence(agent, legacy_values, SMART_ROUTER_CONFIG_VERSION):
    source = {
        environment_key: value
        for environment_key, value in zip(
            (
                ENABLE_SMART_ROUTING_ENV_VAR,
                ENABLE_SUBAGENT_ROUTING_ENV_VAR,
                ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
                ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
                ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR,
            ),
            legacy_values,
            strict=True,
        )
        if value is not None
    }
    source["UNRELATED_SETTING"] = "preserved"
    if SMART_ROUTER_CONFIG_VERSION is not None:
        source[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = SMART_ROUTER_CONFIG_VERSION
    original = source.copy()

    expected = original.copy()
    expected.pop(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, None)
    if SMART_ROUTER_CONFIG_VERSION is not None:
        presets = _EXPECTED_CODEX_PRESETS if agent == AGENT_CODEX else _EXPECTED_PRESETS
        expected.update(presets[SMART_ROUTER_CONFIG_VERSION])

    resolved = config.resolve_environment(source, agent=agent)

    assert resolved == expected
    assert source == original

    applied = source.copy()
    previous = config.apply_config(applied, agent=agent)

    if agent == AGENT_CLAUDE and SMART_ROUTER_CONFIG_VERSION == config.DEFAULT_ENABLED_VERSION:
        expected = {
            **expected,
            "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES": "1",
            "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL": "null",
        }
    expected.pop(ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR, None)
    assert applied == expected
    v2.restore_smart_routing_env(previous, applied)
    assert applied == original


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("inherited_effort", [None, "0", "1"])
@pytest.mark.parametrize(
    ("base_version", "effort_version"),
    [
        (
            "subagent_orch_v0_router_policies_v1",
            "subagent_orch_v0_router_policies_v1_routed_effort_v0",
        ),
        (
            "first_prompt_and_subagent_orch_v0",
            "first_prompt_and_subagent_orch_v0_routed_effort_v0",
        ),
    ],
)
def test_routed_effort_revision_changes_only_effort_and_restores_environment(
    agent, inherited_effort, base_version, effort_version
):
    inherited = {"UNRELATED_SETTING": "preserved"}
    if inherited_effort is not None:
        inherited[ENABLE_SMART_ROUTING_EFFORT_ENV_VAR] = inherited_effort
    base_source = {**inherited, SMART_ROUTER_CONFIG_VERSION_ENV_VAR: base_version}
    revision_source = {**inherited, SMART_ROUTER_CONFIG_VERSION_ENV_VAR: effort_version}

    base = config.resolve_environment(base_source, agent=agent)
    revision = config.resolve_environment(revision_source, agent=agent)

    assert base[ENABLE_SMART_ROUTING_EFFORT_ENV_VAR] == "0"
    assert revision == {**base, ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1"}
    assert config.known_version(revision_source)
    applied = revision_source.copy()
    previous = config.apply_enabled_version(applied, agent=agent)
    assert applied == {k: v for k, v in revision.items() if k != _NATIVE_TOOLS}
    v2.restore_smart_routing_env(previous, applied)
    assert applied == revision_source


@pytest.mark.parametrize(
    ("version", "expected_routing"),
    [
        (config.SUBAGENT_ONLY_V1, (True, False, False)),
        (config.SUBAGENT_ORCH_V1, (True, False, True)),
        (config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0, (True, True, False)),
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, (True, True, True)),
    ],
)
def test_legacy_preset_equivalence(version, expected_routing):
    legacy_env = _EXPECTED_PRESETS[version].copy()
    legacy_env["SMART_ROUTER_NAME"] = "m2-r315-quality-20260929"
    preset_env = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version,
        "SMART_ROUTER_NAME": legacy_env["SMART_ROUTER_NAME"],
    }
    resolved = config.resolve_environment(preset_env, agent=AGENT_CLAUDE)
    applied = preset_env.copy()
    config.apply_config(applied, agent=AGENT_CLAUDE)
    assert applied == {k: v for k, v in resolved.items() if k != _NATIVE_TOOLS}
    for environment in (legacy_env, preset_env, resolved, applied):
        assert environment["SMART_ROUTER_NAME"] == legacy_env["SMART_ROUTER_NAME"]
        assert (
            v2.smart_routing_enabled(environment, default=False, agent=AGENT_CLAUDE),
            v2.first_prompt_routing_enabled(environment, agent=AGENT_CLAUDE),
            orchestrator.feature_enabled(environment, agent=AGENT_CLAUDE),
        ) == expected_routing


@pytest.mark.parametrize(
    "failure",
    [
        "missing_agent",
        "unknown_agent",
        "missing_flag",
        "missing_display_flag",
        "unknown_flag",
        "invalid_value",
    ],
)
def test_agent_presets_require_complete_valid_configuration(failure):
    agents = {
        agent: flags.copy() for agent, flags in config._VERSIONS[config.SUBAGENT_ORCH_V0].items()
    }
    if failure == "missing_agent":
        agents.pop(AGENT_CODEX)
    elif failure == "unknown_agent":
        agents["other"] = agents[AGENT_CODEX].copy()
    elif failure == "missing_flag":
        agents[AGENT_CODEX].pop(ENABLE_SMART_ROUTING_ENV_VAR)
    elif failure == "missing_display_flag":
        agents[AGENT_CODEX].pop(ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR)
    elif failure == "unknown_flag":
        agents[AGENT_CODEX]["UNKNOWN_FLAG"] = "0"
    else:
        agents[AGENT_CODEX][ENABLE_SMART_ROUTING_ENV_VAR] = "yes"
    with pytest.raises(ValueError, match="Invalid smart-routing version"):
        config._validate_versions({"invalid_v0": agents})


_NATIVE_TOOLS = ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("version", sorted(config._VERSIONS))
def test_preset_clears_inherited_native_tools_from_launched_environment(agent, version):
    source = {_NATIVE_TOOLS: "1", SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version}
    launch = source.copy()
    config.apply_config(launch, agent=agent)
    assert _NATIVE_TOOLS not in launch
    assert config.resolve_environment(source, agent=agent)[_NATIVE_TOOLS] == "0"


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_codex_native_tools_flag_is_exported_when_a_preset_turns_it_on(monkeypatch, agent):
    base = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2
    on = {name: {**flags, _NATIVE_TOOLS: "1"} for name, flags in config._VERSIONS[base].items()}
    monkeypatch.setitem(config._VERSIONS, "native_tools_v0", on)
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: "native_tools_v0"}
    assert config.resolve_environment(source, agent=agent)[_NATIVE_TOOLS] == "1"
    launch = source.copy()
    config.apply_enabled_version(launch, agent=agent)
    assert launch[_NATIVE_TOOLS] == "1"


@pytest.mark.parametrize("value", ["router policies v1", "1", "0"])
def test_router_policies_version_rejects_a_non_token_value(value):
    # "0"/"1" are the flag-style clears' values, never a policy name.
    agents = {
        agent: dict(flags) for agent, flags in config._VERSIONS[config.SUBAGENT_ORCH_V0].items()
    }
    for agent in agents.values():
        agent[ROUTER_POLICIES_VERSION_ENV_VAR] = value
    with pytest.raises(ValueError, match="version token"):
        config._validate_versions({"invalid_v0": agents})


def test_codex_uses_expected_presets():
    for version, expected in _EXPECTED_CODEX_PRESETS.items():
        source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version}
        assert config.resolve_environment(source, agent=AGENT_CODEX) == expected


@pytest.mark.parametrize(
    "version",
    [
        config.SUBAGENT_ORCH_V0_CLAUDE_ONLY,
        config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY,
        config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
        config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
        config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY,
    ],
)
def test_claude_only_versions_turn_codex_routing_off(version):
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version}

    assert config.resolve_environment(source, agent=AGENT_CODEX) == {
        **dict.fromkeys(SMART_ROUTING_CONFIG_KEYS, "0"),
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    }


@pytest.mark.parametrize(
    ("version", "agent"),
    [
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, AGENT_CLAUDE),
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, AGENT_CODEX),
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY, AGENT_CLAUDE),
    ],
)
def test_first_prompt_orch_routes_the_first_prompt_with_orchestration(version, agent):
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version}

    assert (
        config.resolve_environment(source, agent=agent)
        == _EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0]
    )
    assert v2.first_prompt_routing_enabled(source, agent=agent)
    assert orchestrator.feature_enabled(source, agent=agent)
    assert not config.auto_mode_enabled(source)


def test_blind_orch_claude_only_claude_matches_blind_preset():
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY
    }
    assert (
        config.resolve_environment(source, agent=AGENT_CLAUDE)
        == _EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL]
    )


@pytest.mark.parametrize("hidden", ["0", "1", None])
def test_subagent_model_visible_only_when_not_zero(hidden):
    env = {} if hidden is None else {ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: hidden}
    assert config.subagent_model_visible(env) is (hidden != "0")


@pytest.mark.parametrize(
    ("selector", "expected"),
    [
        (None, False),
        ("", False),
        ("   ", False),
        ("unsupported_version", False),
        (f" {config.SUBAGENT_ONLY_V0} ", True),
        *((version, True) for version in sorted(config._VERSIONS)),
    ],
)
def test_known_version(selector, expected):
    env = {} if selector is None else {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: selector}
    assert config.known_version(env) is expected


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("selector", [None, "", "   ", "unsupported_version"])
def test_enabled_version_selects_shared_preset_over_legacy_flags(agent, selector):
    inherited = {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        "INHERITED_SETTING": "preserved",
    }
    if selector is not None:
        inherited[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = selector
    applied = inherited.copy()

    previous = config.apply_enabled_version(applied, agent=agent)

    expected = _EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3].copy()
    expected.pop(_NATIVE_TOOLS)
    if agent == AGENT_CLAUDE:
        expected.update(
            {
                "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES": "1",
                "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL": "null",
            }
        )
    assert applied == {
        **expected,
        "INHERITED_SETTING": "preserved",
    }
    v2.restore_smart_routing_env(previous, applied)
    assert applied == inherited


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("version", sorted(config._VERSIONS))
def test_enabled_version_keeps_a_known_version(agent, version):
    inherited = {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version,
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "1",
    }
    applied = inherited.copy()

    previous = config.apply_enabled_version(applied, agent=agent)

    expected = config.resolve_environment(inherited, agent=agent)
    expected.pop(_NATIVE_TOOLS)
    if agent == AGENT_CLAUDE and version == config.DEFAULT_ENABLED_VERSION:
        expected.update(
            {
                "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES": "1",
                "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL": "null",
            }
        )
    assert applied == expected
    assert applied[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] == (
        "1"
        if (version, agent)
        in {
            (config.SUBAGENT_AUTO_V0_CLAUDE_ONLY, AGENT_CLAUDE),
            (config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY, AGENT_CLAUDE),
            (config.SUBAGENT_AUTO_V0, AGENT_CLAUDE),
            (config.SUBAGENT_AUTO_V0, AGENT_CODEX),
            (config.SUBAGENT_AUTO_SAVINGS_V0, AGENT_CLAUDE),
            (config.SUBAGENT_AUTO_SAVINGS_V0, AGENT_CODEX),
        }
        else "0"
    )
    v2.restore_smart_routing_env(previous, applied)
    assert applied == inherited


@pytest.mark.parametrize(
    ("selector", "routes"),
    [
        (None, {AGENT_CLAUDE: True, AGENT_CODEX: True}),
        ("unsupported_version", {AGENT_CLAUDE: True, AGENT_CODEX: True}),
        (config.SUBAGENT_ORCH_V0_CLAUDE_ONLY, {AGENT_CLAUDE: True, AGENT_CODEX: False}),
        (
            config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY,
            {AGENT_CLAUDE: True, AGENT_CODEX: False},
        ),
        (config.SUBAGENT_AUTO_V0_CLAUDE_ONLY, {AGENT_CLAUDE: True, AGENT_CODEX: False}),
        (config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY, {AGENT_CLAUDE: True, AGENT_CODEX: False}),
        (config.SUBAGENT_AUTO_V0, {AGENT_CLAUDE: True, AGENT_CODEX: True}),
        (
            config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY,
            {AGENT_CLAUDE: True, AGENT_CODEX: False},
        ),
        *(
            (version, {AGENT_CLAUDE: True, AGENT_CODEX: True})
            for version in sorted(
                set(config._VERSIONS)
                - {
                    config.SUBAGENT_ORCH_V0_CLAUDE_ONLY,
                    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY,
                    config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
                    config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
                    config.SUBAGENT_AUTO_V0,
                    config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY,
                }
            )
        ),
    ],
)
def test_enabled_version_routes(selector, routes):
    env = {ENABLE_SMART_ROUTING_ENV_VAR: "1", ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1"}
    if selector is not None:
        env[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = selector
    before = env.copy()

    for agent, expected in routes.items():
        assert config.enabled_version_routes(env, agent=agent) is expected
        applied = env.copy()
        config.apply_enabled_version(applied, agent=agent)
        assert v2.smart_routing_enabled(applied, default=False, agent=agent) is expected
    assert env == before


@pytest.mark.parametrize("agent, enabled", [(AGENT_CLAUDE, "1"), (AGENT_CODEX, "0")])
def test_agent_config_selection_and_session_precedence(monkeypatch, agent, enabled, tmp_path):
    monkeypatch.setitem(
        config._VERSIONS[config.SUBAGENT_ORCH_V0],
        AGENT_CODEX,
        {
            "ENABLE_SMART_ROUTING_V2": "0",
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
            "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0",
            "ENABLE_SMART_ROUTER_AUTO_MODE": "0",
            ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
            ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
            ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
            ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
            ROUTER_POLICIES_VERSION_ENV_VAR: "",
        },
    )
    source = {"SMART_ROUTER_CONFIG_VERSION": "subagent_orch_v0"}
    expected = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": enabled,
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": enabled,
        "ENABLE_SMART_ROUTER_AUTO_MODE": "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    }
    assert config.resolve_environment(source, agent=agent) == expected
    assert v2.smart_routing_enabled(source, default=True, agent=agent) == (enabled == "1")
    assert orchestrator.feature_enabled(source, agent=agent) == (enabled == "1")

    control = tmp_path / "session.json"
    control.write_text('{"ENABLE_SMART_ROUTER_ORCHESTRATOR":"0"}')
    source[session_env.SESSION_ENV_VAR] = str(control)
    assert session_env.effective_environment(source, agent=agent) == {
        **expected,
        session_env.SESSION_ENV_VAR: str(control),
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "0",
    }


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_routing_override_restores_preset_and_session_controls_take_precedence(agent, tmp_path):
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
    }
    original = source.copy()
    previous = v2.override_smart_routing(False, source, agent=agent)
    assert _NATIVE_TOOLS not in source
    assert all(source[key] == "0" for key in SMART_ROUTING_ENV_KEYS if key != _NATIVE_TOOLS)
    v2.restore_smart_routing_env(previous, source)
    assert source == original

    controls = tmp_path / "session.json"
    controls.write_text('{"ENABLE_SMART_ROUTING_SUBAGENT_ONLY":"0"}')
    source[session_env.SESSION_ENV_VAR] = str(controls)
    effective = session_env.effective_environment(source, agent=agent)
    assert effective[ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "0"


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_unreadable_controls_fallback_is_silent(tmp_path, capsys, agent):
    controls = tmp_path / "controls.json"
    controls.write_text("{invalid")
    source = {session_env.SESSION_ENV_VAR: str(controls), "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"}
    assert session_env.effective_environment(source, agent=agent) == source
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("shell_value", ["0", "1"])
@pytest.mark.parametrize(
    ("version", "harnesses"),
    [
        (config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ONLY_V0, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ONLY_V1, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ORCH_V0, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ORCH_V1, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL, (AGENT_CLAUDE, AGENT_CODEX)),
        (
            config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0,
            (AGENT_CLAUDE, AGENT_CODEX),
        ),
        (
            config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
            (AGENT_CLAUDE, AGENT_CODEX),
        ),
        (config.SUBAGENT_ORCH_V2, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL, (AGENT_CLAUDE, AGENT_CODEX)),
        (config.SUBAGENT_ORCH_V0_CLAUDE_ONLY, (AGENT_CLAUDE,)),
        (config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY, (AGENT_CLAUDE,)),
        (config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY, (AGENT_CLAUDE,)),
        (config.SUBAGENT_AUTO_V0_CLAUDE_ONLY, (AGENT_CLAUDE,)),
    ],
)
def test_describe_routing_reports_each_version_over_shell_flags(version, harnesses, shell_value):
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: f" {version} ",
        **dict.fromkeys(
            (
                ENABLE_SMART_ROUTING_ENV_VAR,
                ENABLE_SUBAGENT_ROUTING_ENV_VAR,
                ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
            ),
            shell_value,
        ),
    }
    original = source.copy()

    assert v2.describe_routing(source) == v2.RoutingDescription(harnesses=harnesses)
    assert source == original


@pytest.mark.parametrize(
    ("source", "harnesses"),
    [
        ({}, ()),
        ({SMART_ROUTER_CONFIG_VERSION_ENV_VAR: "  "}, ()),
        ({ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1"}, ()),
        (
            {
                SMART_ROUTER_CONFIG_VERSION_ENV_VAR: "unsupported_version",
                ENABLE_SMART_ROUTING_ENV_VAR: "1",
            },
            (AGENT_CLAUDE, AGENT_CODEX),
        ),
        ({ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1"}, (AGENT_CLAUDE, AGENT_CODEX)),
    ],
)
def test_describe_routing_without_a_known_version_reports_shell_flags(source, harnesses):
    assert v2.describe_routing(source) == v2.RoutingDescription(harnesses=harnesses)


def test_enabled_version_routes_ignores_uncovered_agent():
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_V0_CLAUDE_ONLY}

    assert config.enabled_version_routes(env, agent="opencode") is False
    assert config.enabled_version_routes({}, agent="opencode") is False


def test_auto_flag_alone_does_not_enable_routing():
    assert not v2.smart_routing_enabled(
        {ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "1"}, default=False, agent=AGENT_CLAUDE
    )


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize("version", [None, "unknown_v99", *config._VERSIONS])
@pytest.mark.parametrize("inherited", [None, "0", "1"])
def test_subagent_model_display_version_precedence_and_restoration(agent, version, inherited):
    source = {}
    if version is not None:
        source[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = version
    if inherited is not None:
        source[ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR] = inherited
    original = source.copy()
    expected = inherited
    if version in config._VERSIONS:
        expected = "0" if agent in _HIDDEN_MODEL_DETAIL_AGENTS.get(version, set()) else "1"
    assert (
        config.resolve_environment(source, agent=agent).get(
            ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR
        )
        == expected
    )
    previous = config.apply_config(source, agent=agent)
    assert source.get(ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR) == expected
    v2.restore_smart_routing_env(previous, source)
    assert source == original


def test_subagent_model_display_alone_does_not_enable_routing():
    assert not v2.smart_routing_enabled(
        {ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1"}, default=False, agent=AGENT_CLAUDE
    )


@pytest.mark.parametrize("version", [None, "", "unknown_v99", *config._VERSIONS])
@pytest.mark.parametrize("legacy_flag", ["0", "1"])
def test_auto_requires_exact_version(version, legacy_flag):
    env = {ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: legacy_flag}
    if version is not None:
        env[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = version
    assert config.auto_mode_enabled(env) is (
        version
        in (
            config.SUBAGENT_AUTO_V0,
            config.SUBAGENT_AUTO_SAVINGS_V0,
            config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
            config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
        )
    )


def test_version_scope_retains_identity_without_reapplying_flags(monkeypatch):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_AUTO_V0_CLAUDE_ONLY)
    with config.version_scope():
        previous = config.apply_config(agent=AGENT_CLAUDE)
        try:
            monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "0")
            with config.version_scope():
                assert config.auto_mode_enabled()
                assert not config.auto_mode_enabled({})
                assert (
                    config.resolve_environment(agent=AGENT_CLAUDE)[ENABLE_SUBAGENT_ROUTING_ENV_VAR]
                    == "0"
                )
        finally:
            v2.restore_smart_routing_env(previous)
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR)
    assert not config.auto_mode_enabled()


@pytest.mark.parametrize("override", ["", "unknown_v99", config.SUBAGENT_ONLY_V0])
def test_nested_version_scope_overrides_and_restores_identity(monkeypatch, override):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_AUTO_V0_CLAUDE_ONLY)
    with config.version_scope():
        monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR)
        with pytest.raises(RuntimeError, match="stop"):
            with monkeypatch.context() as inner:
                inner.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, override)
                with config.version_scope():
                    assert not config.auto_mode_enabled()
                    raise RuntimeError("stop")
        assert config.auto_mode_enabled()
    assert not config.auto_mode_enabled()


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_savings_preset_preserves_blinded_orchestration(agent):
    default = config.resolve_environment(
        {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL},
        agent=agent,
    )
    enabled = config.resolve_environment(
        {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL},
        agent=agent,
    )
    assert enabled == default
    assert v2.smart_routing_enabled(enabled, default=False, agent=agent)
    assert not v2.first_prompt_routing_enabled(enabled, agent=agent)
    assert orchestrator.feature_enabled(enabled, agent=agent)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_auto_savings_preserves_auto_routing_and_codex_opt_out(agent):
    base = config.resolve_environment(
        {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_AUTO_V0_CLAUDE_ONLY}, agent=agent
    )
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY}
    expected = base
    assert config.resolve_environment(source, agent=agent) == expected
    assert config.enabled_version_routes(source, agent=agent) is (agent == AGENT_CLAUDE)


@pytest.mark.parametrize("override", [None, "", config.SUBAGENT_ORCH_V0])
def test_auto_savings_launch_respects_explicit_version_precedence(override):
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY}
    options = v2._claude_mod_launch_options(source, config_version=override)
    assert options[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] == ("1" if override is None else "0")


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_default_version_reports_orchestration_inside_the_launch_scope(monkeypatch, agent):
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.delenv(ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR, raising=False)
    with config.version_scope():
        previous = config.apply_enabled_version(agent=agent)
        try:
            assert config.selected_version() == config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3
            assert not config.auto_mode_enabled()
            assert os.environ[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] == "0"
            assert SMART_ROUTER_CONFIG_VERSION_ENV_VAR not in os.environ
        finally:
            v2.restore_smart_routing_env(previous)
    assert config.selected_version() == ""
    assert not config.auto_mode_enabled()


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    "version", [config.SUBAGENT_ORCH_V0, config.SUBAGENT_ONLY_V0, config.SUBAGENT_AUTO_V0]
)
def test_explicit_version_is_kept_inside_the_launch_scope(monkeypatch, agent, version):
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, version)
    with config.version_scope():
        previous = config.apply_enabled_version(agent=agent)
        try:
            assert config.selected_version() == version
            assert config.auto_mode_enabled() is (version == config.SUBAGENT_AUTO_V0)
        finally:
            v2.restore_smart_routing_env(previous)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_routing_off_beats_the_default_version(monkeypatch, agent):
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    with config.version_scope():
        previous = v2.override_smart_routing(False, agent=agent)
        try:
            assert not config.auto_mode_enabled()
            assert not v2.smart_routing_enabled(None, default=True, agent=agent)
        finally:
            v2.restore_smart_routing_env(previous)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_router_policies_version_is_preset_controlled_not_inherited(agent):
    # ROUTER_POLICIES_VERSION is internal: a value exported in the shell must be
    # cleared by every known preset, and only the router-policies presets and the
    # default preset set it.
    shell = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_V0,
        ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
    }
    assert config.resolve_environment(shell, agent=agent)[ROUTER_POLICIES_VERSION_ENV_VAR] == ""

    shell[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1
    resolved = config.resolve_environment(shell, agent=agent)
    assert resolved[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"

    shell[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = (
        config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1
    )
    resolved = config.resolve_environment(shell, agent=agent)
    assert resolved[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"
    assert resolved[ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR] == "0"


def test_enabling_routing_replaces_an_exported_policy_version():
    # --enable-smart-routing selects DEFAULT_ENABLED_VERSION, a known preset,
    # so apply_enabled_version replaces a shell-exported value with the preset's.
    # Without any known preset the resolver maps nothing, so routing stays off and
    # no routes:select request is built with the policy layer at all.
    exported = {
        ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v9",
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
    }

    previous = config.apply_enabled_version(exported, agent=AGENT_CLAUDE)

    assert exported[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"
    v2.restore_smart_routing_env(previous, exported)
    assert exported[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v9"


def test_first_prompt_preset_routes_and_attaches_the_policy_layer():
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1
    }
    resolved = config.resolve_environment(source, agent=AGENT_CLAUDE)
    assert resolved[ENABLE_SMART_ROUTING_ENV_VAR] == "1"
    assert resolved[ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "0"
    assert resolved[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_default_preset_attaches_the_policy_layer(agent):
    assert config.DEFAULT_ENABLED_VERSION == config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.DEFAULT_ENABLED_VERSION}
    resolved = config.resolve_environment(source, agent=agent)
    assert resolved[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"
    assert resolved[ENABLE_SMART_ROUTING_EFFORT_ENV_VAR] == "1"
    assert resolved[ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR] == "1"
    assert resolved[ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR] == "1"
    assert config.attachment_context_accepted(config.DEFAULT_ENABLED_VERSION, {})


def test_apply_config_drops_and_restores_an_exported_policy_version():
    # A legacy launch (no selector) must not inherit a shell-exported policy.
    exported = {
        ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
        "INHERITED_SETTING": "kept",
    }

    previous = config.apply_config(exported, agent=AGENT_CLAUDE)

    assert previous == {ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1"}
    assert ROUTER_POLICIES_VERSION_ENV_VAR not in exported
    assert exported["INHERITED_SETTING"] == "kept"
    # The embedding process gets its export back after the launch.
    v2.restore_smart_routing_env(previous, exported)
    assert exported[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"


def test_apply_config_keeps_a_consumed_presets_policy_version(monkeypatch):
    # A preset consumed by an earlier apply_config owns the value; a later
    # no-selector call inside the same launch's version scope must not drop it.
    # The real launch applies to os.environ, so the test does too.
    monkeypatch.setenv(
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1
    )
    previous: dict[str, str | None] = {}
    try:
        with config.version_scope():
            previous = config.apply_config(agent=AGENT_CLAUDE)
            assert previous is not None
            assert os.environ[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"
            assert config.apply_config(agent=AGENT_CLAUDE) == {}
            assert os.environ[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"
    finally:
        v2.restore_smart_routing_env(previous, os.environ)


def test_apply_config_keeps_an_exported_policy_version_for_an_unknown_selector():
    # Unknown selectors stay a no-op per the contract, so even a newer
    # client's preset never drops the inherited policy value.
    env = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: "unsupported_version",
        ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
    }

    assert config.apply_config(env, agent=AGENT_CLAUDE) == {}
    assert env[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"


def test_session_revision_record_and_fallbacks(tmp_path, monkeypatch):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    source = {session_env.SESSION_ENV_VAR: str(controls)}
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    session_env.record_session_revision("subagent_only_v0", env=source)
    assert session_env.session_revision(source) == "subagent_only_v0"
    record = session_env.revision_record_path(controls)
    assert record.read_text() == "subagent_only_v0"
    # The launch flow covers the window before the record exists: the scoped
    # context keeps the selection and apply_config consumes the selector.
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, config.SUBAGENT_ORCH_V0)
    previous: dict[str, str | None] = {}
    try:
        with config.version_scope():
            previous = config.apply_config(agent=AGENT_CLAUDE)
            for present in (False, True):
                if present:
                    record.write_text("")
                else:
                    record.unlink()
                assert session_env.session_revision(source) == config.SUBAGENT_ORCH_V0
                selected = {
                    **source,
                    SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ONLY_V1,
                }
                assert session_env.session_revision(selected) == config.SUBAGENT_ONLY_V1
    finally:
        v2.restore_smart_routing_env(previous, os.environ)


def test_session_revision_write_failure_drops_only_the_record(tmp_path, monkeypatch):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")

    def fail_write(*args):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(session_env, "atomic_write_text", fail_write)
    session_env.record_session_revision(
        "subagent_only_v0", env={session_env.SESSION_ENV_VAR: str(controls)}
    )
    assert not session_env.revision_record_path(controls).exists()


@pytest.mark.parametrize(
    "revision,flag,routing,prompt,effort",
    [
        (config.SUBAGENT_ORCH_V3, "0", "1", False, False),
        (config.SUBAGENT_ORCH_V3, "true", "0", True, True),
        (config.SUBAGENT_ORCH_V0, "1", "1", False, False),
        (config.SUBAGENT_ONLY_V2, "1", "1", False, True),
        ("unknown_v99", "1", "1", True, True),
        ("unknown_v99", "true", "1", False, True),
        ("unknown_v99", "1", "0", True, False),
    ],
)
def test_revision_capabilities_preserve_prompt_and_effort_legacy_rules(
    revision, flag, routing, prompt, effort
):
    env = {
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: flag,
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: flag,
        ENABLE_SMART_ROUTING_ENV_VAR: routing,
    }
    assert config.prompt_route_selected(AGENT_CODEX, revision, env) is prompt
    assert config.routed_effort_accepted(revision, env) is effort


def test_routed_effort_acceptance_gates_by_revision_and_overrides():
    legacy_on = {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    }
    # The capable revisions accept; every other known revision does not.
    assert config.routed_effort_accepted(
        config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL, legacy_on
    )
    assert not config.routed_effort_accepted(config.SUBAGENT_ORCH_V0, legacy_on)
    # An unknown selector is a no-op: the legacy flag answer still applies.
    assert config.routed_effort_accepted("unknown_v99", legacy_on)
    assert not config.routed_effort_accepted("unknown_v99", {})
    # A session's explicit off beats a capable revision.
    assert not config.routed_effort_accepted(
        config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL,
        {ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0"},
    )


@pytest.mark.parametrize("exported", ["0", "off", "No"], ids=["zero", "off", "no"])
def test_attachment_opt_out_notice_quotes_the_exported_value(
    monkeypatch, tmp_path, capsys, exported
):
    """The tombstone notice names the value the user actually exported.

    Every off spelling opts out, so a hardcoded "=0" would misquote an
    "off"; the retirement notice stays silent for the opted-out flag, its
    tombstone speaking instead.
    """
    from ucode import config_io

    monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
    monkeypatch.setenv("ATTACHMENT_CONTEXT_DIR", str(tmp_path / "resolver-dir"))

    config.warn_retired_attachment_flag({config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR: exported})
    notice = capsys.readouterr()
    # The warning console wraps long lines, so compare without whitespace.
    flat = "".join(notice.err.split())
    assert f"{config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR}={exported}stillopts" in flat
    assert str(tmp_path / "resolver-dir" / "resolver.py") in flat
    assert notice.out == ""
    # The opted-out flag draws the tombstone, never the retirement notice.
    assert "attachment context follows the selected revision" not in notice.err


def test_retired_attachment_flag_notice_fires_once_and_for_true_values(
    monkeypatch, tmp_path, capsys
):
    """A true value draws the retirement text once; the marker silences repeats."""
    from ucode import config_io

    monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
    flag = {config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR: "1"}

    config.warn_retired_attachment_flag(flag)
    first = capsys.readouterr().err
    config.warn_retired_attachment_flag(flag)
    second = capsys.readouterr().err

    assert first
    assert second == ""
    assert config_io.warn_once_marker_shown("retired-attachment-context")


def test_retired_attachment_flag_notice_is_non_fatal_when_the_marker_is_unwritable(
    monkeypatch, tmp_path, capsys
):
    """An unwritable state directory repeats the notice but never raises."""
    from ucode import config_io

    blocker = tmp_path / "state"
    blocker.write_text("")
    monkeypatch.setattr(config_io, "APP_DIR", blocker)
    flag = {config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR: "1"}

    config.warn_retired_attachment_flag(flag)

    first = capsys.readouterr().err
    assert first
    config.warn_retired_attachment_flag(flag)
    assert capsys.readouterr().err


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_attachment_opt_out_survives_version_expansion(monkeypatch, tmp_path, agent):
    from ucode import config_io

    monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
    original = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: "subagent_orch_v3",
        "ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT": "0",
    }
    resolved = config.resolve_environment(original, agent=agent)
    applied = dict(original)
    previous = config.apply_config(applied, agent=agent)
    assert applied["ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT"] == "0"
    assert resolved["ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT"] == "0"
    v2.restore_smart_routing_env(previous, applied)
    assert applied == original


def test_older_controls_keep_the_retired_key_and_the_routing_off_override(tmp_path):
    """A controls file from an older ug still loads with the retired key aboard.

    The retired attachment flag is read as an opt-out, so it survives the
    read; the routing-off override beside it keeps working.
    """
    controls = tmp_path / "env.json"
    controls.write_text(
        json.dumps(
            {
                **dict.fromkeys(session_env.SMART_ROUTING_ENV_KEYS, "0"),
                "ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT": "0",
            }
        )
    )

    loaded = session_env._read_with_retry(controls)

    # The retired key is kept, because it is read again as an opt-out, and
    # the routing-off override beside it survives the read.
    assert loaded["ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT"] == "0"
    assert session_env.session_routing_enabled(controls) is False


def test_attachment_context_is_accepted_only_by_the_capable_revisions():
    """A known revision decides alone: exactly these send attachment context, savings v2 does not."""
    accepted = {
        revision
        for revision in config._VERSIONS
        if config.attachment_context_accepted(revision, {})
    }
    assert accepted == {
        config.SUBAGENT_ORCH_V3,
        config.SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3,
        config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED,
        config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1,
        config.SUBAGENT_ONLY_V2,
    }
    assert not config.attachment_context_accepted(
        config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL,
        {
            config.ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR: "1",
            "ENABLE_SMART_ROUTING_V2": "1",
        },
    )


@pytest.mark.parametrize(
    ("saved", "flag", "expected"),
    [
        (False, None, False),
        (True, None, True),
        (True, "1", False),
        (False, "0", True),
        (True, "off", True),
        (True, "disabled", True),
    ],
)
def test_opt_out_kept_follows_the_flag_and_the_saved_choice(saved, flag, expected):
    """An unset flag keeps a saved opt-out, an off flag sets it, a true flag clears it."""
    env = {} if flag is None else {config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR: flag}
    assert config.attachment_context_opt_out_kept(saved, env) is expected


def test_session_revision_reads_only_a_callers_own_environment(monkeypatch):
    """A stale ambient selector cannot grant capabilities to a caller's own mapping."""
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "subagent_orch_v3")
    assert session_env.session_revision({}) == ""
    own = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: "subagent_orch_v0"}
    assert session_env.session_revision(own) == "subagent_orch_v0"
    assert session_env.session_revision() == "subagent_orch_v3"


@pytest.mark.parametrize(
    ("flag", "expected"),
    [("0", True), ("off", True), ("disabled", True), ("1", False), ("true", False), ("", False)],
)
def test_any_set_non_true_attachment_flag_opts_out(flag, expected):
    """The opt-out fails closed: only a true value or no value leaves the resolver on."""
    assert (
        config.attachment_context_opted_out({config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR: flag})
        is expected
    )


@pytest.mark.parametrize("original", [None, "", "0", "1"])
def test_default_apply_config_materializes_and_restores_summary_flag(original):
    flag = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
    marker = "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL"
    revision = config.DEFAULT_ENABLED_VERSION
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: revision}
    if original is not None:
        env[flag] = original
    before = env.copy()
    previous = config.apply_config(env, agent=AGENT_CLAUDE)
    assert env[flag] == "1"
    assert revision in config._BASE_VERSIONS
    assert env.get(marker) == (None if original == "1" else json.dumps(original))
    assert flag not in SMART_ROUTING_CONFIG_KEYS and marker not in SMART_ROUTING_CONFIG_KEYS
    v2.restore_smart_routing_env(previous, env)
    assert env == before


def test_default_keeps_parent_summary_ownership():
    flag = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
    marker = "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL"
    env = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.DEFAULT_ENABLED_VERSION,
        flag: "1",
        marker: "null",
    }
    before = env.copy()
    previous = config.apply_config(env, agent=AGENT_CLAUDE)
    assert env[flag] == "1" and env[marker] == "null"
    v2.restore_smart_routing_env(previous, env)
    assert env == before


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_unknown_selector_preserves_inherited_summary_environment(agent):
    env = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: "unsupported_version",
        "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES": "1",
        "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL": "null",
    }
    before = env.copy()
    assert config.apply_config(env, agent=agent) == {}
    assert env == before


@pytest.mark.parametrize("original", [None, "0", "1"])
def test_enabled_default_restores_summary_environment(original):
    flag = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
    marker = "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL"
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.DEFAULT_ENABLED_VERSION}
    if original is not None:
        env[flag] = original
    before = env.copy()
    previous = config.apply_enabled_version(env, agent=AGENT_CLAUDE)
    assert env[flag] == "1"
    assert env.get(marker) == (None if original == "1" else json.dumps(original))
    v2.restore_smart_routing_env(previous, env)
    assert env == before


@pytest.mark.parametrize(
    ("agent", "revision"),
    [
        (AGENT_CLAUDE, config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED),
        (AGENT_CODEX, config.DEFAULT_ENABLED_VERSION),
    ],
)
def test_other_preset_applications_do_not_add_summary_flag(agent, revision):
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: revision}
    previous = config.apply_config(env, agent=agent)
    assert "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES" not in env
    assert "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL" not in env
    v2.restore_smart_routing_env(previous, env)
    assert env == {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: revision}


def test_failure_denial_revision_routes_exactly_like_v2():
    v2 = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2
    gated = config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED
    assert config._VERSIONS[gated] == config._VERSIONS[v2]
    assert config.routed_effort_accepted(gated, {}) == config.routed_effort_accepted(v2, {})
    assert config.attachment_context_accepted(gated, {}) == config.attachment_context_accepted(
        v2, {}
    )
    assert config.spawn_failure_denial_enabled(gated)
    assert not any(
        config.spawn_failure_denial_enabled(revision)
        for revision in config._VERSIONS
        if revision != gated
    )
    assert not config.spawn_failure_denial_enabled("")


def test_enabled_default_uses_compact_agent_guidance_and_disables_summaries():
    env = {}
    revision = config.with_default_version(env)[SMART_ROUTER_CONFIG_VERSION_ENV_VAR]
    config.apply_enabled_version(env, agent=AGENT_CLAUDE)
    assert (
        orchestrator.claude_agent_description(revision)
        == orchestrator.CLAUDE_COMPACT_AGENT_DESCRIPTION
    )
    assert env["CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"] == "1"


@pytest.mark.parametrize(
    "selector",
    [
        "subagent_orch_v0_router_policies_v3_compact_root_v0",
        "subagent_orch_v0_router_policies_v3_compact_root_v1",
        "subagent_orch_v0_router_policies_v3_compact_codex_v0",
    ],
)
@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_retired_compact_selectors_use_default_on_plain_launch(selector, agent):
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: selector}
    expected = config.resolve_environment(
        {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.DEFAULT_ENABLED_VERSION}, agent=agent
    )
    assert config.known_version(env)
    assert config.known_revision(selector)
    assert config.selected_version(env) == config.DEFAULT_ENABLED_VERSION
    assert config.with_default_version(env) == env
    assert config.resolve_environment(env, agent=agent) == expected
    assert config.attachment_context_accepted(selector, {})
    assert config.routed_effort_accepted(selector, {})
    assert config.prompt_route_selected(agent, selector, {})
    assert config.progress_summary_revision_enabled(selector)
    assert (
        orchestrator.claude_agent_description(selector)
        == orchestrator.CLAUDE_COMPACT_AGENT_DESCRIPTION
    )
    assert orchestrator.active_context(
        AGENT_CODEX, revision=selector
    ) == orchestrator.active_context(AGENT_CODEX, revision=config.DEFAULT_ENABLED_VERSION)
    previous = config.apply_config(env, agent=agent)
    assert env["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "1"
    if agent == AGENT_CLAUDE:
        assert env["CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"] == "1"
    v2.restore_smart_routing_env(previous, env)
    assert env == {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: selector}


def test_saved_retired_selector_uses_default_capabilities(tmp_path):
    selector = "subagent_orch_v0_router_policies_v3_compact_root_v0"
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: selector}
    session_env.start_session(env, directory=tmp_path)
    session_env.record_session_revision(selector, env=env)
    revision = session_env.session_revision(env)
    assert revision == config.DEFAULT_ENABLED_VERSION
    assert config.attachment_context_accepted(revision, {})
    assert config.routed_effort_accepted(revision, {})
    assert (
        orchestrator.claude_agent_description(revision)
        == orchestrator.CLAUDE_COMPACT_AGENT_DESCRIPTION
    )
