"""Tests for agents/gemini.py."""

from __future__ import annotations

import json

import pytest

from tests.owners import TestOwner
from ucode.agents import gemini
from ucode.telemetry import client_platform

WS = "https://example.databricks.com"


@pytest.fixture(autouse=True)
def _redirect_gemini_home(tmp_path, monkeypatch):
    gemini_home = tmp_path / ".gemini-home"
    monkeypatch.setattr(gemini, "GEMINI_HOME_DIR", gemini_home)
    monkeypatch.setattr(gemini, "GEMINI_SETTINGS_PATH", gemini_home / ".gemini" / "settings.json")


class TestGeminiSpec:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_binary(self):
        assert gemini.SPEC["binary"] == "gemini"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_package(self):
        assert gemini.SPEC["package"] == "@google/gemini-cli"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_display(self):
        assert gemini.SPEC["display"] == "Gemini CLI"

    @pytest.mark.owner(test_owner=TestOwner.AARUSHISHAH_DB)
    def test_config_path_is_ucode_env_file(self):
        assert gemini.SPEC["config_path"].name == "ucode.env"


class TestRenderEnvOverlay:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_sets_gemini_model(self):
        env = gemini.render_env_overlay(WS, "gemini-2.0-flash", "tok123")
        assert env["GEMINI_MODEL"] == "gemini-2.0-flash"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_sets_base_url(self):
        env = gemini.render_env_overlay(WS, "gemini-2.0-flash", "tok123")
        assert env["GOOGLE_GEMINI_BASE_URL"] == f"{WS}/ai-gateway/gemini"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_sets_api_key(self):
        env = gemini.render_env_overlay(WS, "gemini-2.0-flash", "tok123")
        assert env["GEMINI_API_KEY"] == "tok123"

    @pytest.mark.owner(test_owner=TestOwner.AARUSHISHAH_DB)
    def test_sets_oauth_token_for_mcp(self):
        env = gemini.render_env_overlay(WS, "gemini-2.0-flash", "tok123")
        assert env["OAUTH_TOKEN"] == "tok123"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_sets_bearer_auth_mechanism(self):
        env = gemini.render_env_overlay(WS, "gemini-2.0-flash", "tok123")
        assert env["GEMINI_API_KEY_AUTH_MECHANISM"] == "bearer"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_sets_user_agent_via_custom_headers(self, monkeypatch):
        monkeypatch.setattr(gemini, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "0.40.0")
        env = gemini.render_env_overlay(WS, "gemini-2", "tok")
        assert env["GEMINI_CLI_CUSTOM_HEADERS"] == (
            f"User-Agent:ucode/0.1.0 gemini/0.40.0 {client_platform()}"
        )

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_provider_adds_routing_header_and_pins_target(self, monkeypatch):
        monkeypatch.setattr(gemini, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "0.40.0")
        env = gemini.render_env_overlay(
            WS, "gemini-3.5-flash", "tok", provider="cat.sch.gemini-enterprise"
        )
        assert env["GEMINI_MODEL"] == "gemini-3.5-flash"
        assert env["GEMINI_CLI_CUSTOM_HEADERS"] == (
            f"User-Agent:ucode/0.1.0 gemini/0.40.0 {client_platform()},"
            "Databricks-Model-Provider-Service:cat.sch.gemini-enterprise"
        )

    @pytest.mark.owner(test_owner=TestOwner.RCLAREY)
    def test_request_tags_header_not_yet_supported(self, monkeypatch):
        # TODO: Gemini request-tags support is deferred (GEMINI_CLI_CUSTOM_HEADERS
        # would shred a JSON value); for now the header is never emitted.
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", '{"team":"infra","env":"prod"}')
        env = gemini.render_env_overlay(WS, "gemini-2", "tok")
        assert "Databricks-Ai-Gateway-Request-Tags" not in env["GEMINI_CLI_CUSTOM_HEADERS"]


