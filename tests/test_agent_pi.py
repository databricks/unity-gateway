"""Tests for agents/pi.py."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from tests.conftest import CUSTOM_OAUTH_PROFILE, custom_oauth_launch_state
from ucode.agents import pi
from ucode.agents.args import LaunchOptions
from ucode.agents.provider_models import ProviderModels
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER
from ucode.databricks import ModelServiceEntry, build_pi_base_urls, model_token_limits
from ucode.telemetry import client_platform

WS = "https://example.databricks.com"


def _base_urls() -> dict[str, str]:
    # Native API per family — see agents/pi.py docstring for path conventions.
    return {
        "claude": f"{WS}/ai-gateway/anthropic",
        "openai": f"{WS}/ai-gateway/codex/v1",
        "gemini": f"{WS}/ai-gateway/gemini/v1beta",
    }


def _empty() -> dict:
    """No-models input bundle for render_overlay."""
    return {
        "claude_models": {},
        "codex_models": [],
        "gemini_models": [],
    }


def _overlay(model: str, token: str = "tok", **kwargs):
    """Wrapper to call render_overlay with sensible defaults so tests stay terse."""
    bundle = {**_empty(), **kwargs}
    return pi.render_overlay(
        model,
        token,
        _base_urls(),
        bundle["claude_models"],
        bundle["codex_models"],
        bundle["gemini_models"],
    )


class TestOutdatedVersion:
    @pytest.fixture
    def launch(self, monkeypatch, capfd):
        def start(installed: str) -> tuple[int, str]:
            monkeypatch.setattr(pi, "agent_version", lambda _binary: installed)
            monkeypatch.setattr(pi, "_configure_launch", lambda *_args: "tok")
            command = [sys.executable, "-c", "print('pi started')"]
            real = pi.subprocess_cross_os.popen
            monkeypatch.setattr(
                pi.subprocess_cross_os, "popen", lambda _argv, env: real(command, env=env)
            )
            with pytest.raises(SystemExit) as stopped:
                pi.launch({"workspace": WS}, [], options=LaunchOptions())
            output = capfd.readouterr()
            assert output.out.split() == ["pi", "started"]
            return stopped.value.code, " ".join(output.err.split())

        return start

    def test_an_old_pi_starts_with_the_commands_to_upgrade_it(self, launch):
        # npm won't install the new package over the old one's `pi` command.
        code, warning = launch("0.73.1")

        assert code == 0
        assert warning.index("npm uninstall -g @mariozechner/pi-coding-agent") < warning.index(
            "npm install -g @earendil-works/pi-coding-agent"
        )

    @pytest.mark.parametrize("installed", ["0.74.0", "1.11.0", "unknown"])
    def test_a_current_or_unreadable_version_starts_quietly(self, launch, installed):
        assert launch(installed) == (0, "")


class TestPiSpec:
    def test_binary(self):
        assert pi.SPEC["binary"] == "pi"

    def test_package(self):
        assert pi.SPEC["package"] == "@earendil-works/pi-coding-agent"

    def test_display(self):
        assert pi.SPEC["display"] == "Pi"

    def test_config_path_under_pi_agent_dir(self):
        assert pi.SPEC["config_path"].name == "models.json"
        assert pi.SPEC["config_path"].parent.name == "agent"
        assert pi.PI_UCODE_HOME in pi.SPEC["config_path"].parents


class TestRenderOverlayProviders:
    def test_no_providers_when_no_models(self):
        overlay, _ = _overlay("foo")
        assert "providers" not in overlay

    def test_claude_provider_uses_anthropic_messages(self):
        overlay, _ = _overlay("claude-sonnet", claude_models={"sonnet": "claude-sonnet"})
        provider = overlay["providers"]["databricks-claude"]
        assert provider["api"] == "anthropic-messages"
        assert provider["baseUrl"] == f"{WS}/ai-gateway/anthropic"

    def test_openai_provider_uses_openai_responses(self):
        overlay, _ = _overlay("gpt-5", codex_models=["gpt-5"])
        provider = overlay["providers"]["databricks-openai"]
        assert provider["api"] == "openai-responses"
        assert provider["baseUrl"] == f"{WS}/ai-gateway/codex/v1"

    def test_gemini_provider_uses_google_generative_ai(self):
        overlay, _ = _overlay("gemini-2", gemini_models=["gemini-2"])
        provider = overlay["providers"]["databricks-gemini"]
        assert provider["api"] == "google-generative-ai"
        assert provider["baseUrl"] == f"{WS}/ai-gateway/gemini/v1beta"

    def test_all_three_providers_when_all_present(self):
        overlay, _ = _overlay(
            "claude-sonnet",
            claude_models={"sonnet": "claude-sonnet"},
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
        )
        assert set(overlay["providers"].keys()) == {
            "databricks-claude",
            "databricks-openai",
            "databricks-gemini",
        }


class TestRenderOverlayUserAgent:
    def test_user_agent_set_on_all_three_providers(self, monkeypatch):
        monkeypatch.setattr(pi, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(pi, "agent_version", lambda binary: "0.74.0")
        overlay, _ = _overlay(
            "claude-sonnet",
            claude_models={"sonnet": "claude-sonnet"},
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
        )
        expected = f"ucode/0.1.0 pi/0.74.0 {client_platform()}"
        for name in ("databricks-claude", "databricks-openai", "databricks-gemini"):
            assert overlay["providers"][name]["headers"]["User-Agent"] == expected

    def test_request_tags_header_on_all_providers_when_env_set(self, monkeypatch):
        tags = '{"team":"infra","env":"prod"}'
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", tags)
        overlay, _ = _overlay(
            "claude-sonnet",
            claude_models={"sonnet": "claude-sonnet"},
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
        )
        for name in ("databricks-claude", "databricks-openai", "databricks-gemini"):
            headers = overlay["providers"][name]["headers"]
            assert headers["Databricks-Ai-Gateway-Request-Tags"] == tags

    def test_request_tags_header_absent_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        overlay, _ = _overlay("claude-sonnet", claude_models={"sonnet": "claude-sonnet"})
        headers = overlay["providers"]["databricks-claude"]["headers"]
        assert "Databricks-Ai-Gateway-Request-Tags" not in headers


class TestRenderOverlayCompatFlags:
    def test_claude_disables_eager_tool_input_streaming(self):
        # Gateway's Anthropic translator rejects per-tool
        # `eager_input_streaming`; this flag makes pi send the legacy beta
        # header instead.
        overlay, _ = _overlay("claude-sonnet", claude_models={"sonnet": "claude-sonnet"})
        compat = overlay["providers"]["databricks-claude"]["compat"]
        assert compat["supportsEagerToolInputStreaming"] is False

    def test_openai_and_gemini_have_no_compat_flags(self):
        # Their gateway routes accept pi's request shape as-is.
        overlay, _ = _overlay(
            "gpt-5",
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
        )
        assert "compat" not in overlay["providers"]["databricks-openai"]
        assert "compat" not in overlay["providers"]["databricks-gemini"]


class TestRenderOverlayAuthAndModels:
    def test_api_key_config_value_embedded_verbatim(self):
        # render_overlay takes a pi config value, so it must not reinterpret it.
        overlay, _ = _overlay(
            "claude-sonnet", token="!mint.sh", claude_models={"sonnet": "claude-sonnet"}
        )
        assert overlay["providers"]["databricks-claude"]["apiKey"] == "!mint.sh"

    def test_auth_header_flag_set_on_all_providers(self):
        overlay, _ = _overlay(
            "claude-sonnet",
            claude_models={"sonnet": "claude-sonnet"},
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
        )
        for name in ("databricks-claude", "databricks-openai", "databricks-gemini"):
            assert overlay["providers"][name]["authHeader"] is True

    def test_claude_models_listed(self):
        claude_models = {"opus": "claude-opus", "sonnet": "claude-sonnet"}
        overlay, _ = _overlay("claude-sonnet", claude_models=claude_models)
        ids = {m["id"] for m in overlay["providers"]["databricks-claude"]["models"]}
        assert ids == {"claude-opus", "claude-sonnet"}

    def test_openai_models_listed(self):
        overlay, _ = _overlay("gpt-5", codex_models=["gpt-5", "gpt-5-mini"])
        ids = {m["id"] for m in overlay["providers"]["databricks-openai"]["models"]}
        assert ids == {"gpt-5", "gpt-5-mini"}

    def test_gemini_models_listed(self):
        overlay, _ = _overlay("gemini-2", gemini_models=["gemini-2", "gemini-2-pro"])
        ids = {m["id"] for m in overlay["providers"]["databricks-gemini"]["models"]}
        assert ids == {"gemini-2", "gemini-2-pro"}


class TestRenderOverlayManagedKeys:
    def test_managed_keys_include_model(self):
        _, keys = _overlay("foo")
        assert ["model"] in keys

    def test_managed_keys_include_each_provider_present(self):
        _, keys = _overlay(
            "claude-sonnet",
            claude_models={"sonnet": "claude-sonnet"},
            codex_models=["gpt-5"],
            gemini_models=["gemini-2"],
        )
        for name in ("databricks-claude", "databricks-openai", "databricks-gemini"):
            assert ["providers", name] in keys


class TestRenderOverlayModelSelector:
    def test_prefixes_claude_model(self):
        overlay, _ = _overlay("claude-sonnet", claude_models={"sonnet": "claude-sonnet"})
        assert overlay["model"] == "databricks-claude/claude-sonnet"

    def test_prefixes_openai_model(self):
        overlay, _ = _overlay("gpt-5", codex_models=["gpt-5"])
        assert overlay["model"] == "databricks-openai/gpt-5"

    def test_prefixes_gemini_model(self):
        overlay, _ = _overlay("gemini-2", gemini_models=["gemini-2"])
        assert overlay["model"] == "databricks-gemini/gemini-2"

    def test_preserves_already_prefixed_model(self):
        overlay, _ = _overlay(
            "databricks-claude/claude-sonnet",
            claude_models={"sonnet": "claude-sonnet"},
        )
        assert overlay["model"] == "databricks-claude/claude-sonnet"

    def test_unknown_model_passes_through_unprefixed(self):
        # Lets a user override `model` to whatever pi accepts even if we
        # didn't classify it.
        overlay, _ = _overlay("custom/whatever")
        assert overlay["model"] == "custom/whatever"

    @pytest.mark.parametrize(
        ("model", "selector"),
        [
            ("system.ai.claude-opus-4-1", "databricks-claude/system.ai.claude-opus-4-1"),
            ("system.ai.gpt-6-1-sol", "databricks-openai/system.ai.gpt-6-1-sol"),
            ("system.ai.gemini-4-neon", "databricks-gemini/system.ai.gemini-4-neon"),
            ("main.default.mystery", "main.default.mystery"),
        ],
    )
    def test_one_model_gets_its_familys_provider(self, model, selector):
        assert pi.model_selector(model) == selector


class TestPiDefaultModel:
    def test_prefers_claude_opus(self):
        state = {"claude_models": {"opus": "o4", "sonnet": "s4", "haiku": "h4"}}
        assert pi.default_model(state) == "o4"

    def test_falls_back_to_sonnet(self):
        state = {"claude_models": {"sonnet": "s4"}}
        assert pi.default_model(state) == "s4"

    def test_falls_back_to_haiku(self):
        state = {"claude_models": {"haiku": "h4"}}
        assert pi.default_model(state) == "h4"

    def test_falls_back_to_codex(self):
        state = {"claude_models": {}, "codex_models": ["gpt-5"]}
        assert pi.default_model(state) == "gpt-5"

    def test_falls_back_to_gemini(self):
        state = {"claude_models": {}, "codex_models": [], "gemini_models": ["gemini-2"]}
        assert pi.default_model(state) == "gemini-2"

    def test_falls_back_to_open_source(self):
        assert pi.default_model({"oss_models": ["system.ai.glm-5-4"]}) == "system.ai.glm-5-4"

    def test_returns_none_when_empty(self):
        assert pi.default_model({}) is None
        assert (
            pi.default_model({"claude_models": {}, "codex_models": [], "gemini_models": []}) is None
        )


class TestBuildRuntimeEnv:
    def test_sets_oauth_token(self):
        env = pi.build_runtime_env("tok")
        assert env["OAUTH_TOKEN"] == "tok"

    def test_sets_private_agent_dir_without_replacing_home(self, monkeypatch):
        monkeypatch.setenv("HOME", "/real-user-home")

        env = pi.build_runtime_env("tok")

        assert env["PI_CODING_AGENT_DIR"] == str(pi.PI_CONFIG_DIR)
        assert env["HOME"] == "/real-user-home"


class TestWriteToolConfig:
    def _setup(self, tmp_path, monkeypatch):
        import ucode.agents.pi as pi_mod
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "models.json"
        backup_file = tmp_path / "pi-backup.json"
        settings_file = tmp_path / "settings.json"
        settings_backup_file = tmp_path / "pi-settings-backup.json"
        monkeypatch.setattr(pi_mod, "PI_CONFIG_PATH", config_file)
        monkeypatch.setattr(pi_mod, "PI_SETTINGS_PATH", settings_file)
        monkeypatch.setattr(pi_mod, "PI_BACKUP_PATH", backup_file)
        monkeypatch.setattr(pi_mod, "PI_SETTINGS_BACKUP_PATH", settings_backup_file)
        return pi_mod, config_file, settings_file, settings_backup_file

    def _state(self, **overrides) -> dict:
        state = {
            "workspace": WS,
            "base_urls": {"pi": _base_urls()},
            "claude_models": {"sonnet": "claude-sonnet"},
            "codex_models": [],
            "gemini_models": [],
            "managed_configs": {},
        }
        state.update(overrides)
        return state

    def test_stale_managed_providers_removed_before_merge(self, tmp_path, monkeypatch):
        pi_mod, config_file, _, _ = self._setup(tmp_path, monkeypatch)

        stale = {
            "providers": {
                "databricks-claude": {"old": True},
                "databricks-openai": {"old": True},
                "databricks-gemini": {"old": True},
                "user-provider": {"keep": True},
            }
        }
        config_file.write_text(json.dumps(stale), encoding="utf-8")

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="tok"),
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(self._state(), "claude-sonnet", token="tok")

        written = json.loads(config_file.read_text())
        providers = written.get("providers", {})
        assert providers.get("databricks-claude") != {"old": True}
        assert "old" not in providers.get("databricks-claude", {})
        assert providers.get("user-provider") == {"keep": True}

    def test_legacy_providers_removed_on_upgrade(self, tmp_path, monkeypatch):
        """Earlier ucode versions wrote `databricks-anthropic`, `databricks-codex`,
        and `databricks-oss` providers. They must be stripped on the next write
        so users don't end up with stale entries pointing at routes that 400."""
        pi_mod, config_file, _, _ = self._setup(tmp_path, monkeypatch)

        config_file.write_text(
            json.dumps(
                {
                    "providers": {
                        "databricks-anthropic": {"api": "anthropic-messages"},
                        "databricks-codex": {"api": "openai-responses"},
                        "databricks-oss": {"api": "openai-completions"},
                    }
                }
            ),
            encoding="utf-8",
        )

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="tok"),
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(self._state(), "claude-sonnet", token="tok")

        written_providers = json.loads(config_file.read_text()).get("providers", {})
        for legacy in ("databricks-anthropic", "databricks-codex", "databricks-oss"):
            assert legacy not in written_providers
        assert "databricks-claude" in written_providers

    def test_config_written_with_correct_model_and_auth_command(self, tmp_path, monkeypatch):
        pi_mod, config_file, _, _ = self._setup(tmp_path, monkeypatch)

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="tok"),
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(self._state(), "claude-sonnet", token="tok")

        written = json.loads(config_file.read_text())
        assert written["model"] == "databricks-claude/claude-sonnet"
        api_key = written["providers"]["databricks-claude"]["apiKey"]
        assert api_key.startswith("!")
        assert "auth-token" in api_key

    def test_bearer_never_written_to_the_config(self, tmp_path, monkeypatch):
        # The whole point: a token on disk is a token that can go stale, and pi
        # resolves the command per request instead.
        pi_mod, config_file, _, _ = self._setup(tmp_path, monkeypatch)

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="dapi-secret"),
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(self._state(), "claude-sonnet")

        assert "dapi-secret" not in config_file.read_text()

    def test_fetches_the_token_with_the_launch_profile(self, tmp_path, monkeypatch):
        # A `--client-id` configure leaves the machine's credentials only in the custom-OAuth
        # profile, so the write must fetch with it, never the default one.
        pi_mod, config_file, _, _ = self._setup(tmp_path, monkeypatch)
        state = self._state(**custom_oauth_launch_state(WS))

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="tok") as fetch,
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(state, "claude-sonnet")

        fetch.assert_called_once_with(WS, CUSTOM_OAUTH_PROFILE)

    def test_every_provider_gets_the_auth_command(self, tmp_path, monkeypatch):
        pi_mod, config_file, _, _ = self._setup(tmp_path, monkeypatch)
        state = self._state(codex_models=["gpt-5"], gemini_models=["gemini-2"])

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="tok"),
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(state, "claude-sonnet", token="tok")

        providers = json.loads(config_file.read_text())["providers"]
        for name in ("databricks-claude", "databricks-openai", "databricks-gemini"):
            assert providers[name]["apiKey"].startswith("!"), name

    def test_settings_pins_default_provider_and_model(self, tmp_path, monkeypatch):
        # Without this, Pi's `findInitialModel` can fall through to a built-in
        # provider when an unrelated env var (e.g. HF_TOKEN) makes one look
        # auth-configured. Pinning the default keeps Pi on our provider.
        pi_mod, _, settings_file, _ = self._setup(tmp_path, monkeypatch)

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="tok"),
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(self._state(), "claude-sonnet", token="tok")

        settings = json.loads(settings_file.read_text())
        assert settings["defaultProvider"] == "databricks-claude"
        assert settings["defaultModel"] == "claude-sonnet"

    def test_pre_existing_settings_are_backed_up_before_first_write(self, tmp_path, monkeypatch):
        pi_mod, _, settings_file, settings_backup_file = self._setup(tmp_path, monkeypatch)

        original = '{"theme": "Default Dark", "defaultProvider": "openai"}'
        settings_file.parent.mkdir(parents=True, exist_ok=True)
        settings_file.write_text(original, encoding="utf-8")

        with (
            patch("ucode.agents.pi.get_databricks_token", return_value="tok"),
            patch("ucode.agents.pi.save_state"),
        ):
            pi_mod.write_tool_config(self._state(), "claude-sonnet", token="tok")

        assert settings_backup_file.read_text(encoding="utf-8") == original
        # The on-disk settings still get the ucode pin applied via deep_merge.
        merged = json.loads(settings_file.read_text())
        assert merged["defaultProvider"] == "databricks-claude"
        assert merged["theme"] == "Default Dark"


