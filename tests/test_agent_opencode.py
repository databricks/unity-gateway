"""Tests for agents/opencode.py."""

from __future__ import annotations

import json
import os
import subprocess
import time
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.conftest import metric_observations, write_fake_executable
from ucode import managed_files
from ucode.agents import opencode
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


class TestOpencodeSpec:
    def test_binary(self):
        assert opencode.SPEC["binary"] == "opencode"

    def test_package(self):
        assert opencode.SPEC["package"] == "opencode-ai@1"

    def test_display(self):
        assert opencode.SPEC["display"] == "OpenCode"

    def test_config_path_is_under_ucode_xdg_home(self):
        assert opencode.SPEC["config_path"] == (
            opencode.OPENCODE_XDG_CONFIG_HOME / "opencode" / "opencode.json"
        )

    def test_requires_version_with_custom_provider_fetch(self, monkeypatch):
        monkeypatch.setattr(opencode, "agent_version", lambda _binary: "1.0.219")

        message = opencode.minimum_version_error()

        assert message is not None
        assert "requires OpenCode 1.0.220 or newer" in message
        assert "npm install -g opencode-ai@1" in message

    def test_supported_version_needs_no_required_update(self, monkeypatch):
        monkeypatch.setattr(opencode, "agent_version", lambda _binary: "1.0.220")

        assert opencode.minimum_version_error() is None


class TestAuthPlugin:
    def test_calls_cross_platform_auth_token_helper_only_when_refreshing(self, monkeypatch):
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/opt/{command}")

        plugin = opencode.render_auth_plugin({"workspace": WS, "profile": "my profile"})

        assert (
            'const AUTH_COMMAND = ["/opt/ug", "auth-token", "--host", '
            f'"{WS}", "--profile", "my profile", "--force-refresh"]'
        ) in plugin
        assert "run(AUTH_COMMAND[0], AUTH_COMMAND.slice(1)" in plugin
        assert '"chat.headers"' not in plugin

    def test_installs_cached_refreshing_fetch_on_databricks_providers(self):
        plugin = opencode.render_auth_plugin({"workspace": WS})

        assert "config: async (config)" in plugin
        assert "options.fetch = databricksFetch" in plugin
        assert "expiresAt <= Date.now() + REFRESH_SKEW_MS" in plugin
        assert 'headers.set("Authorization", "Bearer " + token)' in plugin
        assert "if (response.status !== 401) return response" in plugin
        assert "return fetch(input, requestWithToken(input, init, accessToken))" in plugin

    def test_refresh_is_single_flighted(self):
        plugin = opencode.render_auth_plugin({"workspace": WS})

        assert "if (!refreshPromise)" in plugin
        assert "mintToken().finally(() => { refreshPromise = undefined })" in plugin

    def test_opencode_2_plugin_uses_default_definition_and_session_hooks(self):
        plugin = opencode.render_auth_plugin({"workspace": WS}, v2=True)

        assert "export default {" in plugin
        assert 'id: "ucode.databricks-auth"' in plugin
        assert "UcodeDatabricksAuth" not in plugin
        assert "options.fetch" not in plugin
        assert 'ctx.session.hook("http.request"' in plugin
        assert "expiresAt <= Date.now() + REFRESH_SKEW_MS" in plugin
        assert 'event.request.headers.set("Authorization", "Bearer " + accessToken)' in plugin
        assert 'ctx.session.hook("retry"' in plugin
        assert "event.error.status !== 401 || event.attempt > 2" in plugin
        assert "event.decision = { retry: true, delay: 0 }" in plugin
        assert "}, { providerID })" in plugin

    def test_opencode_2_retry_refreshes_only_a_rejected_current_token(self):
        plugin = opencode.render_auth_plugin({"workspace": WS}, v2=True)

        assert 'ctx.session.hook("http.response"' in plugin
        assert "if (event.response.status === 401)" in plugin
        assert 'rejectedAuthorization = event.request.headers.get("Authorization")' in plugin
        assert (
            'if (rejectedAuthorization === "Bearer " + accessToken) await refreshToken()' in plugin
        )

    @pytest.mark.parametrize(
        ("installed", "entrypoint"),
        [
            ("1.0.220", "export const UcodeDatabricksAuth"),
            ("2.0.14", "export default {"),
            ("unknown", "export const UcodeDatabricksAuth"),
        ],
    )
    def test_writes_plugin_for_installed_opencode_major(
        self, tmp_path, monkeypatch, installed, entrypoint
    ):
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", tmp_path / "opencode.json")
        monkeypatch.setattr(opencode, "agent_version", lambda _binary: installed)

        opencode.write_auth_plugin({"workspace": WS})

        plugin = (tmp_path / "plugin" / opencode.OPENCODE_AUTH_PLUGIN_PATH.name).read_text()
        assert entrypoint in plugin


