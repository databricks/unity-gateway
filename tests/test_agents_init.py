"""Tests for agents/__init__.py — registry, dispatchers, normalize_tool."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager, nullcontext, redirect_stdout
from unittest.mock import MagicMock

import pytest

import ucode.agents as agents_mod
import ucode.databricks as db_mod
from tests.conftest import (
    CUSTOM_OAUTH_PROFILE,
    custom_oauth_launch_state,
    install_profile_token_cli,
    metric_observations,
)
from ucode import managed_files, metrics
from ucode.agents import (
    DEFAULT_TOOL,
    TOOL_SPECS,
    LaunchOptions,
    check_gateway_endpoint,
    configure_selected_tools,
    default_model_for_tool,
    ensure_tool_binary_available,
    explicit_model_arg_value,
    install_databricks_ai_tools_for_agents,
    install_tool_binary,
    normalize_tool,
    resolve_launch_model,
)
from ucode.agents.args import has_explicit_model_arg
from ucode.managed_config import ManagedConfigResult
from ucode.ui import redirect_output_to_stderr


class TestModelArgumentParsing:
    @pytest.mark.parametrize(
        ("tool_args", "expected"),
        [
            ([], None),
            (["--model", "model-a"], "model-a"),
            (["-m", "model-a"], "model-a"),
            (["--model=model-a"], "model-a"),
            (["--model", "model-a", "--model=model-b"], "model-b"),
            (["--model", "model-a", "--", "--model", "model-b"], "model-a"),
            (["--", "--model", "model-a"], None),
            (["--model", "--other"], None),
        ],
    )
    def test_explicit_model_arg_value(self, tool_args, expected):
        assert explicit_model_arg_value(tool_args) == expected

    def test_has_explicit_model_arg_stops_at_harness_separator(self):
        assert has_explicit_model_arg(["--", "--model", "model-a"]) is False
        assert has_explicit_model_arg(["--model", "model-a", "--", "--model", "model-b"])


class TestToolSpecs:
    def test_all_tools_present(self):
        assert set(TOOL_SPECS) == {
            "codex",
            "claude",
            "gemini",
            "opencode",
            "kilo",
            "copilot",
            "pi",
            "antigravity",
        }

    def test_each_spec_has_required_keys(self):
        required = {"binary", "package", "display", "config_path", "backup_path"}
        for tool, spec in TOOL_SPECS.items():
            missing = required - set(spec)
            assert not missing, f"{tool} spec missing: {missing}"

    def test_default_tool_is_codex(self):
        assert DEFAULT_TOOL == "codex"


def test_launch_dispatches_invocation_options(monkeypatch):
    calls = []
    options = LaunchOptions(launch_smart_routing=True)
    monkeypatch.setattr(
        agents_mod.codex,
        "launch",
        lambda state, tool_args, *, options: calls.append((state, tool_args, options)),
    )

    agents_mod.launch("codex", {"workspace": "ws"}, ["prompt"], options=options)

    assert calls == [({"workspace": "ws"}, ["prompt"], options)]


@pytest.mark.parametrize(
    "tool", ["claude", "codex", "gemini", "opencode", "kilo", "copilot", "pi", "antigravity"]
)
def test_agent_dispatch_isolates_injected_summary_setting(monkeypatch, tool):
    flag = "CLAUDE_CODE_DISABLE_AGENT_PROGRESS_SUMMARIES"
    marker = "UCODE_CLAUDE_PROGRESS_SUMMARIES_ORIGINAL"
    monkeypatch.setenv(flag, "1")
    monkeypatch.setenv(marker, "null")
    seen = []
    monkeypatch.setattr(
        getattr(agents_mod, tool),
        "launch",
        lambda *_args, **_kwargs: seen.append((os.environ.get(flag), os.environ.get(marker))),
    )
    agents_mod.launch(tool, {}, [], options=LaunchOptions())
    assert seen == ([("1", "null")] if tool == "claude" else [(None, None)])
    assert os.environ[flag] == "1" and os.environ[marker] == "null"


class TestInstallAiToolsForAgents:
    def _capture(self, monkeypatch, *, managed=None):
        captured = {}
        monkeypatch.setattr(
            agents_mod,
            "install_ai_tools",
            lambda agents, profile: captured.update(agents=agents, profile=profile),
        )
        monkeypatch.setattr(
            agents_mod,
            "refresh_managed_config",
            lambda state, **_k: ManagedConfigResult(managed, False),
        )
        return captured

    def test_maps_supported_tools_and_drops_others(self, monkeypatch):
        captured = self._capture(monkeypatch)
        # Gemini and Pi aren't supported by `databricks aitools`, so they drop.
        install_databricks_ai_tools_for_agents(
            ["claude", "codex", "gemini", "pi"],
            {"profile": "prof", "databricks_ai_tools_enabled": True},
        )
        assert captured == {"agents": ["claude-code", "codex"], "profile": "prof"}

    def test_skipped_by_default(self, monkeypatch):
        captured = self._capture(monkeypatch)
        install_databricks_ai_tools_for_agents(["claude"], {"profile": "p"})
        assert captured == {}  # install_ai_tools never called

    def test_installed_when_enabled(self, monkeypatch):
        captured = self._capture(monkeypatch)
        install_databricks_ai_tools_for_agents(
            ["claude"], {"profile": "p", "databricks_ai_tools_enabled": True}
        )
        assert captured == {"agents": ["claude-code"], "profile": "p"}

    def test_skipped_when_disabled(self, monkeypatch):
        # `configure --disable-databricks-ai-tools` persists this False.
        captured = self._capture(monkeypatch)
        install_databricks_ai_tools_for_agents(
            ["claude"], {"profile": "p", "databricks_ai_tools_enabled": False}
        )
        assert captured == {}  # install_ai_tools never called

    def test_skipped_under_managed_config(self, monkeypatch):
        # An admin's managed config governs the workspace; skip even when enabled.
        captured = self._capture(monkeypatch, managed={"enabled_agents": {"claude": {}}})
        install_databricks_ai_tools_for_agents(
            ["claude"], {"profile": "p", "databricks_ai_tools_enabled": True}
        )
        assert captured == {}  # install_ai_tools never called

    def test_skipped_under_empty_managed_config(self, monkeypatch):
        # A published-but-empty config still means the admin defined one; a present
        # manifest (even {}) skips, while a truly absent config (None) does not.
        captured = self._capture(monkeypatch, managed={})
        install_databricks_ai_tools_for_agents(
            ["claude"], {"profile": "p", "databricks_ai_tools_enabled": True}
        )
        assert captured == {}  # install_ai_tools never called

    def test_forwards_force_refresh_to_managed_read(self, monkeypatch):
        # The gate forwards force_refresh so `ug configure --agent` (no prior refresh) reads fresh,
        # while the main configure path (already refreshed) reuses its read instead of re-fetching.
        seen: list[bool] = []
        monkeypatch.setattr(agents_mod, "install_ai_tools", lambda agents, profile: None)
        monkeypatch.setattr(
            agents_mod,
            "refresh_managed_config",
            lambda state, *, force_refresh=False: (
                seen.append(force_refresh) or ManagedConfigResult(None, False)
            ),
        )
        state = {"profile": "p", "databricks_ai_tools_enabled": True}
        install_databricks_ai_tools_for_agents(["claude"], state)
        install_databricks_ai_tools_for_agents(["claude"], state, force_refresh=True)
        assert seen == [False, True]


class TestConfigureWiresAiToolsInstall:
    """AI Tools install is a `ucode configure`-only step. `configure_selected_tools`
    (a configure-only chokepoint) triggers it; `configure_single_tool` does NOT,
    because the launch path auto-configures through it and must never install."""

    def _stub_configure(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            agents_mod, "configure_tool", lambda tool, state, model=None, **_kw: state
        )
        monkeypatch.setattr(agents_mod, "save_state", lambda state: None)
        monkeypatch.setattr(
            agents_mod,
            "install_ai_tools",
            lambda agents, profile: captured.update(agents=agents, profile=profile),
        )
        monkeypatch.setattr(
            agents_mod,
            "refresh_managed_config",
            lambda state, **_k: ManagedConfigResult(None, False),
        )
        return captured

    def test_configure_single_tool_does_not_install(self, monkeypatch):
        # Launch auto-configures through configure_single_tool, so it must not
        # install skills — that would put skill installation on the launch path.
        captured = self._stub_configure(monkeypatch)
        agents_mod.configure_single_tool("codex", {"codex_models": ["m"], "profile": "myprof"})
        assert captured == {}

    def test_managed_parent_skips_global_availability_and_writes_header(self, monkeypatch):
        state = {"workspace": "https://x.databricks.com"}
        monkeypatch.setattr(
            agents_mod,
            "check_gateway_endpoint",
            lambda *_a: pytest.fail("managed parent must not require global model availability"),
        )
        configure = MagicMock(return_value=state)
        monkeypatch.setattr(agents_mod, "configure_tool", configure)
        monkeypatch.setattr(agents_mod, "save_state", lambda _state: None)

        assert (
            agents_mod.configure_single_tool("claude", state, parent_schema="main.default") is state
        )

        configure.assert_called_once_with("claude", state, parent_schema="main.default")

    def test_explicit_relayed_provider_configures_relayed(self, monkeypatch):
        state = {"workspace": "https://x.databricks.com"}
        monkeypatch.setattr(
            agents_mod,
            "check_gateway_endpoint",
            lambda *_a: pytest.fail("a provider must not require global model availability"),
        )
        monkeypatch.setattr(agents_mod, "resolve_provider_models", lambda *_a: (None, None, True))
        configure = MagicMock(return_value=state)
        monkeypatch.setattr(agents_mod, "configure_tool", configure)
        monkeypatch.setattr(agents_mod, "save_state", lambda _state: None)

        agents_mod.configure_single_tool("claude", state, provider="main.default.relay")

        configure.assert_called_once_with(
            "claude", state, None, provider="main.default.relay", provider_models=None, relayed=True
        )

    def test_configure_selected_tools_records_failures_without_raising(self, monkeypatch):
        # The CLI fails a `--global` run once every agent and the MCP/skills setup have run, so the
        # dispatcher reports failures through `last_configured_tools` instead of raising.
        from ucode import managed_files

        def configure_one(tool, state, provider, **_kw):
            if tool == "claude":
                raise RuntimeError("needs a managed file")
            return state

        monkeypatch.setattr(agents_mod, "_configure_one", configure_one)
        monkeypatch.setattr(agents_mod, "save_state", lambda _state: None)
        managed_files.set_machine_wide_only(True)

        state = agents_mod.configure_selected_tools({}, ["claude", "codex"])

        assert state["last_configured_tools"] == ["codex"]
        assert state["available_tools"] == ["codex"]

    def test_configure_selected_tools_triggers_install(self, monkeypatch):
        captured = self._stub_configure(monkeypatch)
        agents_mod.configure_selected_tools(
            {"profile": "myprof", "databricks_ai_tools_enabled": True}, ["codex"]
        )
        assert captured == {"agents": ["codex"], "profile": "myprof"}

    def test_configure_selected_tools_skips_install_by_default(self, monkeypatch):
        captured = self._stub_configure(monkeypatch)
        agents_mod.configure_selected_tools({"profile": "myprof"}, ["codex"])
        assert captured == {}

    def test_configure_selected_tools_can_defer_install(self, monkeypatch):
        captured = self._stub_configure(monkeypatch)
        agents_mod.configure_selected_tools(
            {"profile": "myprof"}, ["codex"], install_ai_tools=False
        )
        assert captured == {}


class TestNormalizeTool:
    @pytest.mark.parametrize(
        "alias,expected",
        [
            ("codex", "codex"),
            ("claude", "claude"),
            ("claude-code", "claude"),
            ("gemini", "gemini"),
            ("gemini-cli", "gemini"),
            ("opencode", "opencode"),
            ("copilot", "copilot"),
            ("pi", "pi"),
            ("CODEX", "codex"),
            ("  Claude  ", "claude"),
        ],
    )
    def test_known_aliases(self, alias, expected):
        assert normalize_tool(alias) == expected

    def test_unknown_raises(self):
        with pytest.raises(RuntimeError, match="Unsupported"):
            normalize_tool("unknown-agent")


class TestCheckGatewayEndpoint:
    def test_claude_available_when_models_present(self):
        assert check_gateway_endpoint({"claude_models": {"sonnet": "s4"}}, "claude") is True

    def test_claude_unavailable_when_no_models(self):
        assert check_gateway_endpoint({"claude_models": {}}, "claude") is False
        assert check_gateway_endpoint({}, "claude") is False

    def test_codex_available(self):
        assert check_gateway_endpoint({"codex_models": ["model-a"]}, "codex") is True

    def test_gemini_available(self):
        assert check_gateway_endpoint({"gemini_models": ["gemini-2"]}, "gemini") is True

    def test_opencode_available(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"]}}
        assert check_gateway_endpoint(state, "opencode") is True

    def test_copilot_available_with_claude(self):
        state = {"claude_models": {"sonnet": "system.ai.claude-sonnet-4-6"}}
        assert check_gateway_endpoint(state, "copilot") is True

    def test_copilot_available_with_codex(self):
        assert check_gateway_endpoint({"codex_models": ["system.ai.gpt-5-4"]}, "copilot") is True

    def test_copilot_unavailable_with_only_gemini(self):
        # Gemini is intentionally excluded from Copilot.
        assert check_gateway_endpoint({"gemini_models": ["g"]}, "copilot") is False

    def test_copilot_unavailable_when_no_models(self):
        assert check_gateway_endpoint({}, "copilot") is False

    def test_pi_available_with_claude(self):
        assert check_gateway_endpoint({"claude_models": {"sonnet": "s4"}}, "pi") is True

    def test_pi_available_with_codex(self):
        assert check_gateway_endpoint({"codex_models": ["m"]}, "pi") is True

    def test_pi_available_with_gemini(self):
        assert check_gateway_endpoint({"gemini_models": ["gemini-2"]}, "pi") is True

    def test_pi_unavailable_when_no_models(self):
        assert check_gateway_endpoint({}, "pi") is False


class TestDefaultModelForTool:
    def test_codex_returns_none_without_a_configured_model(self):
        models = ["databricks-gpt-5", "databricks-gpt-5-5"]
        assert default_model_for_tool("codex", {"codex_models": models}) is None

    def test_codex_returns_none_when_no_models(self):
        assert default_model_for_tool("codex", {}) is None

    def test_claude_prefers_opus(self):
        state = {"claude_models": {"sonnet": "s4", "opus": "o4", "haiku": "h4"}}
        assert default_model_for_tool("claude", state) == "o4"

    def test_claude_falls_back_to_sonnet(self):
        state = {"claude_models": {"sonnet": "s4"}}
        assert default_model_for_tool("claude", state) == "s4"

    def test_claude_falls_back_to_haiku(self):
        state = {"claude_models": {"haiku": "h4"}}
        assert default_model_for_tool("claude", state) == "h4"

    def test_claude_returns_none_when_no_models(self):
        assert default_model_for_tool("claude", {}) is None

    def test_gemini_returns_first_model(self):
        state = {"gemini_models": ["gemini-2", "gemini-1"]}
        assert default_model_for_tool("gemini", state) == "gemini-2"

    def test_gemini_returns_none_when_no_models(self):
        assert default_model_for_tool("gemini", {}) is None

    def test_opencode_prefers_anthropic(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]}}
        assert default_model_for_tool("opencode", state) == "claude-sonnet"

    def test_opencode_falls_back_to_gemini(self):
        state = {"opencode_models": {"gemini": ["gemini-2"]}}
        assert default_model_for_tool("opencode", state) == "gemini-2"

    def test_pi_prefers_claude_opus(self):
        state = {"claude_models": {"opus": "o4", "sonnet": "s4"}, "codex_models": ["c"]}
        assert default_model_for_tool("pi", state) == "o4"

    def test_pi_falls_back_to_codex(self):
        state = {"claude_models": {}, "codex_models": ["c1"]}
        assert default_model_for_tool("pi", state) == "c1"

    def test_pi_falls_back_to_gemini(self):
        state = {"claude_models": {}, "codex_models": [], "gemini_models": ["gemini-2"]}
        assert default_model_for_tool("pi", state) == "gemini-2"

    def test_pi_returns_none_when_no_models(self):
        assert default_model_for_tool("pi", {}) is None


class TestResolveLaunchModel:
    def test_codex_default_model_used_when_no_explicit(self):
        state = {"codex_models": ["databricks-gpt-5"]}
        _, model = resolve_launch_model("codex", state, None)
        assert model is None

    def test_explicit_model_used_when_provided(self):
        _, model = resolve_launch_model("claude", {}, "my-model")
        assert model == "my-model"

    def test_default_model_used_when_no_explicit(self):
        state = {"claude_models": {"sonnet": "s4"}}
        _, model = resolve_launch_model("claude", state, None)
        assert model == "s4"

    def test_raises_when_no_models_available(self):
        with pytest.raises(RuntimeError, match="No models available"):
            resolve_launch_model("claude", {}, None)


class TestResolveProviderModels:
    _STATE = {"workspace": "https://ws.databricks.com", "profile": None}

    def _patch(self, monkeypatch, service, error):
        monkeypatch.setattr(agents_mod, "get_databricks_token", lambda w, p: "token")
        monkeypatch.setattr(
            agents_mod, "resolve_provider_service", lambda t, n, w, tok: (service, error)
        )

    def test_none_provider_returns_none(self):
        models, error, relayed = agents_mod.resolve_provider_models("claude", self._STATE, None)
        assert (models, error, relayed) == (None, None, False)

    def test_anthropic_pins_family_targets(self, monkeypatch):
        # An API-key Anthropic service pins its declared targets by family, so the client sends
        # exactly the ids the MPS allows rather than Claude Code's canonical names (which may not
        # match the declared targets → gateway 403 "not in the allowed models list").
        self._patch(
            monkeypatch,
            {
                "provider_type": "anthropic",
                "targets": ["claude-sonnet-5", "claude-haiku-4-5"],
                "target_api_types": {
                    "claude-sonnet-5": ("anthropic/v1/messages",),
                    "claude-haiku-4-5": ("anthropic/v1/messages",),
                },
            },
            None,
        )
        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.svc"
        )
        assert error is None
        assert models == {"sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"}
        assert relayed is False

    def test_anthropic_with_no_claude_targets_pins_nothing(self, monkeypatch):
        self._patch(
            monkeypatch,
            {"provider_type": "anthropic", "targets": [], "allow_all_targets": True},
            None,
        )
        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.empty"
        )
        assert (models, error, relayed) == (None, None, False)

    def test_relayed_allow_all_pins_nothing(self, monkeypatch):
        # allow_all relay declares no Claude targets: nothing pinned, still flagged relayed.
        self._patch(
            monkeypatch,
            {
                "provider_type": "anthropic",
                "targets": [],
                "relayed": True,
                "allow_all_targets": True,
            },
            None,
        )
        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.relayed"
        )
        assert error is None
        assert models is None
        assert relayed is True

    def test_relayed_anthropic_with_targets_pins_family(self, monkeypatch):
        # A curated relay maps its declared targets by family so --model can resolve against them.
        self._patch(
            monkeypatch,
            {
                "provider_type": "anthropic",
                "targets": ["claude-opus-4-8", "claude-haiku-4-5"],
                "target_api_types": {
                    "claude-opus-4-8": ("anthropic/v1/messages",),
                    "claude-haiku-4-5": ("anthropic/v1/messages",),
                },
                "relayed": True,
            },
            None,
        )
        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.relayed_ent"
        )
        assert error is None
        assert models == {"opus": "claude-opus-4-8", "haiku": "claude-haiku-4-5"}
        assert relayed is True

    def test_bedrock_returns_pinned_models(self, monkeypatch):
        service = {
            "provider_type": "amazon_bedrock",
            "targets": ["us.anthropic.claude-sonnet-4-6", "global.anthropic.claude-opus-4-8"],
            "target_api_types": {
                "us.anthropic.claude-sonnet-4-6": ("anthropic/v1/messages",),
                "global.anthropic.claude-opus-4-8": ("anthropic/v1/messages",),
            },
        }
        self._patch(monkeypatch, service, None)
        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.b.svc"
        )
        assert error is None
        assert relayed is False
        assert models == {
            "sonnet": "us.anthropic.claude-sonnet-4-6",
            "opus": "global.anthropic.claude-opus-4-8",
        }

    def test_bedrock_ignores_gpt_targets(self, monkeypatch):
        service = {
            "provider_type": "amazon_bedrock",
            "targets": [
                "global.anthropic.claude-opus-4-8",
                "openai.gpt-oss-120b-1:0",
            ],
            "target_api_types": {
                "global.anthropic.claude-opus-4-8": ("anthropic/v1/messages",),
                "openai.gpt-oss-120b-1:0": ("openai/v1/responses",),
            },
        }
        self._patch(monkeypatch, service, None)

        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.b.mixed"
        )

        assert error is None
        assert models == {"opus": "global.anthropic.claude-opus-4-8"}
        assert relayed is False

    def test_foundry_preserves_deployment_ids_and_filters_other_apis(self, monkeypatch):
        service = {
            "provider_type": "microsoft_foundry",
            "targets": ["team-claude-sonnet-5-5", "claude-sonnet-99", "gpt-5-nano"],
            "target_api_types": {
                "team-claude-sonnet-5-5": ("anthropic/v1/messages",),
                "claude-sonnet-99": ("openai/v1/responses",),
                "gpt-5-nano": ("openai/v1/responses",),
            },
        }
        self._patch(monkeypatch, service, None)

        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.foundry"
        )

        assert error is None
        assert models == {"sonnet": "team-claude-sonnet-5-5"}
        assert relayed is False

    @pytest.mark.parametrize("provider_type", ["openai", "azure_openai"])
    def test_translated_provider_pins_only_what_the_gateway_serves_on_messages(
        self, monkeypatch, provider_type
    ):
        service = {
            "provider_type": provider_type,
            "targets": ["gpt-5-nano", "gpt-5.4", "text-embedding-3-small"],
            "target_api_types": {
                "gpt-5-nano": ("openai/v1/chat/completions", "openai/v1/responses"),
                "gpt-5.4": ("openai/v1/responses",),
                "text-embedding-3-small": ("openai/v1/embeddings",),
            },
        }
        self._patch(monkeypatch, service, None)
        # Stands in for the gateway's Anthropic listing, which applies its model catalog.
        listings = []
        monkeypatch.setattr(
            db_mod,
            "messages_translated_served_models",
            lambda w, tok, name, **kw: listings.append(name) or (["gpt-5.4"], None),
        )

        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.gpt"
        )

        assert (models, error, relayed) == ({"default": "gpt-5.4"}, None, False)
        assert listings == ["main.a.gpt"]

    @pytest.mark.parametrize(
        ("service", "listing", "message"),
        [
            (
                {
                    "provider_type": "openai",
                    "targets": ["gpt-5.4"],
                    "target_api_types": {"gpt-5.4": ("openai/v1/responses",)},
                },
                ([], None),
                "The gateway doesn't serve Claude Code any model of 'main.a.gpt' yet. Pick another "
                "provider, or ask an admin to approve one of its models in the gateway's model "
                "catalog.",
            ),
            (
                {"provider_type": "azure_openai", "targets": [], "allow_all_targets": True},
                ([], None),
                "The gateway doesn't serve Claude Code any model of 'main.a.gpt' yet. Pick another "
                "provider, or ask an admin to approve one of its models in the gateway's model "
                "catalog.",
            ),
        ],
    )
    def test_translated_provider_the_gateway_serves_nothing_from_is_refused(
        self, monkeypatch, service, listing, message
    ):
        self._patch(monkeypatch, service, None)
        # Stands in for the gateway's Anthropic listing, which applies its model catalog.
        monkeypatch.setattr(db_mod, "messages_translated_served_models", lambda *a, **kw: listing)

        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.gpt"
        )

        assert (models, error, relayed) == (None, message, False)

    @pytest.mark.parametrize(
        ("service", "expected"),
        [
            (
                {
                    "provider_type": "openai",
                    "targets": ["gpt-5.4"],
                    "target_api_types": {"gpt-5.4": ("openai/v1/responses",)},
                },
                {"default": "gpt-5.4"},
            ),
            # Nothing declared to pin, so Claude Code launches unpinned.
            ({"provider_type": "openai", "targets": [], "allow_all_targets": True}, None),
        ],
    )
    def test_translated_provider_launches_with_a_warning_when_the_listing_fails(
        self, monkeypatch, capsys, service, expected
    ):
        self._patch(monkeypatch, service, None)
        # Stands in for the gateway's Anthropic listing, which applies its model catalog.
        monkeypatch.setattr(
            db_mod, "messages_translated_served_models", lambda *a, **kw: ([], "HTTP 503")
        )

        models, error, _ = agents_mod.resolve_provider_models("claude", self._STATE, "main.a.gpt")

        assert (models, error) == (expected, None)
        warning = " ".join(capsys.readouterr().out.split())
        assert "'main.a.gpt'" in warning and "HTTP 503" in warning

    def test_translated_provider_with_all_targets_pins_a_served_model(self, monkeypatch):
        service = {"provider_type": "azure_openai", "targets": [], "allow_all_targets": True}
        self._patch(monkeypatch, service, None)
        # Stands in for the gateway's Anthropic listing, which applies its model catalog.
        monkeypatch.setattr(
            db_mod, "messages_translated_served_models", lambda *a, **kw: (["gpt-5-nano"], None)
        )

        models, error, _ = agents_mod.resolve_provider_models("claude", self._STATE, "main.a.gpt")

        assert (models, error) == ({"default": "gpt-5-nano"}, None)

    def test_invalid_provider_returns_error(self, monkeypatch):
        self._patch(monkeypatch, None, "boom")
        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.x.svc"
        )
        assert models is None
        assert error == "boom"
        assert relayed is False

    @pytest.mark.parametrize(
        "provider_type",
        ["anthropic", "amazon_bedrock", "bedrock_mantle", "microsoft_foundry", "custom"],
    )
    @pytest.mark.parametrize("family_model", [None, "claude-sonnet-5-5"])
    def test_custom_messages_deployment_is_launch_default(
        self, monkeypatch, provider_type, family_model
    ):
        service = {
            "provider_type": provider_type,
            "targets": ["gpt-5.4", "team-coding", "backup-coding"],
            "target_api_types": {
                "gpt-5.4": ("openai/v1/responses",),
                "team-coding": ("anthropic/v1/messages",),
                "backup-coding": ("anthropic/v1/messages",),
            },
        }
        if family_model:
            service["targets"].append(family_model)
            service["target_api_types"][family_model] = ("anthropic/v1/messages",)
        self._patch(monkeypatch, service, None)

        models, error, relayed = agents_mod.resolve_provider_models(
            "claude", self._STATE, "main.a.custom"
        )

        assert error is None
        assert relayed is False
        assert models is not None
        assert db_mod.resolve_provider_launch_model(None, models) == (family_model or "team-coding")
        assert db_mod.resolve_provider_launch_model("backup-coding", models) == "backup-coding"

    @pytest.mark.parametrize("tool", ["gemini", "codex"])
    def test_non_claude_pins_no_family_map(self, monkeypatch, tool):
        # Only claude pins a per-family map; codex ignores it and gemini resolves its own
        # target, so a non-claude service must not be run through Claude-family logic.
        self._patch(
            monkeypatch,
            {"provider_type": "gemini_enterprise", "targets": ["gemini-3.5-flash"]},
            None,
        )
        models, error, relayed = agents_mod.resolve_provider_models(tool, self._STATE, "c.s.svc")
        assert (models, error, relayed) == (None, None, False)

    @pytest.mark.parametrize(
        "resolve",
        ["resolve_provider_models", "resolve_gemini_provider_model"],
        ids=["provider-models", "gemini-model"],
    )
    def test_custom_oauth_state_fetches_with_the_launch_profile(
        self, tmp_path, monkeypatch, resolve
    ):
        # A `--client-id` configure leaves the machine's credentials only in the custom-OAuth
        # profile, so the provider lookup must fetch with it, never the default one.
        log = install_profile_token_cli(monkeypatch, tmp_path, CUSTOM_OAUTH_PROFILE)
        tokens = []

        def service(tool, name, ws, token):
            tokens.append(token)
            return {"name": name, "targets": ["gemini-3.5-flash"]}, None

        monkeypatch.setattr(agents_mod, "resolve_provider_service", service)
        # Hermetic: never read the developer's real ~/.gemini/ucode.env.
        monkeypatch.setattr(agents_mod.gemini, "persisted_provider_model", lambda: None)
        state = custom_oauth_launch_state("https://ws.example.databricks.com")

        if resolve == "resolve_provider_models":
            result = agents_mod.resolve_provider_models("gemini", state, "c.s.svc")
            assert result == (None, None, False)
        else:
            model, error = agents_mod.resolve_gemini_provider_model(state, "c.s.g", None)
            assert (model, error) == ("gemini-3.5-flash", None)

        assert tokens == ["custom-token"]
        assert log.read_text().splitlines() == [
            "auth token --host https://ws.example.databricks.com "
            f"--profile {CUSTOM_OAUTH_PROFILE} --output json"
        ]


class TestAntigravityProviderModel:
    _STATE = {"workspace": "https://ws.databricks.com", "profile": None}
    _SERVICE = {
        "name": "c.s.bedrock",
        "provider_type": "amazon_bedrock",
        "targets": ["us.anthropic.claude-sonnet-4-6", "openai.gpt-oss-120b-1:0"],
        "target_api_types": {
            "us.anthropic.claude-sonnet-4-6": ("anthropic/v1/messages",),
            "openai.gpt-oss-120b-1:0": ("openai/v1/chat/completions",),
        },
    }

    def _resolve(self, explicit=None, service=None, state=None):
        return agents_mod.resolve_gemini_provider_model(
            state or self._STATE,
            "c.s.bedrock",
            explicit,
            service=service or self._SERVICE,
            tool="antigravity",
            pick_newest=True,
        )

    def test_picks_a_chat_model(self):
        assert self._resolve() == ("openai.gpt-oss-120b-1:0", None)

    def test_refuses_a_model_served_only_on_another_api(self):
        model, error = self._resolve("us.anthropic.claude-sonnet-4-6")

        assert model is None
        assert error.startswith(
            "Antigravity model 'us.anthropic.claude-sonnet-4-6' is not configured"
        )

    def test_refuses_a_service_with_no_chat_model(self):
        service = {**self._SERVICE, "targets": ["us.anthropic.claude-sonnet-4-6"]}

        model, error = self._resolve(service=service)

        assert model is None
        assert "has no models Antigravity CLI can use" in error

    def test_skips_a_persisted_model_it_cant_use(self):
        state = {**self._STATE, "antigravity_provider_model": "us.anthropic.claude-sonnet-4-6"}

        assert self._resolve(state=state) == ("openai.gpt-oss-120b-1:0", None)

    def test_allow_all_refuses_an_explicit_model_served_on_another_api(self):
        service = {**self._SERVICE, "allow_all_targets": True}

        model, error = self._resolve("us.anthropic.claude-sonnet-4-6", service=service)

        assert model is None
        assert error.startswith(
            "Antigravity model 'us.anthropic.claude-sonnet-4-6' is not configured"
        )

    def test_allow_all_with_no_usable_target_still_takes_an_explicit_chat_model(self):
        service = {
            **self._SERVICE,
            "targets": ["us.anthropic.claude-sonnet-4-6"],
            "allow_all_targets": True,
        }

        assert self._resolve("openai.gpt-oss-20b-1:0", service=service) == (
            "openai.gpt-oss-20b-1:0",
            None,
        )

    def test_gemini_enterprise_keeps_every_target(self):
        service = {
            "name": "c.s.g",
            "provider_type": "gemini_enterprise",
            "targets": ["gemini-3.5-flash", "gemini-3.8-flash"],
        }

        assert self._resolve(service=service) == ("gemini-3.8-flash", None)


class TestConfigureOneGeminiProvider:
    _STATE = {"workspace": "https://ws.databricks.com", "profile": None}

    def test_gemini_provider_resolves_target_before_configure(self, monkeypatch):
        # Regression: configuring gemini through a provider must resolve a target model rather
        # than passing model=None into configure_tool (whose gemini branch requires one).
        monkeypatch.setattr(
            agents_mod,
            "resolve_gemini_provider_model",
            lambda state, provider, model, **kw: (
                (captured.setdefault("pick_newest", kw.get("pick_newest")) and None)
                or ("gemini-3.5-flash", None)
            ),
        )
        captured = {}

        def _fake_configure_tool(tool, state, model=None, **kwargs):
            captured["tool"] = tool
            captured["model"] = model
            captured["provider"] = kwargs.get("provider")
            return state

        monkeypatch.setattr(agents_mod, "configure_tool", _fake_configure_tool)
        agents_mod._configure_one("gemini", self._STATE, "c.s.g")
        assert captured == {
            "pick_newest": True,
            "tool": "gemini",
            "model": "gemini-3.5-flash",
            "provider": "c.s.g",
        }

    def test_gemini_provider_resolution_error_raises(self, monkeypatch):
        monkeypatch.setattr(
            agents_mod,
            "resolve_gemini_provider_model",
            lambda state, provider, model, **kw: (None, "pick a model"),
        )
        with pytest.raises(RuntimeError, match="pick a model"):
            agents_mod._configure_one("gemini", self._STATE, "c.s.g")


class TestPersistedModelLocation:
    _STATE = {"workspace": "https://ws.databricks.com", "profile": None}

    def _capture(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            agents_mod,
            "configure_tool",
            lambda tool, state, model=None, **kw: calls.append((tool, kw)) or state,
        )
        monkeypatch.setattr(agents_mod, "save_state", lambda state: None)
        monkeypatch.setattr(agents_mod, "managed_write_batch", lambda *_a: nullcontext())
        return calls

    @pytest.mark.parametrize("tool", ["claude", "codex"])
    def test_configure_selected_tools_uses_saved_location(self, monkeypatch, tool):
        calls = self._capture(monkeypatch)
        state = {**self._STATE, "model_locations": {tool: "main.models"}}

        agents_mod.configure_selected_tools(state, [tool], install_ai_tools=False)

        assert calls == [(tool, {"parent_schema": "main.models"})]

    def test_saved_provider_wins_over_location(self, monkeypatch):
        calls = self._capture(monkeypatch)
        monkeypatch.setattr(
            agents_mod, "resolve_provider_models", lambda *_a: ({"opus": "x"}, None, False)
        )
        state = {
            **self._STATE,
            "provider_services": {"claude": "main.default.mps"},
            "model_locations": {"claude": "main.models"},
        }

        agents_mod.configure_selected_tools(state, ["claude"], install_ai_tools=False)

        assert calls[0][1]["provider"] == "main.default.mps"
        assert "parent_schema" not in calls[0][1]

    def test_explicit_provider_wins_over_saved_location(self, monkeypatch):
        calls = self._capture(monkeypatch)
        monkeypatch.setattr(
            agents_mod, "resolve_provider_models", lambda *_a: ({"opus": "x"}, None, False)
        )
        state = {**self._STATE, "model_locations": {"claude": "main.models"}}

        agents_mod.configure_selected_tools(
            state, ["claude"], install_ai_tools=False, providers={"claude": "main.default.mps"}
        )

        assert calls[0][1]["provider"] == "main.default.mps"
        assert "parent_schema" not in calls[0][1]

    def test_gemini_ignores_saved_location(self):
        state = {**self._STATE, "model_locations": {"gemini": "main.models"}}
        assert agents_mod._persisted_model_location("gemini", state, None) is None


class TestResolveGeminiProviderModel:
    _STATE = {"workspace": "https://ws.databricks.com", "profile": None}

    def _patch(self, monkeypatch, service, error=None, persisted=None):
        monkeypatch.setattr(agents_mod, "get_databricks_token", lambda w, p: "token")
        monkeypatch.setattr(
            agents_mod, "resolve_provider_service", lambda t, n, w, tok: (service, error)
        )
        # Hermetic: never read the developer's real ~/.gemini/ucode.env.
        monkeypatch.setattr(agents_mod.gemini, "persisted_provider_model", lambda: persisted)

    def test_sole_target_used_by_default(self, monkeypatch):
        self._patch(monkeypatch, {"name": "c.s.g", "targets": ["gemini-3.5-flash"]})
        model, error = agents_mod.resolve_gemini_provider_model(self._STATE, "c.s.g", None)
        assert (model, error) == ("gemini-3.5-flash", None)

    def test_explicit_model_not_a_target_errors(self, monkeypatch):
        self._patch(monkeypatch, {"name": "c.s.g", "targets": ["gemini-3.5-flash"]})
        model, error = agents_mod.resolve_gemini_provider_model(self._STATE, "c.s.g", "gpt-5")
        assert model is None
        assert "is not a target" in error

    def test_persisted_target_reused_for_multi_target(self, monkeypatch):
        # A bare relaunch (no --model) of a multi-target service reuses the pinned model.
        self._patch(
            monkeypatch,
            {"name": "c.s.g", "targets": ["gemini-3.5-flash", "gemini-3.5-pro"]},
            persisted="gemini-3.5-pro",
        )
        model, error = agents_mod.resolve_gemini_provider_model(self._STATE, "c.s.g", None)
        assert (model, error) == ("gemini-3.5-pro", None)

    def test_allow_all_service_accepts_any_named_model(self, monkeypatch):
        # An allow-all service declares few targets but serves its provider's whole catalog.
        self._patch(
            monkeypatch,
            {"name": "c.s.g", "targets": ["gemini-4-carbon"], "allow_all_targets": True},
        )
        model, error = agents_mod.resolve_gemini_provider_model(
            self._STATE, "c.s.g", "gemini-4-argon"
        )
        assert (model, error) == ("gemini-4-argon", None)

    def test_allow_all_service_reuses_a_pinned_model_it_does_not_declare(self, monkeypatch):
        self._patch(
            monkeypatch,
            {"name": "c.s.g", "targets": ["gemini-4-carbon"], "allow_all_targets": True},
            persisted="gemini-3.8-flash",
        )
        model, _ = agents_mod.resolve_gemini_provider_model(self._STATE, "c.s.g", None)
        assert model == "gemini-3.8-flash"

    def test_allow_all_service_without_targets_asks_for_a_model(self, monkeypatch):
        self._patch(monkeypatch, {"name": "c.s.g", "targets": [], "allow_all_targets": True})
        model, error = agents_mod.resolve_gemini_provider_model(self._STATE, "c.s.g", None)
        assert model is None
        assert "pass --model" in error

    def test_configure_pins_the_newest_of_several_targets(self, monkeypatch):
        # Configure has no --model; a launch would still ask for one (below).
        self._patch(
            monkeypatch,
            {
                "name": "c.s.g",
                "targets": ["gemini-3.7-flash", "gemini-3.1-pro-preview", "gemini-4-argon"],
            },
            persisted=None,
        )
        model, error = agents_mod.resolve_gemini_provider_model(
            self._STATE, "c.s.g", None, pick_newest=True
        )
        assert (model, error) == ("gemini-4-argon", None)

    def test_configure_keeps_a_previously_pinned_target(self, monkeypatch):
        self._patch(
            monkeypatch,
            {"name": "c.s.g", "targets": ["gemini-4-argon", "gemini-3.8-flash"]},
            persisted="gemini-3.8-flash",
        )
        model, _ = agents_mod.resolve_gemini_provider_model(
            self._STATE, "c.s.g", None, pick_newest=True
        )
        assert model == "gemini-3.8-flash"

    def test_multi_target_without_choice_errors(self, monkeypatch):
        # Multiple targets, nothing pinned, no --model → ask the user to choose.
        self._patch(
            monkeypatch,
            {"name": "c.s.g", "targets": ["gemini-3.5-flash", "gemini-3.5-pro"]},
            persisted=None,
        )
        model, error = agents_mod.resolve_gemini_provider_model(self._STATE, "c.s.g", None)
        assert model is None
        assert "exposes several models" in error

    def test_stale_persisted_ignored_falls_back_to_sole(self, monkeypatch):
        # A pinned model that is no longer a target (e.g. after switching services) is ignored.
        self._patch(
            monkeypatch,
            {"name": "c.s.g", "targets": ["gemini-3.5-flash"]},
            persisted="gemini-3.5-pro",
        )
        model, error = agents_mod.resolve_gemini_provider_model(self._STATE, "c.s.g", None)
        assert (model, error) == ("gemini-3.5-flash", None)

    def test_prefetched_service_skips_lookup(self, monkeypatch):
        # Passing a service dict must not trigger a token fetch or control-plane lookup.
        def _boom(*a, **k):  # pragma: no cover - must never run
            raise AssertionError("should not fetch when service is provided")

        monkeypatch.setattr(agents_mod, "get_databricks_token", _boom)
        monkeypatch.setattr(agents_mod, "resolve_provider_service", _boom)
        monkeypatch.setattr(agents_mod.gemini, "persisted_provider_model", lambda: None)
        model, error = agents_mod.resolve_gemini_provider_model(
            self._STATE, "c.s.g", None, service={"name": "c.s.g", "targets": ["gemini-3.5-flash"]}
        )
        assert (model, error) == ("gemini-3.5-flash", None)


class TestBootstrapStdout:
    @pytest.mark.parametrize("tool", ["claude", "codex"])
    @pytest.mark.parametrize("installed", [False, True], ids=["install", "upgrade"])
    @pytest.mark.parametrize("child_owns_stdout", [False, True], ids=["interactive", "protocol"])
    @pytest.mark.parametrize("failure", [None, "databricks", "agent"])
    def test_setup_children_respect_stdout_ownership(
        self, monkeypatch, capfd, tool, installed, child_owns_stdout, failure
    ):
        """Real subprocess streams exercise simulated installers and native handoff."""
        available = {"databricks": installed, tool: installed}
        updated = set()
        commands = []

        def which(binary):
            return (
                f"/tools/{binary}" if available.get(binary) or binary in {"npm", "brew"} else None
            )

        def run_dependency(command, **kwargs):
            commands.append(command)
            if command in (["databricks", "--version"], ["/tools/databricks", "--version"]):
                version = "1.17.0" if "databricks" in updated else "0.1.0"
                script = f"print('Databricks CLI v{version}')"
            else:
                dependency = "databricks" if command[0] == "brew" else "agent"
                returncode = int(failure == dependency)
                script = (
                    f"import sys; print('{dependency} setup stdout'); "
                    f"print('{dependency} setup stderr', file=sys.stderr); sys.exit({returncode})"
                )
                if returncode == 0:
                    binary = "databricks" if dependency == "databricks" else tool
                    available[binary] = True
                    updated.add(binary)
            kwargs["timeout"] = 10
            kwargs.setdefault("stdin", subprocess.DEVNULL)
            return subprocess.run([sys.executable, "-c", script], **kwargs)

        monkeypatch.setattr(agents_mod.shutil, "which", which)
        monkeypatch.setattr(
            db_mod,
            "_iter_databricks_executables",
            lambda: ["/tools/databricks"] if available["databricks"] else [],
        )
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(agents_mod, "_too_new_downgrade", lambda _tool: None)
        monkeypatch.setattr(
            agents_mod,
            "_minimum_version_error",
            lambda _tool: None if tool in updated else "must upgrade",
        )
        monkeypatch.setattr(agents_mod, "prompt_yes_no_default", lambda *_args, **_kwargs: True)
        monkeypatch.setattr(agents_mod.subprocess_cross_os, "run", run_dependency)

        with redirect_stdout(sys.stdout):
            if child_owns_stdout:
                redirect_output_to_stderr()
            with pytest.raises(RuntimeError) if failure else nullcontext():
                agents_mod.ensure_bootstrap_dependencies(tool)
                subprocess.run(
                    [sys.executable, "-c", 'print(\'{"result":"native output"}\')'],
                    stdin=subprocess.DEVNULL,
                    check=True,
                    timeout=10,
                )

        captured = capfd.readouterr()
        assert "databricks setup stderr" in captured.err
        assert not {"Databricks CLI v0.1.0", "Databricks CLI v1.17.0"}.intersection(
            (captured.out + captured.err).splitlines()
        )
        assert [
            "brew",
            "upgrade" if installed else "install",
            "databricks/tap/databricks",
        ] in commands
        if failure != "databricks":
            agent_command = (
                agents_mod._NATIVE_UPGRADE_COMMANDS[tool]
                if installed
                else ["npm", "install", "-g", TOOL_SPECS[tool]["package"]]
            )
            assert agent_command in commands
            assert "agent setup stderr" in captured.err
        if child_owns_stdout:
            # The native child's print emits "\r\n" on Windows; compare on logical lines.
            assert captured.out.replace("\r\n", "\n") == (
                "" if failure else '{"result":"native output"}\n'
            )
            assert "databricks setup stdout" in captured.err
            if failure != "databricks":
                assert "agent setup stdout" in captured.err
        else:
            assert "databricks setup stdout" in captured.out
            assert "setup stdout" not in captured.err
            if failure != "databricks":
                assert "agent setup stdout" in captured.out
            assert ('{"result":"native output"}' in captured.out) is (failure is None)


class TestInstallToolBinary:
    @staticmethod
    def _seed_codex_catalog_reference(catalog_ref: str | None = None):
        codex = agents_mod.codex
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        shared_path.parent.mkdir(parents=True, exist_ok=True)
        reference = catalog_ref or str(codex.CODEX_MODEL_CATALOG_PATH)
        shared_path.write_text(
            "model_catalog_json = " + json.dumps(reference) + "\n", encoding="utf-8"
        )
        return shared_path

    def test_non_strict_returns_false_when_npm_missing(self, monkeypatch):
        monkeypatch.setattr("ucode.agents.shutil.which", lambda _: None)

        assert install_tool_binary("opencode", strict=False) is False

    @pytest.mark.parametrize("strict", [False, True])
    def test_skip_installs_leaves_a_missing_agent_uninstalled(self, monkeypatch, strict, capsys):
        commands = []
        monkeypatch.setattr("ucode.agents.shutil.which", lambda _: None)
        monkeypatch.setattr(
            agents_mod.subprocess_cross_os, "run", lambda *a, **k: commands.append(a)
        )
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", True)

        assert install_tool_binary("opencode", strict=strict) is False

        assert commands == []
        assert "skip-installs skips installing OpenCode" in capsys.readouterr().out

    @staticmethod
    def _skip_installs_installed_agent(monkeypatch, *, minimum_error=None):
        """An installed agent under --skip-installs, with the minimum-version gate stubbed and
        every modification path refused. The too-new gate runs its agent's real checker."""
        commands = []
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: minimum_error)
        # Record every launch through the compatibility runner, and drop cached version reads,
        # so a subprocess that slips past the flag cannot hide behind a warm cache.
        agents_mod.agent_version.cache_clear()
        monkeypatch.setattr(
            agents_mod.subprocess_cross_os,
            "run",
            lambda args, **kwargs: commands.append(args) or subprocess.CompletedProcess(args, 0),
        )
        for prompt in ("prompt_yes_no", "prompt_yes_no_default"):

            def refuse(prompt, **_kwargs):
                raise AssertionError("should not prompt")

            monkeypatch.setattr(f"ucode.agents.{prompt}", refuse)
        monkeypatch.setattr(
            agents_mod,
            "_update_installed_tool_binary",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not update")),
        )
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", True)
        return commands

    def test_skip_installs_uses_an_installed_agent_without_updates(self, monkeypatch, capsys):
        commands = self._skip_installs_installed_agent(monkeypatch)

        assert install_tool_binary("claude") is True

        assert commands == []
        assert capsys.readouterr().out == ""

    def test_skip_installs_warns_for_a_too_old_agent_without_updating(self, monkeypatch, capsys):
        self._skip_installs_installed_agent(
            monkeypatch,
            minimum_error="ug requires Claude Code 2.1.300 or newer. "
            "Your current version is Claude Code 2.1.290.",
        )

        assert install_tool_binary("claude") is True

        # Rich wraps long warnings across lines; compare on flattened whitespace.
        out = " ".join(capsys.readouterr().out.split())
        assert "ug requires Claude Code 2.1.300 or newer" in out
        assert (
            "--skip-installs leaves Claude Code unchanged; an administrator must update it" in out
        )

    @staticmethod
    def _too_new_gemini(monkeypatch, version):
        """Gemini installed above its safe ceiling (0.45.0), read by the real checker."""
        from ucode.agents import gemini

        monkeypatch.setattr(gemini, "agent_version", lambda _binary, **_k: version)

    def test_skip_installs_warns_for_a_too_new_agent_without_downgrading(self, monkeypatch, capsys):
        self._too_new_gemini(monkeypatch, "0.46.0")
        commands = self._skip_installs_installed_agent(monkeypatch)

        assert install_tool_binary("gemini") is True

        assert commands == []
        out = " ".join(capsys.readouterr().out.split())
        assert (
            "Gemini CLI 0.46.0 is newer than the latest version known to work with the "
            "Databricks Unity Gateway" in out
        )
        assert "--skip-installs leaves it unchanged; an administrator must update it" in out

    def test_skip_installs_warns_for_a_too_new_agent_without_npm(self, monkeypatch, capsys):
        # The too-new warning reads the installed version alone: a machine above its agent's
        # ceiling warns even when npm is absent, and no npm lookup runs.
        self._too_new_gemini(monkeypatch, "0.46.0")
        self._skip_installs_installed_agent(monkeypatch)
        monkeypatch.setattr(
            agents_mod.shutil,
            "which",
            lambda binary: None if binary == "npm" else f"/usr/bin/{binary}",
        )
        monkeypatch.setattr(
            agents_mod.subprocess_cross_os,
            "run",
            lambda args, **_k: (_ for _ in ()).throw(AssertionError("should not run a subprocess")),
        )

        assert install_tool_binary("gemini") is True

        captured = capsys.readouterr()
        out = " ".join(captured.out.split())
        assert (
            "Gemini CLI 0.46.0 is newer than the latest version known to work with the "
            "Databricks Unity Gateway" in out
        )
        assert "--skip-installs leaves it unchanged; an administrator must update it" in out
        # No npm lookup ran for a downgrade target; its stderr notice never appears.
        assert "Cannot query published versions" not in captured.err

    def test_skip_installs_still_writes_settings_for_a_missing_agent(self, monkeypatch, capsys):
        # --skip-installs gates installation only: the settings file lands without the binary,
        # and the web-search MCP registration warns instead of failing on the missing CLI.
        from ucode.agents import claude
        from ucode.managed_config import ManagedConfigResult

        monkeypatch.setattr(agents_mod, "_skip_agent_installs", True)
        monkeypatch.setattr("ucode.agents.shutil.which", lambda _binary: None)
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda state, **_k: ManagedConfigResult(None, False)
        )

        def missing_cli(args, **kwargs):
            raise FileNotFoundError(args[0])

        monkeypatch.setattr(claude.subprocess_cross_os, "run", missing_cli)

        assert install_tool_binary("claude", strict=True) is False
        # Drop the install step's own warning so only the configure output is asserted below.
        capsys.readouterr()

        state = {"workspace": "https://w.com", "codex_models": ["databricks-gpt-5"]}
        agents_mod.configure_tool("claude", state, "databricks-claude-sonnet-4")

        settings = json.loads(claude.CLAUDE_SETTINGS_PATH.read_text(encoding="utf-8"))
        assert settings["env"]["ANTHROPIC_BASE_URL"]
        assert settings["env"]["ENABLE_PROMPT_CACHING_1H"] == "1"
        out = " ".join(capsys.readouterr().out.split())
        assert "Failed to add MCP server 'web_search' via claude CLI" in out
        assert "Web search will be unavailable; re-run `ug claude` to retry." in out

    @pytest.mark.parametrize(
        "install_error",
        [
            subprocess.CalledProcessError(1, ["npm"]),
            subprocess.TimeoutExpired(["npm"], 300),
            FileNotFoundError("npm"),
        ],
    )
    @pytest.mark.parametrize("strict", [False, True])
    def test_install_failure_is_reported(self, monkeypatch, install_error, strict):
        def fake_which(binary: str) -> str | None:
            if binary == "npm":
                return "/usr/bin/npm"
            return None

        def fake_run(*args, **kwargs):
            raise install_error

        monkeypatch.setattr("ucode.agents.shutil.which", fake_which)
        monkeypatch.setattr("ucode.agents.subprocess.run", fake_run)

        if strict:
            with pytest.raises(RuntimeError, match="Failed to install"):
                install_tool_binary("opencode", strict=True)
        else:
            assert install_tool_binary("opencode", strict=False) is False

    @pytest.mark.parametrize("required", [False, True], ids=["optional", "required"])
    def test_update_failure_labels_recovery_by_caller(
        self, monkeypatch, metrics_recorder, required
    ):
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: "must upgrade")
        monkeypatch.setattr("ucode.agents.prompt_yes_no_default", lambda prompt, *, default: True)

        # Fail only the external updater; exercise the actual upgrade policy and recorder.
        def fail_run(args, **kwargs):
            raise subprocess.CalledProcessError(1, args)

        monkeypatch.setattr(agents_mod.subprocess_cross_os, "run", fail_run)

        if required:
            with pytest.raises(RuntimeError, match="must upgrade"):
                install_tool_binary("claude")
        else:
            assert agents_mod.update_tool_binary("claude") is False

        [(count, labels)] = metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
        assert count == 1
        assert labels["operation"] == metrics.DEPENDENCY_INSTALL_OPERATION
        assert labels["continued_with_fallback"] is (not required)

    def test_existing_binary_does_not_prompt_for_optional_update(self, monkeypatch, capsys):
        calls: list[list[str]] = []

        def fake_which(binary: str) -> str | None:
            return f"/usr/bin/{binary}"

        def fake_run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr("ucode.agents.shutil.which", fake_which)
        monkeypatch.setattr("ucode.agents.subprocess.run", fake_run)
        monkeypatch.setattr(
            "ucode.agents.prompt_yes_no",
            lambda prompt: (_ for _ in ()).throw(AssertionError("should not prompt")),
        )
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: None)

        assert install_tool_binary("opencode", strict=False) is True
        assert calls == []
        assert "Updating OpenCode..." not in capsys.readouterr().out

    @pytest.mark.parametrize(
        ("tool", "command"),
        [
            ("claude", ["claude", "upgrade"]),
            ("codex", ["codex", "update"]),
        ],
    )
    def test_required_update_prompts_and_rechecks(self, monkeypatch, tool, command):
        calls = []
        prompts = []
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr(
            "ucode.agents.subprocess.run",
            lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0),
        )
        monkeypatch.setattr(
            "ucode.agents.prompt_yes_no_default",
            lambda prompt, *, default: prompts.append((prompt, default)) or True,
        )
        errors = iter(["must upgrade", None])
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: next(errors))

        assert install_tool_binary(tool) is True
        assert calls == [command]
        assert prompts == [(f"Upgrade {TOOL_SPECS[tool]['display']} if available?", True)]

    @pytest.mark.parametrize(
        ("tool", "command"),
        [
            ("claude", ["claude", "upgrade"]),
            ("codex", ["codex", "update"]),
        ],
    )
    def test_required_update_skips_prompt_when_auto_upgrade_set(self, monkeypatch, tool, command):
        calls = []
        monkeypatch.setenv("UG_AUTO_UPGRADE_AGENT", "1")
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr(
            "ucode.agents.subprocess.run",
            lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0),
        )
        monkeypatch.setattr(
            "ucode.agents.prompt_yes_no_default",
            lambda prompt, *, default: (_ for _ in ()).throw(AssertionError("should not prompt")),
        )
        errors = iter(["must upgrade", None])
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: next(errors))

        assert install_tool_binary(tool) is True
        assert calls == [command]

    def test_auto_upgrade_still_fails_when_upgrade_leaves_tool_below_floor(self, monkeypatch):
        monkeypatch.setenv("UG_AUTO_UPGRADE_AGENT", "1")
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr(
            "ucode.agents.subprocess.run",
            lambda args, **kwargs: subprocess.CompletedProcess(args, 0),
        )
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: "must upgrade")

        with pytest.raises(RuntimeError, match="must upgrade"):
            install_tool_binary("claude")

    @pytest.mark.parametrize(
        "catalog_ref",
        [None, "/user/isaac-app-model-catalog.json"],
        ids=["ug-catalog", "custom-catalog"],
    )
    def test_codex_update_detaches_only_ug_catalog_before_mutation(self, monkeypatch, catalog_ref):
        shared_path = self._seed_codex_catalog_reference(catalog_ref)
        calls = []

        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: None)

        def fake_run(args, **kwargs):
            calls.append(args)
            contents = shared_path.read_text(encoding="utf-8")
            if catalog_ref is None:
                assert "model_catalog_json" not in contents
            else:
                assert f'model_catalog_json = "{catalog_ref}"' in contents
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr("ucode.agents.subprocess.run", fake_run)

        assert agents_mod._update_installed_tool_binary("codex") is True
        assert calls == [["codex", "update"]]

    @pytest.mark.parametrize("installed", [False, True], ids=["install", "update"])
    def test_codex_install_or_update_failure_leaves_catalog_detached(self, monkeypatch, installed):
        shared_path = self._seed_codex_catalog_reference()

        monkeypatch.setattr(
            "ucode.agents.shutil.which",
            lambda binary: f"/usr/bin/{binary}" if installed or binary == "npm" else None,
        )
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: "must upgrade")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)

        def fail_run(args, **kwargs):
            assert "model_catalog_json" not in shared_path.read_text(encoding="utf-8")
            raise subprocess.CalledProcessError(1, args)

        monkeypatch.setattr("ucode.agents.subprocess.run", fail_run)

        if installed:
            assert agents_mod._update_installed_tool_binary("codex") is False
        else:
            assert install_tool_binary("codex", strict=False) is False
        assert "model_catalog_json" not in shared_path.read_text(encoding="utf-8")

    def test_catalog_detach_failure_blocks_codex_binary_mutation(self, monkeypatch):
        calls = []

        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr(
            agents_mod.codex,
            "detach_app_model_catalog",
            lambda: (_ for _ in ()).throw(RuntimeError("cannot detach catalog")),
        )
        monkeypatch.setattr(
            "ucode.agents.subprocess.run", lambda args, **kwargs: calls.append(args)
        )

        with pytest.raises(RuntimeError, match="cannot detach catalog"):
            agents_mod._update_installed_tool_binary("codex")
        assert calls == []

    def test_claude_update_does_not_detach_codex_catalog(self, monkeypatch):
        shared_path = self._seed_codex_catalog_reference()
        calls = []

        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: None)
        monkeypatch.setattr(
            "ucode.agents.subprocess.run",
            lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0),
        )

        assert agents_mod._update_installed_tool_binary("claude") is True
        assert calls == [["claude", "upgrade"]]
        assert "model_catalog_json" in shared_path.read_text(encoding="utf-8")

    @pytest.mark.parametrize("tool", ["claude", "codex"])
    def test_required_update_declined_blocks_launch(self, monkeypatch, tool):
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: "must upgrade")
        monkeypatch.setattr("ucode.agents.prompt_yes_no_default", lambda prompt, *, default: False)
        monkeypatch.setattr(
            "ucode.agents._update_installed_tool_binary",
            lambda _: pytest.fail("declined upgrade must not run"),
        )

        with pytest.raises(RuntimeError, match="must upgrade"):
            install_tool_binary(tool)

    def test_required_update_runs_without_prompt_for_npm_tools(self, monkeypatch):
        calls = []
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr(
            "ucode.agents.subprocess.run",
            lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0),
        )
        monkeypatch.setattr(
            "ucode.agents.prompt_yes_no_default",
            lambda *a, **k: pytest.fail("npm-tool upgrades must not prompt"),
        )
        errors = iter(["must upgrade", None])
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: next(errors))

        assert install_tool_binary("opencode") is True
        assert calls == [["npm", "install", "-g", "opencode-ai@1"]]

    @pytest.mark.parametrize("update_succeeds", [False, True])
    def test_required_update_must_clear_version_blocker(self, monkeypatch, update_succeeds):
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: "still too old")
        monkeypatch.setattr("ucode.agents.prompt_yes_no_default", lambda prompt, *, default: True)
        monkeypatch.setattr(
            "ucode.agents._update_installed_tool_binary",
            lambda _, **kwargs: update_succeeds,
        )

        with pytest.raises(RuntimeError, match="still too old"):
            install_tool_binary("claude")

    @pytest.mark.parametrize("tool", list(TOOL_SPECS))
    def test_compatible_tool_does_not_check_update_or_prompt(self, monkeypatch, tool):
        monkeypatch.setattr("ucode.agents.shutil.which", lambda binary: f"/usr/bin/{binary}")
        monkeypatch.setattr("ucode.agents._minimum_version_error", lambda _: None)
        monkeypatch.setattr("ucode.agents._too_new_downgrade", lambda _: None)
        monkeypatch.setattr(
            "ucode.agents.subprocess.run",
            lambda *a, **k: pytest.fail("compatible agents must not check or install updates"),
        )
        monkeypatch.setattr("ucode.agents.prompt_yes_no", lambda _: pytest.fail("must not prompt"))

        assert install_tool_binary(tool) is True

    def test_too_new_tool_warns_and_downgrades_on_confirm(self, monkeypatch, capsys):
        """An installed build past its supported ceiling is offered as a
        downgrade (to a pinned working version), not an upgrade."""
        calls: list[list[str]] = []
        prompt_calls: list[str] = []

        def fake_which(binary: str) -> str | None:
            return f"/usr/bin/{binary}"

        def fake_run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr("ucode.agents.shutil.which", fake_which)
        monkeypatch.setattr("ucode.agents.subprocess.run", fake_run)
        monkeypatch.setattr("ucode.agents.gemini.too_new_downgrade", lambda: ("0.45.0", "0.44.1"))
        monkeypatch.setattr(
            "ucode.agents.prompt_yes_no", lambda prompt: prompt_calls.append(prompt) or True
        )

        assert install_tool_binary("gemini", strict=False) is True
        assert prompt_calls == ["Downgrade Gemini CLI from 0.45.0 to 0.44.1?"]
        assert calls == [["npm", "install", "-g", "@google/gemini-cli@0.44.1"]]
        out = capsys.readouterr().out
        assert "newer than the latest version known to work" in out

    def test_too_new_tool_warns_but_keeps_version_on_decline(self, monkeypatch, capsys):
        calls: list[list[str]] = []

        def fake_which(binary: str) -> str | None:
            return f"/usr/bin/{binary}"

        def fake_run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr("ucode.agents.shutil.which", fake_which)
        monkeypatch.setattr("ucode.agents.subprocess.run", fake_run)
        monkeypatch.setattr("ucode.agents.gemini.too_new_downgrade", lambda: ("0.45.0", "0.44.1"))
        monkeypatch.setattr("ucode.agents.prompt_yes_no", lambda prompt: False)

        assert install_tool_binary("gemini", strict=False) is True
        assert calls == []
        assert "newer than the latest version known to work" in capsys.readouterr().out

    def test_ensure_tool_binary_available_raises_when_missing(self, monkeypatch):
        monkeypatch.setattr("ucode.agents.shutil.which", lambda _: None)

        with pytest.raises(RuntimeError, match="OpenCode is not installed"):
            ensure_tool_binary_available("opencode")


