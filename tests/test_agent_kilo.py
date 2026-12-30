"""Tests for agents/kilo.py."""

from __future__ import annotations

import json
from copy import deepcopy
from unittest.mock import patch

import pytest

from ucode import managed_files
from ucode.agents import kilo
from ucode.agents.args import LaunchOptions
from ucode.agents.provider_models import ProviderModels
from ucode.telemetry import client_platform

WS = "https://example.databricks.com"


def _base_urls() -> dict[str, str]:
    return {
        "anthropic": f"{WS}/ai-gateway/anthropic/v1",
        "gemini": f"{WS}/ai-gateway/gemini/v1beta",
        "oss": f"{WS}/ai-gateway/mlflow/v1",
    }


class TestKiloSpec:
    def test_binary(self):
        assert kilo.SPEC["binary"] == "kilo"

    def test_package(self):
        assert kilo.SPEC["package"] == "@kilocode/cli@7"

    def test_display(self):
        assert kilo.SPEC["display"] == "Kilo"

    def test_config_path(self):
        assert kilo.SPEC["config_path"] == kilo.KILO_CONFIG_PATH

    def test_requires_version_with_custom_provider_fetch(self, monkeypatch):
        monkeypatch.setattr(kilo, "agent_version", lambda _binary: "7.3.0")

        message = kilo.minimum_version_error()

        assert message is not None
        assert "requires Kilo 7.3.1 or newer" in message
        assert "npm install -g @kilocode/cli@7" in message

    def test_supported_version_needs_no_required_update(self, monkeypatch):
        monkeypatch.setattr(kilo, "agent_version", lambda _binary: "7.3.1")

        assert kilo.minimum_version_error() is None


