"""Component coverage for supported versioned smart-routing configuration."""

from __future__ import annotations

import json
import os

import pytest

from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    AGENT_COPILOT,
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    ROUTER_POLICIES_VERSION_ENV_VAR,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.smart_routing import config, orchestrator, session_env, v2

STALE_EFFORT_FLAG = "ENABLE_SMART_ROUTING_EFFORT"

_EXPECTED_PRESETS = {
    config.FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ONLY_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ONLY_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ORCH_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    },
    config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
    },
    config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
    },
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL: {
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
    },
}
# Claude's Auto mapping uses the V0 routing flags and hides model details.
_EXPECTED_PRESETS[config.SUBAGENT_AUTO_V0_CLAUDE_ONLY] = {
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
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
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1",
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
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL],
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0],
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
}
_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0] = {
    **_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V3] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V1],
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
}
_EXPECTED_PRESETS[config.SUBAGENT_ONLY_V2] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ONLY_V1],
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
}
_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V1] = {
    **_EXPECTED_PRESETS[config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
}
_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL] = {
    **_EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL],
}

_EXPECTED_CODEX_ROUTING_OFF = {
    **dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"),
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
    "selector", [None, "", "   ", "unsupported_version", " unsupported_version "]
)
def test_absent_or_unknown_selector_is_a_no_op(selector):
    applied = {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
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
        (None, None, None, None, None, None),
        ("0", "0", "0", "0", "0", "0"),
        ("1", "1", "1", "1", "1", "1"),
        ("1", "0", "1", "0", "1", "0"),
        ("0", "1", "0", "1", "0", "1"),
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
                ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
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
def test_routed_effort_revision_resolves_to_its_base_and_restores_environment(
    agent, inherited_effort, base_version, effort_version
):
    """The routed-effort revisions match their base versions for both agents.

    Only the environment flags match the base: the revision's routed_effort
    capability comes from the internal table, an inherited stale flag value is
    never owned by a preset, and the launch's enable-then-restore cycle still
    round-trips the environment.
    """
    inherited = {"UNRELATED_SETTING": "preserved"}
    if inherited_effort is not None:
        inherited[STALE_EFFORT_FLAG] = inherited_effort
    base_source = {**inherited, SMART_ROUTER_CONFIG_VERSION_ENV_VAR: base_version}
    revision_source = {**inherited, SMART_ROUTER_CONFIG_VERSION_ENV_VAR: effort_version}

    base = config.resolve_environment(base_source, agent=agent)
    revision = config.resolve_environment(revision_source, agent=agent)

    assert revision == base
    if inherited_effort is not None:
        # The retired flag is no longer a preset key: whatever a shell exported
        # survives the resolution untouched, on the base and the revision alike.
        assert base[STALE_EFFORT_FLAG] == inherited_effort
        assert revision[STALE_EFFORT_FLAG] == inherited_effort
    assert config.known_version(revision_source)
    applied = revision_source.copy()
    previous = config.apply_enabled_version(applied, agent=agent)
    assert applied == revision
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
    assert applied == resolved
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
        **dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"),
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

    expected = _EXPECTED_PRESETS[config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL]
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

    assert applied == config.resolve_environment(inherited, agent=agent)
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
            "ENABLE_SMART_ROUTING_SAVINGS": "0",
            "ENABLE_SMART_ROUTER_AUTO_MODE": "0",
            ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
            ROUTER_POLICIES_VERSION_ENV_VAR: "",
        },
    )
    source = {"SMART_ROUTER_CONFIG_VERSION": "subagent_orch_v0"}
    expected = {
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": enabled,
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": enabled,
        "ENABLE_SMART_ROUTING_SAVINGS": "0",
        "ENABLE_SMART_ROUTER_AUTO_MODE": "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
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
def test_savings_preset_launch_and_session_off_restore_the_baseline(agent, tmp_path):
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
    }
    original = source.copy()
    previous = v2.override_smart_routing(False, source, agent=agent)
    assert all(source[key] == "0" for key in SMART_ROUTING_ENV_KEYS)
    v2.restore_smart_routing_env(previous, source)
    assert source == original

    controls = tmp_path / "session.json"
    controls.write_text('{"ENABLE_SMART_ROUTING_SAVINGS":"0"}')
    source[session_env.SESSION_ENV_VAR] = str(controls)
    effective = session_env.effective_environment(source, agent=agent)
    assert effective[ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR] == "0"
    assert effective[ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "1"


def test_savings_alone_does_not_enable_routing():
    source = {ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"}
    assert not v2.smart_routing_enabled(source, default=False, agent=AGENT_CLAUDE)
    assert not v2.first_prompt_routing_enabled(source, agent=AGENT_CLAUDE)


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


# The overrides are known selectors: a no-op env selector (empty or unknown)
# no longer overrides the scoped selection — the retirement mapping answers
# through it — which the unknown-selector mapping test covers.
@pytest.mark.parametrize("override", [config.SUBAGENT_ONLY_V0, config.SUBAGENT_ORCH_V1])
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
    assert enabled == {**default, ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"}
    assert v2.smart_routing_enabled(enabled, default=False, agent=agent)
    assert not v2.first_prompt_routing_enabled(enabled, agent=agent)
    assert orchestrator.feature_enabled(enabled, agent=agent)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_auto_savings_preserves_auto_routing_and_codex_opt_out(agent):
    base = config.resolve_environment(
        {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_AUTO_V0_CLAUDE_ONLY}, agent=agent
    )
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY}
    expected = (
        {**base, ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"} if agent == AGENT_CLAUDE else base
    )
    assert config.resolve_environment(source, agent=agent) == expected
    assert config.enabled_version_routes(source, agent=agent) is (agent == AGENT_CLAUDE)


@pytest.mark.parametrize("override", [None, "", config.SUBAGENT_ORCH_V0])
def test_auto_savings_launch_respects_explicit_version_precedence(override):
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY}
    options = v2._claude_mod_launch_options(source, config_version=override)
    assert options[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] == ("1" if override is None else "0")


@pytest.mark.parametrize("version", sorted(config._VERSIONS))
def test_only_savings_presets_enable_accounting_over_inherited_flags(version):
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version,
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1",
    }
    enabled = version in {
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
        config.SUBAGENT_AUTO_SAVINGS_V0,
        config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
    }
    assert v2.savings_enabled(source) is enabled


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_default_version_reports_blind_orchestration_inside_the_launch_scope(monkeypatch, agent):
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.delenv(ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR, raising=False)
    with config.version_scope():
        previous = config.apply_enabled_version(agent=agent)
        try:
            assert config.selected_version() == config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL
            assert not config.auto_mode_enabled()
            assert os.environ[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] == "0"
            assert os.environ[ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR] == "1"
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
    assert config.DEFAULT_ENABLED_VERSION == config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.DEFAULT_ENABLED_VERSION}
    resolved = config.resolve_environment(source, agent=agent)
    assert resolved[ROUTER_POLICIES_VERSION_ENV_VAR] == "router-policies-v1"
    assert resolved[ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR] == "1"
    assert not config.routed_effort_accepted(config.DEFAULT_ENABLED_VERSION, {})
    assert not orchestrator.prompt_route_revision(config.DEFAULT_ENABLED_VERSION)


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