CHAT = "mlflow/v1/chat/completions"


class TestNamedModel:
    """`ug pi --model <plain name>`: Pi accepts a plain name only if its config lists it."""

    LIVE = [
        ModelServiceEntry("system.ai.claude-opus-5-6", (CHAT,)),
        ModelServiceEntry("system.ai.claude-opus-4-8", (CHAT,)),
        ModelServiceEntry("system.ai.gemini-9-old", (CHAT,)),
        ModelServiceEntry("system.ai.grok-4-7", (CHAT, "openai/v1/responses")),
        ModelServiceEntry("system.ai.meta-llama-3-3-70b-instruct", (CHAT,)),
        ModelServiceEntry("system.ai.untyped-1"),
        ModelServiceEntry("system.ai.gemini-embedding-9", ("mlflow/v1/embeddings",)),
        ModelServiceEntry("system.ai.gte-large-en", ("mlflow/v1/embeddings",)),
        # An image-generation model, as the gateway lists it: on the chat route, but without tools.
        ModelServiceEntry("system.ai.gemini-nano-banana-2-1", (CHAT,), tool_calling=False),
        ModelServiceEntry("system.ai.no-tools-1", (CHAT,), tool_calling=False),
        ModelServiceEntry("system.ai.tools-1", (CHAT,), tool_calling=True),
        ModelServiceEntry("system.ai.qwen35-122b-a10b", (CHAT,), tool_calling=True),
        # Open models the gateway also offers on Responses, so Pi sends them there.
        ModelServiceEntry("system.ai.gemma-3-12b", (CHAT, "openai/v1/responses")),
        ModelServiceEntry("system.ai.qwen3-next-80b-a3b-instruct", (CHAT, "openai/v1/responses")),
    ]

    @pytest.fixture
    def configured(self, tmp_path, monkeypatch):
        """Launch with the given arguments and return each provider's model names."""
        config = tmp_path / "models.json"
        monkeypatch.setattr(pi, "PI_CONFIG_PATH", config)
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", tmp_path / "models.backup.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_PATH", tmp_path / "settings.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_BACKUP_PATH", tmp_path / "settings.backup.json")
        monkeypatch.setattr(pi, "save_state", lambda _state: None)
        monkeypatch.setattr(pi, "get_databricks_token", lambda *_args: "tok")
        monkeypatch.setattr(pi, "cached_model_service_entries", lambda *_args: None)
        monkeypatch.setattr(pi, "list_model_service_entries", lambda *_args: (self.LIVE, None))
        command = [sys.executable, "-c", ""]
        real = pi.subprocess_cross_os.popen
        monkeypatch.setattr(
            pi.subprocess_cross_os, "popen", lambda _argv, env: real(command, env=env)
        )

        def start(*args: str, **state) -> dict[str, list[str]]:
            state = {
                "workspace": WS,
                "claude_models": {"opus": "system.ai.claude-opus-5-6"},
                "codex_models": ["system.ai.gpt-6-luna"],
                "oss_models": ["system.ai.glm-5-4"],
                **state,
            }
            with pytest.raises(SystemExit):
                pi.launch(state, list(args), options=LaunchOptions())
            providers = json.loads(config.read_text())["providers"]
            return {name: [m["id"] for m in p["models"]] for name, p in providers.items()}

        return start

    def test_open_source_models_are_always_listed(self, configured):
        assert configured() == {
            "databricks-claude": ["system.ai.claude-opus-5-6"],
            "databricks-openai": ["system.ai.gpt-6-luna", "system.ai.glm-5-4"],
        }

    def test_older_claude_models_follow_the_newest_of_each_family(self, configured, monkeypatch):
        names = [
            "claude-haiku-4-5",
            "claude-opus-4-1",
            "claude-opus-4-5",
            "claude-opus-4-8",
            "claude-opus-5-6",
            "claude-sonnet-4-5",
            "claude-sonnet-4-6",
        ]
        live = [ModelServiceEntry(f"system.ai.{name}", (CHAT,)) for name in names]
        monkeypatch.setattr(pi, "cached_model_service_entries", lambda *_args: live)
        newest = {
            "opus": "system.ai.claude-opus-5-6",
            "sonnet": "system.ai.claude-sonnet-4-6",
            "haiku": "system.ai.claude-haiku-4-5",
        }

        models = configured(claude_models=newest)["databricks-claude"]

        assert models == [
            *newest.values(),
            "system.ai.claude-opus-4-8",
            "system.ai.claude-opus-4-5",
            "system.ai.claude-sonnet-4-5",
        ]
        settings = json.loads(pi.PI_SETTINGS_PATH.read_text())
        assert settings["defaultModel"] == newest["opus"]

    def test_older_claude_models_are_not_added_to_an_admins_list(self, configured, monkeypatch):
        monkeypatch.setattr(pi, "cached_model_service_entries", lambda *_args: self.LIVE)

        models = configured(pi_models=["system.ai.claude-opus-5-6"])

        assert models == {"databricks-claude": ["system.ai.claude-opus-5-6"]}

    def test_a_workspace_with_only_open_source_models_starts_on_one(self, configured):
        open_only = {"claude_models": {}, "codex_models": [], "oss_models": ["system.ai.glm-5-4"]}

        assert configured(**open_only) == {"databricks-openai": ["system.ai.glm-5-4"]}
        settings = json.loads(pi.PI_SETTINGS_PATH.read_text())
        assert settings["defaultProvider"] == "databricks-openai"
        assert settings["defaultModel"] == "system.ai.glm-5-4"

    def test_a_workspace_with_no_model_family_pi_lists_stops(self, configured):
        nothing = {"claude_models": {}, "codex_models": [], "oss_models": []}

        with pytest.raises(RuntimeError, match="No Pi model is available"):
            configured("--model", "system.ai.grok-4-7", **nothing)

    @pytest.mark.parametrize(
        ("name", "provider"),
        [
            ("claude-opus-4-8", "databricks-claude"),
            ("gemini-9-old", "databricks-gemini"),
            ("grok-4-7", "databricks-openai"),
            ("untyped-1", "databricks-openai"),
            ("meta-llama-3-3-70b-instruct", "databricks-chat"),
        ],
    )
    def test_a_live_model_is_added_for_that_launch_only(self, configured, name, provider):
        model = f"system.ai.{name}"

        assert model in configured("--model", model)[provider]
        assert model not in sum(configured().values(), [])

    def test_a_thinking_level_after_the_name_is_ignored(self, configured):
        models = configured("--model", "system.ai.grok-4-7:high")

        assert "system.ai.grok-4-7" in models["databricks-openai"]

    def test_an_unreadable_model_list_is_explained(self, configured, monkeypatch, capfd):
        monkeypatch.setattr(pi, "list_model_service_entries", lambda *_args: ([], "HTTP 403"))

        configured("--model", "system.ai.grok-4-7")

        output = capfd.readouterr()
        assert "system.ai.grok-4-7" in output.err and "HTTP 403" in output.err
        assert output.out == ""

    def test_a_launch_without_a_model_list_shows_progress_while_fetching_it(
        self, configured, monkeypatch
    ):
        # `--skip-preflight` skips discovery, and the listing can take a while.
        showing: list[str] = []

        @contextmanager
        def spinner(message):
            showing.append(message)
            yield
            showing.clear()

        def listing(*_args):
            assert showing
            return self.LIVE, None

        monkeypatch.setattr(pi, "spinner", spinner)
        monkeypatch.setattr(pi, "list_model_service_entries", listing)

        models = configured("--model", "system.ai.grok-4-7")

        assert "system.ai.grok-4-7" in models["databricks-openai"]

    def test_models_already_fetched_at_launch_are_not_listed_again(self, configured, monkeypatch):
        monkeypatch.setattr(pi, "cached_model_service_entries", lambda *_args: self.LIVE)
        monkeypatch.setattr(
            pi, "list_model_service_entries", lambda *_args: pytest.fail("listed again")
        )

        assert (
            "system.ai.grok-4-7" in configured("--model", "system.ai.grok-4-7")["databricks-openai"]
        )

    @pytest.mark.parametrize(
        ("model", "reason"),
        [
            # Pi would only say it can't find these, which reads as a failure rather than a refusal.
            (
                "system.ai.gemini-nano-banana-2-1",
                "the gateway says it can't call tools, which Pi needs",
            ),
            ("system.ai.no-tools-1", "the gateway says it can't call tools, which Pi needs"),
            ("system.ai.gemini-embedding-9", "it isn't a chat model"),
            ("system.ai.gte-large-en", "it offers no chat API"),
            ("system.ai.no-tools-1:high", "the gateway says it can't call tools, which Pi needs"),
        ],
    )
    def test_a_model_ug_does_not_serve_is_refused_before_pi_starts(
        self, configured, monkeypatch, model, reason
    ):
        # As after a launch's discovery, which reads the gateway's listing.
        monkeypatch.setattr(pi, "cached_model_service_entries", lambda *_args: self.LIVE)
        bare = model.removesuffix(":high")

        with pytest.raises(RuntimeError) as refused:
            configured("--model", model)

        assert str(refused.value).startswith(f"Pi model '{bare}' is not configured: {reason}.")
        assert not pi.PI_CONFIG_PATH.exists()

    def test_a_model_the_gateway_says_calls_tools_is_added(self, configured):
        assert "system.ai.tools-1" in configured("--model", "system.ai.tools-1")["databricks-chat"]

    def test_a_chat_model_asks_for_no_more_output_than_the_gateway_allows(
        self, configured, tmp_path
    ):
        # Pi's own 16,384 is over the 8,192 cap the gateway enforces for Llama 3.3.
        configured("--model", "system.ai.meta-llama-3-3-70b-instruct")

        models = json.loads((tmp_path / "models.json").read_text())["providers"]["databricks-chat"]
        assert models["models"] == [
            {"id": "system.ai.meta-llama-3-3-70b-instruct", "maxTokens": 8192}
        ]

    @pytest.mark.parametrize(
        ("model", "tokens"),
        [("system.ai.gemma-3-12b", 8192), ("system.ai.qwen3-next-80b-a3b-instruct", 10_000)],
    )
    def test_an_open_model_on_responses_asks_for_no_more_output_than_the_gateway_allows(
        self, configured, tmp_path, model, tokens
    ):
        assert model in configured("--model", model)["databricks-openai"]

        models = json.loads((tmp_path / "models.json").read_text())["providers"]
        assert {"id": model, "maxTokens": tokens} in models["databricks-openai"]["models"]

    def test_another_model_on_responses_keeps_pis_own_output_limit(self, configured, tmp_path):
        configured("--model", "system.ai.grok-4-7")

        models = json.loads((tmp_path / "models.json").read_text())["providers"]
        assert {"id": "system.ai.grok-4-7"} in models["databricks-openai"]["models"]

    def test_a_chat_model_with_known_limits_keeps_them(self, configured, tmp_path):
        configured("--model", "system.ai.qwen35-122b-a10b")

        models = json.loads((tmp_path / "models.json").read_text())["providers"]["databricks-chat"]
        limits = model_token_limits("system.ai.qwen35-122b-a10b") or {}
        assert limits["output"] > 8192
        assert models["models"] == [
            {
                "id": "system.ai.qwen35-122b-a10b",
                "contextWindow": limits["context"],
                "maxTokens": limits["output"],
            }
        ]

    def test_a_model_named_through_a_provider_is_left_to_pi(self, configured):
        listed = configured()

        assert configured("--model", "databricks-openai/system.ai.grok-4-7") == listed

    @pytest.mark.parametrize("listing", [([], "HTTP 403"), (LIVE[:2], None)])
    def test_a_model_ug_did_not_find_is_left_to_pi(self, configured, monkeypatch, listing):
        # A failed listing, or one cut short by a failed later page, mustn't refuse a live model.
        monkeypatch.setattr(pi, "list_model_service_entries", lambda *_args: listing)
        listed = configured()

        assert configured("--model", "system.ai.not-live") == listed

    def test_an_image_or_embedding_name_is_refused_without_fetching_the_list(
        self, configured, monkeypatch
    ):
        monkeypatch.setattr(
            pi, "list_model_service_entries", lambda *_args: pytest.fail("listing fetched")
        )

        with pytest.raises(RuntimeError, match="it isn't a chat model"):
            configured("--model", "system.ai.gemini-embedding-9")

    def test_an_admins_list_is_not_extended(self, configured):
        with pytest.raises(RuntimeError) as refused:
            configured("--model", "system.ai.claude-opus-4-8", pi_models=["system.ai.gpt-6-luna"])

        assert str(refused.value).startswith(
            "Pi model 'system.ai.claude-opus-4-8' is not configured: "
            "your admin's Pi model list doesn't include it."
        )

    def test_an_admins_listed_model_pi_cannot_serve_is_refused_as_such(self, configured):
        admins = ["system.ai.gpt-6-luna", "system.ai.meta-llama-3-3-70b-instruct"]

        with pytest.raises(RuntimeError) as refused:
            configured("--model", admins[1], pi_models=admins)

        assert "ug can't give Pi that model from your admin's Pi model list" in str(refused.value)

    def test_a_model_on_an_admins_list_is_offered(self, configured):
        models = configured("--model", "system.ai.gpt-6-luna", pi_models=["system.ai.gpt-6-luna"])

        assert models == {"databricks-openai": ["system.ai.gpt-6-luna"]}

    def test_an_admins_list_pi_cannot_serve_does_not_block_a_named_model(self, configured):
        # Pi falls back to the discovered models then, so naming one works as without a list.
        named = ("--model", "system.ai.claude-opus-4-8")

        models = configured(*named, pi_models=["system.ai.grok-4-7"])

        assert models == configured(*named)
        assert "system.ai.claude-opus-4-8" in models["databricks-claude"]