@pytest.mark.parametrize("tool", ["claude", "opencode", "copilot", "pi"])
def test_fable_only_workspace_has_a_default(tool):
    state = {
        "claude_models": {"fable": "system.ai.claude-fable-5"},
        "opencode_models": {"anthropic": ["system.ai.claude-fable-5"]},
    }
    assert check_gateway_endpoint(state, tool)
    assert default_model_for_tool(tool, state) == "system.ai.claude-fable-5"


@pytest.mark.parametrize("tool", ["copilot", "pi"])
def test_fable_does_not_displace_existing_default(tool):
    state = {
        "claude_models": {"fable": "system.ai.claude-fable-5"},
        "codex_models": ["system.ai.gpt-5-4"],
    }
    assert default_model_for_tool(tool, state) == "system.ai.gpt-5-4"


class TestConfigureSelectedTools:
    def test_groups_managed_permission_notice(self, monkeypatch):
        batches: list[list[str]] = []

        @contextmanager
        def capture_batch(displays):
            batches.append(displays)
            yield

        monkeypatch.setattr(agents_mod, "managed_write_batch", capture_batch)
        monkeypatch.setattr(
            agents_mod, "_configure_one", lambda tool, state, provider, **kwargs: state
        )
        monkeypatch.setattr(agents_mod, "save_state", lambda state: None)
        monkeypatch.setattr(agents_mod, "install_databricks_ai_tools_for_agents", lambda *_: None)

        configure_selected_tools({}, ["codex", "claude"])

        assert batches == [["Codex", "Claude Code"]]

    def test_merges_with_existing_available_tools(self, monkeypatch):
        """Configuring a new tool should not drop previously-configured tools
        from state['available_tools']."""
        monkeypatch.setattr(
            "ucode.agents.configure_tool", lambda tool, state, model=None, **_kw: state
        )
        monkeypatch.setattr("ucode.agents.save_state", lambda s: None)

        state = {
            "workspace": "https://x.databricks.com",
            "available_tools": ["codex", "claude"],
            "claude_models": {"sonnet": "s4"},
        }
        result = configure_selected_tools(state, ["claude"])
        assert set(result["available_tools"]) == {"codex", "claude"}

    def test_adds_new_tool_to_available_tools(self, monkeypatch):
        monkeypatch.setattr(
            "ucode.agents.configure_tool", lambda tool, state, model=None, **_kw: state
        )
        monkeypatch.setattr("ucode.agents.save_state", lambda s: None)

        state = {
            "workspace": "https://x.databricks.com",
            "available_tools": ["codex"],
            "claude_models": {"sonnet": "s4"},
        }
        result = configure_selected_tools(state, ["claude"])
        assert set(result["available_tools"]) == {"codex", "claude"}

    def test_empty_selection_preserves_existing(self, monkeypatch):
        monkeypatch.setattr(
            "ucode.agents.configure_tool", lambda tool, state, model=None, **_kw: state
        )
        monkeypatch.setattr("ucode.agents.save_state", lambda s: None)

        state = {"workspace": "https://x.databricks.com", "available_tools": ["codex"]}
        result = configure_selected_tools(state, [])
        assert result["available_tools"] == ["codex"]

    def test_one_tool_failing_warns_and_configures_the_rest(self, monkeypatch):
        warnings: list[str] = []
        installed: list[list[str]] = []

        def configure_one(tool, state, provider, **kwargs):
            if tool == "codex":
                raise RuntimeError("boom")
            return state

        monkeypatch.setattr(agents_mod, "_configure_one", configure_one)
        monkeypatch.setattr(agents_mod, "save_state", lambda s: None)
        monkeypatch.setattr(agents_mod, "print_warning", warnings.append)
        monkeypatch.setattr(
            agents_mod,
            "install_databricks_ai_tools_for_agents",
            lambda tools, _: installed.append(tools),
        )

        result = configure_selected_tools({"workspace": "w"}, ["codex", "claude"])

        # The broken agent is skipped, the healthy one still configures.
        assert result["available_tools"] == ["claude"]
        assert result["last_configured_tools"] == ["claude"]
        assert installed == [["claude"]]
        assert warnings == ["Could not configure Codex: boom. Continuing."]

    def test_all_tools_failing_does_not_raise(self, monkeypatch):
        monkeypatch.setattr(
            agents_mod,
            "_configure_one",
            lambda tool, state, provider, **kwargs: (_ for _ in ()).throw(RuntimeError("nope")),
        )
        monkeypatch.setattr(agents_mod, "save_state", lambda s: None)
        monkeypatch.setattr(agents_mod, "print_warning", lambda _: None)
        monkeypatch.setattr(agents_mod, "install_databricks_ai_tools_for_agents", lambda *_: None)

        state = {"workspace": "w", "available_tools": ["gemini"]}
        result = configure_selected_tools(state, ["codex", "claude"])

        # Nothing new configured; a previously-available tool is untouched.
        assert result["available_tools"] == ["gemini"]