def test_routed_effort_acceptance_gates_by_revision_and_overrides():
    # The capable revisions accept; every other known revision does not.
    assert config.routed_effort_accepted(config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL, {})
    assert not config.routed_effort_accepted(config.SUBAGENT_ORCH_V0, {})
    # An unknown selector is a no-op: it records no revision, so the retired
    # on-value alone accepts nothing — the launch mapping records the revision.
    assert not config.routed_effort_accepted("unknown_v99", {})
    # An explicit exported off beats a capable revision.
    assert not config.routed_effort_accepted(
        config.SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL,
        {config.RETIRED_EFFORT_FLAG: "0"},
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

    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )

    config.warn_retired_routing_flags({config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR: exported})
    notice = capsys.readouterr()
    assert f"{config.ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR}={exported} still opts" in notice.err
    assert "still opts this process out" in notice.err
    assert notice.out == ""
    # The opted-out flag draws the tombstone, never the retirement notice.
    assert "no longer controls" not in notice.err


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


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_retired_routing_flags_warn_once_per_install(monkeypatch, capsys, tmp_path, agent):
    """A shell that still exports a retired flag gets one stderr notice, not stdout.

    The flags are no longer read; the notice names them and points at the
    in-session `/smart-router off`. Hooks answer on stdout, so the notice never
    touches it, and a state-dir marker makes it once per install — hooks are
    fresh processes, so a process-local flag would repeat on every spawn.
    """
    from ucode import config_io

    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    for name in config.RETIRED_ROUTING_FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )

    # An explicit environment dict, so the launch paths never write the preset
    # flags into the process environment other tests share, and the notice is
    # proven to read the environment it was handed.
    retired_env = {"ENABLE_SMART_ROUTING_EFFORT": "1"}
    config.apply_config(retired_env, agent=agent)
    config.apply_enabled_version(retired_env, agent=agent)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ENABLE_SMART_ROUTING_EFFORT" in captured.err
    assert "no longer controls Smart Router" in captured.err
    assert "/smart-router off" in captured.err
    assert "--disable-smart-routing" in captured.err
    # Once per process: the second apply path stays silent.
    config.apply_config({"ENABLE_SMART_ROUTING_EFFORT": "1"}, agent=agent)
    assert capsys.readouterr().err == ""
    # An exported off value still works, so it draws its own once-marked
    # note — never the retirement notice, which would tell the user to drop
    # a variable that still opts them out. A fresh marker directory proves
    # the note comes from the value, not a marker.
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / "zero" / name, raising=False
    )
    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    config.apply_config({"ENABLE_SMART_ROUTING_EFFORT": "0"}, agent=agent)
    zero_notice = capsys.readouterr()
    assert "still turns routed effort off" in zero_notice.err
    assert "ENABLE_SMART_ROUTING_EFFORT=0" in zero_notice.err
    assert "no longer controls" not in zero_notice.err
    assert (tmp_path / "zero" / "retired-effort-off").is_file()
    # Without any retired flag set, a fresh process never warns.
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / "empty" / name, raising=False
    )
    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    config.apply_config({}, agent=agent)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    ("exported", "selector", "maps"),
    [
        # The attachment flag is not one of the two behavior flags: its "1"
        # draws the notice but enables nothing — the default revision carries
        # no attachment context.
        ({"ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT": "1"}, None, False),
        ({"ENABLE_SMART_ROUTING_EFFORT": "0"}, None, False),
        ({"ENABLE_SMART_ROUTING_EFFORT": "false"}, None, False),
        # A known selector always wins; the on-value cases it would map are
        # covered by the recording, probe and separation tests below.
        (
            {"ENABLE_SMART_ROUTING_EFFORT": "1"},
            config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL,
            False,
        ),
        # An unknown selector is a no-op: it launches like no selector at all,
        # so a routed shell with a retired flag maps exactly like an absent
        # one — and its name stays in the env, unconsumed.
        ({"ENABLE_SMART_ROUTING_EFFORT": "1"}, "typo_v99", True),
        ({}, None, False),
    ],
    ids=[
        "attachment-on-only",
        "effort-off",
        "effort-false",
        "known-selector-wins",
        "unknown-selector-maps",
        "no-flags",
    ],
)
@pytest.mark.parametrize(
    "routing_flag",
    [
        None,
        ENABLE_SMART_ROUTING_ENV_VAR,
        ENABLE_SUBAGENT_ROUTING_ENV_VAR,
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ],
)
def test_legacy_behavior_flags_map_only_a_no_selector_launch(
    monkeypatch, tmp_path, capsys, agent, exported, selector, maps, routing_flag
):
    """Only already-routed no-selector launches map retired behavior flags.

    A retired flag alone or with orchestration must not enable routing. A
    known selector wins, an unknown one is a no-op that launches like no
    selector at all, and an off value only draws the notice.
    """
    from ucode import config_io

    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )
    for name in config.RETIRED_ROUTING_FLAGS:
        monkeypatch.delenv(name, raising=False)
    if selector is not None:
        exported = {**exported, SMART_ROUTER_CONFIG_VERSION_ENV_VAR: selector}
    if routing_flag is not None:
        exported = {**exported, routing_flag: "1"}
    maps = maps and routing_flag in (ENABLE_SMART_ROUTING_ENV_VAR, ENABLE_SUBAGENT_ROUTING_ENV_VAR)

    source = dict(exported)
    config.apply_config(source, agent=agent)

    if maps:
        # The mapping records a revision; it never writes a preset's routing
        # keys and consumes nothing, so the shell keeps exactly the flags it
        # exported — including absent ones, which a preset would have filled.
        assert source == exported
    elif selector == config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL:
        expected = config._VERSIONS[config.SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL][agent]
        assert all(source.get(key) == value for key, value in expected.items())
    else:
        # No mapping: without routing on, or with a known selector, the
        # routing keys stay untouched.
        assert source == exported
        if selector is None and any(name in exported for name in config.RETIRED_BEHAVIOR_FLAGS):
            notice = capsys.readouterr()
            assert "retired" not in notice.out
            if config._effort_off_exported(exported):
                # The off value still works, so it draws its own note instead
                # of the retirement notice that would tell the user to drop it.
                assert "still turns routed effort off" in notice.err
                assert "no longer control" not in notice.err
            else:
                assert "no longer control" in notice.err
            assert "uses the default revision" not in notice.err


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_effort_migration_preserves_explicit_routing_controls(agent):
    controls = {
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
    }
    env = {**controls, STALE_EFFORT_FLAG: "1"}
    config.apply_config(env, agent=agent)
    assert controls.items() <= env.items()