def test_the_chat_provider_uses_chat_completions_without_the_store_field():
    # The server behind Llama 3.3 rejects `store` as an unknown field.
    urls = build_pi_base_urls(WS)

    overlay, keys = pi.render_overlay("m", "key", urls, {}, [], [], ["system.ai.chat-only"])

    provider = overlay["providers"]["databricks-chat"]
    assert provider["api"] == "openai-completions"
    assert provider["baseUrl"] == f"{WS}/ai-gateway/mlflow/v1"
    assert provider["compat"] == {"supportsStore": False}
    assert ["providers", "databricks-chat"] in keys


class TestProviderService:
    """`ug pi --provider <service>`: Pi runs on that Model Provider Service's models only."""

    CLAUDE = "us.anthropic.claude-sonnet-4-5-20250929-v1:0"
    GPT = "us.openai.gpt-5.6-terra"
    CHAT = "deepseek.v3.2"
    STATE = {
        "workspace": WS,
        "claude_models": {"opus": "system.ai.claude-opus-5-6"},
        "codex_models": ["system.ai.gpt-6-luna"],
        "gemini_models": ["system.ai.gemini-3-pro"],
    }

    @pytest.fixture
    def start_pi(self, tmp_path, monkeypatch):
        """Launch Pi and return its models.json, its settings.json and its arguments."""
        config, settings = tmp_path / "models.json", tmp_path / "settings.json"
        monkeypatch.setattr(pi, "PI_CONFIG_PATH", config)
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", tmp_path / "models.backup.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_PATH", settings)
        monkeypatch.setattr(pi, "PI_SETTINGS_BACKUP_PATH", tmp_path / "settings.backup.json")
        monkeypatch.setattr(pi, "save_state", lambda _state: None)
        monkeypatch.setattr(pi, "get_databricks_token", lambda *_args: "tok")
        monkeypatch.setattr(pi, "cached_model_service_entries", lambda *_args: None)
        launched: list[str] = []
        real = pi.subprocess_cross_os.popen

        def popen(argv, env):
            launched[:] = argv[1:]
            return real([sys.executable, "-c", ""], env=env)

        monkeypatch.setattr(pi.subprocess_cross_os, "popen", popen)

        def start(
            *args: str, model: str | None = None, gemini: tuple[str, ...] = (), **state
        ) -> tuple[dict, dict, list[str]]:
            provider_models = model and ProviderModels(
                service="main.ucode.bedrock",
                messages=(self.CLAUDE,),
                responses=(self.GPT,),
                chat=(self.CHAT,),
                start=model,
                base_urls={
                    "messages": f"{WS}/ai-gateway/anthropic",
                    "responses": f"{WS}/ai-gateway/openai/v1",
                    "gemini": f"{WS}/ai-gateway/gemini/v1beta",
                    "chat": f"{WS}/ai-gateway/openai/v1",
                },
                headers={MODEL_PROVIDER_SERVICE_HEADER: "main.ucode.bedrock"},
                gemini=gemini,
            )
            with pytest.raises(SystemExit):
                pi.launch(
                    {**self.STATE, **state},
                    list(args),
                    options=LaunchOptions(provider_models=provider_models or None),
                )
            return json.loads(config.read_text()), json.loads(settings.read_text()), launched

        return start

    def test_each_model_uses_its_api_through_the_service(self, start_pi):
        config, _, _ = start_pi(model=self.CLAUDE)

        assert {
            name: (p["api"], p["baseUrl"], [m["id"] for m in p["models"]])
            for name, p in config["providers"].items()
        } == {
            "databricks-claude": (
                "anthropic-messages",
                f"{WS}/ai-gateway/anthropic",
                [self.CLAUDE],
            ),
            "databricks-openai": ("openai-responses", f"{WS}/ai-gateway/openai/v1", [self.GPT]),
            "databricks-chat": ("openai-completions", f"{WS}/ai-gateway/openai/v1", [self.CHAT]),
        }
        for provider in config["providers"].values():
            assert provider["headers"][MODEL_PROVIDER_SERVICE_HEADER] == "main.ucode.bedrock"
            assert "User-Agent" in provider["headers"]

    def test_a_services_chat_model_keeps_pis_own_output_limit(self, start_pi):
        # The workspace's open-model cap is the gateway's, not a provider service's.
        config, _, _ = start_pi(model=self.CHAT)

        assert config["providers"]["databricks-chat"]["models"] == [{"id": self.CHAT}]

    @pytest.mark.parametrize(
        ("model", "provider"),
        [
            (CLAUDE, "databricks-claude"),
            (GPT, "databricks-openai"),
            (CHAT, "databricks-chat"),
        ],
    )
    def test_it_starts_on_the_services_model(self, start_pi, model, provider):
        _, settings, args = start_pi("--print", "hi", model=model)

        assert (settings["defaultProvider"], settings["defaultModel"]) == (provider, model)
        assert args == ["--print", "hi"]

    def test_a_vertex_service_gets_its_gemini_models_on_generate_content(self, start_pi):
        gemini = ("gemini-3.8-flash", "gemini-4-neon")
        config, settings, _ = start_pi(model=gemini[1], gemini=gemini)

        provider = config["providers"]["databricks-gemini"]
        assert provider["api"] == "google-generative-ai"
        assert provider["baseUrl"] == f"{WS}/ai-gateway/gemini/v1beta"
        assert [m["id"] for m in provider["models"]] == list(gemini)
        assert provider["headers"][MODEL_PROVIDER_SERVICE_HEADER] == "main.ucode.bedrock"
        assert (settings["defaultProvider"], settings["defaultModel"]) == (
            "databricks-gemini",
            gemini[1],
        )

    def test_an_admins_model_list_adds_nothing(self, start_pi):
        config, settings, _ = start_pi(
            model=self.CHAT,
            pi_models=["system.ai.claude-opus-5-6"],
            pi_default_model="system.ai.claude-opus-5-6",
        )

        assert "system.ai." not in json.dumps([config, settings])

    def test_a_workspace_without_models_still_starts(self, start_pi):
        config, _, _ = start_pi(
            model=self.CHAT, claude_models={}, codex_models=[], gemini_models=[]
        )

        assert "databricks-chat" in config["providers"]

    # Pi's built-in providers list some of the same ids, so a plain one can pick another provider.
    @pytest.mark.parametrize(
        ("args", "model", "expected"),
        [
            (["--model", CHAT], CHAT, ["--model", f"databricks-chat/{CHAT}"]),
            (["--model", f"{GPT}:high"], GPT, ["--model", f"databricks-openai/{GPT}:high"]),
            (["--model", CLAUDE], CLAUDE, ["--model", f"databricks-claude/{CLAUDE}"]),
            (["--model", f"{CLAUDE}:low"], CLAUDE, ["--model", f"databricks-claude/{CLAUDE}:low"]),
            (["--model", "sonnet:high"], CLAUDE, ["--model", f"databricks-claude/{CLAUDE}:high"]),
            ([f"--model=databricks-chat/{CHAT}"], CHAT, ["--model", f"databricks-chat/{CHAT}"]),
            (["-m", CHAT, "-p", "hi"], CHAT, ["-p", "hi", "--model", f"databricks-chat/{CHAT}"]),
            ([f"-m{CLAUDE}:low"], CLAUDE, ["--model", f"databricks-claude/{CLAUDE}:low"]),
            (["-p", "--", "--model", "x"], CHAT, ["-p", "--", "--model", "x"]),
            (["-p", "hi", "--model"], CHAT, ["-p", "hi", "--model"]),
        ],
    )
    def test_the_named_model_can_only_be_the_services(self, start_pi, args, model, expected):
        assert start_pi(*args, model=model)[2] == expected

    def test_the_next_launch_without_a_provider_is_as_before(self, start_pi):
        args = ("--model", "system.ai.gpt-6-luna:high")
        before = json.dumps(start_pi(*args))
        start_pi(model=self.CHAT)

        after = json.dumps(start_pi(*args))

        assert after == before
        assert MODEL_PROVIDER_SERVICE_HEADER not in after

    def test_revert_removes_the_services_entries(self, start_pi):
        start_pi(model=self.CHAT)

        assert pi._without_ug_entries(json.loads(pi.PI_CONFIG_PATH.read_text())) == {}
        assert pi._without_ug_entries(json.loads(pi.PI_SETTINGS_PATH.read_text())) == {}