class TestAuthPlugin:
    def test_calls_cross_platform_auth_token_helper_only_when_refreshing(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/opt/{command}")

        plugin = kilo.render_auth_plugin({"workspace": WS, "profile": "my profile"})

        assert (
            'const AUTH_COMMAND = ["/opt/ug", "auth-token", "--host", '
            f'"{WS}", "--profile", "my profile", "--force-refresh"]'
        ) in plugin
        assert "run(AUTH_COMMAND[0], AUTH_COMMAND.slice(1)" in plugin
        assert '"chat.headers"' not in plugin

    def test_installs_cached_refreshing_fetch_on_databricks_providers(self):
        plugin = kilo.render_auth_plugin({"workspace": WS})

        assert "config: async (config)" in plugin
        assert "options.fetch = databricksFetch" in plugin
        assert "expiresAt <= Date.now() + REFRESH_SKEW_MS" in plugin
        assert 'headers.set("Authorization", "Bearer " + token)' in plugin
        assert "if (response.status !== 401) return response" in plugin
        assert "return fetch(input, requestWithToken(input, init, accessToken))" in plugin

    def test_refresh_is_single_flighted(self):
        plugin = kilo.render_auth_plugin({"workspace": WS})

        assert "if (!refreshPromise)" in plugin
        assert "mintToken().finally(() => { refreshPromise = undefined })" in plugin


class TestRenderOverlay:
    def test_sets_model(self):
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), {})
        assert overlay["model"] == "claude-sonnet"

    def test_anthropic_provider_added_when_models_present(self):
        models = {"anthropic": ["claude-sonnet"], "gemini": []}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert "databricks-anthropic" in overlay["provider"]

    def test_gemini_provider_added_when_models_present(self):
        models = {"anthropic": [], "gemini": ["gemini-2"]}
        overlay, _ = kilo.render_overlay("gemini-2", "tok", _base_urls(), models)
        assert "databricks-google" in overlay["provider"]

    def test_oss_provider_added_when_models_present(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = kilo.render_overlay("system.ai.kimi-k2-7-code", "tok", _base_urls(), models)
        assert "databricks-oss" in overlay["provider"]

    def test_oss_provider_uses_ai_sdk_openai_package(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = kilo.render_overlay("system.ai.kimi-k2-7-code", "tok", _base_urls(), models)
        assert overlay["provider"]["databricks-oss"]["npm"] == "@ai-sdk/openai"

    def test_deepseek_uses_oss_provider(self):
        model = "system.ai.deepseek-v4-pro"

        overlay, _ = kilo.render_overlay(model, "tok", _base_urls(), {"oss": [model]})

        assert overlay["model"] == f"databricks-oss/{model}"
        assert model in overlay["provider"]["databricks-oss"]["models"]

    def test_both_providers_when_both_present(self):
        models = {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert "databricks-anthropic" in overlay["provider"]
        assert "databricks-google" in overlay["provider"]

    def test_no_provider_key_when_no_models(self):
        overlay, _ = kilo.render_overlay("model", "tok", _base_urls(), {})
        assert "provider" not in overlay

    def test_anthropic_base_url(self):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        options = overlay["provider"]["databricks-anthropic"]["options"]
        assert options["baseURL"] == f"{WS}/ai-gateway/anthropic/v1"

    def test_gemini_base_url(self):
        models = {"gemini": ["gemini-2"]}
        overlay, _ = kilo.render_overlay("gemini-2", "tok", _base_urls(), models)
        options = overlay["provider"]["databricks-google"]["options"]
        assert options["baseURL"] == f"{WS}/ai-gateway/gemini/v1beta"

    def test_oss_base_url(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = kilo.render_overlay("system.ai.kimi-k2-7-code", "tok", _base_urls(), models)
        options = overlay["provider"]["databricks-oss"]["options"]
        assert options["baseURL"] == f"{WS}/ai-gateway/mlflow/v1"

    def test_glm_gets_token_limits(self):
        models = {"oss": ["system.ai.glm-5-2"]}
        overlay, _ = kilo.render_overlay("system.ai.glm-5-2", "tok", _base_urls(), models)
        glm = overlay["provider"]["databricks-oss"]["models"]["system.ai.glm-5-2"]
        assert glm["limit"] == {"context": 200000, "output": 25000}

    def test_non_glm_oss_model_has_no_output_cap(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = kilo.render_overlay("system.ai.kimi-k2-7-code", "tok", _base_urls(), models)
        kimi = overlay["provider"]["databricks-oss"]["models"]["system.ai.kimi-k2-7-code"]
        assert "limit" not in kimi

    def test_token_in_api_key(self):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "mytoken", _base_urls(), models)
        assert overlay["provider"]["databricks-anthropic"]["options"]["apiKey"] == "mytoken"

    def test_authorization_header(self):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        headers = overlay["provider"]["databricks-anthropic"]["options"]["headers"]
        assert headers["Authorization"] == "Bearer tok"

    def test_anthropic_tool_streaming_disabled(self):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        model_entry = overlay["provider"]["databricks-anthropic"]["models"]["claude-sonnet"]
        assert model_entry["options"]["toolStreaming"] is False

    def test_user_agent_header_anthropic(self, monkeypatch):
        monkeypatch.setattr(kilo, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(kilo, "agent_version", lambda binary: "7.3.1")
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        model_headers = overlay["provider"]["databricks-anthropic"]["models"]["claude-sonnet"][
            "headers"
        ]
        assert model_headers["User-Agent"] == f"ucode/0.1.0 kilo/7.3.1 {client_platform()}"

    def test_user_agent_header_gemini(self, monkeypatch):
        monkeypatch.setattr(kilo, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(kilo, "agent_version", lambda binary: "7.3.1")
        models = {"gemini": ["gemini-2"]}
        overlay, _ = kilo.render_overlay("gemini-2", "tok", _base_urls(), models)
        model_headers = overlay["provider"]["databricks-google"]["models"]["gemini-2"]["headers"]
        assert model_headers["User-Agent"] == f"ucode/0.1.0 kilo/7.3.1 {client_platform()}"

    def test_provider_level_headers_only_authorization(self, monkeypatch):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        provider_headers = overlay["provider"]["databricks-anthropic"]["options"]["headers"]
        assert "User-Agent" not in provider_headers
        assert provider_headers["Authorization"] == "Bearer tok"

    def test_request_tags_header_added_per_model_when_env_set(self, monkeypatch):
        tags = '{"team":"infra","env":"prod"}'
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", tags)
        models = {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"], "oss": ["gpt-oss"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        for provider, model in (
            ("databricks-anthropic", "claude-sonnet"),
            ("databricks-google", "gemini-2"),
            ("databricks-oss", "gpt-oss"),
        ):
            model_headers = overlay["provider"][provider]["models"][model]["headers"]
            assert model_headers["Databricks-Ai-Gateway-Request-Tags"] == tags
        provider_headers = overlay["provider"]["databricks-anthropic"]["options"]["headers"]
        assert "Databricks-Ai-Gateway-Request-Tags" not in provider_headers

    def test_request_tags_header_absent_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        model_headers = overlay["provider"]["databricks-anthropic"]["models"]["claude-sonnet"][
            "headers"
        ]
        assert "Databricks-Ai-Gateway-Request-Tags" not in model_headers

    def test_managed_keys_include_model(self):
        _, keys = kilo.render_overlay("model", "tok", _base_urls(), {})
        assert ["model"] in keys

    def test_managed_keys_include_anthropic_provider(self):
        models = {"anthropic": ["claude-sonnet"]}
        _, keys = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert ["provider", "databricks-anthropic"] in keys

    def test_managed_keys_include_gemini_provider(self):
        models = {"gemini": ["gemini-2"]}
        _, keys = kilo.render_overlay("gemini-2", "tok", _base_urls(), models)
        assert ["provider", "databricks-google"] in keys

    def test_managed_keys_include_oss_provider(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        _, keys = kilo.render_overlay("system.ai.kimi-k2-7-code", "tok", _base_urls(), models)
        assert ["provider", "databricks-oss"] in keys

    def test_anthropic_models_listed(self):
        models = {"anthropic": ["claude-sonnet", "claude-haiku"]}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        provider_models = overlay["provider"]["databricks-anthropic"]["models"]
        assert "claude-sonnet" in provider_models
        assert "claude-haiku" in provider_models

    def test_prefixes_anthropic_model_with_provider_id(self):
        models = {"anthropic": ["claude-sonnet"], "gemini": []}
        overlay, _ = kilo.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert overlay["model"] == "databricks-anthropic/claude-sonnet"

    def test_prefixes_gemini_model_with_provider_id(self):
        models = {"anthropic": [], "gemini": ["gemini-2"]}
        overlay, _ = kilo.render_overlay("gemini-2", "tok", _base_urls(), models)
        assert overlay["model"] == "databricks-google/gemini-2"

    def test_prefixes_oss_model_with_provider_id(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = kilo.render_overlay("system.ai.kimi-k2-7-code", "tok", _base_urls(), models)
        assert overlay["model"] == "databricks-oss/system.ai.kimi-k2-7-code"


class TestMcpServerConfig:
    # ucode registers the `ucode mcp-proxy ...` bridge as a `local` (stdio) MCP
    # server; the proxy handles token refresh, so no URL/bearer header here.
    PROXY_ARGV = ["ucode", "mcp-proxy", "--url", f"{WS}/api/2.0/mcp/functions/system/ai"]

    def test_builds_local_server_entry_from_proxy_argv(self):
        entry = kilo.build_mcp_server_entry(self.PROXY_ARGV)

        assert entry == {
            "type": "local",
            "command": self.PROXY_ARGV,
            "enabled": True,
        }

    def test_writes_mcp_server_without_clobbering_existing_config(self, tmp_path, monkeypatch):
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "kilo.json"
        backup_file = tmp_path / "kilo-backup.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", config_file)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", backup_file)

        config_file.write_text(
            json.dumps(
                {
                    "model": "existing-model",
                    "mcp": {"old-server": {"type": "local", "command": ["old"]}},
                }
            ),
            encoding="utf-8",
        )

        removed = kilo.write_mcp_server_config("github", self.PROXY_ARGV)

        written = json.loads(config_file.read_text())
        assert removed is False
        assert written["model"] == "existing-model"
        assert written["mcp"]["old-server"] == {"type": "local", "command": ["old"]}
        assert written["mcp"]["github"] == {
            "type": "local",
            "command": self.PROXY_ARGV,
            "enabled": True,
        }

    def test_reports_replaced_mcp_server(self, tmp_path, monkeypatch):
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "kilo.json"
        backup_file = tmp_path / "kilo-backup.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", config_file)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", backup_file)

        config_file.write_text(json.dumps({"mcp": {"github": {"old": True}}}), encoding="utf-8")

        removed = kilo.write_mcp_server_config("github", self.PROXY_ARGV)

        assert removed is True
        written = json.loads(config_file.read_text())
        assert written["mcp"]["github"]["command"] == self.PROXY_ARGV

    def test_removes_mcp_server_without_clobbering_others(self, tmp_path, monkeypatch):

        config_file = tmp_path / "kilo.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", config_file)
        config_file.write_text(
            json.dumps(
                {
                    "model": "existing-model",
                    "mcp": {
                        "github": {"url": "old"},
                        "jira": {"url": "keep"},
                    },
                }
            ),
            encoding="utf-8",
        )

        removed = kilo.remove_mcp_server_config("github")

        written = json.loads(config_file.read_text())
        assert removed is True
        assert "github" not in written["mcp"]
        assert written["mcp"]["jira"] == {"url": "keep"}
        assert written["model"] == "existing-model"


class TestBuildRuntimeEnv:
    def test_sets_oauth_token_for_mcp(self):
        env = kilo.build_runtime_env("tok")

        assert env["OAUTH_TOKEN"] == "tok"

    def test_isolates_via_xdg_config_home(self):
        # Kilo isolates via XDG_CONFIG_HOME: it reads ONLY $XDG_CONFIG_HOME/kilo/
        # and ignores the user's real ~/.config/kilo. KILO_CONFIG merely merges on
        # top of the real config (not exclusive on 7.3.1), so it must not be set.
        env = kilo.build_runtime_env("tok")

        assert env["XDG_CONFIG_HOME"] == str(kilo.KILO_XDG_CONFIG_HOME)
        assert "KILO_CONFIG" not in env
        assert "KILO_CONFIG_DIR" not in env

    def test_config_path_lives_under_xdg_home(self):
        # The config dir Kilo reads is $XDG_CONFIG_HOME/kilo, and kilo.json sits in it.
        assert kilo.KILO_CONFIG_DIR == kilo.KILO_XDG_CONFIG_HOME / "kilo"
        assert kilo.KILO_CONFIG_PATH == kilo.KILO_CONFIG_DIR / "kilo.json"


class TestKiloDefaultModel:
    def test_prefers_anthropic(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]}}
        assert kilo.default_model(state) == "claude-sonnet"

    def test_falls_back_to_gemini(self):
        state = {"opencode_models": {"anthropic": [], "gemini": ["gemini-2"]}}
        assert kilo.default_model(state) == "gemini-2"

    def test_falls_back_to_oss(self):
        state = {
            "opencode_models": {
                "anthropic": [],
                "gemini": [],
                "oss": ["system.ai.kimi-k2-7-code"],
            }
        }
        assert kilo.default_model(state) == "system.ai.kimi-k2-7-code"

    def test_returns_none_when_empty(self):
        assert kilo.default_model({}) is None
        assert kilo.default_model({"opencode_models": {}}) is None

    def test_default_derives_from_bucketed_models(self):
        # Kilo has no `kilo_default_model` key and ignores `opencode_default_model`;
        # the default is the first bucketed model (anthropic > gemini > oss).
        state = {
            "opencode_default_model": "ignored-key",
            "opencode_models": {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]},
        }
        assert kilo.default_model(state) == "claude-sonnet"


class TestKiloValidateCmd:
    def test_starts_with_binary(self):
        cmd = kilo.validate_cmd("kilo")
        assert cmd[0] == "kilo"

    def test_uses_run_subcommand(self):
        cmd = kilo.validate_cmd("kilo")
        assert "run" in cmd

    def test_has_prompt(self):
        cmd = kilo.validate_cmd("kilo")
        assert len(cmd) > 2


class TestKiloLaunchModel:
    def test_resolves_configured_bare_and_native_selectors(self):
        state = {
            "opencode_models": {
                "anthropic": ["claude-sonnet"],
                "gemini": ["gemini-2"],
                "oss": ["system.ai.kimi-k2-7-code"],
            }
        }

        assert kilo.resolve_explicit_model("gemini-2", state) == "databricks-google/gemini-2"
        assert (
            kilo.resolve_explicit_model("openrouter/anthropic/claude-sonnet", state)
            == "openrouter/anthropic/claude-sonnet"
        )

    def test_rejects_unknown_and_mismatched_managed_selectors(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"]}}

        with pytest.raises(RuntimeError, match="not configured"):
            kilo.resolve_explicit_model("missing-model", state)
        with pytest.raises(RuntimeError, match="managed provider"):
            kilo.resolve_explicit_model("databricks-google/claude-sonnet", state)

    @pytest.mark.parametrize(
        ("model", "tool_args", "selector", "expected_args"),
        [
            (
                None,
                ["run", "prompt"],
                "databricks-anthropic/claude-sonnet",
                ["run", "prompt"],
            ),
            (
                "databricks-google/gemini-2",
                ["run", "--", "--model", "literal"],
                "databricks-google/gemini-2",
                ["run", "--model", "databricks-google/gemini-2", "--", "--model", "literal"],
            ),
            (
                "gemini-2",
                ["run", "prompt"],
                "databricks-google/gemini-2",
                ["run", "prompt", "--model", "databricks-google/gemini-2"],
            ),
            (
                "claude-sonnet",
                ["run", "--model", "databricks-google/gemini-2"],
                "databricks-google/gemini-2",
                ["run", "--model", "databricks-google/gemini-2"],
            ),
            (
                "openrouter/anthropic/claude-sonnet",
                ["run", "--model", "openrouter/anthropic/claude-sonnet"],
                "openrouter/anthropic/claude-sonnet",
                ["run", "--model", "openrouter/anthropic/claude-sonnet"],
            ),
        ],
    )
    def test_launch_preserves_selection_and_saved_defaults(
        self, tmp_path, monkeypatch, model, tool_args, selector, expected_args
    ):
        config_file = tmp_path / "kilo.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", config_file)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", tmp_path / "kilo-backup.json")
        state = {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]},
            "opencode_default_model": "claude-sonnet",
            "managed_configs": {},
        }
        original_state = deepcopy(state)
        original_args = list(tool_args)
        with (
            patch("ucode.agents.kilo.get_databricks_token", return_value="tok"),
            patch("ucode.agents.kilo.agent_version", return_value="7.3.1"),
            patch("ucode.agents.kilo.save_state"),
            patch("ucode.agents.kilo.subprocess_cross_os.popen") as popen,
        ):
            popen.return_value.wait.return_value = 7
            with pytest.raises(SystemExit) as exc_info:
                kilo.launch(state, tool_args, options=LaunchOptions(user_pinned_model=model))

        assert exc_info.value.code == 7
        assert json.loads(config_file.read_text())["model"] == selector
        assert popen.call_args.args[0] == ["kilo", *expected_args]
        assert tool_args == original_args
        assert state["opencode_models"] == original_state["opencode_models"]
        assert state["opencode_default_model"] == original_state["opencode_default_model"]

    def test_rejects_invalid_model_before_configure_and_process(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"]}}
        with (
            patch("ucode.agents.kilo._configure_launch") as configure,
            patch("ucode.agents.kilo.subprocess_cross_os.popen") as popen,
            pytest.raises(RuntimeError, match="not configured"),
        ):
            kilo.launch(
                state,
                ["run", "--model", "missing-model"],
                options=LaunchOptions(),
            )

        configure.assert_not_called()
        popen.assert_not_called()


class TestLaunchHeaders:
    """`ug --header` / UG_HEADERS reach Kilo's model requests through its inline config."""

    @staticmethod
    def _launch(
        tmp_path, monkeypatch, gemini_models: tuple[str, ...] = ("gemini-2",)
    ) -> tuple[dict[str, str], str]:
        config_file = tmp_path / "kilo.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", config_file)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", tmp_path / "kilo-backup.json")
        state = {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["claude-sonnet"], "gemini": list(gemini_models)},
            "managed_configs": {},
        }
        with (
            patch("ucode.agents.kilo.get_databricks_token", return_value="tok"),
            patch("ucode.agents.kilo.agent_version", return_value="7.3.1"),
            patch("ucode.agents.kilo.save_state"),
            patch("ucode.agents.kilo.subprocess_cross_os.popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            with pytest.raises(SystemExit):
                kilo.launch(state, ["run", "prompt"], options=LaunchOptions())
        return popen.call_args.kwargs["env"], config_file.read_text(encoding="utf-8")

    def test_launch_adds_ug_headers_to_each_provider_without_writing_the_config(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)
        monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
        monkeypatch.setenv(
            "UG_HEADERS",
            "x-databricks-traffic-id: testenv://liteswap/a\nuser-agent: mine\nauthorization: x",
        )

        env, written = self._launch(tmp_path, monkeypatch)

        # The headers ug already sends, on a provider or its models, keep their values.
        added = {"x-databricks-traffic-id": "testenv://liteswap/a"}
        assert json.loads(env["KILO_CONFIG_CONTENT"]) == {
            "provider": {
                "databricks-anthropic": {"options": {"headers": added}},
                "databricks-google": {"options": {"headers": added}},
            }
        }
        assert "OPENCODE_CONFIG_CONTENT" not in env
        assert "testenv://liteswap/a" not in written
        assert "mine" not in written

    def test_launch_without_ug_headers_leaves_the_environment_alone(self, tmp_path, monkeypatch):
        monkeypatch.delenv("UG_HEADERS", raising=False)
        monkeypatch.setenv("KILO_CONFIG_CONTENT", '{"theme": "mine"}')

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["KILO_CONFIG_CONTENT"] == '{"theme": "mine"}'

    def test_launch_leaves_the_inline_config_alone_when_it_sets_every_header(
        self, tmp_path, monkeypatch
    ):
        own = json.dumps(
            {
                "provider": {
                    provider: {"options": {"headers": {"x-team": "own"}}}
                    for provider in ("databricks-anthropic", "databricks-google")
                }
            }
        )
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng")
        monkeypatch.setenv("KILO_CONFIG_CONTENT", own)

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["KILO_CONFIG_CONTENT"] == own

    def test_launch_keeps_the_users_own_inline_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng\nX-New: 1")
        monkeypatch.setenv(
            "KILO_CONFIG_CONTENT",
            '{"theme": "mine", "provider": {"databricks-google": '
            '{"options": {"headers": {"x-team": "own"}}}}}',
        )

        env, _ = self._launch(tmp_path, monkeypatch)

        inline = json.loads(env["KILO_CONFIG_CONTENT"])
        assert inline["theme"] == "mine"
        assert inline["provider"]["databricks-anthropic"]["options"]["headers"] == {
            "X-Team": "eng",
            "X-New": "1",
        }
        # The user's `x-team` wins over `X-Team` in any case, so only one of them is sent.
        assert inline["provider"]["databricks-google"]["options"]["headers"] == {
            "X-New": "1",
            "x-team": "own",
        }

    def test_one_models_own_header_leaves_the_launch_value_for_its_siblings(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng\nX-New: 1")
        monkeypatch.setenv(
            "KILO_CONFIG_CONTENT",
            json.dumps(
                {
                    "provider": {
                        "databricks-google": {
                            "models": {"gemini-2": {"headers": {"x-team": "own"}}}
                        }
                    }
                }
            ),
        )

        env, _ = self._launch(tmp_path, monkeypatch, gemini_models=("gemini-2", "gemini-3"))

        google = json.loads(env["KILO_CONFIG_CONTENT"])["provider"]["databricks-google"]
        assert google["options"]["headers"] == {"X-New": "1"}
        assert google["models"] == {
            "gemini-2": {"headers": {"x-team": "own"}},
            "gemini-3": {"headers": {"X-Team": "eng"}},
        }

    @pytest.mark.parametrize(
        ("own", "child_headers", "expected"),
        [
            # A nested launch's own `--header` value wins over the one its parent added.
            (None, "X-Team: child", {"X-Team": "child"}),
            ('{"theme": "mine"}', "X-Team: child", {"X-Team": "child"}),
            # Without UG_HEADERS, the parent's headers go and the user's own value is back.
            (None, None, None),
            ('{"theme": "mine"}', None, None),
        ],
    )
    def test_a_nested_launch_starts_again_from_the_users_own_inline_config(
        self, tmp_path, monkeypatch, own, child_headers, expected
    ):
        if own is None:
            monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)
        else:
            monkeypatch.setenv("KILO_CONFIG_CONTENT", own)
        monkeypatch.setenv("UG_HEADERS", "X-Team: parent\nX-Parent: 1")
        parent, _ = self._launch(tmp_path, monkeypatch)
        # The nested launch runs inside the parent's session, so it inherits its environment.
        for name, value in parent.items():
            monkeypatch.setenv(name, value)
        if child_headers is None:
            monkeypatch.delenv("UG_HEADERS")
        else:
            monkeypatch.setenv("UG_HEADERS", child_headers)

        child, _ = self._launch(tmp_path, monkeypatch)

        if expected is None:
            assert child.get("KILO_CONFIG_CONTENT") == own
            assert "UG_SET_KILO_CONFIG_CONTENT" not in child
            return
        inline = json.loads(child["KILO_CONFIG_CONTENT"])
        for provider in ("databricks-anthropic", "databricks-google"):
            assert inline["provider"][provider]["options"]["headers"] == expected
        assert inline.get("theme") == (None if own is None else "mine")

    def test_an_inline_config_the_user_changed_since_is_their_own(self, tmp_path, monkeypatch):
        monkeypatch.delenv("KILO_CONFIG_CONTENT", raising=False)
        monkeypatch.setenv("UG_HEADERS", "X-Team: parent")
        parent, _ = self._launch(tmp_path, monkeypatch)
        for name, value in parent.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("KILO_CONFIG_CONTENT", '{"theme": "later"}')
        monkeypatch.delenv("UG_HEADERS")

        child, _ = self._launch(tmp_path, monkeypatch)

        assert child["KILO_CONFIG_CONTENT"] == '{"theme": "later"}'

    def test_a_launch_leaves_another_agents_inline_config_and_record_alone(
        self, tmp_path, monkeypatch
    ):
        # OpenCode nested in Kilo must leave Kilo's record for a Kilo launch inside it.
        opencode_record = json.dumps({"set": '{"opencode": 1}', "user": None})
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng")
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"opencode": 1}')
        monkeypatch.setenv("UG_SET_OPENCODE_CONFIG_CONTENT", opencode_record)

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["OPENCODE_CONFIG_CONTENT"] == '{"opencode": 1}'
        assert env["UG_SET_OPENCODE_CONFIG_CONTENT"] == opencode_record
        assert "UG_SET_KILO_CONFIG_CONTENT" in env

    def test_an_unreadable_inline_config_is_left_alone_with_a_warning(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setenv("UG_HEADERS", "X-Team: secret-value")
        monkeypatch.setenv("KILO_CONFIG_CONTENT", "{not json")

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["KILO_CONFIG_CONTENT"] == "{not json"
        err = capsys.readouterr().err
        assert "Kilo won't send your `ug --header` / UG_HEADERS headers" in err
        assert "secret-value" not in err


class TestWriteToolConfigStaleProviderCleanup:
    def test_stale_providers_removed_before_merge(self, tmp_path, monkeypatch):
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "kilo.json"
        backup_file = tmp_path / "kilo-backup.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", config_file)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", backup_file)

        stale = {
            "provider": {
                "databricks-anthropic": {"old": True},
                "databricks-google": {"old": True},
                "other-provider": {"keep": True},
            }
        }
        config_file.write_text(json.dumps(stale), encoding="utf-8")

        state = {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["claude-sonnet"]},
            "managed_configs": {},
        }

        with (
            patch("ucode.agents.kilo.get_databricks_token", return_value="tok"),
            patch("ucode.agents.kilo.save_state"),
        ):
            kilo.write_tool_config(state, "claude-sonnet", token="tok")

        written = json.loads(config_file.read_text())
        providers = written.get("provider", {})
        # stale entry is replaced with new data, not kept as-is
        assert providers.get("databricks-anthropic") != {"old": True}
        # unmanaged provider entry survives
        assert providers.get("other-provider") == {"keep": True}
        plugin = config_file.parent / "plugin" / kilo.KILO_AUTH_PLUGIN_PATH.name
        assert plugin.exists()
        assert "options.fetch = databricksFetch" in plugin.read_text()

    def test_config_written_with_correct_model(self, tmp_path, monkeypatch):
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "kilo.json"
        backup_file = tmp_path / "kilo-backup.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", config_file)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", backup_file)

        state = {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["claude-sonnet"]},
            "managed_configs": {},
        }

        with (
            patch("ucode.agents.kilo.get_databricks_token", return_value="tok"),
            patch("ucode.agents.kilo.save_state"),
        ):
            kilo.write_tool_config(state, "claude-sonnet", token="tok")

        written = json.loads(config_file.read_text())
        assert written["model"] == "databricks-anthropic/claude-sonnet"