class TestConfiguredPaths:
    def test_claude_reports_its_settings_file_home_abbreviated(self, tmp_path, monkeypatch):
        from pathlib import Path

        from ucode.agents import configured_paths
        from ucode.agents.claude import CLAUDE_SETTINGS_PATH

        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        paths = configured_paths("claude", {})
        assert paths == [
            str(CLAUDE_SETTINGS_PATH).replace(str(CLAUDE_SETTINGS_PATH.home()), "~", 1)
        ]
        assert paths[0].startswith(f"~{os.sep}")

    def test_appends_os_managed_file_recorded_in_state(self):
        from ucode.agents import configured_paths
        from ucode.agents.codex import CODEX_CONFIG_PATH

        state = {"managed_file_fingerprints": {"codex": {"path": "/etc/codex/managed_config.toml"}}}
        paths = configured_paths("codex", state)
        assert str(CODEX_CONFIG_PATH).replace(str(CODEX_CONFIG_PATH.home()), "~", 1) in paths
        assert "/etc/codex/managed_config.toml" in paths


class TestConfigureToolUserScope:
    @pytest.mark.parametrize(
        "tool,path_attr",
        [("claude", "_managed_settings_path"), ("codex", "codex_managed_config_path")],
    )
    @pytest.mark.parametrize("exists", [True, False])
    def test_managed_file_blocks_user_scope(self, monkeypatch, tmp_path, tool, path_attr, exists):
        managed = tmp_path / "managed"
        if exists:
            managed.write_text("x", encoding="utf-8")
        module = getattr(agents_mod, tool)
        monkeypatch.setattr(module, path_attr, lambda: managed)
        managed_files.set_config_scope("user")

        if exists:
            with pytest.raises(
                RuntimeError, match=r"--user.*managed settings exist.*without --user"
            ):
                agents_mod.refuse_user_scope_over_managed_files([tool])
        else:
            agents_mod.refuse_user_scope_over_managed_files([tool])

    def test_windows_codex_requirements_blocks_user_scope(self, monkeypatch, tmp_path):
        import ucode.codex_config as codex_config
        from ucode.os_compatibility import system_cross_os

        requirements = tmp_path / "OpenAI" / "Codex" / managed_files.CODEX_REQUIREMENTS_FILE
        requirements.parent.mkdir(parents=True)
        requirements.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        monkeypatch.setattr(codex_config, "current_os", lambda: managed_files.OS.WINDOWS)
        monkeypatch.setattr(system_cross_os, "windows_program_data_dir", lambda: tmp_path)
        monkeypatch.setattr(
            agents_mod.codex, "codex_managed_config_path", codex_config.codex_managed_config_path
        )
        managed_files.set_config_scope("user")
        with pytest.raises(RuntimeError, match="requirements.toml"):
            agents_mod.refuse_user_scope_over_managed_files(["codex"])

    @pytest.mark.parametrize(
        "machine_config,blocks",
        [
            ({"share": "disabled"}, False),
            ({"model": "databricks-anthropic/x"}, True),
            ({"provider": {"databricks-openai": {"options": {}}}}, True),
            ({"provider": {"other": {"options": {}}}}, False),
        ],
    )
    def test_kilo_machine_config_blocks_user_scope_only_over_gateway_keys(
        self, machine_config, blocks, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            managed_files.system_cross_os, "windows_program_data_dir", lambda: tmp_path
        )
        path = managed_files.kilo_system_config_path()
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(machine_config), encoding="utf-8")
        managed_files.set_config_scope("user")

        if blocks:
            with pytest.raises(RuntimeError, match=r"--user.*Kilo Code managed settings exist"):
                agents_mod.refuse_user_scope_over_managed_files(["kilo"])
        else:
            agents_mod.refuse_user_scope_over_managed_files(["kilo"])

    @pytest.mark.parametrize(
        "machine_config,blocks",
        [
            ({"share": "disabled"}, False),
            ({"model": "databricks-anthropic/x"}, True),
            ({"provider": {"databricks-openai": {"options": {}}}}, True),
            ({"provider": {"databricks-openai": {"whitelist": ["system.ai.gpt-5-5"]}}}, False),
            ({"providers": {"databricks-openai": {"settings": {}}}}, True),
            ({"provider": {"other": {"options": {}}}}, False),
        ],
    )
    def test_opencode_machine_config_blocks_user_scope_only_over_gateway_keys(
        self, machine_config, blocks, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            managed_files.system_cross_os, "windows_program_data_dir", lambda: tmp_path
        )
        path = managed_files.opencode_system_config_path()
        assert path is not None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(machine_config), encoding="utf-8")
        managed_files.set_config_scope("user")

        if blocks:
            with pytest.raises(RuntimeError, match=r"--user.*OpenCode managed settings exist"):
                agents_mod.refuse_user_scope_over_managed_files(["opencode"])
        else:
            agents_mod.refuse_user_scope_over_managed_files(["opencode"])

    def test_user_scope_note_names_kilo_and_opencode_native_config(self, capsys):
        managed_files.set_config_scope("user")
        managed = {
            "enabled_agents": {
                "kilo": {"kilo": {"managed_config": {"share": "disabled"}}},
                "opencode": {"opencode": {"managed_config": {"share": "disabled"}}},
            }
        }
        agents_mod.note_user_scope_over_managed_config(
            "https://ws.example.com", managed, tools=["kilo", "opencode"]
        )
        out = " ".join(capsys.readouterr().out.split())
        expected = ", ".join(agents_mod.TOOL_SPECS[t]["display"] for t in ("kilo", "opencode"))
        assert f"for {expected} (machine-wide only)" in out

    def test_user_scope_note_names_kilo_native_config(self, capsys):
        managed_files.set_config_scope("user")
        managed = {
            "enabled_agents": {
                "kilo": {"kilo": {"managed_config": {"share": "disabled"}}},
                "opencode": {"kilo": {"managed_config": {"share": "disabled"}}},
            }
        }
        agents_mod.note_user_scope_over_managed_config(
            "https://ws.example.com", managed, tools=["kilo", "opencode"]
        )
        out = " ".join(capsys.readouterr().out.split())
        assert f"for {agents_mod.TOOL_SPECS['kilo']['display']} (machine-wide only)" in out

    def test_managed_config_warns_in_user_scope(self, capsys):
        managed_files.set_config_scope("user")
        agents_mod.note_user_scope_over_managed_config(
            "https://ws.example.com", {"x": 1}, tools=["claude"]
        )
        out = " ".join(capsys.readouterr().out.split())
        assert "managed config published by https://ws.example.com" in out
        assert "user's settings only" in out
        assert "admin native settings" not in out
        assert "`ug configure --global`" in out

    def test_user_scope_note_names_admin_native_settings(self, capsys):
        managed_files.set_config_scope("user")
        managed = {
            "enabled_agents": {
                "claude": {"agent_native_settings": {"permissions": {"deny": ["WebSearch"]}}},
                "codex": {"codex": {"model_reasoning_effort": "high"}},
                "gemini": {"agent_native_settings": {"env": {"X": "1"}}},
            }
        }
        agents_mod.note_user_scope_over_managed_config(
            "https://ws.example.com", managed, tools=["claude", "codex", "gemini"]
        )
        out = " ".join(capsys.readouterr().out.split())
        # Only the writers' native carriers count: Claude's settings, Codex's codex variant —
        # never another agent's `agent_native_settings` or Codex's `claude_code` variant.
        assert "for Claude Code, Codex (machine-wide only)" in out

    def test_user_scope_note_names_only_configured_agents(self, capsys):
        managed_files.set_config_scope("user")
        managed = {
            "enabled_agents": {
                "claude": {"agent_native_settings": {"x": 1}},
                "codex": {"claude_code": {"managed_settings": {"x": 1}}},
            }
        }
        agents_mod.note_user_scope_over_managed_config(
            "https://ws.example.com", managed, tools=["codex"]
        )
        out = " ".join(capsys.readouterr().out.split())
        assert "applying the managed config published by" in out
        assert "admin native settings" not in out

    def test_user_scope_note_is_silent_under_published_marker(self, monkeypatch, capsys):
        monkeypatch.setattr(agents_mod, "published_agent_config_used", lambda: True)
        managed_files.set_config_scope("user")
        agents_mod.note_user_scope_over_managed_config("https://ws.example.com", {"x": 1}, tools=[])
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("scope", ["user", "global"])
    def test_no_managed_config_stays_silent(self, scope, capsys):
        managed_files.set_config_scope(scope)
        agents_mod.note_user_scope_over_managed_config("https://ws.example.com", None, tools=[])
        assert capsys.readouterr().out == ""

    def test_global_scope_does_not_note_managed_config(self, capsys):
        managed_files.set_config_scope("global")
        agents_mod.note_user_scope_over_managed_config("https://ws.example.com", {"x": 1}, tools=[])
        assert capsys.readouterr().out == ""

    def test_no_managed_path_is_not_checked(self, monkeypatch):
        monkeypatch.setattr(agents_mod.codex, "codex_managed_config_path", lambda: None)
        managed_files.set_config_scope("user")
        agents_mod.refuse_user_scope_over_managed_files(["codex"])

    def test_launch_does_not_refuse_over_managed_file(self, monkeypatch, tmp_path):
        managed = tmp_path / "managed"
        managed.write_text("x", encoding="utf-8")
        monkeypatch.setattr(agents_mod.claude, "_managed_settings_path", lambda: managed)
        written: list = []
        monkeypatch.setattr(
            agents_mod.claude,
            "write_tool_config",
            lambda state, *a, **kw: written.append(1) or state,
        )
        managed_files.set_config_scope("user")
        agents_mod.configure_tool("claude", {}, "m")
        assert written == [1]