class TestBuildRuntimeEnv:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_merges_os_environment(self):
        env = gemini.build_runtime_env(WS, "gemini-2", "tok")
        assert "PATH" in env

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_overrides_gemini_vars(self):
        env = gemini.build_runtime_env(WS, "gemini-2.0-flash", "mytoken")
        assert env["GEMINI_MODEL"] == "gemini-2.0-flash"
        assert env["GEMINI_API_KEY"] == "mytoken"
        assert env["GEMINI_API_KEY_AUTH_MECHANISM"] == "bearer"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_sets_base_url(self):
        env = gemini.build_runtime_env(WS, "gemini-2", "tok")
        assert env["GOOGLE_GEMINI_BASE_URL"] == f"{WS}/ai-gateway/gemini"

    @pytest.mark.owner(test_owner=TestOwner.AARUSHISHAH_DB)
    def test_sets_oauth_token_for_mcp(self):
        env = gemini.build_runtime_env(WS, "gemini-2", "tok")
        assert env["OAUTH_TOKEN"] == "tok"

    @pytest.mark.owner(test_owner=TestOwner.AARUSHISHAH_DB)
    def test_sets_private_gemini_home(self, tmp_path, monkeypatch):
        gemini_home = tmp_path / "private-gemini-home"
        monkeypatch.setattr(gemini, "GEMINI_HOME_DIR", gemini_home)
        monkeypatch.setattr(
            gemini, "GEMINI_SETTINGS_PATH", gemini_home / ".gemini" / "settings.json"
        )

        env = gemini.build_runtime_env(WS, "gemini-2", "tok")

        assert env["GEMINI_CLI_HOME"] == str(gemini_home)

    @pytest.mark.owner(test_owner=TestOwner.AARUSHISHAH_DB)
    def test_writes_private_auth_settings(self):
        gemini.build_runtime_env(WS, "gemini-2", "tok")

        settings = json.loads(gemini.GEMINI_SETTINGS_PATH.read_text())
        assert settings == {"security": {"auth": {"selectedType": "gemini-api-key"}}}

    @pytest.mark.owner(test_owner=TestOwner.AARUSHISHAH_DB)
    def test_preserves_existing_private_settings(self):
        gemini.GEMINI_SETTINGS_PATH.parent.mkdir(parents=True)
        gemini.GEMINI_SETTINGS_PATH.write_text(
            json.dumps({"theme": "dark", "security": {"auth": {"selectedType": "oauth"}}})
        )

        gemini.build_runtime_env(WS, "gemini-2", "tok")

        settings = json.loads(gemini.GEMINI_SETTINGS_PATH.read_text())
        assert settings["theme"] == "dark"
        assert settings["security"]["auth"]["selectedType"] == "gemini-api-key"


class TestGeminiDefaultModel:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_returns_first_model(self):
        state = {"gemini_models": ["gemini-2", "gemini-1"]}
        assert gemini.default_model(state) == "gemini-2"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_returns_none_when_empty_list(self):
        assert gemini.default_model({"gemini_models": []}) is None

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_returns_none_when_missing(self):
        assert gemini.default_model({}) is None

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_gemini_default_model_wins_over_allowlist(self):
        state = {
            "gemini_default_model": "admin-chosen-default",
            "gemini_models": ["gemini-2"],
        }
        assert gemini.default_model(state) == "admin-chosen-default"


class TestGeminiVersionGating:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_too_new_version_flags_045(self, monkeypatch):
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "0.45.0-nightly.20260602")
        assert gemini.too_new_version() == "0.45.0-nightly.20260602"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_too_new_version_allows_044(self, monkeypatch):
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "0.44.1")
        assert gemini.too_new_version() is None

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_too_new_version_none_when_unknown(self, monkeypatch):
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "unknown")
        assert gemini.too_new_version() is None

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_too_new_downgrade_returns_target(self, monkeypatch):
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "0.45.0-nightly.20260602")
        monkeypatch.setattr(gemini, "latest_version_below", lambda pkg, ceiling: "0.44.1")
        assert gemini.too_new_downgrade() == ("0.45.0-nightly.20260602", "0.44.1")

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_too_new_downgrade_none_when_safe(self, monkeypatch):
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "0.44.1")
        monkeypatch.setattr(gemini, "latest_version_below", lambda pkg, ceiling: "0.44.1")
        assert gemini.too_new_downgrade() is None

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_too_new_downgrade_none_when_no_target(self, monkeypatch):
        monkeypatch.setattr(gemini, "agent_version", lambda binary: "0.45.0")
        monkeypatch.setattr(gemini, "latest_version_below", lambda pkg, ceiling: None)
        assert gemini.too_new_downgrade() is None