class TestLaunchHeaders:
    """`ug --header` / UG_HEADERS reach Pi's model requests for that launch only."""

    TRAFFIC = "x-databricks-traffic-id: testenv://liteswap/a"

    @pytest.fixture
    def start_pi(self, tmp_path, monkeypatch):
        """Launch Pi and return its models.json text, its arguments and its environment."""
        config = tmp_path / "models.json"
        monkeypatch.setattr(pi, "PI_CONFIG_PATH", config)
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", tmp_path / "models.backup.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_PATH", tmp_path / "settings.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_BACKUP_PATH", tmp_path / "settings.backup.json")
        monkeypatch.setattr(
            pi, "PI_LAUNCH_HEADERS_EXTENSION_PATH", tmp_path / "pi-home" / "ug-launch-headers.js"
        )
        monkeypatch.setattr(pi, "save_state", lambda _state: None)
        monkeypatch.setattr(pi, "get_databricks_token", lambda *_args: "tok")
        monkeypatch.setattr(pi, "cached_model_service_entries", lambda *_args: None)
        monkeypatch.setattr(pi, "agent_version", lambda _binary: "1.12.0")
        launched: dict = {}
        real = pi.subprocess_cross_os.popen

        def popen(argv, env):
            launched.update(argv=argv[1:], env=env)
            return real([sys.executable, "-c", ""], env=env)

        monkeypatch.setattr(pi.subprocess_cross_os, "popen", popen)

        def start(*args: str) -> tuple[str, list[str], dict[str, str]]:
            launched.clear()
            with pytest.raises(SystemExit):
                pi.launch(TestProviderService.STATE, list(args), options=LaunchOptions())
            return config.read_text(), launched["argv"], launched["env"]

        return start

    def test_an_extension_loaded_for_the_launch_reads_them_from_its_environment(
        self, start_pi, monkeypatch
    ):
        monkeypatch.setenv("UG_HEADERS", f"{self.TRAFFIC}\nX-Odd: !echo $HOME")

        _, argv, env = start_pi("--print", "hi")

        extension = pi.PI_LAUNCH_HEADERS_EXTENSION_PATH
        assert argv == ["--extension", str(extension), "--print", "hi"]
        assert extension.read_text() == pi._LAUNCH_HEADERS_EXTENSION
        assert json.loads(env[pi.LAUNCH_HEADERS_ENV]) == {
            "x-databricks-traffic-id": "testenv://liteswap/a",
            "X-Odd": "!echo $HOME",
        }

    def test_models_json_is_the_same_with_or_without_them(self, start_pi, monkeypatch):
        # Every launch rewrites models.json and a running Pi reloads it on `/model`, so headers in
        # it would reach, or fail, another session.
        without, _, _ = start_pi()
        monkeypatch.setenv("UG_HEADERS", self.TRAFFIC)

        with_headers, _, _ = start_pi()

        assert with_headers == without
        assert "liteswap" not in pi.PI_LAUNCH_HEADERS_EXTENSION_PATH.read_text()

    def test_a_launch_without_them_loads_no_extension(self, start_pi, monkeypatch):
        monkeypatch.delenv("UG_HEADERS", raising=False)

        _, argv, env = start_pi("--print", "hi")

        assert argv == ["--print", "hi"]
        assert pi.LAUNCH_HEADERS_ENV not in env
        assert not pi.PI_LAUNCH_HEADERS_EXTENSION_PATH.exists()

    def test_a_pi_subcommand_gets_no_extension(self, start_pi, monkeypatch):
        # Pi reads a subcommand only as its first argument, and a subcommand sends no model request.
        monkeypatch.setenv("UG_HEADERS", self.TRAFFIC)

        _, argv, env = start_pi("install", "npm:some-package")

        assert argv == ["install", "npm:some-package"]
        assert pi.LAUNCH_HEADERS_ENV not in env

    @pytest.mark.parametrize(
        ("installed", "who"),
        [("0.80.3", "Pi 0.80.3"), ("unknown", "Pi, whose version ug couldn't read,")],
    )
    def test_a_pi_without_the_extension_event_launches_without_them(
        self, start_pi, monkeypatch, capfd, installed, who
    ):
        monkeypatch.setenv("UG_HEADERS", self.TRAFFIC)
        monkeypatch.setattr(pi, "agent_version", lambda _binary: installed)

        _, argv, env = start_pi()

        warning = " ".join(capfd.readouterr().err.split())
        assert f"{who} won't send your `ug --header` / UG_HEADERS headers" in warning
        assert "liteswap" not in warning
        assert argv == []
        assert pi.LAUNCH_HEADERS_ENV not in env