class TestWriteUserMcpServers:
    def test_batched_add_remove_preserves_other_keys(self, tmp_path, monkeypatch):
        path = tmp_path / "kilo.json"
        path.write_text(
            json.dumps({"provider": {"p": 1}, "mcp": {"mine": {"type": "local"}, "gone": {}}})
        )
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", path)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", tmp_path / "backup.json")

        kilo.write_user_mcp_servers(
            {"svc": kilo.build_mcp_server_entry(["ug", "mcp-proxy", "u"])}, {"gone"}
        )

        doc = json.loads(path.read_text())
        assert doc["provider"] == {"p": 1}
        assert "gone" not in doc["mcp"]
        assert doc["mcp"]["mine"] == {"type": "local"}
        assert doc["mcp"]["svc"]["command"] == ["ug", "mcp-proxy", "u"]


SERVICE = "main.default.models"


def _provider_models(start: str) -> ProviderModels:
    return ProviderModels(
        service=SERVICE,
        messages=("us.anthropic.claude-sonnet-5-5",),
        responses=("us.openai.gpt-5.6-terra",),
        chat=("deepseek.v3.2", "zai.glm-5"),
        start=start,
        base_urls={
            "messages": f"{WS}/ai-gateway/anthropic",
            "responses": f"{WS}/ai-gateway/openai/v1",
            "chat": f"{WS}/ai-gateway/openai/v1",
            "gemini": f"{WS}/ai-gateway/gemini/v1beta",
        },
        headers={"Databricks-Model-Provider-Service": SERVICE},
    )