class TestInstallPluginPackage:
    """ug shows a spinner while OpenCode installs its package, before its screen hides the wait."""

    @pytest.fixture
    def folder(self, tmp_path, monkeypatch):
        folder = tmp_path / "opencode"
        folder.mkdir()
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", folder / "opencode.json")
        monkeypatch.setattr(opencode, "_INSTALL_FAILED_PATH", tmp_path / "failed")
        monkeypatch.setattr(opencode, "_in_terminal", lambda: True)
        return folder

    @staticmethod
    def _installs(folder, monkeypatch, error=None):
        calls = []

        def load_config(env):
            calls.append(env)
            if error:
                raise error
            (folder / "node_modules").mkdir()
            (folder / "package-lock.json").write_text("{}")

        monkeypatch.setattr(opencode, "_load_config_in_opencode", load_config)
        return calls

    def test_installs_only_while_the_package_is_missing(self, folder, monkeypatch):
        calls = self._installs(folder, monkeypatch)

        opencode.install_plugin_package({"A": "b"}, [])
        opencode.install_plugin_package({"A": "b"}, [])

        assert calls == [{"A": "b"}]

    def test_the_config_is_never_printed_because_it_holds_the_token(self):
        with patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen:
            popen.return_value.wait.return_value = 0
            opencode._load_config_in_opencode({"A": "b"})

        assert popen.call_args.args == (["opencode", "debug", "config"],)
        kwargs = popen.call_args.kwargs
        assert kwargs["env"] == {"A": "b"}
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL

    def test_a_timeout_leaves_the_install_to_finish(self, tmp_path, monkeypatch):
        # Killing it would leave OpenCode's install lock behind and hold up the launch.
        finished = tmp_path / "finished"
        binary = write_fake_executable(
            tmp_path, "opencode", f"import time\ntime.sleep(2)\nPath({str(finished)!r}).touch()\n"
        )
        monkeypatch.setitem(opencode.SPEC, "binary", binary)
        monkeypatch.setattr(opencode, "_PLUGIN_INSTALL_TIMEOUT_SECONDS", 0.1)

        with pytest.raises(subprocess.TimeoutExpired):
            opencode._load_config_in_opencode(dict(os.environ))

        assert not finished.exists()
        deadline = time.monotonic() + 20
        while not finished.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert finished.exists()

    @pytest.mark.parametrize(
        "error",
        [
            subprocess.TimeoutExpired("opencode", 1),
            subprocess.CalledProcessError(1, "opencode"),
            FileNotFoundError(),
        ],
    )
    def test_a_failure_is_not_raised_or_repeated(self, folder, monkeypatch, error):
        calls = self._installs(folder, monkeypatch, error)

        opencode.install_plugin_package({}, [])
        opencode.install_plugin_package({}, [])

        assert len(calls) == 1

    def test_a_failed_install_is_retried_after_a_day_and_success_clears_it(
        self, folder, monkeypatch
    ):
        failed = opencode._INSTALL_FAILED_PATH
        failed.touch()
        calls = self._installs(folder, monkeypatch)

        opencode.install_plugin_package({}, [])
        assert calls == []

        day_ago = time.time() - opencode._INSTALL_RETRY_SECONDS - 1
        os.utime(failed, (day_ago, day_ago))
        opencode.install_plugin_package({}, [])
        assert len(calls) == 1
        assert not failed.exists()

    def test_an_exit_without_the_package_counts_as_a_reported_failure(
        self, folder, monkeypatch, metrics_recorder
    ):
        monkeypatch.setattr(opencode, "_load_config_in_opencode", lambda env: None)

        opencode.install_plugin_package({}, [])

        assert opencode._INSTALL_FAILED_PATH.exists()
        [(duration, labels)] = metric_observations(
            metrics_recorder, opencode.metrics.DEPENDENCY_INSTALL_DURATION_MS
        )
        assert duration >= 0
        # Not `opencode`, which is the install of OpenCode itself.
        assert labels["dependency"] == "opencode_plugin"
        [(_, error)] = metric_observations(metrics_recorder, opencode.metrics.UG_CLI_ERROR)
        assert error["operation"] == opencode.metrics.DEPENDENCY_INSTALL_OPERATION
        assert error["continued_with_fallback"] is True

    def test_ctrl_c_stops_the_launch_and_the_next_one_tries_again(self, folder, monkeypatch):
        calls = self._installs(folder, monkeypatch, KeyboardInterrupt())

        for _ in range(2):
            with pytest.raises(KeyboardInterrupt):
                opencode.install_plugin_package({}, [])

        assert len(calls) == 2

    @pytest.mark.parametrize("tool_args", [["--help"], ["run", "--version"]])
    def test_help_and_version_go_straight_to_opencode(self, folder, monkeypatch, tool_args):
        calls = self._installs(folder, monkeypatch)

        opencode.install_plugin_package({}, tool_args)

        assert calls == []

    @pytest.mark.parametrize("redirected", ["stdin", "stdout"])
    def test_one_redirected_stream_is_enough_to_skip_the_spinner(self, redirected):
        streams = {name: SimpleNamespace(isatty=lambda: True) for name in ("stdin", "stdout")}
        with patch.object(opencode, "sys", SimpleNamespace(**streams)):
            assert opencode._in_terminal()
            setattr(opencode.sys, redirected, SimpleNamespace(isatty=lambda: False))
            assert not opencode._in_terminal()


