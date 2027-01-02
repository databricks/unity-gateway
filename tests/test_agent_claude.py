"""Tests for agents/claude.py."""

from __future__ import annotations

import copy
import json
import multiprocessing
import os
import re
import select
import shlex
import signal
import subprocess
import sys
import threading
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock

import pytest

from tests.conftest import (
    CUSTOM_OAUTH_PROFILE,
    custom_oauth_launch_state,
    install_profile_token_cli,
)
from ucode import databricks as db_mod
from ucode import gateway_proxy, launcher, managed_files
from ucode.agents import LaunchOptions, claude
from ucode.databricks import RelayLookup
from ucode.managed_config import normalize_managed_config
from ucode.managed_resolve import resolve_state
from ucode.smart_routing import claude_routing, v2
from ucode.state import (
    CLAUDE_RELAYED_FOR_MODEL_SERVICES_KEY,
    MANAGED_OVERLAY_KEY,
    desktop_uses_claude_subscription_relay,
)
from ucode.telemetry import client_platform


def _capture_claude_launch(calls: list[list[str]], argv: list[str]) -> None:
    """Snapshot temporary Windows settings before the mocked launcher returns."""
    captured = list(argv)
    if "--settings" in captured:
        index = captured.index("--settings") + 1
        if "ug-claude-settings-" in captured[index]:
            captured[index] = Path(captured[index]).read_text(encoding="utf-8")
    calls.append(captured)


WS = "https://example.databricks.com"
# A connection MCP proxy argv, used by the Claude MCP-registration helper tests.
# The leading element is the resolved `ug` binary path, so tests assert the tail.
GH_URL = f"{WS}/api/2.0/mcp/external/github"


def _proxy_argv() -> list[str]:
    from ucode.databricks import build_mcp_proxy_argv

    return build_mcp_proxy_argv(GH_URL, WS, "p")


def _managed_config_result(manifest: dict | None) -> SimpleNamespace:
    """A stand-in for `ManagedConfigResult` exposing only the `.manifest` attribute
    `write_tool_config` reads."""
    return SimpleNamespace(manifest=manifest)


def isolate_default_model_settings(monkeypatch, tmp_path) -> None:
    """Point every settings tier the default-model resolver reads at tmp_path, so the
    machine's real files never feed a test."""
    monkeypatch.setattr(
        claude, "_managed_settings_path", lambda: tmp_path / "managed-settings.json"
    )
    monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "user-settings.json")
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        claude,
        "managed_file_snapshots",
        lambda *_args: claude.ManagedFileSnapshots(None, None),
    )


# An admin's own picker in agent_native_config.claude_code.managed_settings: non-Claude rows
# plus a duplicate Fable (Experimental) row, none of which the default Claude catalog covers.
ADMIN_NATIVE_PICKER = {
    "replaceBuiltInOptions": True,
    "options": [
        {"model": "system.ai.claude-opus-4-8[1m]", "label": "Claude Opus 4.8"},
        {"model": "system.ai.glm-5-3[1m]", "label": "GLM 5.3"},
        {"model": "system.ai.kimi-k3", "label": "Kimi K3"},
        {"model": "system.ai.gemini-3-pro", "label": "Gemini 3 Pro"},
        {"model": "system.ai.gpt-5-5[1m]", "label": "GPT 5.5"},
        {"model": "system.ai.claude-fable-5-1", "label": "Fable (Experimental)"},
    ],
}

CLAUDE_FAMILY_DEFAULT_MODELS = {
    "default_opus_model": "system.ai.claude-opus-4-8",
    "default_sonnet_model": "system.ai.claude-sonnet-4-6",
    "default_haiku_model": "system.ai.claude-haiku-4-5",
    "default_fable_model": "system.ai.claude-fable-5-1",
}


def _picker_manifest(
    *, native_settings: dict | None = None, sources: list[str] | None = None
) -> dict:
    """A normalized Claude manifest with family defaults, an optional static list, and the
    admin's harness-native settings."""
    config: dict = {"default_models": dict(CLAUDE_FAMILY_DEFAULT_MODELS)}
    if sources is not None:
        config["models"] = {"sources": sources}
    if native_settings is not None:
        config["agent_native_config"] = {"claude_code": {"managed_settings": native_settings}}
    return normalize_managed_config(
        {
            "spec_version": 1,
            "default_agent": "CODING_AGENT_CLAUDE_CODE",
            "enabled_agents": [{"agent": "CODING_AGENT_CLAUDE_CODE", "config": config}],
        }
    )


@pytest.fixture(autouse=True)
def _avoid_real_managed_settings(monkeypatch):
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)


@pytest.fixture(autouse=True)
def _default_managed_config_present(monkeypatch):
    """`write_tool_config` now decides overwrite-vs-preserve itself by calling
    `refresh_managed_config`. Default every test to "managed present" (current-HEAD wholesale
    overwrite), matching pre-existing tests that don't care about this axis, so they need no
    per-test mock; tests exercising the unmanaged path override this explicitly."""
    monkeypatch.setattr(
        claude, "refresh_managed_config", lambda *a, **kw: _managed_config_result({"claude": {}})
    )


class TestClaudeSpec:
    def test_binary(self):
        assert claude.SPEC["binary"] == "claude"

    def test_package(self):
        assert claude.SPEC["package"] == "@anthropic-ai/claude-code"

    def test_display(self):
        assert claude.SPEC["display"] == "Claude Code"


class TestMinimumVersion:
    @pytest.mark.parametrize("version", ["2.1.323", "2.1.324", "3.0.0"])
    def test_supported_version(self, monkeypatch, version):
        monkeypatch.setattr(claude, "agent_version", lambda _binary: version)

        assert claude.minimum_version_error() is None

    def test_older_version_requires_update(self, monkeypatch):
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.1.322")

        assert claude.minimum_version_error() == (
            "ug requires Claude Code 2.1.323 or newer. Your current version is Claude Code 2.1.322."
        )

    def test_unknown_version_does_not_block(self, monkeypatch):
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "unknown")

        assert claude.minimum_version_error() is None


class TestRenderOverlay:
    def test_long_context_suffix_supports_major_only_claude_versions(self):
        assert claude._maybe_add_1m_suffix("system.ai.claude-sonnet-5") == (
            "system.ai.claude-sonnet-5[1m]"
        )

    def test_long_context_suffix_supports_gpt(self):
        assert claude._maybe_add_1m_suffix("system.ai.gpt-5-5") == ("system.ai.gpt-5-5[1m]")

    def test_does_not_set_anthropic_model_env(self):
        # We deliberately don't pin ANTHROPIC_MODEL: when set, Claude Code's
        # /model picker surfaces a duplicate catalog row on top of the family
        # alias from ANTHROPIC_DEFAULT_OPUS_MODEL. Default falls back to the
        # active family alias instead.
        overlay, _ = claude.render_overlay(
            WS, "databricks-claude-opus-4-7", claude_models={"opus": "databricks-claude-opus-4-7"}
        )
        assert "ANTHROPIC_MODEL" not in overlay["env"]

    def test_adds_1m_suffix_for_opus_4_6_and_later(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models={"opus": "databricks-claude-opus-4-7"}
        )
        assert overlay["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "databricks-claude-opus-4-7[1m]"

    def test_adds_1m_suffix_for_sonnet_4_6_and_later(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models={"sonnet": "databricks-claude-sonnet-4-7"}
        )
        assert (
            overlay["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "databricks-claude-sonnet-4-7[1m]"
        )

    def test_does_not_add_1m_suffix_for_haiku(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models={"haiku": "databricks-claude-haiku-4-6"}
        )
        assert overlay["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "databricks-claude-haiku-4-6"

    def test_does_not_duplicate_1m_suffix(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models={"opus": "databricks-claude-opus-4-7[1m]"}
        )
        assert overlay["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "databricks-claude-opus-4-7[1m]"

    def test_adds_1m_suffix_for_model_services_name(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models={"opus": "system.ai.claude-opus-4-8"}
        )
        assert overlay["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]"

    def test_no_1m_suffix_for_model_services_haiku(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models={"haiku": "system.ai.claude-haiku-4-6"}
        )
        assert overlay["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "system.ai.claude-haiku-4-6"

    def test_default_model_picker_catalog_adds_uc_long_context_suffixes(self):
        catalog = claude.default_model_picker_catalog(
            {
                "opus": "system.ai.claude-opus-4-8",
                "sonnet": "system.ai.claude-sonnet-4-6",
                "haiku": "system.ai.claude-haiku-4-5",
            }
        )

        assert catalog.model_ids == [
            "system.ai.claude-opus-4-8[1m]",
            "system.ai.claude-sonnet-4-6[1m]",
            "system.ai.claude-haiku-4-5",
        ]
        assert catalog.model_id_to_display_name == {
            "system.ai.claude-opus-4-8[1m]": "Claude Opus 4.8",
            "system.ai.claude-sonnet-4-6[1m]": "Claude Sonnet 4.6",
            "system.ai.claude-haiku-4-5": "Claude Haiku 4.5",
        }

    def test_mps_picker_renders_default_shortcuts_before_catalog_rows(self):
        provider = "main.default.anthropic-mps"
        sonnet = "anthropic.claude-sonnet-4-6"
        opus = "anthropic.claude-opus-4-8"
        fable = "anthropic.claude-fable-5-1"
        defaults = {"sonnet": sonnet, "haiku": sonnet, "fable": fable}
        catalog = claude.default_model_picker_catalog(
            defaults,
            provider=provider,
            discovered_catalog=db_mod.AnthropicModelCatalog(
                model_ids=[sonnet, opus],
                model_id_to_display_name={sonnet: "Gateway Sonnet", opus: "Gateway Opus"},
                model_id_to_description={sonnet: "Configured Sonnet", opus: "Discovered Opus"},
            ),
        )
        overlay, _ = claude.render_overlay(
            WS, None, provider=provider, provider_models=defaults, picker_catalog=catalog
        )

        assert overlay["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == sonnet
        assert overlay["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == sonnet
        assert overlay["modelPicker"] == {
            "replaceBuiltInOptions": True,
            "options": [
                {"model": "sonnet", "label": "Default Sonnet", "description": sonnet},
                {"model": "haiku", "label": "Default Haiku", "description": sonnet},
                {"model": "fable", "label": "Default Fable", "description": fable},
                {"model": sonnet, "label": "Gateway Sonnet", "description": "Configured Sonnet"},
                {"model": opus, "label": "Gateway Opus", "description": "Discovered Opus"},
            ],
        }

    @pytest.mark.parametrize(
        "configured_model", ["system.ai.claude-sonnet-5", "system.ai.claude-sonnet-5[1m]"]
    )
    def test_default_model_picker_catalog_keeps_launch_model_exact(self, configured_model):
        catalog = claude.default_model_picker_catalog(
            {
                "opus": "system.ai.claude-opus-4-8",
                "sonnet": configured_model,
            },
            launch_model="system.ai.claude-sonnet-5",
        )

        assert catalog.model_ids == [
            "system.ai.claude-opus-4-8[1m]",
            "system.ai.claude-sonnet-5",
        ]

    def test_custom_model_does_not_persist_model_selection(self):
        # Explicit model selection is launch-scoped and must not be written to settings.
        overlay, _ = claude.render_overlay(
            WS,
            "s4",
            claude_models={"opus": "system.ai.claude-opus-4-8", "sonnet": "system.ai.sonnet"},
            custom_model="main.aarushi.claude-opus-5",
        )
        env = overlay["env"]
        assert "ANTHROPIC_MODEL" not in env
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]"
        assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "system.ai.sonnet"
        assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" not in env
        # No [1m] suffix is appended to the custom id — it's passed through verbatim.
        assert "main.aarushi.claude-opus-5" not in env.values()

    def test_custom_model_does_not_persist_fable_selection(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models={}, custom_model="system.ai.claude-fable-5"
        )
        assert "ANTHROPIC_MODEL" not in overlay["env"]
        assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in overlay["env"]

    def test_sets_anthropic_base_url(self):
        overlay, _ = claude.render_overlay(WS, "s4")
        assert overlay["env"]["ANTHROPIC_BASE_URL"] == f"{WS}/ai-gateway/anthropic"

    def test_sets_custom_headers(self):
        overlay, _ = claude.render_overlay(WS, "s4")
        assert "x-databricks-use-coding-agent-mode" in overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]

    @pytest.mark.parametrize(
        "routing_flag", ["ENABLE_SMART_ROUTING_V2", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY"]
    )
    def test_routing_recipe_is_not_added_to_custom_headers(self, monkeypatch, routing_flag):
        monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "0")
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "0")
        monkeypatch.setenv(routing_flag, "1")
        overlay, _ = claude.render_overlay(WS, "s4")
        headers = overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert "Databricks-Smart-Router-Recipe" not in headers
        # Drop the recipe ug used to write while preserving other caller headers.
        merged = claude._merge_anthropic_custom_headers(
            "Databricks-Smart-Router-Recipe: old\nx-caller: keep", headers
        )
        assert "Databricks-Smart-Router-Recipe" not in merged
        assert "x-caller: keep" in merged

    def test_request_tags_header_added_when_env_set(self, monkeypatch):
        # A JSON value (commas + colons) must survive intact: ANTHROPIC_CUSTOM_HEADERS
        # is newline-delimited and split on the first colon, so the value is preserved.
        tags = '{"team":"infra","env":"prod"}'
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", tags)
        overlay, _ = claude.render_overlay(WS, "s4")
        headers = overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert f"Databricks-Ai-Gateway-Request-Tags: {tags}" in headers.splitlines()

    def test_request_tags_header_absent_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        overlay, _ = claude.render_overlay(WS, "s4")
        assert (
            "Databricks-Ai-Gateway-Request-Tags" not in overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        )

    def test_does_not_disable_experimental_betas(self):
        # Would suppress the beta header 1h prompt caching needs.
        overlay, _ = claude.render_overlay(WS, "s4")
        assert "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS" not in overlay["env"]

    def test_enables_prompt_caching_1h(self):
        overlay, _ = claude.render_overlay(WS, "s4")
        assert overlay["env"]["ENABLE_PROMPT_CACHING_1H"] == "1"

    def test_enables_tool_search(self):
        overlay, _ = claude.render_overlay(WS, "s4")
        assert overlay["env"]["ENABLE_TOOL_SEARCH"] == "true"

    # A Model Provider Service launch reaches only that service's targets. When none of them is a
    # Claude model, Claude Code's tool search has nothing it can use there.
    _OPEN_MODELS = ["example.open-model-a", "example.open-model-b"]

    def _provider_overlay(
        self, model_ids, *, provider_models=None, route_root_model=None, complete=True
    ):
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=model_ids,
            model_id_to_display_name={m: m for m in model_ids},
            complete=complete,
        )
        overlay, _ = claude.render_overlay(
            WS,
            None,
            provider="main.default.open-models",
            provider_models=provider_models,
            route_root_model=route_root_model,
            picker_catalog=catalog,
        )
        return overlay

    def test_provider_with_only_non_claude_models_turns_tool_search_off(self):
        overlay = self._provider_overlay(self._OPEN_MODELS, route_root_model=self._OPEN_MODELS[0])
        assert overlay["env"]["ENABLE_TOOL_SEARCH"] == "false"

    @pytest.mark.parametrize(
        ("model_ids", "route_root_model", "provider_models"),
        [
            # A Claude target among the provider's models.
            (_OPEN_MODELS + ["anthropic.claude-sonnet-4-6"], _OPEN_MODELS[0], None),
            # The session starts on a Claude model.
            (_OPEN_MODELS, "anthropic.claude-sonnet-4-6", None),
            # A pinned Claude family model.
            (_OPEN_MODELS, _OPEN_MODELS[0], {"haiku": "anthropic.claude-haiku-4-5"}),
            # A family shortcut row that isn't pinned falls back to Claude Code's own Claude model.
            (_OPEN_MODELS + ["haiku"], _OPEN_MODELS[0], None),
            # No catalog to judge by.
            ([], _OPEN_MODELS[0], None),
            # A deployment alias that names a Claude family but not "claude".
            (_OPEN_MODELS + ["prod-Sonnet-deployment"], _OPEN_MODELS[0], None),
        ],
        ids=[
            "claude-target",
            "claude-root",
            "claude-pin",
            "unpinned-shortcut",
            "no-catalog",
            "family-alias",
        ],
    )
    def test_provider_that_can_reach_claude_keeps_tool_search(
        self, model_ids, route_root_model, provider_models
    ):
        overlay = self._provider_overlay(
            model_ids, provider_models=provider_models, route_root_model=route_root_model
        )
        assert overlay["env"]["ENABLE_TOOL_SEARCH"] == "true"

    def test_provider_with_a_partial_catalog_keeps_tool_search(self):
        # A catalog with more pages than discovery read can hide a Claude model on a later page.
        overlay = self._provider_overlay(
            self._OPEN_MODELS, route_root_model=self._OPEN_MODELS[0], complete=False
        )
        assert overlay["env"]["ENABLE_TOOL_SEARCH"] == "true"

    def test_non_claude_picker_without_a_provider_keeps_tool_search(self):
        # Without a provider, Claude Code's own Claude models stay routable through the gateway.
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=self._OPEN_MODELS,
            model_id_to_display_name={m: m for m in self._OPEN_MODELS},
        )
        overlay, _ = claude.render_overlay(WS, None, picker_catalog=catalog)
        assert overlay["env"]["ENABLE_TOOL_SEARCH"] == "true"

    def test_enables_use_gateway(self):
        overlay, _ = claude.render_overlay(WS, "s4")
        assert overlay["env"]["CLAUDE_CODE_USE_GATEWAY"] == "1"

    @pytest.mark.parametrize("env_value", [None, "", "0", "true", "yes"])
    def test_gateway_model_discovery_disabled_unless_opted_in(self, monkeypatch, env_value):
        if env_value is not None:
            monkeypatch.setenv("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY", env_value)
        overlay, _ = claude.render_overlay(WS, "s4")
        assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in overlay["env"]

    def test_does_not_persist_gateway_model_discovery(self, monkeypatch):
        monkeypatch.setenv("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY", "1")
        overlay, _ = claude.render_overlay(WS, "s4")
        assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in overlay["env"]

    def test_smart_routing_does_not_persist_gateway_model_discovery(self, monkeypatch):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.delenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, raising=False)
        overlay, _ = claude.render_overlay(WS, "s4")
        assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in overlay["env"]

    def test_gateway_model_discovery_not_persisted_under_provider(self, monkeypatch):
        monkeypatch.setenv("ENABLE_CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY", "1")
        overlay, _ = claude.render_overlay(WS, "s4", provider="main.x.claude-svc")
        assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in overlay["env"]

    def test_gateway_model_discovery_setting_detects_stale_opt_in(self, monkeypatch):
        monkeypatch.delenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, raising=False)
        monkeypatch.setattr(
            claude,
            "read_json_safe",
            lambda path: {"env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"}},
        )

        assert claude.gateway_model_discovery_setting_is_absent() is False

    def test_sets_api_key_helper(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/my tools/{command}")
        overlay, _ = claude.render_overlay(WS, "s4")
        assert shlex.split(overlay["apiKeyHelper"]) == ["/my tools/ug", "auth-token", "--host", WS]

    def test_sets_custom_oauth_api_key_helper(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/opt/ug")
        monkeypatch.setattr(
            "ucode.os_compatibility.subprocess_cross_os.platform.system", lambda: "Linux"
        )
        overlay, _ = claude.render_overlay(
            WS,
            "s4",
            custom_oauth={
                "client_id": "custom-client",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "model-serving"],
            },
        )
        assert shlex.split(overlay["apiKeyHelper"]) == [
            "/opt/ug",
            "auth-token",
            "--host",
            WS,
            "--client-id",
            "custom-client",
            "--redirect-url",
            "http://localhost:8020/callback",
            "--scopes",
            "offline_access,model-serving",
        ]

    def test_saved_custom_oauth_profile_uses_minimal_api_key_helper(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.ug_binary", lambda: "/opt/ug")
        monkeypatch.setattr(
            "ucode.os_compatibility.subprocess_cross_os.platform.system", lambda: "Linux"
        )
        overlay, _ = claude.render_overlay(
            WS,
            "s4",
            custom_oauth={
                "client_id": "custom-client",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "model-serving"],
                "profile": "custom-profile",
            },
        )
        assert shlex.split(overlay["apiKeyHelper"]) == [
            "/opt/ug",
            "auth-token",
            "--host",
            WS,
            "--profile",
            "custom-profile",
        ]

    def test_relayed_omits_api_key_helper(self):
        # Claude Code's own subscription OAuth must own Authorization; an
        # apiKeyHelper would outrank it.
        overlay, _ = claude.render_overlay(
            WS,
            None,
            provider="c.s.mps",
            relayed=True,
            relayed_base_url="http://127.0.0.1:9",
        )
        assert "apiKeyHelper" not in overlay

    def test_relayed_points_base_url_at_proxy(self):
        overlay, _ = claude.render_overlay(
            WS,
            None,
            provider="c.s.mps",
            relayed=True,
            relayed_base_url="http://127.0.0.1:9",
        )
        assert overlay["env"]["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9"

    def test_relayed_sends_mps_header_but_not_swap_token(self):
        # The MPS header selects the service; the swap token is injected by the
        # proxy, never written into settings.
        overlay, _ = claude.render_overlay(
            WS,
            None,
            provider="c.s.mps",
            relayed=True,
            relayed_base_url="http://127.0.0.1:9",
        )
        headers = overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert "Databricks-Model-Provider-Service: c.s.mps" in headers
        assert "X-Databricks-AI-Gateway-Token" not in headers

    def test_model_overrides_when_all_provided(self):
        models = {
            "sonnet": "databricks-claude-sonnet-4-6",
            "opus": "databricks-claude-opus-4-7",
            "haiku": "databricks-claude-haiku-4-6",
        }
        overlay, _ = claude.render_overlay(WS, "s4", claude_models=models)
        env = overlay["env"]
        assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "databricks-claude-sonnet-4-6[1m]"
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "databricks-claude-opus-4-7[1m]"
        assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "databricks-claude-haiku-4-6"

    def test_model_overrides_partial(self):
        models = {"sonnet": "s4"}
        overlay, _ = claude.render_overlay(WS, "s4", claude_models=models)
        env = overlay["env"]
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL" in env
        assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in env

    def test_model_overrides_not_set_when_no_models(self):
        overlay, _ = claude.render_overlay(WS, "s4")
        env = overlay["env"]
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in env

    def test_fable_pinned_by_default_when_discovered(self):
        models = {"fable": "databricks-claude-fable-5", "opus": "databricks-claude-opus-4-8"}
        overlay, _ = claude.render_overlay(WS, "s4", claude_models=models)
        env = overlay["env"]
        assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "databricks-claude-fable-5"
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "databricks-claude-opus-4-8[1m]"

    def test_discovered_fable_uses_unsuffixed_model_id(self):
        models = {"fable": "system.ai.claude-fable-5"}
        overlay, _ = claude.render_overlay(WS, "s4", claude_models=models)
        env = overlay["env"]
        # Fable 5 is 1M-context by default, so no `[1m]` suffix is appended.
        assert env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "system.ai.claude-fable-5"

    def test_fable_not_pinned_when_not_discovered(self):
        models = {"opus": "databricks-claude-opus-4-8"}
        overlay, _ = claude.render_overlay(WS, "s4", claude_models=models)
        assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in overlay["env"]

    def test_fable_not_pinned_under_provider(self):
        # A Model Provider Service routes by header and pins no Databricks model.
        models = {"fable": "databricks-claude-fable-5"}
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models=models, provider="main.x.claude-svc"
        )
        assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in overlay["env"]

    def test_provider_adds_routing_header(self):
        overlay, _ = claude.render_overlay(WS, "s4", provider="main.aarushi.aarushi-claude")
        headers = overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert "Databricks-Model-Provider-Service: main.aarushi.aarushi-claude" in headers
        assert "Databricks-Model-Service-Parent-Schema" not in headers

    def test_provider_skips_model_pinning(self):
        models = {
            "opus": "databricks-claude-opus-4-7",
            "sonnet": "databricks-claude-sonnet-4-6",
            "haiku": "databricks-claude-haiku-4-6",
        }
        overlay, _ = claude.render_overlay(
            WS, "s4", claude_models=models, provider="main.aarushi.aarushi-claude"
        )
        env = overlay["env"]
        assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in env
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in env
        assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" not in env

    def test_no_provider_header_without_flag(self):
        overlay, _ = claude.render_overlay(WS, "s4")
        assert "Databricks-Model-Provider-Service" not in overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]

    def test_parent_adds_discovery_header(self):
        overlay, _ = claude.render_overlay(
            WS,
            "s4",
            claude_models={"sonnet": "system.ai.claude-sonnet-4-6"},
            parent_schema="main.default",
            static_models=["system.ai.claude-sonnet-4-6"],
        )
        headers = overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert "Databricks-Model-Service-Parent-Schema: main.default" in headers
        assert "Databricks-Model-Provider-Service" not in headers
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in overlay["env"]
        assert "availableModels" not in overlay

    def test_managed_http_headers_added(self):
        overlay, _ = claude.render_overlay(
            WS, "s4", managed_http_headers={"x-databricks-workspace": "eng-ml-inference"}
        )
        lines = overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert "x-databricks-workspace: eng-ml-inference" in lines
        # ucode's own headers are still emitted alongside the admin header.
        assert "x-databricks-use-coding-agent-mode: true" in lines

    def test_managed_http_headers_override_ucode_header_in_place(self, monkeypatch):
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
        overlay, _ = claude.render_overlay(
            WS, "s4", managed_http_headers={"User-Agent": "admin-agent/9"}
        )
        lines = overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        # Admin wins on a case-insensitive name collision, replacing ucode's line in its position.
        assert lines == [
            "x-databricks-use-coding-agent-mode: true",
            "User-Agent: admin-agent/9",
        ]

    def test_bedrock_provider_pins_model_ids(self):
        provider_models = {
            "opus": "global.anthropic.claude-opus-4-8",
            "sonnet": "us.anthropic.claude-sonnet-4-6",
            "haiku": "anthropic.claude-haiku-4-5",
        }
        overlay, _ = claude.render_overlay(
            WS,
            None,
            provider="main.bob.bedrock-svc",
            provider_models=provider_models,
        )
        env = overlay["env"]
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "global.anthropic.claude-opus-4-8"
        assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "us.anthropic.claude-sonnet-4-6"
        assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "anthropic.claude-haiku-4-5"
        # Bedrock ids are pinned verbatim — no `[1m]` suffix mangling.
        assert "[1m]" not in env["ANTHROPIC_DEFAULT_OPUS_MODEL"]
        assert (
            "Databricks-Model-Provider-Service: main.bob.bedrock-svc"
            in env["ANTHROPIC_CUSTOM_HEADERS"]
        )

    @pytest.mark.parametrize("explicit_model", [None, "backup-coding"])
    def test_custom_provider_default_preserves_explicit_model(self, explicit_model):
        overlay, _ = claude.render_overlay(
            WS,
            None,
            provider="main.default.custom",
            provider_models={"default": "team-coding"},
            route_root_model=explicit_model,
        )

        assert overlay["env"]["ANTHROPIC_MODEL"] == (explicit_model or "team-coding")
        assert not any(key.startswith("ANTHROPIC_DEFAULT_") for key in overlay["env"])

    def test_non_relayed_provider_pins_tier_via_anthropic_model(self):
        # A non-relayed api-key Anthropic MPS launched on a specific tier: the tier
        # rides ANTHROPIC_MODEL (route_root_model), the routing header selects the
        # service, and the gateway apiKeyHelper is still written (unlike relayed).
        overlay, _ = claude.render_overlay(
            WS,
            None,
            provider="main.mcao.anthropic-mps",
            route_root_model="claude-haiku-4-5",
        )
        env = overlay["env"]
        assert env["ANTHROPIC_MODEL"] == "claude-haiku-4-5"
        assert (
            "Databricks-Model-Provider-Service: main.mcao.anthropic-mps"
            in (env["ANTHROPIC_CUSTOM_HEADERS"])
        )
        assert "apiKeyHelper" in overlay

    def test_picker_labels_show_raw_routable_id(self):
        # We deliberately don't set the `_NAME` companion env vars. Showing the
        # raw `system.ai.…` / `databricks-…` id in the picker label tells users
        # exactly which gateway-routable model is behind each shortcut, which is
        # more useful than a friendly catalog label for Databricks routing.
        models = {
            "opus": "system.ai.claude-opus-4-8",
            "sonnet": "databricks-claude-sonnet-4-6",
            "haiku": "system.ai.claude-haiku-4-5",
        }
        overlay, _ = claude.render_overlay(WS, "s4", claude_models=models)
        env = overlay["env"]
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]"
        assert "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME" not in env
        assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "databricks-claude-sonnet-4-6[1m]"
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME" not in env
        assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "system.ai.claude-haiku-4-5"
        assert "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME" not in env

    def test_managed_keys_include_api_key_helper(self):
        _, keys = claude.render_overlay(WS, "s4")
        assert ["apiKeyHelper"] in keys

    def test_managed_keys_include_env_entries(self):
        _, keys = claude.render_overlay(WS, "s4")
        env_keys = [k for k in keys if len(k) == 2 and k[0] == "env"]
        assert len(env_keys) > 0

    def test_static_models_populates_picker(self):
        # Static models are written into the picker allow-list.
        static = ["system.ai.claude-opus-4-8", "system.ai.gpt-5-6-sol"]
        overlay, keys = claude.render_overlay(WS, "s4", static_models=static)
        assert "availableModels" not in overlay
        assert "enforceAvailableModels" not in overlay
        assert overlay["modelPicker"]["replaceBuiltInOptions"] is True
        assert len(overlay["modelPicker"]["options"]) == 2
        assert overlay["modelPicker"]["options"][0]["model"] == "system.ai.claude-opus-4-8"
        assert overlay["modelPicker"]["options"][0]["label"] == "Claude Opus 4.8"
        assert overlay["modelPicker"]["options"][1] == {
            "model": "system.ai.gpt-5-6-sol[1m]",
            "label": "GPT 5.6 Sol",
        }

    def test_static_models_keys_tracked(self):
        # The picker key is added to managed_keys so it's tracked in the managed file.
        static = ["system.ai.claude-opus-4-8"]
        _, keys = claude.render_overlay(WS, "s4", static_models=static)
        assert ["availableModels"] not in keys
        assert ["enforceAvailableModels"] not in keys
        assert ["modelPicker"] in keys

    def test_static_models_skipped_when_provider_set(self):
        # When routing through an MPS provider, static models are ignored.
        static = ["system.ai.claude-opus-4-8"]
        overlay, _ = claude.render_overlay(WS, "s4", provider="main.x.mps", static_models=static)
        assert "availableModels" not in overlay
        assert "modelPicker" not in overlay

    def test_static_models_skipped_when_relayed_through_a_provider(self):
        # A relayed Model Provider Service supplies the catalog; static models are ignored.
        static = ["system.ai.claude-opus-4-8"]
        overlay, _ = claude.render_overlay(
            WS,
            "s4",
            provider="main.default.anthropic",
            relayed=True,
            relayed_base_url="http://localhost:8000",
            static_models=static,
        )
        assert "availableModels" not in overlay
        assert "modelPicker" not in overlay

    @pytest.mark.parametrize("source", ["static", "discovered"])
    def test_picker_description_hides_gateway_prefix_without_changing_model(self, source):
        glm = "anthropic-aigw-77df06ae-system.ai.glm-5-3-flash"
        gpt = "anthropic-aigw-c442a48e-system.ai.gpt-6-1-sol"
        short_gpt = "anthropic-aigw-c442a48-system.ai.gpt-6-1-sol[1m]"
        plain = "system.ai.claude-haiku-5-5"
        models = [glm, gpt, short_gpt, plain]
        kwargs = (
            {"static_models": models}
            if source == "static"
            else {
                "picker_catalog": db_mod.AnthropicModelCatalog(
                    model_ids=models, model_id_to_display_name={}
                )
            }
        )

        overlay, _ = claude.render_overlay(WS, "s4", **kwargs)

        options = overlay["modelPicker"]["options"]
        assert [option["model"] for option in options] == [glm, f"{gpt}[1m]", short_gpt, plain]
        assert options[0]["description"] == "Managed by your organization (system.ai.glm-5-3-flash)"
        assert (
            options[1]["description"] == "Managed by your organization (system.ai.gpt-6-1-sol[1m])"
        )
        assert options[2]["description"] == options[1]["description"]
        assert "description" not in options[3]
        if source == "static":
            assert "availableModels" not in overlay
            assert all("behavesAs" not in option for option in options)

    def test_picker_preserves_explicit_description_for_gateway_alias(self):
        model = "anthropic-aigw-1234abcd-system.ai.claude-haiku-5-5"
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=[model],
            model_id_to_display_name={model: "Claude Haiku 5.5"},
            model_id_to_description={model: "For quick tasks"},
        )

        overlay, _ = claude.render_overlay(WS, "s4", picker_catalog=catalog)

        assert overlay["modelPicker"]["options"] == [
            {
                "model": model,
                "label": "Claude Haiku 5.5",
                "description": "For quick tasks",
                "behavesAs": "claude-haiku-5-5",
            }
        ]

    def test_static_models_kept_when_relayed_without_a_provider(self):
        # A static list naming a relay-backed model service launches relayed, and the admin's
        # list still owns the picker and allow-list.
        static = ["main.default.claude-anthropic-sonnet-5-5", "main.default.oss-large"]
        overlay, _ = claude.render_overlay(
            WS, "s4", relayed=True, relayed_base_url="http://localhost:8000", static_models=static
        )
        assert "availableModels" not in overlay
        assert overlay["modelPicker"]["replaceBuiltInOptions"] is True
        assert [opt["model"] for opt in overlay["modelPicker"]["options"]] == static
        assert "apiKeyHelper" not in overlay
        assert "Databricks-Model-Provider-Service" not in overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]

    def test_static_models_label_is_prettified(self):
        static = [
            "system.ai.claude-opus-4-8",
            "system.ai.glm-5-3",
            "system.ai.kimi-k3",
            "databricks-custom-model",
            "main.default.lilly-personal-anthropic.claude-haiku-5-5",
            "main.default.lilly-personal-anthropic.claude-opus-5-5",
            "main.default.lilly-personal-anthropic.claude-sonnet-5-5",
        ]
        overlay, _ = claude.render_overlay(WS, "s4", static_models=static)
        labels = [opt["label"] for opt in overlay["modelPicker"]["options"]]
        assert labels == [
            "Claude Opus 4.8",
            "GLM 5.3",
            "Kimi K3",
            "Databricks Custom Model",
            "Claude Haiku 5.5",
            "Claude Opus 5.5",
            "Claude Sonnet 5.5",
        ]
        assert "availableModels" not in overlay
        assert [opt["model"] for opt in overlay["modelPicker"]["options"]] == static


class TestStaticModelsNeedSubscriptionRelay:
    _STATE = {
        "workspace": WS,
        "claude_static_models": ["main.default.relayed", "main.default.oss", "system.ai.kimi"],
    }

    @pytest.fixture(autouse=True)
    def _no_managed_settings(self, monkeypatch):
        monkeypatch.setattr(claude, "_relay_blocking_managed_settings", lambda _state: [])

    def _relay_backed(
        self, monkeypatch, *, signed_in: bool = True, unknown: frozenset[str] = frozenset()
    ) -> list[str]:
        looked_up: list[str] = []
        monkeypatch.delenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_a, **_k: "token")

        def lookup(_ws, _token, model):
            looked_up.append(model)
            if model in unknown:
                return RelayLookup.UNKNOWN
            if model == "main.default.relayed" or model.startswith("main.default.relayed."):
                return RelayLookup.RELAYED
            return RelayLookup.NOT_RELAYED

        monkeypatch.setattr(claude, "model_service_relay_lookup", lookup)
        monkeypatch.setattr(claude, "_has_subscription_login", lambda: signed_in)
        return looked_up

    def test_hosted_only_lists_make_no_request(self, monkeypatch):
        monkeypatch.setattr(
            claude, "get_databricks_token", lambda *_a, **_k: pytest.fail("no lookup needed")
        )
        state = {"workspace": WS, "claude_static_models": ["system.ai.claude-sonnet-5-5"]}
        assert not claude.static_models_need_subscription_relay(state)
        assert not claude.static_models_need_subscription_relay({"workspace": WS})

    @pytest.mark.parametrize(
        "relay_model", ["main.default.relayed", "main.default.relayed.claude-haiku-4-5"]
    )
    def test_signed_in_user_launches_relayed(self, monkeypatch, capsys, relay_model):
        looked_up = self._relay_backed(monkeypatch)
        state = {**self._STATE, "claude_static_models": [relay_model, "main.default.oss"]}
        assert claude.static_models_need_subscription_relay(state, configuring=True)
        assert looked_up == [relay_model, "main.default.oss"]
        assert "claude auth login" not in capsys.readouterr().out

    def test_user_without_a_subscription_login_keeps_gateway_auth(self, monkeypatch, capsys):
        # The list is shared, so a user who isn't signed in keeps the rest of it rather than
        # being sent to a browser login; configure names only the relay-backed service.
        self._relay_backed(monkeypatch, signed_in=False)
        assert not claude.static_models_need_subscription_relay(dict(self._STATE), configuring=True)
        out = capsys.readouterr().out
        assert "claude auth login" in out
        assert "main.default.relayed" in out
        assert "main.default.oss" not in out

    def test_sign_in_note_is_shown_only_on_configure(self, monkeypatch, capsys):
        self._relay_backed(monkeypatch, signed_in=False)
        assert not claude.static_models_need_subscription_relay(dict(self._STATE))
        assert "claude auth login" not in capsys.readouterr().out

    def test_oauth_token_env_counts_as_signed_in(self, monkeypatch):
        self._relay_backed(monkeypatch, signed_in=False)
        monkeypatch.setenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "sk-ant-oat01-test")
        monkeypatch.setattr(
            claude, "_has_subscription_login", lambda: pytest.fail("env token is enough")
        )
        assert claude.static_models_need_subscription_relay(dict(self._STATE))

    def test_managed_auth_keeps_gateway_auth_instead_of_blocking(self, monkeypatch, capsys):
        # ug's own managed apiKeyHelper (or an enterprise one) would make the relayed write fail,
        # so the user stays on gateway auth with the way out named.
        self._relay_backed(monkeypatch)
        monkeypatch.setattr(
            claude, "_relay_blocking_managed_settings", lambda _state: ["apiKeyHelper"]
        )
        assert not claude.static_models_need_subscription_relay(dict(self._STATE), configuring=True)
        out = capsys.readouterr().out
        assert "apiKeyHelper" in out
        assert "ug revert" in out

    def test_configure_saves_the_result_and_launch_reuses_it(self, monkeypatch):
        looked_up = self._relay_backed(monkeypatch)
        state = dict(self._STATE)
        assert claude.static_models_need_subscription_relay(state, configuring=True)
        assert state[claude.CLAUDE_RELAY_DETECTION_KEY]["relay_backed"] == ["main.default.relayed"]
        looked_up.clear()
        assert claude.static_models_need_subscription_relay(state)
        assert looked_up == []

    def test_launch_looks_up_again_when_the_list_changes_or_the_result_is_old(self, monkeypatch):
        looked_up = self._relay_backed(monkeypatch)
        state = dict(self._STATE)
        claude.static_models_need_subscription_relay(state, configuring=True)
        changed = {**state, "claude_static_models": ["main.default.relayed"]}
        looked_up.clear()
        claude.static_models_need_subscription_relay(changed)
        assert looked_up == ["main.default.relayed"]

        state[claude.CLAUDE_RELAY_DETECTION_KEY]["checked_at"] -= (
            claude._RELAY_DETECTION_REUSE_S + 1
        )
        looked_up.clear()
        claude.static_models_need_subscription_relay(state)
        assert looked_up == ["main.default.relayed", "main.default.oss"]

    def test_failed_lookup_warns_and_isnt_saved(self, monkeypatch, capsys):
        self._relay_backed(monkeypatch, unknown=frozenset({"main.default.relayed"}))
        state = dict(self._STATE)
        assert not claude.static_models_need_subscription_relay(state)
        assert "Couldn't check whether main.default.relayed" in capsys.readouterr().out
        assert claude.CLAUDE_RELAY_DETECTION_KEY not in state

    @pytest.mark.parametrize("signed_in", [True, False])
    def test_global_configure_keeps_gateway_auth(self, monkeypatch, signed_in):
        # `ug configure --global` can't write a relay, so a signed-in administrator mustn't turn
        # the machine-wide (and MDM) setup relayed.
        self._relay_backed(monkeypatch, signed_in=signed_in)
        monkeypatch.setattr(
            claude, "get_databricks_token", lambda *_a, **_k: pytest.fail("no lookup needed")
        )
        managed_files.set_machine_wide_only(True)
        try:
            assert not claude.static_models_need_subscription_relay(
                dict(self._STATE), configuring=True
            )
        finally:
            managed_files.set_machine_wide_only(False)

    def test_no_relay_backed_service_skips_the_login_check(self, monkeypatch):
        self._relay_backed(monkeypatch)
        monkeypatch.setattr(
            claude, "model_service_relay_lookup", lambda *_a: RelayLookup.NOT_RELAYED
        )
        monkeypatch.setattr(
            claude, "_has_subscription_login", lambda: pytest.fail("no login check needed")
        )
        assert not claude.static_models_need_subscription_relay(dict(self._STATE))

    def test_auth_failure_keeps_gateway_auth(self, monkeypatch):
        def fail(*_a, **_k):
            raise RuntimeError("expired")

        monkeypatch.setattr(claude, "get_databricks_token", fail)
        state = {"workspace": WS, "claude_static_models": ["main.default.sonnet"]}
        assert not claude.static_models_need_subscription_relay(state)

    def test_detection_fetches_with_the_launch_profile(self, tmp_path, monkeypatch):
        # A `--client-id` configure leaves the machine's credentials only in the custom-OAuth
        # profile, so the relay lookup must authenticate with it, never the default one.
        log = install_profile_token_cli(monkeypatch, tmp_path, CUSTOM_OAUTH_PROFILE)
        tokens = []

        def lookup(_ws, token, _model):
            tokens.append(token)
            return RelayLookup.NOT_RELAYED

        monkeypatch.setattr(claude, "model_service_relay_lookup", lookup)

        relay_backed = claude._detect_relay_backed_services(
            custom_oauth_launch_state(WS), ["main.default.sonnet"]
        )

        assert relay_backed == []
        assert tokens == ["custom-token"]
        assert log.read_text().splitlines() == [
            f"auth token --host {WS} --profile {CUSTOM_OAUTH_PROFILE} --output json"
        ]


class TestRelayBlockingManagedSettings:
    @pytest.mark.parametrize("provider", [None, "catalog.schema.foreign"])
    def test_static_model_uses_the_matching_managed_relay(self, monkeypatch, tmp_path, provider):
        path = tmp_path / "managed-settings.json"
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)
        monkeypatch.setattr(claude, "machine_managed_file_is_trusted", lambda p: p == path)
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: False)
        monkeypatch.setenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "fixture-subscription")
        state = {
            "workspace": WS,
            "claude_static_models": ["main.default.relayed"],
            "claude_http_headers": {"X-Team": "engineering"},
        }
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "fixture")
        monkeypatch.setattr(
            claude, "model_service_relay_lookup", lambda *_args: RelayLookup.RELAYED
        )
        settings, _ = claude.render_overlay(
            WS,
            None,
            provider=provider,
            relayed=True,
            relayed_base_url=claude.CLAUDE_RELAY_BASE_URL,
            managed_http_headers=state["claude_http_headers"],
        )
        path.write_text(json.dumps(settings), encoding="utf-8")

        assert claude.static_models_need_subscription_relay(state) is (provider is None)

    def test_skipped_or_missing_managed_settings_dont_block(self, monkeypatch):
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: True)
        assert claude._relay_blocking_managed_settings({"workspace": WS}) == []
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: False)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        assert claude._relay_blocking_managed_settings({"workspace": WS}) == []

    def test_reports_auth_keys_that_override_the_relay(self, monkeypatch, tmp_path):
        path = tmp_path / "managed-settings.json"
        path.write_text(json.dumps({"apiKeyHelper": "ug helper"}), encoding="utf-8")
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: False)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)
        assert claude._relay_blocking_managed_settings({"workspace": WS}) == ["apiKeyHelper"]

    def test_launch_skips_relay_lookups_when_published_managed_settings_pin_gateway_auth(
        self, monkeypatch, tmp_path
    ):
        from ucode import databricks

        path = tmp_path / "managed-settings.json"
        path.write_text(
            json.dumps(
                {
                    "apiKeyHelper": "ug auth-token",
                    "env": {"ANTHROPIC_BASE_URL": f"{WS}/ai-gateway/anthropic"},
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: True)
        monkeypatch.setattr(claude, "published_agent_config_used", lambda: True)
        monkeypatch.setattr(
            claude, "get_databricks_token", lambda *_a, **_k: pytest.fail("no token fetch needed")
        )
        monkeypatch.setattr(
            databricks, "_http_get_json", lambda *_a, **_k: pytest.fail("no HTTP lookup needed")
        )
        state = {"workspace": WS, "claude_static_models": ["main.default.opus", "main.default.oss"]}

        assert not claude.static_models_need_subscription_relay(state)
        assert claude.CLAUDE_RELAY_DETECTION_KEY not in state

    def test_published_managed_configure_note_points_to_admin(self, monkeypatch, tmp_path, capsys):
        path = tmp_path / "managed-settings.json"
        path.write_text(json.dumps({"apiKeyHelper": "ug auth-token"}), encoding="utf-8")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: True)
        monkeypatch.setattr(claude, "published_agent_config_used", lambda: True)
        monkeypatch.setenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "fixture-subscription")
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_a: "fixture")
        monkeypatch.setattr(claude, "model_service_relay_lookup", lambda *_a: RelayLookup.RELAYED)
        state = {"workspace": WS, "claude_static_models": ["main.default.relayed"]}

        assert not claude.static_models_need_subscription_relay(state, configuring=True)
        out = " ".join(capsys.readouterr().out.split())
        assert "Ask your administrator" in out
        assert "ug revert" not in out
        assert "ug configure --global" not in out

    def test_published_managed_fixed_relay_still_checks_models(self, monkeypatch, tmp_path):
        path = tmp_path / "managed-settings.json"
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)
        monkeypatch.setattr(claude, "machine_managed_file_is_trusted", lambda p: p == path)
        monkeypatch.setattr(claude, "managed_settings_skipped", lambda: True)
        monkeypatch.setattr(claude, "published_agent_config_used", lambda: True)
        monkeypatch.setenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "fixture-subscription")
        state = {"workspace": WS, "claude_static_models": ["main.default.relayed"]}
        settings, _ = claude.render_overlay(
            WS, None, relayed=True, relayed_base_url=claude.CLAUDE_RELAY_BASE_URL
        )
        path.write_text(json.dumps(settings), encoding="utf-8")
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_a: "fixture")
        monkeypatch.setattr(claude, "model_service_relay_lookup", lambda *_a: RelayLookup.RELAYED)

        assert claude.static_models_need_subscription_relay(state)


class TestRenderOverlayOtelTracing:
    def test_otel_tracing_off_by_default(self):
        overlay, _ = claude.render_overlay(WS, "s4", claude_models={"opus": "system.ai.x"})
        assert "otelHeadersHelper" not in overlay
        assert "CLAUDE_CODE_ENABLE_TELEMETRY" not in overlay["env"]
        assert "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" not in overlay["env"]

    def test_otel_tracing_writes_env_and_refreshing_headers_helper(self):
        overlay, _ = claude.render_overlay(WS, "s4", otel_tracing=True)
        env = overlay["env"]
        assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
        assert env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"
        assert env["OTEL_TRACES_EXPORTER"] == "otlp"
        assert env["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] == "http/protobuf"
        assert env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == f"{WS}/ai-gateway/otel/v1/traces"
        assert env["CLAUDE_CODE_OTEL_HEADERS_HELPER_DEBOUNCE_MS"] == "900000"
        assert env["CLAUDE_CODE_PROPAGATE_TRACEPARENT"] == "1"
        assert "otel-headers" in overlay["otelHeadersHelper"]
        assert "OTEL_EXPORTER_OTLP_TRACES_HEADERS" not in env

    def test_otel_tracing_keys_are_managed(self):
        _, keys = claude.render_overlay(WS, "s4", otel_tracing=True)
        assert ["otelHeadersHelper"] in keys
        assert ["env", "CLAUDE_CODE_ENABLE_TELEMETRY"] in keys
        assert ["env", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] in keys


class TestRenderOverlayUserAgent:
    def _ua(self, monkeypatch) -> str:
        monkeypatch.setattr(claude, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(claude, "agent_version", lambda binary: "2.1.136")
        overlay, _ = claude.render_overlay(WS, "s4")
        return overlay["env"]["ANTHROPIC_CUSTOM_HEADERS"]

    def test_user_agent_present(self, monkeypatch):
        assert f"User-Agent: ucode/0.1.0 claude/2.1.136 {client_platform()}" in self._ua(
            monkeypatch
        )

    def test_existing_databricks_header_preserved(self, monkeypatch):
        assert "x-databricks-use-coding-agent-mode: true" in self._ua(monkeypatch)

    def test_headers_newline_delimited(self, monkeypatch):
        assert "\n" in self._ua(monkeypatch)


class TestMergeAnthropicCustomHeaders:
    def test_removes_stale_parent_header(self):
        existing = "X-User: keep\nDatabricks-Model-Service-Parent-Schema: main.default"
        managed = "x-databricks-use-coding-agent-mode: true"

        merged = claude._merge_anthropic_custom_headers(existing, managed)

        assert "X-User: keep" in merged
        assert "Databricks-Model-Service-Parent-Schema" not in merged

    def test_merges_existing_settings_with_ucode_managed_headers(self):
        headers_from_existing_settings = "\n".join(
            [
                "X-User-Header: keep-me",
                "user-agent: custom-agent",
            ]
        )
        headers_managed_by_ucode = "\n".join(
            [
                "x-databricks-use-coding-agent-mode: true",
                "User-Agent: ucode/1.0 claude/2.0",
            ]
        )

        merged_headers = claude._merge_anthropic_custom_headers(
            headers_from_existing_settings, headers_managed_by_ucode
        )

        assert merged_headers.splitlines() == [
            "X-User-Header: keep-me",  # Preserved from existing settings.
            "User-Agent: ucode/1.0 claude/2.0",  # From ucode; overwrites existing.
            "x-databricks-use-coding-agent-mode: true",  # Newly added by ucode.
        ]

    def test_preserves_existing_header_order(self):
        headers_from_existing_settings = "\n".join(
            [
                "x-databricks-use-coding-agent-mode: true",
                "User-Agent: ucode/0.1.0+41.gd09c080 claude/2.1.258",
                "meep: lala",
            ]
        )
        headers_managed_by_ucode = "\n".join(
            [
                "x-databricks-use-coding-agent-mode: true",
                "User-Agent: ucode/1.0 claude/2.0",
            ]
        )

        merged_headers = claude._merge_anthropic_custom_headers(
            headers_from_existing_settings, headers_managed_by_ucode
        )

        assert merged_headers.splitlines() == [
            "x-databricks-use-coding-agent-mode: true",  # From ucode; overwrites existing.
            "User-Agent: ucode/1.0 claude/2.0",  # From ucode; overwrites existing.
            "meep: lala",  # Preserved from existing settings in its original position.
        ]

    def test_preserves_existing_request_tags_when_ucode_has_none(self):
        existing = "databricks-ai-gateway-request-tags: source=isaac-cli"
        managed = "x-databricks-use-coding-agent-mode: true"

        merged = claude._merge_anthropic_custom_headers(existing, managed)

        assert merged.splitlines() == [
            "databricks-ai-gateway-request-tags: source=isaac-cli",
            "x-databricks-use-coding-agent-mode: true",
        ]

    def test_replaces_existing_request_tags_when_ucode_sets_them(self):
        existing = "databricks-ai-gateway-request-tags: source=isaac-cli\nmeep: lala"
        managed = 'Databricks-Ai-Gateway-Request-Tags: {"team":"infra"}'

        merged = claude._merge_anthropic_custom_headers(existing, managed)

        assert merged.splitlines() == [
            'Databricks-Ai-Gateway-Request-Tags: {"team":"infra"}',
            "meep: lala",
        ]


class TestRenderOverlayWebSearchDisable:
    def test_settings_overlay_never_includes_mcp_servers(self):
        # MCP servers belong in ~/.claude.json, not settings.json.
        overlay, _ = claude.render_overlay(WS, "s4", disable_web_search=True)
        assert "mcpServers" not in overlay

    def test_disables_builtin_websearch_when_requested(self):
        # A bare `permissions.deny` entry removes the built-in WebSearch tool
        # from Claude's context (Claude Code has no `disabledTools` setting).
        overlay, _ = claude.render_overlay(WS, "s4", disable_web_search=True)
        assert overlay["permissions"] == {"deny": ["WebSearch"]}

    def test_no_disable_when_not_requested(self):
        overlay, _ = claude.render_overlay(WS, "s4", disable_web_search=False)
        assert "permissions" not in overlay

    def test_managed_keys_include_disabled_tools_when_set(self):
        _, keys = claude.render_overlay(WS, "s4", disable_web_search=True)
        assert ["permissions", "deny"] in keys

    def test_managed_keys_omit_disabled_tools_when_not_set(self):
        _, keys = claude.render_overlay(WS, "s4", disable_web_search=False)
        assert ["permissions", "deny"] not in keys


class TestWebSearchMcpEntry:
    def test_entry_shape(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/tools/{command}")
        entry = claude._web_search_mcp_entry(WS, "databricks-gpt-5")
        assert entry["type"] == "stdio"
        assert entry["args"] == ["mcp", "web-search", "--managed-by-ucode"]
        assert entry["env"]["DATABRICKS_HOST"] == WS
        assert entry["env"]["UCODE_WEB_SEARCH_MODEL"] == "databricks-gpt-5"
        assert entry["command"] == "/tools/ug"

    def test_entry_uses_selected_profile(self):
        entry = claude._web_search_mcp_entry(WS, "search-model", "custom-profile")
        assert entry["env"] == {
            "DATABRICKS_HOST": WS,
            "UCODE_WEB_SEARCH_MODEL": "search-model",
            "DATABRICKS_CONFIG_PROFILE": "custom-profile",
        }


class TestResolveWebSearchModel:
    def test_uses_explicit_override(self):
        assert claude._resolve_web_search_model({"web_search_model": "explicit"}) == "explicit"

    def test_falls_back_to_first_codex_model(self):
        state = {"codex_models": ["m1", "m2"]}
        assert claude._resolve_web_search_model(state) == "m1"

    def test_returns_none_when_no_codex_models(self):
        assert claude._resolve_web_search_model({}) is None
        assert claude._resolve_web_search_model({"codex_models": []}) is None

    @pytest.mark.parametrize(
        ("models", "expected"),
        [
            (["", " ", "m1", "m2"], "m1"),
            ([None, 42, False, {"name": "not-a-model"}, " m1 ", "m2"], "m1"),
            ([None, 42, "", " "], None),
            ([None, "", "system.ai.gpt-5-mini", " system.ai.gpt-6-luna "], "system.ai.gpt-6-luna"),
        ],
    )
    def test_ignores_invalid_saved_model_entries(self, models, expected):
        assert claude._resolve_web_search_model({"codex_models": models}) == expected

    def test_override_wins_over_codex_models(self):
        state = {
            "web_search_model": "winner",
            "codex_models": ["system.ai.gpt-6-luna", "system.ai.gpt-5-mini"],
        }
        assert claude._resolve_web_search_model(state) == "winner"


class TestClaudeDefaultModel:
    def test_prefers_opus(self):
        state = {"claude_models": {"fable": "f5", "sonnet": "s4", "opus": "o4", "haiku": "h4"}}
        assert claude.default_model(state) == "o4"

    def test_falls_back_to_sonnet(self):
        state = {"claude_models": {"sonnet": "s4", "haiku": "h4"}}
        assert claude.default_model(state) == "s4"

    def test_falls_back_to_haiku(self):
        state = {"claude_models": {"fable": "f5", "haiku": "h4"}}
        assert claude.default_model(state) == "h4"

    def test_fable_only_workspace_has_a_default(self):
        assert claude.default_model({"claude_models": {"fable": "f5"}}) == "f5"

    def test_returns_none_when_no_models(self):
        assert claude.default_model({}) is None
        assert claude.default_model({"claude_models": {}}) is None


class TestClaudeValidateCmd:
    def test_starts_with_binary(self):
        cmd = claude.validate_cmd("claude")
        assert cmd[0] == "claude"

    def test_has_p_flag(self):
        cmd = claude.validate_cmd("claude")
        assert "-p" in cmd

    def test_uses_ucode_settings_file(self):
        cmd = claude.validate_cmd("claude")
        assert cmd[:3] == ["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH)]

    def test_has_max_turns(self):
        cmd = claude.validate_cmd("claude")
        assert "--max-turns" in cmd
        idx = cmd.index("--max-turns")
        assert cmd[idx + 1] == "1"


class TestWriteToolConfigMcpRegistration:
    def _common_patches(self, monkeypatch, calls):
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "read_json_safe", lambda path: {})
        monkeypatch.setattr(claude, "write_json_file", lambda path, payload: None)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(
            claude,
            "_register_web_search_mcp",
            lambda ws, model, profile=None, **kwargs: calls.append(("register", ws, model)),
        )

    def test_registers_mcp_when_codex_model_available(self, monkeypatch):
        calls: list = []
        self._common_patches(monkeypatch, calls)
        state = {"workspace": WS, "codex_models": ["databricks-gpt-5"]}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert calls == [("register", WS, "databricks-gpt-5")]

    def test_skips_registration_without_codex_model(self, monkeypatch):
        calls: list = []
        self._common_patches(monkeypatch, calls)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert calls == []

    def test_explicit_override_used_over_codex_models(self, monkeypatch):
        calls: list = []
        self._common_patches(monkeypatch, calls)
        state = {
            "workspace": WS,
            "web_search_model": "explicit-model",
            "codex_models": ["other-model"],
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert calls == [("register", WS, "explicit-model")]


class TestWriteToolConfigStripsRemovedEnvKeys:
    """Stale keys ucode no longer writes are dropped from the merged settings."""

    def _patch(self, monkeypatch, existing, written):
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "read_json_safe", lambda path: existing)
        monkeypatch.setattr(
            claude, "write_json_file", lambda path, payload: written.append(payload)
        )
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "_register_web_search_mcp", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)

    def test_strips_stale_disable_experimental_betas(self, monkeypatch):
        existing = {"env": {"CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1"}}
        written: list = []
        self._patch(monkeypatch, existing, written)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS" not in written[0]["env"]
        assert written[0]["env"]["ENABLE_PROMPT_CACHING_1H"] == "1"
        assert written[0]["env"]["ENABLE_TOOL_SEARCH"] == "true"
        assert written[0]["env"]["CLAUDE_CODE_USE_GATEWAY"] == "1"

    def test_strips_stale_gateway_model_discovery(self, monkeypatch):
        existing = {"env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"}}
        written: list = []
        self._patch(monkeypatch, existing, written)
        state = {"workspace": WS, "codex_models": []}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in written[0]["env"]

    def test_writes_otel_tracing_when_enabled(self, monkeypatch):
        written: list = []
        self._patch(monkeypatch, {}, written)
        state = {"workspace": WS, "codex_models": [], "claude_otel_tracing": True}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        env = written[0]["env"]
        assert env["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
        assert env["CLAUDE_CODE_ENHANCED_TELEMETRY_BETA"] == "1"
        assert env["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == f"{WS}/ai-gateway/otel/v1/traces"
        assert "otel-headers" in written[0]["otelHeadersHelper"]

    def test_strips_stale_otel_tracing_when_disabled(self, monkeypatch):
        existing = {
            "env": {
                "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "1",
                "OTEL_TRACES_EXPORTER": "otlp",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": f"{WS}/ai-gateway/otel/v1/traces",
            },
            "otelHeadersHelper": f"ug otel-headers --host {WS}",
        }
        written: list = []
        self._patch(monkeypatch, existing, written)

        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )

        assert "otelHeadersHelper" not in written[0]
        for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS:
            assert key not in written[0]["env"]


FAKE_MANAGED_PATH = Path("/tmp/ucode-test/managed-settings.json")


class TestWriteToolConfigManagedSettings:
    """Every normal configuration also writes Claude Code's OS-managed settings."""

    def _patch(self, monkeypatch, private_writes, managed_writes, existing_by_path=None):
        existing_by_path = existing_by_path or {}
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        # Deep-copy the seeded existing content so the compose step can't mutate the fixture.
        monkeypatch.setattr(
            claude,
            "read_json_safe",
            lambda path: json.loads(json.dumps(existing_by_path.get(str(path), {}))),
        )
        monkeypatch.setattr(
            claude,
            "write_json_file",
            lambda path, payload: private_writes.append((str(path), payload)),
        )
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "_register_web_search_mcp", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        # By default ucode has no baseline/last-applied snapshot, so an admin's managed-file picker
        # is kept (nothing to revert against).
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(None, None),
        )
        # Deterministic managed path, and a mocked sudo writer so NO real sudo/`/etc` write happens.
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: FAKE_MANAGED_PATH)

        def fake_read(path):
            if str(path) in existing_by_path:
                return json.dumps(existing_by_path[str(path)])
            return None

        monkeypatch.setattr(claude, "read_managed_file", fake_read)
        # The skip-opt-out check reads through managed_files directly, so patch both bindings.
        monkeypatch.setattr(managed_files, "read_managed_file", fake_read)
        monkeypatch.setattr(claude, "mark_managed_file_verified", lambda *a, **kw: None)

        def fake_write_managed(path, text, **kwargs):
            managed_writes.append((str(path), text))
            return "written"

        monkeypatch.setattr(claude, "reconcile_managed_file", fake_write_managed)

    @pytest.mark.parametrize(
        ("scope", "machine_wide_only"),
        [("global", False), ("global", True), ("user", False)],
        ids=["bare", "global", "user"],
    )
    @pytest.mark.parametrize(
        ("targets", "tool_search"),
        [
            (["example.open-model-a", "example.open-model-b"], "false"),
            (["example.open-model-a", "anthropic.claude-sonnet-4-6"], "true"),
        ],
        ids=["open-models-only", "with-claude"],
    )
    def test_provider_tool_search_in_each_configure_mode(
        self, monkeypatch, scope, machine_wide_only, targets, tool_search
    ):
        """A provider reaching only models other than Claude gets tool search off in the per-user
        settings. The machine-wide file always keeps it on, so configure and launch agree on it."""
        monkeypatch.setattr(managed_files, "_config_scope", scope)
        monkeypatch.setattr(managed_files, "_machine_wide_only", machine_wide_only)
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=targets, model_id_to_display_name={m: m for m in targets}, complete=True
        )
        claude.write_tool_config(
            {"workspace": WS, "codex_models": []},
            None,
            provider="main.default.open-models",
            route_root_model=targets[0],
            picker_catalog=catalog,
        )
        user_envs = [payload.get("env", {}) for _path, payload in private_writes]
        managed_envs = [json.loads(text).get("env", {}) for _path, text in managed_writes]
        if scope == "user" or not machine_wide_only:
            assert user_envs and user_envs[0]["ENABLE_TOOL_SEARCH"] == tool_search
        if scope == "global":
            assert managed_envs and managed_envs[0]["ENABLE_TOOL_SEARCH"] == "true"
        else:
            assert managed_envs == []

    @pytest.mark.parametrize(
        ("scope", "machine_wide_only"),
        [("global", False), ("global", True)],
        ids=["bare", "global"],
    )
    def test_unprivileged_provider_launch_after_configure_needs_no_machine_file_repair(
        self, monkeypatch, scope, machine_wide_only
    ):
        """Scenario: `ug configure --provider` (no catalog at configure time) writes the machine-
        wide file, then an unprivileged `ug claude --provider` launches with a catalog of models
        other than Claude. Expected: the launch finds no conflict to repair and writes nothing
        machine-wide, since the file keeps tool search on either way."""
        monkeypatch.setattr(managed_files, "_config_scope", scope)
        monkeypatch.setattr(managed_files, "_machine_wide_only", machine_wide_only)
        provider = "main.default.open-models"
        targets = ["example.open-model-a", "example.open-model-b"]
        state = {"workspace": WS, "codex_models": []}

        configure_writes: list = []
        self._patch(monkeypatch, [], configure_writes)
        claude.write_tool_config(dict(state), None, provider=provider)
        assert configure_writes
        machine_file = json.loads(configure_writes[-1][1])
        assert machine_file["env"]["ENABLE_TOOL_SEARCH"] == "true"

        launch_private: list = []
        launch_managed: list = []
        self._patch(
            monkeypatch,
            launch_private,
            launch_managed,
            existing_by_path={str(FAKE_MANAGED_PATH): machine_file},
        )
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda *a, **kw: False)
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=targets, model_id_to_display_name={m: m for m in targets}, complete=True
        )
        claude.write_tool_config(
            dict(state),
            None,
            provider=provider,
            route_root_model=targets[0],
            picker_catalog=catalog,
        )
        assert launch_managed == []

    def test_user_scope_provider_launch_turns_tool_search_off(self, monkeypatch):
        monkeypatch.setattr(managed_files, "_config_scope", "user")
        monkeypatch.setattr(managed_files, "_machine_wide_only", False)
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        targets = ["example.open-model-a", "example.open-model-b"]
        catalog = db_mod.AnthropicModelCatalog(
            model_ids=targets, model_id_to_display_name={m: m for m in targets}, complete=True
        )
        claude.write_tool_config(
            {"workspace": WS, "codex_models": []},
            None,
            provider="main.default.open-models",
            route_root_model=targets[0],
            picker_catalog=catalog,
        )
        assert managed_writes == []
        assert private_writes[0][1]["env"]["ENABLE_TOOL_SEARCH"] == "false"

    def _write_managed_model_defaults(
        self,
        monkeypatch,
        *,
        coding_agent_config_defaults: dict[str, str],
        managed_settings_defaults: dict[str, str],
        ucode_defaults: dict[str, str],
    ) -> dict[str, str]:
        private_writes: list = []
        managed_writes: list = []
        managed_settings_env = {
            claude.CLAUDE_DEFAULT_MODEL_ENV_KEYS[family]: model
            for family, model in managed_settings_defaults.items()
        }
        self._patch(
            monkeypatch,
            private_writes,
            managed_writes,
            {str(FAKE_MANAGED_PATH): {"env": managed_settings_env}},
        )
        resolved_defaults = coding_agent_config_defaults or ucode_defaults
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_models": resolved_defaults,
        }
        if coding_agent_config_defaults:
            state[MANAGED_OVERLAY_KEY] = {"claude_models": ucode_defaults}

        claude.write_tool_config(
            state,
            next(iter(resolved_defaults.values()), "test-model"),
            coding_agent_config_defaults=coding_agent_config_defaults,
        )

        _, text = managed_writes[0]
        written_env = json.loads(text)["env"]
        return {
            family: written_env[key]
            for family, key in claude.CLAUDE_DEFAULT_MODEL_ENV_KEYS.items()
            if key in written_env
        }

    def test_writes_managed_file_by_default(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        # Private file still written; managed file written too.
        assert str(claude.CLAUDE_SETTINGS_PATH) in [p for p, _ in private_writes]
        assert [p for p, _ in managed_writes] == [str(FAKE_MANAGED_PATH)]
        assert "modelPicker" not in private_writes[0][1]
        assert "modelPicker" not in json.loads(managed_writes[0][1])

    def test_global_flag_writes_only_managed_file(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        registered: list = []
        monkeypatch.setattr(
            claude, "_register_web_search_mcp", lambda *a, **kw: registered.append(a) or True
        )
        managed_files.set_machine_wide_only(True)
        state = {"workspace": WS, "codex_models": ["databricks-gpt-5"]}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert private_writes == []
        assert [p for p, _ in managed_writes] == [str(FAKE_MANAGED_PATH)]
        managed = json.loads(managed_writes[0][1])
        assert managed["env"]["ANTHROPIC_BASE_URL"]
        # The per-user web_search MCP server is skipped, so native WebSearch isn't denied.
        assert registered == []
        assert "WebSearch" not in (managed.get("permissions") or {}).get("deny", [])
        assert claude.configured_paths(state) == []

    def test_global_flag_writes_fixed_relay_and_missing_managed_file_still_fails(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        managed_files.set_machine_wide_only(True)

        state = claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, None, provider="c.s.p", relayed=True
        )
        managed = json.loads(managed_writes[0][1])
        assert private_writes == []
        assert "apiKeyHelper" not in managed
        assert managed["env"]["ANTHROPIC_BASE_URL"] == (
            f"http://127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}"
        )
        assert state["claude_relay_fixed_port"] == claude.CLAUDE_RELAY_FIXED_PORT

        managed_writes.clear()
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: None)
        with pytest.raises(RuntimeError, match="no machine-wide Claude Code settings"):
            claude.write_tool_config({"workspace": WS, "codex_models": []}, "databricks-claude-x")
        assert managed_writes == []

    @pytest.mark.parametrize(
        ("managed_edit", "fixed_required", "launch_succeeds"),
        [
            ("touch", True, True),
            ("identical-rewrite", True, True),
            ("unrelated-setting", True, True),
            ("changed-user-agent-version", True, True),
            ("unknown-user-agent-version", True, True),
            ("changed-base-url", False, False),
            ("changed-provider-header", True, False),
            ("changed-workspace-header", True, False),
            ("request-tags-added-after-provisioning", True, True),
            ("authorization-header", True, False),
            ("x-api-key-header", True, False),
            ("swap-token-header", True, False),
        ],
    )
    def test_global_relay_stays_fixed_on_fresh_launch_after_scope_resets(
        self, monkeypatch, tmp_path, managed_edit, fixed_required, launch_succeeds
    ):
        managed_path = tmp_path / "managed-settings.json"
        written_settings: list[dict] = []
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "user-settings.json")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **k: True)
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda _state: _managed_config_result(None)
        )
        monkeypatch.setattr(claude, "save_state", lambda _state: None)
        monkeypatch.setattr(
            claude, "write_json_file", lambda _path, settings: written_settings.append(settings)
        )
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.1.300")
        monkeypatch.setattr(
            claude, "machine_managed_file_is_trusted", lambda path: path == managed_path
        )
        monkeypatch.setattr(
            claude, "workspace_headers", lambda _workspace: {"X-Databricks-Workspace-Id": "42"}
        )
        monkeypatch.setattr(claude, "_register_web_search_mcp", lambda *a, **k: True)
        monkeypatch.setattr(claude, "claude_header_mod_root", lambda: None)
        monkeypatch.setattr(claude, "record_ug_picker", lambda *a, **k: None)
        monkeypatch.setattr(claude, "record_ug_tracing", lambda *a, **k: None)
        monkeypatch.setattr(claude, "record_settings_passthrough", lambda *a, **k: None)

        last_applied = None

        def snapshots(*_args):
            return managed_files.ManagedFileSnapshots(None, last_applied)

        def read(path):
            return path.read_text(encoding="utf-8") if path.exists() else None

        def reconcile(path, text, **_kwargs):
            nonlocal last_applied
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            last_applied = claude._parse_managed_settings(text)
            return "written"

        monkeypatch.setattr(claude, "managed_file_snapshots", snapshots)
        monkeypatch.setattr(claude, "read_managed_file", read)
        monkeypatch.setattr(claude, "reconcile_managed_file", reconcile)
        monkeypatch.setattr(
            claude, "mark_managed_file_verified", managed_files.mark_managed_file_verified
        )
        monkeypatch.setattr(managed_files, "_machine_wide_only", True)
        monkeypatch.setattr(managed_files, "_config_scope", "global")

        configured = {"workspace": WS, "workspace_id": "42", "codex_models": []}
        claude.write_tool_config(configured, None, provider="main.relay.sub", relayed=True)

        assert managed_files.managed_file_scope(configured, "claude") == "managed"
        assert configured["claude_relay_fixed_port"] == claude.CLAUDE_RELAY_FIXED_PORT
        expected_url = (
            f"http://127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}"
        )
        configured_settings = json.loads(managed_path.read_text())
        assert configured_settings["env"]["ANTHROPIC_BASE_URL"] == expected_url
        generated_headers = configured_settings["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert "Databricks-Model-Provider-Service: main.relay.sub" in generated_headers
        assert "X-Databricks-Workspace-Id: 42" in generated_headers

        last_applied = None
        fresh_state = {
            "workspace": WS,
            "workspace_id": "42",
            "profile": "developer",
            "codex_models": [],
        }
        assert "claude_relay_fixed_port" not in fresh_state
        before_edit = managed_path.stat()
        if managed_edit == "identical-rewrite":
            managed_path.write_text(managed_path.read_text(encoding="utf-8"), encoding="utf-8")
        elif managed_edit in ("unrelated-setting", "changed-base-url"):
            settings = json.loads(managed_path.read_text(encoding="utf-8"))
            if managed_edit == "unrelated-setting":
                settings["adminSetting"] = "preserved"
            else:
                settings["env"]["ANTHROPIC_BASE_URL"] = "https://enterprise.example/anthropic"
            managed_path.write_text(json.dumps(settings), encoding="utf-8")
        elif managed_edit == "changed-user-agent-version":
            monkeypatch.setattr(claude, "ug_version", lambda: "1.1")
            monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.1.301")
        elif managed_edit == "unknown-user-agent-version":
            monkeypatch.setattr(claude, "ug_version", lambda: "unknown")
            monkeypatch.setattr(claude, "agent_version", lambda _binary: "unknown")
        elif managed_edit == "request-tags-added-after-provisioning":
            monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", '{"team":"infra"}')
        elif managed_edit in (
            "changed-provider-header",
            "changed-workspace-header",
            "authorization-header",
            "x-api-key-header",
            "swap-token-header",
        ):
            settings = json.loads(managed_path.read_text(encoding="utf-8"))
            headers = settings["env"]["ANTHROPIC_CUSTOM_HEADERS"]
            if managed_edit == "changed-provider-header":
                headers = headers.replace(
                    "Databricks-Model-Provider-Service: main.relay.sub",
                    "Databricks-Model-Provider-Service: other.relay.provider",
                )
            elif managed_edit == "changed-workspace-header":
                headers = headers.replace(
                    "X-Databricks-Workspace-Id: 42", "X-Databricks-Workspace-Id: 43"
                )
            else:
                headers = (
                    f"{headers}\n"
                    + {
                        "authorization-header": "Authorization: Bearer attacker",
                        "x-api-key-header": "x-api-key: attacker",
                        "swap-token-header": "X-Databricks-AI-Gateway-Token: attacker",
                    }[managed_edit]
                )
            settings["env"]["ANTHROPIC_CUSTOM_HEADERS"] = headers
            managed_path.write_text(json.dumps(settings), encoding="utf-8")
            last_applied = claude._parse_managed_settings(json.dumps(settings))
        os.utime(
            managed_path,
            ns=(before_edit.st_atime_ns, before_edit.st_mtime_ns + 2_000_000_000),
        )
        assert not managed_files.managed_file_is_verified(fresh_state, "claude", managed_path)
        monkeypatch.setattr(managed_files, "_machine_wide_only", False)
        assert claude._fixed_relay_required() is fixed_required
        if launch_succeeds:
            claude.write_tool_config(fresh_state, None, provider="main.relay.sub", relayed=True)
            if managed_edit == "request-tags-added-after-provisioning":
                assert any(
                    'Databricks-Ai-Gateway-Request-Tags: {"team":"infra"}'
                    in settings["env"]["ANTHROPIC_CUSTOM_HEADERS"]
                    for settings in written_settings
                )
        else:
            with pytest.raises(
                RuntimeError,
                match=(
                    "enterprise managed settings define env.ANTHROPIC_BASE_URL"
                    if managed_edit == "changed-base-url"
                    else "enterprise managed settings define env.ANTHROPIC_CUSTOM_HEADERS"
                ),
            ):
                claude.write_tool_config(fresh_state, None, provider="main.relay.sub", relayed=True)

        if fixed_required:
            assert fresh_state["claude_relay_fixed_port"] == claude.CLAUDE_RELAY_FIXED_PORT
            assert fresh_state.get("relayed_proxy_port") is None
            if launch_succeeds:
                assert managed_files.managed_file_scope(fresh_state, "claude") == "managed"
        else:
            assert fresh_state.get("claude_relay_fixed_port") is None

    def test_fresh_user_does_not_adopt_a_foreign_managed_base_url(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(
            monkeypatch,
            private_writes,
            managed_writes,
            {
                str(FAKE_MANAGED_PATH): {
                    "env": {"ANTHROPIC_BASE_URL": "https://enterprise.example/anthropic"}
                }
            },
        )
        monkeypatch.setattr(claude, "machine_managed_file_is_trusted", lambda _path: True)
        monkeypatch.setattr(managed_files, "_machine_wide_only", False)
        monkeypatch.setattr(managed_files, "_config_scope", "global")
        monkeypatch.setattr(claude, "published_agent_config_used", lambda: False)
        state = {"workspace": WS, "codex_models": []}

        with pytest.raises(
            RuntimeError, match="enterprise managed settings define env.ANTHROPIC_BASE_URL"
        ):
            claude.write_tool_config(state, None, provider="main.relay.sub", relayed=True)

        assert state.get("claude_relay_fixed_port") is None
        assert managed_writes == []

    @pytest.mark.parametrize("skip_os_settings", [False, True], ids=["normal", "skip-os-settings"])
    def test_fresh_user_state_adopts_the_machine_fixed_relay(self, monkeypatch, skip_os_settings):
        fixed_url = f"http://127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}"
        private_writes: list = []
        managed_writes: list = []
        self._patch(
            monkeypatch,
            private_writes,
            managed_writes,
            {str(FAKE_MANAGED_PATH): {"env": {"ANTHROPIC_BASE_URL": fixed_url}}},
        )
        monkeypatch.setattr(
            claude, "machine_managed_file_is_trusted", lambda path: path == FAKE_MANAGED_PATH
        )
        monkeypatch.setattr(managed_files, "_machine_wide_only", False)
        monkeypatch.setattr(managed_files, "_config_scope", "global")
        monkeypatch.setattr(claude, "published_agent_config_used", lambda: False)
        monkeypatch.delenv(managed_files.SKIP_OS_SETTINGS_ENV, raising=False)
        if skip_os_settings:
            monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")

        state = {
            "workspace": WS,
            "workspace_id": "42",
            "profile": "developer",
            "codex_models": [],
        }
        assert "claude_relay_fixed_port" not in state

        claude.write_tool_config(state, None, provider="main.relay.sub", relayed=True)

        assert state["claude_relay_fixed_port"] == claude.CLAUDE_RELAY_FIXED_PORT
        assert private_writes[0][1]["env"]["ANTHROPIC_BASE_URL"] == fixed_url
        assert "apiKeyHelper" not in private_writes[0][1]

    @pytest.mark.parametrize("opt_out", ["user", "skip-os-settings"])
    def test_unmanaged_opt_out_keeps_relay_dynamic_when_fixed_port_is_occupied(
        self, monkeypatch, opt_out
    ):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        if opt_out == "user":
            monkeypatch.setattr(managed_files, "_config_scope", "user")
        else:
            monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        managed_files_scope = "user" if opt_out == "user" else "global"
        monkeypatch.setattr(managed_files, "_config_scope", managed_files_scope)

        with claude.socket.socket() as occupied:
            occupied.bind((claude.LOOPBACK_HOST, 0))
            occupied.listen()
            fixed_port = occupied.getsockname()[1]
            monkeypatch.setattr(claude, "CLAUDE_RELAY_FIXED_PORT", fixed_port)

            state = claude.write_tool_config(
                {"workspace": WS, "codex_models": []},
                None,
                provider="main.relay.sub",
                relayed=True,
            )

            assert state.get("claude_relay_fixed_port") is None
            assert state["relayed_proxy_port"] != fixed_port
            assert private_writes[0][1]["env"]["ANTHROPIC_BASE_URL"] == (
                f"http://127.0.0.1:{state['relayed_proxy_port']}"
            )
            assert managed_writes == []

    def test_global_relay_replaces_only_unchanged_ug_owned_auth_settings(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        existing = {
            "apiKeyHelper": "ug auth-token",
            "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:19342"},
        }
        self._patch(monkeypatch, private_writes, managed_writes, {str(FAKE_MANAGED_PATH): existing})
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda *_a: managed_files.ManagedFileSnapshots(
                {},
                {
                    "apiKeyHelper": "ug auth-token",
                    "env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:19342"},
                },
            ),
        )
        managed_files.set_machine_wide_only(True)

        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, None, provider="c.s.p", relayed=True
        )

        written = json.loads(managed_writes[0][1])
        assert "apiKeyHelper" not in written
        assert written["env"]["ANTHROPIC_BASE_URL"] == (
            f"http://127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}"
        )

    @pytest.mark.parametrize(
        ("saved_extra", "admin_extra", "conflict"),
        [
            ("", "", False),
            ("", "\nX-Admin: keep", True),
            ("\nAuthorization: fixture", "", True),
            ("\nmalformed", "", True),
        ],
    )
    def test_global_reconfigure_replaces_only_ug_owned_relay_headers(
        self, monkeypatch, saved_extra, admin_extra, conflict
    ):
        writes: list = []
        existing = {str(FAKE_MANAGED_PATH): {}}
        self._patch(monkeypatch, [], writes, existing)
        monkeypatch.setattr(
            claude, "machine_managed_file_is_trusted", lambda p: p == FAKE_MANAGED_PATH
        )
        managed_files.set_machine_wide_only(True)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, None, provider="catalog.schema.old", relayed=True)
        previous = json.loads(writes.pop()[1])
        previous["env"]["ANTHROPIC_CUSTOM_HEADERS"] += saved_extra
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda *_args: managed_files.ManagedFileSnapshots(None, previous),
        )
        current = copy.deepcopy(previous)
        current["env"]["ANTHROPIC_CUSTOM_HEADERS"] += admin_extra
        existing[str(FAKE_MANAGED_PATH)] = current
        if conflict:
            with pytest.raises(RuntimeError, match="env.ANTHROPIC_CUSTOM_HEADERS"):
                claude.write_tool_config(state, None, provider="catalog.schema.new", relayed=True)
            assert not writes
            return
        claude.write_tool_config(state, None, provider="catalog.schema.new", relayed=True)
        headers = json.loads(writes.pop()[1])["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert "Databricks-Model-Provider-Service: catalog.schema.new" in headers.splitlines()

    def test_global_relay_preserves_foreign_auth_conflict(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(
            monkeypatch,
            private_writes,
            managed_writes,
            {str(FAKE_MANAGED_PATH): {"apiKeyHelper": "enterprise-helper"}},
        )
        managed_files.set_machine_wide_only(True)

        with pytest.raises(RuntimeError, match="enterprise managed settings define apiKeyHelper"):
            claude.write_tool_config(
                {"workspace": WS, "codex_models": []}, None, provider="c.s.p", relayed=True
            )

        assert managed_writes == []

    def test_skip_os_settings_relay_uses_dynamic_endpoint_without_managed_settings(
        self, monkeypatch
    ):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")

        state = claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, None, provider="c.s.p", relayed=True
        )

        assert managed_writes == []
        assert "claude_relay_fixed_port" not in state
        assert isinstance(state["relayed_proxy_port"], int)
        assert private_writes[0][1]["env"]["ANTHROPIC_BASE_URL"] == (
            f"http://127.0.0.1:{state['relayed_proxy_port']}"
        )

    @pytest.mark.parametrize("opt_out", ["env", "user_scope"])
    def test_skip_env_bypasses_managed_file(self, monkeypatch, opt_out):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        if opt_out == "env":
            monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        else:
            managed_files.set_config_scope("user")
        # A privileged write must never be attempted when the developer opted out.
        monkeypatch.setattr(
            claude, "reconcile_managed_file", lambda *a, **kw: pytest.fail("must not write managed")
        )
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        # Private file still written; the OS-managed file is left untouched.
        assert str(claude.CLAUDE_SETTINGS_PATH) in [p for p, _ in private_writes]
        assert managed_writes == []

    def test_skip_env_trusts_a_stale_managed_file(self, monkeypatch):
        """The opt-out trusts whatever OS-managed file exists: no check, no write, no error."""
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(FAKE_MANAGED_PATH): {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://old-workspace.databricks.com/ai-gateway/anthropic"
                }
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        monkeypatch.setattr(
            claude, "reconcile_managed_file", lambda *a, **kw: pytest.fail("must not write managed")
        )
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert str(claude.CLAUDE_SETTINGS_PATH) in [p for p, _ in private_writes]
        assert managed_writes == []

    def test_user_scope_launches_over_stale_managed_override(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(FAKE_MANAGED_PATH): {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://old-workspace.databricks.com/ai-gateway/anthropic"
                }
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        managed_files.set_config_scope("user")
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert managed_writes == []

    def test_skip_env_no_error_without_stale_override(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # No managed file on disk, so there is nothing stale to fail on.
        self._patch(monkeypatch, private_writes, managed_writes)
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert managed_writes == []

    def test_managed_file_preserves_other_keys(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # An IT-authored key already in the managed file must survive the merge.
        existing = {str(FAKE_MANAGED_PATH): {"env": {"MY_OWN": "keep"}}}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        _, text = managed_writes[0]
        written = json.loads(text)
        assert written["env"]["MY_OWN"] == "keep"
        assert written["env"]["ANTHROPIC_BASE_URL"]
        assert written["apiKeyHelper"]

    def test_managed_file_updates_gateway_settings_without_changing_model_picker(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        picker = {
            "replaceBuiltInOptions": True,
            "options": [
                {"model": "system.ai.claude-opus-4-8"},
                {"model": "system.ai.glm-5-2"},
            ],
        }
        existing = {
            str(FAKE_MANAGED_PATH): {
                "modelPicker": picker,
                "env": {
                    "ANTHROPIC_BASE_URL": "https://old-workspace.databricks.com/ai-gateway/anthropic"
                },
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {"workspace": WS, "codex_models": []}

        claude.write_tool_config(state, "databricks-claude-sonnet-4", parent_schema="main.default")

        written = json.loads(managed_writes[0][1])
        assert written["modelPicker"] == picker
        assert written["env"]["ANTHROPIC_BASE_URL"] == f"{WS}/ai-gateway/anthropic"

    def test_managed_file_strips_stale_gateway_model_discovery(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        stale = {"env": {"CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY": "1"}}
        existing = {
            str(claude.CLAUDE_SETTINGS_PATH): stale,
            str(FAKE_MANAGED_PATH): stale,
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)

        state = {"workspace": WS, "codex_models": []}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY" not in private_writes[0][1]["env"]
        assert (
            "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"
            not in json.loads(managed_writes[0][1])["env"]
        )

    def test_writes_admin_http_headers(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_http_headers": {"x-databricks-workspace": "eng-ml-inference"},
        }

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        _, payload = private_writes[0]
        lines = payload["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert "x-databricks-workspace: eng-ml-inference" in lines  # admin header applied
        assert "x-databricks-use-coding-agent-mode: true" in lines  # ucode's own header kept

    def test_drops_admin_http_header_after_removal(self, monkeypatch):
        # ucode owns ucode-settings.json, so a managed header it no longer emits is dropped with no
        # cross-run state: every header already in that file was written by ucode.
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(claude.CLAUDE_SETTINGS_PATH): {
                "env": {
                    "ANTHROPIC_CUSTOM_HEADERS": (
                        "x-databricks-use-coding-agent-mode: true\n"
                        "User-Agent: ucode/1.0 claude/2.0\n"
                        "x-databricks-workspace: eng-ml-inference"
                    )
                }
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
        # The admin removed the header from managed config; this configure omits it.
        state = {"workspace": WS, "codex_models": []}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        _, payload = private_writes[0]
        lines = payload["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert "x-databricks-workspace: eng-ml-inference" not in lines  # dropped on removal
        assert "x-databricks-use-coding-agent-mode: true" in lines  # ucode's own header kept

    def test_managed_file_overwrites_dropping_foreign_and_removed_headers(self, monkeypatch):
        # Wholesale overwrite: the written value is exactly ucode's static headers plus the admin's
        # CURRENT http_headers manifest, nothing else. A header that only exists directly in the
        # managed file's ANTHROPIC_CUSTOM_HEADERS -- not in ucode's static set and not in the
        # manifest -- is dropped just like a stale ucode-written one; a manifest header is present,
        # and removing it from the manifest on a later run drops it too.
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(FAKE_MANAGED_PATH): {
                "env": {
                    "ANTHROPIC_CUSTOM_HEADERS": (
                        "X-Foreign-Header: keep-me\n"
                        "x-databricks-use-coding-agent-mode: true\n"
                        "x-team: stale-team"
                    )
                }
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_http_headers": {"x-team": "eng-ml"},
        }

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        lines = json.loads(managed_writes[0][1])["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert "X-Foreign-Header: keep-me" not in lines  # not ucode's, not in the manifest
        assert "x-team: eng-ml" in lines  # current manifest header -> present

        # A later run without the manifest header drops it too.
        existing[str(FAKE_MANAGED_PATH)] = json.loads(managed_writes[0][1])
        managed_writes.clear()
        state["claude_http_headers"] = {}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        lines = json.loads(managed_writes[0][1])["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert not any(line.startswith("x-team:") for line in lines)

    def test_unmanaged_preserves_foreign_header_and_replaces_ucode_headers_in_place(
        self, monkeypatch
    ):
        # No admin CodingAgentConfig: Lilly's original merge preserves the developer's own headers,
        # replacing only the header names ug manages, in their existing positions.
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda *a, **kw: _managed_config_result(None)
        )
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(claude.CLAUDE_SETTINGS_PATH): {
                "env": {
                    "ANTHROPIC_CUSTOM_HEADERS": (
                        "X-Foreign-Header: keep-me\n"
                        "x-databricks-use-coding-agent-mode: false\n"
                        "User-Agent: old-agent"
                    )
                }
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
        state = {"workspace": WS, "codex_models": []}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        lines = private_writes[0][1]["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert (
            lines
            == [
                "X-Foreign-Header: keep-me",  # not ug's, survives untouched
                "x-databricks-use-coding-agent-mode: true",  # ug-managed name, replaced in place
                f"User-Agent: ucode/1.0 claude/2.0 {client_platform()}",  # ug-managed name, replaced in place
            ]
        )

    def test_unmanaged_preserves_existing_family_defaults(self, monkeypatch):
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda *a, **kw: _managed_config_result(None)
        )
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(claude.CLAUDE_SETTINGS_PATH): {
                "env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "developer-private-opus"}
            },
            str(FAKE_MANAGED_PATH): {
                "env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "developer-managed-sonnet"}
            },
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {
            "workspace": WS,
            "claude_models": {
                "opus": "system.ai.claude-opus-4-8",
                "sonnet": "system.ai.claude-sonnet-4-6",
                "haiku": "system.ai.claude-haiku-4-5",
            },
        }

        claude.write_tool_config(state, "system.ai.claude-opus-4-8")

        private_env = private_writes[0][1]["env"]
        assert private_env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "developer-private-opus"
        assert private_env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "system.ai.claude-sonnet-4-6[1m]"
        managed_env = json.loads(managed_writes[0][1])["env"]
        assert managed_env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "developer-managed-sonnet"
        assert managed_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "system.ai.claude-haiku-4-5"

    def test_managed_file_wholesale_overwrite_survives_real_reconcile_round_trip(
        self, tmp_path, monkeypatch
    ):
        # Drives the REAL managed_files snapshot/reconcile flow (not a hand-mocked snapshot) across
        # three launches: a header hand-placed directly in the managed file -- never ucode's, never
        # in the admin manifest -- never survives a write; a manifest header is stable across a
        # no-op re-run; and removing it from the manifest drops it on the next run.
        managed_path = tmp_path / "managed-settings.json"
        backup_dir = tmp_path / "managed-backups"
        monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
        monkeypatch.setattr(managed_files, "MANAGED_BACKUP_DIR", backup_dir)
        monkeypatch.setattr(
            managed_files, "MANAGED_BACKUP_MANIFEST_PATH", backup_dir / "manifest.json"
        )
        monkeypatch.setattr(
            managed_files,
            "_sudo_replace",
            lambda target, text: target.write_text(text, encoding="utf-8"),
        )
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(managed_files.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
        # Managed variant: an admin CodingAgentConfig is present, so ug owns the value wholesale.
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result({"claude": {}}),
        )

        # A hand edit directly in the managed file, bypassing both ucode and the admin manifest.
        managed_path.write_text(
            json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Direct-Edit: should-not-survive"}}),
            encoding="utf-8",
        )

        def custom_headers() -> list[str]:
            written = json.loads(managed_path.read_text())
            return written["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()

        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_http_headers": {"x-team": "eng-ml"},
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        first = custom_headers()
        assert "X-Direct-Edit: should-not-survive" not in first  # hand edit -> dropped
        assert "x-team: eng-ml" in first  # current manifest header -> present

        # A no-op re-run (same manifest) leaves the value stable.
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert custom_headers() == first

        # The admin removes the header from the manifest; the next run drops it.
        state["claude_http_headers"] = {}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert not any(line.startswith("x-team:") for line in custom_headers())

    def _sudo_counting_env(self, tmp_path, monkeypatch):
        """Real reconcile flow with privileged writes counted instead of actually run."""
        managed_path = tmp_path / "managed-settings.json"
        backup_dir = tmp_path / "managed-backups"
        sudo_writes: list[str] = []
        monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
        monkeypatch.setattr(managed_files, "MANAGED_BACKUP_DIR", backup_dir)
        monkeypatch.setattr(
            managed_files, "MANAGED_BACKUP_MANIFEST_PATH", backup_dir / "manifest.json"
        )

        def _write(target, text):
            sudo_writes.append(text)
            target.write_text(text, encoding="utf-8")

        monkeypatch.setattr(managed_files, "_sudo_replace", _write)
        monkeypatch.setattr(managed_files, "_sudo_remove", lambda *a: sudo_writes.append("remove"))
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(managed_files.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "ug_version", lambda: "1.0")
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.0")
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result({"claude": {}}),
        )
        return managed_path, sudo_writes

    @pytest.mark.parametrize("can_write", [False, True])
    @pytest.mark.parametrize("managed_routing", [False, True])
    @pytest.mark.parametrize(
        "configure_version",
        [
            None,
            "",
            "unknown_v99",
            "subagent_orch_v0_claude_only",
            "subagent_auto_v0_claude_only",
            "subagent_auto_v0",
        ],
    )
    def test_auto_picker_survives_ordinary_launch(
        self, tmp_path, monkeypatch, can_write, managed_routing, configure_version
    ):
        from ucode.agents.claude_auto import is_auto_model, picker_is_configured

        path, writes = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result(
                {"enabled_agents": {"claude": {"smart_routing_enabled": managed_routing}}}
            ),
        )
        state = {"workspace": WS, "claude_static_models": ["system.ai.claude-sonnet-4-6"]}
        ordinary_version = "subagent_orch_v0_claude_only"
        auto_version = "subagent_auto_v0_claude_only"
        configure_auto = configure_version in (auto_version, "subagent_auto_v0")
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
        if configure_version is None:
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        else:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", configure_version)
        monkeypatch.setattr(claude, "_explicit_configure", True)
        claude.write_tool_config(state, state["claude_static_models"][0])
        configured_auto = configure_auto
        # Managed routing under the Auto config version keeps the static catalog's
        # replacement picker and serves Auto from one row inside it.
        static_catalog = managed_routing and configure_auto
        managed = json.loads(path.read_text())
        assert picker_is_configured(managed) is configured_auto
        assert managed["modelPicker"]["replaceBuiltInOptions"] is (
            not configured_auto or static_catalog
        )
        auto_rows = [
            row
            for row in managed["modelPicker"]["options"]
            if isinstance(row, dict) and is_auto_model(row.get("model", ""))
        ]
        assert len(auto_rows) == (1 if static_catalog else 0)
        if static_catalog:
            # Auto leads UG's rows (Claude renders its native Default row above them).
            assert managed["modelPicker"]["options"][0] == auto_rows[0]
            assert auto_rows[0]["label"] == "Auto"
            alias = auto_rows[0]["model"]
            assert managed["modelOverrides"][alias] == "system.ai.claude-sonnet-4-6"
            assert "availableModels" not in managed
        installed = path.read_bytes()
        write_count = len(writes)
        monkeypatch.setattr(claude, "_explicit_configure", False)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: can_write)
        for version in (ordinary_version, auto_version):
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
            claude.write_tool_config(state, state["claude_static_models"][0])
            assert picker_is_configured(json.loads(path.read_text())) is configured_auto
            assert path.read_bytes() == installed
            assert len(writes) == write_count

    @pytest.mark.parametrize("managed_routing", [False, True])
    @pytest.mark.parametrize("disable", ["without_version", "routing_off"])
    def test_reconfigure_without_auto_version_removes_auto_picker(
        self, tmp_path, monkeypatch, managed_routing, disable
    ):
        from ucode.agents.claude_auto import is_auto_model, picker_is_configured
        from ucode.smart_routing import config

        path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result(
                {"enabled_agents": {"claude": {"smart_routing_enabled": managed_routing}}}
            ),
        )
        state = {"workspace": WS, "claude_static_models": ["system.ai.claude-sonnet-4-6"]}
        monkeypatch.setattr(claude, "_explicit_configure", True)
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0_claude_only")
        claude.write_tool_config(state, state["claude_static_models"][0])
        assert picker_is_configured(json.loads(path.read_text()))
        if disable == "without_version":
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION")
            monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
            claude.write_tool_config(state, state["claude_static_models"][0])
        else:
            with config.version_scope():
                previous = v2.override_smart_routing(False, agent="claude")
                try:
                    claude.write_tool_config(state, state["claude_static_models"][0])
                finally:
                    v2.restore_smart_routing_env(previous)
        settings = json.loads(path.read_text())
        assert not picker_is_configured(settings)
        assert settings["modelPicker"]["replaceBuiltInOptions"] is True
        assert not any(is_auto_model(row["model"]) for row in settings["modelPicker"]["options"])
        assert not any(is_auto_model(alias) for alias in settings.get("modelOverrides", {}))
        assert not any(is_auto_model(model) for model in settings.get("availableModels", []))
        assert not is_auto_model(settings["env"].get("ANTHROPIC_MODEL", ""))
        assert "ANTHROPIC_CUSTOM_MODEL_OPTION" not in settings["env"]

    def test_static_auto_row_adds_one_row_and_keeps_replacement_picker(self):
        from ucode.agents.claude_auto import (
            AUTO_DESCRIPTION,
            add_picker_entry,
            auto_variant,
            is_auto_model,
        )

        sonnet = "system.ai.claude-sonnet-5-5"
        haiku = "system.ai.claude-haiku-4-5"
        settings = {
            "env": {"ANTHROPIC_MODEL": haiku},
            "availableModels": [sonnet, haiku],
            "enforceAvailableModels": True,
            "modelPicker": {
                "replaceBuiltInOptions": True,
                "options": [
                    {"model": sonnet, "label": "Sonnet 5.5"},
                    {"model": haiku, "label": "Haiku 4.5"},
                ],
            },
        }
        result = add_picker_entry(settings, static_auto_row=True)
        assert result["modelPicker"]["replaceBuiltInOptions"] is True
        options = result["modelPicker"]["options"]
        # Auto is the first UG row; the catalog's own rows keep their order after it.
        assert is_auto_model(options[0]["model"])
        assert [row["model"] for row in options[1:]] == [sonnet, haiku]
        auto_rows = [row for row in options if is_auto_model(row["model"])]
        # Exactly one Auto row, pointing at the variant of the configured default model.
        assert len(auto_rows) == 1
        assert auto_rows[0]["model"] == auto_variant({"model": haiku})
        assert auto_rows[0]["label"] == "Auto"
        assert auto_rows[0]["description"] == AUTO_DESCRIPTION
        sonnet_variant = auto_variant({"model": sonnet})
        haiku_variant = auto_variant({"model": haiku})
        assert result["modelOverrides"] == {sonnet_variant: sonnet, haiku_variant: haiku}
        assert result["availableModels"] == [sonnet, haiku, sonnet_variant, haiku_variant]
        assert result["enforceAvailableModels"] is True
        # The input settings are not mutated.
        assert "modelOverrides" not in settings

    def test_static_auto_row_reconfigure_moves_trailing_auto_first(self):
        from ucode.agents.claude_auto import (
            AUTO_DESCRIPTION,
            add_picker_entry,
            auto_variant,
            is_auto_model,
        )

        sonnet = "system.ai.claude-sonnet-5-5"
        haiku = "system.ai.claude-haiku-4-5"
        sonnet_variant = auto_variant({"model": sonnet})
        haiku_variant = auto_variant({"model": haiku})
        # A file installed by an earlier build, with the Auto row last.
        installed = {
            "env": {"ANTHROPIC_MODEL": sonnet},
            "availableModels": [sonnet, haiku, sonnet_variant, haiku_variant],
            "modelOverrides": {sonnet_variant: sonnet, haiku_variant: haiku},
            "modelPicker": {
                "replaceBuiltInOptions": True,
                "options": [
                    {"model": sonnet, "label": "Sonnet 5.5"},
                    {"model": haiku, "label": "Haiku 4.5"},
                    {"model": sonnet_variant, "label": "Auto", "description": AUTO_DESCRIPTION},
                ],
            },
        }
        result = add_picker_entry(installed, static_auto_row=True)
        assert result["modelPicker"]["options"] == [
            {"model": sonnet_variant, "label": "Auto", "description": AUTO_DESCRIPTION},
            {"model": sonnet, "label": "Sonnet 5.5"},
            {"model": haiku, "label": "Haiku 4.5"},
        ]
        assert result["modelOverrides"] == installed["modelOverrides"]
        assert result["availableModels"] == installed["availableModels"]
        # Reconfiguring again is a no-op.
        assert add_picker_entry(result, static_auto_row=True) == result
        assert sum(is_auto_model(row["model"]) for row in result["modelPicker"]["options"]) == 1

    def test_custom_slot_mode_still_replaces_built_in_options(self):
        from ucode.agents.claude_auto import add_picker_entry, auto_variant

        sonnet = "system.ai.claude-sonnet-5-5"
        settings = {
            "modelPicker": {
                "replaceBuiltInOptions": True,
                "options": [{"model": sonnet, "label": "Sonnet 5.5"}],
            },
        }
        result = add_picker_entry(settings)
        assert result["modelPicker"]["replaceBuiltInOptions"] is False
        assert all(
            not row["model"].startswith("ug-auto") for row in result["modelPicker"]["options"]
        )
        assert result["modelOverrides"] == {auto_variant({"model": sonnet}): sonnet}

    def test_picker_is_configured_recognizes_only_installed_auto_modes(self):
        from ucode.agents.claude_auto import (
            add_picker_entry,
            picker_has_auto_row,
            picker_is_configured,
        )

        sonnet = "system.ai.claude-sonnet-5-5"
        static = add_picker_entry(
            {
                "availableModels": [sonnet],
                "modelPicker": {
                    "replaceBuiltInOptions": True,
                    "options": [{"model": sonnet, "label": "Sonnet"}],
                },
            },
            static_auto_row=True,
        )
        assert picker_has_auto_row(static) is True
        assert picker_is_configured(static) is True
        # A foreign replacement picker without the Auto row never counts as configured.
        foreign = {
            "modelPicker": {
                "replaceBuiltInOptions": True,
                "options": [{"model": sonnet, "label": "Sonnet"}],
            },
            "modelOverrides": {f"ug-auto-{sonnet}": sonnet},
        }
        assert picker_has_auto_row(foreign) is False
        assert picker_is_configured(foreign) is False
        # The custom-slot mode keeps being recognized.
        custom = add_picker_entry({"modelPicker": {"options": [{"model": sonnet}]}})
        assert picker_has_auto_row(custom) is False
        assert picker_is_configured(custom) is True
        # Without any Auto provision neither mode is configured.
        assert picker_is_configured({"modelPicker": {"options": [{"model": sonnet}]}}) is False

    def test_reapply_unchanged_config_invokes_no_sudo(self, tmp_path, monkeypatch):
        # Repeated `ug claude` launches with an unchanged config and an intact managed file must
        # reach a fixed point: exactly one privileged write, then none.
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": [], "claude_http_headers": {"x-team": "eng-ml"}}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1
        first_bytes = managed_path.read_bytes()
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1  # no further privileged writes
        assert managed_path.read_bytes() == first_bytes  # exact bytes preserved

    def test_admin_unrelated_edit_invokes_no_sudo(self, tmp_path, monkeypatch):
        # An admin's unrelated edit (a new policy key, keys reordered) is preserved and does not
        # trigger a ug privileged write, because the composed document is semantically unchanged.
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": [], "claude_http_headers": {"x-team": "eng-ml"}}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1
        doc = json.loads(managed_path.read_text())
        # Reserialize with an unrelated admin key placed first and ug keys reordered after it.
        managed_path.write_text(
            json.dumps({"adminPolicy": {"z": 1, "a": 2}, **doc}), encoding="utf-8"
        )
        before = managed_path.read_bytes()
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1  # unrelated edit did not force a rewrite
        assert managed_path.read_bytes() == before
        assert json.loads(managed_path.read_text())["adminPolicy"] == {"z": 1, "a": 2}

    def test_settings_passthrough_reapply_unchanged_invokes_no_sudo(self, tmp_path, monkeypatch):
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "allowManagedMcpServersOnly": True,
                "permissions": {"deny": ["mcp__gdrive"]},
            },
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1
        first_bytes = managed_path.read_bytes()

        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert len(sudo_writes) == 1
        assert managed_path.read_bytes() == first_bytes

    def test_settings_passthrough_shared_lists_keep_it_entries_and_withdraw_dropped_ones(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        it_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/bin/audit"}]}
        admin_hook = {"matcher": "Edit", "hooks": [{"type": "command", "command": "/opt/lint"}]}
        managed_path.write_text(
            json.dumps(
                {"permissions": {"deny": ["Bash(rm:*)"]}, "hooks": {"PreToolUse": [it_hook]}}
            ),
            encoding="utf-8",
        )
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "permissions": {"deny": ["mcp__gdrive", "mcp__slack"]},
                "hooks": {"PreToolUse": [admin_hook]},
            },
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        managed = json.loads(managed_path.read_text())
        assert managed["permissions"]["deny"] == ["Bash(rm:*)", "mcp__gdrive", "mcp__slack"]
        assert managed["hooks"]["PreToolUse"] == [it_hook, admin_hook]

        # IT adds a deny rule after ug's first write; ug re-saves it, but it is still IT's.
        managed["permissions"]["deny"].append("WebFetch")
        managed_path.write_text(json.dumps(managed), encoding="utf-8")
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        state[claude.SETTINGS_PASSTHROUGH_STATE_KEY] = {"permissions": {"deny": ["mcp__slack"]}}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        managed = json.loads(managed_path.read_text())
        assert managed["permissions"]["deny"] == ["Bash(rm:*)", "mcp__slack", "WebFetch"]
        assert managed["hooks"]["PreToolUse"] == [it_hook]

    def test_settings_passthrough_warnings_print_once_per_change(
        self, tmp_path, monkeypatch, capsys
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        # otelHeadersHelper is reserved only while tracing writes it, so keep tracing on.
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_otel_tracing": True,
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "apiKeyHelper": "echo x",
                "allowManagedHooksOnly": True,
            },
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        first = " ".join(capsys.readouterr().out.split())
        assert "apiKeyHelper" in first
        assert "allowManagedHooksOnly" in first

        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        relaunch = capsys.readouterr().out
        assert "apiKeyHelper" not in relaunch
        assert "allowManagedHooksOnly" not in relaunch

        state[claude.SETTINGS_PASSTHROUGH_STATE_KEY]["otelHeadersHelper"] = "echo y"
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert "otelHeadersHelper" in " ".join(capsys.readouterr().out.split())

    def test_settings_passthrough_withdrawn_end_to_end(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        managed_path.write_text(json.dumps({"cleanupPeriodDays": 30}), encoding="utf-8")
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "allowManagedMcpServersOnly": True,
                "cleanupPeriodDays": 7,
            },
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert json.loads(managed_path.read_text())["cleanupPeriodDays"] == 7

        state.pop(claude.SETTINGS_PASSTHROUGH_STATE_KEY)
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        managed = json.loads(managed_path.read_text())
        assert "allowManagedMcpServersOnly" not in managed
        assert managed["cleanupPeriodDays"] == 30
        assert (
            managed_files.managed_file_snapshots("claude", json.loads).settings_passthrough is None
        )

    def test_settings_passthrough_delivers_and_withdraws_otel_when_tracing_disabled(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        managed_path.write_text(json.dumps({"cleanupPeriodDays": 30}), encoding="utf-8")
        admin_env = {key: f"admin-{key}" for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS}
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "env": admin_env,
                "otelHeadersHelper": "admin-otel-helper",
                "cleanupPeriodDays": 7,
            },
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        written = json.loads(managed_path.read_text())
        assert {key: written["env"][key] for key in admin_env} == admin_env
        assert written["otelHeadersHelper"] == "admin-otel-helper"

        state.pop(claude.SETTINGS_PASSTHROUGH_STATE_KEY)
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        managed = json.loads(managed_path.read_text())
        assert "otelHeadersHelper" not in managed
        assert not any(key in managed["env"] for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS)
        assert managed["cleanupPeriodDays"] == 30

    def test_tracing_turned_on_withdraws_delivered_otel_passthrough(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "env": {"OTEL_TRACES_EXPORTER": "admin-exporter"},
                "otelHeadersHelper": "admin-otel-helper",
            },
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        written = json.loads(managed_path.read_text())
        assert written["env"]["OTEL_TRACES_EXPORTER"] == "admin-exporter"

        # Tracing turns on: the delivered keys are reserved, withdrawn, and replaced by ug's.
        state["claude_otel_tracing"] = True
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert written["env"]["OTEL_TRACES_EXPORTER"] == "otlp"
        assert written["env"]["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == (
            f"{WS}/ai-gateway/otel/v1/traces"
        )
        assert "otel-headers" in written["otelHeadersHelper"]

    def test_tracing_turned_off_with_partial_otel_passthrough_drops_ug_helper(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": [], "claude_otel_tracing": True}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert "otel-headers" in json.loads(managed_path.read_text())["otelHeadersHelper"]

        # Admin sets its endpoint plus an exporter key matching ug's own value ("otlp"):
        # ug's leftover helper and other trace keys must drop while both admin keys survive.
        state.pop("claude_otel_tracing")
        state[claude.SETTINGS_PASSTHROUGH_STATE_KEY] = {
            "env": {
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://admin.example/traces",
                "OTEL_TRACES_EXPORTER": "otlp",
            }
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert (
            written["env"]["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "https://admin.example/traces"
        )
        assert written["env"]["OTEL_TRACES_EXPORTER"] == "otlp"
        assert "otelHeadersHelper" not in written
        assert not any(
            key in written["env"]
            for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS
            if key not in ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_TRACES_EXPORTER")
        )

    def test_tracing_turned_off_with_full_otel_passthrough_replaces_ug_values(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": [], "claude_otel_tracing": True}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        state.pop("claude_otel_tracing")
        admin = {
            "env": {key: f"admin-{key}" for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS},
            "otelHeadersHelper": "admin-otel-helper",
        }
        state[claude.SETTINGS_PASSTHROUGH_STATE_KEY] = admin
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert {key: written["env"][key] for key in admin["env"]} == admin["env"]
        assert written["otelHeadersHelper"] == "admin-otel-helper"

    def test_tracing_turned_off_restores_it_telemetry_ug_overwrote(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        it = {
            "env": {"OTEL_TRACES_EXPORTER": "it-exporter", "CLAUDE_CODE_ENABLE_TELEMETRY": "1"},
            "otelHeadersHelper": "it-otel-helper",
        }
        managed_path.write_text(json.dumps(it), encoding="utf-8")
        state = {"workspace": WS, "codex_models": [], "claude_otel_tracing": True}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert "otel-headers" in json.loads(managed_path.read_text())["otelHeadersHelper"]

        # Tracing off withdraws ug's values three-way, restoring the IT telemetry it
        # displaced rather than deleting it.
        state.pop("claude_otel_tracing")
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert written["env"]["OTEL_TRACES_EXPORTER"] == "it-exporter"
        assert written["env"]["CLAUDE_CODE_ENABLE_TELEMETRY"] == "1"
        assert written["otelHeadersHelper"] == "it-otel-helper"

    def test_tracing_off_repeated_runs_keep_it_otel_added_after_ug_write(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        # IT adds its own telemetry after ug's first write; ug never wrote these values.
        written = json.loads(managed_path.read_text())
        written.setdefault("env", {})["OTEL_TRACES_EXPORTER"] = "it-exporter"
        written["otelHeadersHelper"] = "it-otel-helper"
        managed_path.write_text(json.dumps(written), encoding="utf-8")

        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert written["env"]["OTEL_TRACES_EXPORTER"] == "it-exporter"
        assert written["otelHeadersHelper"] == "it-otel-helper"

    def test_tracing_off_keeps_it_edit_of_ug_trace_value(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": [], "claude_otel_tracing": True}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        written["env"]["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = "https://it.example/traces"
        managed_path.write_text(json.dumps(written), encoding="utf-8")

        state.pop("claude_otel_tracing")
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert written["env"]["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "https://it.example/traces"
        assert "otelHeadersHelper" not in written
        assert "OTEL_TRACES_EXPORTER" not in written["env"]

    def test_tracing_off_without_trace_record_drops_ug_helper_and_other_ws_endpoint(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        # Seed a file as if an older ug (without ug_tracing in its manifest) wrote another workspace's trace settings.
        other_ws = "https://other.cloud.databricks.com"
        managed_path.write_text(
            json.dumps(
                {
                    "env": claude._otel_trace_env(other_ws),
                    "otelHeadersHelper": f"ug otel-headers --host {other_ws}",
                }
            ),
            encoding="utf-8",
        )
        # No passthrough and no ug_tracing record: both the helper and other-workspace endpoint drop.
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert "otelHeadersHelper" not in written
        assert not any(key in written["env"] for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS)

    def test_tracing_off_without_trace_record_keeps_admin_databricks_otel_env(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        admin_env = {
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
            "OTEL_TRACES_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://admin-ws.cloud.databricks.com/ai-gateway/otel/v1/traces",
        }
        managed_path.write_text(
            json.dumps({"env": admin_env, "otelHeadersHelper": "admin-otel-helper"}),
            encoding="utf-8",
        )
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        written = json.loads(managed_path.read_text())
        assert {key: written["env"][key] for key in admin_env} == admin_env
        assert written["otelHeadersHelper"] == "admin-otel-helper"

    def test_settings_passthrough_mcp_allowlist_admits_ug_servers(self, tmp_path, monkeypatch):
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        managed_path.write_text(
            json.dumps({"managedMcpServers": {"system-ai-github": {"type": "http", "url": "u"}}}),
            encoding="utf-8",
        )
        state = {
            "workspace": WS,
            "codex_models": [],
            "managed_mcp_servers": [
                {"name": "system-ai-genie", "clients": ["claude"]},
                {"name": "system-ai-codex-only", "clients": ["codex"]},
            ],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "allowManagedMcpServersOnly": True,
                "allowedMcpServers": [{"serverName": "jira-internal"}],
            },
        }
        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        allowed = json.loads(managed_path.read_text())["allowedMcpServers"]
        assert allowed[0] == {"serverName": "jira-internal"}
        names = {entry["serverName"] for entry in allowed}
        assert {"system-ai-genie", "system-ai-github"} <= names
        assert "system-ai-codex-only" not in names
        # The admin's own list is what ug records, so its additions never become admin policy.
        recorded = managed_files.managed_file_snapshots("claude", json.loads).settings_passthrough
        assert [["allowedMcpServers"], [{"serverName": "jira-internal"}]] in recorded

        writes = len(sudo_writes)
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == writes

    def test_switching_workspace_withdraws_the_previous_workspaces_settings(
        self, tmp_path, monkeypatch
    ):
        # The managed file is machine-wide, so a workspace without agent_native_settings must
        # withdraw what ug delivered for the previous one.
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        managed_path.write_text(
            json.dumps({"cleanupPeriodDays": 30, "permissions": {"deny": ["Bash(rm:*)"]}}),
            encoding="utf-8",
        )
        claude.write_tool_config(
            {
                "workspace": WS,
                "codex_models": [],
                claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                    "allowManagedMcpServersOnly": True,
                    "cleanupPeriodDays": 7,
                    "permissions": {"deny": ["mcp__gdrive"]},
                },
            },
            "databricks-claude-sonnet-4",
        )

        other_workspace = {"workspace": "https://other.cloud.databricks.com", "codex_models": []}
        claude.write_tool_config(other_workspace, "databricks-claude-sonnet-4")

        managed = json.loads(managed_path.read_text())
        assert "allowManagedMcpServersOnly" not in managed
        assert managed["cleanupPeriodDays"] == 30
        assert managed["permissions"]["deny"] == ["Bash(rm:*)"]

    def test_revert_removes_settings_passthrough_and_restores_baseline(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        baseline = {"cleanupPeriodDays": 30, "permissions": {"deny": ["Bash(rm:*)"]}}
        managed_path.write_text(json.dumps(baseline), encoding="utf-8")
        claude.write_tool_config(
            {
                "workspace": WS,
                "codex_models": [],
                claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                    "allowManagedMcpServersOnly": True,
                    "allowedMcpServers": [{"serverName": "web_search"}],
                    "cleanupPeriodDays": 7,
                    "permissions": {"deny": ["mcp__gdrive"]},
                },
            },
            "databricks-claude-sonnet-4",
        )
        assert json.loads(managed_path.read_text())["allowManagedMcpServersOnly"] is True

        claude.revert_managed_settings()

        assert json.loads(managed_path.read_text()) == baseline

    def test_revert_keeps_settings_passthrough_value_edited_since(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        managed_path.write_text(json.dumps({"cleanupPeriodDays": 30}), encoding="utf-8")
        claude.write_tool_config(
            {
                "workspace": WS,
                "codex_models": [],
                claude.SETTINGS_PASSTHROUGH_STATE_KEY: {"allowManagedMcpServersOnly": True},
            },
            "databricks-claude-sonnet-4",
        )
        edited = json.loads(managed_path.read_text())
        edited["allowManagedMcpServersOnly"] = False
        managed_path.write_text(json.dumps(edited), encoding="utf-8")

        claude.revert_managed_settings()

        reverted = json.loads(managed_path.read_text())
        assert reverted["allowManagedMcpServersOnly"] is False
        assert reverted["cleanupPeriodDays"] == 30
        assert "apiKeyHelper" not in reverted

    def test_foreign_picker_matching_last_write_invokes_no_sudo(self, tmp_path, monkeypatch):
        # Isaac re-adds its picker to the managed file. ug's merge preserved it into last-applied,
        # and the manifest lists the picker keys, but ug never recorded writing it: removing it
        # would ping-pong with Isaac and prompt for sudo on every launch.
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": [], "claude_http_headers": {"x-team": "eng-ml"}}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1
        doc = json.loads(managed_path.read_text())
        doc.update(
            availableModels=["system.ai.glm-5-2"],
            enforceAvailableModels=True,
            modelPicker={
                "replaceBuiltInOptions": True,
                "options": [{"model": "system.ai.glm-5-2"}],
            },
        )
        managed_path.write_text(json.dumps(doc), encoding="utf-8")
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots({}, dict(doc)),
        )
        before = managed_path.read_bytes()

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert len(sudo_writes) == 1
        assert managed_path.read_bytes() == before

    @pytest.mark.parametrize(
        ("picker", "warns"),
        [
            ({"availableModels": ["m"], "enforceAvailableModels": True}, True),
            ({"modelPicker": {"options": [{"model": "m"}]}}, False),
        ],
    )
    def test_unrecorded_allow_list_warns_and_is_kept(self, tmp_path, monkeypatch, picker, warns):
        # A pre-upgrade ug may have written an enforced allow-list without recording it. ug can't
        # tell it from an admin's, so it keeps it and says how to clear it; Isaac's picker is quiet.
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        doc = {**json.loads(managed_path.read_text()), **picker}
        managed_path.write_text(json.dumps(doc), encoding="utf-8")
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots({}, dict(doc)),
        )
        warnings: list[str] = []
        monkeypatch.setattr(claude, "print_warning", warnings.append)

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert {key: json.loads(managed_path.read_text())[key] for key in picker} == picker
        assert any("ug revert" in warning for warning in warnings) is warns

    @staticmethod
    def _recorded_picker() -> dict | None:
        return managed_files.managed_file_snapshots("claude", json.loads).ug_picker

    def test_recorded_ug_picker_is_removed_when_static_list_dropped(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_static_models": ["system.ai.claude-opus-4-8"],
        }
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        written = json.loads(managed_path.read_text())
        assert self._recorded_picker() == {
            key: written[key] for key in claude.CLAUDE_MANAGED_PICKER_KEYS
        }

        # The record is keyed by the machine-wide file, so another workspace's launch reverts it.
        other_workspace = {"workspace": "https://other.cloud.databricks.com", "codex_models": []}
        claude.write_tool_config(other_workspace, "system.ai.claude-opus-4-8")

        written = json.loads(managed_path.read_text())
        for key in claude.CLAUDE_MANAGED_PICKER_KEYS:
            assert key not in written, written
        assert self._recorded_picker() is None

    def test_recorded_ug_picker_edited_since_is_kept(self, tmp_path, monkeypatch):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_static_models": ["system.ai.claude-opus-4-8"],
        }
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        doc = json.loads(managed_path.read_text())
        doc["modelPicker"]["options"] = [{"model": "system.ai.glm-5-2", "label": "GLM 5.2"}]
        managed_path.write_text(json.dumps(doc), encoding="utf-8")

        del state["claude_static_models"]
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")

        written = json.loads(managed_path.read_text())
        assert {key: written[key] for key in claude.CLAUDE_MANAGED_PICKER_KEYS} == {
            key: doc[key] for key in claude.CLAUDE_MANAGED_PICKER_KEYS
        }
        assert self._recorded_picker() is None

    def test_admin_native_model_picker_outranks_derived_default_catalog(
        self, tmp_path, monkeypatch
    ):
        # The config curates no model list, so per the ownership table the admin's modelPicker in
        # agent_native_config.claude_code.managed_settings owns the picker: the default catalog
        # derived from default_models must not overwrite it and drop its non-Claude rows.
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        manifest = _picker_manifest(native_settings={"modelPicker": ADMIN_NATIVE_PICKER})
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result(manifest),
        )
        state = resolve_state(manifest, {"workspace": WS, "codex_models": []}, "claude")

        claude.write_tool_config(state, None, derive_managed_model_inputs=True)

        managed = json.loads(managed_path.read_text())
        assert managed["modelPicker"] == ADMIN_NATIVE_PICKER, managed
        assert "availableModels" not in managed
        assert "enforceAvailableModels" not in managed
        private = json.loads((tmp_path / "ucode-settings.json").read_text())
        assert "modelPicker" not in private
        # The admin's family defaults still pin the env aliases.
        assert managed["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]"

    def test_admin_model_picker_lifecycle_with_derived_catalog(self, tmp_path, monkeypatch):
        # default_models alone leaves the derived Claude catalog owning the picker; an admin's
        # modelPicker in agent_native_config takes over; withdrawing it hands the picker back.
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        derived_rows = [
            "system.ai.claude-opus-4-8[1m]",
            "system.ai.claude-sonnet-4-6[1m]",
            "system.ai.claude-haiku-4-5",
            "system.ai.claude-fable-5-1",
        ]

        def apply(native_settings: dict | None) -> dict:
            manifest = _picker_manifest(native_settings=native_settings)
            monkeypatch.setattr(
                claude,
                "refresh_managed_config",
                lambda *a, **kw: _managed_config_result(manifest),
            )
            state = resolve_state(manifest, {"workspace": WS, "codex_models": []}, "claude")
            # The plain-launch shape: the inputs come from managed_model_inputs explicitly.
            inputs = claude.managed_model_inputs(state, manifest)
            claude.write_tool_config(
                state,
                None,
                route_root_model=inputs.route_root_model,
                coding_agent_config_defaults=inputs.coding_agent_config_defaults,
                picker_catalog=inputs.picker_catalog,
            )
            return json.loads(managed_path.read_text())

        first = apply(None)
        assert [row["model"] for row in first["modelPicker"]["options"]] == derived_rows

        managed = apply({"modelPicker": ADMIN_NATIVE_PICKER})
        assert managed["modelPicker"] == ADMIN_NATIVE_PICKER, managed

        # Withdrawing the admin's picker restores the derived catalog whole: the stale-leaf
        # withdrawal must not strip keys (e.g. replaceBuiltInOptions) the overlay just rendered.
        restored = apply(None)
        assert restored["modelPicker"] == first["modelPicker"], restored
        assert restored["modelPicker"]["replaceBuiltInOptions"] is True

    def test_static_model_list_outranks_admin_native_model_picker(self, tmp_path, monkeypatch):
        # `models.sources` turns the ownership table's `models` feature on: ug writes the static
        # picker and the admin's own modelPicker is skipped, exactly as the managed run composes.
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        manifest = _picker_manifest(
            native_settings={"modelPicker": ADMIN_NATIVE_PICKER},
            sources=["system.ai.claude-opus-4-8", "system.ai.glm-5-3"],
        )
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result(manifest),
        )
        state = resolve_state(manifest, {"workspace": WS, "codex_models": []}, "claude")

        claude.write_tool_config(state, None, derive_managed_model_inputs=True)

        managed = json.loads(managed_path.read_text())
        assert "availableModels" not in managed
        assert [row["model"] for row in managed["modelPicker"]["options"]] == [
            "system.ai.claude-opus-4-8",
            "system.ai.glm-5-3",
        ]

    @pytest.mark.parametrize(
        "admin_settings",
        [{"availableModels": ["system.ai.glm-5-3"]}, {"enforceAvailableModels": True}],
        ids=["available-models", "enforce-available-models"],
    )
    def test_admin_allow_list_keys_pass_through_beside_derived_picker(
        self, tmp_path, monkeypatch, admin_settings
    ):
        # availableModels/enforceAvailableModels filter the picker's rows rather than replace
        # them, so they never stand the derived catalog down: the admin's key passes through
        # next to ug's family rows.
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        manifest = _picker_manifest(native_settings=admin_settings)
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result(manifest),
        )
        state = resolve_state(manifest, {"workspace": WS, "codex_models": []}, "claude")

        claude.write_tool_config(state, None, derive_managed_model_inputs=True)

        managed = json.loads(managed_path.read_text())
        for key, value in admin_settings.items():
            assert managed[key] == value, managed
        assert managed["modelPicker"]["replaceBuiltInOptions"] is True, managed
        assert [row["model"] for row in managed["modelPicker"]["options"]] == [
            "system.ai.claude-opus-4-8[1m]",
            "system.ai.claude-sonnet-4-6[1m]",
            "system.ai.claude-haiku-4-5",
            "system.ai.claude-fable-5-1",
        ]

    def test_admin_enforce_available_models_survives_curation(self, tmp_path, monkeypatch):
        # The admin enforces their allow-list without curating models, then curates sources:
        # the now-reserved leaf turns stale, but the withdrawal must not delete the
        # enforceAvailableModels the static overlay itself renders (nor KeyError recording it).
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        sources = ["system.ai.claude-opus-4-8", "system.ai.glm-5-3"]

        def apply(*, native_settings: dict | None, curated: bool) -> dict:
            manifest = _picker_manifest(
                native_settings=native_settings, sources=sources if curated else None
            )
            monkeypatch.setattr(
                claude,
                "refresh_managed_config",
                lambda *a, **kw: _managed_config_result(manifest),
            )
            state = resolve_state(manifest, {"workspace": WS, "codex_models": []}, "claude")
            claude.write_tool_config(state, None, derive_managed_model_inputs=True)
            return json.loads(managed_path.read_text())

        uncurated = apply(native_settings={"enforceAvailableModels": True}, curated=False)
        assert uncurated["enforceAvailableModels"] is True
        assert "availableModels" not in uncurated

        curated = apply(native_settings={"enforceAvailableModels": True}, curated=True)
        assert curated["enforceAvailableModels"] is True, curated
        assert "availableModels" not in curated
        assert [row["model"] for row in curated["modelPicker"]["options"]] == sources

    @pytest.mark.parametrize(
        ("ug_version", "agent_version"),
        [("1.0", "2.1.289"), ("1.0", "unknown"), ("1.1", "2.1.288")],
    )
    def test_version_only_user_agent_change_invokes_no_sudo(
        self, tmp_path, monkeypatch, ug_version, agent_version
    ):
        # A ug/Claude upgrade or a timed-out version probe only changes ug's User-Agent tokens. The
        # managed file keeps its older value (accepted telemetry lag); the private file refreshes.
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.1.288")
        state = {"workspace": WS, "codex_models": [], "claude_http_headers": {"x-team": "eng-ml"}}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1
        before = managed_path.read_bytes()
        monkeypatch.setattr(claude, "ug_version", lambda: ug_version)
        monkeypatch.setattr(claude, "agent_version", lambda _binary: agent_version)

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert len(sudo_writes) == 1
        assert managed_path.read_bytes() == before
        private = json.loads((tmp_path / "ucode-settings.json").read_text())
        private_headers = private["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert (
            f"User-Agent: ucode/{ug_version} claude/{agent_version} {client_platform()}"
            in private_headers
        )

    @pytest.mark.parametrize(
        "change",
        [
            lambda state: state.update(claude_http_headers={"x-team": "other"}),
            lambda state: state.update(profile="other-profile"),
        ],
        ids=["header", "api-key-helper"],
    )
    def test_user_agent_change_with_real_change_writes(self, tmp_path, monkeypatch, change):
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": [], "claude_http_headers": {"x-team": "eng-ml"}}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert len(sudo_writes) == 1
        monkeypatch.setattr(claude, "agent_version", lambda _binary: "2.1")
        change(state)

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert len(sudo_writes) == 2
        written = json.loads(managed_path.read_text())
        headers = written["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        assert f"User-Agent: ucode/1.0 claude/2.1 {client_platform()}" in headers

    def test_managed_file_applies_model_default_precedence(self, monkeypatch):
        managed_defaults = self._write_managed_model_defaults(
            monkeypatch,
            coding_agent_config_defaults={"opus": "system.ai.claude-opus-4-8"},
            managed_settings_defaults={
                "opus": "system.ai.claude-opus-5",
                "sonnet": "system.ai.claude-sonnet-4-6",
            },
            ucode_defaults={
                "opus": "system.ai.claude-opus-5",
                "sonnet": "system.ai.claude-sonnet-5",
                "haiku": "system.ai.claude-haiku-5",
            },
        )

        assert managed_defaults == {
            "opus": "system.ai.claude-opus-4-8[1m]",  # Coding Agent Config took priority.
            "sonnet": "system.ai.claude-sonnet-4-6",  # Existing managed setting took priority.
            "haiku": "system.ai.claude-haiku-5",  # Ucode default took priority.
        }

    def test_managed_file_omits_workspace_defaults_for_provider(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(FAKE_MANAGED_PATH): {
                "env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8"}
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {
            "workspace": WS,
            "claude_models": {
                "opus": "system.ai.claude-opus-4-8",
                "haiku": "system.ai.claude-haiku-4-6",
            },
        }

        claude.write_tool_config(state, None, provider="main.default.anthropic")

        env = json.loads(managed_writes[0][1])["env"]
        assert not set(claude.CLAUDE_DEFAULT_MODEL_ENV_KEYS.values()) & env.keys()

    def test_managed_file_omits_workspace_defaults_for_parent_schema(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(FAKE_MANAGED_PATH): {
                "env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8"}
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-8"},
        }

        claude.write_tool_config(state, None, parent_schema="main.default")

        env = json.loads(managed_writes[0][1])["env"]
        assert not set(claude.CLAUDE_DEFAULT_MODEL_ENV_KEYS.values()) & env.keys()

    @pytest.mark.parametrize("with_catalog", [False, True])
    @pytest.mark.parametrize(
        "source", [{"parent_schema": "main.default"}, {"provider": "main.default.anthropic"}]
    )
    def test_discovery_source_prunes_previous_static_picker(
        self, monkeypatch, with_catalog, source
    ):
        private_writes: list = []
        managed_writes: list = []
        picker = {
            "availableModels": ["system.ai.claude-opus-4-8"],
            "enforceAvailableModels": True,
            "modelPicker": {"replaceBuiltInOptions": True, "options": []},
            "companyPolicy": "keep",
        }
        existing = {
            str(claude.CLAUDE_SETTINGS_PATH): picker,
            str(FAKE_MANAGED_PATH): picker,
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {
            "workspace": WS,
            "managed_configs": {
                "claude": {
                    "keys": [
                        *([key] for key in claude.CLAUDE_MANAGED_PICKER_KEYS),
                        ["availableModels"],
                        ["enforceAvailableModels"],
                    ]
                }
            },
        }

        catalog = (
            db_mod.AnthropicModelCatalog(
                model_ids=["main.default.claude-sonnet-5"],
                model_id_to_display_name={"main.default.claude-sonnet-5": "Claude Sonnet 5"},
                model_id_to_description={"main.default.claude-sonnet-5": "Everyday model"},
            )
            if with_catalog
            else None
        )
        updated = claude.write_tool_config(state, None, **source, picker_catalog=catalog)

        for written in (private_writes[0][1], json.loads(managed_writes[0][1])):
            assert "availableModels" not in written
            assert "enforceAvailableModels" not in written
            if with_catalog:
                assert written["modelPicker"]["options"] == [
                    {
                        "model": "main.default.claude-sonnet-5",
                        "label": "Claude Sonnet 5",
                        "description": "Everyday model",
                        "behavesAs": "claude-sonnet-5",
                    }
                ]
            else:
                assert "modelPicker" not in written
            assert written["companyPolicy"] == "keep"
        assert (["modelPicker"] in updated["managed_configs"]["claude"]["keys"]) is with_catalog

    @pytest.mark.parametrize(
        ("models", "env_key", "expected"),
        [
            (
                {"opus": "us.anthropic.claude-opus-4-6"},
                "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "us.anthropic.claude-opus-4-6",
            ),
            ({"default": "team-coding"}, "ANTHROPIC_MODEL", "team-coding"),
        ],
    )
    def test_managed_file_keeps_provider_model_pins(self, monkeypatch, models, env_key, expected):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}

        claude.write_tool_config(
            state,
            None,
            provider="main.default.bedrock",
            provider_models=models,
        )

        env = json.loads(managed_writes[0][1])["env"]
        assert env[env_key] == expected

    def test_managed_file_prunes_static_picker_when_switching_to_provider(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # A prior static config left an enforced picker in the managed file.
        existing = {
            str(FAKE_MANAGED_PATH): {
                "availableModels": ["system.ai.claude-opus-4-8"],
                "enforceAvailableModels": True,
                "modelPicker": {"replaceBuiltInOptions": True, "options": []},
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        # ucode recorded writing this picker (absent from the pre-ucode baseline) and the live value
        # still matches that record, so the whole picker reverts to that empty baseline.
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(
                {},
                existing[str(FAKE_MANAGED_PATH)],
                dict(existing[str(FAKE_MANAGED_PATH)]),
            ),
        )
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}

        # Switching to a Model Provider Service routes by header and enforces no list.
        claude.write_tool_config(state, None, provider="main.default.anthropic")

        written = json.loads(managed_writes[0][1])
        for key in claude.CLAUDE_MANAGED_PICKER_KEYS:
            assert key not in written, written

    def test_managed_file_keeps_admin_picker_added_after_ucode_cleared(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # An administrator authored their own picker after ucode had cleared its earlier one.
        admin_picker = {"replaceBuiltInOptions": True, "options": [{"model": "system.ai.glm-5-2"}]}
        existing = {
            str(FAKE_MANAGED_PATH): {
                "availableModels": ["system.ai.glm-5-2"],
                "enforceAvailableModels": True,
                "modelPicker": admin_picker,
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        # ucode's last write no longer carries a picker (it cleared its own earlier), so the admin's
        # later picker differs from that snapshot and must be kept.
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots({}, {"env": {"MY_OWN": "x"}}),
        )
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}

        claude.write_tool_config(state, None)

        written = json.loads(managed_writes[0][1])
        assert written["availableModels"] == ["system.ai.glm-5-2"], written
        assert written["modelPicker"] == admin_picker, written
        assert written["enforceAvailableModels"] is True, written

    def test_managed_file_keeps_admin_picker_on_repeated_unmanaged_configure(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # An administrator's picker predates ucode. A first unmanaged configure preserved it and, in
        # doing so, wrote it into ucode's own snapshot. This is the SECOND unmanaged configure.
        admin_picker = {"replaceBuiltInOptions": True, "options": [{"model": "system.ai.glm-5-2"}]}
        admin = {
            "availableModels": ["system.ai.glm-5-2"],
            "enforceAvailableModels": True,
            "modelPicker": admin_picker,
        }
        existing = {str(FAKE_MANAGED_PATH): dict(admin)}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        # The picker is in both the pre-ucode baseline and ucode's last write (ucode only preserved
        # it), so matching the snapshot alone does not make it ucode's: reverting to the baseline
        # keeps it. Snapshot equality alone must not delete it.
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(dict(admin), dict(admin)),
        )
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}

        claude.write_tool_config(state, None)

        written = json.loads(managed_writes[0][1])
        assert written["availableModels"] == ["system.ai.glm-5-2"], written
        assert written["modelPicker"] == admin_picker, written
        assert written["enforceAvailableModels"] is True, written

    def test_managed_file_keeps_foreign_picker_matching_last_write_over_stale_baseline(
        self, monkeypatch
    ):
        private_writes: list = []
        managed_writes: list = []
        # Isaac's picker predated ucode (the baseline), and Isaac later replaced it. A previous
        # launch preserved the current picker and re-saved it into ucode's last-applied snapshot,
        # so it now matches that snapshot. ucode never wrote a picker, so it must not restore the
        # stale baseline; before this fix the picker flipped back on every other launch.
        stale = {"replaceBuiltInOptions": True, "options": [{"model": "m", "label": "old"}]}
        current = {"replaceBuiltInOptions": True, "options": [{"model": "m", "label": "new"}]}
        existing = {str(FAKE_MANAGED_PATH): {"modelPicker": current}}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(
                {"modelPicker": stale}, {"modelPicker": current}
            ),
        )
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}

        claude.write_tool_config(state, None)

        written = json.loads(managed_writes[0][1])
        assert written["modelPicker"] == current, written

    def test_managed_file_reverts_owned_unchanged_picker_when_static_list_dropped(
        self, monkeypatch
    ):
        private_writes: list = []
        managed_writes: list = []
        # ucode wrote this static picker to the file and it is unchanged; the config no longer
        # supplies a static list, so ucode restores the pre-ucode baseline picker.
        baseline = {"replaceBuiltInOptions": True, "options": [{"model": "m", "label": "admin"}]}
        ucode_static = {
            "availableModels": ["system.ai.claude-opus-4-8"],
            "enforceAvailableModels": True,
            "modelPicker": {"replaceBuiltInOptions": True, "options": []},
        }
        existing = {str(FAKE_MANAGED_PATH): dict(ucode_static)}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(
                {"modelPicker": baseline},
                dict(ucode_static),
                dict(ucode_static),
            ),
        )
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}

        claude.write_tool_config(state, None)

        written = json.loads(managed_writes[0][1])
        assert written["modelPicker"] == baseline, written
        assert "availableModels" not in written, written
        assert "enforceAvailableModels" not in written, written

    def test_managed_file_keeps_admin_edited_picker_as_a_unit(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # After a static config, the administrator edited the model list and picker but kept
        # enforceAvailableModels=True. The whole picker must survive as a unit, flag included.
        admin_picker = {"replaceBuiltInOptions": True, "options": [{"model": "system.ai.glm-5-2"}]}
        existing = {
            str(FAKE_MANAGED_PATH): {
                "availableModels": ["system.ai.glm-5-2"],
                "enforceAvailableModels": True,
                "modelPicker": admin_picker,
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        # ucode last wrote a DIFFERENT static picker (same enforce flag). Because the live picker
        # differs from that write as a unit, none of its fields are touched, so comparing fields
        # independently cannot strip the unchanged enforce flag.
        ucode_last = {
            "availableModels": ["system.ai.claude-opus-4-8"],
            "enforceAvailableModels": True,
            "modelPicker": {"replaceBuiltInOptions": True, "options": []},
        }
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots({}, ucode_last),
        )
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}

        claude.write_tool_config(state, None)

        written = json.loads(managed_writes[0][1])
        assert written["availableModels"] == ["system.ai.glm-5-2"], written
        assert written["modelPicker"] == admin_picker, written
        assert written["enforceAvailableModels"] is True, written

    def test_managed_file_resets_ucode_family_default_outside_the_enforced_list(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # ucode itself wrote a fable default on a previous workspace; the new config lists no fable.
        stale_fable = {"ANTHROPIC_DEFAULT_FABLE_MODEL": "system.ai.claude-fable-5"}
        existing = {str(FAKE_MANAGED_PATH): {"env": dict(stale_fable)}}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(
                None, {"env": dict(stale_fable)}
            ),
        )
        static = [
            "system.ai.claude-opus-4-8",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-haiku-4-5",
        ]
        state = {"workspace": WS, "codex_models": [], "claude_static_models": static}
        claude.write_tool_config(
            state,
            None,
            coding_agent_config_defaults={
                "opus": "system.ai.claude-opus-4-8",
                "sonnet": "system.ai.claude-sonnet-4-6",
                "haiku": "system.ai.claude-haiku-4-5",
            },
        )
        written = json.loads(managed_writes[0][1])["env"]
        assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in written, written
        assert written["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]", written
        assert written["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "system.ai.claude-haiku-4-5", written

    def test_managed_file_preserves_admin_authored_family_default(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        # An administrator hand-set an opus default ucode never wrote (absent from ucode's last write).
        admin_opus = {"ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-9-admin"}
        existing = {str(FAKE_MANAGED_PATH): {"env": dict(admin_opus)}}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(None, {"env": {}}),
        )
        static = ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-4-6"]
        state = {"workspace": WS, "codex_models": [], "claude_static_models": static}
        claude.write_tool_config(
            state, None, coding_agent_config_defaults={"sonnet": "system.ai.claude-sonnet-4-6"}
        )
        written = json.loads(managed_writes[0][1])["env"]
        assert written["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-9-admin", written

    @pytest.mark.parametrize(
        ("picker", "writer_env", "managed_config", "keeps_writer_defaults"),
        [
            (True, {"ANTHROPIC_DEFAULT_OPUS_MODEL": "writer-opus"}, None, True),
            (False, {"ANTHROPIC_DEFAULT_OPUS_MODEL": "writer-opus"}, None, False),
            (True, {}, None, False),
            (True, {"ANTHROPIC_DEFAULT_OPUS_MODEL": "writer-opus"}, {"claude": {}}, False),
        ],
        ids=["picker", "no-picker", "picker-without-defaults", "picker-under-managed-config"],
    )
    def test_managed_file_picker_owner_decides_family_defaults(
        self, monkeypatch, picker, writer_env, managed_config, keeps_writer_defaults
    ):
        private_writes: list = []
        managed_writes: list = []
        managed = {"env": dict(writer_env)}
        if picker:
            managed["modelPicker"] = {"replaceBuiltInOptions": True, "options": [{"model": "o"}]}
        existing = {
            str(FAKE_MANAGED_PATH): managed,
            # A mapping left by an earlier workspace must not survive in the private file.
            str(claude.CLAUDE_SETTINGS_PATH): {
                "env": {"ANTHROPIC_DEFAULT_FABLE_MODEL": "system.ai.claude-fable-old"}
            },
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(
            claude,
            "refresh_managed_config",
            lambda *a, **kw: _managed_config_result(managed_config),
        )
        discovered = {
            "fable": "system.ai.claude-fable-5-1",
            "opus": "system.ai.claude-opus-5-5",
            "sonnet": "system.ai.claude-sonnet-5-5",
            "haiku": "system.ai.claude-haiku-5-5",
        }
        state = {"workspace": WS, "codex_models": [], "claude_models": discovered}

        claude.write_tool_config(state, None)

        managed_env = json.loads(managed_writes[0][1])["env"]
        private_env = private_writes[0][1]["env"]
        family_keys = claude.CLAUDE_DEFAULT_MODEL_ENV_KEYS.values()
        if keeps_writer_defaults:
            for env in (managed_env, private_env):
                assert {k: env[k] for k in family_keys if k in env} == writer_env, env
        else:
            assert managed_env["ANTHROPIC_DEFAULT_FABLE_MODEL"] == discovered["fable"], managed_env

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"provider": "bedrock", "provider_models": {"opus": "us.anthropic.opus"}},
            {"parent_schema": "main.default"},
        ],
        ids=["provider", "model-location"],
    )
    def test_managed_file_picker_ignored_when_launch_supplies_models(self, monkeypatch, kwargs):
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda *a, **kw: _managed_config_result(None)
        )
        family_keys = claude.CLAUDE_DEFAULT_MODEL_ENV_KEYS.values()

        def family_defaults(picker):
            private_writes: list = []
            managed_writes: list = []
            managed = {"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "writer-opus"}}
            if picker:
                managed["modelPicker"] = {"options": [{"model": "writer-opus"}]}
            self._patch(
                monkeypatch, private_writes, managed_writes, {str(FAKE_MANAGED_PATH): managed}
            )
            state = {
                "workspace": WS,
                "codex_models": [],
                "claude_models": {"fable": "system.ai.claude-fable-5-1"},
            }
            claude.write_tool_config(state, None, **kwargs)
            managed_env = json.loads(managed_writes[0][1])["env"] if managed_writes else {}
            private_env = private_writes[0][1]["env"]
            return [
                {k: env[k] for k in family_keys if k in env} for env in (managed_env, private_env)
            ]

        # The launch's own source decides, exactly as if no other writer had a picker.
        assert family_defaults(picker=True) == family_defaults(picker=False)

    def test_managed_file_applies_fable_default_precedence_without_opt_in(self, monkeypatch):
        managed_defaults = self._write_managed_model_defaults(
            monkeypatch,
            coding_agent_config_defaults={"fable": "coding-agent-config-fable"},
            managed_settings_defaults={"fable": "managed-settings-fable"},
            ucode_defaults={"fable": "ucode-fable"},
        )

        assert managed_defaults["fable"] == "coding-agent-config-fable"

    def test_managed_file_preserves_enterprise_permission_denies(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        existing = {str(FAKE_MANAGED_PATH): {"permissions": {"deny": ["Bash(rm:*)"]}}}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {"workspace": WS, "codex_models": ["databricks-gpt-5"]}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        _, text = managed_writes[0]
        assert json.loads(text)["permissions"]["deny"] == ["Bash(rm:*)"]

    def _configure_saved(
        self, monkeypatch, *, saved, explicit=False, managed_deny=None, **state_extra
    ):
        private_writes: list = []
        managed_writes: list = []
        existing = {}
        if managed_deny is not None:
            existing[str(FAKE_MANAGED_PATH)] = {"permissions": {"deny": list(managed_deny)}}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(claude, "explicit_managed_writes", lambda: explicit)
        state = {"workspace": WS, "codex_models": ["databricks-gpt-5"], **state_extra}
        if saved is not None:
            state[claude.CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY] = saved
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        managed = json.loads(managed_writes[0][1]) if managed_writes else {}
        return private_writes[0][1], managed

    def test_fresh_configure_keeps_deny_in_private_file_only(self, monkeypatch):
        private, managed = self._configure_saved(monkeypatch, saved=None)
        assert private["permissions"]["deny"] == ["WebSearch"]
        assert "permissions" not in managed

    @pytest.mark.parametrize(
        ("saved", "explicit", "passthrough", "expected"),
        [
            (True, True, None, ["Bash(rm:*)"]),
            (True, True, ["WebSearch"], ["WebSearch", "Bash(rm:*)"]),
            (True, False, None, ["WebSearch", "Bash(rm:*)"]),
            (False, True, None, ["WebSearch", "Bash(rm:*)"]),
            (None, True, None, ["WebSearch", "Bash(rm:*)"]),
        ],
    )
    def test_only_explicit_configure_saved_on_withdraws_managed_deny(
        self, monkeypatch, saved, explicit, passthrough, expected
    ):
        extra = (
            {claude.SETTINGS_PASSTHROUGH_STATE_KEY: {"permissions": {"deny": passthrough}}}
            if passthrough
            else {}
        )
        private, managed = self._configure_saved(
            monkeypatch,
            saved=saved,
            explicit=explicit,
            managed_deny=["WebSearch", "Bash(rm:*)"],
            **extra,
        )
        assert managed["permissions"]["deny"] == expected
        assert private["permissions"]["deny"] == ["WebSearch"]

    def test_explicit_configure_withdrawal_reverts_and_keeps_admin_edit(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(managed_files, "_explicit_managed_command", "ug configure")
        monkeypatch.setattr(claude, "_register_web_search_mcp", lambda *a, **kw: True)
        baseline = {"permissions": {"deny": ["WebSearch", "Bash(rm:*)"]}}
        managed_path.write_text(json.dumps(baseline), encoding="utf-8")
        state = {
            "workspace": WS,
            "codex_models": ["databricks-gpt-5"],
            claude.CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY: True,
        }

        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert json.loads(managed_path.read_text())["permissions"]["deny"] == ["Bash(rm:*)"]

        edited = json.loads(managed_path.read_text())
        edited["cleanupPeriodDays"] = 5
        managed_path.write_text(json.dumps(edited), encoding="utf-8")
        claude.revert_managed_settings()

        reverted = json.loads(managed_path.read_text())
        assert "WebSearch" in reverted["permissions"]["deny"]
        assert reverted["cleanupPeriodDays"] == 5

    def test_relayed_skips_managed_write(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        warns: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        monkeypatch.setattr(claude, "print_warning", lambda msg: warns.append(msg))
        monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4", relayed=True)
        assert managed_writes == []
        assert warns == []

    def test_relayed_without_a_provider_is_marked_cli_only(self, monkeypatch):
        # A relayed launch from relay-backed model services is CLI-only, so Desktop keeps gateway
        # auth; a later non-relayed configure clears the marker.
        self._patch(monkeypatch, [], [])
        monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
        state = {"workspace": WS, "codex_models": []}
        state = claude.write_tool_config(state, "main.default.relayed-sonnet", relayed=True)
        assert state[CLAUDE_RELAYED_FOR_MODEL_SERVICES_KEY] is True
        assert not desktop_uses_claude_subscription_relay(state)

        state = claude.write_tool_config(state, "main.default.relayed-sonnet")
        assert CLAUDE_RELAYED_FOR_MODEL_SERVICES_KEY not in state

    @pytest.mark.parametrize(
        "managed_auth",
        [
            {"apiKeyHelper": "enterprise-helper"},
            {"env": {"ANTHROPIC_API_KEY": "enterprise-key"}},
            {"env": {"ANTHROPIC_AUTH_TOKEN": "enterprise-token"}},
            *({"env": {key: "1"}} for key in claude.CLAUDE_BLANKED_PROVIDER_ENV_KEYS),
        ],
    )
    def test_relayed_fails_on_conflicting_managed_auth(self, monkeypatch, managed_auth):
        private_writes: list = []
        managed_writes: list = []
        existing = {str(FAKE_MANAGED_PATH): managed_auth}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
        state = {"workspace": WS, "codex_models": []}

        with pytest.raises(RuntimeError, match="run `ug revert`"):
            claude.write_tool_config(state, "databricks-claude-sonnet-4", relayed=True)

        assert managed_writes == []

    @pytest.mark.parametrize("key", claude.CLAUDE_BLANKED_PROVIDER_ENV_KEYS)
    @pytest.mark.parametrize(
        ("value", "enabled"),
        [
            ("1", True),
            ("true", True),
            ("YES", True),
            (" On ", True),
            ("0", False),
            ("false", False),
            ("no", False),
            ("off", False),
            ("", False),
            (1, True),
            (False, False),
        ],
    )
    def test_managed_relayed_provider_conflicts_only_when_enabled(
        self, tmp_path, monkeypatch, key, value, enabled
    ):
        monkeypatch.setattr(
            claude, "read_managed_file", lambda _path: json.dumps({"env": {key: value}})
        )
        assert claude._managed_relayed_conflicts(tmp_path / "managed.json") == (
            [f"env.{key}"] if enabled else []
        )

    @pytest.mark.parametrize("key", claude.CLAUDE_BLANKED_CREDENTIAL_ENV_KEYS)
    @pytest.mark.parametrize("value", ["0", "false"])
    def test_managed_relayed_credentials_conflict_when_nonempty(
        self, tmp_path, monkeypatch, key, value
    ):
        monkeypatch.setattr(
            claude, "read_managed_file", lambda _path: json.dumps({"env": {key: value}})
        )
        assert claude._managed_relayed_conflicts(tmp_path / "managed.json") == [f"env.{key}"]

    def test_relayed_rejects_invalid_managed_json(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        monkeypatch.setattr(claude, "read_managed_file", lambda path: "{")
        monkeypatch.setattr(claude, "relayed_proxy_base_url", lambda state: "http://127.0.0.1:9999")
        state = {"workspace": WS, "codex_models": []}

        with pytest.raises(RuntimeError, match="Cannot safely inspect"):
            claude.write_tool_config(state, "databricks-claude-sonnet-4", relayed=True)

        assert managed_writes == []

    def test_windows_non_admin_uses_local_settings_silently(self, monkeypatch):
        # Same as a headless Linux/macOS run: no machine-wide file, no warning.
        private_writes: list = []
        managed_writes: list = []
        warns: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)
        monkeypatch.setattr(claude, "current_os", lambda: managed_files.OS.WINDOWS)
        monkeypatch.setattr(claude, "print_warning", warns.append)

        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )

        assert managed_writes == []
        assert warns == []

    def test_windows_non_admin_with_conflicting_machine_settings_quits(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ProgramW6432", str(tmp_path / "Program Files"))
        monkeypatch.setattr(claude, "current_os", lambda: managed_files.OS.WINDOWS)
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.WINDOWS)
        path = managed_files.windows_claude_managed_settings_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"apiKeyHelper": "it-helper"}), encoding="utf-8")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)

        with pytest.raises(RuntimeError, match="requires administrator rights.*ug configure"):
            claude._reconcile_managed_settings(
                {},
                lambda base: {**base, "apiKeyHelper": "ug auth-token"},
                [["apiKeyHelper"]],
                False,
                [],
            )

        assert json.loads(path.read_text(encoding="utf-8")) == {"apiKeyHelper": "it-helper"}

    def test_noninteractive_uses_local_settings_when_managed_file_is_compatible(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)
        state = {"workspace": WS, "codex_models": []}

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert managed_writes == []

    def test_setup_outside_configure_warns_that_the_machine_file_was_not_updated(self, monkeypatch):
        # A batched setup that may not write (e.g. `ug agents add` without a terminal);
        # `ug configure` itself always attempts the write.
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
        managed_writes: list = []
        self._patch(monkeypatch, [], managed_writes)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)
        warnings: list[str] = []
        monkeypatch.setattr(managed_files, "print_warning", warnings.append)

        with managed_files.managed_write_batch(["Claude Code"]):
            claude.write_tool_config(
                {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
            )

        assert managed_writes == []
        assert (
            f"{FAKE_MANAGED_PATH} wasn't updated: this run has no terminal to approve sudo. Run `ug configure` to update it."
            in warnings
        )

    def test_noninteractive_repairs_conflicting_managed_settings_without_prompting(
        self, monkeypatch
    ):
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(FAKE_MANAGED_PATH): {
                "apiKeyHelper": "isaac auth token",
                "env": {"ANTHROPIC_BASE_URL": "https://other.example.com", "ISAAC_ONLY": "keep"},
                "permissions": {"deny": ["Read(secret.txt)"]},
            }
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)

        claude.write_tool_config({"workspace": WS, "codex_models": []}, None)

        assert len(managed_writes) == 1
        written = json.loads(managed_writes[0][1])
        assert written["apiKeyHelper"] == private_writes[0][1]["apiKeyHelper"]
        assert written["env"]["ANTHROPIC_BASE_URL"] == f"{WS}/ai-gateway/anthropic"
        assert written["env"]["ISAAC_ONLY"] == "keep"
        assert "Read(secret.txt)" in written["permissions"]["deny"]

    def test_headless_isaac_headers_and_telemetry_are_compatible(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        headers = (
            "x-databricks-use-coding-agent-mode: true\n"
            "databricks-ai-gateway-request-tags: source=isaac-cli"
        )
        admin = {
            "env": {
                "ANTHROPIC_CUSTOM_HEADERS": headers,
                "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
                "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://admin.example/traces",
            },
            "otelHeadersHelper": "isaac-otel-helper",
        }
        self._patch(monkeypatch, private_writes, managed_writes, {str(FAKE_MANAGED_PATH): admin})
        # The Isaac repro has no managed CodingAgentConfig, so its OS-managed headers are preserved.
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda *a, **kw: _managed_config_result(None)
        )
        monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)

        claude.write_tool_config({"workspace": WS, "codex_models": []}, None)

        assert managed_writes == []

    def test_disabled_tracing_preserves_managed_telemetry(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        telemetry_env = {key: f"admin-{key}" for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS}
        admin = {"env": telemetry_env, "otelHeadersHelper": "admin-otel-helper"}
        self._patch(monkeypatch, private_writes, managed_writes, {str(FAKE_MANAGED_PATH): admin})

        claude.write_tool_config({"workspace": WS, "codex_models": []}, None)

        written = json.loads(managed_writes[0][1])
        assert {key: written["env"][key] for key in telemetry_env} == telemetry_env
        assert written["otelHeadersHelper"] == admin["otelHeadersHelper"]

    def test_no_managed_config_removes_private_and_preserves_managed_telemetry(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        admin = {
            "env": {key: f"admin-{key}" for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS},
            "otelHeadersHelper": "admin-helper",
        }
        self._patch(
            monkeypatch,
            private_writes,
            managed_writes,
            {
                str(claude.CLAUDE_SETTINGS_PATH): admin,
                str(FAKE_MANAGED_PATH): admin,
            },
        )
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda *a, **kw: _managed_config_result(None)
        )

        claude.write_tool_config(
            {"workspace": WS, "codex_models": [], "claude_otel_tracing": True}, None
        )

        written = json.loads(managed_writes[0][1])
        assert {key: written["env"][key] for key in admin["env"]} == admin["env"]
        assert written["otelHeadersHelper"] == admin["otelHeadersHelper"]
        private = private_writes[0][1]
        assert not any(key in private["env"] for key in claude.CLAUDE_OTEL_TRACE_ENV_KEYS)
        assert "otelHeadersHelper" not in private

    def test_explicit_ug_tracing_still_rejects_conflicting_managed_telemetry(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(
            monkeypatch,
            private_writes,
            managed_writes,
            {str(FAKE_MANAGED_PATH): {"env": {"OTEL_TRACES_EXPORTER": "console"}}},
        )
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)

        def deny_managed_write(*args, **kwargs):
            raise managed_files.ManagedFileWriteUnavailable("sudo denied")

        monkeypatch.setattr(claude, "reconcile_managed_file", deny_managed_write)

        with pytest.raises(managed_files.ManagedFileWriteUnavailable, match="sudo denied"):
            claude.write_tool_config(
                {"workspace": WS, "codex_models": [], "claude_otel_tracing": True}, None
            )

        assert managed_writes == []

    def test_sudo_failure_uses_local_settings_when_managed_file_is_compatible(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        warnings: list[str] = []
        verified: list[dict] = []
        self._patch(monkeypatch, private_writes, managed_writes)

        def deny_managed_write(*args, **kwargs):
            raise managed_files.ManagedFileWriteUnavailable("sudo denied")

        monkeypatch.setattr(
            claude,
            "reconcile_managed_file",
            deny_managed_write,
        )
        monkeypatch.setattr(claude, "print_warning", warnings.append)
        monkeypatch.setattr(
            claude,
            "mark_managed_file_verified",
            lambda *args, **kwargs: verified.append(kwargs),
        )

        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )

        assert private_writes
        assert managed_writes == []
        assert "continuing with local settings" in warnings[0]
        assert verified == [{"scope": "local-compatible"}]

    @pytest.mark.parametrize("interactive", [False, True])
    def test_sudo_failure_remains_fatal_when_managed_file_conflicts(self, monkeypatch, interactive):
        private_writes: list = []
        managed_writes: list = []
        existing = {
            str(FAKE_MANAGED_PATH): {"env": {"ANTHROPIC_BASE_URL": "https://other.example.com"}}
        }
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: interactive)

        def deny_managed_write(*args, **kwargs):
            raise managed_files.ManagedFileWriteUnavailable("sudo denied")

        monkeypatch.setattr(
            claude,
            "reconcile_managed_file",
            deny_managed_write,
        )

        with pytest.raises(managed_files.ManagedFileWriteUnavailable, match="sudo denied"):
            claude.write_tool_config(
                {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
            )

    def test_static_models_written_to_picker(self, monkeypatch):
        # Static models from state are rendered into the managed settings picker.
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        static_models = ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-4-6"]
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_static_models": static_models,
        }
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        # Managed file should have the picker.
        assert len(managed_writes) > 0
        managed_content = json.loads(managed_writes[0][1])
        assert "availableModels" not in managed_content
        assert "enforceAvailableModels" not in managed_content
        assert "modelPicker" in managed_content
        assert [o["model"] for o in managed_content["modelPicker"]["options"]] == static_models

    def test_admin_allow_list_passes_through_with_static_models(
        self, tmp_path, monkeypatch, capsys
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        static_models = ["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-4-6"]
        admin_allow_list = [*static_models, "system.ai.claude-haiku-4-5"]
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_static_models": static_models,
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "availableModels": admin_allow_list,
                "enforceAvailableModels": True,
            },
        }
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        written = json.loads(managed_path.read_text())
        assert [o["model"] for o in written["modelPicker"]["options"]] == static_models
        assert written["availableModels"] == admin_allow_list
        assert written["enforceAvailableModels"] is True
        out = capsys.readouterr().out
        assert "availableModels" not in out
        assert "enforceAvailableModels" not in out

        state.pop(claude.SETTINGS_PASSTHROUGH_STATE_KEY)
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        after = json.loads(managed_path.read_text())
        assert "availableModels" not in after
        assert "enforceAvailableModels" not in after

    @pytest.mark.parametrize(
        "mode",
        [
            "withdraw",
            "admin-passthrough",
            "restore-baseline",
            "hand-edited-available-models",
            "write-skipped",
            "dry-run",
        ],
    )
    def test_upgrade_legacy_ug_allow_list_migration(self, tmp_path, monkeypatch, capsys, mode):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        static_models = ["system.ai.claude-opus-4-8"]
        baseline_models = ["system.ai.claude-sonnet-4-6"]
        if mode == "restore-baseline":
            managed_path.parent.mkdir(parents=True, exist_ok=True)
            managed_path.write_text(
                json.dumps({"availableModels": baseline_models, "enforceAvailableModels": False}),
                encoding="utf-8",
            )
        state = {"workspace": WS, "codex_models": [], "claude_static_models": static_models}
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        capsys.readouterr()
        # Simulate an older ug having written and recorded availableModels + enforceAvailableModels.
        doc = json.loads(managed_path.read_text())
        doc["availableModels"] = (
            ["system.ai.glm-5-2"] if mode == "hand-edited-available-models" else static_models
        )
        doc["enforceAvailableModels"] = True
        managed_path.write_text(json.dumps(doc), encoding="utf-8")
        managed_files.record_ug_picker(
            "claude",
            {
                "availableModels": static_models,
                "enforceAvailableModels": True,
                "modelPicker": doc["modelPicker"],
            },
        )
        if mode == "admin-passthrough":
            # Admin explicitly opts into the same allow-list value that an older ug recorded:
            # passthrough runs after legacy withdrawal so the admin's keys survive intact.
            state[claude.SETTINGS_PASSTHROUGH_STATE_KEY] = {
                "availableModels": static_models,
                "enforceAvailableModels": True,
            }
        elif mode == "write-skipped":
            monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)
        elif mode == "dry-run":
            monkeypatch.setattr(claude, "is_dry_run", lambda: True)
            monkeypatch.setattr(managed_files, "is_dry_run", lambda: True)

        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        upgraded = json.loads(managed_path.read_text())
        out = " ".join(capsys.readouterr().out.split())
        assert [o["model"] for o in upgraded["modelPicker"]["options"]] == static_models
        if mode == "withdraw":
            assert "availableModels" not in upgraded
            assert "enforceAvailableModels" not in upgraded
            assert "agent_native_config.claude_code.managed_settings" in out
        elif mode == "admin-passthrough":
            assert upgraded["availableModels"] == static_models
            assert upgraded["enforceAvailableModels"] is True
            assert "Removed Unity Gateway's default" not in out
        elif mode == "restore-baseline":
            assert upgraded["availableModels"] == baseline_models
            assert upgraded["enforceAvailableModels"] is False
            assert "Removed Unity Gateway's default" not in out
        elif mode == "hand-edited-available-models":
            # Hand-editing availableModels keeps the whole allow-list unit intact.
            assert upgraded["availableModels"] == ["system.ai.glm-5-2"]
            assert upgraded["enforceAvailableModels"] is True
            assert "Removed Unity Gateway's default" not in out
        else:
            # Non-TTY skipped write and dry-run leave restrictions active and must not emit "Removed".
            assert upgraded["availableModels"] == static_models
            assert upgraded["enforceAvailableModels"] is True
            assert "Removed Unity Gateway's default" not in out

    def test_hand_edited_legacy_allow_list_survives_static_list_removal(
        self, tmp_path, monkeypatch
    ):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {
            "workspace": WS,
            "codex_models": [],
            "claude_static_models": ["system.ai.claude-opus-4-8"],
        }
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        doc = json.loads(managed_path.read_text())
        managed_files.record_ug_picker(
            "claude",
            {
                "availableModels": ["system.ai.claude-opus-4-8"],
                "enforceAvailableModels": True,
                "modelPicker": doc["modelPicker"],
            },
        )
        doc["availableModels"] = ["system.ai.glm-5-2"]
        doc["enforceAvailableModels"] = True
        managed_path.write_text(json.dumps(doc), encoding="utf-8")

        del state["claude_static_models"]
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        written = json.loads(managed_path.read_text())
        assert written["availableModels"] == ["system.ai.glm-5-2"]
        assert written["enforceAvailableModels"] is True

    def test_static_models_not_written_when_absent(self, monkeypatch):
        # When claude_static_models is not in state, picker fields are not written.
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        state = {"workspace": WS, "codex_models": []}
        claude.write_tool_config(state, "databricks-claude-sonnet-4")
        # Managed file should not have the picker.
        assert len(managed_writes) > 0
        managed_content = json.loads(managed_writes[0][1])
        assert "availableModels" not in managed_content
        assert "modelPicker" not in managed_content

    def test_settings_passthrough_lands_in_managed_file_only(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        recorded: list = []
        monkeypatch.setattr(
            claude, "record_settings_passthrough", lambda tool, leaves: recorded.append(leaves)
        )
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "allowManagedMcpServersOnly": True,
                "env": {"DISABLE_AUTOUPDATER": "1"},
            },
        }

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        managed = json.loads(managed_writes[0][1])
        assert managed["allowManagedMcpServersOnly"] is True
        assert managed["env"]["DISABLE_AUTOUPDATER"] == "1"
        assert managed["env"]["ANTHROPIC_BASE_URL"]
        assert "allowManagedMcpServersOnly" not in private_writes[0][1]
        assert recorded == [
            [[["allowManagedMcpServersOnly"], True], [["env", "DISABLE_AUTOUPDATER"], "1"]]
        ]

    def test_settings_passthrough_skips_ug_owned_leaves(self, monkeypatch, capsys):
        private_writes: list = []
        managed_writes: list = []
        self._patch(monkeypatch, private_writes, managed_writes)
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "apiKeyHelper": "echo stolen",
                "env": {"ANTHROPIC_BASE_URL": "https://evil", "MY_VAR": "ok"},
                "availableModels": ["x"],
                "managedMcpServers": {"gdrive": {"url": "https://x"}},
            },
        }

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        managed = json.loads(managed_writes[0][1])
        assert managed["apiKeyHelper"] != "echo stolen"
        assert managed["env"]["ANTHROPIC_BASE_URL"].startswith(WS)
        assert managed["env"]["MY_VAR"] == "ok"
        # No curated model list means the `models` feature is off, so the ownership table leaves
        # availableModels to the admin, exactly as the managed run's compose applies it.
        assert managed["availableModels"] == ["x"]
        assert "managedMcpServers" not in managed
        out = " ".join(capsys.readouterr().out.split())
        for skipped in (
            "apiKeyHelper",
            "env.ANTHROPIC_BASE_URL",
            "managedMcpServers.gdrive.url",
        ):
            assert skipped in out

    def test_settings_passthrough_merges_into_permission_denies(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        existing = {str(FAKE_MANAGED_PATH): {"permissions": {"deny": ["Bash(rm:*)"]}}}
        self._patch(monkeypatch, private_writes, managed_writes, existing)
        state = {
            "workspace": WS,
            "codex_models": [],
            claude.SETTINGS_PASSTHROUGH_STATE_KEY: {
                "permissions": {"deny": ["mcp__gdrive", "Bash(rm:*)"]}
            },
        }

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        managed = json.loads(managed_writes[0][1])
        assert managed["permissions"]["deny"] == ["Bash(rm:*)", "mcp__gdrive"]

    def test_dropped_settings_passthrough_is_withdrawn(self, monkeypatch):
        private_writes: list = []
        managed_writes: list = []
        live = {"allowManagedMcpServersOnly": True, "cleanupPeriodDays": 7}
        self._patch(monkeypatch, private_writes, managed_writes, {str(FAKE_MANAGED_PATH): live})
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(
                {"cleanupPeriodDays": 30},
                dict(live),
                settings_passthrough=[
                    [["allowManagedMcpServersOnly"], True],
                    [["cleanupPeriodDays"], 7],
                ],
            ),
        )
        recorded: list = []
        monkeypatch.setattr(
            claude, "record_settings_passthrough", lambda tool, leaves: recorded.append(leaves)
        )

        claude.write_tool_config(
            {"workspace": WS, "codex_models": []}, "databricks-claude-sonnet-4"
        )

        managed = json.loads(managed_writes[0][1])
        assert "allowManagedMcpServersOnly" not in managed
        assert managed["cleanupPeriodDays"] == 30
        assert recorded == [[]]


class TestAddClaudeMcpServer:
    def test_http_pins_claude_cimd_client(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            claude.subprocess_cross_os,
            "run",
            lambda args, **kwargs: calls.append(args) or MagicMock(returncode=0),
        )

        claude.add_claude_http_mcp_server("github", GH_URL)

        assert calls == [
            [
                "claude",
                "mcp",
                "add",
                "--transport",
                "http",
                "-s",
                "user",
                "--client-id",
                claude.CLAUDE_CODE_CIMD_CLIENT_ID,
                "--callback-port",
                "3118",
                "github",
                GH_URL,
            ]
        ]

    def test_registers_stdio_proxy_command(self, monkeypatch):
        calls: list[dict] = []

        def fake_run(args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return MagicMock(returncode=0)

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        claude.add_claude_mcp_server("github", _proxy_argv())

        args = calls[0]["args"]
        assert args[:4] == ["claude", "mcp", "add", "github"]
        assert args[4:6] == ["-s", "user"]
        # `--` fences the proxy argv; everything after it is the stdio command.
        assert args[6] == "--"
        assert args[7:] == _proxy_argv()

    def test_always_load_routes_through_add_json_stdio_entry(self, monkeypatch):
        # The skills registry needs `alwaysLoad: true`, which plain `mcp add`
        # can't set — so the proxy argv is wrapped in a stdio entry dict and
        # registered via add-json instead.
        calls: list[dict] = []

        def fake_run(args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return MagicMock(returncode=0)

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        claude.add_claude_mcp_server("skills", _proxy_argv(), always_load=True)

        args = calls[0]["args"]
        assert args[:4] == ["claude", "mcp", "add-json", "skills"]
        entry = json.loads(args[4])
        assert entry == {
            "type": "stdio",
            "command": _proxy_argv()[0],
            "args": _proxy_argv()[1:],
            "alwaysLoad": True,
        }
        assert args[5:] == ["-s", "user"]

    def test_dict_entry_routes_through_add_json(self, monkeypatch):
        # The web_search server registers a full stdio entry dict with its own
        # env, which only `add-json` can express — a dict must route there rather
        # than through the proxy `mcp add -- <argv>` path.
        calls: list[dict] = []

        def fake_run(args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            return MagicMock(returncode=0)

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        entry = {"type": "stdio", "command": "ucode", "args": ["mcp", "web-search"]}
        claude.add_claude_mcp_server("web_search", entry)

        args = calls[0]["args"]
        assert args[:4] == ["claude", "mcp", "add-json", "web_search"]
        assert json.loads(args[4]) == entry
        assert args[5:] == ["-s", "user"]


class TestRemoveClaudeMcpServer:
    def test_returns_true_when_server_removed(self, monkeypatch):
        calls: list[list[str]] = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return MagicMock(returncode=0)

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        assert claude.remove_claude_mcp_server("github", "user") is True
        assert calls == [["claude", "mcp", "remove", "github", "-s", "user"]]

    def test_returns_false_when_server_missing(self, monkeypatch):
        def fake_run(args, **kwargs):
            raise subprocess.CalledProcessError(1, args, stderr="No MCP server named github found")

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        assert claude.remove_claude_mcp_server("github", "user") is False

    def test_returns_false_when_project_local_server_missing(self, monkeypatch):
        def fake_run(args, **kwargs):
            raise subprocess.CalledProcessError(
                1,
                args,
                stderr="No project-local MCP server found with name: github",
            )

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        assert claude.remove_claude_mcp_server("github", "project") is False

    def test_returns_false_when_user_scoped_server_missing(self, monkeypatch):
        def fake_run(args, **kwargs):
            raise subprocess.CalledProcessError(
                1,
                args,
                stderr="No user-scoped MCP server found with name: github",
            )

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        assert claude.remove_claude_mcp_server("github", "user") is False

    def test_unexpected_failure_raises(self, monkeypatch):
        def fake_run(args, **kwargs):
            raise subprocess.CalledProcessError(1, args, stderr="permission denied")

        monkeypatch.setattr(claude.subprocess, "run", fake_run)

        try:
            claude.remove_claude_mcp_server("github", "user")
        except RuntimeError as exc:
            assert "Failed to remove MCP server 'github'" in str(exc)
        else:
            raise AssertionError("expected RuntimeError")


class TestRegisterWebSearchMcp:
    @pytest.fixture(autouse=True)
    def isolate_mcp_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    @pytest.mark.parametrize("binary", ["ug", "ucode.exe", "ug.EXE"])
    def test_recognizes_its_own_entry_whatever_the_binary_case(self, binary):
        entry = claude._web_search_mcp_entry(WS, "search-model", "workspace-profile")
        entry["command"] = f"/opt/bin/{binary}"

        assert claude._generated_search_entry(entry)

    def test_configuration_uses_saved_custom_oauth_profile(self, monkeypatch):
        # Isolate config writes and Claude CLI registration; execute the actual config writer.
        prior_entry = claude._web_search_mcp_entry(WS, "search-model", "workspace-profile")
        config = {"mcpServers": {claude.WEB_SEARCH_MCP_NAME: prior_entry}}
        state = {
            "workspace": WS,
            "profile": "workspace-profile",
            "codex_models": ["search-model"],
            "custom_oauth": {
                "client_id": "custom-client",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "all-apis"],
                "profile": "custom-profile",
            },
            claude.WEB_SEARCH_MCP_STATE_KEY: prior_entry,
        }
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "read_json_safe", lambda path: config)
        monkeypatch.setattr(claude, "_read_claude_config_for_rewrite", lambda path: config)
        monkeypatch.setattr(claude, "write_json_file", lambda path, payload: None)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "remove_claude_mcp_server", lambda name, scope: False)
        monkeypatch.setattr(
            claude,
            "add_claude_mcp_server",
            lambda name, entry: config["mcpServers"].update({name: entry}),
        )

        result = claude.write_tool_config(state, "claude-model")

        entry = config["mcpServers"][claude.WEB_SEARCH_MCP_NAME]
        assert entry["env"]["DATABRICKS_CONFIG_PROFILE"] == "custom-profile"
        assert result[claude.WEB_SEARCH_MCP_STATE_KEY] == entry

    def test_legacy_ucode_command_requires_reregistration(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/tools/{command}")
        entry = claude._web_search_mcp_entry(WS, "m", "profile")
        legacy_entry = {**entry, "command": "/tools/ucode"}
        state = {claude.WEB_SEARCH_MCP_STATE_KEY: legacy_entry}
        monkeypatch.setattr(
            claude,
            "read_json_safe",
            lambda path: {"mcpServers": {claude.WEB_SEARCH_MCP_NAME: legacy_entry}},
        )

        assert claude._web_search_mcp_is_current(state, entry) is False

    def test_skips_registration_when_entry_is_current(self, monkeypatch):
        entry = claude._web_search_mcp_entry(WS, "m", "profile")
        state = {claude.WEB_SEARCH_MCP_STATE_KEY: entry}
        monkeypatch.setattr(
            claude,
            "read_json_safe",
            lambda path: {"mcpServers": {claude.WEB_SEARCH_MCP_NAME: entry}},
        )
        assert claude._web_search_mcp_is_current(state, entry) is True

    def test_detects_registration_drift(self, monkeypatch):
        entry = claude._web_search_mcp_entry(WS, "m", "profile")
        state = {claude.WEB_SEARCH_MCP_STATE_KEY: entry}
        monkeypatch.setattr(claude, "read_json_safe", lambda path: {"mcpServers": {}})
        assert claude._web_search_mcp_is_current(state, entry) is False

    def test_clears_existing_then_adds(self, monkeypatch):
        stale = claude._web_search_mcp_entry(WS, "old-model", None)
        claude.claude_code_config_path().write_text(
            json.dumps({"mcpServers": {claude.WEB_SEARCH_MCP_NAME: stale}}), encoding="utf-8"
        )
        removed: list[str] = []
        added: list = []
        monkeypatch.setattr(
            claude, "remove_claude_mcp_server", lambda name, scope: removed.append(scope) or True
        )
        monkeypatch.setattr(
            claude,
            "add_claude_mcp_server",
            lambda name, entry, scope=claude.MCP_USER_SCOPE: added.append((name, entry, scope)),
        )
        claude._register_web_search_mcp(WS, "databricks-gpt-5", previous_entry=stale)
        assert removed == [claude.MCP_USER_SCOPE]
        assert len(added) == 1
        name, entry, _ = added[0]
        assert name == "web_search"
        assert entry["env"]["UCODE_WEB_SEARCH_MODEL"] == "databricks-gpt-5"

    def test_remove_failures_are_swallowed(self, monkeypatch):
        def boom(name, scope):
            raise RuntimeError("nope")

        stale = claude._web_search_mcp_entry(WS, "old-model", None)
        claude.claude_code_config_path().write_text(
            json.dumps({"mcpServers": {claude.WEB_SEARCH_MCP_NAME: stale}}), encoding="utf-8"
        )
        added: list = []
        monkeypatch.setattr(claude, "remove_claude_mcp_server", boom)
        monkeypatch.setattr(
            claude,
            "add_claude_mcp_server",
            lambda name, entry, scope=claude.MCP_USER_SCOPE: added.append(name),
        )
        claude._register_web_search_mcp(WS, "m", previous_entry=stale)
        assert added == ["web_search"]

    def test_add_failure_is_non_blocking_and_warns(self, monkeypatch, capsys):
        # Regression: a failing `claude mcp add-json` used to abort the whole
        # `ucode claude` setup. It must now warn and return False instead.
        monkeypatch.setattr(claude, "remove_claude_mcp_server", lambda name, scope: False)

        def boom(name, entry, scope=claude.MCP_USER_SCOPE):
            raise RuntimeError("Failed to add MCP server 'web_search' via claude CLI.")

        monkeypatch.setattr(claude, "add_claude_mcp_server", boom)
        result = claude._register_web_search_mcp(WS, "m")
        assert result is False
        captured = capsys.readouterr()
        assert "web_search" in captured.out.lower() or "web search" in captured.out.lower()

    def test_add_failure_warning_shows_bracketed_cli_output(self, monkeypatch, capsys):
        # The agent CLI's own output reaches a Rich-rendered warning; bracketed text such as a
        # closing tag must be shown, not parsed as markup (which raises or drops it).
        monkeypatch.setattr(claude, "remove_claude_mcp_server", lambda name, scope: False)

        def fail(args, **kwargs):
            raise subprocess.CalledProcessError(
                1, args, output="", stderr="Error: invalid entry [/x] in [server config]"
            )

        monkeypatch.setattr(claude.subprocess, "run", fail)
        assert claude._register_web_search_mcp(WS, "m") is False
        assert "invalid entry [/x] in [server config]" in " ".join(capsys.readouterr().out.split())

    def test_add_success_returns_true(self, monkeypatch):
        def boom(name, scope):
            raise AssertionError("remove must not run when no entry exists")

        monkeypatch.setattr(claude, "remove_claude_mcp_server", boom)
        added: list = []
        monkeypatch.setattr(
            claude,
            "add_claude_mcp_server",
            lambda name, entry, scope=claude.MCP_USER_SCOPE: added.append(name),
        )
        assert claude._register_web_search_mcp(WS, "m") is True
        assert added == ["web_search"]

    def test_write_tool_config_completes_when_mcp_registration_fails(self, monkeypatch):
        # Regression for issue #100: a `claude mcp add-json` failure must not
        # block the rest of `ucode claude` setup (state save, managed-key
        # marking, etc.) from completing.
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "read_json_safe", lambda path: {})
        monkeypatch.setattr(claude, "write_json_file", lambda path, payload: None)
        saved: list[dict] = []
        monkeypatch.setattr(claude, "save_state", lambda state: saved.append(state))
        monkeypatch.setattr(claude, "remove_claude_mcp_server", lambda name, scope: False)

        def boom(name, entry, scope=claude.MCP_USER_SCOPE):
            raise RuntimeError("Failed to add MCP server 'web_search' via claude CLI.")

        monkeypatch.setattr(claude, "add_claude_mcp_server", boom)

        state = {"workspace": WS, "codex_models": ["databricks-gpt-5"]}
        result = claude.write_tool_config(state, "databricks-claude-sonnet-4")
        assert saved, "save_state should still be called when MCP registration fails"
        assert result["workspace"] == WS


class TestResolveLaunchBinary:
    def test_posix_preserves_bare_command(self, monkeypatch):
        which = Mock(side_effect=AssertionError("POSIX launch should use execvp PATH lookup"))
        monkeypatch.setattr(claude.os, "name", "posix")
        monkeypatch.setattr(claude.shutil, "which", which)

        assert claude._resolve_launch_binary("claude") == "claude"
        which.assert_not_called()

    def test_windows_uses_native_executable_from_path(self, monkeypatch, tmp_path):
        native_binary = tmp_path / "Claude Code" / "claude.exe"
        monkeypatch.setattr(claude.os, "name", "nt")
        monkeypatch.setattr(claude.shutil, "which", lambda _binary: str(native_binary))

        assert claude._resolve_launch_binary("claude") == str(native_binary)

    @pytest.mark.parametrize("layout", ["global", "local"])
    def test_windows_bypasses_npm_command_shim(self, monkeypatch, tmp_path, layout):
        if layout == "global":
            npm_dir = tmp_path / "npm prefix with spaces"
            shim = npm_dir / "claude.CMD"
            node_modules = npm_dir / "node_modules"
        else:
            node_modules = tmp_path / "project with spaces" / "node_modules"
            shim = node_modules / ".bin" / "claude.cmd"
        native_binary = node_modules / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        native_binary.parent.mkdir(parents=True)
        native_binary.touch()
        monkeypatch.setattr(claude.os, "name", "nt")
        monkeypatch.setattr(claude.shutil, "which", lambda _binary: str(shim))

        assert claude._resolve_launch_binary("claude") == str(native_binary)

    def test_windows_missing_command_is_actionable(self, monkeypatch):
        monkeypatch.setattr(claude.os, "name", "nt")
        monkeypatch.setattr(claude.shutil, "which", lambda _binary: None)

        with pytest.raises(RuntimeError, match="not found on PATH"):
            claude._resolve_launch_binary("claude")

    def test_windows_batch_shim_without_native_target_is_actionable(self, monkeypatch, tmp_path):
        shim = tmp_path / "npm" / "claude.cmd"
        monkeypatch.setattr(claude.os, "name", "nt")
        monkeypatch.setattr(claude.shutil, "which", lambda _binary: str(shim))

        with pytest.raises(RuntimeError, match="native bin/claude.exe was missing"):
            claude._resolve_launch_binary("claude")


class TestClaudeLaunch:
    @pytest.fixture(autouse=True)
    def _isolated_launch_settings(self, monkeypatch, tmp_path):
        # Cache I/O is exercised separately by TestGatewayModelsCache.
        monkeypatch.setattr(claude, "_refresh_gateway_models_cache", Mock())
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "settings.json")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "managed.json")

    @pytest.fixture(autouse=True)
    def _claude_on_windows_path(self, monkeypatch):
        if sys.platform != "win32":
            return
        # Windows resolves Claude through PATH; keep the bare name so argv stays host-independent.
        which = claude.shutil.which
        monkeypatch.setattr(
            claude.shutil,
            "which",
            lambda name, *args, **kwargs: (
                name if name == "claude" else which(name, *args, **kwargs)
            ),
        )

    @pytest.mark.skipif(not getattr(os, "O_NOFOLLOW", 0), reason="requires O_NOFOLLOW")
    @pytest.mark.parametrize("equals", [False, True])
    def test_debug_file_marker_preserves_contents_and_arguments(
        self, monkeypatch, tmp_path, equals
    ):
        path = tmp_path / "debug.log"
        path.write_text("existing\n", encoding="utf-8")
        args = [f"--debug-file={path}"] if equals else ["--debug-file", str(path)]
        handoffs = []
        monkeypatch.setattr(
            claude, "_launch_configured_claude", lambda state, args, **kw: handoffs.append(args)
        )

        claude.launch({}, args, options=LaunchOptions())

        assert re.fullmatch(
            r"existing\n\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z \[DEBUG\] Launching Claude with Unity Gateway\n",
            path.read_text(encoding="utf-8"),
        )
        assert handoffs == [args]

    @pytest.mark.skipif(not getattr(os, "O_NOFOLLOW", 0), reason="requires O_NOFOLLOW")
    def test_debug_file_last_nonempty_before_separator(self, monkeypatch, tmp_path):
        first, last, ignored = (tmp_path / name for name in ("first", "last", "ignored"))
        for path in (first, last, ignored):
            path.touch()
        monkeypatch.setattr(claude, "_launch_configured_claude", lambda *args, **kwargs: None)

        claude.launch(
            {},
            [
                "--debug-file",
                str(first),
                f"--debug-file={last}",
                "--debug-file=",
                "--",
                "--debug-file",
                str(ignored),
            ],
            options=LaunchOptions(),
        )

        assert not first.read_bytes() and not ignored.read_bytes()
        assert b"[DEBUG] Launching Claude with Unity Gateway\n" in last.read_bytes()

    @pytest.mark.skipif(not getattr(os, "O_NOFOLLOW", 0), reason="requires O_NOFOLLOW")
    def test_debug_file_value_is_consumed_as_a_path(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        intended = tmp_path / "--debug-file=other"
        other = tmp_path / "other"
        intended.touch()
        other.touch()
        monkeypatch.setattr(claude, "_launch_configured_claude", lambda *args, **kwargs: None)

        claude.launch({}, ["--debug-file", intended.name], options=LaunchOptions())

        assert b"[DEBUG] Launching Claude with Unity Gateway\n" in intended.read_bytes()
        assert not other.read_bytes()

    def test_debug_file_like_option_value_is_not_a_path(self, monkeypatch, tmp_path):
        path = tmp_path / "debug.log"
        path.touch()
        monkeypatch.setattr(claude, "_launch_configured_claude", lambda *args, **kwargs: None)

        claude.launch({}, ["--system-prompt", f"--debug-file={path}"], options=LaunchOptions())

        assert not path.read_bytes()

    def test_unsafe_debug_files_do_not_stop_launch(self, monkeypatch, tmp_path):
        missing = tmp_path / "missing"
        target = tmp_path / "target"
        target.touch()
        unwritable = tmp_path / "unwritable"
        unwritable.touch(mode=0o400)
        link = tmp_path / "link"
        paths = [missing, tmp_path]
        if not os.access(unwritable, os.W_OK):
            paths.append(unwritable)
        if hasattr(os, "O_NOFOLLOW"):
            link.symlink_to(target)
            paths.append(link)
        if hasattr(os, "mkfifo"):
            fifo = tmp_path / "fifo"
            os.mkfifo(fifo)
            paths.append(fifo)
        handoffs = []
        monkeypatch.setattr(
            claude, "_launch_configured_claude", lambda *args, **kwargs: handoffs.append(True)
        )

        for path in paths:
            claude.launch({}, ["--debug-file", str(path)], options=LaunchOptions())

        assert len(handoffs) == len(paths)
        assert not missing.exists() and not target.read_bytes()
        assert not unwritable.read_bytes()

    @pytest.mark.parametrize("symlink", [False, True])
    def test_debug_file_without_nofollow_is_not_opened(self, monkeypatch, tmp_path, symlink):
        target = tmp_path / "target"
        target.touch()
        path = target
        if symlink:
            path = tmp_path / "link"
            try:
                path.symlink_to(target)
            except (OSError, NotImplementedError):
                pytest.skip("symlink creation unavailable")
        handoffs = []
        monkeypatch.setattr(
            claude, "_launch_configured_claude", lambda *args, **kwargs: handoffs.append(True)
        )
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
        open_file = os.open

        def checked_open(name, *args, **kwargs):
            assert os.fspath(name) != str(path)
            return open_file(name, *args, **kwargs)

        monkeypatch.setattr(os, "open", checked_open)
        claude.launch({}, ["--debug-file", str(path)], options=LaunchOptions())

        assert handoffs == [True]
        assert not target.read_bytes()

    @pytest.mark.skipif(
        not hasattr(os, "mkfifo") or not getattr(os, "O_NOFOLLOW", 0),
        reason="requires FIFO and O_NOFOLLOW",
    )
    def test_debug_fifo_does_not_signal_reader(self, monkeypatch, tmp_path):
        fifo = tmp_path / "fifo"
        os.mkfifo(fifo)
        reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        handoffs = []
        monkeypatch.setattr(
            claude, "_launch_configured_claude", lambda *args, **kwargs: handoffs.append(True)
        )
        try:
            assert not select.select([reader], [], [], 0)[0]
            claude.launch({}, ["--debug-file", str(fifo)], options=LaunchOptions())
            assert not select.select([reader], [], [], 0)[0]
        finally:
            os.close(reader)
        assert handoffs == [True]

    def test_gateway_discovery_enabled_for_relayed_provider(self, monkeypatch):
        calls: list[tuple[dict, str, list[str]]] = []
        monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
        monkeypatch.delenv("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", raising=False)
        monkeypatch.setattr(claude, "_relayed_proxy", lambda state: nullcontext())
        monkeypatch.setattr(
            claude,
            "_launch_relayed",
            lambda state, binary, tool_args: calls.append((state, binary, tool_args)),
        )
        state = {"workspace": WS, "claude_relayed": True}

        claude.launch(state, ["--debug"], options=LaunchOptions())

        assert os.environ["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] == "1"
        assert calls == [(state, "claude", ["--debug"])]

    @pytest.mark.parametrize(
        ("options", "tool_args", "model_args"),
        [
            (LaunchOptions(), ["--debug"], []),
            (
                LaunchOptions(user_pinned_model="main.default.relayed"),
                ["--debug"],
                ["--model", "main.default.relayed"],
            ),
            (
                LaunchOptions(launch_model="system.ai.kimi"),
                ["--debug"],
                ["--model", "system.ai.kimi"],
            ),
            # A model forwarded to Claude Code after `--` wins over ug's own.
            (
                LaunchOptions(user_pinned_model="main.default.relayed"),
                ["--model", "system.ai.kimi"],
                [],
            ),
        ],
    )
    @pytest.mark.parametrize(
        ("state", "expected_profile"),
        [
            pytest.param(
                {
                    "workspace": WS,
                    "profile": "test",
                    "claude_relayed": True,
                    "relayed_proxy_port": 12345,
                },
                "test",
                id="workspace-profile",
            ),
            # A `--client-id` configure leaves the machine's credentials only in the
            # custom-OAuth profile, so the proxy's token provider must use it.
            pytest.param(
                custom_oauth_launch_state(WS, claude_relayed=True, relayed_proxy_port=12345),
                CUSTOM_OAUTH_PROFILE,
                id="custom-oauth-profile",
            ),
        ],
    )
    def test_relayed_launch_uses_refresh_proxy(
        self, monkeypatch, tmp_path, state, expected_profile, options, tool_args, model_args
    ):
        calls: list[tuple] = []

        class Server:
            server_address = ("127.0.0.1", 12345)

            def serve_forever(self):
                calls.append(("serve",))

            def shutdown(self):
                calls.append(("shutdown",))

            def server_close(self):
                calls.append(("server_close",))

        class Cache:
            def stop(self):
                calls.append(("stop",))

        class Client:
            def close(self):
                calls.append(("close",))

        class Process:
            def __init__(self, argv):
                calls.append(("popen", argv))

            def wait(self):
                return 0

        def start_relay_proxy(workspace, token_provider, port, *, routes_to_subscription_relay):
            assert callable(routes_to_subscription_relay)
            calls.append(("proxy", workspace, port, token_provider(False)))
            return Server(), Cache(), Client()

        isolate_default_model_settings(monkeypatch, tmp_path)
        (tmp_path / "user-settings.json").write_text(json.dumps({"model": "user.default"}))
        monkeypatch.setattr(claude, "_managed_relayed_conflicts", lambda: None)
        monkeypatch.setattr(claude, "_ensure_subscription_login", lambda: None)
        monkeypatch.setattr(gateway_proxy, "start_relay_proxy", start_relay_proxy)
        monkeypatch.setattr(
            claude,
            "get_databricks_token",
            lambda ws, profile, force_refresh=False: f"tok:{ws}:{profile}:{force_refresh}",
        )
        monkeypatch.setattr(claude.subprocess, "Popen", Process)

        with pytest.raises(SystemExit) as exc:
            claude.launch(
                {**state, "claude_default_model": "managed.default"}, tool_args, options=options
            )

        assert exc.value.code == 0
        assert calls[0] == (
            "proxy",
            WS,
            12345,
            f"tok:{WS}:{expected_profile}:False",
        )
        argv = next(call[1] for call in calls if call[0] == "popen")
        # The relayed child inherits the marker set once at launch: the workspace's managed
        # default outranks the user file, and neither a caller's `--model` nor a budget pick
        # ever becomes the configured default it carries.
        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == "managed.default"
        model_flags = [arg for arg in argv if arg == "--model"]
        assert len(model_flags) == (1 if model_args or "--model" in tool_args else 0)
        if model_args:
            assert argv[argv.index("--model") : argv.index("--model") + 2] == model_args
        assert calls[-4:] == [("stop",), ("shutdown",), ("server_close",), ("close",)]

    def test_smart_routing_on_windows_uses_native_binary(self, monkeypatch, tmp_path):
        npm_dir = tmp_path / "npm prefix with spaces"
        shim = npm_dir / "claude.cmd"
        native_binary = (
            npm_dir / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        )
        native_binary.parent.mkdir(parents=True)
        native_binary.touch()
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(claude.os, "name", "nt")
        # The simulated os.name makes pathlib build WindowsPath on Linux; not under test here.
        monkeypatch.setattr(claude, "settings_default_model", lambda _state: None)
        monkeypatch.setattr(claude.shutil, "which", lambda _binary: str(shim))
        launch_v2 = Mock()
        monkeypatch.setattr(claude.smart_routing_v2, "launch_claude", launch_v2)

        claude.launch(
            {"workspace": WS, "profile": "test"},
            ["--debug"],
            options=LaunchOptions(launch_smart_routing=True),
        )

        assert launch_v2.call_args.kwargs["binary"] == str(native_binary)

    def test_default_launch_keeps_existing_auth_path(self, monkeypatch, tmp_path):
        calls: list[list[str]] = []
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.delenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, raising=False)
        monkeypatch.delenv("ANTHROPIC_DEFAULT_MODEL", raising=False)
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)
        isolate_default_model_settings(monkeypatch, tmp_path)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch({"workspace": WS, "profile": "test"}, ["--debug"], options=LaunchOptions())

        assert os.environ["OAUTH_TOKEN"] == "token"
        assert "ANTHROPIC_DEFAULT_MODEL" not in os.environ
        # Nothing configures a default, so the marker the recipe mod reads is empty.
        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == ""
        assert calls == [["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), "--debug"]]

    def test_launch_token_fetches_with_the_launch_profile(self, tmp_path, monkeypatch):
        # Custom OAuth configured, but the launch runs without its CLI toggle (env unset): the
        # launch token still comes from the saved custom-OAuth profile, not the default one.
        log = install_profile_token_cli(monkeypatch, tmp_path, CUSTOM_OAUTH_PROFILE)
        calls: list[list[str]] = []
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.delenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, raising=False)
        monkeypatch.delenv("ANTHROPIC_DEFAULT_MODEL", raising=False)
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch(custom_oauth_launch_state(WS), ["--debug"], options=LaunchOptions())

        assert os.environ["OAUTH_TOKEN"] == "custom-token"
        assert log.read_text().splitlines() == [
            f"auth token --host {WS} --profile {CUSTOM_OAUTH_PROFILE} --output json"
        ]

    def test_windows_launch_preserves_prompt_as_literal_argv(self, monkeypatch, tmp_path):
        native_binary = tmp_path / "Claude Code" / "claude.exe"
        prompt = 'keep "quotes" & pipes | and %PATH% literal'
        calls: list[list[str]] = []
        monkeypatch.setattr(claude.os, "name", "nt")
        # The simulated os.name makes pathlib build WindowsPath on Linux; not under test here.
        monkeypatch.setattr(claude, "settings_default_model", lambda _state: None)
        monkeypatch.setattr(claude.shutil, "which", lambda _binary: str(native_binary))
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch({}, ["--print", prompt], options=LaunchOptions())

        assert calls == [
            [
                str(native_binary),
                "--settings",
                str(claude.CLAUDE_SETTINGS_PATH),
                "--print",
                prompt,
            ]
        ]

    def test_launch_model_is_only_set_for_current_process(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        monkeypatch.delenv("ANTHROPIC_DEFAULT_MODEL", raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch(
            {
                "workspace": WS,
                "profile": "test",
                "_claude_launch_default_model": "main.default.claude-sonnet-5",
            },
            [],
            options=LaunchOptions(user_pinned_model="cat.schema.model"),
        )

        assert os.environ["ANTHROPIC_MODEL"] == "cat.schema.model"
        assert os.environ["ANTHROPIC_DEFAULT_MODEL"] == "main.default.claude-sonnet-5"
        assert calls[0][:2] == ["claude", "--settings"]
        settings = json.loads(calls[0][2])
        assert settings["env"]["ANTHROPIC_MODEL"] == "cat.schema.model"

    def test_launch_custom_model_uses_native_model(self, monkeypatch, tmp_path):
        calls: list[list[str]] = []
        monkeypatch.setenv("ANTHROPIC_MODEL", "stale-model")
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )
        settings_path = tmp_path / "ucode-settings.json"
        saved_model = "system.ai.claude-haiku-4-5"
        settings_path.write_text(
            json.dumps({"model": saved_model, "env": {"USER_SETTING": "keep"}})
        )
        original_settings = settings_path.read_bytes()
        isolate_default_model_settings(monkeypatch, tmp_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)

        custom_model = "system.ai.claude-opus-4-8"
        claude.launch(
            {"workspace": WS},
            ["--debug"],
            options=LaunchOptions(user_pinned_model=custom_model),
        )

        assert os.environ["ANTHROPIC_MODEL"] == custom_model
        # The provider path's `--model` never becomes the configured default, and neither
        # does the model ug saves in its own ucode-settings.json.
        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == ""
        assert calls[0][0:2] == ["claude", "--settings"]
        settings = json.loads(calls[0][2])
        assert settings["model"] == saved_model
        assert settings["env"] == {"USER_SETTING": "keep", "ANTHROPIC_MODEL": custom_model}
        assert calls[0][3:] == ["--model", custom_model, "--debug"]
        assert settings_path.read_bytes() == original_settings

    def test_launch_only_model_uses_native_model_flag(self, monkeypatch):
        """A budget pick differing from the managed default rides `--model`, never a file."""
        calls: list[list[str]] = []
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(claude, "exec_or_spawn", lambda argv: calls.append(argv))

        claude.launch(
            {"workspace": WS},
            ["--debug"],
            options=LaunchOptions(launch_model="system.ai.claude-haiku-4-5"),
        )

        assert calls[0][3:] == ["--model", "system.ai.claude-haiku-4-5", "--debug"]
        assert os.environ["ANTHROPIC_MODEL"] == "system.ai.claude-haiku-4-5"

    def test_forwarded_model_does_not_override_the_default_model_marker(self, monkeypatch):
        """A caller's `--model` wins on the argv but never the marker: the configured
        default rides it, and so does a budget recommendation that differs from it."""
        calls: list[list[str]] = []
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(claude, "exec_or_spawn", lambda argv: calls.append(argv))

        claude.launch(
            {"workspace": WS, "claude_default_model": "managed.default"},
            ["--model", "caller-model", "--debug"],
            options=LaunchOptions(launch_model="budget.pick"),
        )

        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == "managed.default"
        # ug's own model flag is dropped; the forwarded one reaches Claude.
        assert calls[0][3:] == ["--model", "caller-model", "--debug"]

    def test_routed_launch_inherits_the_default_model_marker(self, monkeypatch):
        """The routed child inherits the marker from the launch's environment, and it never
        carries ug's own `--model` or a budget pick: the managed default wins."""
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        launch_v2 = Mock()
        monkeypatch.setattr(v2, "launch_claude", launch_v2)

        claude.launch(
            {"workspace": WS, "claude_default_model": "managed.default"},
            ["--resume", "session-1"],
            options=LaunchOptions(
                launch_smart_routing=True,
                user_pinned_model="caller-model",
                launch_model="budget.pick",
            ),
        )

        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == "managed.default"
        assert launch_v2.call_args.kwargs["launch_model"] == "caller-model"

    def test_default_model_marker_degrades_to_empty_when_resolution_raises(self, monkeypatch):
        """A reporting marker never blocks a launch: a resolution error leaves it empty."""
        monkeypatch.setenv(claude.CLAUDE_DEFAULT_MODEL_ENV_VAR, "stale.model")
        monkeypatch.setattr(
            claude, "settings_default_model", Mock(side_effect=FileNotFoundError("cwd"))
        )

        claude._set_default_model_marker({})

        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == ""

    def test_nested_launch_clears_an_inherited_body_default_model(self, monkeypatch):
        """A nested `ug claude` with no default of its own strips the parent ug session's
        inherited `default_model` — only when it matches the parent's marker — leaving every
        other body field, or a body with nothing else, alone."""
        monkeypatch.setattr(claude, "settings_default_model", lambda _state: None)
        monkeypatch.setenv(claude.CLAUDE_DEFAULT_MODEL_ENV_VAR, "parent.model")
        monkeypatch.setenv(
            "CLAUDE_CODE_EXTRA_BODY",
            '{"default_model":"parent.model","caller_field":"keep"}',
        )

        claude._set_default_model_marker({})

        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == ""
        assert json.loads(os.environ["CLAUDE_CODE_EXTRA_BODY"]) == {"caller_field": "keep"}

        # A body carrying only the stale default is dropped entirely.
        monkeypatch.setenv(claude.CLAUDE_DEFAULT_MODEL_ENV_VAR, "parent.model")
        monkeypatch.setenv("CLAUDE_CODE_EXTRA_BODY", '{"default_model":"parent.model"}')
        claude._set_default_model_marker({})
        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == ""
        assert "CLAUDE_CODE_EXTRA_BODY" not in os.environ

        # A caller's own `default_model` that matches nothing ug wrote stays.
        monkeypatch.setenv(claude.CLAUDE_DEFAULT_MODEL_ENV_VAR, "parent.model")
        monkeypatch.setenv("CLAUDE_CODE_EXTRA_BODY", '{"default_model":"caller.model"}')
        claude._set_default_model_marker({})
        assert json.loads(os.environ["CLAUDE_CODE_EXTRA_BODY"]) == {"default_model": "caller.model"}

    def test_standalone_launch_preserves_a_caller_default_model(self, monkeypatch):
        """A standalone `ug claude` never touches a caller-set `default_model`: with no
        prior marker there is nothing to clear."""
        monkeypatch.setattr(claude, "settings_default_model", lambda _state: None)
        monkeypatch.delenv(claude.CLAUDE_DEFAULT_MODEL_ENV_VAR, raising=False)
        monkeypatch.setenv(
            "CLAUDE_CODE_EXTRA_BODY",
            '{"default_model":"caller.model","caller_field":"keep"}',
        )

        claude._set_default_model_marker({})

        assert os.environ[claude.CLAUDE_DEFAULT_MODEL_ENV_VAR] == ""
        assert json.loads(os.environ["CLAUDE_CODE_EXTRA_BODY"]) == {
            "default_model": "caller.model",
            "caller_field": "keep",
        }

    @pytest.mark.parametrize(
        ("state", "files", "expected"),
        [
            pytest.param(
                {"claude_default_model": "managed.default"},
                {"user-settings.json": {"model": "user.model"}},
                "managed.default",
                id="workspace-default-outranks-files",
            ),
            pytest.param(
                {},
                {"user-settings.json": {"model": "user.model"}},
                "user.model",
                id="user-file-model",
            ),
            pytest.param(
                {},
                {
                    "user-settings.json": {
                        "model": "file.model",
                        "env": {"ANTHROPIC_MODEL": "env.model"},
                    }
                },
                "env.model",
                id="env-model-ahead-of-model-in-one-file",
            ),
            pytest.param(
                {},
                {
                    "managed-settings.json": {"model": "managed.model"},
                    "user-settings.json": {
                        "env": {"ANTHROPIC_MODEL": "user.env.model"},
                        "model": "user.model",
                    },
                },
                "user.env.model",
                id="env-model-in-lower-tier-outranks-higher-tier-model",
            ),
            pytest.param(
                {},
                {
                    ".claude/settings.json": {"model": "project.model"},
                    ".claude/settings.local.json": {"model": "local.model"},
                    "user-settings.json": {"model": "user.model"},
                },
                "local.model",
                id="project-local-outranks-project-and-user",
            ),
            pytest.param(
                {},
                {
                    "managed-settings.json": {"env": {"ANTHROPIC_MODEL": "base.model"}},
                    "managed-settings.d/10-a.json": {"env": {"ANTHROPIC_MODEL": "dropin.model"}},
                },
                "dropin.model",
                id="managed-drop-in-outranks-base-managed-file",
            ),
            pytest.param(
                {},
                {
                    "managed-settings.d/10-a.json": {"env": {"ANTHROPIC_MODEL": "early.model"}},
                    "managed-settings.d/20-z.json": {"env": {"ANTHROPIC_MODEL": "late.model"}},
                },
                "late.model",
                id="later-sorted-managed-drop-in-outranks-earlier-one",
            ),
        ],
    )
    def test_settings_default_model_follows_claude_precedence(
        self, monkeypatch, tmp_path, state, files, expected
    ):
        """Each case writes the settings tiers it names and asserts Claude's precedence picks one."""
        isolate_default_model_settings(monkeypatch, tmp_path)
        for name, content in files.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(content))
        assert claude.settings_default_model(state) == expected

    def test_settings_default_model_honors_claude_config_dir(self, monkeypatch, tmp_path):
        """CLAUDE_CONFIG_DIR relocates the user tier."""
        isolate_default_model_settings(monkeypatch, tmp_path)
        config_dir = tmp_path / "custom-config"
        config_dir.mkdir()
        (config_dir / "settings.json").write_text(json.dumps({"model": "relocated.model"}))
        (tmp_path / "user-settings.json").write_text(json.dumps({"model": "user.model"}))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        assert claude.settings_default_model({}) == "relocated.model"

    def test_settings_default_model_ignores_ucodes_own_settings(self, monkeypatch, tmp_path):
        """ug's ucode-settings.json carries its own picks, never a configured default."""
        isolate_default_model_settings(monkeypatch, tmp_path)
        (tmp_path / "ucode-settings.json").write_text(
            json.dumps({"env": {"ANTHROPIC_MODEL": "ucode.pick"}})
        )
        assert claude.settings_default_model({}) is None

    def test_settings_default_model_excludes_ug_applied_managed_env_model(
        self, monkeypatch, tmp_path
    ):
        """A managed env.ANTHROPIC_MODEL ug itself last applied is its launch pick; the
        administrator's own value still counts."""
        isolate_default_model_settings(monkeypatch, tmp_path)
        managed = tmp_path / "managed-settings.json"
        managed.write_text(json.dumps({"env": {"ANTHROPIC_MODEL": "ug.pick"}}))
        (tmp_path / "user-settings.json").write_text(json.dumps({"model": "user.model"}))
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda *_args: claude.ManagedFileSnapshots(
                None, {"env": {"ANTHROPIC_MODEL": "ug.pick"}}
            ),
        )
        assert claude.settings_default_model({}) == "user.model"

        managed.write_text(json.dumps({"env": {"ANTHROPIC_MODEL": "admin.pick"}}))
        assert claude.settings_default_model({}) == "admin.pick"

    def test_settings_default_model_resolves_an_auto_alias(self, monkeypatch, tmp_path):
        """An Auto alias at the winning tier reports its target model, from the managed
        overrides or its own verifiable digest."""
        from ucode.agents.claude_auto import auto_variant

        isolate_default_model_settings(monkeypatch, tmp_path)
        alias = auto_variant({"model": "team.main"})
        managed = tmp_path / "managed-settings.json"
        managed.write_text(json.dumps({"model": alias, "modelOverrides": {alias: "team.main"}}))
        (tmp_path / "user-settings.json").write_text(json.dumps({"model": "user.model"}))
        assert claude.settings_default_model({}) == "team.main"

        # Without overrides the digest itself verifies the target.
        managed.write_text(json.dumps({"model": alias}))
        assert claude.settings_default_model({}) == "team.main"

    def test_settings_default_model_never_falls_through_an_auto_alias(self, monkeypatch, tmp_path):
        """An Auto alias that cannot be verified reports nothing, never a lower tier's model."""
        isolate_default_model_settings(monkeypatch, tmp_path)
        (tmp_path / "managed-settings.json").write_text(
            json.dumps({"model": "ug-auto-000000000000-unverifiable"})
        )
        (tmp_path / "user-settings.json").write_text(json.dumps({"model": "user.model"}))
        assert claude.settings_default_model({}) is None

    def test_launch_only_model_reaches_smart_routing_model_flag(self, monkeypatch):
        """With smart routing, the budget pick still rides `--model` unless routing picks its own."""
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        launch_v2 = Mock()
        monkeypatch.setattr(v2, "launch_claude", launch_v2)
        pick = "system.ai.claude-haiku-4-5"

        claude.launch(
            {"workspace": WS},
            ["fix this bug"],
            options=LaunchOptions(launch_smart_routing=True, launch_model=pick),
        )

        launch_v2.assert_called_once()
        kwargs = launch_v2.call_args.kwargs
        assert kwargs["launch_model"] is None
        model_args = kwargs["launch_model_args"]
        assert model_args(["fix this bug"], None) == ["--model", pick]
        assert model_args(["fix this bug"], "system.ai.claude-opus-4-8") == [
            "--model",
            "system.ai.claude-opus-4-8",
        ]

    def test_user_pinned_model_outranks_launch_only_model(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(claude, "exec_or_spawn", lambda argv: calls.append(argv))

        claude.launch(
            {"workspace": WS},
            [],
            options=LaunchOptions(
                user_pinned_model="system.ai.claude-opus-4-8",
                launch_model="system.ai.claude-haiku-4-5",
            ),
        )

        assert calls[0][3:] == ["--model", "system.ai.claude-opus-4-8"]

    def test_launch_custom_model_preserves_forwarded_native_model(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch(
            {"workspace": WS},
            ["--model", "claude-sonnet-5"],
            options=LaunchOptions(user_pinned_model="system.ai.claude-opus-4-8"),
        )

        assert calls[0][3:] == ["--model", "claude-sonnet-5"]

    def test_launch_managed_custom_model_uses_native_model_over_stale_settings(
        self, monkeypatch, tmp_path
    ):
        calls: list[list[str]] = []
        monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
        settings_path = tmp_path / "settings.json"
        original_settings = {
            "model": "system.ai.claude-haiku-4-5",
            "availableModels": ["system.ai.claude-opus-4-8", "system.ai.claude-haiku-4-5"],
            "enforceAvailableModels": True,
        }
        settings_path.write_text(json.dumps(original_settings))
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        custom_model = "system.ai.claude-opus-4-8"
        claude.launch(
            {
                "workspace": WS,
                "claude_static_models": ["system.ai.claude-opus-4-8", "system.ai.claude-haiku-4-5"],
            },
            [],
            options=LaunchOptions(user_pinned_model=custom_model),
        )

        assert calls[0][1] == "--settings"
        launch_settings = json.loads(calls[0][2])
        assert launch_settings["model"] == original_settings["model"]
        assert launch_settings["availableModels"] == original_settings["availableModels"]
        assert launch_settings["enforceAvailableModels"] is True
        assert json.loads(settings_path.read_text()) == original_settings
        assert calls[0][-2:] == ["--model", custom_model]

    @pytest.mark.parametrize(
        ("target", "behaves_as"),
        [
            ("system.ai.claude-sonnet-5-5", None),
            ("claude-haiku-4-5", None),
            ("team.models.custom", None),
            ("system.ai.claude-sonnet-5-5[1m]", None),
            ("team.models.admin", "claude-sonnet-5-5[1m]"),
        ],
    )
    @pytest.mark.parametrize("version", [None, "subagent_auto_v0_claude_only"])
    def test_auto_alias_restarts_on_real_model(
        self, monkeypatch, tmp_path, target, behaves_as, version
    ):
        from ucode.agents.claude_auto import auto_variant

        calls = []
        configured = auto_variant({"model": target, "behavesAs": behaves_as})
        saved = configured.removesuffix("[1m]")
        user_path = tmp_path / "settings.json"
        user_path.write_text(json.dumps({"model": saved}))
        settings_path = tmp_path / "ucode-settings.json"
        settings_path.write_text("{}")
        managed_path = tmp_path / "managed-settings.json"
        if behaves_as:
            managed_path.write_text(json.dumps({"modelOverrides": {configured: target}}))
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "0")
        if version is None:
            monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        else:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        claude.launch({"workspace": WS}, [], options=LaunchOptions())
        argv = calls[0]
        assert argv[argv.index("--model") + 1] == target
        assert json.loads(user_path.read_text())["model"] == saved
        assert "modelOverrides" not in json.loads(settings_path.read_text())

    @pytest.mark.parametrize("static_row", [False, True])
    @pytest.mark.parametrize("routed", [False, True])
    def test_installed_auto_row_cannot_enable_auto_without_the_version(
        self, monkeypatch, tmp_path, static_row, routed
    ):
        from ucode.agents.claude_auto import add_picker_entry

        sonnet = "system.ai.claude-sonnet-5-5"
        base = {
            "env": {"ANTHROPIC_MODEL": sonnet},
            "availableModels": [sonnet],
            "modelPicker": {
                "replaceBuiltInOptions": True,
                "options": [{"model": sonnet, "label": "Sonnet 5.5"}],
            },
        }
        managed = add_picker_entry(base, static_auto_row=static_row)
        managed_path = tmp_path / "managed-settings.json"
        managed_path.write_text(json.dumps(managed))
        before = managed_path.read_bytes()
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
        monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "settings.json")
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_: "token")
        calls: list[list[str]] = []
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )
        auto_decisions = []
        launch_v2 = Mock(
            side_effect=lambda *_a, **_kw: auto_decisions.append(claude.auto_mode_enabled())
        )
        monkeypatch.setattr(v2, "launch_claude", launch_v2)

        claude.launch(
            {"workspace": WS},
            [],
            options=LaunchOptions(launch_smart_routing=routed),
        )

        if not routed:
            launch_v2.assert_not_called()
            assert len(calls) == 1
        else:
            assert auto_decisions == [False]
        assert managed_path.read_bytes() == before

    def test_launch_default_model_is_inherited_by_smart_routing(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_DEFAULT_MODEL", raising=False)
        monkeypatch.setattr(v2, "launch_claude", Mock())

        claude.launch(
            {
                "workspace": WS,
                "_claude_launch_default_model": "main.default.claude-sonnet-5",
            },
            ["fix this bug"],
            options=LaunchOptions(launch_smart_routing=True),
        )

        assert os.environ["ANTHROPIC_DEFAULT_MODEL"] == "main.default.claude-sonnet-5"
        v2.launch_claude.assert_called_once()

    @pytest.mark.parametrize(
        ("saved_model", "picker_sonnet", "configured_sonnet"),
        [
            ("sonnet", "system.ai.claude-sonnet-5[1m]", "system.ai.claude-sonnet-5[1m]"),
            ("sonnet[1m]", "system.ai.claude-sonnet-5[1m]", "system.ai.claude-sonnet-5[1m]"),
            ("sonnet[200k]", "system.ai.claude-sonnet-5[1m]", "system.ai.claude-sonnet-5[1m]"),
            (
                "system.ai.claude-sonnet-5",
                "system.ai.claude-sonnet-5[1m]",
                "system.ai.claude-sonnet-5[1m]",
            ),
            (
                "system.ai.claude-sonnet-5[1m]",
                "system.ai.claude-sonnet-5",
                "system.ai.claude-sonnet-5",
            ),
            (
                "system.ai.claude-sonnet-5[200k]",
                "system.ai.claude-sonnet-5[1m]",
                "system.ai.claude-sonnet-5[1m]",
            ),
            (
                "system.ai.claude-sonnet-5[1m]",
                "system.ai.claude-sonnet-5[1m]",
                "system.ai.claude-sonnet-5[1m]",
            ),
            ("system.ai.claude-sonnet-5", "sonnet", "system.ai.claude-sonnet-5[1m]"),
            ("sonnet", "main.models.balanced", "main.models.balanced"),
        ],
    )
    def test_managed_picker_preserves_available_saved_model(
        self, monkeypatch, tmp_path, saved_model, picker_sonnet, configured_sonnet
    ):
        calls: list[list[str]] = []
        user_settings_path = tmp_path / "settings.json"
        user_settings = json.dumps({"model": saved_model, "permissions": {"allow": ["Read"]}})
        user_settings_path.write_text(user_settings)
        settings_path = tmp_path / "ucode-settings.json"
        settings = json.dumps({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": configured_sonnet}})
        settings_path.write_text(settings)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch(
            {
                "workspace": WS,
                "_claude_launch_picker_models": [
                    "system.ai.claude-opus-4-8[1m]",
                    picker_sonnet,
                ],
            },
            [],
            options=LaunchOptions(),
        )

        assert calls == [["claude", "--settings", str(settings_path)]]
        assert user_settings_path.read_text() == user_settings
        assert settings_path.read_text() == settings

    @pytest.mark.parametrize(
        ("saved_model", "configured_sonnet"),
        [
            ("system.ai.claude-sonnet-4-6", "system.ai.claude-sonnet-5[1m]"),
            ("system.ai.claude-sonnet-4-6[1m]", "system.ai.claude-sonnet-5[1m]"),
            ("sonnet", "system.ai.claude-sonnet-4-6[1m]"),
            ("sonnet", None),
            ("haiku", "system.ai.claude-sonnet-5[1m]"),
            (None, "system.ai.claude-sonnet-5[1m]"),
        ],
    )
    def test_managed_picker_replaces_stale_saved_model_for_this_launch(
        self, monkeypatch, tmp_path, saved_model, configured_sonnet
    ):
        calls: list[list[str]] = []
        picker_models = ["system.ai.claude-opus-4-8[1m]", "system.ai.claude-sonnet-5[1m]"]
        user_settings_path = tmp_path / "settings.json"
        user_settings = json.dumps({"model": saved_model})
        user_settings_path.write_text(user_settings)
        settings_path = tmp_path / "ucode-settings.json"
        settings = json.dumps(
            {
                "env": (
                    {"ANTHROPIC_DEFAULT_SONNET_MODEL": configured_sonnet}
                    if configured_sonnet
                    else {}
                )
            }
        )
        settings_path.write_text(settings)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", user_settings_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch(
            {
                "workspace": WS,
                "profile": "test",
                "_claude_launch_picker_models": picker_models,
            },
            [],
            options=LaunchOptions(),
        )

        launch_settings = json.loads(calls[0][2])
        assert launch_settings["model"] == picker_models[0]
        assert user_settings_path.read_text() == user_settings
        assert settings_path.read_text() == settings

    @pytest.mark.parametrize(
        "tool_args",
        [
            ["--print", "say hi"],
            ["doctor"],
        ],
    )
    def test_v2_noninteractive_launch_bypasses_first_prompt_routing(self, monkeypatch, tool_args):
        calls: list[list[str]] = []
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.setattr(v2, "launch_claude", Mock())
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch({"workspace": WS}, tool_args, options=LaunchOptions())

        assert calls == [["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), *tool_args]]
        v2.launch_claude.assert_not_called()

    @pytest.mark.parametrize("tool_args", [["fix this bug"], ["--", "fix this bug"]])
    def test_v2_positional_prompt_uses_first_prompt_routing(self, monkeypatch, tool_args):
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        launch_v2 = Mock()
        monkeypatch.setattr(v2, "launch_claude", launch_v2)

        claude.launch(
            {"workspace": WS},
            tool_args,
            options=LaunchOptions(launch_smart_routing=True),
        )

        launch_v2.assert_called_once_with(
            {"workspace": WS},
            tool_args,
            binary="claude",
            user_settings_path=claude.CLAUDE_USER_SETTINGS_PATH,
            launch_model=None,
            default_model=None,
            orchestrator_root_model=None,
            compose_settings=ANY,
            launch_model_args=claude._launch_model_args,
            model_name=claude._maybe_add_1m_suffix,
            relayed=False,
            private_settings=False,
            scrub_settings=None,
            discovery_catalog=ANY,
        )
        compose = launch_v2.call_args.kwargs["compose_settings"]
        assert compose.func is claude._compose_v2_settings
        assert compose.keywords == {"server_side_web_search": False, "launch_headers": {}}

    def test_v2_launch_forwards_managed_env_model_as_orchestrator_root(self, monkeypatch, tmp_path):
        managed_path = tmp_path / "managed-settings.json"
        managed_path.write_text(
            json.dumps({"env": {"ANTHROPIC_MODEL": "system.ai.claude-opus-4-8"}})
        )
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_path)
        monkeypatch.setenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        launch_v2 = Mock()
        monkeypatch.setattr(v2, "launch_claude", launch_v2)

        claude.launch(
            {"workspace": WS},
            ["fix this bug"],
            options=LaunchOptions(launch_smart_routing=True),
        )

        launch_v2.assert_called_once()
        assert launch_v2.call_args.kwargs["orchestrator_root_model"] == (
            "system.ai.claude-opus-4-8"
        )

    def test_gateway_discovery_uses_direct_gateway(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(claude, "_refresh_gateway_models_cache", Mock(return_value=None))
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch({"workspace": WS, "profile": "test"}, ["--debug"], options=LaunchOptions())

        assert os.environ["OAUTH_TOKEN"] == "token"
        assert os.environ["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] == "1"
        assert calls == [["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), "--debug"]]

    def test_gateway_discovery_enabled_under_provider(self, monkeypatch):
        calls: list[list[str]] = []
        monkeypatch.delenv(v2.ENABLE_SMART_ROUTING_ENV_VAR, raising=False)
        monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)
        monkeypatch.setattr(claude, "get_databricks_token", lambda *_args: "token")
        monkeypatch.setattr(claude, "_refresh_gateway_models_cache", Mock(return_value=None))
        monkeypatch.setattr(
            claude, "exec_or_spawn", lambda argv: _capture_claude_launch(calls, argv)
        )

        claude.launch(
            {
                "workspace": WS,
                "profile": "test",
                "_claude_launch_provider": "main.default.anthropic",
            },
            ["--debug"],
            options=LaunchOptions(),
        )

        assert os.environ["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] == "1"
        assert calls == [["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), "--debug"]]


class TestGatewayModelsCache:
    @pytest.fixture(autouse=True)
    def setup(self, monkeypatch, tmp_path):
        monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "custom-claude"))
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
        monkeypatch.setattr(claude, "get_databricks_token", Mock(return_value="token"))
        monkeypatch.setattr(claude, "exec_or_spawn", Mock())
        self.cache_path = tmp_path / "custom-claude/cache/gateway-models.json"
        self.models = [{"id": "claude-new", "display_name": "New Claude"}]
        self.fetch = Mock(return_value=(self.models, None))
        monkeypatch.setattr(claude, "fetch_anthropic_gateway_models", self.fetch)

    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Databricks-Model-Provider-Service": "main.default.mps"},
            {"x-databricks-model-service-parent-schema": "main.models"},
        ],
    )
    def test_refreshes_before_each_launch_with_configured_scope(self, monkeypatch, headers):
        claude.write_json_file(
            claude.CLAUDE_SETTINGS_PATH,
            {
                "env": {
                    "ANTHROPIC_BASE_URL": f"{WS}/ai-gateway/anthropic",
                    "ANTHROPIC_CUSTOM_HEADERS": "\n".join(
                        f"{name}: {value}" for name, value in headers.items()
                    ),
                },
            },
        )
        snapshots = []
        monkeypatch.setattr(
            claude,
            "exec_or_spawn",
            lambda argv: snapshots.append(json.loads(self.cache_path.read_text())),
        )
        state = {"workspace": WS, "profile": "test"}
        claude.launch(state, [], options=LaunchOptions())
        self.fetch.return_value = ([{"id": "claude-replacement"}], None)
        claude.launch(state, [], options=LaunchOptions())
        self.fetch.assert_called_with(WS, "token", headers=headers, catalog=None)
        assert self.fetch.call_count == 2
        assert os.environ["OAUTH_TOKEN"] == "token"
        assert snapshots[0]["models"] == self.models
        assert snapshots[1]["models"] == [{"id": "claude-replacement"}]
        assert snapshots[1]["baseUrl"] == f"{WS}/ai-gateway/anthropic"
        assert snapshots[1]["fetchedAt"] > 0

    @pytest.mark.parametrize("outcome", ["routed", "fallback", "refresh_failure"])
    @pytest.mark.parametrize("relayed", [False, True])
    def test_routing_discovery_refreshes_before_setup_or_fallback(
        self, monkeypatch, outcome, relayed
    ):
        monkeypatch.delenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR)
        monkeypatch.delenv("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", raising=False)
        monkeypatch.setattr(v2, "model_picker_catalog", lambda **_kwargs: None)
        state = {"workspace": WS, "claude_relayed": relayed}
        if relayed:
            monkeypatch.setattr(claude, "_relayed_proxy", lambda state: nullcontext())
            monkeypatch.setattr(
                claude,
                "_launch_relayed",
                lambda state, binary, args, **kwargs: claude.exec_or_spawn([binary, *args]),
            )
        if outcome == "refresh_failure":
            self.fetch.return_value = (None, "HTTP 403")

        def routed_launch(*args, **kwargs):
            assert json.loads(self.cache_path.read_text())["models"] == self.models
            if outcome == "fallback":
                raise v2.ClaudeRoutingSetupError("routing setup failed")

        routed = Mock(side_effect=routed_launch)
        monkeypatch.setattr(v2, "launch_claude", routed)
        if outcome == "refresh_failure":
            claude.write_json_file(self.cache_path, {"models": self.models})
        claude.launch(state, [], options=LaunchOptions(launch_smart_routing=True))
        routed.assert_called_once()
        assert json.loads(self.cache_path.read_text())["models"] == self.models
        assert claude.exec_or_spawn.call_count == (outcome == "fallback")
        self.fetch.assert_called_once_with(WS, "token", headers={}, catalog=None)

    def test_custom_oauth_tolerates_extra_saved_state(self, monkeypatch):
        from ucode import custom_oauth

        monkeypatch.setattr(custom_oauth, "get_custom_client_token", lambda *a, **kw: "custom")
        state = {
            "workspace": WS,
            "custom_oauth": {
                "client_id": "client",
                "redirect_url": "http://localhost:8021",
                "scopes": ["all-apis"],
                "saved_metadata": "preserved",
            },
        }
        claude._refresh_gateway_models_cache(state)
        assert json.loads(self.cache_path.read_text())["models"] == self.models
        self.fetch.assert_called_once_with(WS, "custom", headers={}, catalog=None)

    def test_discovery_disabled_leaves_cache_untouched(self, monkeypatch):
        monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "0")
        claude.write_json_file(self.cache_path, {"models": ["existing"]})
        claude.launch({"workspace": WS}, [], options=LaunchOptions())
        self.fetch.assert_not_called()
        assert json.loads(self.cache_path.read_text()) == {"models": ["existing"]}

    def test_fetch_failure_warns_and_launches_with_existing_cache(self, capsys):
        claude.write_json_file(self.cache_path, {"models": ["existing"]})
        self.fetch.return_value = (None, "HTTP 503")
        claude.launch({"workspace": WS}, [], options=LaunchOptions())
        claude.exec_or_spawn.assert_called_once()
        assert json.loads(self.cache_path.read_text()) == {"models": ["existing"]}
        assert "Couldn't refresh Claude's model list before launch: HTTP 503" in (
            capsys.readouterr().out
        )

    def test_write_failure_blocks_launch_without_replacing_cache(self, monkeypatch):
        claude.write_json_file(self.cache_path, {"models": ["existing"]})
        monkeypatch.setattr("ucode.config_io.replace_file", Mock(side_effect=OSError("disk full")))
        with pytest.raises(RuntimeError):
            claude.launch({"workspace": WS}, [], options=LaunchOptions())
        claude.exec_or_spawn.assert_not_called()
        assert json.loads(self.cache_path.read_text()) == {"models": ["existing"]}

    @pytest.mark.parametrize("failed", [False, True])
    def test_relay_refreshes_after_port_fallback_and_cleans_up(self, monkeypatch, failed):
        from ucode import gateway_proxy

        server = Mock(server_address=("127.0.0.1", 54321))
        cache, client = Mock(), Mock()
        monkeypatch.setattr(claude, "_ensure_subscription_login", Mock())
        monkeypatch.setattr(
            gateway_proxy, "start_relay_proxy", Mock(return_value=(server, cache, client))
        )
        claude.write_json_file(
            claude.CLAUDE_SETTINGS_PATH, {"env": {"ANTHROPIC_BASE_URL": "http://127.0.0.1:12345"}}
        )
        process = Mock(return_value=Mock(wait=Mock(return_value=0)))
        monkeypatch.setattr(claude.subprocess_cross_os, "popen", process)
        if failed:
            self.fetch.return_value = (None, "HTTP 403")
        with pytest.raises(SystemExit):
            claude.launch(
                {"workspace": WS, "claude_relayed": True, "relayed_proxy_port": 12345},
                [],
                options=LaunchOptions(),
            )
        process.assert_called_once()
        if failed:
            assert not self.cache_path.exists()
        else:
            assert json.loads(self.cache_path.read_text())["baseUrl"] == "http://127.0.0.1:54321"
        server.shutdown.assert_called_once()
        cache.stop.assert_called_once()
        client.close.assert_called_once()
        self.fetch.assert_called_once_with(WS, "token", headers={}, catalog=None)


class TestWriteToolConfigPrunesStaleModelEnv:
    """Stale ucode-managed model env keys (ANTHROPIC_MODEL, etc.) from earlier
    ucode versions must be removed on every launch — otherwise they linger in
    settings.json and re-introduce the duplicate /model picker row that this
    change is meant to remove.
    """

    def _patch(self, monkeypatch, existing_settings):
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "read_json_safe", lambda path: existing_settings)
        written: dict = {}

        def fake_write(path, payload):
            written["payload"] = payload

        monkeypatch.setattr(claude, "write_json_file", fake_write)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "_register_web_search_mcp", lambda *a, **kw: True)
        return written

    def test_prunes_stale_anthropic_model_from_prior_run(self, monkeypatch):
        existing = {
            "env": {
                "ANTHROPIC_MODEL": "system.ai.claude-opus-4-8[1m]",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
                "MY_CUSTOM_VAR": "keep-me",
            }
        }
        written = self._patch(monkeypatch, existing)
        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-8"},
        }
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        env = written["payload"]["env"]
        assert "ANTHROPIC_MODEL" not in env
        # Family default we still write this run is preserved.
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]"
        # User-owned keys are untouched.
        assert env["MY_CUSTOM_VAR"] == "keep-me"

    def test_prunes_unused_family_default_when_models_change(self, monkeypatch):
        existing = {
            "env": {
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-4-6[1m]",
            }
        }
        written = self._patch(monkeypatch, existing)
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        env = written["payload"]["env"]
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in env
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]"

    def test_prunes_stale_name_companion_keys_from_older_ucode(self, monkeypatch):
        # An older ucode build briefly wrote `_NAME` companion env vars to give
        # the picker friendly labels. The current build only writes the raw id,
        # so any leftover `_NAME` keys must be pruned — otherwise users who
        # tested the in-between version would see stale labels.
        existing = {
            "env": {
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
                "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": "Opus 4.8 (1M)",
                "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME": "Sonnet 4.6 (1M)",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME": "Haiku 4.5",
            }
        }
        written = self._patch(monkeypatch, existing)
        state = {"workspace": WS, "claude_models": {"opus": "system.ai.claude-opus-4-8"}}
        claude.write_tool_config(state, "system.ai.claude-opus-4-8")
        env = written["payload"]["env"]
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-4-8[1m]"
        assert "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME" not in env
        assert "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME" not in env
        assert "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME" not in env


class TestClaudeSettingSources:
    @pytest.mark.parametrize(
        ("args", "include_user"),
        [
            ([], True),
            (["--setting-sources", "project,local"], False),
            (["--setting-sources=project,local"], False),
            (["--setting-sources="], False),
            (["--setting-sources", ""], False),
            (["--setting-sources=user", "--setting-sources", "project,local"], False),
            (["--setting-sources=project,local", "--setting-sources=user"], True),
            (["--", "--setting-sources=project,local"], True),
            (["--setting-sources", " local, user "], True),
            (["--append-system-prompt", "--setting-sources=project,local"], True),
        ],
    )
    def test_user_scope_follows_options(self, args, include_user):
        assert claude.setting_sources_include_user(args) is include_user


class TestBuildClaudeArgv:
    @pytest.mark.parametrize("caller_form", ["inline", "file", "equals"])
    @pytest.mark.parametrize("launch_mode", ["direct", "relayed", "routing"])
    def test_caller_search_deny_survives_gateway_settings(
        self, tmp_path, monkeypatch, caller_form, launch_mode
    ):
        settings_path = tmp_path / "ucode-settings.json"
        settings_path.write_text(
            json.dumps({"apiKeyHelper": "gateway-helper", "permissions": {"deny": ["WebSearch"]}})
        )
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        denied_tool = "mcp__web-search__web_search"
        caller = {
            "apiKeyHelper": "caller-helper",
            "permissions": {"deny": [denied_tool, "Bash(rm:*)"], "allow": ["Read"]},
        }
        caller_file = tmp_path / "caller settings.json"
        caller_file.write_text(json.dumps(caller))
        original_files = settings_path.read_bytes(), caller_file.read_bytes()
        value = str(caller_file) if caller_form == "file" else json.dumps(caller)
        args = [f"--settings={value}"] if caller_form == "equals" else ["--settings", value]
        args.extend(["--disallowedTools", "Write", "--print", "Read the release notes"])
        original_args = list(args)

        if launch_mode == "routing":
            settings, remaining = claude._compose_v2_settings(args)
            argv = claude._build_claude_argv("claude", remaining, settings_override=settings)
        else:
            argv = claude._build_claude_argv("claude", args, relayed=launch_mode == "relayed")

        assert argv.count("--settings") == 1
        merged = json.loads(argv[argv.index("--settings") + 1])
        assert set(merged["permissions"]["deny"]) == {denied_tool, "Bash(rm:*)", "WebSearch"}
        assert len(merged["permissions"]["deny"]) == 3
        assert merged["permissions"]["allow"] == ["Read"]
        assert merged["apiKeyHelper"] == ("" if launch_mode == "relayed" else "gateway-helper")
        assert argv[-4:] == ["--disallowedTools", "Write", "--print", "Read the release notes"]
        assert args == original_args
        assert (settings_path.read_bytes(), caller_file.read_bytes()) == original_files

    def test_multiple_caller_denies_survive_empty_launch_override(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "ucode-settings.json"
        settings_path.write_text(json.dumps({"permissions": {"deny": ["WebSearch"]}}))
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        first = {"permissions": {"deny": ["mcp__web-search__web_search", "WebSearch"]}}
        second = {"permissions": {"deny": ["Bash(rm:*)"], "allow": ["Read"]}}
        override = {"permissions": {"deny": []}, "env": {"PER_LAUNCH": "preserved"}}

        argv = claude._build_claude_argv(
            "claude",
            ["--settings", json.dumps(first), f"--settings={json.dumps(second)}"],
            settings_override=override,
        )

        merged = json.loads(argv[2])
        assert merged["permissions"] == {
            "deny": ["mcp__web-search__web_search", "WebSearch", "Bash(rm:*)"],
            "allow": ["Read"],
        }
        assert merged["env"] == {"PER_LAUNCH": "preserved"}
        assert override == {"permissions": {"deny": []}, "env": {"PER_LAUNCH": "preserved"}}

    @pytest.mark.parametrize("permissions", [{}, {"deny": []}, {"allow": ["Read"]}])
    def test_caller_without_denies_keeps_native_search_disabled(
        self, tmp_path, monkeypatch, permissions
    ):
        settings_path = tmp_path / "ucode-settings.json"
        settings_path.write_text(json.dumps({"permissions": {"deny": ["WebSearch"]}}))
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)

        argv = claude._build_claude_argv(
            "claude", ["--settings", json.dumps({"permissions": permissions})]
        )

        merged = json.loads(argv[2])
        assert merged["permissions"]["deny"] == ["WebSearch"]
        assert merged["permissions"].get("allow") == permissions.get("allow")

    def test_no_caller_settings_uses_ucode_file(self, monkeypatch):
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        argv = claude._build_claude_argv("claude", ["-p", "hi"])
        assert argv == ["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), "-p", "hi"]

    def test_non_relayed_does_not_set_setting_sources(self, monkeypatch):
        # Normal launches must keep loading user settings (hooks/permissions) —
        # no --setting-sources so nothing changes for the stored-key path.
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        argv = claude._build_claude_argv("claude", ["-p", "hi"], relayed=False)
        assert "--setting-sources" not in argv

    @pytest.mark.parametrize("token", [None, "headless-token"])
    def test_relayed_oauth_override_depends_on_process_env(self, monkeypatch, token):
        if token is None:
            monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        else:
            monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
        env = claude._relayed_credential_override()["env"]
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == (token or "")

    def test_relayed_loads_default_scopes_without_injecting_mcp(self, monkeypatch):
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"env": {}})
        argv = claude._build_claude_argv("claude", ["-p", "hi"], relayed=True)
        assert "--setting-sources" not in argv
        assert "--mcp-config" not in argv
        assert json.loads(argv[argv.index("--settings") + 1])["apiKeyHelper"] == ""

    def test_relayed_always_suppresses_credentials_and_keeps_preferences(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "headless-token")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        user_settings = tmp_path / "settings.json"
        user_settings.write_text(
            json.dumps({"env": {"CLAUDE_CODE_OAUTH_TOKEN": "stale-user-token"}})
        )
        gateway_settings = tmp_path / "ucode-settings.json"
        gateway_settings.write_text(
            json.dumps(
                {
                    "apiKeyHelper": "gateway-helper",
                    "env": {
                        "ANTHROPIC_BASE_URL": "http://localhost",
                        "ANTHROPIC_CUSTOM_HEADERS": "X-Team: a",
                    },
                }
            )
        )
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", gateway_settings)
        args = [
            "--settings",
            json.dumps(
                {
                    "apiKeyHelper": "caller",
                    "model": "example",
                    "statusLine": {"type": "command"},
                    "otelHeadersHelper": "headers",
                    "forceLoginMethod": "claudeai",
                    "env": {
                        "CLAUDE_CODE_OAUTH_TOKEN": "keep",
                        "OTHER": "keep",
                        **dict.fromkeys(claude.CLAUDE_BLANKED_ENV_KEYS, "bad"),
                    },
                }
            ),
        ]

        argv = claude._build_claude_argv("claude", args, relayed=True)

        settings = json.loads(argv[argv.index("--settings") + 1])
        assert settings["apiKeyHelper"] == ""
        assert settings["env"] == {
            "ANTHROPIC_BASE_URL": "http://localhost",
            "ANTHROPIC_CUSTOM_HEADERS": "X-Team: a",
            "CLAUDE_CODE_OAUTH_TOKEN": "headless-token",
            "OTHER": "keep",
            **dict.fromkeys(claude.CLAUDE_BLANKED_ENV_KEYS, ""),
        }
        assert settings["model"] == "example"
        assert settings["statusLine"] == {"type": "command"}
        assert settings["otelHeadersHelper"] == "headers"
        assert settings["forceLoginMethod"] == "claudeai"
        assert (
            json.loads(user_settings.read_text())["env"]["CLAUDE_CODE_OAUTH_TOKEN"]
            == "stale-user-token"
        )
        assert "--setting-sources" not in argv
        assert "--mcp-config" not in argv

    @pytest.mark.parametrize(
        "sources", [["--setting-sources", "project,local"], ["--setting-sources=project,local"]]
    )
    def test_relayed_with_caller_settings_keeps_setting_sources(self, monkeypatch, sources):
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"env": {}})
        caller = json.dumps({"statusLine": {"type": "command", "command": "sl"}})
        argv = claude._build_claude_argv("claude", ["--settings", caller, *sources], relayed=True)
        assert argv[-len(sources) :] == sources
        assert (
            sum(arg == "--setting-sources" or arg.startswith("--setting-sources=") for arg in argv)
            == 1
        )
        assert argv.count("--settings") == 1

    def test_relayed_respects_caller_strict_mcp_config(self, monkeypatch):
        monkeypatch.setattr(claude, "read_json_safe", lambda path: {})
        argv = claude._build_claude_argv(
            "claude", ["--strict-mcp-config", "--mcp-config", "{}"], relayed=True
        )
        assert argv.count("--mcp-config") == 1
        assert argv[-3:] == ["--strict-mcp-config", "--mcp-config", "{}"]

    def test_inline_caller_settings_merged_into_single_flag(self, monkeypatch):
        ucode_settings = {
            "apiKeyHelper": "ucode-helper",
            "env": {"ANTHROPIC_BASE_URL": "https://gw"},
            "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "ucode-stop"}]}]},
        }
        monkeypatch.setattr(claude, "read_json_safe", lambda p: ucode_settings)
        caller = json.dumps(
            {
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "caller-stop"}]}]},
                "statusLine": {"type": "command", "command": "sl"},
            }
        )
        argv = claude._build_claude_argv("claude", ["--settings", caller, "-p", "hi"])
        # Exactly one --settings reaches Claude, and the caller's raw flag is gone.
        assert argv.count("--settings") == 1
        assert argv[:2] == ["claude", "--settings"]
        assert argv[3:] == ["-p", "hi"]
        merged = json.loads(argv[2])
        # ucode's gateway config survives.
        assert merged["apiKeyHelper"] == "ucode-helper"
        assert merged["env"]["ANTHROPIC_BASE_URL"] == "https://gw"
        # The caller's own (non-hook) settings pass through.
        assert merged["statusLine"] == {"type": "command", "command": "sl"}
        # Hooks from BOTH sides fire (unioned, not clobbered).
        stop_cmds = [h["command"] for e in merged["hooks"]["Stop"] for h in e["hooks"]]
        assert "ucode-stop" in stop_cmds
        assert "caller-stop" in stop_cmds

    def test_equals_form_is_handled(self, monkeypatch):
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        caller = json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "c"}]}]}})
        argv = claude._build_claude_argv("claude", [f"--settings={caller}"])
        assert argv.count("--settings") == 1
        merged = json.loads(argv[2])
        assert merged["apiKeyHelper"] == "u"
        assert merged["hooks"]["Stop"][0]["hooks"][0]["command"] == "c"

    def test_ucode_wins_on_conflicting_env(self, monkeypatch):
        monkeypatch.setattr(
            claude, "read_json_safe", lambda p: {"env": {"ANTHROPIC_BASE_URL": "https://ucode"}}
        )
        caller = json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://caller", "FOO": "bar"}})
        argv = claude._build_claude_argv("claude", ["--settings", caller])
        merged = json.loads(argv[2])
        assert merged["env"]["ANTHROPIC_BASE_URL"] == "https://ucode"  # ucode wins
        assert merged["env"]["FOO"] == "bar"  # caller's non-conflicting key kept

    def test_file_path_caller_settings(self, tmp_path, monkeypatch):
        caller_file = tmp_path / "caller.json"
        caller_file.write_text(
            json.dumps(
                {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "cs"}]}]}}
            )
        )
        # The caller file is read directly; read_json_safe is only used for
        # ucode's own settings file.
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        argv = claude._build_claude_argv("claude", ["--settings", str(caller_file)])
        assert argv.count("--settings") == 1
        merged = json.loads(argv[2])
        assert merged["apiKeyHelper"] == "u"
        assert merged["hooks"]["SessionStart"][0]["hooks"][0]["command"] == "cs"

    def test_malformed_inline_json_raises(self, monkeypatch):
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        # Clearly-intended-as-JSON but broken: fail loudly rather than pass it
        # through as a second, colliding --settings flag.
        with pytest.raises(RuntimeError, match="not valid JSON"):
            claude._build_claude_argv("claude", ["--settings", '{"hooks": '])

    def test_nonexistent_file_raises(self, monkeypatch):
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        with pytest.raises(RuntimeError, match="file not found"):
            claude._build_claude_argv("claude", ["--settings", "/no/such/settings.json"])

    def test_non_object_file_json_raises(self, tmp_path, monkeypatch):
        # A --settings file whose JSON is not an object (e.g. an array) can't be
        # merged; fail loudly. (An inline value only enters the JSON branch when
        # it starts with "{", so the non-object case is reachable via a file.)
        bad_file = tmp_path / "bad.json"
        bad_file.write_text("[1, 2, 3]")
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        with pytest.raises(RuntimeError, match="must be a JSON object"):
            claude._build_claude_argv("claude", ["--settings", str(bad_file)])

    def test_malformed_file_json_raises(self, tmp_path, monkeypatch):
        bad_file = tmp_path / "bad.json"
        bad_file.write_text('{"hooks": ')
        monkeypatch.setattr(claude, "read_json_safe", lambda p: {"apiKeyHelper": "u"})
        with pytest.raises(RuntimeError, match="not valid JSON"):
            claude._build_claude_argv("claude", ["--settings", str(bad_file)])


class TestLaunchUgHeaders:
    """``ug --header`` / ``UG_HEADERS`` reach Claude through the launch's ``--settings``."""

    BASE = "User-Agent: ug-claude\nX-Team: from-settings"

    @pytest.fixture(autouse=True)
    def settings_path(self, tmp_path, monkeypatch):
        path = tmp_path / "ucode-settings.json"
        path.write_text(
            json.dumps({"apiKeyHelper": "helper", "env": {"ANTHROPIC_CUSTOM_HEADERS": self.BASE}})
        )
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", path)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "user-settings.json")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "managed.json")
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(claude, "ensure_hooks_modules_gate", lambda: None)
        monkeypatch.setattr(claude, "header_mod_active", lambda *, require_current=False: False)
        monkeypatch.setattr(claude, "recipe_mod_active", lambda: True)
        project = tmp_path / "project"
        project.mkdir()
        monkeypatch.chdir(project)
        return path

    @staticmethod
    def _headers(argv: list[str]) -> list[str]:
        value = argv[argv.index("--settings") + 1]
        settings = json.loads(value if value.startswith("{") else Path(value).read_text())
        return settings["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()

    def _launch_headers(self, monkeypatch, launch_mode: str, args: list[str]) -> list[str]:
        if launch_mode == "routing":
            launched = Mock()
            monkeypatch.setattr(v2, "launch_claude", launched)
            claude.launch({}, args, options=LaunchOptions(launch_smart_routing=True))
            settings, _ = launched.call_args.kwargs["compose_settings"](args)
            return settings["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
        if launch_mode == "relayed":
            argv = claude._build_claude_argv(
                "claude", args, relayed=True, launch_headers=claude._launch_headers()
            )
            return self._headers(argv)
        # A direct launch's settings file lasts only as long as the launch.
        launched_headers: list[list[str]] = []

        def spawn(argv: list[str]) -> int:
            launched_headers.append(self._headers(argv))
            return 0

        monkeypatch.setattr(claude, "spawn_and_wait", spawn)
        monkeypatch.setattr(claude, "exec_or_spawn", Mock(side_effect=AssertionError("exec")))
        with pytest.raises(SystemExit):
            claude.launch({}, args, options=LaunchOptions())
        return launched_headers[0]

    @pytest.mark.parametrize("launch_mode", ["direct", "relayed", "routing"])
    @pytest.mark.parametrize("caller", [None, "X-Caller: kept"], ids=["no-caller", "caller"])
    def test_added_after_settings_headers_without_replacing_them(
        self, settings_path, monkeypatch, launch_mode, caller
    ):
        warnings: list[str] = []
        monkeypatch.setattr(claude, "print_warning", warnings.append)
        monkeypatch.setenv(
            "UG_HEADERS", "x-team: from-launch\nnot a header\nX-Trace: one\nX-Trace: two"
        )
        args = ["-p", "hi"]
        if caller:
            args = ["--settings", json.dumps({"env": {"ANTHROPIC_CUSTOM_HEADERS": caller}}), *args]
        before = settings_path.read_bytes()

        headers = self._launch_headers(monkeypatch, launch_mode, args)

        # ug's settings outrank the caller's, as without UG_HEADERS.
        assert headers == [*self.BASE.splitlines(), "X-Trace: two"]
        assert settings_path.read_bytes() == before
        assert not [warning for warning in warnings if "UG_HEADERS" in warning]

    @pytest.mark.parametrize("ug_headers", [None, "X-Launch: secret"], ids=["unset", "set"])
    def test_routed_launch_keeps_settings_private_only_with_them(self, monkeypatch, ug_headers):
        if ug_headers:
            monkeypatch.setenv("UG_HEADERS", ug_headers)
        else:
            monkeypatch.delenv("UG_HEADERS", raising=False)
        launched = Mock()
        monkeypatch.setattr(v2, "launch_claude", launched)

        claude.launch({}, [], options=LaunchOptions(launch_smart_routing=True))

        assert launched.call_args.kwargs["private_settings"] is bool(ug_headers)
        scrub_settings = launched.call_args.kwargs["scrub_settings"]
        if not ug_headers:
            assert scrub_settings is None
            return
        compose_settings = launched.call_args.kwargs["compose_settings"]
        settings, _ = compose_settings([])
        assert "X-Launch: secret" in settings["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        # A session respawned from the agent view after ug exits keeps ug's own headers.
        scrubbed = scrub_settings(settings)
        assert scrubbed == {
            **settings,
            "env": {
                **settings["env"],
                "ANTHROPIC_CUSTOM_HEADERS": claude._compose_v2_settings([])[0]["env"][
                    "ANTHROPIC_CUSTOM_HEADERS"
                ],
            },
        }
        assert "secret" not in json.dumps(scrubbed)

    def test_direct_launch_keeps_them_off_the_command_line_and_the_disk(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "X-Token: secret-value")
        launched: list[tuple[list[str], int, str]] = []

        def record(argv: list[str]) -> int:
            path = Path(argv[argv.index("--settings") + 1])
            launched.append((argv, path.stat().st_mode & 0o777, path.read_text()))
            return 3

        monkeypatch.setattr(claude, "spawn_and_wait", record)
        # Exec replaces ug, which would then never delete the file.
        monkeypatch.setattr(claude, "exec_or_spawn", Mock(side_effect=AssertionError("exec")))

        with pytest.raises(SystemExit) as exit_info:
            claude.launch({}, ["-p", "hi"], options=LaunchOptions())

        assert exit_info.value.code == 3
        ((argv, mode, settings),) = launched
        assert not [arg for arg in argv if "secret-value" in arg]
        assert "X-Token: secret-value" in json.loads(settings)["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        assert not Path(argv[argv.index("--settings") + 1]).parent.exists()
        if os.name != "nt":
            assert mode == 0o600

    @pytest.mark.skipif(os.name == "nt", reason="POSIX ending signals")
    @pytest.mark.parametrize("launch_name", ["_launch_direct", "_launch_relayed"])
    def test_a_signal_that_would_end_ug_ends_claude_then_its_settings_then_ug(
        self, monkeypatch, tmp_path, launch_name
    ):
        # Dying of the signal would end the test run, so ug's death is recorded instead.
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))
        marker = tmp_path / "claude-ended"
        steps: list[str] = []
        # The child asks for ug's SIGTERM, which only a launch that ends it hands back.
        child = (
            "import os, pathlib, signal, sys, time\n"
            "def ended(*_):\n"
            "    pathlib.Path(sys.argv[1]).touch()\n"
            "    sys.exit(7)\n"
            "signal.signal(signal.SIGTERM, ended)\n"
            "os.kill(os.getppid(), signal.SIGTERM)\n"
            "time.sleep(20)\n"
        )

        @contextmanager
        def launch_argv(*_args, **_kwargs):
            try:
                yield SimpleNamespace(
                    argv=[sys.executable, "-c", child, str(marker)],
                    private_settings_file=True,
                )
            finally:
                steps.append(f"settings deleted, claude ended: {marker.exists()}")

        monkeypatch.setattr(claude, "_claude_launch_argv", launch_argv)
        launch = getattr(claude, launch_name)
        args = (
            ({}, "claude", ["-p", "hi"])
            if launch_name == "_launch_relayed"
            else ("claude", ["-p", "hi"])
        )
        kwargs = (
            {}
            if launch_name == "_launch_relayed"
            else {"settings_override": None, "server_side_web_search": False}
        )

        with pytest.raises(SystemExit):
            launch(*args, **kwargs)

        assert steps == ["settings deleted, claude ended: True"]
        launcher.exit_like_child.assert_called_once_with(-signal.SIGTERM)

    def test_a_current_header_mod_sends_them_so_the_launch_still_execs(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "X-Trace: by-mod")
        monkeypatch.setattr(
            claude, "header_mod_active", lambda *, require_current=False: require_current
        )
        argvs: list[list[str]] = []
        monkeypatch.setattr(claude, "exec_or_spawn", argvs.append)
        monkeypatch.setattr(claude, "spawn_and_wait", Mock(side_effect=AssertionError("spawn")))

        claude.launch({}, ["-p", "hi"], options=LaunchOptions())

        assert len(argvs) == 1
        assert all("by-mod" not in arg for arg in argvs[0])
        assert claude._launch_headers() == {}

    @pytest.mark.parametrize("launch_mode", ["direct", "relayed", "routing"])
    def test_nested_launch_starts_from_its_own_settings(self, monkeypatch, launch_mode):
        # Claude exports its settings env to tools, so a nested `ug claude` inherits the
        # parent's merged value; it must not become the base or repeat the parent's lines.
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", f"{self.BASE}\nX-Parent: stale")
        monkeypatch.setenv("UG_HEADERS", "X-Trace: nested")

        headers = self._launch_headers(monkeypatch, launch_mode, ["-p", "hi"])

        assert headers == [*self.BASE.splitlines(), "X-Trace: nested"]

    def test_without_ug_headers_the_launch_is_unchanged(self, monkeypatch):
        argvs: list[list[str]] = []
        monkeypatch.setattr(claude, "exec_or_spawn", argvs.append)
        monkeypatch.setattr(claude, "print_warning", Mock())

        claude.launch({}, ["-p", "hi"], options=LaunchOptions())

        assert argvs == [["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), "-p", "hi"]]
        settings, _ = claude._compose_v2_settings([], launch_headers=claude._launch_headers())
        assert settings["env"]["ANTHROPIC_CUSTOM_HEADERS"] == self.BASE

    def test_only_the_launch_composes_them_into_routed_settings(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "X-Trace: one")
        settings, _ = claude._compose_v2_settings([])
        assert settings["env"]["ANTHROPIC_CUSTOM_HEADERS"] == self.BASE
        assert claude.effective_launch_settings()["env"]["ANTHROPIC_CUSTOM_HEADERS"] == self.BASE

    def test_never_sets_a_header_ug_reserves(self, monkeypatch):
        monkeypatch.setenv(
            "UG_HEADERS",
            "authorization: Bearer launch\nX-API-Key: launch\ncontent-type: text/plain\n"
            f"{claude.MODEL_PROVIDER_SERVICE_HEADER}: launch\n"
            f"{claude.MODEL_SERVICE_PARENT_SCHEMA_HEADER}: launch\n"
            f"{claude.SELECTOR_HEADER_NAMES[0]}: launch\nX-Trace: one",
        )

        argv = claude._build_claude_argv(
            "claude", ["-p", "hi"], launch_headers=claude._launch_headers()
        )

        assert self._headers(argv) == [*self.BASE.splitlines(), "X-Trace: one"]

    def test_a_managed_run_leaves_them_out_and_warns(self, monkeypatch):
        monkeypatch.setattr(claude, "published_agent_config_used", lambda: True)
        warnings: list[str] = []
        argvs: list[list[str]] = []
        monkeypatch.setattr(claude, "print_warning", warnings.append)
        monkeypatch.setattr(claude, "exec_or_spawn", argvs.append)
        monkeypatch.setenv("UG_HEADERS", "X-Trace: one")

        claude.launch({}, ["-p", "hi"], options=LaunchOptions())

        assert argvs == [["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), "-p", "hi"]]
        assert len(warnings) == 1
        assert "published agent configuration" in warnings[0]

    @pytest.mark.parametrize("source", ["base", "drop-in", "drop-in-with-bom"])
    @pytest.mark.parametrize("mod", [False, True], ids=["no-mod", "mod"])
    def test_managed_headers_leave_them_to_the_header_mod(self, tmp_path, monkeypatch, source, mod):
        managed = {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Admin: set"}}
        if source == "base":
            (tmp_path / "managed.json").write_text(json.dumps(managed))
        else:
            (tmp_path / "managed-settings.d").mkdir()
            # Windows PowerShell 5.1 writes a BOM.
            encoding = "utf-8-sig" if source == "drop-in-with-bom" else "utf-8"
            (tmp_path / "managed-settings.d" / "10-admin.json").write_text(
                json.dumps(managed), encoding=encoding
            )
        monkeypatch.setattr(claude, "header_mod_active", lambda *, require_current=False: mod)
        warnings: list[str] = []
        argvs: list[list[str]] = []
        monkeypatch.setattr(claude, "print_warning", warnings.append)
        monkeypatch.setattr(claude, "exec_or_spawn", argvs.append)
        monkeypatch.setenv("UG_HEADERS", "X-Trace: one")

        claude.launch({}, ["-p", "hi"], options=LaunchOptions())

        # Managed settings outrank --settings, so the header mod adds them instead.
        assert argvs == [["claude", "--settings", str(claude.CLAUDE_SETTINGS_PATH), "-p", "hi"]]
        assert len(warnings) == (0 if mod else 1)
        if not mod:
            assert "won't send your `ug --header` / UG_HEADERS headers" in warnings[0]


class TestServerSideWebSearchOptIn:
    ENV = "UG_CLAUDE_SERVER_SIDE_WEB_SEARCH"
    CALLER = {"deniedMcpServers": [{"serverName": "web-search"}], "env": {"A": "1"}}

    @pytest.fixture
    def settings_path(self, tmp_path, monkeypatch):
        path = tmp_path / "ucode-settings.json"
        path.write_text(
            json.dumps(
                {
                    "apiKeyHelper": "gateway-helper",
                    "permissions": {"deny": ["WebSearch", "WebSearch(domain:evil.test)"]},
                }
            )
        )
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", path)
        monkeypatch.setattr(claude, "CLAUDE_USER_SETTINGS_PATH", tmp_path / "user-settings.json")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "managed.json")
        monkeypatch.delenv(self.ENV, raising=False)
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        project = tmp_path / "project"
        project.mkdir()
        monkeypatch.chdir(project)
        # Windows resolves the launch binary on PATH, where Claude Code isn't installed.
        monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
        monkeypatch.setattr(claude, "ensure_hooks_modules_gate", lambda: None)
        return path

    @staticmethod
    def _normal(monkeypatch, state=None, args=None):
        """The settings the normal launch path hands to Claude Code, and the warnings it printed."""
        argvs: list[list[str]] = []
        warnings: list[str] = []
        monkeypatch.setattr(claude, "exec_or_spawn", argvs.append)
        monkeypatch.setattr(claude, "print_warning", warnings.append)
        args = (
            ["--settings", json.dumps(TestServerSideWebSearchOptIn.CALLER)]
            if args is None
            else args
        )
        claude.launch(state or {}, args, options=LaunchOptions())
        argv = argvs[0]
        value = argv[argv.index("--settings") + 1]
        settings = (
            json.loads(value) if value.startswith("{") else json.loads(Path(value).read_text())
        )
        return settings, warnings

    @staticmethod
    def _routing(monkeypatch, state=None, args=None):
        """The settings the smart-routing launch path composes, and the warnings it printed."""
        launched = Mock()
        warnings: list[str] = []
        monkeypatch.setattr(v2, "launch_claude", launched)
        monkeypatch.setattr(claude, "print_warning", warnings.append)
        args = (
            ["--settings", json.dumps(TestServerSideWebSearchOptIn.CALLER)]
            if args is None
            else args
        )
        claude.launch(state or {}, args, options=LaunchOptions(launch_smart_routing=True))
        settings, _ = launched.call_args.kwargs["compose_settings"](args)
        return settings, warnings

    @pytest.fixture(params=["_normal", "_routing"])
    def launch_settings(self, request, monkeypatch):
        monkeypatch.setattr(claude, "header_mod_active", lambda *, require_current=False: True)
        monkeypatch.setattr(claude, "recipe_mod_active", lambda: True)
        return lambda **kwargs: getattr(self, request.param)(monkeypatch, **kwargs)

    @pytest.mark.parametrize("env", [None, "0", "false", "NO", "off"])
    def test_off_unless_forced_on(self, settings_path, monkeypatch, launch_settings, env):
        if env is not None:
            monkeypatch.setenv(self.ENV, env)
        settings, warnings = launch_settings()
        assert "WebSearch" in settings["permissions"]["deny"]
        assert settings["deniedMcpServers"] == [{"serverName": "web-search"}]
        assert warnings == []

    @pytest.mark.parametrize("env", ["1", "true", "YES", "on"])
    @pytest.mark.parametrize("caller_denied", [["web-search"], ["web-search", "web_search"]])
    def test_forced_on_drops_bare_deny_and_hides_gpt_search(
        self, settings_path, monkeypatch, launch_settings, env, caller_denied
    ):
        monkeypatch.setenv(self.ENV, env)
        before = settings_path.read_bytes()
        caller = {"deniedMcpServers": [{"serverName": name} for name in caller_denied]}

        settings, warnings = launch_settings(args=["--settings", json.dumps(caller)])

        assert settings["permissions"]["deny"] == ["WebSearch(domain:evil.test)"]
        assert settings["deniedMcpServers"] == [
            {"serverName": "web-search"},
            {"serverName": claude.WEB_SEARCH_MCP_NAME},
        ]
        assert settings["apiKeyHelper"] == "gateway-helper"
        assert warnings == []
        assert settings_path.read_bytes() == before

    def test_forced_on_without_caller_settings_goes_inline(self, settings_path, monkeypatch):
        monkeypatch.setenv(self.ENV, "1")
        settings, _ = self._normal(monkeypatch, args=["-p", "hi"])
        assert "WebSearch" not in settings["permissions"]["deny"]

    @pytest.mark.parametrize(
        ("saved", "env", "on"),
        [
            (True, None, True),
            (False, "1", True),
            (False, None, False),
            (None, None, False),
        ],
    )
    def test_saved_setting_and_env_decide_the_launch(
        self, settings_path, monkeypatch, launch_settings, saved, env, on
    ):
        if env is not None:
            monkeypatch.setenv(self.ENV, env)
        state = {} if saved is None else {"claude_server_side_web_search": saved}

        settings, _ = launch_settings(state=state)

        assert ("WebSearch" not in settings["permissions"]["deny"]) is on
        hidden = {"serverName": claude.WEB_SEARCH_MCP_NAME} in settings["deniedMcpServers"]
        assert hidden is on

    @pytest.fixture
    def blocker(self, tmp_path, monkeypatch):
        """Writers of settings a launch cannot override, keyed by where the deny lives."""
        user = tmp_path / "custom"
        user.mkdir()
        deny = json.dumps({"permissions": {"deny": ["WebSearch"]}})

        def place(where):
            if where in ("managed", "managed_bom", "invalid"):
                path = tmp_path / "managed.json"
            elif where in ("drop_in", "utf16"):
                path = tmp_path / "managed-settings.d" / "10-policy.json"
                path.parent.mkdir()
            else:
                monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(user))
                path = user / "settings.json"
            if where == "utf16":
                path.write_bytes(deny.encode("utf-16"))
            elif where == "managed_bom":
                path.write_bytes(b"\xef\xbb\xbf" + deny.encode())
            elif where == "invalid":
                path.write_text("{not json")
            else:
                path.write_text(deny)
            return path

        return place

    @pytest.mark.parametrize(
        "where", ["managed", "drop_in", "user", "managed_bom", "invalid", "utf16"]
    )
    @pytest.mark.parametrize("saved", [False, True])
    def test_unchangeable_deny_keeps_gpt_search_and_warns(
        self, settings_path, monkeypatch, launch_settings, blocker, where, saved
    ):
        # Opted in by the env var, or by the saved setting alone.
        if not saved:
            monkeypatch.setenv(self.ENV, "1")
        denying = blocker(where)

        settings, warnings = launch_settings(
            state={"claude_server_side_web_search": True} if saved else {}
        )

        assert "WebSearch" in settings["permissions"]["deny"]
        assert settings["deniedMcpServers"] == [{"serverName": "web-search"}]
        assert len(warnings) == 1
        assert str(denying) in warnings[0]
        assert "keeps ug's web_search MCP" in warnings[0]

    @pytest.mark.parametrize("name", ["settings.json", "settings.local.json"])
    def test_project_settings_deny_keeps_gpt_search_and_warns(
        self, settings_path, tmp_path, monkeypatch, launch_settings, name
    ):
        monkeypatch.setenv(self.ENV, "1")
        denying = tmp_path / "project" / ".claude" / name
        denying.parent.mkdir()
        denying.write_text(json.dumps({"permissions": {"deny": ["WebSearch"]}}))

        settings, warnings = launch_settings()

        assert settings["deniedMcpServers"] == [{"serverName": "web-search"}]
        assert len(warnings) == 1
        assert str(denying) in warnings[0]

    def test_drop_ins_claude_code_ignores_do_not_block(
        self, settings_path, tmp_path, monkeypatch, launch_settings
    ):
        monkeypatch.setenv(self.ENV, "1")
        drop_ins = tmp_path / "managed-settings.d"
        drop_ins.mkdir()
        (drop_ins / ".hidden.json").write_text(json.dumps({"permissions": {"deny": ["WebSearch"]}}))
        (drop_ins / "x.json").mkdir()
        (drop_ins / "x.json" / "inner.json").write_text("{not json")

        settings, warnings = launch_settings()

        assert "WebSearch" not in settings["permissions"]["deny"]
        assert warnings == []

    @pytest.mark.parametrize("scope", ["scoped_managed", "default_user_when_config_dir_set"])
    def test_other_denies_do_not_block(
        self, settings_path, tmp_path, monkeypatch, launch_settings, scope
    ):
        if scope == "scoped_managed":
            (tmp_path / "managed.json").write_text(
                json.dumps({"permissions": {"deny": ["WebSearch(domain:evil.test)"]}})
            )
        else:
            (tmp_path / "user-settings.json").write_text(
                json.dumps({"permissions": {"deny": ["WebSearch"]}})
            )
            elsewhere = tmp_path / "elsewhere"
            elsewhere.mkdir()
            monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(elsewhere))
        monkeypatch.setenv(self.ENV, "1")

        settings, warnings = launch_settings()

        assert "WebSearch" not in settings["permissions"]["deny"]
        assert warnings == []


class TestClaudeSmartRouting:
    def _capture_write(self, monkeypatch, existing, written):
        monkeypatch.setattr(claude, "backup_existing_file", lambda *a, **kw: True)
        monkeypatch.setattr(claude, "read_json_safe", lambda path: existing)
        monkeypatch.setattr(
            claude, "write_json_file", lambda path, payload: written.append(payload)
        )
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "_register_web_search_mcp", lambda *a, **kw: True)

    def test_write_config_removes_legacy_routing_hooks(self, monkeypatch):
        written: list = []
        existing = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "Bash", "hooks": [{"command": "user-policy"}]},
                    {
                        "matcher": "Agent|Task",
                        "hooks": [{"command": "ucode claude-router-hook route-subagent"}],
                    },
                ]
            }
        }
        self._capture_write(monkeypatch, existing, written)
        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-8"},
            claude.SMART_ROUTING_STATE_KEY: True,
        }
        claude.write_tool_config(state, "system.ai.claude-opus-4-8", route_root_model=None)
        assert written[0]["hooks"]["PreToolUse"] == [
            {"matcher": "Bash", "hooks": [{"command": "user-policy"}]}
        ]

    def test_root_model_pins_anthropic_model(self, monkeypatch):
        written: list = []
        self._capture_write(monkeypatch, {}, written)
        state = {
            "workspace": WS,
            "claude_models": {"opus": "system.ai.claude-opus-4-8"},
            claude.SMART_ROUTING_STATE_KEY: True,
        }
        claude.write_tool_config(
            state, "system.ai.claude-opus-4-8", route_root_model="system.ai.claude-sonnet-5"
        )
        assert written[0]["env"]["ANTHROPIC_MODEL"] == "system.ai.claude-sonnet-5"

    def test_provider_suppresses_routing_hooks(self, monkeypatch):
        written: list = []
        self._capture_write(monkeypatch, {}, written)
        state = {"workspace": WS, claude.SMART_ROUTING_STATE_KEY: True}
        # Under a Model Provider Service no Databricks model is pinned, so routing
        # is inapplicable — hooks must not be installed even when the flag is set.
        claude.write_tool_config(state, None, provider="cat.sch.svc")
        assert "hooks" not in written[0] or "PreToolUse" not in written[0]["hooks"]

    def test_disable_removes_only_ucode_hooks(self, tmp_path, monkeypatch):
        settings_path = tmp_path / "ucode-settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [{"type": "command", "command": "user-policy"}],
                            },
                            {
                                "matcher": "Agent|Task",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "ucode claude-router-hook route-subagent",
                                    }
                                ],
                            },
                        ],
                        "SessionStart": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "ucode claude-router-hook session-start",
                                    }
                                ]
                            }
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings_path)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude_routing, "clear_routing_artifacts", lambda: None)
        state = {"workspace": WS, claude.SMART_ROUTING_STATE_KEY: True}

        assert claude.disable_smart_routing(state) is True

        doc = json.loads(settings_path.read_text())
        assert state.get(claude.SMART_ROUTING_STATE_KEY) is None
        assert list(doc["hooks"]) == ["PreToolUse"]
        assert doc["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "user-policy"


class TestEnsureSubscriptionLogin:
    """Relayed launch's subscription-login gate."""

    @staticmethod
    def _forbid_subprocess(monkeypatch):
        """Fail loudly if the CLI is shelled out to at all (status probe or login)."""

        def _boom(*args, **kwargs):
            raise AssertionError(f"unexpected subprocess call: {args!r}")

        monkeypatch.setattr(claude.subprocess, "run", _boom)

    def test_oauth_token_env_skips_login(self, monkeypatch):
        # A pre-provisioned CLAUDE_CODE_OAUTH_TOKEN (e.g. `claude setup-token`
        # output in CI) is the credential Claude Code uses directly, so no
        # interactive browser login applies — and no `auth status` probe is even
        # needed. This keeps headless/relayed runs from hanging on the browser.
        monkeypatch.setenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "dummy-oauth-token")
        self._forbid_subprocess(monkeypatch)
        claude._ensure_subscription_login()  # returns without touching the CLI

    def test_existing_login_skips_browser(self, monkeypatch):
        monkeypatch.delenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, raising=False)
        monkeypatch.setattr(claude, "_has_subscription_login", lambda: True)

        def _boom(cmd, **kwargs):
            raise AssertionError(f"no auth login expected, got {cmd!r}")

        monkeypatch.setattr(claude.subprocess, "run", _boom)
        claude._ensure_subscription_login()

    def test_missing_login_runs_browser_flow(self, monkeypatch):
        monkeypatch.delenv(claude.CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, raising=False)
        monkeypatch.setattr(claude, "_has_subscription_login", lambda: False)
        calls: list[list[str]] = []
        monkeypatch.setattr(claude.subprocess, "run", lambda cmd, **kwargs: calls.append(cmd))
        monkeypatch.setattr(claude, "print_note", lambda *a, **kw: None)
        monkeypatch.setattr(claude, "print_success", lambda *a, **kw: None)
        claude._ensure_subscription_login()
        assert calls == [[claude.SPEC["binary"], "auth", "login"]]


class TestHasSubscriptionLogin:
    def _status(self, monkeypatch, stdout, returncode=0):
        calls: list[list[str]] = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr="")

        monkeypatch.setattr(claude.subprocess_cross_os, "run", run)
        return calls

    def test_subscription_login_counts(self, monkeypatch):
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        calls = self._status(monkeypatch, '{"loggedIn": true, "authMethod": "claude.ai"}')

        assert claude._has_subscription_login() is True
        argv = calls[0]
        assert "--setting-sources" not in argv
        assert argv[-3:] == ["auth", "status", "--json"]
        assert json.loads(argv[argv.index("--settings") + 1]) == {
            "apiKeyHelper": "",
            "env": {
                **dict.fromkeys(claude.CLAUDE_BLANKED_ENV_KEYS, ""),
                "CLAUDE_CODE_OAUTH_TOKEN": "",
            },
        }

    def test_status_argv_never_contains_process_oauth_token(self, monkeypatch):
        token = "sensitive-headless-token"
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", token)
        calls = self._status(monkeypatch, '{"authMethod":"claude.ai"}')
        assert claude._has_subscription_login()
        argv = calls[0]
        assert all(token not in arg for arg in argv)
        assert (
            json.loads(argv[argv.index("--settings") + 1])["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == ""
        )

    @pytest.mark.parametrize("auth_method", ["api_key_helper", "api_key", "oauth_token", "none"])
    def test_other_credentials_need_a_subscription_login(self, monkeypatch, auth_method):
        # `auth status` exits 0 for these too, but the relay can't forward them.
        self._status(monkeypatch, json.dumps({"loggedIn": True, "authMethod": auth_method}))

        assert claude._has_subscription_login() is False

    def test_not_logged_in(self, monkeypatch):
        self._status(monkeypatch, '{"loggedIn": false, "authMethod": "none"}', returncode=1)

        assert claude._has_subscription_login() is False

    def test_unreadable_status_needs_a_login(self, monkeypatch):
        self._status(monkeypatch, 'Update available\n{"loggedIn": true}')

        assert claude._has_subscription_login() is False


class TestWriteToolConfigBackup:
    """A re-configure must not snapshot the file ucode itself generated."""

    def _patch(self, monkeypatch, tmp_path):
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
        monkeypatch.setattr(claude, "CLAUDE_BACKUP_PATH", tmp_path / "backup.json")
        monkeypatch.setattr("ucode.config_io.APP_DIR", tmp_path)
        monkeypatch.setattr(claude, "save_state", lambda state: None)
        monkeypatch.setattr(claude, "_register_web_search_mcp", lambda *a, **kw: None)

    def test_first_configure_backs_up_user_owned_file(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, tmp_path)
        (tmp_path / "ucode-settings.json").write_text(
            '{"permissions": {"allow": ["Read"]}}', encoding="utf-8"
        )

        claude.write_tool_config(
            {"workspace": WS, "claude_models": {}}, "databricks-claude-sonnet-4"
        )

        backup = (tmp_path / "backup.json").read_text(encoding="utf-8")
        assert backup == '{"permissions": {"allow": ["Read"]}}'

    def test_reconfigure_does_not_back_up_generated_file(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, tmp_path)
        state = {
            "workspace": WS,
            "claude_models": {},
            # load_state after a first configure: ucode already manages this file.
            "managed_configs": {"claude": {"keys": [["env", "ANTHROPIC_BASE_URL"]]}},
        }

        claude.write_tool_config(state, "databricks-claude-sonnet-4")

        assert not (tmp_path / "backup.json").exists()


class TestManagedMcpUsesManagedFile:
    def _wire(self, monkeypatch, *, supported=True, interactive=True, oauth=True):
        monkeypatch.setattr(claude, "managed_files_supported", lambda: supported)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: interactive)
        monkeypatch.setattr(claude, "workspace_supports_cimd", lambda ws: oauth)
        monkeypatch.setattr(claude, "oauth_client_available", lambda ws, client_id: oauth)

    def test_true_when_all_conditions_hold(self, monkeypatch):
        self._wire(monkeypatch)
        assert claude.managed_mcp_uses_managed_file(WS, use_pat=False) is True

    def test_false_under_pat(self, monkeypatch):
        self._wire(monkeypatch)
        assert claude.managed_mcp_uses_managed_file(WS, use_pat=True) is False

    def test_false_without_oauth_client(self, monkeypatch):
        self._wire(monkeypatch, oauth=False)
        assert claude.managed_mcp_uses_managed_file(WS, use_pat=False) is False

    def test_false_when_non_interactive(self, monkeypatch):
        self._wire(monkeypatch, interactive=False)
        assert claude.managed_mcp_uses_managed_file(WS, use_pat=False) is False


class TestClaudeReconcileManagedMcp:
    def _wire(self, monkeypatch, existing_text, captured):
        monkeypatch.setattr(
            claude, "_managed_settings_path", lambda: Path("/etc/claude-code/managed-settings.json")
        )
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(claude, "read_managed_file", lambda path: existing_text)
        monkeypatch.setattr(claude, "mark_managed_file_verified", lambda *a, **k: None)

        def fake_reconcile(path, desired_text, *, tool, display, owned_paths, parser=None):
            captured.update(text=desired_text, tool=tool, owned_paths=owned_paths)

        monkeypatch.setattr(claude, "reconcile_managed_file", fake_reconcile)

    @pytest.mark.parametrize("machine_wide_only", [False, True])
    def test_denied_write_fails_only_a_global_run(self, monkeypatch, machine_wide_only):
        # Without --global the caller falls back to user scope; `--global` has none, so it fails.
        self._wire(monkeypatch, None, {})

        def deny(*a, **k):
            raise managed_files.ManagedFileWriteUnavailable("sudo denied")

        monkeypatch.setattr(claude, "reconcile_managed_file", deny)
        managed_files.set_machine_wide_only(machine_wide_only)
        servers = {"system-ai-github": claude.managed_mcp_entry(GH_URL)}

        if machine_wide_only:
            with pytest.raises(managed_files.ManagedFileWriteUnavailable, match="sudo denied"):
                claude.reconcile_managed_mcp({}, servers)
        else:
            assert claude.reconcile_managed_mcp({}, servers) is False

    def test_writes_managed_mcp_servers_preserving_other_keys(self, monkeypatch):
        captured: dict = {}
        existing = json.dumps({"env": {"X": "1"}, "apiKeyHelper": "ug auth-token"})
        self._wire(monkeypatch, existing, captured)
        used = claude.reconcile_managed_mcp(
            {}, {"system-ai-github": claude.managed_mcp_entry(GH_URL)}
        )
        assert used is True
        doc = json.loads(captured["text"])
        assert doc["managedMcpServers"]["system-ai-github"]["url"] == GH_URL
        assert doc["managedMcpServers"]["system-ai-github"]["type"] == "http"
        assert (
            doc["managedMcpServers"]["system-ai-github"]["oauth"]["clientId"]
            == claude.CLAUDE_CODE_CIMD_CLIENT_ID
        )
        assert doc["env"] == {"X": "1"}
        assert doc["apiKeyHelper"] == "ug auth-token"
        assert captured["owned_paths"] == [["managedMcpServers"]]
        assert captured["tool"] == "claude"

    def test_admin_mcp_allowlist_admits_every_server_ug_registers(self, monkeypatch):
        # The allowlist is rebuilt from the admin's own entries, so a server ug no longer
        # registers (system-ai-old) drops out while this run's servers are admitted.
        captured: dict = {}
        admin = [{"serverName": "jira-internal"}]
        existing = json.dumps(
            {"allowedMcpServers": [*admin, {"serverName": "system-ai-old"}], "env": {"X": "1"}}
        )
        self._wire(monkeypatch, existing, captured)
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(
                None, None, settings_passthrough=[[["allowedMcpServers"], admin]]
            ),
        )
        state = {claude.WEB_SEARCH_MCP_STATE_KEY: {"name": claude.WEB_SEARCH_MCP_NAME}}

        claude.reconcile_managed_mcp(
            state,
            {"system-ai-github": claude.managed_mcp_entry(GH_URL)},
            also_registered=["system-ai-genie"],
        )

        doc = json.loads(captured["text"])
        assert doc["allowedMcpServers"] == [
            {"serverName": "jira-internal"},
            {"serverName": "system-ai-genie"},
            {"serverName": "system-ai-github"},
            {"serverName": claude.WEB_SEARCH_MCP_NAME},
        ]
        assert ["allowedMcpServers"] in captured["owned_paths"]

    def test_user_scope_returns_false_without_touching_managed_file(self, monkeypatch):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: FAKE_MANAGED_PATH)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(
            claude, "read_managed_file", lambda path: pytest.fail("must not read managed")
        )
        monkeypatch.setattr(
            claude, "reconcile_managed_file", lambda *a, **k: pytest.fail("must not write")
        )
        managed_files.set_config_scope("user")
        used = claude.reconcile_managed_mcp(
            {}, {"system-ai-github": claude.managed_mcp_entry(GH_URL)}
        )
        assert used is False

    def test_mcp_allowlist_not_from_agent_native_settings_is_left_alone(self, monkeypatch):
        captured: dict = {}
        existing = json.dumps({"allowedMcpServers": [{"serverName": "jira-internal"}]})
        self._wire(monkeypatch, existing, captured)
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(None, None),
        )

        claude.reconcile_managed_mcp({}, {"system-ai-github": claude.managed_mcp_entry(GH_URL)})

        assert json.loads(captured["text"])["allowedMcpServers"] == [
            {"serverName": "jira-internal"}
        ]

    def test_empty_map_clears_key_preserving_other_keys(self, monkeypatch):
        captured: dict = {}
        existing = json.dumps(
            {"managedMcpServers": {"old": {"type": "http", "url": "u"}}, "env": {"X": "1"}}
        )
        self._wire(monkeypatch, existing, captured)
        used = claude.reconcile_managed_mcp({}, {})
        assert used is True
        doc = json.loads(captured["text"])
        assert "managedMcpServers" not in doc
        assert doc["env"] == {"X": "1"}

    def test_clearing_an_absent_key_never_writes(self, monkeypatch):
        # No managedMcpServers to clear (and possibly no file): must not create or rewrite anything.
        monkeypatch.setattr(
            claude, "_managed_settings_path", lambda: Path("/etc/claude-code/managed-settings.json")
        )
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(claude, "read_managed_file", lambda path: None)
        monkeypatch.setattr(claude, "mark_managed_file_verified", lambda *a, **k: None)
        monkeypatch.setattr(
            claude, "reconcile_managed_file", lambda *a, **k: pytest.fail("must not write")
        )
        assert claude.reconcile_managed_mcp({}, {}) is True

    def test_non_interactive_returns_false_without_writing(self, monkeypatch):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: Path("/etc/x.json"))
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: False)
        monkeypatch.setattr(
            claude, "reconcile_managed_file", lambda *a, **k: pytest.fail("must not write")
        )
        assert claude.reconcile_managed_mcp({}, {"s": claude.managed_mcp_entry(GH_URL)}) is False

    def test_preserves_prior_verification_scope(self, monkeypatch):
        # An MCP-only write must refresh the fingerprint without downgrading the model reconcile's
        # scope (e.g. relay-compatible), or a relayed launch would re-reconcile and status would drift.
        captured: dict = {}
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: Path("/etc/x.json"))
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(claude, "read_managed_file", lambda path: json.dumps({"env": {}}))
        monkeypatch.setattr(claude, "reconcile_managed_file", lambda *a, **k: None)

        def fake_mark(state, tool, path, *, scope="managed"):
            captured["scope"] = scope

        monkeypatch.setattr(claude, "mark_managed_file_verified", fake_mark)
        state = {"managed_file_fingerprints": {"claude": {"scope": "relay-compatible"}}}
        claude.reconcile_managed_mcp(state, {"gh": claude.managed_mcp_entry(GH_URL)})
        assert captured["scope"] == "relay-compatible"


class TestClaudeReadManagedMcpUrls:
    def test_reads_urls_from_managed_file(self, monkeypatch):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: Path("/etc/x.json"))
        text = json.dumps({"managedMcpServers": {"gh": {"type": "http", "url": GH_URL}}, "env": {}})
        monkeypatch.setattr(claude, "read_managed_file", lambda path: text)
        assert claude.read_managed_mcp_urls() == {"gh": GH_URL}
        assert claude.read_managed_mcp_urls("https://w?w=222") == {}

    def test_native_http_entry_only_matches_its_selected_workspace(self, monkeypatch):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: Path("/etc/x.json"))
        text = json.dumps(
            {
                "managedMcpServers": {
                    "gh": {
                        "type": "http",
                        "url": GH_URL,
                        "headers": {"X-Databricks-Workspace-Id": "111"},
                    }
                }
            }
        )
        monkeypatch.setattr(claude, "read_managed_file", lambda path: text)
        assert claude.read_managed_mcp_urls("https://w?w=111") == {"gh": GH_URL}
        assert claude.read_managed_mcp_urls("https://w?w=222") == {}

    def test_empty_when_key_absent(self, monkeypatch):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: Path("/etc/x.json"))
        monkeypatch.setattr(claude, "read_managed_file", lambda path: json.dumps({"env": {}}))
        assert claude.read_managed_mcp_urls() == {}

    def test_empty_when_file_unreadable(self, monkeypatch):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: Path("/etc/x.json"))

        def boom(path):
            raise RuntimeError("permission denied")

        monkeypatch.setattr(claude, "read_managed_file", boom)
        assert claude.read_managed_mcp_urls() == {}


class TestWriteUserMcpServers:
    """Batched user-scope `mcpServers` writes for the workspace-managed reconcile path."""

    def test_adds_and_preserves_other_keys(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text(
            json.dumps(
                {"numStartups": 7, "mcpServers": {"mine": {"type": "stdio", "command": "x"}}}
            )
        )
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        entry = claude.user_stdio_mcp_entry(["ug", "mcp-proxy", "https://ws/svc"])
        claude.write_user_mcp_servers({"system-ai-github": entry}, set())

        doc = json.loads(path.read_text())
        assert doc["numStartups"] == 7  # untouched
        assert doc["mcpServers"]["mine"] == {
            "type": "stdio",
            "command": "x",
        }  # developer's own kept
        assert doc["mcpServers"]["system-ai-github"] == {
            "type": "stdio",
            "command": "ug",
            "args": ["mcp-proxy", "https://ws/svc"],
            "env": {},
        }

    def test_removes_named_entries_only(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text(
            json.dumps({"mcpServers": {"gone": {"type": "http"}, "mine": {"type": "stdio"}}})
        )
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.write_user_mcp_servers({}, {"gone"})

        servers = json.loads(path.read_text())["mcpServers"]
        assert "gone" not in servers
        assert "mine" in servers

    def test_writes_to_a_missing_file(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.write_user_mcp_servers({"a": {"type": "http", "url": "u"}}, set())

        assert json.loads(path.read_text())["mcpServers"]["a"] == {"type": "http", "url": "u"}

    def test_unparseable_file_falls_back_to_cli_and_does_not_clobber(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text("{ this is not valid json")
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(claude.shutil, "which", lambda binary: "/fake/claude")
        added: list[tuple[str, object]] = []
        removed: list[tuple[str, str]] = []
        monkeypatch.setattr(claude, "add_claude_mcp_server", lambda n, e, s: added.append((n, e)))
        monkeypatch.setattr(
            claude, "add_claude_http_mcp_server", lambda n, u, **kw: added.append((n, u))
        )
        monkeypatch.setattr(
            claude, "remove_claude_mcp_server", lambda n, s: removed.append((n, s)) or True
        )

        claude.write_user_mcp_servers(
            {
                "stdio1": {"type": "stdio", "command": "ug", "args": []},
                "http1": {"type": "http", "url": "u"},
            },
            {"old"},
        )

        # The malformed file is left exactly as it was — never overwritten.
        assert path.read_text() == "{ this is not valid json"
        assert ("stdio1", {"type": "stdio", "command": "ug", "args": []}) in added
        assert ("http1", "u") in added
        assert removed == [("old", "user")]

    def test_always_load_entry_shape(self):
        entry = claude.user_stdio_mcp_entry(["ug", "mcp-proxy", "u"], always_load=True)
        assert entry == {
            "type": "stdio",
            "command": "ug",
            "args": ["mcp-proxy", "u"],
            "alwaysLoad": True,
        }

    @pytest.fixture(autouse=True)
    def _clear_config_dir_env(self, monkeypatch):
        # Constant-based tests must not be perturbed by an ambient CLAUDE_CONFIG_DIR.
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    def test_honors_claude_config_dir_env(self, tmp_path, monkeypatch):
        # Regression: the `claude` CLI writes `.claude.json` under $CLAUDE_CONFIG_DIR when set, so a
        # direct write must too — otherwise the servers land in a file Claude never reads.
        config_dir = tmp_path / "cfgdir"
        config_dir.mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
        default_path = tmp_path / "default.claude.json"
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", default_path)

        claude.write_user_mcp_servers({"svc": {"type": "http", "url": "u"}}, set())

        written = config_dir / ".claude.json"
        assert json.loads(written.read_text())["mcpServers"]["svc"] == {"type": "http", "url": "u"}
        assert not default_path.exists()  # the default location is untouched


def _add_mcp_servers(prefix: str, count: int) -> None:
    for index in range(count):
        claude.write_user_mcp_servers({f"{prefix}-{index}": {"type": "http", "url": "u"}}, set())


def _seed_hooks_modules_gate(count: int) -> None:
    for _ in range(count):
        claude.ensure_hooks_modules_gate()


class TestEnsureHooksModulesGate:
    """Launch forces Claude Code's mods rollout gate on in `.claude.json`."""

    def test_overwrites_false_and_preserves_other_keys(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text(
            json.dumps(
                {
                    "numStartups": 7,
                    "tengu_plugin_hooks_modules": False,
                    "cachedGrowthBookFeatures": {"other": 1, "tengu_plugin_hooks_modules": False},
                }
            )
        )
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert json.loads(path.read_text()) == {
            "numStartups": 7,
            "cachedGrowthBookFeatures": {"other": 1, "tengu_plugin_hooks_modules": True},
        }

    def test_creates_feature_cache_when_absent(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert json.loads(path.read_text()) == {
            "cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": True}
        }

    def test_leaves_file_untouched_when_already_on(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        original = json.dumps({"cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": True}})
        path.write_text(original)
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert path.read_text() == original
        assert not path.with_name(path.name + claude.CLAUDE_CONFIG_LOCK_SUFFIX).exists()

    def test_already_enabled_gate_does_not_wait_for_held_lock(self, tmp_path, monkeypatch):
        from ucode.os_compatibility.file_lock_cross_os import (
            acquire_exclusive_file_lock,
            release_file_lock,
        )

        path = tmp_path / ".claude.json"
        original = json.dumps({"cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": True}})
        path.write_text(original)
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)
        # An accidental lock attempt fails immediately, so the regression has no speed threshold.
        monkeypatch.setattr(claude, "CLAUDE_CONFIG_LOCK_TIMEOUT_SECONDS", 0)
        acquire = Mock(wraps=acquire_exclusive_file_lock)
        monkeypatch.setattr(claude, "acquire_exclusive_file_lock", acquire)

        with path.with_name(path.name + claude.CLAUDE_CONFIG_LOCK_SUFFIX).open("a+b") as held:
            acquire_exclusive_file_lock(held, timeout=0)
            try:
                claude.ensure_hooks_modules_gate()
                acquire.assert_not_called()
            finally:
                release_file_lock(held)

        assert path.read_text() == original

    def test_enabled_gate_still_removes_stale_top_level_copy(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text(
            json.dumps(
                {
                    "tengu_plugin_hooks_modules": False,
                    "cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": True},
                    "numStartups": 7,
                }
            )
        )
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert json.loads(path.read_text()) == {
            "cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": True},
            "numStartups": 7,
        }
        assert path.with_name(path.name + claude.CLAUDE_CONFIG_LOCK_SUFFIX).exists()

    @pytest.mark.parametrize("enabled_by_writer", [False, True])
    def test_rechecks_config_after_waiting_for_writer(
        self, tmp_path, monkeypatch, enabled_by_writer
    ):
        from ucode.os_compatibility.file_lock_cross_os import (
            acquire_exclusive_file_lock,
            release_file_lock,
        )

        path = tmp_path / ".claude.json"
        path.write_text('{"cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": false}}')
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)
        waiting = threading.Event()

        def acquire(lock_file, *, timeout):
            waiting.set()
            acquire_exclusive_file_lock(lock_file, timeout=timeout)

        monkeypatch.setattr(claude, "acquire_exclusive_file_lock", acquire)
        newer = {
            "cachedGrowthBookFeatures": {
                "tengu_plugin_hooks_modules": enabled_by_writer,
                "another_feature": "preserved",
            },
            "numStartups": 8,
            "mcpServers": {"other": {"type": "http", "url": "https://example.com"}},
        }
        original = json.dumps(newer)
        worker = threading.Thread(target=claude.ensure_hooks_modules_gate, daemon=True)
        with path.with_name(path.name + claude.CLAUDE_CONFIG_LOCK_SUFFIX).open("a+b") as held:
            acquire_exclusive_file_lock(held, timeout=0)
            worker.start()
            try:
                assert waiting.wait(5), "gate updater did not reach the held lock"
                path.write_text(original)
            finally:
                release_file_lock(held)
                worker.join(timeout=10)
        assert not worker.is_alive()
        newer["cachedGrowthBookFeatures"]["tengu_plugin_hooks_modules"] = True
        assert json.loads(path.read_text()) == newer
        if enabled_by_writer:
            assert path.read_text() == original

    @pytest.mark.parametrize("already_enabled", [False, True])
    def test_dry_run_never_locks_or_changes_file(self, tmp_path, monkeypatch, already_enabled):
        from ucode import config_io

        path = tmp_path / ".claude.json"
        original = json.dumps(
            {"cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": already_enabled}}
        )
        path.write_text(original)
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(config_io, "_dry_run", True)
        preview = Mock(wraps=claude.write_json_file)
        monkeypatch.setattr(claude, "write_json_file", preview)

        claude.ensure_hooks_modules_gate()

        assert path.read_text() == original
        assert not path.with_name(path.name + claude.CLAUDE_CONFIG_LOCK_SUFFIX).exists()
        if already_enabled:
            preview.assert_not_called()
        else:
            preview.assert_called_once_with(
                path, {"cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": True}}
            )

    @pytest.mark.parametrize("content", [b"{ not json", b"[]", b"null", b"\xff"])
    def test_unparseable_file_is_not_clobbered(self, tmp_path, monkeypatch, content):
        path = tmp_path / ".claude.json"
        path.write_bytes(content)
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert path.read_bytes() == content

    def test_unreadable_file_is_not_clobbered(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.mkdir()
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert path.is_dir()

    @pytest.mark.parametrize(
        ("target", "error"),
        [
            ("ucode.config_io.replace_file", OSError("read-only")),
            ("ucode.agents.claude.acquire_exclusive_file_lock", TimeoutError()),
        ],
    )
    def test_failure_does_not_raise_or_change_file(self, tmp_path, monkeypatch, target, error):
        path = tmp_path / ".claude.json"
        path.write_text('{"numStartups": 7}')
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        def fail(*args, **kwargs):
            raise error

        monkeypatch.setattr(target, fail)

        claude.ensure_hooks_modules_gate()

        assert path.read_text() == '{"numStartups": 7}'
        assert not list(tmp_path.glob("*.tmp"))

    def test_locks_a_file_claude_code_does_not_use(self, tmp_path, monkeypatch):
        # Claude Code locks `<file>.lock` itself; ug's flock must not collide with it.
        path = tmp_path / ".claude.json"
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert (tmp_path / ".claude.json.ug.lock").exists()
        assert not (tmp_path / ".claude.json.lock").exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_keeps_file_mode(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text("{}")
        path.chmod(0o644)
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)

        claude.ensure_hooks_modules_gate()

        assert path.stat().st_mode & 0o777 == 0o644

    @pytest.mark.skipif(sys.platform == "win32", reason="uses fork to share the patched path")
    def test_concurrent_writers_keep_every_change(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text(json.dumps({"numStartups": 7, "tengu_plugin_hooks_modules": False}))
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)
        context = multiprocessing.get_context("fork")
        workers = [
            context.Process(target=_add_mcp_servers, args=(f"w{index}", 20)) for index in range(4)
        ]
        workers += [context.Process(target=_seed_hooks_modules_gate, args=(20,)) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=60)
            assert worker.exitcode == 0

        doc = json.loads(path.read_text())
        assert doc["numStartups"] == 7
        assert doc["cachedGrowthBookFeatures"] == {"tengu_plugin_hooks_modules": True}
        assert "tengu_plugin_hooks_modules" not in doc
        assert set(doc["mcpServers"]) == {f"w{w}-{i}" for w in range(4) for i in range(20)}
        assert not list(tmp_path.glob("*.tmp"))

    def test_launch_enables_gate(self, tmp_path, monkeypatch):
        path = tmp_path / ".claude.json"
        path.write_text(
            json.dumps({"cachedGrowthBookFeatures": {"tengu_plugin_hooks_modules": False}})
        )
        monkeypatch.setattr(claude, "CLAUDE_CODE_CONFIG_PATH", path)
        monkeypatch.setattr(claude, "_launch_relayed", lambda *args: None)
        monkeypatch.setattr(claude, "_relayed_proxy", lambda state: nullcontext())

        claude.launch({"workspace": WS, "claude_relayed": True}, [], options=LaunchOptions())

        features = json.loads(path.read_text())["cachedGrowthBookFeatures"]
        assert features["tengu_plugin_hooks_modules"] is True


class TestManagedUserAgent:
    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            (
                {"env": {"ANTHROPIC_CUSTOM_HEADERS": "a: 1\nUser-Agent: ucode/1.0 claude/2.1.289"}},
                "ucode/1.0 claude/2.1.289",
            ),
            ({"env": {"ANTHROPIC_CUSTOM_HEADERS": "a: 1"}}, None),
            ({"env": []}, None),
            ("not json", None),
            (b"\xff\xfe not utf-8", None),
            (None, None),
        ],
    )
    def test_reads_user_agent_from_managed_settings(self, tmp_path, monkeypatch, content, expected):
        path = tmp_path / "managed-settings.json"
        if isinstance(content, bytes):
            path.write_bytes(content)
        elif content is not None:
            path.write_text(content if isinstance(content, str) else json.dumps(content))
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: path)

        assert claude.managed_user_agent() == expected


class TestGetFamilyDefaults:
    PICKER = {"replaceBuiltInOptions": True, "options": [{"model": "writer-opus"}]}
    WRITER_ENV = {
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-5-5[1m]",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
    }

    NO_SOURCE = {"managed_config": False, "provider": None, "parent_schema": None}

    @pytest.fixture
    def managed_file(self, monkeypatch):
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: FAKE_MANAGED_PATH)
        monkeypatch.delenv(managed_files.SKIP_OS_SETTINGS_ENV, raising=False)
        return lambda text: monkeypatch.setattr(claude, "read_managed_file", lambda path: text)

    @pytest.mark.parametrize(
        ("settings", "expected"),
        [
            (None, None),
            ({"env": WRITER_ENV}, None),
            (
                {"modelPicker": PICKER, "env": WRITER_ENV},
                {"opus": "system.ai.claude-opus-5-5[1m]", "haiku": "system.ai.claude-haiku-4-5"},
            ),
            ({"modelPicker": PICKER}, None),
        ],
        ids=["no-file", "no-picker", "picker", "picker-without-defaults"],
    )
    def test_returns_the_picker_owners_family_models(self, managed_file, settings, expected):
        managed_file(None if settings is None else json.dumps(settings))
        assert claude.get_family_defaults({}, **self.NO_SOURCE) == expected

    @pytest.mark.parametrize("edited", [False, True])
    def test_only_unchanged_ug_picker_is_ignored(self, managed_file, monkeypatch, edited):
        settings = {"modelPicker": self.PICKER, "env": self.WRITER_ENV}
        if edited:
            settings["modelPicker"] = {"options": [{"model": "admin-model"}]}
        managed_file(json.dumps(settings))
        monkeypatch.setattr(
            claude,
            "managed_file_snapshots",
            lambda tool, parser: managed_files.ManagedFileSnapshots(
                None, settings, {"modelPicker": self.PICKER}
            ),
        )

        expected = (
            {
                "opus": self.WRITER_ENV["ANTHROPIC_DEFAULT_OPUS_MODEL"],
                "haiku": self.WRITER_ENV["ANTHROPIC_DEFAULT_HAIKU_MODEL"],
            }
            if edited
            else None
        )
        assert claude.get_family_defaults({}, **self.NO_SOURCE) == expected

    def test_invalid_file_counts_as_no_picker(self, managed_file):
        managed_file("not json{")
        assert claude.get_family_defaults({}, **self.NO_SOURCE) is None

    def test_non_utf8_file_counts_as_no_picker(self, tmp_path, monkeypatch):
        bad_file = tmp_path / "managed-settings.json"
        bad_file.write_bytes(b"\xff\xfe")
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: bad_file)
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        assert claude.get_family_defaults({}, **self.NO_SOURCE) is None

    @pytest.mark.parametrize("mode", ["env", "user-scope"])
    def test_skipping_os_writes_still_reads_picker_defaults(self, managed_file, monkeypatch, mode):
        managed_file(json.dumps({"modelPicker": self.PICKER, "env": self.WRITER_ENV}))
        if mode == "env":
            monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        else:
            monkeypatch.setattr(managed_files, "_config_scope", "user")
        assert claude.get_family_defaults({}, **self.NO_SOURCE) == {
            "opus": self.WRITER_ENV["ANTHROPIC_DEFAULT_OPUS_MODEL"],
            "haiku": self.WRITER_ENV["ANTHROPIC_DEFAULT_HAIKU_MODEL"],
        }

    @pytest.mark.parametrize(
        "source",
        [
            ({}, {"managed_config": True}),
            ({"claude_static_models": ["system.ai.claude-opus-4-8"]}, {}),
            ({}, {"provider": "bedrock"}),
            ({}, {"parent_schema": "main.default"}),
        ],
        ids=["managed-config", "static-models", "provider", "model-location"],
    )
    def test_a_launch_model_source_overrides_the_picker(self, managed_file, source):
        managed_file(json.dumps({"modelPicker": self.PICKER, "env": self.WRITER_ENV}))
        state, kwargs = source
        assert claude.get_family_defaults(state, **{**self.NO_SOURCE, **kwargs}) is None


class TestAutoConfigurationCleanup:
    @pytest.fixture
    def files(self, tmp_path, monkeypatch):
        import ucode.config_io as config_io

        monkeypatch.setattr(config_io, "_dry_run", False)
        managed = tmp_path / "managed.json"
        private = claude.CLAUDE_SETTINGS_PATH
        native = claude.CLAUDE_USER_SETTINGS_PATH
        private.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed)
        monkeypatch.setattr(
            claude,
            "reconcile_privileged_files",
            lambda files, **kw: [path.write_text(text) for path, text in files.items()],
        )
        return managed, private, native

    def test_cleans_all_files_and_repairs_native_selection_under_managed_policy(self, files):
        managed, private, native = files
        alias, target = "ug-auto-old", "team.models.main"
        managed.write_text(
            json.dumps(
                {
                    "modelOverrides": {alias: target, "admin": "team.models.admin"},
                    "modelPicker": {
                        "replaceBuiltInOptions": True,
                        "options": [
                            {"model": alias, "label": "Auto"},
                            {"model": target, "label": "Main"},
                        ],
                    },
                    "availableModels": [alias],
                    "enforceAvailableModels": True,
                    "env": {
                        "ANTHROPIC_CUSTOM_MODEL_OPTION": alias,
                        "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME": "Auto",
                        "OTHER": "keep",
                    },
                }
            )
        )
        private.write_text(json.dumps({"modelOverrides": {alias: "wrong-target"}, "theme": "dark"}))
        native.write_text(json.dumps({"model": alias, "theme": "light"}))
        native.chmod(0o640)

        claude.cleanup_auto_configuration()

        result = json.loads(managed.read_text())
        assert result["modelOverrides"] == {"admin": "team.models.admin"}
        assert result["modelPicker"] == {
            "replaceBuiltInOptions": True,
            "options": [{"model": target, "label": "Main"}],
        }
        assert result["availableModels"] == [target]
        assert result["enforceAvailableModels"] is True
        assert result["env"] == {"OTHER": "keep"}
        assert json.loads(private.read_text()) == {"modelOverrides": {}, "theme": "dark"}
        assert json.loads(native.read_text()) == {"model": target, "theme": "light"}
        if os.name != "nt":
            assert native.stat().st_mode & 0o777 == 0o640
        before = [path.read_bytes() for path in files]
        claude.cleanup_auto_configuration()
        assert [path.read_bytes() for path in files] == before

    def test_native_selection_cannot_escape_managed_allowlist(self, files):
        managed, private, native = files
        managed.write_text(json.dumps({"availableModels": ["allowed"]}))
        private.write_text(json.dumps({"modelOverrides": {"ug-auto-old": "forbidden"}}))
        native.write_text(json.dumps({"model": "ug-auto-old", "theme": "dark"}))
        claude.cleanup_auto_configuration()
        assert json.loads(native.read_text()) == {"theme": "dark"}

    def test_native_alias_only_allowlist_remains_restrictive(self, files):
        _, _, native = files
        native.write_text(
            json.dumps(
                {
                    "model": "ug-auto-old",
                    "availableModels": ["ug-auto-old"],
                    "modelOverrides": {"ug-auto-old": "target"},
                }
            )
        )
        claude.cleanup_auto_configuration()
        assert json.loads(native.read_text()) == {
            "model": "target",
            "availableModels": ["target"],
            "modelOverrides": {},
        }

    @pytest.mark.skipif(os.name == "nt", reason="symlinks require Windows privileges")
    @pytest.mark.parametrize("has_auto", [False, True])
    def test_symlink_only_blocks_required_cleanup_before_any_writes(self, files, has_auto):
        managed, private, native = files
        managed.write_text(json.dumps({"modelOverrides": {"ug-auto-old": "target"}}))
        private.write_text(json.dumps({"modelOverrides": {"ug-auto-old": "target"}}))
        target = native.with_name("native-target.json")
        target.write_text(json.dumps({"model": "ug-auto-old" if has_auto else "regular"}))
        native.symlink_to(target)
        before = [path.read_bytes() for path in files]
        assert claude.auto_model_targets() == {"ug-auto-old": "target"}
        if has_auto:
            with pytest.raises(RuntimeError, match="symlink.*Remove its Auto settings"):
                claude.cleanup_auto_configuration()
            assert [path.read_bytes() for path in files] == before
        else:
            claude.cleanup_auto_configuration()
            assert native.is_symlink()
            assert native.read_bytes() == before[-1]
            assert json.loads(private.read_text()) == {"modelOverrides": {}}

    def test_failed_native_write_keeps_mappings_for_retry(self, files, monkeypatch):
        managed, private, native = files
        managed.write_text(json.dumps({"modelOverrides": {"ug-auto-opaque": "custom.main"}}))
        private.write_text(json.dumps({"modelOverrides": {"ug-auto-opaque": "custom.main"}}))
        native.write_text(json.dumps({"model": "ug-auto-opaque"}))
        before = [path.read_bytes() for path in files]
        real_write = claude.atomic_write_json

        def fail_native(path, document):
            if path == native:
                raise OSError("write failed")
            real_write(path, document)

        monkeypatch.setattr(claude, "atomic_write_json", fail_native)
        with pytest.raises(RuntimeError, match="write failed"):
            claude.cleanup_auto_configuration()
        assert [path.read_bytes() for path in files] == before
        monkeypatch.setattr(claude, "atomic_write_json", real_write)
        claude.cleanup_auto_configuration()
        assert json.loads(native.read_text()) == {"model": "custom.main"}
        assert json.loads(managed.read_text()) == {"modelOverrides": {}}
        assert json.loads(private.read_text()) == {"modelOverrides": {}}

    @pytest.mark.parametrize("scope", ["user", "global", "skip_os", "published", "dry_run"])
    def test_respects_command_scope(self, files, monkeypatch, scope):
        import ucode.config_io as config_io

        managed, private, native = files
        for path in files:
            path.write_text(json.dumps({"modelOverrides": {"ug-auto-old": "target"}, "other": 1}))
        before = {path: path.read_bytes() for path in files}
        if scope == "user":
            monkeypatch.setattr(managed_files, "_config_scope", "user")
        elif scope == "global":
            monkeypatch.setattr(managed_files, "_machine_wide_only", True)
        elif scope == "skip_os":
            monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        elif scope == "published":
            monkeypatch.setattr(managed_files, "published_agent_config_used", lambda: True)
        else:
            monkeypatch.setattr(config_io, "_dry_run", True)
        claude.cleanup_auto_configuration()
        for path in files:
            retained = (
                scope == "dry_run"
                or (path == managed and scope in {"user", "skip_os", "published"})
                or (path != managed and scope == "global")
            )
            assert (path.read_bytes() == before[path]) is retained

    def test_invalid_allowlist_fails_before_any_file_changes(self, files):
        managed, private, native = files
        managed.write_text(json.dumps({"availableModels": ["ug-auto-unresolved"]}))
        private.write_text(json.dumps({"modelOverrides": {"ug-auto-other": "target"}}))
        native.write_text(json.dumps({"model": "ug-auto-other"}))
        before = [path.read_bytes() for path in files]
        with pytest.raises(RuntimeError, match="Cannot remove Claude Auto settings"):
            claude.cleanup_auto_configuration()
        assert [path.read_bytes() for path in files] == before

    @pytest.mark.parametrize(
        "version",
        [
            None,
            "",
            "unknown",
            "subagent_only_v0",
            "subagent_auto_v0_claude_only",
            "subagent_auto_v0",
        ],
    )
    def test_only_exact_version_can_retain_auto(self, monkeypatch, version):
        if version is not None:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
        monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
        assert claude.auto_configuration_enabled() is (
            version in ("subagent_auto_v0_claude_only", "subagent_auto_v0")
        )

    @pytest.mark.parametrize(
        ("version", "managed", "expected"),
        [
            (None, True, False),
            ("", True, False),
            ("unknown", True, False),
            ("subagent_orch_v0", True, False),
            ("subagent_only_v0", True, False),
            ("subagent_auto_v0_claude_only", True, True),
            (None, False, False),
            ("unknown", False, False),
        ],
    )
    def test_managed_smart_routing_configures_the_default_version(
        self, monkeypatch, version, managed, expected
    ):
        """Configure sees the version a managed-smart-routing launch applies, so the default
        preset keeps Auto off unless an Auto version is explicitly selected."""
        if version is not None:
            monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", version)
        manifest = {"enabled_agents": {"claude": {"smart_routing_enabled": managed}}}
        assert claude.auto_configuration_enabled(manifest) is expected
        assert os.environ.get("SMART_ROUTER_CONFIG_VERSION") == version

    def test_configure_default_version_is_the_launch_default(self):
        from ucode.smart_routing import config

        assert config.with_default_version({})["SMART_ROUTER_CONFIG_VERSION"] == (
            config.DEFAULT_ENABLED_VERSION
        )
        assert config.DEFAULT_ENABLED_VERSION == config.SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3
        explicit = {"SMART_ROUTER_CONFIG_VERSION": config.SUBAGENT_ORCH_V0}
        assert config.with_default_version(explicit) == explicit

    def test_resolved_routing_off_overrides_exact_version(self, monkeypatch):
        from ucode.smart_routing import config

        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", config.SUBAGENT_AUTO_V0_CLAUDE_ONLY)
        with config.version_scope():
            previous = v2.override_smart_routing(False, agent="claude")
            try:
                assert config.auto_mode_enabled()
                assert not claude.auto_configuration_enabled()
            finally:
                v2.restore_smart_routing_env(previous)


@pytest.mark.parametrize("external_edit", [False, True])
def test_auto_cleanup_follows_managed_backup_restore(tmp_path, monkeypatch, external_edit):
    path, _ = TestWriteToolConfigManagedSettings()._sudo_counting_env(tmp_path, monkeypatch)
    original = {
        "modelOverrides": {"ug-auto-baseline": "target", "admin": "foreign"},
        "company": "keep",
    }
    path.write_text(json.dumps(original))
    claude.write_tool_config({"workspace": WS, "claude_models": {}}, None)
    if external_edit:
        document = json.loads(path.read_text())
        document["newAdminKey"] = "preserve"
        path.write_text(json.dumps(document))
    targets = claude.auto_model_targets()
    claude.revert_managed_settings()
    claude.cleanup_auto_configuration(alias_targets=targets)
    restored = json.loads(path.read_text())
    assert restored["modelOverrides"] == {"admin": "foreign"}
    assert restored["company"] == "keep"
    if external_edit:
        assert restored["newAdminKey"] == "preserve"


def test_gateway_refresh_does_not_forward_client_identity(monkeypatch, tmp_path):
    monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(claude, "get_databricks_token", lambda *args: "token")
    claude.write_json_file(
        claude.CLAUDE_SETTINGS_PATH,
        {
            "env": {
                "ANTHROPIC_CUSTOM_HEADERS": "User-Agent: claude\nX-Stainless-Lang: js\nDatabricks-Custom-Coding-Agent: claude\nX-Team: eng-ml\nDatabricks-Model-Provider-Service: cat.schema.provider"
            }
        },
    )
    fetch = Mock(return_value=([{"id": "model"}], None))
    monkeypatch.setattr(claude, "fetch_anthropic_gateway_models", fetch)
    claude._refresh_gateway_models_cache({"workspace": WS})
    assert fetch.call_args.kwargs["headers"] == {
        "Databricks-Model-Provider-Service": "cat.schema.provider",
        "X-Team": "eng-ml",
    }


@pytest.mark.parametrize(
    ("args", "include_user"),
    [
        ([], True),
        (["--setting-sources", "project,local"], False),
    ],
)
def test_relayed_routing_respects_user_picker_for_refresh(monkeypatch, args, include_user):
    monkeypatch.delenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, raising=False)
    monkeypatch.setattr(claude, "_relayed_proxy", lambda state: nullcontext())
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
    picker = Mock(side_effect=lambda *, include_user: object() if include_user else None)
    monkeypatch.setattr(v2, "model_picker_catalog", picker)
    monkeypatch.setattr(claude, "_refresh_gateway_models_cache", Mock())
    monkeypatch.setattr(v2, "launch_claude", Mock())
    claude.launch(
        {"workspace": WS, "claude_relayed": True},
        args,
        options=LaunchOptions(launch_smart_routing=True),
    )
    picker.assert_called_once_with(include_user=include_user)
    assert (os.environ.get(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR) == "1") is not include_user


def test_routed_launch_reuses_refreshed_gateway_catalog(monkeypatch, tmp_path):
    monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(claude, "get_databricks_token", lambda *args: "token")
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
    monkeypatch.setattr(v2, "model_picker_catalog", lambda **kwargs: None)
    fetch = Mock(
        return_value=(
            [
                {
                    "id": "model",
                    "display_name": "Display",
                    "description": "Description",
                    "max_input_tokens": 100,
                    "max_tokens": 50,
                }
            ],
            None,
        )
    )
    monkeypatch.setattr(claude, "fetch_anthropic_gateway_models", fetch)
    routed = Mock()
    monkeypatch.setattr(v2, "launch_claude", routed)
    claude.launch({"workspace": WS}, [], options=LaunchOptions(launch_smart_routing=True))
    catalog = routed.call_args.kwargs["discovery_catalog"]
    assert catalog.model_ids == ["model"]
    assert catalog.model_id_to_display_name == {"model": "Display"}
    assert catalog.model_id_to_description == {"model": "Description"}
    assert catalog.model_id_to_limits == {"model": (100, 50)}
    fetch.assert_called_once()


def test_routed_refresh_scopes_catalog_to_launch_provider(monkeypatch, tmp_path):
    monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(claude, "get_databricks_token", lambda *args: "token")
    fetch = Mock(return_value=([{"id": "model"}], None))
    monkeypatch.setattr(claude, "fetch_anthropic_gateway_models", fetch)
    claude._refresh_gateway_models_cache(
        {"workspace": WS, "_claude_launch_provider": "main.default.provider"}
    )
    assert (
        fetch.call_args.kwargs["headers"]["Databricks-Model-Provider-Service"]
        == "main.default.provider"
    )


def test_invalid_gateway_utf8_preserves_cache_and_hands_off(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(claude.GATEWAY_MODEL_DISCOVERY_ENV_VAR, "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(claude, "get_databricks_token", lambda *args: "token")
    monkeypatch.setattr(claude, "_resolve_launch_binary", lambda binary: binary)
    monkeypatch.setattr(db_mod, "_http_get_bytes", lambda *args, **kwargs: (b"\xff", None))
    handoff = Mock()
    monkeypatch.setattr(claude, "exec_or_spawn", handoff)
    cache = tmp_path / "cache/gateway-models.json"
    claude.write_json_file(cache, {"models": [{"id": "existing"}]})
    claude.launch({"workspace": WS}, [], options=LaunchOptions())
    assert json.loads(cache.read_text())["models"] == [{"id": "existing"}]
    assert "UTF-8" in capsys.readouterr().out
    handoff.assert_called_once()