class TestGeminiValidateCmd:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_starts_with_binary(self):
        cmd = gemini.validate_cmd("gemini")
        assert cmd[0] == "gemini"

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_has_p_flag(self):
        cmd = gemini.validate_cmd("gemini")
        assert "-p" in cmd

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_has_prompt_text(self):
        cmd = gemini.validate_cmd("gemini")
        assert len(cmd) > 2


class TestGeminiManagedKeys:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_managed_keys_not_empty(self):
        assert len(gemini.MANAGED_KEYS) > 0

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_managed_keys_includes_model(self):
        assert "GEMINI_MODEL" in gemini.MANAGED_KEYS

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_managed_keys_includes_api_key(self):
        assert "GEMINI_API_KEY" in gemini.MANAGED_KEYS

    @pytest.mark.owner(test_owner=TestOwner.AARUSHISHAH_DB)
    def test_managed_keys_includes_oauth_token(self):
        assert "OAUTH_TOKEN" in gemini.MANAGED_KEYS


class TestWriteToolConfig:
    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_writes_ucode_env_file(self, tmp_path, monkeypatch):
        import ucode.config_io as config_io_mod

        env_path = tmp_path / "ucode.env"
        monkeypatch.setattr(gemini, "GEMINI_ENV_PATH", env_path)
        monkeypatch.setattr(gemini, "GEMINI_BACKUP_PATH", tmp_path / "backup")
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr("ucode.agents.gemini.save_state", lambda s: None)
        monkeypatch.setattr(
            "ucode.agents.gemini.get_databricks_token",
            lambda ws, profile=None, **kwargs: "fake-token",
        )

        gemini.write_tool_config({"workspace": WS}, "some-model")

        env = env_path.read_text()
        assert 'GEMINI_MODEL="some-model"' in env
        assert f'GOOGLE_GEMINI_BASE_URL="{WS}/ai-gateway/gemini"' in env

    @pytest.mark.owner(test_owner=TestOwner.ROHITA5L)
    def test_does_not_write_settings_json(self, tmp_path, monkeypatch):
        import ucode.config_io as config_io_mod

        settings_path = tmp_path / "settings.json"
        settings_path.write_text(json.dumps({"theme": "dark", "otherKey": 123}))
        monkeypatch.setattr(gemini, "GEMINI_ENV_PATH", tmp_path / "ucode.env")
        monkeypatch.setattr(gemini, "GEMINI_BACKUP_PATH", tmp_path / "backup")
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr("ucode.agents.gemini.save_state", lambda s: None)
        monkeypatch.setattr(
            "ucode.agents.gemini.get_databricks_token",
            lambda ws, profile=None, **kwargs: "fake-token",
        )

        gemini.write_tool_config({"workspace": WS}, "some-model")

        settings = json.loads(settings_path.read_text())
        assert settings["theme"] == "dark"
        assert settings["otherKey"] == 123
        assert "security" not in settings


class TestWriteUserMcpServers:
    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_batched_add_remove_preserves_other_settings(self, tmp_path, monkeypatch):
        path = tmp_path / ".gemini" / "settings.json"
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"security": {"x": 1}, "mcpServers": {"mine": {"command": "z"}}})
        )
        monkeypatch.setattr(gemini, "GEMINI_SETTINGS_PATH", path)

        entry = gemini.build_mcp_server_entry(["ug", "mcp-proxy", "u"])
        gemini.write_user_mcp_servers({"svc": entry}, {"mine"})

        doc = json.loads(path.read_text())
        assert doc["security"] == {"x": 1}  # untouched
        assert "mine" not in doc["mcpServers"]
        assert doc["mcpServers"]["svc"] == {"command": "ug", "args": ["mcp-proxy", "u"]}