class TestLaunchHeadersExtension:
    """The extension adds the launch's headers to ug's own requests, as given."""

    UG_USER_AGENT = "ucode/1.0 pi/1.12.0 (linux 6; x86_64)"

    def run_extension(self, tmp_path, launch_headers: dict, request_headers: dict) -> dict:
        node = shutil.which("node")
        if not node:
            pytest.skip("node isn't installed")
        # `.mjs` loads as an ES module on any Node version, as Pi loads the extension.
        module = tmp_path / "extension.mjs"
        module.write_text(pi._LAUNCH_HEADERS_EXTENSION)
        script = tmp_path / "run.mjs"
        script.write_text(
            "const { default: extension } = await import(process.argv[2]);\n"
            "let handler;\n"
            "extension({ on: (event, fn) => { if (event === 'before_provider_headers') handler = fn; } });\n"
            "const event = { type: 'before_provider_headers', headers: JSON.parse(process.argv[3]) };\n"
            "handler(event, {});\n"
            "process.stdout.write(JSON.stringify(event.headers));\n"
        )
        result = subprocess.run(
            [node, str(script), module.as_uri(), json.dumps(request_headers)],
            env={**os.environ, pi.LAUNCH_HEADERS_ENV: json.dumps(launch_headers)},
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)

    def test_a_ug_request_gets_them_and_keeps_the_headers_it_already_has(self, tmp_path):
        headers = self.run_extension(
            tmp_path,
            {
                "x-databricks-traffic-id": "testenv://liteswap/a",
                "user-agent": "other",
                "X-Odd": "!x $HOME",
            },
            {"User-Agent": self.UG_USER_AGENT},
        )

        assert headers == {
            "User-Agent": self.UG_USER_AGENT,
            "x-databricks-traffic-id": "testenv://liteswap/a",
            "X-Odd": "!x $HOME",
        }

    def test_a_request_to_your_own_provider_gets_none(self, tmp_path):
        headers = self.run_extension(
            tmp_path, {"x-databricks-traffic-id": "a"}, {"user-agent": "pi/1.12.0"}
        )

        assert headers == {"user-agent": "pi/1.12.0"}