@pytest.mark.parametrize("flag", sorted(config.RETIRED_BEHAVIOR_FLAGS))
def test_retired_flags_leave_tools_without_a_routing_preset_unchanged(flag, capsys):
    env = {flag: "1"}
    assert config.apply_config(env, agent=AGENT_COPILOT) == {}
    assert env == {flag: "1"}
    assert not capsys.readouterr().err


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_controls_from_an_older_ug_keep_their_routing_off_override(agent, tmp_path):
    """A controls file with a removed key keeps its known overrides.

    An older ug's session controls can still carry a flag a newer ug removed;
    the read drops that key instead of rejecting the whole file, so the user's
    routing-off override survives the upgrade. Writes stay strict: ug never
    republishes the removed key.
    """
    control = tmp_path / "session.json"
    control.write_text(
        json.dumps(
            {
                "ENABLE_SMART_ROUTING_EFFORT": "0",
                "ENABLE_SMART_ROUTING_V2": "0",
                "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
            }
        )
    )
    source = {session_env.SESSION_ENV_VAR: str(control)}
    effective = session_env.effective_environment(source, agent=agent)
    assert effective["ENABLE_SMART_ROUTING_V2"] == "0"
    assert effective["ENABLE_SMART_ROUTING_SUBAGENT_ONLY"] == "0"
    assert not v2.smart_routing_enabled(effective, default=True, agent=agent)
    assert "ENABLE_SMART_ROUTING_EFFORT" not in effective
    with pytest.raises(ValueError, match="invalid session environment"):
        session_env.set_session_environment({"ENABLE_SMART_ROUTING_EFFORT": "0"})


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    ("flags", "recorded", "accepts_effort", "routes_prompts"),
    [
        (
            {config.RETIRED_EFFORT_FLAG: "1"},
            config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0,
            True,
            False,
        ),
        (
            {config.RETIRED_PROMPT_ROUTE_FLAG: "1"},
            config.LEGACY_PROMPT_ROUTE_VERSION,
            False,
            True,
        ),
        (
            {config.RETIRED_EFFORT_FLAG: "1", config.RETIRED_PROMPT_ROUTE_FLAG: "1"},
            config.LEGACY_BEHAVIOR_VERSION,
            True,
            True,
        ),
    ],
    ids=["effort-only", "prompt-route-only", "both"],
)
def test_legacy_mapping_records_the_capable_revision(
    monkeypatch, tmp_path, agent, flags, recorded, accepts_effort, routes_prompts
):
    """Each retired flag records only the capability it opted into.

    The recording — the scoped selection, then the session record the hooks
    read — is the migration's only product; the target accepts exactly the
    exported opt-ins, never a whole preset's behaviors.
    """
    from ucode import config_io

    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    for name in config.RETIRED_ROUTING_FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    for name, value in flags.items():
        monkeypatch.setenv(name, value)
    with config.version_scope():
        previous = config.apply_config(agent=agent)
        try:
            assert config.selected_version() == recorded
            assert config.routed_effort_accepted(recorded, {}) is accepts_effort
            assert orchestrator.prompt_route_revision(recorded) is routes_prompts
            session_env.record_session_revision(config.selected_version())
            with monkeypatch.context() as fresh:
                fresh.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "")
                with config.version_scope():
                    assert session_env.session_revision() == recorded
        finally:
            v2.restore_smart_routing_env(previous)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_an_unknown_selector_maps_retired_flags_like_no_selector(
    monkeypatch, tmp_path, capsys, agent
):
    """An unknown selector is a no-op, so it launches like no selector at all.

    The mapping records the retired flag's capability for it too, but only in
    the scoped selection: the unknown name stays in the env as-is, unconsumed
    and unreplaced, nothing is written, and the retirement notice explains
    where the behavior now comes from.
    """
    from ucode import config_io

    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    for name in config.RETIRED_ROUTING_FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(config.RETIRED_EFFORT_FLAG, "1")
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "typo_v99")

    with config.version_scope():
        previous = config.apply_config(agent=agent)
        try:
            assert config.selected_version() == (
                config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0
            )
            # The no-op contract holds literally: the unknown selector
            # stays in the env as-is, and nothing was written or consumed.
            assert os.environ[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] == "typo_v99"
            assert previous == {}
        finally:
            v2.restore_smart_routing_env(previous)
    notice = capsys.readouterr()
    assert "records the revision" in notice.err
    assert "no longer control" in notice.err


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_session_revision_defers_an_unknown_selector_to_the_mapping(monkeypatch, tmp_path, agent):
    """Before the record exists, an unknown selector cannot shadow the mapping.

    A routing call in the window before the launch writes the record reads
    session_revision's fallback: typo_v99 names no preset, so the launch's
    scoped selection — where the retirement mapping recorded — answers, and
    the mapped effort and prompt routes survive.
    """
    from ucode import config_io

    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    for name in config.RETIRED_ROUTING_FLAGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(config.RETIRED_EFFORT_FLAG, "1")
    monkeypatch.setenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "typo_v99")

    with config.version_scope():
        previous = config.apply_config(agent=agent)
        try:
            assert session_env.session_revision() == (
                config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0
            )
            # The hook-shaped read — a caller-owned dict — defers the same way.
            assert (
                session_env.session_revision({session_env.SESSION_ENV_VAR: str(controls)})
                == config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0
            )
        finally:
            v2.restore_smart_routing_env(previous)


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_legacy_effort_mapping_keeps_the_no_selector_v2_shell(monkeypatch, tmp_path, agent):
    """A V2 shell exporting the retired effort flag keeps its routing mode.

    On main this shell keeps first-prompt routing, no orchestrator, no
    savings, visible subagent models and no policy layer; the mapping records
    the effort revision without writing any preset key, so no routing key the
    user did not set appears and none the user set moves.
    """
    from ucode import config_io

    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    keys = (*SMART_ROUTING_ENV_KEYS, *config.RETIRED_ROUTING_FLAGS)
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(ENABLE_SMART_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(config.RETIRED_EFFORT_FLAG, "1")
    before = {key: os.environ.get(key) for key in keys}

    with config.version_scope():
        previous = config.apply_config(agent=agent)
        try:
            assert {key: os.environ.get(key) for key in keys} == before
            assert config.first_prompt_routing_enabled(agent=agent) is True
            assert config.routed_effort_accepted(config.selected_version(), os.environ) is True
            assert orchestrator.prompt_route_revision(config.selected_version()) is False
        finally:
            v2.restore_smart_routing_env(previous)
    assert {key: os.environ.get(key) for key in keys} == before


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
@pytest.mark.parametrize(
    ("flag", "accepts_effort", "routes_prompts"),
    [
        (config.RETIRED_EFFORT_FLAG, True, False),
        (config.RETIRED_PROMPT_ROUTE_FLAG, False, True),
    ],
    ids=["effort-only", "prompt-route-only"],
)
def test_retired_flags_map_to_the_capability_they_opted_into(
    monkeypatch, tmp_path, agent, flag, accepts_effort, routes_prompts
):
    """A single retired flag records that capability alone and nothing else.

    The effort-only shell gets no per-prompt route and no launch price wait,
    and the prompt-route-only shell gets no routed effort — main kept the two
    opt-ins separate — even with the orchestrator already on.
    """
    from ucode import config_io

    monkeypatch.setattr(config, "_retired_flag_warning_shown", False)
    monkeypatch.setattr(
        config_io, "warn_once_marker_file", lambda name: tmp_path / name, raising=False
    )
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    for name in config.RETIRED_ROUTING_FLAGS:
        monkeypatch.delenv(name, raising=False)
    # Subagent-only routing: no first-prompt hold, so the prompt gate answers
    # from the recorded revision alone.
    monkeypatch.setenv(ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
    monkeypatch.setenv(ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR, "1")
    monkeypatch.setenv(flag, "1")
    shell = {
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
    }

    with config.version_scope():
        previous = config.apply_config(agent=agent)
        try:
            recorded = config.selected_version()
            assert config.routed_effort_accepted(recorded, shell) is accepts_effort
            assert orchestrator.prompt_route_revision(recorded) is routes_prompts
            # The gate both the launch price wait and the per-prompt hook consult.
            assert (
                orchestrator.prompt_route_active(agent, environment=shell, revision=recorded)
                is routes_prompts
            )
        finally:
            v2.restore_smart_routing_env(previous)