class TestProviderLaunch:
    """`ug kilo --provider`: Kilo offers only the models of a Model Provider Service."""

    @pytest.fixture
    def config_file(self, tmp_path, monkeypatch):
        path = tmp_path / "kilo.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", path)
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", tmp_path / "kilo-backup.json")
        monkeypatch.setattr(kilo, "get_databricks_token", lambda *_a: "tok")
        monkeypatch.setattr(kilo, "agent_version", lambda _binary: "7.3.1")
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
        return path

    @pytest.fixture
    def saved(self, monkeypatch):
        states: list[dict] = []
        monkeypatch.setattr(kilo, "save_state", states.append)
        return states

    @staticmethod
    def state() -> dict:
        return {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["system.ai.claude-sonnet-5-5"]},
            "managed_configs": {},
        }

    def launch(self, tool_args: list[str], options: LaunchOptions) -> list[str]:
        """Launch Kilo and return the arguments it was started with."""
        # Starting the real Kilo would open its UI and call the gateway.
        with patch("ucode.agents.kilo.subprocess_cross_os.popen") as popen:
            popen.return_value.wait.return_value = 0
            with pytest.raises(SystemExit):
                kilo.launch(self.state(), tool_args, options=options)
        return popen.call_args.args[0][1:]

    def test_a_provider_launch_writes_only_the_services_models(self, config_file, saved):
        # The packages and URLs of each entry are checked in test_opencode_family_overlay.py.
        self.launch([], LaunchOptions(provider_models=_provider_models("zai.glm-5")))

        config = json.loads(config_file.read_text())
        assert config["model"] == "databricks-oss/zai.glm-5"
        assert {name: sorted(block["models"]) for name, block in config["provider"].items()} == {
            "databricks-anthropic": ["us.anthropic.claude-sonnet-5-5"],
            "databricks-openai": ["us.openai.gpt-5.6-terra"],
            "databricks-oss": ["deepseek.v3.2", "zai.glm-5"],
        }
        for block in config["provider"].values():
            assert block["options"]["headers"]["Databricks-Model-Provider-Service"] == SERVICE

    @pytest.mark.parametrize(
        "requested,tool_args,expected_args",
        [
            (None, ["run", "hi"], ["run", "hi"]),
            (
                "zai.glm-5",
                ["run", "hi"],
                ["run", "hi", "--model", "databricks-oss/zai.glm-5"],
            ),
            (
                "zai.glm-5",
                ["run", "--model", "zai.glm-5", "hi", "--", "--model", "literal"],
                ["run", "hi", "--model", "databricks-oss/zai.glm-5", "--", "--model", "literal"],
            ),
            (
                "zai.glm-5",
                ["run", "-m=zai.glm-5", "hi"],
                ["run", "hi", "--model", "databricks-oss/zai.glm-5"],
            ),
        ],
    )
    def test_kilo_gets_the_full_name_of_a_requested_model(
        self, config_file, saved, requested, tool_args, expected_args
    ):
        options = LaunchOptions(
            user_pinned_model=requested, provider_models=_provider_models("zai.glm-5")
        )

        assert self.launch(tool_args, options) == expected_args

    def test_a_vertex_launch_starts_on_the_gemini_provider(self, config_file, saved):
        models = ProviderModels(
            service=SERVICE,
            messages=(),
            responses=(),
            chat=(),
            gemini=("gemini-3.8-flash",),
            start="gemini-3.8-flash",
            base_urls=_provider_models("zai.glm-5").base_urls,
            headers={"Databricks-Model-Provider-Service": SERVICE},
        )

        args = self.launch(["run", "hi"], LaunchOptions(provider_models=models))

        config = json.loads(config_file.read_text())
        assert config["model"] == "databricks-google/gemini-3.8-flash"
        assert list(config["provider"]) == ["databricks-google"]
        assert args == ["run", "hi"]

    def test_the_next_launch_without_a_provider_writes_the_usual_config(self, config_file, saved):
        self.launch([], LaunchOptions())
        usual = json.loads(config_file.read_text())

        self.launch([], LaunchOptions(provider_models=_provider_models("deepseek.v3.2")))
        assert json.loads(config_file.read_text()) != usual
        assert all(SERVICE not in json.dumps(state) for state in saved)
        assert saved[-1]["opencode_models"] == self.state()["opencode_models"]

        self.launch([], LaunchOptions())
        assert json.loads(config_file.read_text()) == usual

    def test_a_machine_wide_allow_list_that_hides_the_model_stops_the_launch(
        self, config_file, saved
    ):
        machine_file = managed_files.kilo_system_config_path()
        assert machine_file is not None
        machine_file.parent.mkdir(parents=True)
        machine_file.write_text(
            json.dumps({"provider": {"databricks-oss": {"whitelist": ["zai.glm-5"]}}})
        )

        with pytest.raises(RuntimeError) as error:
            kilo.launch(
                self.state(),
                [],
                options=LaunchOptions(provider_models=_provider_models("deepseek.v3.2")),
            )
        assert "deepseek.v3.2" in str(error.value)
        assert str(machine_file) in str(error.value)
        assert not config_file.exists()

        self.launch([], LaunchOptions(provider_models=_provider_models("zai.glm-5")))
        assert json.loads(config_file.read_text())["model"] == "databricks-oss/zai.glm-5"