class TestModelLimits:
    def test_known_limits_are_written_so_the_gateway_accepts_the_request(self):
        overlay, _ = _overlay("m", codex_models=["system.ai.glm-5-4", "system.ai.gpt-5"])

        glm, gpt = overlay["providers"]["databricks-openai"]["models"]
        limits = model_token_limits("system.ai.glm-5-4") or {}
        assert (glm["contextWindow"], glm["maxTokens"]) == (limits["context"], limits["output"])
        assert gpt == {"id": "system.ai.gpt-5"}


class TestManagedModels:
    """A managed config's models arrive as `pi_models` and must not come from the shared keys."""

    def test_managed_models_win_over_the_shared_discovery_lists(self):
        state = {
            "pi_models": ["system.ai.claude-opus-4-8"],
            "claude_models": {"opus": "shared-should-not-win"},
        }
        assert pi.default_model(state) == "system.ai.claude-opus-4-8"

    def test_falls_back_to_the_shared_lists_without_a_managed_config(self):
        assert pi.default_model({"claude_models": {"opus": "discovered"}}) == "discovered"

    def test_managed_models_split_into_pis_per_provider_inputs(self):
        # Pi builds one provider block per family, so a flat list has to be classified back out.
        state = {
            "pi_models": [
                "system.ai.claude-opus-4-8",
                "system.ai.gpt-5",
                "system.ai.gemini-3-flash",
            ]
        }
        assert pi._managed_model_families(state) == (
            {"opus": "system.ai.claude-opus-4-8"},
            ["system.ai.gpt-5"],
            ["system.ai.gemini-3-flash"],
        )

    def test_no_split_without_managed_models(self):
        assert pi._managed_model_families({"claude_models": {"opus": "x"}}) is None

    def test_none_when_no_managed_model_is_servable(self):
        # Returning an all-empty tuple would be truthy and suppress the fallback, writing a config
        # with zero providers.
        assert pi._managed_model_families({"pi_models": ["system.ai.llama-4-maverick"]}) is None

    def test_partially_servable_list_still_splits(self):
        families = pi._managed_model_families(
            {"pi_models": ["system.ai.llama-4-maverick", "system.ai.claude-opus-4-8"]}
        )
        assert families == ({"opus": "system.ai.claude-opus-4-8"}, [], [])

    def test_open_source_and_same_family_models_are_all_kept(self):
        models = ["system.ai.kimi-k3", "system.ai.claude-opus-5-6", "system.ai.claude-opus-4-8"]

        claude, openai, _ = pi._managed_model_families({"pi_models": models}) or ({}, [], [])

        assert openai == models[:1] and list(claude.values()) == models[1:]