class TestRenderOverlay:
    def test_sets_model(self):
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), {})
        assert overlay["model"] == "claude-sonnet"

    def test_anthropic_provider_added_when_models_present(self):
        models = {"anthropic": ["claude-sonnet"], "gemini": []}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert "databricks-anthropic" in overlay["provider"]

    def test_gemini_provider_added_when_models_present(self):
        models = {"anthropic": [], "gemini": ["gemini-2"]}
        overlay, _ = opencode.render_overlay("gemini-2", "tok", _base_urls(), models)
        assert "databricks-google" in overlay["provider"]

    def test_oss_provider_added_when_models_present(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = opencode.render_overlay(
            "system.ai.kimi-k2-7-code", "tok", _base_urls(), models
        )
        assert "databricks-oss" in overlay["provider"]

    def test_oss_provider_uses_ai_sdk_openai_package(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = opencode.render_overlay(
            "system.ai.kimi-k2-7-code", "tok", _base_urls(), models
        )
        assert overlay["provider"]["databricks-oss"]["npm"] == "@ai-sdk/openai"

    def test_deepseek_uses_oss_provider(self):
        model = "system.ai.deepseek-v4-pro"

        overlay, _ = opencode.render_overlay(model, "tok", _base_urls(), {"oss": [model]})

        assert overlay["model"] == f"databricks-oss/{model}"
        assert model in overlay["provider"]["databricks-oss"]["models"]

    def test_both_providers_when_both_present(self):
        models = {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert "databricks-anthropic" in overlay["provider"]
        assert "databricks-google" in overlay["provider"]

    def test_no_provider_key_when_no_models(self):
        overlay, _ = opencode.render_overlay("model", "tok", _base_urls(), {})
        assert "provider" not in overlay

    def test_anthropic_base_url(self):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        options = overlay["provider"]["databricks-anthropic"]["options"]
        assert options["baseURL"] == f"{WS}/ai-gateway/anthropic/v1"

    def test_gemini_base_url(self):
        models = {"gemini": ["gemini-2"]}
        overlay, _ = opencode.render_overlay("gemini-2", "tok", _base_urls(), models)
        options = overlay["provider"]["databricks-google"]["options"]
        assert options["baseURL"] == f"{WS}/ai-gateway/gemini/v1beta"

    def test_oss_base_url(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = opencode.render_overlay(
            "system.ai.kimi-k2-7-code", "tok", _base_urls(), models
        )
        options = overlay["provider"]["databricks-oss"]["options"]
        assert options["baseURL"] == f"{WS}/ai-gateway/mlflow/v1"

    def test_glm_gets_token_limits(self):
        models = {"oss": ["system.ai.glm-5-2"]}
        overlay, _ = opencode.render_overlay("system.ai.glm-5-2", "tok", _base_urls(), models)
        glm = overlay["provider"]["databricks-oss"]["models"]["system.ai.glm-5-2"]
        # OpenCode's schema requires both context and output on `limit`.
        assert glm["limit"] == {"context": 200000, "output": 25000}

    def test_non_glm_oss_model_has_no_output_cap(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = opencode.render_overlay(
            "system.ai.kimi-k2-7-code", "tok", _base_urls(), models
        )
        kimi = overlay["provider"]["databricks-oss"]["models"]["system.ai.kimi-k2-7-code"]
        assert "limit" not in kimi

    def test_token_in_api_key(self):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "mytoken", _base_urls(), models)
        assert overlay["provider"]["databricks-anthropic"]["options"]["apiKey"] == "mytoken"

    def test_authorization_header(self):
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        headers = overlay["provider"]["databricks-anthropic"]["options"]["headers"]
        assert headers["Authorization"] == "Bearer tok"

    def test_anthropic_tool_streaming_disabled(self):
        # @ai-sdk/anthropic injects `eager_input_streaming: true` on tool defs,
        # which the Databricks gateway rejects. opencode's auto-disable skips
        # Claude models, so we opt out per-model. The setting must live in
        # `models.<m>.options` — per-call providerOptions — not provider options.
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        model_entry = overlay["provider"]["databricks-anthropic"]["models"]["claude-sonnet"]
        assert model_entry["options"]["toolStreaming"] is False

    def test_user_agent_header_anthropic(self, monkeypatch):
        # UA must live at the per-model level — OpenCode clobbers
        # provider-level `headers["User-Agent"]` in session/llm.ts.
        monkeypatch.setattr(opencode, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(opencode, "agent_version", lambda binary: "0.74.0")
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        model_headers = overlay["provider"]["databricks-anthropic"]["models"]["claude-sonnet"][
            "headers"
        ]
        assert model_headers["User-Agent"] == f"ucode/0.1.0 opencode/0.74.0 {client_platform()}"

    def test_user_agent_header_gemini(self, monkeypatch):
        monkeypatch.setattr(opencode, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(opencode, "agent_version", lambda binary: "0.74.0")
        models = {"gemini": ["gemini-2"]}
        overlay, _ = opencode.render_overlay("gemini-2", "tok", _base_urls(), models)
        model_headers = overlay["provider"]["databricks-google"]["models"]["gemini-2"]["headers"]
        assert model_headers["User-Agent"] == f"ucode/0.1.0 opencode/0.74.0 {client_platform()}"

    def test_provider_level_headers_only_authorization(self, monkeypatch):
        # Sanity: provider-level headers should NOT include User-Agent (since
        # it's clobbered there) — only Authorization.
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        provider_headers = overlay["provider"]["databricks-anthropic"]["options"]["headers"]
        assert "User-Agent" not in provider_headers
        assert provider_headers["Authorization"] == "Bearer tok"

    def test_request_tags_header_added_per_model_when_env_set(self, monkeypatch):
        # Like the UA, request tags ride at the per-model level so they survive
        # OpenCode's provider-level header clobber.
        tags = '{"team":"infra","env":"prod"}'
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", tags)
        models = {"anthropic": ["claude-sonnet"], "oss": ["gpt-oss"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        for provider, model in (
            ("databricks-anthropic", "claude-sonnet"),
            ("databricks-oss", "gpt-oss"),
        ):
            model_headers = overlay["provider"][provider]["models"][model]["headers"]
            assert model_headers["Databricks-Ai-Gateway-Request-Tags"] == tags

    def test_request_tags_header_absent_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        models = {"anthropic": ["claude-sonnet"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        model_headers = overlay["provider"]["databricks-anthropic"]["models"]["claude-sonnet"][
            "headers"
        ]
        assert "Databricks-Ai-Gateway-Request-Tags" not in model_headers

    def test_managed_keys_include_model(self):
        _, keys = opencode.render_overlay("model", "tok", _base_urls(), {})
        assert ["model"] in keys

    def test_managed_keys_include_anthropic_provider(self):
        models = {"anthropic": ["claude-sonnet"]}
        _, keys = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert ["provider", "databricks-anthropic"] in keys

    def test_managed_keys_include_gemini_provider(self):
        models = {"gemini": ["gemini-2"]}
        _, keys = opencode.render_overlay("gemini-2", "tok", _base_urls(), models)
        assert ["provider", "databricks-google"] in keys

    def test_managed_keys_include_oss_provider(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        _, keys = opencode.render_overlay("system.ai.kimi-k2-7-code", "tok", _base_urls(), models)
        assert ["provider", "databricks-oss"] in keys

    def test_anthropic_models_listed(self):
        models = {"anthropic": ["claude-sonnet", "claude-haiku"]}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        provider_models = overlay["provider"]["databricks-anthropic"]["models"]
        assert "claude-sonnet" in provider_models
        assert "claude-haiku" in provider_models

    def test_prefixes_anthropic_model_with_provider_id(self):
        models = {"anthropic": ["claude-sonnet"], "gemini": []}
        overlay, _ = opencode.render_overlay("claude-sonnet", "tok", _base_urls(), models)
        assert overlay["model"] == "databricks-anthropic/claude-sonnet"

    def test_prefixes_gemini_model_with_provider_id(self):
        models = {"anthropic": [], "gemini": ["gemini-2"]}
        overlay, _ = opencode.render_overlay("gemini-2", "tok", _base_urls(), models)
        assert overlay["model"] == "databricks-google/gemini-2"

    def test_prefixes_oss_model_with_provider_id(self):
        models = {"oss": ["system.ai.kimi-k2-7-code"]}
        overlay, _ = opencode.render_overlay(
            "system.ai.kimi-k2-7-code", "tok", _base_urls(), models
        )
        assert overlay["model"] == "databricks-oss/system.ai.kimi-k2-7-code"


class TestMcpServerConfig:
    # ucode registers the `ucode mcp-proxy ...` bridge as a `local` (stdio) MCP
    # server; the proxy handles token refresh, so no URL/bearer header here.
    PROXY_ARGV = ["ucode", "mcp-proxy", "--url", f"{WS}/api/2.0/mcp/functions/system/ai"]

    def test_builds_local_server_entry_from_proxy_argv(self):
        entry = opencode.build_mcp_server_entry(self.PROXY_ARGV)

        assert entry == {
            "type": "local",
            "command": self.PROXY_ARGV,
            "enabled": True,
        }

    def test_writes_mcp_server_without_clobbering_existing_config(self, tmp_path, monkeypatch):
        import ucode.agents.opencode as oc_mod
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "opencode.json"
        backup_file = tmp_path / "opencode-backup.json"
        monkeypatch.setattr(oc_mod, "OPENCODE_CONFIG_PATH", config_file)
        monkeypatch.setattr(oc_mod, "OPENCODE_BACKUP_PATH", backup_file)

        config_file.write_text(
            json.dumps(
                {
                    "model": "existing-model",
                    "mcp": {"old-server": {"type": "local", "command": ["old"]}},
                }
            ),
            encoding="utf-8",
        )

        removed = oc_mod.write_mcp_server_config("github", self.PROXY_ARGV)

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
        import ucode.agents.opencode as oc_mod
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "opencode.json"
        backup_file = tmp_path / "opencode-backup.json"
        monkeypatch.setattr(oc_mod, "OPENCODE_CONFIG_PATH", config_file)
        monkeypatch.setattr(oc_mod, "OPENCODE_BACKUP_PATH", backup_file)

        config_file.write_text(json.dumps({"mcp": {"github": {"old": True}}}), encoding="utf-8")

        removed = oc_mod.write_mcp_server_config("github", self.PROXY_ARGV)

        assert removed is True
        written = json.loads(config_file.read_text())
        assert written["mcp"]["github"]["command"] == self.PROXY_ARGV

    def test_removes_mcp_server_without_clobbering_others(self, tmp_path, monkeypatch):
        import ucode.agents.opencode as oc_mod

        config_file = tmp_path / "opencode.json"
        monkeypatch.setattr(oc_mod, "OPENCODE_CONFIG_PATH", config_file)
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

        removed = oc_mod.remove_mcp_server_config("github")

        written = json.loads(config_file.read_text())
        assert removed is True
        assert "github" not in written["mcp"]
        assert written["mcp"]["jira"] == {"url": "keep"}
        assert written["model"] == "existing-model"


class TestBuildRuntimeEnv:
    def test_sets_oauth_token_for_mcp(self):
        env = opencode.build_runtime_env("tok")

        assert env["OAUTH_TOKEN"] == "tok"

    def test_sets_ucode_xdg_config_home(self):
        env = opencode.build_runtime_env("tok")

        assert env["XDG_CONFIG_HOME"] == str(opencode.OPENCODE_XDG_CONFIG_HOME)


class TestOpencodeDefaultModel:
    def test_prefers_anthropic(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]}}
        assert opencode.default_model(state) == "claude-sonnet"

    def test_falls_back_to_gemini(self):
        state = {"opencode_models": {"anthropic": [], "gemini": ["gemini-2"]}}
        assert opencode.default_model(state) == "gemini-2"

    def test_falls_back_to_oss(self):
        state = {
            "opencode_models": {
                "anthropic": [],
                "gemini": [],
                "oss": ["system.ai.kimi-k2-7-code"],
            }
        }
        assert opencode.default_model(state) == "system.ai.kimi-k2-7-code"

    def test_returns_none_when_empty(self):
        assert opencode.default_model({}) is None
        assert opencode.default_model({"opencode_models": {}}) is None

    def test_opencode_default_model_wins_over_bucketed_models(self):
        state = {
            "opencode_default_model": "admin-chosen-default",
            "opencode_models": {"anthropic": ["claude-sonnet"]},
        }
        assert opencode.default_model(state) == "admin-chosen-default"


class TestOpencodeValidateCmd:
    def test_starts_with_binary(self):
        cmd = opencode.validate_cmd("opencode")
        assert cmd[0] == "opencode"

    def test_uses_run_subcommand(self):
        cmd = opencode.validate_cmd("opencode")
        assert "run" in cmd

    def test_has_prompt(self):
        cmd = opencode.validate_cmd("opencode")
        assert len(cmd) > 2


class TestOpencodeLaunchModel:
    def test_resolves_configured_bare_and_native_selectors(self):
        state = {
            "opencode_models": {
                "anthropic": ["claude-sonnet"],
                "gemini": ["gemini-2"],
                "oss": ["system.ai.kimi-k2-7-code"],
            }
        }

        assert opencode.resolve_explicit_model("gemini-2", state) == "databricks-google/gemini-2"
        assert (
            opencode.resolve_explicit_model("openrouter/anthropic/claude-sonnet", state)
            == "openrouter/anthropic/claude-sonnet"
        )

    def test_rejects_unknown_and_mismatched_managed_selectors(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"]}}

        with pytest.raises(RuntimeError, match="not configured"):
            opencode.resolve_explicit_model("missing-model", state)
        with pytest.raises(RuntimeError, match="managed provider"):
            opencode.resolve_explicit_model("databricks-google/claude-sonnet", state)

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
        config_file = tmp_path / "opencode.json"
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", config_file)
        monkeypatch.setattr(opencode, "OPENCODE_BACKUP_PATH", tmp_path / "opencode-backup.json")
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
            patch("ucode.agents.opencode.get_databricks_token", return_value="tok"),
            patch("ucode.agents.opencode.agent_version", return_value="1.0.220"),
            patch("ucode.agents.opencode.save_state"),
            patch("ucode.agents.opencode.install_plugin_package") as install,
            patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen,
        ):
            install.side_effect = lambda env, args: popen.assert_not_called()
            popen.return_value.wait.return_value = 7
            with pytest.raises(SystemExit) as exc_info:
                opencode.launch(state, tool_args, options=LaunchOptions(user_pinned_model=model))

        assert exc_info.value.code == 7
        assert json.loads(config_file.read_text())["model"] == selector
        assert popen.call_args.args[0] == ["opencode", *expected_args]
        install.assert_called_once_with(popen.call_args.kwargs["env"], expected_args)
        assert tool_args == original_args
        assert state["opencode_models"] == original_state["opencode_models"]
        assert state["opencode_default_model"] == original_state["opencode_default_model"]

    @pytest.mark.parametrize(
        ("tool_args", "requested", "expected_args"),
        [
            (["run", "prompt"], None, ["run", "prompt"]),
            (
                ["run", "prompt"],
                "deepseek.v3.2",
                ["run", "prompt", "--model", "databricks-oss/deepseek.v3.2"],
            ),
            # A forwarded `--model` holds the provider's own id, which OpenCode can't place.
            (
                ["run", "--model", "deepseek.v3.2", "prompt"],
                None,
                ["run", "prompt", "--model", "databricks-oss/deepseek.v3.2"],
            ),
        ],
    )
    def test_provider_launch_writes_and_starts_on_the_services_model(
        self, tmp_path, monkeypatch, tool_args, requested, expected_args
    ):
        config_file = tmp_path / "opencode.json"
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", config_file)
        monkeypatch.setattr(opencode, "OPENCODE_BACKUP_PATH", tmp_path / "opencode-backup.json")
        # The previous launch used Databricks models; none of them may stay on offer.
        config_file.write_text(
            json.dumps(
                {
                    "theme": "mine",
                    "provider": {
                        "databricks-google": {"models": {"gemini-2": {}}},
                        "own": {"npm": "own-package"},
                    },
                }
            )
        )
        state = {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["claude-sonnet"], "gemini": ["gemini-2"]},
            "managed_configs": {
                "opencode": {
                    "managed_keys": [["model"], ["provider", "databricks-google"]],
                }
            },
        }
        saved_models = deepcopy(state["opencode_models"])
        gateway = f"{WS}/ai-gateway/openai/v1"
        provider_models = ProviderModels(
            service="main.default.models",
            messages=(),
            responses=("gpt-6-luna",),
            chat=("deepseek.v3.2",),
            start="deepseek.v3.2",
            base_urls=dict.fromkeys(("messages", "responses", "chat", "gemini"), gateway),
            headers={"Databricks-Model-Provider-Service": "main.default.models"},
        )
        with (
            patch("ucode.agents.opencode.get_databricks_token", return_value="tok"),
            patch("ucode.agents.opencode.agent_version", return_value="1.0.220"),
            patch("ucode.agents.opencode.save_state"),
            patch("ucode.agents.opencode.install_plugin_package"),
            patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            with pytest.raises(SystemExit):
                opencode.launch(
                    state,
                    tool_args,
                    options=LaunchOptions(
                        user_pinned_model=requested, provider_models=provider_models
                    ),
                )

        written = json.loads(config_file.read_text())
        assert written["model"] == "databricks-oss/deepseek.v3.2"
        assert set(written["provider"]) == {"own", "databricks-openai", "databricks-oss"}
        assert written["theme"] == "mine"
        assert popen.call_args.args[0] == ["opencode", *expected_args]
        assert state["opencode_models"] == saved_models

    def test_a_machine_wide_allow_list_that_hides_the_model_stops_the_launch(
        self, tmp_path, monkeypatch
    ):
        # Linux's path is the one the test setup moves into `tmp_path`.
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
        machine_file = managed_files.opencode_system_config_path()
        assert machine_file is not None
        machine_file.parent.mkdir(parents=True, exist_ok=True)
        machine_file.write_text(
            json.dumps({"provider": {"databricks-oss": {"whitelist": ["zai.glm-5"]}}})
        )
        config_file = tmp_path / "opencode.json"
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", config_file)
        gateway = f"{WS}/ai-gateway/openai/v1"
        provider_models = ProviderModels(
            service="main.default.models",
            messages=(),
            responses=(),
            chat=("deepseek.v3.2",),
            start="deepseek.v3.2",
            base_urls=dict.fromkeys(("messages", "responses", "chat", "gemini"), gateway),
            headers={"Databricks-Model-Provider-Service": "main.default.models"},
        )

        with (
            patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen,
            pytest.raises(RuntimeError) as error,
        ):
            opencode.launch(
                {"workspace": WS}, [], options=LaunchOptions(provider_models=provider_models)
            )

        assert "deepseek.v3.2" in str(error.value)
        assert str(machine_file) in str(error.value)
        assert "ug configure --agent opencode" in str(error.value)
        assert not config_file.exists()
        popen.assert_not_called()

    def test_ctrl_c_during_the_install_never_starts_the_session(self):
        with (
            patch("ucode.agents.opencode._configure_launch", return_value="tok"),
            patch("ucode.agents.opencode.install_plugin_package", side_effect=KeyboardInterrupt),
            patch("ucode.agents.opencode.metrics.agent_handoff") as handoff,
            patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen,
            pytest.raises(KeyboardInterrupt),
        ):
            opencode.launch({}, [], options=LaunchOptions())

        handoff.assert_not_called()
        popen.assert_not_called()

    def test_rejects_invalid_model_before_configure_and_process(self):
        state = {"opencode_models": {"anthropic": ["claude-sonnet"]}}
        with (
            patch("ucode.agents.opencode._configure_launch") as configure,
            patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen,
            pytest.raises(RuntimeError, match="not configured"),
        ):
            opencode.launch(
                state,
                ["run", "--model", "missing-model"],
                options=LaunchOptions(),
            )

        configure.assert_not_called()
        popen.assert_not_called()


class TestLaunchHeaders:
    """`ug --header` / UG_HEADERS reach OpenCode's model requests through its inline config."""

    @staticmethod
    def _launch(
        tmp_path, monkeypatch, gemini_models: tuple[str, ...] = ("gemini-2",)
    ) -> tuple[dict[str, str], str]:
        config_file = tmp_path / "opencode.json"
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", config_file)
        monkeypatch.setattr(opencode, "OPENCODE_BACKUP_PATH", tmp_path / "opencode-backup.json")
        state = {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["claude-sonnet"], "gemini": list(gemini_models)},
            "managed_configs": {},
        }
        with (
            patch("ucode.agents.opencode.get_databricks_token", return_value="tok"),
            patch("ucode.agents.opencode.agent_version", return_value="1.0.220"),
            patch("ucode.agents.opencode.save_state"),
            patch("ucode.agents.opencode.install_plugin_package"),
            patch("ucode.agents.opencode.subprocess_cross_os.popen") as popen,
        ):
            popen.return_value.wait.return_value = 0
            with pytest.raises(SystemExit):
                opencode.launch(state, ["run", "prompt"], options=LaunchOptions())
        return popen.call_args.kwargs["env"], config_file.read_text(encoding="utf-8")

    def test_launch_adds_ug_headers_to_each_provider_without_writing_the_config(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
        monkeypatch.setenv(
            "UG_HEADERS",
            "x-databricks-traffic-id: testenv://liteswap/a\nuser-agent: mine\nauthorization: x",
        )

        env, written = self._launch(tmp_path, monkeypatch)

        # The headers ug already sends, on a provider or its models, keep their values.
        added = {"x-databricks-traffic-id": "testenv://liteswap/a"}
        assert json.loads(env["OPENCODE_CONFIG_CONTENT"]) == {
            "provider": {
                "databricks-anthropic": {"options": {"headers": added}},
                "databricks-google": {"options": {"headers": added}},
            }
        }
        assert "testenv://liteswap/a" not in written
        assert "mine" not in written

    def test_launch_without_ug_headers_leaves_the_environment_alone(self, tmp_path, monkeypatch):
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"theme": "mine"}')

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["OPENCODE_CONFIG_CONTENT"] == '{"theme": "mine"}'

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
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", own)

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["OPENCODE_CONFIG_CONTENT"] == own

    def test_launch_keeps_the_users_own_inline_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng\nX-New: 1")
        monkeypatch.setenv(
            "OPENCODE_CONFIG_CONTENT",
            """{
              // The user's own inline config, with its own value for one header.
              "theme": "mine",
              "provider": {"databricks-google": {"options": {"headers": {"x-team": "own"}}}},
            }""",
        )

        env, _ = self._launch(tmp_path, monkeypatch)

        inline = json.loads(env["OPENCODE_CONFIG_CONTENT"])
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
            "OPENCODE_CONFIG_CONTENT",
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

        google = json.loads(env["OPENCODE_CONFIG_CONTENT"])["provider"]["databricks-google"]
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
            monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
        else:
            monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", own)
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
            assert child.get("OPENCODE_CONFIG_CONTENT") == own
            assert "UG_SET_OPENCODE_CONFIG_CONTENT" not in child
            return
        inline = json.loads(child["OPENCODE_CONFIG_CONTENT"])
        for provider in ("databricks-anthropic", "databricks-google"):
            assert inline["provider"][provider]["options"]["headers"] == expected
        assert inline.get("theme") == (None if own is None else "mine")

    def test_an_inline_config_the_user_changed_since_is_their_own(self, tmp_path, monkeypatch):
        monkeypatch.delenv("OPENCODE_CONFIG_CONTENT", raising=False)
        monkeypatch.setenv("UG_HEADERS", "X-Team: parent")
        parent, _ = self._launch(tmp_path, monkeypatch)
        monkeypatch.setenv(
            "UG_SET_OPENCODE_CONFIG_CONTENT", parent["UG_SET_OPENCODE_CONFIG_CONTENT"]
        )
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", '{"theme": "later"}')
        monkeypatch.delenv("UG_HEADERS")

        child, _ = self._launch(tmp_path, monkeypatch)

        assert child["OPENCODE_CONFIG_CONTENT"] == '{"theme": "later"}'

    def test_a_launch_leaves_another_agents_inline_config_and_record_alone(
        self, tmp_path, monkeypatch
    ):
        # Kilo nested in OpenCode must leave OpenCode's record for an OpenCode launch inside it.
        kilo_record = json.dumps({"set": '{"kilo": 1}', "user": None})
        monkeypatch.setenv("UG_HEADERS", "X-Team: eng")
        monkeypatch.setenv("KILO_CONFIG_CONTENT", '{"kilo": 1}')
        monkeypatch.setenv("UG_SET_KILO_CONFIG_CONTENT", kilo_record)

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["KILO_CONFIG_CONTENT"] == '{"kilo": 1}'
        assert env["UG_SET_KILO_CONFIG_CONTENT"] == kilo_record
        assert "UG_SET_OPENCODE_CONFIG_CONTENT" in env

    def test_an_unreadable_inline_config_is_left_alone_with_a_warning(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setenv("UG_HEADERS", "X-Team: secret-value")
        monkeypatch.setenv("OPENCODE_CONFIG_CONTENT", "{not json")

        env, _ = self._launch(tmp_path, monkeypatch)

        assert env["OPENCODE_CONFIG_CONTENT"] == "{not json"
        err = capsys.readouterr().err
        assert "won't send your `ug --header` / UG_HEADERS headers" in err
        assert "secret-value" not in err


class TestWriteToolConfigStaleProviderCleanup:
    def test_stale_providers_removed_before_merge(self, tmp_path, monkeypatch):
        import ucode.agents.opencode as oc_mod
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "opencode.json"
        backup_file = tmp_path / "opencode-backup.json"
        monkeypatch.setattr(oc_mod, "OPENCODE_CONFIG_PATH", config_file)
        monkeypatch.setattr(oc_mod, "OPENCODE_BACKUP_PATH", backup_file)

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
            patch("ucode.agents.opencode.get_databricks_token", return_value="tok"),
            patch("ucode.agents.opencode.agent_version", return_value="1.0.220"),
            patch("ucode.agents.opencode.save_state"),
        ):
            oc_mod.write_tool_config(state, "claude-sonnet", token="tok")

        written = json.loads(config_file.read_text())
        providers = written.get("provider", {})
        # stale entry is replaced with new data, not kept as-is
        assert providers.get("databricks-anthropic") != {"old": True}
        # unmanaged provider entry survives
        assert providers.get("other-provider") == {"keep": True}
        # OpenCode 1.0.0 discovers `plugin/`; plural `plugins/` came later.
        plugin = config_file.parent / "plugin" / opencode.OPENCODE_AUTH_PLUGIN_PATH.name
        assert plugin.exists()
        assert "options.fetch = databricksFetch" in plugin.read_text()

    def test_config_written_with_correct_model(self, tmp_path, monkeypatch):
        import ucode.agents.opencode as oc_mod
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "opencode.json"
        backup_file = tmp_path / "opencode-backup.json"
        monkeypatch.setattr(oc_mod, "OPENCODE_CONFIG_PATH", config_file)
        monkeypatch.setattr(oc_mod, "OPENCODE_BACKUP_PATH", backup_file)

        state = {
            "workspace": WS,
            "base_urls": {"opencode": _base_urls()},
            "opencode_models": {"anthropic": ["claude-sonnet"]},
            "managed_configs": {},
        }

        with (
            patch("ucode.agents.opencode.get_databricks_token", return_value="tok"),
            patch("ucode.agents.opencode.save_state"),
        ):
            oc_mod.write_tool_config(state, "claude-sonnet", token="tok")

        written = json.loads(config_file.read_text())
        assert written["model"] == "databricks-anthropic/claude-sonnet"


class TestWriteUserMcpServers:
    def test_batched_add_remove_preserves_other_keys(self, tmp_path, monkeypatch):
        path = tmp_path / "opencode.json"
        path.write_text(
            json.dumps({"provider": {"p": 1}, "mcp": {"mine": {"type": "local"}, "gone": {}}})
        )
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", path)
        monkeypatch.setattr(opencode, "OPENCODE_BACKUP_PATH", tmp_path / "backup.json")

        opencode.write_user_mcp_servers(
            {"svc": opencode.build_mcp_server_entry(["ug", "mcp-proxy", "u"])}, {"gone"}
        )

        doc = json.loads(path.read_text())
        assert doc["provider"] == {"p": 1}
        assert "gone" not in doc["mcp"]
        assert doc["mcp"]["mine"] == {"type": "local"}
        assert doc["mcp"]["svc"]["command"] == ["ug", "mcp-proxy", "u"]