class TestAntigravityDispatch:
    _STATE = {"workspace": "https://ws.databricks.com", "profile": None}

    @pytest.mark.parametrize("alias", ["antigravity", "agy", "Antigravity-CLI"])
    def test_aliases_normalize(self, alias):
        assert agents_mod.normalize_tool(alias) == "antigravity"

    def test_available_only_with_agent_capable_gemini_models(self):
        assert agents_mod.check_gateway_endpoint(
            {"gemini_models": ["system.ai.gemini-3-8-flash"]}, "antigravity"
        )
        assert not agents_mod.check_gateway_endpoint(
            {"gemini_models": ["system.ai.gemini-3-pro-image"]}, "antigravity"
        )

    def test_provider_configure_resolves_target_for_antigravity(self, monkeypatch):
        seen = {}

        def _resolve(state, provider, model, **kwargs):
            seen["tool"] = kwargs.get("tool")
            return "gemini-3.1-pro-preview", None

        monkeypatch.setattr(agents_mod, "resolve_gemini_provider_model", _resolve)
        captured = {}
        monkeypatch.setattr(
            agents_mod,
            "configure_tool",
            lambda tool, state, model=None, **kw: (
                captured.update(tool=tool, model=model, provider=kw.get("provider")) or state
            ),
        )

        agents_mod._configure_one("antigravity", dict(self._STATE), "c.s.g")

        assert seen["tool"] == "antigravity"
        assert captured == {
            "tool": "antigravity",
            "model": "gemini-3.1-pro-preview",
            "provider": "c.s.g",
        }

    def test_provider_model_reuses_antigravity_pinned_target(self, monkeypatch):
        monkeypatch.setattr(agents_mod, "get_databricks_token", lambda w, p: "token")
        looked_up = {}

        def _service(tool, name, workspace, token):
            looked_up["tool"] = tool
            return {"name": name, "targets": ["gemini-3.8-flash", "gemini-3.1-pro-preview"]}, None

        monkeypatch.setattr(agents_mod, "resolve_provider_service", _service)
        state = {**self._STATE, "antigravity_provider_model": "gemini-3.1-pro-preview"}

        model, error = agents_mod.resolve_gemini_provider_model(
            state, "c.s.g", None, tool="antigravity"
        )

        assert (model, error) == ("gemini-3.1-pro-preview", None)
        assert looked_up["tool"] == "antigravity"

    def test_configure_tool_writes_antigravity_config(self, monkeypatch):
        captured = {}
        monkeypatch.setattr(
            agents_mod.antigravity,
            "write_tool_config",
            lambda state, model, provider=None: (
                captured.update(model=model, provider=provider) or state
            ),
        )

        agents_mod.configure_tool("antigravity", dict(self._STATE), "system.ai.gemini-3-8-flash")

        assert captured == {"model": "system.ai.gemini-3-8-flash", "provider": None}

    def test_missing_binary_uses_native_installer_not_npm(self, monkeypatch):
        installed = []
        monkeypatch.setattr(agents_mod.shutil, "which", lambda b: None)
        monkeypatch.setattr(agents_mod.antigravity, "resolve_binary", lambda: None)

        def _install():
            installed.append(True)
            monkeypatch.setattr(
                agents_mod.antigravity, "resolve_binary", lambda: "/h/.local/bin/agy"
            )

        monkeypatch.setattr(agents_mod.antigravity, "install_binary", _install)
        run = MagicMock()
        monkeypatch.setattr(agents_mod.subprocess_cross_os, "run", run)

        assert agents_mod.install_tool_binary("antigravity") is True
        assert installed == [True]
        run.assert_not_called()

    def test_old_off_path_install_is_caught_and_upgraded_in_place(self, monkeypatch):
        # `~/.local/bin` is not on PATH: probing bare `agy` would read "unknown" and pass.
        installed = "/home/u/.local/bin/agy"
        versions = iter(["1.6.1", "1.6.4"])
        probed = []
        monkeypatch.setattr(agents_mod.shutil, "which", lambda b: None)
        monkeypatch.setattr(agents_mod.antigravity, "resolve_binary", lambda: installed)
        monkeypatch.setattr(
            agents_mod.antigravity,
            "agent_version",
            lambda binary: probed.append(binary) or next(versions),
        )
        monkeypatch.setenv(agents_mod.AUTO_UPGRADE_AGENT_ENV, "1")
        run = MagicMock()
        monkeypatch.setattr(agents_mod.subprocess_cross_os, "run", run)

        assert agents_mod.install_tool_binary("antigravity") is True

        assert run.call_args.args[0] == [installed, "update"]
        assert probed == [installed, installed]

    def test_native_installer_failure_is_actionable(self, monkeypatch):
        monkeypatch.setattr(agents_mod.shutil, "which", lambda b: None)
        monkeypatch.setattr(agents_mod.antigravity, "resolve_binary", lambda: None)

        def _fail():
            raise RuntimeError("no network")

        monkeypatch.setattr(agents_mod.antigravity, "install_binary", _fail)

        with pytest.raises(RuntimeError, match="Failed to install Antigravity CLI.*no network"):
            agents_mod.install_tool_binary("antigravity")
        assert agents_mod.install_tool_binary("antigravity", strict=False) is False

    def test_pinned_version_is_reported_as_unsupported(self, monkeypatch, capsys):
        monkeypatch.setattr(agents_mod.shutil, "which", lambda b: "/usr/bin/agy")

        assert agents_mod._update_installed_tool_binary("antigravity", version="1.2.15") is False
        assert "can't be installed at a specific version (1.2.15)" in capsys.readouterr().out

    def test_missing_binary_hint_names_installer(self, monkeypatch):
        monkeypatch.setattr(agents_mod.shutil, "which", lambda b: None)
        monkeypatch.setattr(agents_mod.antigravity, "resolve_binary", lambda: None)

        with pytest.raises(RuntimeError, match="antigravity.google/cli/install.sh"):
            agents_mod.ensure_tool_binary_available("antigravity")


class TestCopilotSeatRelayWarning:
    def test_failed_provider_lookup_with_stray_closing_tag_is_skipped_with_its_text(
        self, monkeypatch, capsys
    ):
        # Brackets in the lookup error must not turn a skipped relay into a failed launch.
        def lookup_fails(state, provider_service, **kwargs):
            raise RuntimeError("HTTP 500 [/x]")

        monkeypatch.setattr(agents_mod.copilot, "uses_seat_relay", lookup_fails)

        agents_mod.configure_copilot_seat_relay({}, provider="main.default.copilot")

        out = capsys.readouterr().out
        assert "Skipped ug's GitHub Copilot seat relay" in out
        assert "HTTP 500 [/x]" in out