class TestManagedDefaultModel:
    """A managed config's `pi_default_model` takes priority over the allowlist."""

    def test_pi_default_model_wins_over_allowlist(self):
        state = {
            "pi_default_model": "admin-chosen-default",
            "pi_models": ["system.ai.claude-opus-4-8", "system.ai.gpt-5"],
        }
        assert pi.default_model(state) == "admin-chosen-default"

    def test_falls_back_to_pi_models_without_default(self):
        state = {"pi_models": ["system.ai.claude-opus-4-8"]}
        assert pi.default_model(state) == "system.ai.claude-opus-4-8"


class TestBuildPiApiKey:
    """Pi resolves a leading-`!` config value as a command before every provider
    request, so the apiKey is that command rather than a baked bearer."""

    def test_is_a_pi_command_value_running_auth_token(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/tools/{command}")
        api_key = pi.build_pi_api_key({"workspace": WS})

        assert api_key == f"!/tools/ug auth-token --host {WS}"

    @pytest.mark.parametrize(
        "ug_exe",
        [r"C:\Users\me\.local\bin\ug.EXE", r"C:\Program Files\ug.exe", r"C:\Users\O'Brien\ug.exe"],
    )
    def test_windows_executable_path_survives_bash(self, monkeypatch, ug_exe):
        # Pi runs `!command` through Git Bash on Windows, so the command must be
        # POSIX-quoted: an unquoted `C:\...\ug.EXE` would lose its backslashes.
        monkeypatch.setattr("ucode.databricks.platform.system", lambda: "Windows")
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: ug_exe)
        api_key = pi.build_pi_api_key({"workspace": WS, "profile": "my profile", "use_pat": True})

        assert api_key.startswith("!")
        assert shlex.split(api_key[1:]) == [
            ug_exe,
            "auth-token",
            "--host",
            WS,
            "--profile",
            "my profile",
            "--use-pat",
        ]

    def test_omits_force_refresh(self):
        # Pi has no token cache on this path, so --force-refresh would round-trip
        # to the workspace on every turn.
        assert "--force-refresh" not in pi.build_pi_api_key({"workspace": WS})

    @pytest.mark.parametrize(
        ("state", "expected_profile"),
        [
            pytest.param({"workspace": WS, "profile": "stablebox"}, "stablebox", id="workspace"),
            # A `--client-id` configure leaves the machine's credentials only in the custom-OAuth
            # profile, so the command must name it, never the default one.
            pytest.param(custom_oauth_launch_state(WS), CUSTOM_OAUTH_PROFILE, id="custom-oauth"),
        ],
    )
    def test_passes_the_profile_through(self, state, expected_profile):
        api_key = pi.build_pi_api_key(state)

        assert f"--profile {expected_profile}" in api_key

    def test_forwards_use_pat(self):
        assert "--use-pat" in pi.build_pi_api_key({"workspace": WS, "use_pat": True})
        assert "--use-pat" not in pi.build_pi_api_key({"workspace": WS})
