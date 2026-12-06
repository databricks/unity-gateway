"""Component coverage for supported versioned smart-routing configuration."""

from __future__ import annotations

import os

import pytest

from tests.owners import TestOwner
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTING_ENV_KEYS,
)
from ucode.smart_routing import config, orchestrator, session_env, v2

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
_EXPECTED_CODEX_ROUTING_OFF = {
    **dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"),
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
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
    config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY: {AGENT_CLAUDE},
    config.SUBAGENT_AUTO_V0_CLAUDE_ONLY: {AGENT_CLAUDE},
    config.SUBAGENT_AUTO_V0: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_AUTO_SAVINGS_V0: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL: {AGENT_CLAUDE, AGENT_CODEX},
    config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY: {AGENT_CLAUDE},
}


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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
        config.FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY,
        config.SUBAGENT_ONLY_V0,
        config.SUBAGENT_ONLY_V1,
        config.SUBAGENT_ORCH_V0,
        config.SUBAGENT_ORCH_V1,
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
        config.SUBAGENT_ORCH_V2,
        config.SUBAGENT_ORCH_V0_CLAUDE_ONLY,
        config.SUBAGENT_AUTO_V0_CLAUDE_ONLY,
        config.SUBAGENT_AUTO_V0,
        config.SUBAGENT_AUTO_SAVINGS_V0,
        config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY,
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.ARNAVSINGHVI11)
def test_codex_uses_expected_presets():
    for version, expected in _EXPECTED_CODEX_PRESETS.items():
        source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version}
        assert config.resolve_environment(source, agent=AGENT_CODEX) == expected


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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
    }


@pytest.mark.owner(test_owner=TestOwner.XSH310)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_blind_orch_claude_only_claude_matches_blind_preset():
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY
    }
    assert (
        config.resolve_environment(source, agent=AGENT_CLAUDE)
        == _EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL]
    )


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("hidden", ["0", "1", None])
def test_subagent_model_visible_only_when_not_zero(hidden):
    env = {} if hidden is None else {ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: hidden}
    assert config.subagent_model_visible(env) is (hidden != "0")


@pytest.mark.owner(test_owner=TestOwner.XSH310)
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


@pytest.mark.owner(test_owner=TestOwner.XSH310)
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

    expected = _EXPECTED_PRESETS[config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL]
    assert applied == {
        **expected,
        "INHERITED_SETTING": "preserved",
    }
    v2.restore_smart_routing_env(previous, applied)
    assert applied == inherited


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.JJ27)
@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_savings_preset_launch_and_session_off_restore_the_baseline(agent, tmp_path):
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
    }
    original = source.copy()
    previous = v2.override_smart_routing(False, source, agent=agent)
    assert all(source[key] == "0" for key in config.SMART_ROUTING_ENV_KEYS)
    v2.restore_smart_routing_env(previous, source)
    assert source == original

    controls = tmp_path / "session.json"
    controls.write_text('{"ENABLE_SMART_ROUTING_SAVINGS":"0"}')
    source[session_env.SESSION_ENV_VAR] = str(controls)
    effective = session_env.effective_environment(source, agent=agent)
    assert effective[ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR] == "0"
    assert effective[ENABLE_SUBAGENT_ROUTING_ENV_VAR] == "1"


@pytest.mark.owner(test_owner=TestOwner.JJ27)
def test_savings_alone_does_not_enable_routing():
    source = {ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"}
    assert not v2.smart_routing_enabled(source, default=False, agent=AGENT_CLAUDE)
    assert not v2.first_prompt_routing_enabled(source, agent=AGENT_CLAUDE)


@pytest.mark.owner(test_owner=TestOwner.MASONC08)
@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_unreadable_controls_fallback_is_silent(tmp_path, capsys, agent):
    controls = tmp_path / "controls.json"
    controls.write_text("{invalid")
    source = {session_env.SESSION_ENV_VAR: str(controls), "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"}
    assert session_env.effective_environment(source, agent=agent) == source
    assert capsys.readouterr() == ("", "")


@pytest.mark.owner(test_owner=TestOwner.XSH310)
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


@pytest.mark.owner(test_owner=TestOwner.XSH310)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_enabled_version_routes_ignores_uncovered_agent():
    env = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_ORCH_V0_CLAUDE_ONLY}

    assert config.enabled_version_routes(env, agent="opencode") is False
    assert config.enabled_version_routes({}, agent="opencode") is False


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_auto_flag_alone_does_not_enable_routing():
    assert not v2.smart_routing_enabled(
        {ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "1"}, default=False, agent=AGENT_CLAUDE
    )


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
def test_subagent_model_display_alone_does_not_enable_routing():
    assert not v2.smart_routing_enabled(
        {ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1"}, default=False, agent=AGENT_CLAUDE
    )


@pytest.mark.owner(test_owner=TestOwner.JJ27)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.JJ27)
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


@pytest.mark.owner(test_owner=TestOwner.JJ27)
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


@pytest.mark.owner(test_owner=TestOwner.JJ27)
@pytest.mark.parametrize("override", [None, "", config.SUBAGENT_ORCH_V0])
def test_auto_savings_launch_respects_explicit_version_precedence(override):
    source = {SMART_ROUTER_CONFIG_VERSION_ENV_VAR: config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY}
    options = v2._claude_mod_launch_options(source, config_version=override)
    assert options[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] == ("1" if override is None else "0")


@pytest.mark.owner(test_owner=TestOwner.JJ27)
@pytest.mark.parametrize("version", sorted(config._VERSIONS))
def test_only_savings_presets_enable_accounting_over_inherited_flags(version):
    source = {
        SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version,
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1",
    }
    enabled = version in {
        config.SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL,
        config.SUBAGENT_AUTO_SAVINGS_V0,
        config.SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
    }
    assert v2.savings_enabled(source) is enabled


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_default_version_reports_blind_orchestration_inside_the_launch_scope(monkeypatch, agent):
    monkeypatch.delenv(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, raising=False)
    monkeypatch.delenv(ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR, raising=False)
    with config.version_scope():
        previous = config.apply_enabled_version(agent=agent)
        try:
            assert config.selected_version() == config.SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL
            assert not config.auto_mode_enabled()
            assert os.environ[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] == "0"
            assert os.environ[ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR] == "0"
            assert SMART_ROUTER_CONFIG_VERSION_ENV_VAR not in os.environ
        finally:
            v2.restore_smart_routing_env(previous)
    assert config.selected_version() == ""
    assert not config.auto_mode_enabled()


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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
