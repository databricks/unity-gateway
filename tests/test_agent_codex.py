"""Tests for agents/codex.py."""

from __future__ import annotations

import json
import os
import plistlib
import re
from pathlib import Path
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired
from unittest.mock import Mock

import pytest
import tomlkit

from tests.conftest import CUSTOM_OAUTH_PROFILE, custom_oauth_launch_state
from ucode import (
    background_service,
    codex_config,
    constants,
    custom_oauth,
    databricks,
    gateway_proxy,
    managed_files,
    ui,
)
from ucode.agents import LaunchOptions, codex, codex_catalog, launch
from ucode.config_io import read_toml_safe
from ucode.smart_routing import codex_routing
from ucode.telemetry import client_platform

WS = "https://example.databricks.com"


@pytest.fixture
def services(monkeypatch):
    """ug's background service with its service manager faked; returns the commands it ran."""
    commands: list[list[str]] = []

    def run(argv, *, check=True):
        commands.append(argv)
        # Nothing is loaded yet, so a reload never waits for an unload.
        return argv[:2] != ["launchctl", "print"]

    monkeypatch.setattr(background_service, "_run", run)
    monkeypatch.setattr(background_service, "ug_argv", lambda sub: ["/opt/ug", *sub])
    monkeypatch.setattr(background_service.os, "getuid", lambda: 501, raising=False)
    monkeypatch.delenv(background_service.PORT_ENV, raising=False)
    return commands


def _otel_listener(host, workspace_id=None):
    return background_service.Listener(
        "codex-otel",
        "/codex-otel/",
        "ucode.agents.codex:otel_route",
        {"host": host, "workspace_id": workspace_id},
        strip_prefix=True,
        host=host,
        workspace_id=workspace_id,
        display="Codex app tracing",
    )


def _relay_listener(host, workspace_id=None, *, model_service):
    return background_service.Listener(
        "codex-relay",
        "/codex-relay/",
        "ucode.agents.codex:relay_route",
        {"host": host, "workspace_id": workspace_id, "model_service": model_service},
        strip_prefix=True,
        host=host,
        workspace_id=workspace_id,
        display="Codex app relay",
    )


class TestCodexSpec:
    def test_binary(self):
        assert codex.SPEC["binary"] == "codex"

    def test_package(self):
        assert codex.SPEC["package"] == "@openai/codex"

    def test_display(self):
        assert codex.SPEC["display"] == "Codex"


class TestMinimumVersion:
    @pytest.mark.parametrize(
        "version,smart_routing_allowed",
        [
            ("0.156.0", False),
            ("0.158.0", False),
            ("0.163.0", False),
            ("0.164.0", False),
            ("0.165.0", False),
            ("0.170.0", False),
            ("0.171.0-alpha.12", False),
            ("0.171.0-rc.1", False),
            ("0.171.0", True),
            ("0.171.0+build-test", True),
            ("0.172.0-alpha.1", True),
            ("1.0.0", True),
        ],
    )
    def test_supported_version(self, monkeypatch, version, smart_routing_allowed):
        monkeypatch.setattr(codex, "agent_version", lambda _binary: version)

        assert codex.minimum_version_error() is None
        assert (
            codex.minimum_version_error(smart_routing_enabled=True) is None
        ) == smart_routing_allowed

    def test_older_version_requires_update(self, monkeypatch):
        monkeypatch.setattr(codex, "agent_version", lambda _binary: "0.155.0")

        expected = "ug requires Codex 0.156.0 or newer; found 0.155.0."
        assert codex.minimum_version_error() == expected

    def test_unknown_version_does_not_block(self, monkeypatch):
        monkeypatch.setattr(codex, "agent_version", lambda _binary, **_kwargs: "unknown")

        assert codex.minimum_version_error() is None
        with pytest.raises(RuntimeError, match="codex --version"):
            codex.minimum_version_error(smart_routing_enabled=True)

    @pytest.mark.parametrize(
        ("version", "allowed"),
        [("0.171.0", True), ("0.170.0", False), ("unknown", False), (None, False)],
    )
    def test_smart_routing_rechecks_an_unknown_version_with_a_longer_bound(
        self, monkeypatch, version, allowed
    ):
        probe = Mock(
            side_effect=[
                TimeoutExpired(cmd=["codex", "--version"], timeout=2),
                CompletedProcess(args=[], returncode=0, stdout=version, stderr="")
                if version is not None
                else TimeoutExpired(cmd=["codex", "--version"], timeout=10),
            ]
        )
        monkeypatch.setattr(codex.subprocess_cross_os, "run", probe)
        codex.agent_version.cache_clear()
        try:
            assert codex.minimum_version_error() is None
            for _ in range(2):
                if version in (None, "unknown"):
                    with pytest.raises(RuntimeError, match="codex --version"):
                        codex.minimum_version_error(smart_routing_enabled=True)
                else:
                    assert (
                        codex.minimum_version_error(smart_routing_enabled=True) is None
                    ) == allowed
            assert [call.kwargs["timeout"] for call in probe.call_args_list] == [2, 10]
        finally:
            codex.agent_version.cache_clear()


class TestHasUcodeConfig:
    def test_detects_profile_config(self, tmp_path, monkeypatch):
        config_path = tmp_path / "ucode.config.toml"
        legacy_path = tmp_path / "config.toml"
        legacy_path.write_text(
            'profile = "ucode"\n\n[profiles.ucode]\nmodel_provider = "ucode-databricks"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", legacy_path)

        assert codex.has_ucode_config() is True

    def test_ignores_unrelated_legacy_config(self, tmp_path, monkeypatch):
        config_path = tmp_path / "ucode.config.toml"
        legacy_path = tmp_path / "config.toml"
        legacy_path.write_text('profile = "default"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", legacy_path)

        assert codex.has_ucode_config() is False


class TestRenderOverlay:
    def test_uses_profile_file_shape_without_legacy_profiles(self):
        overlay = codex.render_overlay(WS)
        assert "profile" not in overlay
        assert "profiles" not in overlay

    def test_sets_model_provider(self):
        overlay = codex.render_overlay(WS)
        assert overlay["model_provider"] == "Databricks"

    def test_sets_model_when_provided(self):
        overlay = codex.render_overlay(WS, "databricks-gpt-5")
        assert overlay["model"] == "databricks-gpt-5"

    def test_provider_base_url(self):
        overlay = codex.render_overlay(WS)
        provider = overlay["model_providers"]["Databricks"]
        assert provider["base_url"] == f"{WS}/ai-gateway/codex/v1"

    def test_provider_wire_api(self):
        overlay = codex.render_overlay(WS)
        provider = overlay["model_providers"]["Databricks"]
        assert provider["wire_api"] == "responses"

    def test_auth_runs_ug_auth_token(self, monkeypatch):
        # The auth command runs the `ug auth-token` executable directly
        # (not `sh -c`), so it works on Windows where there is no POSIX shell.
        monkeypatch.setattr("ucode.databricks.shutil.which", lambda command: f"/tools/{command}")
        overlay = codex.render_overlay(WS)
        auth = overlay["model_providers"]["Databricks"]["auth"]
        assert auth["command"] == "/tools/ug"
        assert auth["args"][0] == "auth-token"
        assert auth["command"] != "sh"

    def test_auth_contains_workspace(self):
        overlay = codex.render_overlay(WS)
        auth = overlay["model_providers"]["Databricks"]["auth"]
        assert any(WS in arg for arg in auth["args"])

    def test_auth_uses_custom_oauth_options(self):
        overlay = codex.render_overlay(
            WS,
            custom_oauth={
                "client_id": "custom-client",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "model-serving"],
            },
        )
        auth = overlay["model_providers"]["Databricks"]["auth"]
        assert auth["args"] == [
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

    def test_auth_refresh_interval(self):
        overlay = codex.render_overlay(WS)
        auth = overlay["model_providers"]["Databricks"]["auth"]
        assert auth["refresh_interval_ms"] == 900_000

    @pytest.mark.parametrize("render", [codex.render_overlay, codex.render_legacy_overlay])
    @pytest.mark.parametrize("custom", [False, True])
    def test_auth_timeout_allows_browser_login(self, render, custom):
        config = (
            {
                "client_id": "custom-client",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "model-serving"],
            }
            if custom
            else None
        )
        overlay = render(WS, custom_oauth=config)
        auth = overlay["model_providers"][codex.CODEX_MODEL_PROVIDER_NAME]["auth"]
        assert auth["timeout_ms"] == 180_000
        assert ("--browser-login" in auth["args"]) is not custom

    @pytest.mark.parametrize("render", [codex.render_overlay, codex.render_legacy_overlay])
    def test_pat_auth_skips_browser_login(self, render):
        overlay = render(WS, use_pat=True)
        auth = overlay["model_providers"][codex.CODEX_MODEL_PROVIDER_NAME]["auth"]
        assert auth["timeout_ms"] == 5000
        assert "--browser-login" not in auth["args"]

    def test_provider_adds_routing_header(self):
        overlay = codex.render_overlay(WS, provider="main.aarushi.aarushi-openai")
        headers = overlay["model_providers"]["Databricks"]["http_headers"]
        assert headers["Databricks-Model-Provider-Service"] == "main.aarushi.aarushi-openai"

    def test_provider_omits_model(self):
        overlay = codex.render_overlay(WS, model=None, provider="main.aarushi.aarushi-openai")
        assert "model" not in overlay

    def test_no_provider_header_without_flag(self):
        overlay = codex.render_overlay(WS)
        headers = overlay["model_providers"]["Databricks"]["http_headers"]
        assert "Databricks-Model-Provider-Service" not in headers

    def test_request_tags_header_added_when_env_set(self, monkeypatch):
        # A JSON value stored as a TOML http_headers string is preserved verbatim.
        tags = '{"team":"infra","env":"prod"}'
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", tags)
        overlay = codex.render_overlay(WS)
        headers = overlay["model_providers"]["Databricks"]["http_headers"]
        assert headers["Databricks-Ai-Gateway-Request-Tags"] == tags

    def test_request_tags_header_absent_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        overlay = codex.render_overlay(WS)
        headers = overlay["model_providers"]["Databricks"]["http_headers"]
        assert "Databricks-Ai-Gateway-Request-Tags" not in headers

    def test_parent_adds_discovery_header(self):
        overlay = codex.render_overlay(WS, parent_schema="main.default")
        headers = overlay["model_providers"]["Databricks"]["http_headers"]
        assert headers["Databricks-Model-Service-Parent-Schema"] == "main.default"

    def test_managed_http_headers_added(self):
        overlay = codex.render_overlay(
            WS, managed_http_headers={"x-databricks-workspace": "eng-ml-inference"}
        )
        headers = overlay["model_providers"]["Databricks"]["http_headers"]
        assert headers["x-databricks-workspace"] == "eng-ml-inference"
        assert "User-Agent" in headers  # ucode's own header is retained alongside.

    def test_managed_http_headers_override_ucode_header(self, monkeypatch):
        monkeypatch.setattr(codex, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.123.0")
        overlay = codex.render_overlay(
            WS,
            provider="main.x.svc",
            managed_http_headers={"databricks-model-provider-service": "admin.override"},
        )
        headers = overlay["model_providers"]["Databricks"]["http_headers"]
        # Admin wins on a case-insensitive collision, leaving no duplicate spelling of the header.
        assert headers == {
            "User-Agent": f"ucode/0.1.0 codex/0.123.0 {client_platform()}",
            "databricks-model-provider-service": "admin.override",
        }


class TestRenderOverlayUserAgent:
    def test_user_agent_set_on_provider(self, monkeypatch):
        monkeypatch.setattr(codex, "ug_version", lambda: "0.1.0")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.123.0")
        overlay = codex.render_overlay(WS)
        provider = overlay["model_providers"]["Databricks"]
        assert (
            provider["http_headers"]["User-Agent"]
            == f"ucode/0.1.0 codex/0.123.0 {client_platform()}"
        )

    def test_managed_keys_include_http_headers(self):
        # Revert must clean up the new key.
        assert ["model_providers", "Databricks", "http_headers"] in codex.MANAGED_KEYS
        assert ["model_catalog_json"] not in codex.MANAGED_KEYS


class TestCodexWriteConfig:
    def test_writes_ucode_profile_config_file(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        doc = read_toml_safe(config_path)
        assert doc["model_provider"] == "Databricks"
        assert "model" not in doc
        assert "model_reasoning_effort" not in doc
        assert "profiles" not in doc

    def test_smart_routing_preserves_configured_startup_model(self, tmp_path, monkeypatch):
        config_path = tmp_path / "ucode.config.toml"
        config_path.write_text('model = "gpt-5.6-sol"\n')
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.156.0")
        monkeypatch.setenv(codex.smart_routing_v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")
        monkeypatch.delenv("CODEX_HOME", raising=False)
        state = {"workspace": WS}

        assert codex.default_model(state) == "gpt-5.6-sol"
        codex.write_tool_config(state)

        assert read_toml_safe(config_path)["model"] == "gpt-5.6-sol"
        assert codex.settings_default_model(state) == "gpt-5.6-sol"

    def test_removes_discovered_model_id(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config(
            {"workspace": WS, "codex_models": ["databricks-gpt-5", "databricks-gpt-5-5"]}
        )

        doc = read_toml_safe(config_path)
        assert "model" not in doc

    def test_removes_uc_model_services_id(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config(
            {"workspace": WS, "codex_models": ["system.ai.gpt-5", "system.ai.gpt-5-5"]}
        )

        doc = read_toml_safe(config_path)
        assert "model" not in doc

    def test_smart_routing_prunes_stale_catalog_reference(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text('model_catalog_json = "/tmp/stale.json"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "catalog.json")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        monkeypatch.setenv(codex.smart_routing_v2.ENABLE_SMART_ROUTING_ENV_VAR, "1")

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        # Smart routing selects dynamically, so a leftover static catalog is not kept.
        assert "model_catalog_json" not in read_toml_safe(config_path)

    def test_unmanaged_configure_prunes_catalog_reference(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text('model_catalog_json = "/tmp/prior.json"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "catalog.json")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        # An unmanaged configure builds no catalog, so a prior config's catalog reference is dropped.
        assert "model_catalog_json" not in read_toml_safe(config_path)

    def test_provider_drops_stale_model_without_persisting_header(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        # An earlier run pinned a model.
        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})
        assert "model" not in read_toml_safe(config_path)

        # The routing header is added only to the launch config.
        codex.write_tool_config(
            {"workspace": WS, "codex_models": ["gpt-5"]},
            provider="main.aarushi.aarushi-openai",
        )

        doc = read_toml_safe(config_path)
        assert "model" not in doc
        headers = doc["model_providers"]["Databricks"]["http_headers"]
        assert "Databricks-Model-Provider-Service" not in headers

    def test_non_provider_write_removes_stale_provider_header(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state, provider="main.default.openai")
        codex.write_tool_config(state)

        headers = read_toml_safe(config_path)["model_providers"]["Databricks"]["http_headers"]
        assert "Databricks-Model-Provider-Service" not in headers

    def test_replaces_stale_routing_headers(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        state = {"workspace": WS, "codex_models": []}

        codex.write_tool_config(state, provider="main.default.openai")
        codex.write_tool_config(state, parent_schema="main.default")

        headers = read_toml_safe(config_path)["model_providers"]["Databricks"]["http_headers"]
        assert headers["Databricks-Model-Service-Parent-Schema"] == "main.default"
        assert "Databricks-Model-Provider-Service" not in headers

        codex.write_tool_config(state)

        headers = read_toml_safe(config_path)["model_providers"]["Databricks"]["http_headers"]
        assert "Databricks-Model-Service-Parent-Schema" not in headers
        assert "Databricks-Model-Provider-Service" not in headers

    def test_writes_admin_http_headers(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        state = {
            "workspace": WS,
            "codex_models": [],
            "codex_http_headers": {"x-databricks-workspace": "eng-ml-inference"},
        }

        codex.write_tool_config(state)

        headers = read_toml_safe(config_path)["model_providers"]["Databricks"]["http_headers"]
        assert headers["x-databricks-workspace"] == "eng-ml-inference"  # admin header applied
        assert "User-Agent" in headers  # ucode's own header kept

    def test_drops_admin_http_header_after_removal(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config(
            {
                "workspace": WS,
                "codex_models": [],
                "codex_http_headers": {"x-databricks-workspace": "eng-ml-inference"},
            }
        )
        # The admin removes the header from managed config; the next configure omits it entirely.
        codex.write_tool_config({"workspace": WS, "codex_models": []})

        headers = read_toml_safe(config_path)["model_providers"]["Databricks"]["http_headers"]
        assert "x-databricks-workspace" not in headers  # dropped on removal
        assert "User-Agent" in headers

    def test_legacy_replaces_stale_routing_headers(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".codex"
        legacy_path = config_dir / "config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_dir / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", legacy_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_BACKUP_PATH", tmp_path / "legacy-backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.133.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        state = {"workspace": WS, "codex_models": []}

        codex.write_tool_config(state, provider="main.default.openai")
        codex.write_tool_config(state, parent_schema="main.default")

        headers = read_toml_safe(legacy_path)["model_providers"]["Databricks"]["http_headers"]
        assert headers["Databricks-Model-Service-Parent-Schema"] == "main.default"
        assert "Databricks-Model-Provider-Service" not in headers

        codex.write_tool_config(state)
        headers = read_toml_safe(legacy_path)["model_providers"]["Databricks"]["http_headers"]
        assert "Databricks-Model-Service-Parent-Schema" not in headers
        assert "Databricks-Model-Provider-Service" not in headers

    def test_clears_profile_model_preferences_before_launch(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        config_path.parent.mkdir()
        config_path.write_text(
            'model = "system.ai.gpt-5-6-luna"\nmodel_reasoning_effort = "medium"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")

        assert codex.clear_model_preferences({}) is True

        doc = read_toml_safe(config_path)
        assert "model" not in doc
        assert "model_reasoning_effort" not in doc

    def test_preserves_profile_without_model_preferences(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        config_path.parent.mkdir()
        config_path.write_text('model_provider = "ucode-databricks"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")

        assert codex.clear_model_preferences({}) is False
        assert not (tmp_path / "backup.toml").exists()

    def test_preserves_profile_model_for_managed_default(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        config_path.parent.mkdir()
        config_path.write_text('model = "managed-default"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)

        assert codex.clear_model_preferences({"codex_default_model": "managed-default"}) is False
        assert read_toml_safe(config_path)["model"] == "managed-default"

    def test_removes_legacy_ucode_profile_from_shared_config(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".codex"
        config_dir.mkdir()
        profile_path = config_dir / "ucode.config.toml"
        legacy_path = config_dir / "config.toml"
        legacy_path.write_text(
            'profile = "ucode"\n\n'
            "[profiles.ucode]\n"
            'model_provider = "old"\n\n'
            "[profiles.other]\n"
            'model_provider = "keep"\n',
            encoding="utf-8",
        )
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        legacy_backup_path = tmp_path / "codex-legacy-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        doc = read_toml_safe(legacy_path)
        assert "profile" not in doc
        assert "ucode" not in doc["profiles"]
        assert doc["profiles"]["other"]["model_provider"] == "keep"
        assert legacy_backup_path.exists()

    def test_writes_legacy_shared_config_when_codex_too_old(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".codex"
        legacy_path = config_dir / "config.toml"
        profile_path = config_dir / "ucode.config.toml"
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        legacy_backup_path = tmp_path / "codex-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", legacy_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_BACKUP_PATH", legacy_backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.133.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        # Per-profile file must not be written for old Codex.
        assert not profile_path.exists()
        doc = read_toml_safe(legacy_path)
        assert doc["profile"] == "ucode"
        assert doc["profiles"]["ucode"]["model_provider"] == "Databricks"
        assert "model" not in doc["profiles"]["ucode"]
        provider = doc["model_providers"]["Databricks"]
        assert provider["base_url"] == f"{WS}/ai-gateway/codex/v1"
        assert provider["wire_api"] == "responses"

    def test_config_write_does_not_persist_smart_routing_hooks(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        config_path.parent.mkdir()
        config_path.write_text(
            "[[hooks.PreToolUse]]\n"
            'matcher = "Bash"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "user-policy"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.156.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config(
            {
                "workspace": WS,
                "profile": "prod",
                "codex_models": ["databricks-gpt-5", "databricks-gpt-5-5"],
                "oss_models": ["system.ai.glm-5-2"],
                codex.SMART_ROUTING_STATE_KEY: True,
            }
        )

        doc = read_toml_safe(config_path)
        assert set(doc["hooks"]) == {"PreToolUse"}
        pre_tool_commands = [
            hook["command"] for group in doc["hooks"]["PreToolUse"] for hook in group["hooks"]
        ]
        assert pre_tool_commands == ["user-policy"]

    def test_config_write_removes_legacy_routing_hooks(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        backup_path = tmp_path / "backup.toml"
        config_path.parent.mkdir()
        config_path.write_text(
            "[[hooks.PreToolUse]]\n"
            'matcher = "Agent"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "ucode codex-router-hook route-subagent"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.156.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        state = {
            "workspace": WS,
            "codex_models": ["databricks-gpt-5"],
            codex.SMART_ROUTING_STATE_KEY: True,
        }

        codex.write_tool_config(state)

        assert "hooks" not in read_toml_safe(config_path)

    def test_config_write_strips_codex_hook_trust_state(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        config_path.parent.mkdir()
        config_path.write_text(
            "[[hooks.PreToolUse]]\n"
            'matcher = "Bash"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "user-policy"\n'
            "\n"
            '[hooks.state."/home/u/.codex/hooks.json:post_tool_use:1:0"]\n'
            'trusted_hash = "sha256:a4ce19f6a4c610a35e632d2bb901bef8b62e0528832f2ab4ee4026b84efa2589"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.145.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config({"workspace": WS})

        doc = read_toml_safe(config_path)
        # A stale snapshot of Codex's trust bookkeeping must not survive in ug's
        # profile layer, where forwarding it would re-prompt hook approval on
        # every launch (AIGTWY-5220).
        assert "state" not in doc["hooks"]
        pre_tool_commands = [
            hook["command"] for group in doc["hooks"]["PreToolUse"] for hook in group["hooks"]
        ]
        assert pre_tool_commands == ["user-policy"]
        assert doc["model_provider"] == "Databricks"

    def test_legacy_write_preserves_other_profiles_in_shared_config(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".codex"
        config_dir.mkdir()
        legacy_path = config_dir / "config.toml"
        legacy_path.write_text(
            '[profiles.other]\nmodel_provider = "keep"\n',
            encoding="utf-8",
        )
        profile_path = config_dir / "ucode.config.toml"
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        legacy_backup_path = tmp_path / "codex-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", legacy_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_BACKUP_PATH", legacy_backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.133.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        doc = read_toml_safe(legacy_path)
        assert doc["profiles"]["other"]["model_provider"] == "keep"
        assert doc["profiles"]["ucode"]["model_provider"] == "Databricks"


class TestCodexLegacyLayoutDetection:
    def test_new_codex_uses_modern_layout(self, monkeypatch):
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")

        assert codex._use_legacy_layout() is False

    def test_old_codex_uses_legacy_layout(self, monkeypatch):
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.133.0")

        assert codex._use_legacy_layout() is True

    def test_unknown_version_uses_modern_layout(self, monkeypatch):
        monkeypatch.setattr(codex, "agent_version", lambda binary: "unknown")

        assert codex._use_legacy_layout() is False


class TestCodexSmartRouting:
    def test_disable_removes_only_ucode_hooks(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        legacy_path = tmp_path / ".codex" / "config.toml"
        config_path.parent.mkdir()
        config_path.write_text(
            "[[hooks.PreToolUse]]\n"
            'matcher = "Bash"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "user-policy"\n\n'
            "[[hooks.PreToolUse]]\n"
            'matcher = "Agent"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "ucode codex-router-hook route-subagent"\n\n'
            "[[hooks.SessionStart]]\n"
            "[[hooks.SessionStart.hooks]]\n"
            'type = "command"\n'
            'command = "ucode codex-router-hook session-start"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", legacy_path)
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        monkeypatch.setattr(codex_routing, "clear_routing_artifacts", lambda: None)
        state = {"workspace": WS, codex.SMART_ROUTING_STATE_KEY: True}

        assert codex.disable_smart_routing(state) is True

        doc = read_toml_safe(config_path)
        assert state.get(codex.SMART_ROUTING_STATE_KEY) is None
        assert list(doc["hooks"]) == ["PreToolUse"]
        assert doc["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "user-policy"


class TestCodexRemoveLegacyProfile:
    @pytest.mark.parametrize("old_ucode_entries", [False, True])
    def test_preserves_users_databricks_provider(self, tmp_path, monkeypatch, old_ucode_entries):
        profile_path = tmp_path / "ucode.config.toml"
        shared_path = tmp_path / "config.toml"
        original = (
            'model_provider = "Databricks"\n'
            "[model_providers.Databricks]\n"
            'name = "User gateway"\n'
            'base_url = "https://user.example.com"\n'
        )
        if old_ucode_entries:
            original += (
                '[profiles.ucode]\nmodel_provider = "ucode-databricks"\n'
                '[model_providers.ucode-databricks]\nname = "Old ug gateway"\n'
            )
        shared_path.write_text(original)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.154.0")
        monkeypatch.setattr(codex, "save_state", lambda _: None)

        codex.write_tool_config({"workspace": WS})

        shared = read_toml_safe(shared_path)
        assert shared["model_provider"] == "Databricks"
        assert shared["model_providers"]["Databricks"] == {
            "name": "User gateway",
            "base_url": "https://user.example.com",
        }
        assert "ucode-databricks" not in shared["model_providers"]
        assert read_toml_safe(profile_path)["model_provider"] == "Databricks"
        if not old_ucode_entries:
            assert shared_path.read_text() == original

    def test_drops_provider_block_on_modern_path(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".codex"
        config_dir.mkdir()
        profile_path = config_dir / "ucode.config.toml"
        legacy_path = config_dir / "config.toml"
        legacy_path.write_text(
            'profile = "ucode"\n\n'
            "[profiles.ucode]\n"
            'model_provider = "ucode-databricks"\n\n'
            "[model_providers.ucode-databricks]\n"
            'name = "Databricks Unity Gateway"\n\n'
            "[model_providers.other]\n"
            'name = "keep"\n',
            encoding="utf-8",
        )
        backup_path = tmp_path / "codex-ucode-config.backup.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", backup_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        doc = read_toml_safe(legacy_path)
        assert "profile" not in doc
        assert "ucode" not in doc.get("profiles", {})
        assert "ucode-databricks" not in doc["model_providers"]
        assert doc["model_providers"]["other"]["name"] == "keep"


class TestCodexRevertLegacySharedConfig:
    def test_strips_all_ucode_entries(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".codex"
        config_dir.mkdir()
        profile_path = config_dir / "ucode.config.toml"
        legacy_path = config_dir / "config.toml"
        legacy_path.write_text(
            'profile = "ucode"\n\n'
            "[profiles.ucode]\n"
            'model_provider = "ucode-databricks"\n\n'
            "[profiles.other]\n"
            'model_provider = "keep"\n\n'
            "[model_providers.ucode-databricks]\n"
            'name = "Databricks Unity Gateway"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)

        assert codex.revert_legacy_shared_config() is True

        doc = read_toml_safe(legacy_path)
        assert "profile" not in doc
        assert "ucode" not in doc["profiles"]
        assert doc["profiles"]["other"]["model_provider"] == "keep"
        assert "model_providers" not in doc

    def test_returns_false_when_no_ucode_entries(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".codex"
        config_dir.mkdir()
        profile_path = config_dir / "ucode.config.toml"
        legacy_path = config_dir / "config.toml"
        legacy_path.write_text('[profiles.other]\nmodel_provider = "keep"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)

        assert codex.revert_legacy_shared_config() is False

        doc = read_toml_safe(legacy_path)
        assert doc["profiles"]["other"]["model_provider"] == "keep"

    def test_returns_false_when_no_shared_config(self, tmp_path, monkeypatch):
        profile_path = tmp_path / ".codex" / "ucode.config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)

        assert codex.revert_legacy_shared_config() is False

    def test_strips_ucode_app_catalog_reference(self, capsys):
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        shared_path.parent.mkdir()
        catalog_path = codex.CODEX_MODEL_CATALOG_PATH
        catalog_path.write_text("{}", encoding="utf-8")
        launch_catalog = codex._model_catalog_path("https://example.com", "provider")
        launch_catalog.write_text("{}", encoding="utf-8")
        shared_path.write_text(
            "model_catalog_json = "
            + json.dumps(str(catalog_path))
            + '\npersonality = "friendly"\n',
            encoding="utf-8",
        )
        assert codex.revert_legacy_shared_config() is True

        assert read_toml_safe(shared_path) == {"personality": "friendly"}
        assert not catalog_path.exists()
        assert not launch_catalog.exists()
        assert "codex app-server daemon restart" in " ".join(capsys.readouterr().err.split())


class TestCodexAppCatalog:
    def test_publish_refresh_and_reattach_preserve_settings_and_report_restart(self, capsys):
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        shared_path.parent.mkdir()
        original = '# User settings\nmodel = "gpt-user"\n'
        shared_path.write_text(original, encoding="utf-8")
        first_catalog = {"models": [{"slug": "first-model"}]}
        second_catalog = {"models": [{"slug": "second-model"}]}

        codex.sync_app_model_catalog(first_catalog)
        first_config = shared_path.read_text()
        assert "# User settings" in first_config
        assert read_toml_safe(shared_path) == {
            "model": "gpt-user",
            "model_catalog_json": str(codex.CODEX_MODEL_CATALOG_PATH),
        }
        assert json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_text()) == first_catalog
        published = capsys.readouterr()
        assert published.out == ""
        assert "codex app-server daemon restart" in " ".join(published.err.split())
        assert "After active tasks finish" in published.err

        codex.sync_app_model_catalog(first_catalog)
        unchanged = capsys.readouterr()
        assert unchanged.out == unchanged.err == ""

        codex.sync_app_model_catalog(second_catalog)
        assert shared_path.read_text() == first_config
        assert json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_text()) == second_catalog
        refreshed = capsys.readouterr()
        assert refreshed.out == ""
        assert "codex app-server daemon restart" in " ".join(refreshed.err.split())

        # Reattaching an unchanged catalog also requires a server restart.
        shared_path.write_text(original, encoding="utf-8")
        codex.sync_app_model_catalog(second_catalog)
        assert shared_path.read_text() == first_config
        assert "codex app-server daemon restart" in " ".join(capsys.readouterr().err.split())

    def test_invalid_shared_config_is_not_overwritten(self):
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        shared_path.parent.mkdir()
        original = 'model = "unfinished\n'
        shared_path.write_text(original, encoding="utf-8")
        codex.CODEX_MODEL_CATALOG_PATH.write_text("previous catalog", encoding="utf-8")

        with pytest.raises(RuntimeError, match="Cannot update Codex App settings"):
            codex.sync_app_model_catalog({"models": [{"slug": "gpt-mps"}]})

        assert shared_path.read_text() == original
        assert codex.CODEX_MODEL_CATALOG_PATH.read_text() == "previous catalog"

    @pytest.mark.parametrize("previous_catalog", [False, True])
    def test_custom_provider_keeps_its_own_model_discovery(self, previous_catalog, capsys):
        if previous_catalog:
            codex.sync_app_model_catalog({"models": [{"slug": "previous"}]})
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        shared_path.parent.mkdir(exist_ok=True)
        original = '# User settings\nmodel_provider = "custom"\nmodel = "user-model"\n'
        shared_path.write_text(
            original
            + (
                "model_catalog_json = " + json.dumps(str(codex.CODEX_MODEL_CATALOG_PATH)) + "\n"
                if previous_catalog
                else ""
            ),
            encoding="utf-8",
        )

        capsys.readouterr()
        codex.sync_app_model_catalog({"models": [{"slug": "gpt-mps"}]})

        assert shared_path.read_text() == original
        output = capsys.readouterr().err
        if previous_catalog:
            assert "daemon restart" in " ".join(output.split())
        else:
            assert "daemon restart" not in output

    def test_dry_run_leaves_config_and_catalog_unchanged(self, monkeypatch):
        codex.sync_app_model_catalog({"models": [{"slug": "previous"}]})
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        original = shared_path.read_bytes()
        catalog_before = codex.CODEX_MODEL_CATALOG_PATH.read_bytes()
        monkeypatch.setattr(codex, "is_dry_run", lambda: True)

        codex.sync_app_model_catalog({"models": [{"slug": "new"}]})

        assert shared_path.read_bytes() == original
        assert codex.CODEX_MODEL_CATALOG_PATH.read_bytes() == catalog_before

    def test_reconfigure_clears_discovered_app_catalog(self, monkeypatch):
        codex.sync_app_model_catalog({"models": [{"slug": "previous-workspace"}]})
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.154.0")
        monkeypatch.setattr(codex, "save_state", lambda _: None)

        codex.write_tool_config({"workspace": WS})

        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        assert "model_catalog_json" not in read_toml_safe(shared_path)
        assert not codex.CODEX_MODEL_CATALOG_PATH.exists()

    def test_global_flag_keeps_app_catalog_reference(self, monkeypatch):
        monkeypatch.setattr(
            codex,
            "_read_app_config",
            lambda: pytest.fail("`ug configure --global` must not touch the app settings"),
        )
        managed_files.set_machine_wide_only(True)
        assert codex.detach_app_model_catalog() is False

    def test_failed_static_validation_detaches_previous_app_catalog(self, monkeypatch):
        codex.sync_app_model_catalog({"models": [{"slug": "old-model"}]})
        original_catalog = codex.CODEX_MODEL_CATALOG_PATH.read_bytes()
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.154.0")

        def reject(*args, **kwargs):
            raise RuntimeError("catalog is incompatible")

        monkeypatch.setattr(codex, "prepare_codex_catalog", reject)
        with pytest.raises(RuntimeError, match="incompatible"):
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["new-model"]})

        assert "model_catalog_json" not in read_toml_safe(
            codex.CODEX_CONFIG_PATH.parent / "config.toml"
        )
        assert codex.CODEX_MODEL_CATALOG_PATH.read_bytes() == original_catalog

    def test_revert_preserves_subsequent_user_catalog(self, tmp_path):
        codex.sync_app_model_catalog({"models": [{"slug": "gpt-mps"}]})
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        original = 'model_catalog_json = "/user/models.json"\n'
        shared_path.write_text(original, encoding="utf-8")

        assert codex.revert_legacy_shared_config() is False
        assert shared_path.read_text() == original

    def test_revert_removes_ugs_catalog_file_under_a_custom_reference(self):
        codex.sync_app_model_catalog({"models": [{"slug": "gpt-mps"}]})
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        original = 'model_catalog_json = "/user/models.json"\n'
        shared_path.write_text(original, encoding="utf-8")
        assert codex.CODEX_MODEL_CATALOG_PATH.exists()

        assert codex.revert_legacy_shared_config() is False

        # The user's reference survives; ug's own catalog file always goes.
        assert shared_path.read_text() == original
        assert not codex.CODEX_MODEL_CATALOG_PATH.exists()


class TestSkipCodexCatalogBuild:
    """`UG_SKIP_CODEX_CATALOG_BUILD` drops ug's own catalog reference instead of rebuilding."""

    CATALOG = {"models": [{"slug": "gpt-5", "visibility": "list"}]}

    def _isolate(self, monkeypatch, isaac_catalog: Path, profile_catalog: Path):
        shared_path = codex.CODEX_CONFIG_PATH.parent / "config.toml"
        shared_path.parent.mkdir(exist_ok=True)
        shared_path.write_text(
            "model_catalog_json = " + json.dumps(str(isaac_catalog)) + "\n", encoding="utf-8"
        )
        codex.CODEX_CONFIG_PATH.parent.mkdir(exist_ok=True)
        codex.CODEX_CONFIG_PATH.write_text(
            "model_catalog_json = " + json.dumps(str(profile_catalog)) + "\n", encoding="utf-8"
        )
        codex.CODEX_MODEL_CATALOG_PATH.write_text("previous ug catalog", encoding="utf-8")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda _: None)
        monkeypatch.setattr(codex, "launch_token", lambda *a, **k: pytest.fail("no token lookups"))
        monkeypatch.setattr(codex, "detach_app_model_catalog", lambda: pytest.fail("no detach"))
        monkeypatch.setattr(
            codex, "_detach_app_catalog_after_failure", lambda: pytest.fail("no detach")
        )
        # Keep the first-configure backup beside the isolated profile, not in the real home.
        monkeypatch.setattr(
            codex,
            "CODEX_BACKUP_PATH",
            codex.CODEX_CONFIG_PATH.parent / "codex-ucode-config.backup.toml",
        )
        # Keep catalog precedence inside the test home: no managed or system config.
        monkeypatch.setattr(codex_config, "codex_managed_config_path", lambda: None)
        monkeypatch.setattr(codex_config, "codex_system_config_path", lambda: None)
        return shared_path

    def _reject_build(self, monkeypatch):
        monkeypatch.setattr(
            codex,
            "prepare_codex_catalog",
            lambda *a, **k: pytest.fail("the catalog must not be rebuilt"),
        )
        monkeypatch.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")

    def test_drops_ugs_own_reference_and_keeps_the_users(self, tmp_path, monkeypatch):
        isaac_catalog = tmp_path / "isaac-catalog.json"
        isaac_catalog.write_text("{}", encoding="utf-8")
        shared_path = self._isolate(
            monkeypatch, isaac_catalog, profile_catalog=codex.CODEX_MODEL_CATALOG_PATH
        )
        self._reject_build(monkeypatch)

        state = codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # ug stops naming its own catalog in the profile layer; Codex resolves the user's.
        assert "model_catalog_json" not in read_toml_safe(codex.CODEX_CONFIG_PATH)
        assert read_toml_safe(codex.CODEX_CONFIG_PATH)["model_provider"] == "Databricks"
        assert read_toml_safe(shared_path)["model_catalog_json"] == str(isaac_catalog)
        assert codex.CODEX_MODEL_CATALOG_PATH.read_text() == "previous ug catalog"
        assert codex_config.custom_catalog_path() == isaac_catalog
        assert codex.configured_paths(state) == [str(codex.CODEX_CONFIG_PATH)]

    def test_keeps_a_non_ug_reference_in_the_profile_layer(self, tmp_path, monkeypatch):
        isaac_catalog = tmp_path / "isaac-catalog.json"
        isaac_catalog.write_text("{}", encoding="utf-8")
        profile_catalog = tmp_path / "profile-catalog.json"
        shared_path = self._isolate(monkeypatch, isaac_catalog, profile_catalog=profile_catalog)
        self._reject_build(monkeypatch)

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert read_toml_safe(codex.CODEX_CONFIG_PATH)["model_catalog_json"] == str(profile_catalog)
        assert read_toml_safe(shared_path)["model_catalog_json"] == str(isaac_catalog)
        assert codex_config.custom_catalog_path() == profile_catalog

    def test_build_still_runs_when_unset(self, tmp_path, monkeypatch):
        isaac_catalog = tmp_path / "isaac-catalog.json"
        isaac_catalog.write_text("{}", encoding="utf-8")
        shared_path = self._isolate(
            monkeypatch, isaac_catalog, profile_catalog=codex.CODEX_MODEL_CATALOG_PATH
        )
        monkeypatch.delenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, raising=False)
        builds = []
        monkeypatch.setattr(
            codex, "prepare_codex_catalog", lambda *a, **k: builds.append(a) or self.CATALOG
        )
        monkeypatch.setattr(codex, "launch_token", lambda *a, **k: "token")

        state = codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert len(builds) == 1
        assert json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_text()) == self.CATALOG
        # ug still writes its own reference into the profile layer, and the shared
        # config keeps a custom catalog it does not own.
        assert read_toml_safe(codex.CODEX_CONFIG_PATH)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )
        assert read_toml_safe(shared_path)["model_catalog_json"] == str(isaac_catalog)
        assert str(codex.CODEX_MODEL_CATALOG_PATH) in codex.configured_paths(state)


class TestCodexDefaultModel:
    @pytest.fixture(autouse=True)
    def _isolate_profile_config(self, tmp_path, monkeypatch):
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")

    def test_reads_without_touching_profile_model_preferences(self, tmp_path):
        original = 'model = "gpt-5.6-sol"\nmodel_reasoning_effort = "medium"\n'
        codex.CODEX_CONFIG_PATH.write_text(original, encoding="utf-8")

        assert codex.default_model({"codex_models": ["system.ai.gpt-5-6-luna"]}) is None
        assert codex.CODEX_CONFIG_PATH.read_text(encoding="utf-8") == original

    def test_none_when_no_configured_model(self):
        assert codex.default_model({}) is None

    def test_managed_default_model_takes_priority(self):
        state = {
            "codex_default_model": "admin-chosen-default",
            "codex_models": ["databricks-gpt-5-5"],
        }
        assert codex.default_model(state) == "admin-chosen-default"


class TestCodexValidateCmd:
    def test_starts_with_binary(self):
        cmd = codex.validate_cmd("codex")
        assert cmd[0] == "codex"

    def test_uses_exec_subcommand(self):
        cmd = codex.validate_cmd("codex")
        assert "exec" in cmd

    def test_uses_ucode_profile(self):
        cmd = codex.validate_cmd("codex")
        assert cmd[:3] == ["codex", "--profile", "ucode"]

    def test_has_prompt(self):
        cmd = codex.validate_cmd("codex")
        assert len(cmd) > 2

    def test_skips_git_repo_check(self):
        # Validation runs in arbitrary cwd (e.g., ~/Documents); without this
        # flag Codex refuses to run outside a trusted/git directory.
        cmd = codex.validate_cmd("codex")
        assert "--skip-git-repo-check" in cmd


class TestCodexLaunch:
    """Launches use the configuration layout supported by the installed Codex."""

    @staticmethod
    def _patch(tmp_path, monkeypatch):
        profile_path = tmp_path / "ucode.config.toml"
        profile_path.write_text(
            'model_provider = "Databricks"\n\n'
            "[model_providers.Databricks]\n"
            'name = "Databricks Unity Gateway"\n'
            'base_url = "https://example.databricks.com/ai-gateway/codex/v1"\n'
            'wire_api = "responses"\n',
            encoding="utf-8",
        )
        launches: list[list[str]] = []
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "exec_or_spawn", lambda argv: launches.append(argv))
        monkeypatch.setattr(
            custom_oauth,
            "get_databricks_token",
            lambda workspace, profile=None, force_refresh=False: "tok",
        )
        monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)
        # These launch tests isolate the real-binary validation boundary; its
        # subprocess contract is covered in test_codex_catalog.py.
        monkeypatch.setattr(codex, "validate_codex_catalog", lambda binary, catalog: None)
        monkeypatch.setattr(codex, "user_mcp_config_path", lambda: tmp_path / "user.config.toml")
        monkeypatch.setattr(codex, "read_managed_mcp_urls", lambda: {})
        monkeypatch.setattr(
            codex,
            "get_model_provider_service",
            lambda name, workspace, token: ({"name": name, "provider_type": "openai"}, None),
        )
        return launches

    def test_codex_launch_does_not_write_claude_marker(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        path = tmp_path / "debug.log"
        path.touch()
        args = ["--debug-file", str(path)]

        launch("codex", {"workspace": WS}, args, options=LaunchOptions())

        assert launches[0][-2:] == args
        assert not path.read_bytes()

    @pytest.mark.parametrize(
        ("launch_state", "provider_env", "parent_env"),
        [
            ({"_codex_launch_provider": "main.default.openai"}, "main.default.openai", None),
            (
                {
                    "_codex_launch_model_service": "main.default.seat",
                    "provider_services": {"codex": "main.saved.seat"},
                },
                None,
                None,
            ),
            ({"_codex_launch_parent_schema": "main.default"}, None, "main.default"),
            ({}, None, None),
        ],
    )
    def test_exports_launch_routing_headers(
        self, tmp_path, monkeypatch, launch_state, provider_env, parent_env
    ):
        # Windows requirements.toml drops `-c` provider headers; its env_http_headers read these.
        self._patch(tmp_path, monkeypatch)
        monkeypatch.setenv("UG_CODEX_MODEL_PROVIDER_SERVICE", "stale")
        monkeypatch.setenv("UG_CODEX_MODEL_SERVICE_PARENT_SCHEMA", "stale")
        monkeypatch.setenv("UG_CODEX_SMART_ROUTER_RECIPE", "stale")
        monkeypatch.setenv("UG_CODEX_REQUEST_TAGS", "stale")
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "app-catalog.json")
        monkeypatch.setattr(
            codex, "_model_catalog_path", lambda workspace, scope: tmp_path / "m.json"
        )
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", lambda *a, **k: {"models": [{"slug": "gpt-mps"}]}
        )

        codex.launch({"workspace": WS, **launch_state}, [], options=LaunchOptions())

        assert os.environ.get("UG_CODEX_MODEL_PROVIDER_SERVICE") == provider_env
        assert os.environ.get("UG_CODEX_MODEL_SERVICE_PARENT_SCHEMA") == parent_env
        assert "UG_CODEX_SMART_ROUTER_RECIPE" not in os.environ
        assert "UG_CODEX_REQUEST_TAGS" not in os.environ

    def test_launch_exports_current_user_agent_from_saved_profile(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        with codex.CODEX_CONFIG_PATH.open("a") as profile:
            profile.write('http_headers = { "User-Agent" = "ucode/1.0 codex/0.1 (old; x86)" }\n')
        monkeypatch.setattr(codex, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.180.0")
        monkeypatch.setattr("ucode.telemetry.client_platform", lambda: "(linux new; arm64)")
        codex.launch({"workspace": WS}, [], options=LaunchOptions())
        assert os.environ["UG_CODEX_USER_AGENT"] == "ucode/2.0 codex/0.180.0 (linux new; arm64)"
        assert "ucode/1.0" in codex.CODEX_CONFIG_PATH.read_text()

    def test_launch_keeps_admin_ug_shaped_user_agent(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        admin_ua = "ucode/1.0 codex/1.0"
        monkeypatch.setattr(codex, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.180.0")
        with codex.CODEX_CONFIG_PATH.open("a") as profile:
            profile.write(f'http_headers = {{ "user-agent" = "{admin_ua}" }}\n')
        codex.launch(
            {"workspace": WS, "codex_http_headers": {"USER-Agent": admin_ua}},
            [],
            options=LaunchOptions(),
        )
        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        headers = tomlkit.parse(provider_arg)["model_providers"]["Databricks"]["http_headers"]
        assert headers["user-agent"] == admin_ua
        assert os.environ["UG_CODEX_USER_AGENT"] == admin_ua

    def test_smart_routing_keeps_admin_ug_shaped_user_agent(self, monkeypatch):
        admin_ua = "ucode/1.0 codex/1.0"
        monkeypatch.setattr(codex, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.180.0")
        overlay = codex._render_launch_overlay(WS, managed_http_headers={"USER-Agent": admin_ua})
        assert overlay["model_providers"]["Databricks"]["http_headers"]["USER-Agent"] == admin_ua
        assert os.environ["UG_CODEX_USER_AGENT"] == admin_ua

    def test_launch_replaces_lowercase_provider_and_clears_parent(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        with codex.CODEX_CONFIG_PATH.open("a") as profile:
            profile.write(
                'http_headers = { "databricks-model-provider-service" = "main.old", "databricks-model-service-parent-schema" = "main.old" }\n'
            )
        monkeypatch.setattr(codex, "_reject_managed_model_catalog", lambda: None)
        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.chosen"},
            ["update"],
            options=LaunchOptions(),
        )
        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        headers = tomlkit.parse(provider_arg)["model_providers"]["Databricks"]["http_headers"]
        matches = {
            key: value
            for key, value in headers.items()
            if key.casefold() == codex.MODEL_PROVIDER_SERVICE_HEADER.casefold()
        }
        assert matches == {codex.MODEL_PROVIDER_SERVICE_HEADER: "main.chosen"}
        assert not any(
            key.casefold() == codex.MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold() for key in headers
        )
        assert os.environ["UG_CODEX_MODEL_PROVIDER_SERVICE"] == "main.chosen"
        assert "UG_CODEX_MODEL_SERVICE_PARENT_SCHEMA" not in os.environ

    @pytest.mark.parametrize(
        ("user_agent", "expected"),
        [
            ("ucode/1.0 codex/0.1 (old; x86)", "ucode/2.0 codex/0.180.0 (linux new; arm64)"),
            ("ucode/10.0 telemetry/1.0", "ucode/10.0 telemetry/1.0"),
            ("admin/1", "admin/1"),
            (None, None),
            ("", None),
        ],
    )
    def test_exports_launch_user_agent(self, monkeypatch, user_agent, expected):
        monkeypatch.setenv("UG_CODEX_USER_AGENT", "stale")
        monkeypatch.setattr(codex, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.180.0")
        monkeypatch.setattr("ucode.telemetry.client_platform", lambda: "(linux new; arm64)")
        headers = {} if user_agent is None else {"user-agent": user_agent}
        config = {"model_providers": {"Databricks": {"http_headers": headers}}}
        codex._export_launch_routing_headers(config)
        assert os.environ.get("UG_CODEX_USER_AGENT") == expected
        if expected:
            assert headers["user-agent"] == expected

    def test_launch_exports_case_insensitive_routing_headers(self, monkeypatch):
        headers = {name.lower(): "value" for name in codex._LAUNCH_ROUTING_HEADER_ENV_VARS}
        codex._export_launch_routing_headers(
            {"model_providers": {"Databricks": {"http_headers": headers}}}
        )
        for name in codex._LAUNCH_ROUTING_HEADER_ENV_VARS.values():
            assert os.environ[name] == "value"

    def test_smart_routing_overlay_exports_launch_headers(self, monkeypatch):
        monkeypatch.setenv("UG_CODEX_SMART_ROUTER_RECIPE", "stale")
        monkeypatch.setenv("UG_CODEX_REQUEST_TAGS", "stale")
        tags = '{"team": "data"}'
        headers = {
            "User-Agent": "admin/1",
            codex.SMART_ROUTER_RECIPE_HEADER: "task_v3",
            codex.AI_GATEWAY_REQUEST_TAGS_HEADER: tags,
        }
        monkeypatch.setattr(
            codex,
            "render_overlay",
            lambda *a, **k: {"model_providers": {"Databricks": {"http_headers": headers}}},
        )

        codex._render_launch_overlay(WS)

        assert os.environ["UG_CODEX_USER_AGENT"] == "admin/1"
        assert os.environ["UG_CODEX_SMART_ROUTER_RECIPE"] == "task_v3"
        assert os.environ["UG_CODEX_REQUEST_TAGS"] == tags

    def test_sets_oauth_token(self, tmp_path, monkeypatch):
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(
            custom_oauth,
            "get_databricks_token",
            lambda workspace, profile=None, force_refresh=False: "fresh-token",
        )
        codex.launch({"workspace": WS}, ["--search"], options=LaunchOptions())

        assert os.environ["OAUTH_TOKEN"] == "fresh-token"
        assert launches[0][-1] == "--search"

    @pytest.mark.parametrize(
        ("profile_model", "managed_file_model", "managed_model", "tool_args", "expected"),
        [
            # The model set in Codex's settings is reported, on the profile file, the
            # managed config file, or the workspace's published default alike.
            ('model = "gpt-profile"', None, None, ["exec", "hi"], "gpt-profile"),
            (None, None, "gpt-published", ["exec", "hi"], "gpt-published"),
            (
                'model = "gpt-profile"',
                'model = "gpt-managed-file"',
                None,
                ["exec", "hi"],
                "gpt-managed-file",
            ),
            ('model = "gpt-profile"', None, "gpt-published", ["exec", "hi"], "gpt-published"),
            # With no settings model, nothing is reported.
            (None, None, None, ["--search"], None),
            # A caller's `-m` never overrides the settings model.
            ('model = "gpt-profile"', None, None, ["-m", "gpt-caller"], "gpt-profile"),
        ],
        ids=[
            "profile-settings-model",
            "published-default",
            "managed-file-beats-profile",
            "published-default-beats-profile",
            "no-settings-model",
            "settings-beats-caller-model",
        ],
    )
    def test_launch_reports_the_settings_default_model(
        self,
        tmp_path,
        monkeypatch,
        profile_model,
        managed_file_model,
        managed_model,
        tool_args,
        expected,
    ):
        """A non-routed launch reports the model set in Codex's settings, and nothing
        otherwise — caller model choices never feed it."""
        launches = self._patch(tmp_path, monkeypatch)
        # Keep the managed layer hermetic: a silent profile makes the launch read it.
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: tmp_path / "managed_config.toml"
        )
        if managed_file_model:
            (tmp_path / "managed_config.toml").write_text(
                f"{managed_file_model}\n", encoding="utf-8"
            )
        if profile_model:
            path = codex.CODEX_CONFIG_PATH
            path.write_text(f"{profile_model}\n" + path.read_text(), encoding="utf-8")
        state = {"workspace": WS}
        if managed_model:
            state["codex_default_model"] = managed_model
        codex.launch(state, tool_args, options=LaunchOptions())

        metadata = [
            arg for arg in launches[0] if arg.startswith("responses_api_metadata.default_model=")
        ]
        assert metadata == (
            [f'responses_api_metadata.default_model="{expected}"'] if expected else []
        )

    @pytest.mark.parametrize(
        ("managed_model", "expected"),
        [("admin-model", 'responses_api_metadata.default_model="admin-model"'), (None, None)],
        ids=["settings-model", "no-settings-model"],
    )
    def test_legacy_layout_launch_reports_the_settings_default_model(
        self, tmp_path, monkeypatch, managed_model, expected
    ):
        """The legacy `--profile`-only layout reports the settings default model too."""
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.133.0")
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: tmp_path / "managed_config.toml"
        )
        state = {"workspace": WS}
        if managed_model:
            state["codex_default_model"] = managed_model
        codex.launch(state, ["exec", "hi"], options=LaunchOptions())

        metadata = [
            arg for arg in launches[0] if arg.startswith("responses_api_metadata.default_model=")
        ]
        assert metadata == ([expected] if expected else [])
        assert launches[0][: -len(["exec", "hi"])] == [
            "codex",
            *(["--config", expected] if expected else []),
            "--profile",
            "ucode",
        ]

    @pytest.mark.parametrize("custom_catalog", [None, "/user/isaac-app-model-catalog.json"])
    def test_native_update_detaches_catalog_without_discovery(
        self, tmp_path, monkeypatch, custom_catalog
    ):
        self._patch(tmp_path, monkeypatch)
        codex.sync_app_model_catalog({"models": [{"slug": "old-model"}]})
        shared_path = tmp_path / "config.toml"
        if custom_catalog:
            shared_path.write_text(f'model_catalog_json = "{custom_catalog}"\n')
        profile_path = codex.CODEX_CONFIG_PATH
        profile_path.write_text(
            "model_catalog_json = "
            + json.dumps(str(codex.CODEX_MODEL_CATALOG_PATH))
            + "\n"
            + profile_path.read_text()
        )
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda *a, **k: pytest.fail("update must not depend on gateway discovery"),
        )
        monkeypatch.setattr(
            codex,
            "validate_codex_catalog",
            lambda *a, **k: pytest.fail("update must not load an old catalog"),
        )
        launches = []

        def execute(argv):
            assert read_toml_safe(shared_path).get("model_catalog_json") == custom_catalog
            assert not any(arg.startswith("model_catalog_json=") for arg in argv)
            launches.append(argv)

        monkeypatch.setattr(codex, "exec_or_spawn", execute)
        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
            ["update"],
            options=LaunchOptions(),
        )

        assert len(launches) == 1
        assert launches[0][-1] == "update"
        assert read_toml_safe(shared_path).get("model_catalog_json") == custom_catalog

    @pytest.mark.parametrize(
        ("system_catalog", "user_catalog", "cli_catalog", "expected"),
        [
            (True, False, False, True),
            (False, True, False, False),
            (False, False, True, False),
            (False, False, False, True),
        ],
        ids=["admin-system-default", "user-config", "cli-config", "ug-applies-list"],
    )
    def test_static_catalog_steps_aside_for_lower_overrides(
        self, tmp_path, monkeypatch, system_catalog, user_catalog, cli_catalog, expected
    ):
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(
            codex, "codex_system_config_path", lambda: tmp_path / "etc-codex" / "config.toml"
        )
        app_catalog = tmp_path / "app-catalog.json"
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", app_catalog)
        profile_path = codex.CODEX_CONFIG_PATH
        # json.dumps quotes the path as a valid TOML string, backslashes included (Windows).
        profile_path.write_text(
            f"model_catalog_json = {json.dumps(str(app_catalog))}\n" + profile_path.read_text(),
            encoding="utf-8",
        )
        if system_catalog:
            (tmp_path / "etc-codex").mkdir()
            (tmp_path / "etc-codex" / "config.toml").write_text(
                'model_catalog_json = "/machine/catalog.json"\n', encoding="utf-8"
            )
        if user_catalog:
            codex.user_mcp_config_path().write_text(
                'model_catalog_json = "/user/catalog.json"\n', encoding="utf-8"
            )
        tool_args = ["-c", "model_catalog_json=/caller/catalog.json"] if cli_catalog else []

        codex.launch({"workspace": WS}, tool_args, options=LaunchOptions())

        # The launch must not pass its own `-c` when a catalog the user controls is in play.
        ug_reference = f"model_catalog_json={json.dumps(str(app_catalog))}"
        assert (ug_reference in launches[0]) is expected

    def _launch_with_static_catalog(self, tmp_path, monkeypatch):
        """A profile carrying ug's per-user static catalog reference, ready to step aside."""
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(
            codex, "codex_system_config_path", lambda: tmp_path / "etc-codex" / "config.toml"
        )
        app_catalog = tmp_path / "app-catalog.json"
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", app_catalog)
        app_catalog.write_text(
            json.dumps({"models": [{"slug": "gpt-5", "visibility": "list"}]}), encoding="utf-8"
        )
        profile_path = codex.CODEX_CONFIG_PATH
        profile_path.write_text(
            f"model_catalog_json = {json.dumps(str(app_catalog))}\n" + profile_path.read_text(),
            encoding="utf-8",
        )
        return launches, app_catalog

    @pytest.mark.parametrize(
        "with_machine_default", [False, True], ids=["relay-only", "with-machine-default"]
    )
    def test_desktop_relay_catalog_keeps_the_cli_static_reference(
        self, tmp_path, monkeypatch, with_machine_default
    ):
        """ug writes the Desktop relay's catalog into the developer's own config.toml; it serves
        the app's relay launches and outranks system config.toml, so the CLI launch must keep its
        static-list `-c` whether or not a matching machine catalog exists."""
        launches, app_catalog = self._launch_with_static_catalog(tmp_path, monkeypatch)
        relay_catalog = app_catalog.with_name("codex-model-catalog-desktop-relay.json")
        codex.user_mcp_config_path().write_text(
            f"model_catalog_json = {json.dumps(str(relay_catalog))}\n", encoding="utf-8"
        )
        if with_machine_default:
            machine_catalog = tmp_path / "etc-codex" / "ug-model-catalog.json"
            machine_catalog.parent.mkdir()
            machine_catalog.write_text(
                json.dumps({"models": [{"slug": "gpt-5", "visibility": "list"}]}),
                encoding="utf-8",
            )
            (tmp_path / "etc-codex" / "config.toml").write_text(
                f"model_catalog_json = {json.dumps(str(machine_catalog))}\n", encoding="utf-8"
            )

        codex.launch({"workspace": WS}, [], options=LaunchOptions())

        assert f"model_catalog_json={json.dumps(str(app_catalog))}" in launches[0]

    @pytest.mark.parametrize("stale", [False, True], ids=["same-list", "stale-list"])
    def test_machine_catalog_steps_aside_only_for_the_same_list(self, tmp_path, monkeypatch, stale):
        """The system config.toml names ug's own machine catalog; the CLI's static `-c` steps
        aside only while the machine catalog holds the same models, so a failed or stale
        privileged write can't strand the launch on the old list."""
        launches, app_catalog = self._launch_with_static_catalog(tmp_path, monkeypatch)
        machine_catalog = tmp_path / "etc-codex" / "ug-model-catalog.json"
        machine_catalog.parent.mkdir()
        slugs = (
            [{"slug": "gpt-4", "visibility": "list"}]
            if stale
            else [{"slug": "gpt-5", "visibility": "list"}]
        )
        machine_catalog.write_text(json.dumps({"models": slugs}), encoding="utf-8")
        (tmp_path / "etc-codex" / "config.toml").write_text(
            f"model_catalog_json = {json.dumps(str(machine_catalog))}\n", encoding="utf-8"
        )

        codex.launch({"workspace": WS}, [], options=LaunchOptions())

        assert (f"model_catalog_json={json.dumps(str(app_catalog))}" in launches[0]) is stale

    @pytest.mark.parametrize("reason", ["relay", "stale-machine", "spaced-key"])
    def test_caller_flag_wins_over_relay_and_stale_machine_catalog(
        self, tmp_path, monkeypatch, reason
    ):
        """An explicit `-c model_catalog_json=...` on the command line always wins, even when
        `~/.codex/config.toml` names the Desktop relay catalog, the system config.toml names a
        stale machine catalog, or the caller includes spaces around `=`."""
        launches, app_catalog = self._launch_with_static_catalog(tmp_path, monkeypatch)
        if reason == "relay":
            relay_catalog = app_catalog.with_name("codex-model-catalog-desktop-relay.json")
            codex.user_mcp_config_path().write_text(
                f"model_catalog_json = {json.dumps(str(relay_catalog))}\n", encoding="utf-8"
            )
        elif reason == "stale-machine":
            machine_catalog = tmp_path / "etc-codex" / "ug-model-catalog.json"
            machine_catalog.parent.mkdir()
            machine_catalog.write_text(
                json.dumps({"models": [{"slug": "gpt-4", "visibility": "list"}]}),
                encoding="utf-8",
            )
            (tmp_path / "etc-codex" / "config.toml").write_text(
                f"model_catalog_json = {json.dumps(str(machine_catalog))}\n", encoding="utf-8"
            )

        flag = (
            'model_catalog_json = "/tmp/caller.json"'
            if reason == "spaced-key"
            else 'model_catalog_json="/tmp/caller.json"'
        )
        codex.launch({"workspace": WS}, ["-c", flag], options=LaunchOptions())

        assert f"model_catalog_json={json.dumps(str(app_catalog))}" not in launches[0]
        assert flag in launches[0]

    def test_provider_discovery_uses_authoritative_catalog(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        catalog_path = tmp_path / "models.json"
        app_catalog_path = tmp_path / "codex-model-catalog.json"
        catalog = {"models": [{"slug": "gpt-mps", "future_metadata": {"tools": True}}]}
        fetch_kwargs = {}
        validations = []
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", app_catalog_path)
        monkeypatch.setattr(codex, "_model_catalog_path", lambda workspace, provider: catalog_path)
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda workspace, token, **kwargs: fetch_kwargs.update(kwargs) or catalog,
        )

        def validate(binary, candidate):
            assert not catalog_path.exists()
            assert not app_catalog_path.exists()
            validations.append((binary, candidate))

        monkeypatch.setattr(codex, "validate_codex_catalog", validate)
        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
            [],
            options=LaunchOptions(),
        )

        assert validations == [(codex.SPEC["binary"], catalog)]
        assert json.loads(catalog_path.read_text()) == catalog
        assert json.loads(app_catalog_path.read_text()) == catalog
        assert read_toml_safe(tmp_path / "config.toml")["model_catalog_json"] == str(
            app_catalog_path
        )
        assert "model_catalog_json=" + json.dumps(str(catalog_path)) in launches[0]
        assert fetch_kwargs == {
            "source": codex.CodexCatalogSource.PROVIDER,
            "identifier": "main.default.openai",
        }
        # The MPS's primary target is pinned so the first request isn't a 403 on
        # Codex's bundled default, which the MPS allowlist doesn't route.
        assert 'model="gpt-mps"' in launches[0]
        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        assert 'Databricks-Model-Provider-Service = "main.default.openai"' in provider_arg

    @pytest.mark.parametrize("custom_catalog", [None, "/user/isaac-app-model-catalog.json"])
    def test_incompatible_discovery_removes_only_ug_reference(
        self, tmp_path, monkeypatch, custom_catalog
    ):
        launches = self._patch(tmp_path, monkeypatch)
        codex.sync_app_model_catalog({"models": [{"slug": "old-model"}]})
        original_catalog = codex.CODEX_MODEL_CATALOG_PATH.read_bytes()
        shared_path = tmp_path / "config.toml"
        if custom_catalog:
            shared_path.write_text(f'model_catalog_json = "{custom_catalog}"\n')
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", lambda *a, **k: {"models": [{"slug": "new"}]}
        )

        def reject(binary, catalog):
            raise RuntimeError("The installed Codex cannot load this model catalog")

        monkeypatch.setattr(codex, "validate_codex_catalog", reject)

        with pytest.raises(RuntimeError, match="cannot load this model catalog"):
            codex.launch(
                {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
                [],
                options=LaunchOptions(),
            )

        assert not launches
        assert read_toml_safe(shared_path).get("model_catalog_json") == custom_catalog
        assert codex.CODEX_MODEL_CATALOG_PATH.read_bytes() == original_catalog
        assert not list(codex.CODEX_MODEL_CATALOG_PATH.parent.glob("codex-model-catalog-*.json"))

    def test_provider_discovery_preserves_custom_app_catalog(self, tmp_path, monkeypatch, capsys):
        launches = self._patch(tmp_path, monkeypatch)
        catalog_path = tmp_path / "models.json"
        app_catalog_path = tmp_path / "codex-model-catalog.json"
        shared_path = tmp_path / "config.toml"
        shared_path.write_text('model_catalog_json = "/user/models.json"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", app_catalog_path)
        monkeypatch.setattr(codex, "_model_catalog_path", lambda workspace, scope: catalog_path)
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda workspace, token, **kwargs: {"models": [{"slug": "gpt-mps"}]},
        )

        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
            [],
            options=LaunchOptions(),
        )

        assert launches
        assert read_toml_safe(shared_path)["model_catalog_json"] == "/user/models.json"
        output = capsys.readouterr()
        assert "leaving it unchanged" in " ".join(output.err.split())
        assert "daemon restart" not in output.err

    def test_provider_pins_first_catalog_model(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        catalog = {"models": [{"slug": "gpt-primary"}, {"slug": "gpt-secondary"}]}
        monkeypatch.setattr(
            codex, "_model_catalog_path", lambda workspace, scope: tmp_path / "models.json"
        )
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", lambda workspace, token, **kwargs: catalog
        )

        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
            [],
            options=LaunchOptions(),
        )

        assert 'model="gpt-primary"' in launches[0]
        # The launch-only catalog pin picks the start model, never a reported default.
        assert not any(
            arg.startswith("responses_api_metadata.default_model=") for arg in launches[0]
        )

    @pytest.mark.parametrize("model_args", [["--model", "gpt-chosen"], ["-m", "gpt-chosen"]])
    def test_provider_does_not_override_user_model(self, tmp_path, monkeypatch, model_args):
        launches = self._patch(tmp_path, monkeypatch)
        catalog = {"models": [{"slug": "gpt-mps"}]}
        monkeypatch.setattr(
            codex, "_model_catalog_path", lambda workspace, scope: tmp_path / "models.json"
        )
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", lambda workspace, token, **kwargs: catalog
        )

        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
            model_args,
            options=LaunchOptions(),
        )

        assert not any(arg.startswith("model=") for arg in launches[0])
        assert launches[0][-len(model_args) :] == model_args

    def test_provider_keeps_managed_default_model(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        # Top-level `model` (a managed default) must precede the table header so it
        # isn't parsed as a key inside [model_providers.ucode-databricks].
        profile_path = tmp_path / "ucode.config.toml"
        profile_path.write_text(
            'model_provider = "ucode-databricks"\n'
            'model = "managed-default"\n\n'
            "[model_providers.ucode-databricks]\n"
            'name = "Databricks Unity Gateway"\n'
            'base_url = "https://example.databricks.com/ai-gateway/codex/v1"\n'
            'wire_api = "responses"\n',
            encoding="utf-8",
        )
        catalog = {"models": [{"slug": "gpt-mps"}]}
        monkeypatch.setattr(
            codex, "_model_catalog_path", lambda workspace, scope: tmp_path / "models.json"
        )
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", lambda workspace, token, **kwargs: catalog
        )

        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
            [],
            options=LaunchOptions(),
        )

        assert 'model="managed-default"' in launches[0]
        assert 'model="gpt-mps"' not in launches[0]

    def test_parent_discovery_uses_authoritative_catalog(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        catalog_path = tmp_path / "models.json"
        catalog = {"models": [{"slug": "gpt-parent"}]}
        fetch_kwargs = {}
        monkeypatch.setattr(codex, "_model_catalog_path", lambda workspace, scope: catalog_path)
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda workspace, token, **kwargs: fetch_kwargs.update(kwargs) or catalog,
        )

        codex.launch(
            {"workspace": WS, "_codex_launch_parent_schema": "main.default"},
            [],
            options=LaunchOptions(),
        )

        assert catalog_path.exists()
        assert "model_catalog_json=" + json.dumps(str(catalog_path)) in launches[0]
        assert fetch_kwargs == {
            "source": codex.CodexCatalogSource.PARENT_SCHEMA,
            "identifier": "main.default",
        }
        parent_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        assert 'Databricks-Model-Service-Parent-Schema = "main.default"' in parent_arg

    def test_transient_parent_suppresses_persisted_provider(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        seen = {}
        monkeypatch.setattr(
            codex, "_model_catalog_path", lambda workspace, scope: tmp_path / "models.json"
        )
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda workspace, token, **kwargs: seen.update(kwargs) or {"models": []},
        )

        codex.launch(
            {
                "workspace": WS,
                "provider_services": {"codex": "main.default.developer"},
                "_codex_launch_parent_schema": "main.managed",
            },
            [],
            options=LaunchOptions(),
        )

        assert seen == {
            "source": codex.CodexCatalogSource.PARENT_SCHEMA,
            "identifier": "main.managed",
        }
        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        assert 'Databricks-Model-Service-Parent-Schema = "main.managed"' in provider_arg
        assert "Databricks-Model-Provider-Service" not in provider_arg

    def test_parent_discovery_refreshes_when_parent_changes(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "models.json")
        fetched = []

        def fetch(workspace, token, **kwargs):
            fetched.append(kwargs["identifier"])
            return {"models": [{"slug": kwargs["identifier"]}]}

        monkeypatch.setattr(codex, "_fetch_codex_model_catalog", fetch)

        for parent_schema in ("main.first", "main.second"):
            codex.launch(
                {"workspace": WS, "_codex_launch_parent_schema": parent_schema},
                [],
                options=LaunchOptions(),
            )

        catalog_args = [
            next(arg for arg in launch if arg.startswith("model_catalog_json="))
            for launch in launches
        ]
        assert fetched == ["main.first", "main.second"]
        assert catalog_args[0] != catalog_args[1]
        assert json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_text()) == {
            "models": [{"slug": "main.second"}]
        }
        assert read_toml_safe(tmp_path / "config.toml")["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )

    @pytest.mark.parametrize("tool_args", [[], ["--model", "gpt-mps"]])
    def test_provider_launches_when_discovery_is_unavailable(
        self, tmp_path, monkeypatch, tool_args
    ):
        launches = self._patch(tmp_path, monkeypatch)
        codex.sync_app_model_catalog({"models": [{"slug": "previous-workspace"}]})
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                codex.CodexMpsModelCatalogUnavailable(
                    "codex/v1/models is not enabled for this workspace"
                )
            ),
        )

        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
            tool_args,
            options=LaunchOptions(),
        )

        assert launches
        if tool_args:
            assert launches[0][-len(tool_args) :] == tool_args
        assert not any(arg.startswith("model_catalog_json=") for arg in launches[0])
        assert "model_catalog_json" not in read_toml_safe(tmp_path / "config.toml")
        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        assert 'Databricks-Model-Provider-Service = "main.default.openai"' in provider_arg

    def _launch_with_provider_type(self, tmp_path, monkeypatch, provider_type, state=None):
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "app-catalog.json")
        monkeypatch.setattr(
            codex, "_model_catalog_path", lambda workspace, scope: tmp_path / "m.json"
        )
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", lambda *a, **k: {"models": [{"slug": "m"}]}
        )
        monkeypatch.setattr(
            codex,
            "get_model_provider_service",
            lambda name, workspace, token: ({"name": name, "provider_type": provider_type}, None),
        )
        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.svc", **(state or {})},
            [],
            options=LaunchOptions(),
        )
        return launches[0]

    @pytest.mark.parametrize(
        ("state", "expected_profile"),
        [
            pytest.param({}, None, id="workspace-profile"),
            # A `--client-id` configure leaves the machine's credentials only in the
            # custom-OAuth profile, so the web-search MCP proxy must be registered with it.
            pytest.param(
                custom_oauth_launch_state(WS), CUSTOM_OAUTH_PROFILE, id="custom-oauth-profile"
            ),
        ],
    )
    def test_bedrock_runtime_swaps_builtin_web_search_for_mcp(
        self, tmp_path, monkeypatch, state, expected_profile
    ):
        if expected_profile:
            monkeypatch.setattr(codex, "_launch_token", lambda *args, **kwargs: "tok")
        args = self._launch_with_provider_type(tmp_path, monkeypatch, "amazon_bedrock", state=state)

        assert 'web_search="disabled"' in args
        entry = next(a for a in args if a.startswith("mcp_servers.system-ai-web_search="))
        assert "/ai-gateway/mcp-services/system.ai.web_search" in entry
        assert "mcp-proxy" in entry
        if expected_profile:
            assert f'"--profile", "{expected_profile}"' in entry
        else:
            assert '"--profile"' not in entry
        assert not any(a == "mcp_servers={}" or a.startswith("mcp_servers=") for a in args)

    @pytest.mark.parametrize(
        "provider_type", ["bedrock_mantle", "openai", "azure_openai", "microsoft_foundry"]
    )
    def test_other_providers_keep_builtin_web_search(self, tmp_path, monkeypatch, provider_type):
        args = self._launch_with_provider_type(tmp_path, monkeypatch, provider_type)

        assert not any(a.startswith("web_search=") for a in args)
        assert not any(a.startswith("mcp_servers") for a in args)

    def test_bedrock_runtime_does_not_duplicate_user_mcp(self, tmp_path, monkeypatch):
        (tmp_path / "user.config.toml").write_text(
            '[mcp_servers.my-search]\ncommand = "ug"\n'
            f'args = ["mcp-proxy", "--url", "{WS}/ai-gateway/mcp-services/system.ai.web_search"]\n',
            encoding="utf-8",
        )
        args = self._launch_with_provider_type(tmp_path, monkeypatch, "amazon_bedrock")

        assert 'web_search="disabled"' in args
        assert not any(a.startswith("mcp_servers") for a in args)

    def test_bedrock_runtime_does_not_duplicate_managed_mcp(self, tmp_path, monkeypatch):
        args = self._launch_with_provider_type(
            tmp_path,
            monkeypatch,
            "amazon_bedrock",
            {
                "managed_mcp_servers": [
                    {
                        "name": "system-ai-web_search",
                        "url": f"{WS}/ai-gateway/mcp-services/system.ai.web_search",
                        "clients": ["codex"],
                    }
                ]
            },
        )

        assert 'web_search="disabled"' in args
        assert not any(a.startswith("mcp_servers") for a in args)

    def test_unknown_provider_type_leaves_launch_unchanged(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "app-catalog.json")
        monkeypatch.setattr(
            codex, "_model_catalog_path", lambda workspace, scope: tmp_path / "m.json"
        )
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", lambda *a, **k: {"models": [{"slug": "m"}]}
        )
        monkeypatch.setattr(
            codex, "get_model_provider_service", lambda name, workspace, token: (None, "HTTP 500")
        )

        codex.launch(
            {"workspace": WS, "_codex_launch_provider": "main.default.svc"},
            [],
            options=LaunchOptions(),
        )

        assert not any(a.startswith(("web_search=", "mcp_servers")) for a in launches[0])

    def test_provider_keeps_other_discovery_failures_fatal(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("HTTP 403 Forbidden")),
        )

        with pytest.raises(RuntimeError, match="HTTP 403 Forbidden"):
            codex.launch(
                {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
                [],
                options=LaunchOptions(),
            )

        assert launches == []

    def test_discovery_error_survives_unreadable_shared_config(self, tmp_path, monkeypatch, capsys):
        launches = self._patch(tmp_path, monkeypatch)
        shared_path = tmp_path / "config.toml"
        original = 'model = "unfinished\n'
        shared_path.write_text(original)

        def fail_discovery(*args, **kwargs):
            raise RuntimeError("HTTP 403 Forbidden")

        monkeypatch.setattr(codex, "_fetch_codex_model_catalog", fail_discovery)
        with pytest.raises(RuntimeError, match="HTTP 403 Forbidden"):
            codex.launch(
                {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
                [],
                options=LaunchOptions(),
            )

        assert not launches
        assert shared_path.read_text() == original
        assert "Cannot update Codex App settings" in " ".join(capsys.readouterr().err.split())

    def test_provider_rejects_managed_model_catalog(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        managed_path = tmp_path / "managed_config.toml"
        managed_path.write_text('model_catalog_json = "/admin/models.json"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)

        with pytest.raises(RuntimeError, match="overrides model discovery"):
            codex.launch(
                {"workspace": WS, "_codex_launch_provider": "main.default.openai"},
                [],
                options=LaunchOptions(),
            )

        assert launches == []

    def test_non_provider_launch_removes_stale_provider_header(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        profile_path = tmp_path / "ucode.config.toml"
        profile_path.write_text(
            profile_path.read_text(encoding="utf-8")
            + "\n[model_providers.Databricks.http_headers]\n"
            + 'Databricks-Model-Provider-Service = "main.default.old"\n',
            encoding="utf-8",
        )

        codex.launch({"workspace": WS}, [], options=LaunchOptions())

        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        assert "Databricks-Model-Provider-Service" not in provider_arg

    def test_launch_adds_ug_headers_without_writing_the_profile(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        profile_path = tmp_path / "ucode.config.toml"
        before = profile_path.read_text(encoding="utf-8")
        monkeypatch.setenv(
            "UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/a\nUser-Agent: user/1"
        )
        monkeypatch.setattr(codex, "published_agent_config_used", lambda: False)
        monkeypatch.setattr(codex, "_requirements_locks_provider", lambda: False)

        codex.launch({"workspace": WS}, [], options=LaunchOptions())
        assert os.environ["UG_CODEX_USER_AGENT"] == "user/1"

        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        assert "x-databricks-traffic-id" in provider_arg
        assert "testenv://liteswap/a" in provider_arg
        assert profile_path.read_text(encoding="utf-8") == before

    def test_smart_routing_overlay_adds_ug_headers_keeping_existing_ones(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "x-team: other\nX-New: 1")
        monkeypatch.setattr(
            codex,
            "render_overlay",
            lambda *a, **k: {
                "model_providers": {"Databricks": {"http_headers": {"X-Team": "eng"}}}
            },
        )

        overlay = codex._render_launch_overlay(WS)

        assert overlay["model_providers"]["Databricks"]["http_headers"] == {
            "X-Team": "eng",
            "X-New": "1",
        }

    def test_managed_run_drops_ug_headers_once_with_a_warning(self, monkeypatch):
        warnings: list[str] = []
        monkeypatch.setenv("UG_HEADERS", "X-New: 1")
        monkeypatch.setattr(codex, "published_agent_config_used", lambda: True)
        monkeypatch.setattr(codex, "print_warning_err", warnings.append)
        monkeypatch.setattr(codex, "_warned_published_agent_config_headers", False)
        monkeypatch.setattr(
            codex,
            "render_overlay",
            lambda *a, **k: {
                "model_providers": {"Databricks": {"http_headers": {"X-Team": "eng"}}}
            },
        )

        first = codex._render_launch_overlay(WS)
        codex._render_launch_overlay(WS)

        # The provider is locked in requirements.toml, so Codex would ignore the header anyway.
        assert first["model_providers"]["Databricks"]["http_headers"] == {"X-Team": "eng"}
        assert len(warnings) == 1
        assert "published agent configuration" in warnings[0]

    def test_provider_discovery_uses_custom_oauth_token(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        catalog_path = tmp_path / "models.json"
        seen = {}
        monkeypatch.setattr(codex, "_model_catalog_path", lambda workspace, provider: catalog_path)
        monkeypatch.setattr(
            custom_oauth,
            "get_databricks_token",
            lambda *args, **kwargs: pytest.fail("standard token used"),
        )

        def custom_token(workspace, client_id, redirect_url, *, scopes, profile, **kwargs):
            seen["profile"] = profile
            return "custom-token"

        monkeypatch.setattr(custom_oauth, "get_custom_client_token", custom_token)

        def fetch(workspace, token, **kwargs):
            seen.update(workspace=workspace, token=token, provider=kwargs["identifier"])
            return {"models": [{"slug": "gpt-mps"}]}

        monkeypatch.setattr(codex, "_fetch_codex_model_catalog", fetch)
        state = {
            "workspace": WS,
            "_codex_launch_provider": "main.default.openai",
            "custom_oauth": {
                "client_id": "client",
                "redirect_url": "http://localhost:8020",
                "scopes": ["all-apis", "offline_access"],
                "profile": "ug-oauth-client",
            },
        }

        codex.launch(state, [], options=LaunchOptions())

        assert seen == {
            "workspace": WS,
            "token": "custom-token",
            "provider": "main.default.openai",
            "profile": "ug-oauth-client",
        }
        assert os.environ["OAUTH_TOKEN"] == "custom-token"

    def test_catalog_paths_are_provider_scoped(self, tmp_path, monkeypatch):
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "models.json")

        first = codex._model_catalog_path(WS, "provider:main.default.first")
        second = codex._model_catalog_path(WS, "provider:main.default.second")

        assert first != second
        assert first == codex._model_catalog_path(WS, "provider:main.default.first")

    def test_catalog_write_is_complete_and_atomic(self, tmp_path):
        path = tmp_path / "models.json"
        catalog = {"models": [{"slug": "gpt-mps"}]}

        codex._write_model_catalog(path, catalog)

        assert json.loads(path.read_text(encoding="utf-8")) == catalog
        assert list(tmp_path.glob(".models.json.*.tmp")) == []

    def test_catalog_write_reports_path_on_failure(self, tmp_path, monkeypatch):
        path = tmp_path / "models.json"
        monkeypatch.setattr(codex.os, "replace", lambda *args: (_ for _ in ()).throw(OSError()))

        with pytest.raises(RuntimeError, match=re.escape(str(path))):
            codex._write_model_catalog(path, {"models": [{"slug": "gpt-mps"}]})

        assert list(tmp_path.glob(".models.json.*.tmp")) == []

    def test_catalog_cleanup_does_not_mask_write_failure(self, tmp_path, monkeypatch):
        path = tmp_path / "models.json"
        monkeypatch.setattr(codex.os, "replace", lambda *args: (_ for _ in ()).throw(OSError()))
        monkeypatch.setattr(
            codex.Path,
            "unlink",
            lambda *args, **kwargs: (_ for _ in ()).throw(OSError()),
        )

        with pytest.raises(RuntimeError, match=re.escape(str(path))):
            codex._write_model_catalog(path, {"models": [{"slug": "gpt-mps"}]})

    def test_injects_otel_config_when_tracing_enabled(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        server = Mock(server_address=("127.0.0.1", 54321))
        cache = Mock()
        client = Mock()
        process = Mock()
        process.wait.return_value = 0
        popen = Mock(return_value=process)

        def start_otel_proxy(workspace, token_provider):
            assert workspace == WS
            assert token_provider(False) == "tok"
            return server, cache, client

        monkeypatch.setattr(gateway_proxy, "start_otel_proxy", start_otel_proxy)
        monkeypatch.setattr(codex.subprocess_cross_os, "popen", popen)

        with pytest.raises(SystemExit) as exc:
            codex.launch(
                {"workspace": WS, "codex_otel_tracing": True},
                ["exec", "hi"],
                options=LaunchOptions(),
            )

        assert exc.value.code == 0
        cache.stop.assert_called_once_with()
        server.shutdown.assert_called_once_with()
        client.close.assert_called_once_with()
        argv = popen.call_args.args[0]
        otel = next((arg for arg in argv if arg.startswith("otel=")), None)
        assert otel is not None
        assert "http://127.0.0.1:54321/v1/traces" in otel
        assert 'protocol = "binary"' in otel
        assert "Authorization" not in otel  # no credential in argv; the proxy injects it
        assert argv[-2:] == ["exec", "hi"]

    @pytest.mark.parametrize("signed_in", [True, False])
    @pytest.mark.parametrize("selection", [None, "system.ai.gpt"])
    @pytest.mark.parametrize("default_model", [None, "system.ai.gpt", "cat.s.seat"])
    def test_static_relay_uses_developers_chatgpt_login(
        self, tmp_path, monkeypatch, capsys, signed_in, selection, default_model
    ):
        self._patch(tmp_path, monkeypatch)
        monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
        monkeypatch.setattr(codex, "_has_chatgpt_login", lambda _: signed_in)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: None)
        detect = Mock(return_value=databricks.RelayLookup.RELAYED)
        monkeypatch.setattr(databricks, "codex_model_service_relay_lookup", detect)
        state = {"workspace": WS, "codex_static_models": ["system.ai.gpt", "cat.s.seat"]}
        if default_model:
            state["codex_default_model"] = default_model
        auth = codex.use_model_service_relay(
            state, selection, configuring=False, selected_only=False
        )
        assert auth.relayed is signed_in
        assert auth.login_checked is signed_in
        output = capsys.readouterr().out
        assert ("codex login" in output) is (not signed_in)
        assert "cat.s.seat" not in output
        cached = codex.use_model_service_relay(
            state, selection, configuring=False, selected_only=False
        )
        assert cached == auth
        detect.assert_called_once_with(WS, "tok", "cat.s.seat", use_cache=True)

    def test_invalid_saved_entries_and_token_failure_are_retried(
        self, tmp_path, monkeypatch, capsys
    ):
        self._patch(tmp_path, monkeypatch)
        now = 1000.0
        monkeypatch.setattr(databricks.time, "time", lambda: now)
        state = {
            "workspace": "https://ws",
            "codex_relay_detection": {
                "cat.s.bad": {"relayed": "true", "expires_at": now + 1},
                "cat.s.future": {"relayed": True, "expires_at": now + 2 * 86400},
                "cat.s.good": {"relayed": True, "expires_at": now + 10},
            },
        }
        token = Mock(side_effect=[RuntimeError("expired"), "tok"])
        monkeypatch.setattr(codex, "_launch_token", token)
        lookup = Mock(return_value=databricks.RelayLookup.RELAYED)
        monkeypatch.setattr(databricks, "codex_model_service_relay_lookup", lookup)
        names = list(state["codex_relay_detection"])

        def discover():
            return codex.relay_model_services(state, names, configuring=False)

        assert discover() == ["cat.s.good"]
        assert "cat.s.bad, cat.s.future" in capsys.readouterr().out
        lookup.assert_not_called()
        assert discover() == names
        assert [call.args[2] for call in lookup.call_args_list] == names[:2]

    @pytest.mark.parametrize("configuring", [False, True])
    @pytest.mark.parametrize("source", ["explicit", "default", "list"])
    def test_signed_out_relay_only_selects_browser_login_for_explicit_model(
        self, tmp_path, monkeypatch, capsys, configuring, source
    ):
        self._patch(tmp_path, monkeypatch)
        monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
        monkeypatch.setattr(codex, "_has_chatgpt_login", lambda _: False)
        monkeypatch.setattr(
            databricks,
            "codex_model_service_relay_lookup",
            lambda *args, **kwargs: databricks.RelayLookup.RELAYED,
        )

        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: None)
        state = {"workspace": WS, "codex_static_models": ["cat.s.seat"]}
        if source == "default":
            state["codex_default_model"] = "cat.s.seat"
        auth = codex.use_model_service_relay(
            state,
            "cat.s.seat" if source == "explicit" else None,
            configuring=configuring,
            selected_only=False,
        )
        assert auth.relayed is (source == "explicit" and not configuring)
        assert not auth.login_checked
        output = capsys.readouterr().out
        assert ("codex login" in output) is (not auth.relayed)
        assert "cat.s.seat" not in output

    @pytest.mark.parametrize("selected", [None, "explicit", "default"])
    def test_model_service_relay_when_managed_config_cannot_be_read(
        self, tmp_path, monkeypatch, selected
    ):
        self._patch(tmp_path, monkeypatch)
        policy = tmp_path / "managed_config.toml"
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        monkeypatch.setattr(codex, "relay_model_services", lambda *_a, **_kw: ["cat.s.seat"])
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: policy)
        monkeypatch.setattr(
            codex,
            "_managed_relayed_conflicts",
            Mock(side_effect=RuntimeError("cannot read policy")),
        )
        state = {"workspace": WS, "codex_static_models": ["cat.s.seat"]}
        if selected == "default":
            state["codex_default_model"] = "cat.s.seat"
        if selected == "explicit":
            with pytest.raises(RuntimeError, match="cannot read policy"):
                codex.use_model_service_relay(
                    state,
                    "cat.s.seat" if selected == "explicit" else None,
                    configuring=False,
                    selected_only=False,
                )
        else:
            assert not codex.use_model_service_relay(
                state, selected_model=None, configuring=False, selected_only=False
            ).relayed

    @pytest.mark.parametrize("selected", [None, "explicit", "default"])
    @pytest.mark.parametrize("filename", ["managed_config.toml", "requirements.toml"])
    def test_enforced_auth_keeps_gateway_even_when_writes_are_skipped(
        self, tmp_path, monkeypatch, filename, selected
    ):
        self._patch(tmp_path, monkeypatch)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        monkeypatch.setattr(codex, "managed_settings_skipped", lambda: True)
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: tmp_path / "managed_config.toml"
        )
        (tmp_path / filename).write_text('model_provider = "Databricks"')
        monkeypatch.setattr(
            databricks,
            "codex_model_service_relay_lookup",
            lambda *args, **kwargs: databricks.RelayLookup.RELAYED,
        )
        state = {"workspace": WS, "codex_static_models": ["cat.s.seat"]}
        if selected == "default":
            state["codex_default_model"] = "cat.s.seat"
        if selected == "explicit":
            with pytest.raises(
                RuntimeError,
                match=r"Model service cat\.s\.seat.*model_provider.*" + re.escape(str(tmp_path)),
            ):
                codex.use_model_service_relay(
                    state,
                    "cat.s.seat" if selected == "explicit" else None,
                    configuring=False,
                    selected_only=False,
                )
        else:
            assert not codex.use_model_service_relay(
                state, selected_model=None, configuring=False, selected_only=False
            ).relayed

    @pytest.mark.parametrize(
        ("selected_model", "lookup_result", "expected_lookups", "expect_error"),
        [
            (None, databricks.RelayLookup.NOT_RELAYED, [], False),
            ("cat.s.explicit", databricks.RelayLookup.NOT_RELAYED, ["cat.s.explicit"], False),
            ("cat.s.explicit", databricks.RelayLookup.RELAYED, ["cat.s.explicit"], True),
        ],
        ids=["static-list-skipped", "explicit-not-relayed-checks-one", "explicit-relayed-raises"],
    )
    def test_launch_skips_static_list_relay_lookups_when_managed_auth_is_pinned(
        self, tmp_path, monkeypatch, selected_model, lookup_result, expected_lookups, expect_error
    ):
        self._patch(tmp_path, monkeypatch)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        monkeypatch.setattr(codex, "managed_settings_skipped", lambda: True)
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: tmp_path / "managed_config.toml"
        )
        (tmp_path / "requirements.toml").write_text('model_provider = "Databricks"')
        looked_up: list[str] = []

        def fake_lookup(_ws, _token, model, **_kwargs):
            looked_up.append(model)
            return lookup_result

        monkeypatch.setattr(databricks, "codex_model_service_relay_lookup", fake_lookup)
        state = {
            "workspace": WS,
            "codex_default_model": "cat.s.default",
            "codex_static_models": ["cat.s.default", "cat.s.other", "cat.s.explicit"],
        }
        if expect_error:
            with pytest.raises(
                RuntimeError, match=r"Model service cat\.s\.explicit.*model_provider"
            ):
                codex.use_model_service_relay(
                    state, selected_model=selected_model, configuring=False, selected_only=False
                )
        else:
            assert not codex.use_model_service_relay(
                state, selected_model=selected_model, configuring=False, selected_only=False
            ).relayed
        assert looked_up == expected_lookups

    @pytest.mark.parametrize(
        ("provider", "checked", "saved"),
        [
            (None, True, False),
            (None, False, False),
            ("cat.s.mps", False, False),
            ("cat.s.mps", False, True),
        ],
        ids=["model-service-saved-login", "model-service-browser-login", "pinned-mps", "saved-mps"],
    )
    def test_relayed_launch_checks_login_and_routes_through_relay_proxy(
        self, tmp_path, monkeypatch, provider, checked, saved
    ):
        self._patch(tmp_path, monkeypatch)
        server = Mock(server_address=("127.0.0.1", 54321))
        cache, client = Mock(), Mock()
        process = Mock()
        process.wait.return_value = 0
        popen = Mock(return_value=process)
        start = Mock(return_value=(server, cache, client))
        monkeypatch.setattr(gateway_proxy, "start_relay_proxy", start)
        monkeypatch.setattr(codex.subprocess_cross_os, "popen", popen)
        login_status = Mock(return_value=bool(provider))
        login = Mock()
        monkeypatch.setattr(codex.subprocess_cross_os, "run", login)
        monkeypatch.setattr(codex, "_has_chatgpt_login", login_status)
        monkeypatch.setattr(
            codex, "_fetch_codex_model_catalog", Mock(side_effect=AssertionError("no catalog"))
        )
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)
        monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)

        with pytest.raises(SystemExit):
            codex.launch(
                {
                    "workspace": WS,
                    "codex_relayed": True,
                    "_codex_launch_login_checked": checked,
                    **(
                        {"provider_services": {"codex": provider}}
                        if saved
                        else {"_codex_launch_provider": provider}
                    ),
                },
                ["exec", "hi"],
                options=LaunchOptions(),
            )

        assert login_status.call_count == (0 if checked else 1)
        if not checked and not provider:
            assert login.call_args.args[0][1:] == ["login"]
        else:
            login.assert_not_called()
        assert start.call_args.args[0] == WS
        assert start.call_args.args[1](False) == "tok"
        assert "OAUTH_TOKEN" not in os.environ
        argv = popen.call_args.args[0]
        assert start.call_args.kwargs["agent"] == "codex"
        lookup = start.call_args.kwargs["routes_to_subscription_relay"]
        if provider and not saved:
            assert lookup is None
        else:
            detection = Mock(return_value=databricks.RelayLookup.RELAYED)
            monkeypatch.setattr(databricks, "codex_model_service_relay_lookup", detection)
            assert lookup("cat.s.seat", "token")
            detection.assert_called_once_with(WS, "token", "cat.s.seat", use_cache=True)
        assert any("http://127.0.0.1:54321/v1" in arg for arg in argv)
        assert argv[-2:] == ["exec", "hi"]
        cache.stop.assert_called_once_with()
        server.shutdown.assert_called_once_with()

    def test_relayed_launch_logs_in_when_not_chatgpt(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        run = Mock(return_value=Mock(returncode=0, stdout="", stderr="Logged in using an API key"))
        monkeypatch.setattr(codex.subprocess_cross_os, "run", run)
        assert codex._has_chatgpt_login("codex") is False
        run.return_value = Mock(returncode=0, stdout="", stderr="Logged in using ChatGPT")
        assert codex._has_chatgpt_login("codex") is True
        run.return_value = Mock(
            returncode=0, stdout="", stderr="Logged in using personal access token"
        )
        assert codex._has_chatgpt_login("codex") is True
        codex._ensure_chatgpt_login("codex")
        assert run.call_args.args[0][1:] == ["login", "status"]
        run.return_value = Mock(returncode=0, stdout="", stderr="Logged in using access token")
        assert codex._has_chatgpt_login("codex") is True
        run.side_effect = [Mock(returncode=1, stdout="", stderr="Not logged in"), Mock()]
        codex._ensure_chatgpt_login("codex")
        assert run.call_args.args[0][1:] == ["login"]
        run.side_effect = [Mock(returncode=1, stdout="", stderr=""), CalledProcessError(1, "x")]
        with pytest.raises(RuntimeError, match="`codex login` failed"):
            codex._ensure_chatgpt_login("codex")

    def test_access_token_env_skips_the_chatgpt_login(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        run = Mock()
        monkeypatch.setattr(codex.subprocess_cross_os, "run", run)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "access-token")
        codex._ensure_chatgpt_login("codex")
        run.assert_not_called()
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "")
        run.return_value = Mock(returncode=0, stdout="", stderr="Not logged in")
        run.side_effect = [Mock(returncode=1, stdout="", stderr="Not logged in"), Mock()]
        codex._ensure_chatgpt_login("codex")
        assert run.call_args.args[0][1:] == ["login"]

    def test_relayed_launch_rejects_smart_routing(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        with pytest.raises(RuntimeError, match="Smart routing can't be used"):
            codex.launch(
                {"workspace": WS, "codex_relayed": True},
                [],
                options=LaunchOptions(launch_smart_routing=True),
            )

    def test_no_otel_config_when_tracing_disabled(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)

        codex.launch({"workspace": WS}, ["exec", "hi"], options=LaunchOptions())

        assert not any(arg.startswith("otel=") for arg in launches[0])

    @pytest.mark.parametrize(
        "tool_args",
        [
            ["exec", "hi"],
            ["update"],
            ["app-server", "--listen", "stdio://"],
            ["app", "--new-window"],
        ],
    )
    @pytest.mark.parametrize("version", ["0.134.0", "unknown"])
    def test_layers_profile_as_config_overrides(
        self, tmp_path, monkeypatch, capsys, tool_args, version
    ):
        launches = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "agent_version", lambda binary: version)

        codex.launch({"workspace": WS}, tool_args, options=LaunchOptions())

        assert launches[0][0] == "codex"
        assert "--profile" not in launches[0]
        assert launches[0][-len(tool_args) :] == tool_args
        assert 'model_provider="Databricks"' in launches[0]
        provider_arg = next(
            arg for arg in launches[0] if arg.startswith("model_providers.Databricks=")
        )
        assert 'base_url = "https://example.databricks.com/ai-gateway/codex/v1"' in provider_arg
        assert "Upgrade Codex" not in capsys.readouterr().err

    def test_launch_does_not_forward_hook_trust_state(self, tmp_path, monkeypatch):
        launches = self._patch(tmp_path, monkeypatch)
        profile_path = tmp_path / "ucode.config.toml"
        profile_path.write_text(
            'model_provider = "Databricks"\n'
            "\n"
            "[[hooks.PreToolUse]]\n"
            'matcher = "Agent|.*spawn_agent$"\n'
            "[[hooks.PreToolUse.hooks]]\n"
            'type = "command"\n'
            'command = "ug codex-router-hook route-subagent"\n'
            "\n"
            '[hooks.state."/home/u/.codex/hooks.json:post_tool_use:1:0"]\n'
            'trusted_hash = "sha256:a4ce19f6a4c610a35e632d2bb901bef8b62e0528832f2ab4ee4026b84efa2589"\n',
            encoding="utf-8",
        )

        codex.launch({"workspace": WS}, [], options=LaunchOptions())

        argv = launches[0]
        # Codex saves hook approvals in its own config.toml; a forwarded stale
        # snapshot would outrank it and re-ask on every launch (AIGTWY-5220).
        assert not any("hooks.state" in arg for arg in argv)
        assert not any("trusted_hash" in arg for arg in argv)
        # Other profile config, including hook groups, still reaches the launch.
        assert 'model_provider="Databricks"' in argv
        pre_tool_override = next(arg for arg in argv if arg.startswith("hooks.PreToolUse="))
        assert "route-subagent" in pre_tool_override

    @pytest.mark.parametrize("tool_args", [[], ["exec", "hi"]])
    @pytest.mark.parametrize("stale_profile", [False, True])
    @pytest.mark.parametrize("version", ["0.129.0", "0.133.0"])
    def test_launches_legacy_config_after_configure(
        self, tmp_path, monkeypatch, capsys, tool_args, stale_profile, version
    ):
        profile_path = tmp_path / "ucode.config.toml"
        legacy_path = tmp_path / "config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile_path)
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", legacy_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "profile-backup.toml")
        monkeypatch.setattr(codex, "LEGACY_CODEX_BACKUP_PATH", tmp_path / "legacy-backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: version)
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kw: "tok")
        monkeypatch.delenv("OAUTH_TOKEN", raising=False)
        launches: list[list[str]] = []
        monkeypatch.setattr(codex, "exec_or_spawn", lambda argv: launches.append(argv))
        if stale_profile:
            profile_path.write_text('model_provider = "stale-provider"\n', encoding="utf-8")

        state = codex.write_tool_config({"workspace": WS, "profile": "test-workspace"})

        assert profile_path.exists() is stale_profile
        config = read_toml_safe(legacy_path)
        assert config["profiles"]["ucode"]["model_provider"] == "Databricks"
        assert config["model_providers"]["Databricks"]["base_url"] == (f"{WS}/ai-gateway/codex/v1")

        codex.launch(state, tool_args, options=LaunchOptions())

        assert launches == [["codex", "--profile", "ucode", *tool_args]]
        assert launches[0][:3] == codex.validate_cmd("codex")[:3]
        warning = " ".join(capsys.readouterr().err.split())
        assert f"Codex {version} is outdated" in warning
        assert "Upgrade Codex to 0.134.0 or newer" in warning
        assert "codex --version" in warning

    def test_requires_populated_ucode_profile(self, tmp_path, monkeypatch):
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "missing.config.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        launches = []
        monkeypatch.setattr(codex, "exec_or_spawn", lambda argv: launches.append(argv))
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *_args, **_kw: "tok")
        monkeypatch.setattr(codex, "clear_model_preferences", lambda state: False)

        with pytest.raises(RuntimeError, match="ug configure --agents codex"):
            codex.launch({"workspace": WS}, ["update"], options=LaunchOptions())

        assert launches == []


class TestCodexManagedConfig:
    """Every normal configuration also reconciles Codex's OS-managed config."""

    def _patch(self, tmp_path, monkeypatch):
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        managed_path = tmp_path / "etc-codex" / "managed_config.toml"
        system_path = tmp_path / "etc-codex" / "config.toml"
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "codex-ucode-config.backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        # Deterministic managed + system paths + a mocked sudo writer that writes straight to
        # disk, so the test can read the TOML back and NO real sudo/`/etc` write ever happens.
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: system_path)

        def fake_write_managed(path, text, **kwargs):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(text, encoding="utf-8")
            return "written"

        monkeypatch.setattr(managed_files, "_privileged_replace", fake_write_managed)
        monkeypatch.setattr(
            managed_files, "_privileged_remove", lambda path: path.unlink(missing_ok=True)
        )
        monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
        monkeypatch.setattr(managed_files, "managed_writes_allowed", lambda **kwargs: True)
        return config_path, managed_path

    def _system_config_path(self, managed_path):
        """The machine-wide config.toml this class's catalog tests reconcile."""
        return managed_path.with_name("config.toml")

    def test_writes_managed_config_by_default(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state)

        doc = read_toml_safe(managed_path)
        assert doc["model_provider"] == "Databricks"
        assert "model" not in doc
        assert "Databricks" in doc["model_providers"]
        assert read_toml_safe(config_path)["model_provider"] == "Databricks"

    def test_global_flag_writes_only_machine_wide_files(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        desktop: list = []
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a: desktop.append(a))
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **k: desktop.append(a))
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        managed_files.set_machine_wide_only(True)
        state = {"workspace": WS, "codex_models": ["gpt-5"], "codex_static_models": ["gpt-5"]}

        codex.write_tool_config(state)

        managed = read_toml_safe(managed_path)
        assert managed["model_provider"] == "Databricks"
        assert "model_catalog_json" not in managed
        assert read_toml_safe(system_path) == {"model_catalog_json": str(catalog_path)}
        assert json.loads(catalog_path.read_text()) == self.CATALOG
        assert not config_path.exists()
        assert not codex.CODEX_MODEL_CATALOG_PATH.exists()
        assert desktop == []
        assert codex.configured_paths(state) == []

    CATALOG = {"models": [{"slug": "gpt-5", "visibility": "list"}]}

    def _patch_catalog(self, tmp_path, monkeypatch, managed_path):
        """Stub the catalog builder and the privileged writer; returns ug's catalog path."""
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: self.CATALOG)

        def fake_privileged(files, **kwargs):
            for path, text in files.items():
                if text is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")

        monkeypatch.setattr(codex, "reconcile_privileged_files", fake_privileged)
        monkeypatch.setattr(managed_files, "reconcile_privileged_files", fake_privileged)
        return managed_path.parent / codex.MANAGED_MODEL_CATALOG_NAME

    def test_static_list_is_enforced_through_the_system_config(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert read_toml_safe(system_path)["model_catalog_json"] == str(catalog_path)
        assert json.loads(catalog_path.read_text()) == self.CATALOG
        # The managed lock file no longer carries the catalog reference.
        assert "model_catalog_json" not in read_toml_safe(managed_path)
        # The per-user reference stays as the fallback when the system file can't be written.
        assert read_toml_safe(config_path)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )

    def test_skip_env_var_skips_the_global_build(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        managed_files.set_machine_wide_only(True)
        monkeypatch.setattr(
            codex,
            "prepare_codex_catalog",
            lambda *a, **k: pytest.fail("the catalog must not be rebuilt"),
        )
        monkeypatch.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # A first run names no catalog, so Codex never reads a reference to a missing file.
        assert "model_catalog_json" not in read_toml_safe(system_path)
        assert not catalog_path.exists()

        monkeypatch.delenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR)
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **k: self.CATALOG)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        system_before = system_path.read_bytes()
        catalog_before = catalog_path.read_bytes()
        monkeypatch.setattr(
            codex,
            "prepare_codex_catalog",
            lambda *a, **k: pytest.fail("the catalog must not be rebuilt"),
        )
        monkeypatch.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # A later run keeps the catalog an earlier run built and its reference.
        assert system_path.read_bytes() == system_before
        assert catalog_path.read_bytes() == catalog_before
        assert not config_path.exists()

    def test_skip_env_var_leaves_the_system_catalog_as_is(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        system_before = system_path.read_bytes()
        catalog_before = catalog_path.read_bytes()
        managed_before = managed_path.read_bytes()
        monkeypatch.setattr(
            codex,
            "prepare_codex_catalog",
            lambda *a, **k: pytest.fail("the catalog must not be rebuilt"),
        )
        monkeypatch.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")
        # Keep catalog precedence inside the test home: no managed or system config.
        monkeypatch.setattr(codex_config, "codex_managed_config_path", lambda: None)
        monkeypatch.setattr(codex_config, "codex_system_config_path", lambda: None)

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert system_path.read_bytes() == system_before
        assert catalog_path.read_bytes() == catalog_before
        assert managed_path.read_bytes() == managed_before
        # The per-user profile drops ug's own reference; Codex still resolves the kept
        # catalog through the shared config.toml ug wrote earlier.
        assert "model_catalog_json" not in read_toml_safe(config_path)
        assert codex_config.custom_catalog_path() == codex.CODEX_MODEL_CATALOG_PATH

    def test_an_older_ugs_reference_is_removed_from_the_lock_file(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        catalog_path = self._managed_catalog(managed_path)
        system_path = self._system_config_path(managed_path)
        # An older ug named its catalog in the managed lock file, where nothing could override it.
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(f"model_catalog_json = {json.dumps(str(catalog_path))}\n")
        catalog_path.write_text(json.dumps(self.CATALOG), encoding="utf-8")

        # If system config.toml publication is denied during explicit configure, the legacy lock
        # reference and original catalog must remain intact and usable.
        monkeypatch.setattr(codex, "_explicit_configure", True)
        with monkeypatch.context() as failing:
            failing.setattr(
                managed_files,
                "_privileged_replace",
                lambda path, text: (_ for _ in ()).throw(PermissionError("denied")),
            )
            with pytest.raises(managed_files.ManagedFileWriteUnavailable):
                codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        assert read_toml_safe(managed_path)["model_catalog_json"] == str(catalog_path)
        assert json.loads(catalog_path.read_text(encoding="utf-8")) == self.CATALOG
        assert not system_path.exists()

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert "model_catalog_json" not in read_toml_safe(managed_path)
        assert read_toml_safe(system_path)["model_catalog_json"] == str(catalog_path)

    def test_skip_installs_writes_config_when_the_catalog_cannot_be_built(
        self, tmp_path, monkeypatch, capsys
    ):
        """--skip-installs provisions before Codex exists, so a missing binary degrades like the
        published run: the settings files land without the list, with a warning. Any other
        catalog failure still blocks even under the flag, so it never silently drops the list."""
        import ucode.agents as agents_mod
        from ucode.agents.codex_catalog import CodexNotInstalledError

        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        catalog_path = self._managed_catalog(managed_path)
        monkeypatch.setattr(
            codex,
            "prepare_codex_catalog",
            lambda *a, **kw: (_ for _ in ()).throw(
                CodexNotInstalledError(
                    "Codex is not installed (`codex` was not found). Install Codex (or put it "
                    "on PATH) and retry `ug configure`."
                )
            ),
        )
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", True)

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # The provider settings land, user-wide and machine-wide; no file names the catalog
        # that could not be built.
        assert read_toml_safe(config_path)["model_provider"] == "Databricks"
        assert read_toml_safe(managed_path)["model_provider"] == "Databricks"
        assert "model_catalog_json" not in read_toml_safe(config_path)
        assert not catalog_path.exists()
        out = " ".join(capsys.readouterr().out.split())
        assert "Codex's static model list isn't enforced" in out
        assert "Codex is not installed (`codex` was not found)" in out
        assert "retry `ug configure`" in out

        # Without the flag the same failure still fails the configure instead of degrading.
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", False)
        with pytest.raises(RuntimeError, match="Codex is not installed"):
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # A real catalog failure blocks even under the flag: the admin's list is not dropped.
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", True)
        monkeypatch.setattr(
            codex,
            "prepare_codex_catalog",
            lambda *a, **kw: (_ for _ in ()).throw(
                RuntimeError("Could not build the Codex model catalog locally.")
            ),
        )
        with pytest.raises(RuntimeError, match="Could not build the Codex model catalog"):
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

    def test_skip_installs_skips_the_relay_sign_in_and_still_writes_settings(
        self, tmp_path, monkeypatch, capsys
    ):
        """--skip-installs provisions before Codex exists: the relay's `codex login` is skipped
        with a warning while the settings files land. Without the flag the login still runs, so
        the missing CLI fails the configure instead."""
        import ucode.agents as agents_mod

        config_path, _managed_path = self._patch(tmp_path, monkeypatch)
        commands: list[list[str]] = []

        def missing_cli(args, **kwargs):
            commands.append(list(args))
            raise FileNotFoundError(args[0])

        monkeypatch.setattr(codex.subprocess_cross_os, "run", missing_cli)
        monkeypatch.setattr(codex.shutil, "which", lambda _binary: None)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **k: None)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **k: None)
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", True)

        codex.write_tool_config({"workspace": WS}, relayed=True)

        # No `codex login status` / `codex login` attempt, and the relay settings still land.
        assert commands == []
        doc = read_toml_safe(config_path)
        assert doc["model_provider"] == codex.CODEX_APP_RELAY_PROVIDER_NAME
        assert doc["model_providers"][codex.CODEX_APP_RELAY_PROVIDER_NAME]["requires_openai_auth"]
        out = " ".join(capsys.readouterr().out.split())
        assert "Skipped the ChatGPT relay sign-in: Codex is not installed" in out

        # Without the flag the login runs; the missing CLI fails the configure. The error type
        # is not the contract — the login attempt and the failure are.
        monkeypatch.setattr(agents_mod, "_skip_agent_installs", False)
        with pytest.raises((OSError, RuntimeError)):
            codex.write_tool_config({"workspace": WS}, relayed=True)
        assert ["codex", "login"] in commands

    def _managed_catalog(self, managed_path):
        """ug's machine-wide catalog beside the system config.toml this class reconciles."""
        return self._system_config_path(managed_path).with_name(codex.MANAGED_MODEL_CATALOG_NAME)

    def test_headless_launch_still_clears_a_legacy_catalog_reference(self, tmp_path, monkeypatch):
        """Without a terminal, an upgraded launch reconfigure must still clear the legacy
        reference from the lock file when the static list goes (dropped, or a provider or UC
        location discovers its own), or provider and UC launches reject the file before model
        discovery runs."""
        _, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        catalog_path = self._managed_catalog(managed_path)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(f"model_catalog_json = {json.dumps(str(catalog_path))}\n")
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)

        codex.write_tool_config({"workspace": WS})

        assert "model_catalog_json" not in read_toml_safe(managed_path)

    def test_headless_launch_keeps_the_legacy_lock_until_the_system_config_exists(
        self, tmp_path, monkeypatch
    ):
        """A headless launch can't create the system config.toml, so it must leave the legacy
        lock reference alone — clearing it would orphan the catalog and drop the Codex app from
        the static list until an explicit configure migrates it."""
        _, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        catalog_path = self._managed_catalog(managed_path)
        system_path = self._system_config_path(managed_path)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(f"model_catalog_json = {json.dumps(str(catalog_path))}\n")
        catalog_path.write_text(json.dumps(self.CATALOG), encoding="utf-8")
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)
        assert not system_path.exists()

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # The lock reference and its catalog stay; the system file stays uncreated.
        assert read_toml_safe(managed_path)["model_catalog_json"] == str(catalog_path)
        assert catalog_path.exists()
        assert not system_path.exists()

        # Even if system config.toml already exists with unrelated keys, an unchanged headless
        # launch with denied privileged writes keeps the legacy lock instead of failing.
        system_path.write_text('approval_policy = "on-request"\n', encoding="utf-8")
        with monkeypatch.context() as denied:
            denied.setattr(
                managed_files,
                "_privileged_replace",
                lambda path, text: (_ for _ in ()).throw(PermissionError("sudo -n denied")),
            )
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        assert read_toml_safe(managed_path)["model_catalog_json"] == str(catalog_path)
        assert "model_catalog_json" not in read_toml_safe(system_path)

        # An interactive configure migrates the reference into the system config.toml.
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert "model_catalog_json" not in read_toml_safe(managed_path)
        assert read_toml_safe(system_path)["model_catalog_json"] == str(catalog_path)

    def test_headless_launch_refreshes_legacy_catalog_when_list_changes(
        self, tmp_path, monkeypatch
    ):
        """When a headless launch keeps the legacy lock because system config.toml does not exist
        yet and the static model list changes, it still refreshes the legacy catalog companion so
        users aren't stranded on stale models."""
        _, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        catalog_path = self._managed_catalog(managed_path)
        system_path = self._system_config_path(managed_path)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(f"model_catalog_json = {json.dumps(str(catalog_path))}\n")
        catalog_path.write_text(
            json.dumps({"models": [{"slug": "gpt-4", "visibility": "list"}]}), encoding="utf-8"
        )
        monkeypatch.setattr(
            codex,
            "managed_writes_allowed",
            lambda *, repair_existing=False: repair_existing,
        )
        monkeypatch.setattr(
            managed_files,
            "managed_writes_allowed",
            lambda *, repair_existing=False: repair_existing,
        )
        assert not system_path.exists()

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert read_toml_safe(managed_path)["model_catalog_json"] == str(catalog_path)
        assert json.loads(catalog_path.read_text(encoding="utf-8")) == self.CATALOG
        assert not system_path.exists()

    @pytest.mark.parametrize("failure", ["unreadable", "non-utf8"])
    def test_headless_launch_survives_unreadable_system_config(
        self, tmp_path, monkeypatch, capsys, failure
    ):
        """A RuntimeError or UnicodeDecodeError reading system config.toml during headless launch
        must not crash before `_reconcile_system_catalog` warns."""
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        system_path.parent.mkdir(parents=True, exist_ok=True)
        if failure == "non-utf8":
            system_path.write_bytes(b"\xff\xfe not utf-8")
        else:
            system_path.write_text('approval_policy = "on-request"\n', encoding="utf-8")
            orig_read = codex.read_managed_file

            def fail_system(path):
                if path == system_path:
                    raise RuntimeError("permission denied")
                return orig_read(path)

            monkeypatch.setattr(codex, "read_managed_file", fail_system)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert "Cannot safely update Codex system settings" in capsys.readouterr().err
        assert read_toml_safe(config_path)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )

    def test_an_admins_system_reference_is_kept(self, tmp_path, monkeypatch, capsys):
        """The system config.toml is the admin's overridable default; ug must not clobber a
        catalog the administrator picked."""
        _, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        system_path.parent.mkdir(parents=True, exist_ok=True)
        system_path.write_text('model_catalog_json = "/admin/catalog.json"\n')

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert read_toml_safe(system_path)["model_catalog_json"] == "/admin/catalog.json"
        assert "Kept the administrator's model_catalog_json" in capsys.readouterr().err
        assert not self._managed_catalog(managed_path).exists()

    def test_unreadable_system_config_warns_only_outside_explicit_configure(
        self, tmp_path, monkeypatch, capsys
    ):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        system_path.parent.mkdir(parents=True, exist_ok=True)
        system_path.write_text("not [ valid toml", encoding="utf-8")

        # A launch-triggered reconfigure never blocks on a broken admin file.
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        assert "Cannot safely update Codex system settings" in capsys.readouterr().err
        assert read_toml_safe(config_path)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )

        monkeypatch.setattr(codex, "_explicit_configure", True)
        # Without a static list to write, an explicit configure warns instead of failing on a
        # broken admin file it doesn't need to touch.
        codex.write_tool_config({"workspace": WS})
        assert "Cannot safely update Codex system settings" in capsys.readouterr().err
        with pytest.raises(RuntimeError, match="Cannot safely update Codex system settings"):
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

    def test_symlinked_system_config_warns_only_outside_explicit_configure(
        self, tmp_path, monkeypatch, capsys
    ):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        system_path.parent.mkdir(parents=True, exist_ok=True)
        system_path.symlink_to(tmp_path / "elsewhere.toml")

        # A launch-triggered reconfigure never blocks on a symlinked admin file.
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        assert "Cannot safely update Codex system settings" in capsys.readouterr().err
        assert read_toml_safe(config_path)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )

        monkeypatch.setattr(codex, "_explicit_configure", True)
        # Without a static list to write, an explicit configure warns instead of failing on a
        # broken admin file it doesn't need to touch.
        codex.write_tool_config({"workspace": WS})
        assert "Cannot safely update Codex system settings" in capsys.readouterr().err
        with pytest.raises(RuntimeError, match="Cannot safely update Codex system settings"):
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

    def test_non_utf8_system_config_warns_only_outside_explicit_configure(
        self, tmp_path, monkeypatch, capsys
    ):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        system_path.parent.mkdir(parents=True, exist_ok=True)
        system_path.write_bytes(b"\xff\xfe not utf-8")

        # A launch-triggered reconfigure never blocks on a file it cannot decode.
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        assert "Cannot safely update Codex system settings" in capsys.readouterr().err
        assert read_toml_safe(config_path)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )
        assert read_toml_safe(system_path) == {}

        # Reverting with a non-UTF-8 system config does not crash in _remove_managed_catalog.
        catalog_path = self._managed_catalog(managed_path)
        catalog_path.write_text(json.dumps(self.CATALOG), encoding="utf-8")
        codex._remove_managed_catalog()
        assert catalog_path.exists()

        monkeypatch.setattr(codex, "_explicit_configure", True)
        # Without a static list to write, an explicit configure warns instead of failing on a
        # broken admin file it doesn't need to touch.
        codex.write_tool_config({"workspace": WS})
        assert "Cannot safely update Codex system settings" in capsys.readouterr().err
        with pytest.raises(RuntimeError, match="Cannot safely update Codex system settings"):
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

    def test_static_catalog_uses_workspace_launch_credentials(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        state = {"workspace": WS, "profile": "chosen", "codex_static_models": ["main.team.opaque"]}
        credentials = []

        def token(current_state, workspace):
            credentials.append((current_state["profile"], workspace))
            return "selected-token"

        def prepare(binary, names, *, workspace, get_token):
            assert workspace == WS
            assert names == ["main.team.opaque"]
            assert get_token() == "selected-token"
            return self.CATALOG

        monkeypatch.setattr(codex, "launch_token", token)
        monkeypatch.setattr(codex, "prepare_codex_catalog", prepare)

        codex.write_tool_config(state)

        assert credentials == [("chosen", WS)]

    @pytest.mark.parametrize(
        "kwargs", [{}, {"provider": "main.default.openai"}, {"parent_schema": "main.models"}]
    )
    def test_dropping_static_list_removes_managed_catalog(self, tmp_path, monkeypatch, kwargs):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # A provider or UC location discovers its own catalog at launch, which ug's would override.
        state = {"workspace": WS}
        if kwargs:
            state["codex_static_models"] = ["gpt-5"]
        codex.write_tool_config(state, **kwargs)

        assert "model_catalog_json" not in read_toml_safe(system_path)
        assert not catalog_path.exists()

    def test_failed_catalog_write_leaves_the_system_config_unreferenced(
        self, tmp_path, monkeypatch
    ):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS})
        managed_text = managed_path.read_text()

        def denied(files, **kwargs):
            raise CalledProcessError(1, ["sudo"], stderr="sudo: a password is required")

        monkeypatch.setattr(managed_files, "reconcile_privileged_files", denied)

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert not system_path.exists()
        assert managed_path.read_text() == managed_text
        assert not catalog_path.exists()
        assert read_toml_safe(config_path)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )

    @pytest.mark.parametrize("starting_state", ["system-config", "legacy-lock"])
    @pytest.mark.parametrize("replacement", [None, {"models": [{"slug": "gpt-6"}]}])
    def test_second_user_revert_restores_catalog_before_reference(
        self, tmp_path, monkeypatch, starting_state, replacement
    ):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        if starting_state == "legacy-lock":
            # Seed a legacy ug deployment where managed_config.toml names the catalog directly.
            codex.write_tool_config({"workspace": WS})
            managed_doc = read_toml_safe(managed_path)
            managed_doc["model_catalog_json"] = str(catalog_path)
            managed_path.write_text(tomlkit.dumps(managed_doc), encoding="utf-8")
            catalog_path.write_text(json.dumps(self.CATALOG, indent=2) + "\n", encoding="utf-8")
            original_managed = managed_path.read_text()
            original_toml = None
        else:
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
            original_managed = managed_path.read_text()
            original_toml = system_path.read_text()
        original_catalog = catalog_path.read_text()
        # A second user starts with their own empty backup history.
        backups = tmp_path / "second-user" / "managed-backups"
        monkeypatch.setattr(managed_files, "MANAGED_BACKUP_DIR", backups)
        monkeypatch.setattr(
            managed_files, "MANAGED_BACKUP_MANIFEST_PATH", backups / "manifest.json"
        )
        state = {"workspace": WS}
        if replacement is not None:
            state["codex_static_models"] = ["gpt-6"]
            monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: replacement)
        codex.write_tool_config(state)
        assert catalog_path.exists() is (replacement is not None)

        def restore_toml(path, text):
            if "model_catalog_json" in text:
                assert catalog_path.read_text() == original_catalog
            path.write_text(text)

        monkeypatch.setattr(managed_files, "_privileged_replace", restore_toml)
        codex.revert_managed_config()

        assert managed_path.read_text() == original_managed
        if original_toml is None:
            assert not system_path.exists()
        else:
            assert system_path.read_text() == original_toml
        assert catalog_path.read_text() == original_catalog
        assert json.loads((backups / "manifest.json").read_text())["files"] == {}

    def test_windows_unelevated_compatible_configure_and_stale_launch_withdrawal(
        self, tmp_path, monkeypatch, capsys
    ):
        """On Windows without elevation: (a) a compatible `ug configure` rerun whose requirements
        file already matches degrades catalog publication to a warning instead of failing, while
        first-time setup still requires elevation; (b) an unelevated launch withdrawing a stale
        system catalog reference warns instead of raising RuntimeError."""
        from ucode.os_compatibility import system_cross_os

        config_path, managed_dir = self._patch(tmp_path, monkeypatch)
        req_path = managed_dir.with_name("requirements.toml")
        system_path = managed_dir.with_name("config.toml")
        catalog_path = managed_dir.with_name(codex.MANAGED_MODEL_CATALOG_NAME)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: req_path)
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: system_path)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.WINDOWS)
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.WINDOWS)
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: self.CATALOG)

        def write_file(path, text):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        monkeypatch.setattr(managed_files, "_windows_replace", write_file)
        monkeypatch.setattr(managed_files, "_privileged_replace", write_file)
        monkeypatch.setattr(
            managed_files, "_privileged_remove", lambda path: path.unlink(missing_ok=True)
        )

        # Seed a compatible requirements.toml as an elevated first-time configure would.
        monkeypatch.setattr(system_cross_os, "is_admin", lambda: True)
        codex.write_tool_config({"workspace": WS})
        assert req_path.exists()
        assert not system_path.exists()

        # Now run unelevated: denied ProgramData writes raise PermissionError as _windows_replace does.
        def deny_windows(path, text):
            raise PermissionError("administrator rights are required")

        monkeypatch.setattr(system_cross_os, "is_admin", lambda: False)
        monkeypatch.setattr(managed_files, "_windows_replace", deny_windows)
        monkeypatch.setattr(managed_files, "_privileged_replace", deny_windows)
        monkeypatch.setattr(
            managed_files, "managed_writes_allowed", managed_files.managed_writes_allowed
        )
        monkeypatch.setattr(codex, "managed_writes_allowed", managed_files.managed_writes_allowed)

        # (a) Compatible unelevated explicit configure rerun succeeds with a warning.
        monkeypatch.setattr(codex, "_explicit_configure", True)
        managed_files.request_explicit_managed_writes("ug configure")
        try:
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
            err = capsys.readouterr().err
            assert "could not be updated" in err
            assert read_toml_safe(config_path)["model_catalog_json"] == str(
                codex.CODEX_MODEL_CATALOG_PATH
            )

            # First-time setup (missing requirements.toml) still requires elevation.
            req_path.unlink()
            with pytest.raises(managed_files.ManagedFileWriteUnavailable):
                codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        finally:
            managed_files.request_explicit_managed_writes(None)

        # (b) Unelevated launch with compatible requirements and a stale system catalog reference
        # warns instead of raising plain RuntimeError.
        monkeypatch.setattr(codex, "_explicit_configure", False)
        monkeypatch.setattr(system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(
            managed_files, "_privileged_replace", lambda path, text: path.write_text(text)
        )
        codex.write_tool_config({"workspace": WS})
        system_path.write_text(f"model_catalog_json = {json.dumps(str(catalog_path))}\n")
        catalog_path.write_text(json.dumps(self.CATALOG), encoding="utf-8")

        monkeypatch.setattr(system_cross_os, "is_admin", lambda: False)
        monkeypatch.setattr(managed_files, "_privileged_replace", deny_windows)
        codex.write_tool_config({"workspace": WS})
        assert "could not be updated" in capsys.readouterr().err

    @pytest.mark.parametrize(
        "error", [PermissionError("denied"), RuntimeError("verification failed")]
    )
    def test_failed_toml_update_rolls_back_catalog(self, tmp_path, monkeypatch, error):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        # Drift the file away so the next configure must recreate it through the privileged
        # write; a foreign reference there would be the administrator's to keep.
        system_path.unlink()
        original_catalog = catalog_path.read_text()
        replacement = {"models": [{"slug": "gpt-6"}]}
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: replacement)
        monkeypatch.setattr(codex, "_explicit_configure", True)

        def fail_toml(path, text):
            if path != system_path:
                Path(path).write_text(text, encoding="utf-8")
                return
            # The catalog was written before the reference that names it.
            assert json.loads(catalog_path.read_text()) == replacement
            raise error

        monkeypatch.setattr(managed_files, "_privileged_replace", fail_toml)
        with pytest.raises(RuntimeError):
            codex.write_tool_config(
                {"workspace": WS, "codex_static_models": ["gpt-6"], "codex_default_model": "gpt-6"}
            )

        assert not system_path.exists()
        assert catalog_path.read_text() == original_catalog

    @pytest.mark.parametrize("concurrent_edit", [False, True])
    def test_catalog_rollback_failure_is_reported(self, tmp_path, monkeypatch, concurrent_edit):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        # Drift the file away so the next configure must recreate it through the privileged
        # write; a foreign reference there would be the administrator's to keep.
        system_path.unlink()
        replacement = {"models": [{"slug": "gpt-6"}]}
        external = {"models": [{"slug": "admin-model"}]}
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: replacement)
        monkeypatch.setattr(codex, "_explicit_configure", True)

        def fail_toml(path, text):
            if path != system_path:
                Path(path).write_text(text, encoding="utf-8")
                return
            if concurrent_edit:
                catalog_path.write_text(json.dumps(external))
            else:

                def fail_rollback(*args, **kwargs):
                    raise PermissionError("rollback denied")

                monkeypatch.setattr(managed_files, "reconcile_privileged_files", fail_rollback)
            raise PermissionError("TOML denied")

        monkeypatch.setattr(managed_files, "_privileged_replace", fail_toml)
        with pytest.raises(RuntimeError, match="companion rollback also failed"):
            codex.write_tool_config(
                {"workspace": WS, "codex_static_models": ["gpt-6"], "codex_default_model": "gpt-6"}
            )

        assert not system_path.exists()
        assert json.loads(catalog_path.read_text()) == (
            external if concurrent_edit else replacement
        )

    @pytest.mark.parametrize("failure", ["catalog", "toml"])
    def test_failed_revert_retains_backup_and_can_retry(self, tmp_path, monkeypatch, failure):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        original_toml = system_path.read_text()
        original_catalog = catalog_path.read_text()
        # A second user starts with their own empty backup history.
        backups = tmp_path / "second-user" / "managed-backups"
        monkeypatch.setattr(managed_files, "MANAGED_BACKUP_DIR", backups)
        monkeypatch.setattr(
            managed_files, "MANAGED_BACKUP_MANIFEST_PATH", backups / "manifest.json"
        )
        codex.write_tool_config({"workspace": WS})
        without_catalog = system_path.read_text()

        def denied(*args, **kwargs):
            raise PermissionError("revert denied")

        with monkeypatch.context() as failing:
            if failure == "catalog":
                failing.setattr(managed_files, "reconcile_privileged_files", denied)
            else:
                failing.setattr(managed_files, "_privileged_replace", denied)
            with pytest.raises(RuntimeError):
                codex.revert_managed_config()

        assert system_path.read_text() == without_catalog
        assert not catalog_path.exists()
        assert "codex-native-config" in json.loads((backups / "manifest.json").read_text())["files"]
        codex.revert_managed_config()
        assert system_path.read_text() == original_toml
        assert catalog_path.read_text() == original_catalog
        assert json.loads((backups / "manifest.json").read_text())["files"] == {}

    def test_system_catalog_and_native_config_share_one_backup_and_revert_cleanly(
        self, tmp_path, monkeypatch
    ):
        """Both `_reconcile_system_catalog` and `reconcile_codex_native_config` write the system
        config.toml under `codex-native-config` so revert has one backup record and leaves no empty
        file behind."""
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
        monkeypatch.setattr(managed_files, "CODEX_SYSTEM_CONFIG_PATH", system_path)
        monkeypatch.setattr(
            managed_files,
            "CODEX_SYSTEM_REQUIREMENTS_PATH",
            system_path.with_name("requirements.toml"),
        )
        monkeypatch.setattr(codex, "_explicit_configure", True)
        from ucode.managed_config import normalize_managed_config

        manifest_data = normalize_managed_config(
            {
                "spec_version": 1,
                "enabled_agents": [
                    {
                        "agent": "CODING_AGENT_CODEX",
                        "config": {
                            "agent_native_config": {
                                "codex": {"config": {"approval_policy": "on-request"}}
                            }
                        },
                    }
                ],
            }
        )
        state = {
            "workspace": WS,
            "codex_static_models": ["gpt-5"],
            "codex_native_config_manifest": manifest_data,
        }

        codex.write_tool_config(state)

        doc = read_toml_safe(system_path)
        assert doc["model_catalog_json"] == str(catalog_path)
        assert doc["approval_policy"] == "on-request"
        backup_files = json.loads(
            managed_files.MANAGED_BACKUP_MANIFEST_PATH.read_text(encoding="utf-8")
        )["files"]
        assert "codex-native-config" in backup_files
        assert "codex-system-catalog" not in backup_files

        codex.revert_managed_config()
        assert not system_path.exists()
        assert not catalog_path.exists()

    def test_failed_first_catalog_install_removes_unreferenced_file(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS})
        monkeypatch.setattr(codex, "_explicit_configure", True)

        def denied(path, text):
            if path != system_path:
                Path(path).write_text(text, encoding="utf-8")
                return
            assert catalog_path.exists()
            raise PermissionError("TOML denied")

        monkeypatch.setattr(managed_files, "_privileged_replace", denied)
        with pytest.raises(RuntimeError):
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        assert not system_path.exists()
        assert not catalog_path.exists()

    @pytest.mark.parametrize("existing_reference", [False, True])
    def test_revert_preserves_another_writers_catalog(
        self, tmp_path, monkeypatch, existing_reference
    ):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        if existing_reference:
            codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
            backups = tmp_path / "second-user" / "managed-backups"
            monkeypatch.setattr(managed_files, "MANAGED_BACKUP_DIR", backups)
            monkeypatch.setattr(
                managed_files, "MANAGED_BACKUP_MANIFEST_PATH", backups / "manifest.json"
            )
        monkeypatch.setattr(
            codex, "prepare_codex_catalog", lambda *a, **kw: {"models": [{"slug": "gpt-6"}]}
        )
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-6"]})
        external = {"models": [{"slug": "admin-model"}]}
        catalog_path.write_text(json.dumps(external))

        codex.revert_managed_config()

        assert json.loads(catalog_path.read_text()) == external
        assert managed_path.exists() is existing_reference

    @pytest.mark.parametrize("restored", [True, False])
    def test_revert_removes_managed_catalog_once_unreferenced(
        self, tmp_path, monkeypatch, restored
    ):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        # Without ug's backup record (another user configured, or ~/.ucode was wiped), revert
        # restores nothing; deleting the catalog the file still names would break every user's Codex.
        if not restored:
            monkeypatch.setattr(
                managed_files, "MANAGED_BACKUP_MANIFEST_PATH", tmp_path / "missing.json"
            )

        codex.revert_managed_config()

        assert catalog_path.exists() is not restored

    @pytest.mark.parametrize(
        ("state", "kwargs"),
        [({"codex_static_models": ["gpt-6"]}, {}), ({}, {"provider": "main.default.openai"})],
    )
    def test_headless_launch_repairs_stale_managed_catalog(
        self, tmp_path, monkeypatch, state, kwargs
    ):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        new_catalog = {"models": [{"slug": "gpt-6", "visibility": "list"}]}
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: new_catalog)
        # No terminal: only a changed model list makes the run write the machine-wide files.
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)

        codex.write_tool_config({"workspace": WS, **state}, **kwargs)

        if state:
            assert read_toml_safe(system_path)["model_catalog_json"] == str(catalog_path)
            assert json.loads(catalog_path.read_text()) == new_catalog
        else:
            assert "model_catalog_json" not in read_toml_safe(system_path)
            assert not catalog_path.exists()

    def test_headless_launch_leaves_catalog_with_only_new_metadata(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})
        # A Codex upgrade changes model details, not the admin's list: no sudo, no failed launch.
        upgraded = {"models": [{"slug": "gpt-5", "visibility": "list", "context_window": 1}]}
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: upgraded)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)
        monkeypatch.setattr(
            codex, "reconcile_privileged_files", lambda *a, **k: pytest.fail("wrote catalog")
        )

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert json.loads(catalog_path.read_text()) == self.CATALOG

    def test_configure_refreshes_same_slug_catalog_and_preserves_other_keys(
        self, tmp_path, monkeypatch
    ):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        system_path = self._system_config_path(managed_path)
        monkeypatch.setattr(codex, "CODEX_MODEL_CATALOG_PATH", tmp_path / "app-catalog.json")
        previous = {
            "models": [
                {
                    "slug": "gpt-5",
                    "visibility": "list",
                    "multi_agent_tools_in_code_mode": False,
                }
            ]
        }
        prepared = codex_catalog.build_codex_catalog(
            [{"slug": "gpt-5", "display_name": "GPT 5", "visibility": "list"}], ["gpt-5"]
        )
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        catalog_path.write_text(json.dumps(previous), encoding="utf-8")
        system_path.write_text(
            f"model_catalog_json = {json.dumps(str(catalog_path))}\n"
            '\n[custom]\nkeep = "value"\n'
            '\n[mcp_servers.admin]\nurl = "https://admin.example/mcp"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "prepare_codex_catalog", lambda *a, **kw: prepared)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert json.loads(catalog_path.read_text()) == prepared
        system = read_toml_safe(system_path)
        assert system["model_catalog_json"] == str(catalog_path)
        assert system["custom"] == {"keep": "value"}
        assert system["mcp_servers"]["admin"] == {"url": "https://admin.example/mcp"}

    def test_global_flag_rejects_relay_legacy_and_missing_managed_file(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        managed_files.set_machine_wide_only(True)

        with pytest.raises(RuntimeError, match="ChatGPT subscription relay"):
            codex.write_tool_config({"workspace": WS}, provider="cat.s.mps", relayed=True)
        monkeypatch.setattr(codex, "_use_legacy_layout", lambda: True)
        with pytest.raises(RuntimeError, match="read only per-user settings"):
            codex.write_tool_config({"workspace": WS})
        monkeypatch.setattr(codex, "_use_legacy_layout", lambda: False)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: None)
        with pytest.raises(RuntimeError, match="no machine-wide Codex settings"):
            codex.write_tool_config({"workspace": WS})
        assert not config_path.exists()
        assert not managed_path.exists()

    def test_relayed_writes_proxyless_provider_and_skips_managed_file(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        config_path.parent.mkdir(parents=True)
        config_path.write_text(
            '[model_providers.Databricks]\nauth = { command = "old" }\n', encoding="utf-8"
        )
        marked = []
        monkeypatch.setattr(
            codex, "mark_managed_file_verified", lambda *a, **k: marked.append(k.get("scope"))
        )
        state = {"workspace": WS}

        codex.write_tool_config(state, provider="cat.s.mps", relayed=True)

        provider = read_toml_safe(config_path)["model_providers"][
            codex.CODEX_APP_RELAY_PROVIDER_NAME
        ]
        assert provider["requires_openai_auth"] is True
        assert "auth" not in provider
        assert not managed_path.exists()
        assert marked == ["relay-compatible"]
        assert state["codex_relayed"] is True

        marked.clear()
        codex.write_tool_config(state, provider="cat.s.mps")
        provider = read_toml_safe(config_path)["model_providers"]["Databricks"]
        assert "requires_openai_auth" not in provider
        assert "auth" in provider
        assert "codex_relayed" not in state

    @pytest.mark.parametrize("provider", [None, "cat.s.mps"])
    @pytest.mark.parametrize("filename", ["managed_config.toml", "requirements.toml"])
    def test_configure_unlocks_relay_without_removing_gateway_auth(
        self, tmp_path, monkeypatch, services, provider, filename
    ):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path = managed_path.with_name(filename)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        managed_path.parent.mkdir(parents=True)
        baseline = '[mcp_servers.admin]\nurl = "https://admin.example/mcp"\n'
        managed_path.write_text(baseline)
        state = codex.write_tool_config({"workspace": WS})
        assert "auth" in read_toml_safe(managed_path)["model_providers"]["Databricks"]
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        monkeypatch.setattr(codex, "_launch_token", lambda *a, **k: "token")
        monkeypatch.setattr(
            databricks,
            "codex_model_service_relay_lookup",
            lambda *a, **k: databricks.RelayLookup.RELAYED,
        )

        original = read_toml_safe(managed_path)["model_providers"]["Databricks"].copy()
        monkeypatch.setattr(codex, "_explicit_configure", True)
        if provider is None:
            assert codex.use_model_service_relay(
                state, "cat.s.seat", configuring=True, selected_only=False
            ).relayed
        codex.write_tool_config(state, provider=provider, relayed=True)

        managed = read_toml_safe(managed_path)
        assert "model_provider" not in managed
        assert managed["model_providers"]["Databricks"] == original
        assert managed["mcp_servers"]["admin"]["url"] == "https://admin.example/mcp"
        assert read_toml_safe(config_path)["model_providers"][codex.CODEX_APP_RELAY_PROVIDER_NAME][
            "requires_openai_auth"
        ]
        codex.revert_managed_config()
        assert read_toml_safe(managed_path) == tomlkit.parse(baseline)

    @pytest.mark.parametrize(
        ("header_name", "user_agent"),
        [("User-Agent", "company/1"), ("uSeR-aGeNt", "ucode/10.0 telemetry/1.0")],
    )
    def test_windows_relay_keeps_existing_non_ug_user_agent(
        self, tmp_path, monkeypatch, services, header_name, user_agent
    ):
        self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        provider = {
            "name": "Databricks Unity Gateway",
            "base_url": f"{WS}/ai-gateway/codex/v1",
            "wire_api": "responses",
            "auth": {"command": "/opt/ug", "args": ["auth-token"]},
            "http_headers": {header_name: user_agent, "X-Team": "eng"},
            "env_http_headers": dict(codex._LAUNCH_ROUTING_HEADER_ENV_VARS),
        }
        path.parent.mkdir(parents=True)
        path.write_text(tomlkit.dumps({"model_providers": {"Databricks": provider}}))
        before = path.read_bytes()

        codex.write_tool_config({"workspace": WS}, provider="cat.s.mps", relayed=True)

        assert read_toml_safe(path)["model_providers"]["Databricks"] == provider
        assert path.read_bytes() == before

    @pytest.mark.parametrize(
        "blocker",
        [
            "original",
            "modified",
            "opted_out",
            "published",
            "missing_record",
            "last_applied_file",
            "original_existed",
            "owned_paths",
        ],
    )
    def test_relay_migration_preserves_auth_policy(self, tmp_path, monkeypatch, blocker):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        if blocker == "original":
            managed_path.parent.mkdir(parents=True)
            managed_path.write_text('model_provider = "enterprise"\n')
        codex.write_tool_config({"workspace": WS})
        if blocker == "modified":
            doc = read_toml_safe(managed_path)
            doc["model_provider"] = "enterprise"
            managed_path.write_text(tomlkit.dumps(doc))
        if blocker == "opted_out":
            monkeypatch.setattr(codex, "managed_settings_skipped", lambda: True)
        if blocker == "published":
            monkeypatch.setattr(managed_files, "published_agent_config_used", lambda: True)
        if blocker == "missing_record":
            managed_files.MANAGED_BACKUP_MANIFEST_PATH.unlink()
        if blocker in ("last_applied_file", "original_existed", "owned_paths"):
            manifest_path = managed_files.MANAGED_BACKUP_MANIFEST_PATH
            manifest = json.loads(manifest_path.read_text())
            del manifest["files"]["codex"][blocker]
            manifest_path.write_text(json.dumps(manifest))
        before = managed_path.read_bytes()

        assert codex._prepare_managed_relay(managed_path, {"workspace": WS})

        assert managed_path.read_bytes() == before

    @pytest.mark.parametrize("failure", ["login", "privilege"])
    def test_failed_configure_preserves_gateway_auth(self, tmp_path, monkeypatch, failure):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        state = codex.write_tool_config({"workspace": WS})
        original = managed_path.read_bytes()
        monkeypatch.setattr(codex, "_explicit_configure", True)

        def fail(*args, **kwargs):
            raise RuntimeError("login failed") if failure == "login" else PermissionError("no sudo")

        monkeypatch.setattr(
            codex, "_ensure_chatgpt_login", fail if failure == "login" else lambda _: None
        )
        if failure == "privilege":
            monkeypatch.setattr(managed_files, "_privileged_replace", fail)
        with pytest.raises(RuntimeError):
            codex.write_tool_config(state, relayed=True)
        assert managed_path.read_bytes() == original
        assert not managed_files.CODEX_SYSTEM_CONFIG_PATH.exists()

    def test_relay_migration_preserves_concurrent_policy_change(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        codex.write_tool_config({"workspace": WS})
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        dumps = tomlkit.dumps
        policy = 'model_provider = "enterprise"\n'

        def edit_while_rendering(doc):
            managed_path.write_text(policy)
            return dumps(doc)

        monkeypatch.setattr(tomlkit, "dumps", edit_while_rendering)

        if codex.current_os() is managed_files.OS.WINDOWS:
            with pytest.raises(RuntimeError, match="managed settings changed"):
                codex._prepare_managed_relay(managed_path, {"workspace": WS})
        else:
            assert codex._prepare_managed_relay(managed_path, {"workspace": WS})

        assert managed_path.read_text() == policy

    def test_dry_run_configure_preserves_auth_without_login(self, tmp_path, monkeypatch):
        from ucode import config_io

        _, managed_path = self._patch(tmp_path, monkeypatch)
        state = codex.write_tool_config({"workspace": WS})
        original = managed_path.read_bytes()
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(config_io, "_dry_run", True)
        monkeypatch.setattr(
            codex, "_ensure_chatgpt_login", lambda _: pytest.fail("dry-run must not log in")
        )

        codex.write_tool_config(state, relayed=True)

        assert managed_path.read_bytes() == original
        assert not managed_files.CODEX_SYSTEM_CONFIG_PATH.exists()

    @pytest.mark.parametrize("entry_point", ["explicit_service", "static_list", "provider"])
    def test_requirements_blocker_preserves_ug_auth(self, tmp_path, monkeypatch, entry_point):
        _, path = self._patch(tmp_path, monkeypatch)
        state = codex.write_tool_config({"workspace": WS})
        requirements = path.with_name("requirements.toml")
        requirements.write_text('[model_providers.DatabricksRelay]\nname = "company policy"\n')
        before = path.read_bytes(), requirements.read_bytes()
        assert "auth" in read_toml_safe(path)["model_providers"]["Databricks"]

        if entry_point == "provider":
            with pytest.raises(RuntimeError, match="requirements.toml"):
                codex.write_tool_config(state, provider="cat.s.mps", relayed=True)
        else:
            state["codex_static_models"] = ["cat.s.seat"]
            monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
            monkeypatch.setattr(codex, "relay_model_services", lambda *a, **kw: ["cat.s.seat"])
            if entry_point == "explicit_service":
                with pytest.raises(RuntimeError, match="requirements.toml"):
                    codex.use_model_service_relay(
                        state, "cat.s.seat", configuring=False, selected_only=False
                    )
            else:
                assert not codex.use_model_service_relay(
                    state, None, configuring=False, selected_only=False
                ).relayed

        assert (path.read_bytes(), requirements.read_bytes()) == before

    def test_relayed_rejects_managed_provider_override(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path.parent.mkdir(parents=True)
        managed_path.write_text(
            'model_provider = "Databricks"\n[model_providers.Databricks]\nbase_url = "x"\n',
            encoding="utf-8",
        )

        with pytest.raises(RuntimeError, match=r"model_provider.*ug configure"):
            codex.write_tool_config({"workspace": WS}, provider="cat.s.mps", relayed=True)

        # requirements.toml replaces the whole entry, so even a name-only one would drop the relay.
        requirements = tmp_path / "ProgramData" / "requirements.toml"
        requirements.parent.mkdir(parents=True)
        requirements.write_text('[model_providers.DatabricksRelay]\nname = "x"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: requirements)
        with pytest.raises(RuntimeError, match=r"define model_providers\.DatabricksRelay at"):
            codex.write_tool_config({"workspace": WS}, provider="cat.s.mps", relayed=True)

    def test_relayed_state_requires_relay_compatible_scope(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        scopes = []
        monkeypatch.setattr(
            codex,
            "managed_file_is_verified",
            lambda state, tool, path, required_scope=None: scopes.append(required_scope) or True,
        )
        codex.managed_config_is_current({"codex_relayed": True})
        assert scopes == ["relay-compatible"]

    def test_windows_writes_requirements_shaped_config(self, tmp_path, monkeypatch):
        config_path, _ = self._patch(tmp_path, monkeypatch)
        managed_path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)

        codex.write_tool_config(
            {"workspace": WS, "codex_models": ["gpt-5"], "codex_default_model": "gpt-5"}
        )

        doc = read_toml_safe(managed_path)
        assert doc["model_provider"] == "Databricks"
        # requirements.toml ignores `model` and replaces the provider entry wholesale, so
        # launch-specific header overrides must come from the environment instead of `-c`.
        assert "model" not in doc
        assert doc["model_providers"]["Databricks"]["env_http_headers"] == {
            codex.MODEL_PROVIDER_SERVICE_HEADER: "UG_CODEX_MODEL_PROVIDER_SERVICE",
            codex.MODEL_SERVICE_PARENT_SCHEMA_HEADER: "UG_CODEX_MODEL_SERVICE_PARENT_SCHEMA",
            codex.SMART_ROUTER_RECIPE_HEADER: "UG_CODEX_SMART_ROUTER_RECIPE",
            codex.AI_GATEWAY_REQUEST_TAGS_HEADER: "UG_CODEX_REQUEST_TAGS",
            "User-Agent": "UG_CODEX_USER_AGENT",
        }
        assert "User-Agent" not in doc["model_providers"]["Databricks"].get("http_headers", {})
        profile = read_toml_safe(config_path)
        assert profile["model"] == "gpt-5"
        assert "env_http_headers" not in profile["model_providers"]["Databricks"]

    def test_requirements_without_static_user_agent_maps_the_environment(self):
        provider = {"http_headers": {"X-Team": "eng"}}
        codex.set_requirements_headers(provider, {})
        assert provider["http_headers"] == {"X-Team": "eng"}
        assert provider["env_http_headers"] == {
            **codex._LAUNCH_ROUTING_HEADER_ENV_VARS,
            "User-Agent": "UG_CODEX_USER_AGENT",
        }

    def test_requirements_keep_mixed_case_user_agents_when_one_is_non_ug(self):
        headers = {
            "User-Agent": "ucode/1.0 codex/0.180.0",
            "user-agent": "company/1",
        }
        provider = {"http_headers": dict(headers)}
        codex.set_requirements_headers(provider, {})
        assert provider["http_headers"] == headers
        assert provider["env_http_headers"] == codex._LAUNCH_ROUTING_HEADER_ENV_VARS

    @pytest.mark.parametrize(
        "user_agent",
        [
            "ucode/1.0 codex/0.1 (old; x86)",
            "ucode/managed codex/managed (old; x86; mdm)",
            "admin/1",
            "ucode/10.0 telemetry/1.0",
        ],
    )
    def test_windows_old_user_agent_lock_is_byte_identical(self, tmp_path, monkeypatch, user_agent):
        self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        state = {"workspace": WS}
        if user_agent in {"admin/1", "ucode/10.0 telemetry/1.0"}:
            state["codex_http_headers"] = {"user-agent": user_agent}
        codex.write_tool_config(state)
        doc = tomlkit.parse(path.read_text())
        provider = doc["model_providers"]["Databricks"]
        provider["env_http_headers"].pop("User-Agent", None)
        provider.setdefault("http_headers", {})["user-agent"] = user_agent
        path.write_text(tomlkit.dumps(doc))
        before = path.read_bytes()
        monkeypatch.setattr(codex, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.180.0")
        monkeypatch.setattr("ucode.telemetry.client_platform", lambda: "(new os; arm64)")
        codex.write_tool_config(state)
        assert path.read_bytes() == before

    def test_windows_old_lock_with_routing_headers_stays_byte_identical(
        self, tmp_path, monkeypatch
    ):
        self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        monkeypatch.setattr(codex.smart_routing_v2, "smart_routing_enabled", lambda *a, **kw: True)
        monkeypatch.setattr(codex, "configured_router_name", lambda: "task_v3")
        state = {"workspace": WS}
        codex.write_tool_config(state)
        doc = tomlkit.parse(path.read_text())
        provider = doc["model_providers"]["Databricks"]
        provider["env_http_headers"].pop("User-Agent", None)
        headers = provider.setdefault("http_headers", {})
        headers[codex.SMART_ROUTER_RECIPE_HEADER] = "task_v3"
        headers["User-Agent"] = "ucode/1.0 codex/0.1 (old; x86)"
        path.write_text(tomlkit.dumps(doc))
        before = path.read_bytes()
        monkeypatch.setattr(codex, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.180.0")
        codex.write_tool_config(state)
        assert path.read_bytes() == before
        assert (
            read_toml_safe(path)["model_providers"]["Databricks"]["http_headers"][
                codex.SMART_ROUTER_RECIPE_HEADER
            ]
            == "task_v3"
        )

    def test_windows_admin_user_agent_equal_to_ug_stays_static_across_upgrades(
        self, tmp_path, monkeypatch
    ):
        self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        monkeypatch.setattr(codex, "ug_version", lambda: "1.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.180.0")
        admin_ua = codex._codex_user_agent()
        state = {"workspace": WS, "codex_http_headers": {"uSeR-aGeNt": admin_ua}}
        codex.write_tool_config(state)
        provider = read_toml_safe(path)["model_providers"]["Databricks"]
        assert provider["http_headers"]["uSeR-aGeNt"] == admin_ua
        assert "User-Agent" not in provider["env_http_headers"]
        before = path.read_bytes()
        monkeypatch.setattr(codex, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda _: "0.181.0")
        codex.write_tool_config(state)
        assert path.read_bytes() == before

    def test_windows_requirements_keep_configured_routing_headers(self, tmp_path, monkeypatch):
        self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        monkeypatch.setattr(codex.smart_routing_v2, "smart_routing_enabled", lambda *a, **kw: True)
        monkeypatch.setattr(codex, "configured_router_name", lambda: "task_v3")
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", '{"team":"data"}')
        state = {
            "workspace": WS,
            "codex_http_headers": {
                "databricks-model-provider-service": "admin",
                "databricks-model-service-parent-schema": "admin",
                "databricks-smart-router-recipe": "admin",
                "databricks-ai-gateway-request-tags": "admin",
            },
        }
        codex.write_tool_config(state, parent_schema="main.saved")
        provider = read_toml_safe(path)["model_providers"]["Databricks"]
        headers = {key.casefold(): value for key, value in provider.get("http_headers", {}).items()}
        assert codex.MODEL_PROVIDER_SERVICE_HEADER.casefold() not in headers
        for header in (
            codex.MODEL_SERVICE_PARENT_SCHEMA_HEADER,
            codex.SMART_ROUTER_RECIPE_HEADER,
            codex.AI_GATEWAY_REQUEST_TAGS_HEADER,
        ):
            assert headers[header.casefold()] == "admin"
        assert provider["env_http_headers"] == {
            **codex._LAUNCH_ROUTING_HEADER_ENV_VARS,
            "User-Agent": "UG_CODEX_USER_AGENT",
        }

    @pytest.mark.parametrize("source", ["router", "tags", "parent"])
    def test_windows_requirements_keep_composed_routing(self, tmp_path, monkeypatch, source):
        profile, _ = self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        monkeypatch.setattr(
            codex.smart_routing_v2, "smart_routing_enabled", lambda *a, **kw: source == "router"
        )
        monkeypatch.setattr(codex, "configured_router_name", lambda: "task_v3")
        if source == "tags":
            monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", '{"team":"data"}')
        codex.write_tool_config(
            {"workspace": WS}, parent_schema="main.saved" if source == "parent" else None
        )
        expected = {
            "router": codex.SMART_ROUTER_RECIPE_HEADER,
            "tags": codex.AI_GATEWAY_REQUEST_TAGS_HEADER,
            "parent": codex.MODEL_SERVICE_PARENT_SCHEMA_HEADER,
        }[source]
        profile_headers = read_toml_safe(profile)["model_providers"]["Databricks"]["http_headers"]
        assert expected in profile_headers
        provider = read_toml_safe(path)["model_providers"]["Databricks"]
        assert provider["http_headers"][expected] == profile_headers[expected]
        assert (
            provider["env_http_headers"][expected]
            == codex._LAUNCH_ROUTING_HEADER_ENV_VARS[expected]
        )

    @pytest.mark.parametrize("admin_ua", ["admin/1", "ucode/10.0 telemetry/1.0"])
    def test_windows_admin_user_agent_and_provider_change(self, tmp_path, monkeypatch, admin_ua):
        self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        state = {"workspace": WS}
        codex.write_tool_config(state)
        doc = tomlkit.parse(path.read_text())
        provider = doc["model_providers"]["Databricks"]
        del provider["env_http_headers"]["User-Agent"]
        provider.setdefault("http_headers", {})["User-Agent"] = "ucode/1.0 codex/0.1 (old; x86)"
        path.write_text(tomlkit.dumps(doc))
        codex.write_tool_config({**state, "codex_http_headers": {"X-Team": "eng"}})
        provider = read_toml_safe(path)["model_providers"]["Databricks"]
        assert provider["http_headers"] == {"X-Team": "eng"}
        assert provider["env_http_headers"]["User-Agent"] == "UG_CODEX_USER_AGENT"
        codex.write_tool_config({**state, "codex_http_headers": {"user-agent": admin_ua}})
        provider = read_toml_safe(path)["model_providers"]["Databricks"]
        assert provider["http_headers"]["user-agent"] == admin_ua
        assert "User-Agent" not in provider["env_http_headers"]

    def test_windows_removed_admin_ug_shaped_user_agent_uses_environment(
        self, tmp_path, monkeypatch
    ):
        self._patch(tmp_path, monkeypatch)
        path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        admin_ua = "ucode/10.0 telemetry/1.0"
        codex.write_tool_config({"workspace": WS, "codex_http_headers": {"User-Agent": admin_ua}})
        before = read_toml_safe(path)["model_providers"]["Databricks"]
        assert before["http_headers"]["User-Agent"] == admin_ua
        assert "User-Agent" not in before["env_http_headers"]
        codex.write_tool_config({"workspace": WS})
        provider = read_toml_safe(path)["model_providers"]["Databricks"]
        assert "User-Agent" not in provider.get("http_headers", {})
        assert provider["env_http_headers"]["User-Agent"] == "UG_CODEX_USER_AGENT"

    def test_windows_requirements_change_keeps_the_locked_provider(self, tmp_path, monkeypatch):
        # Codex blocks every open chat once the provider entry in requirements.toml changes.
        from ucode.managed_config import normalize_managed_config

        self._patch(tmp_path, monkeypatch)
        managed_path = tmp_path / "ProgramData" / "requirements.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "_explicit_configure", True)

        def state(modes: list[str]) -> dict:
            native = {"codex": {"requirements": {"allowed_sandbox_modes": modes}}}
            agent = {"agent": "CODING_AGENT_CODEX", "config": {"agent_native_config": native}}
            manifest = normalize_managed_config({"spec_version": 1, "enabled_agents": [agent]})
            return {
                "workspace": WS,
                "codex_models": ["gpt-5"],
                "codex_native_config_manifest": manifest,
            }

        codex.write_tool_config(state(["read-only"]))
        doc = tomlkit.parse(managed_path.read_text())
        locked = doc["model_providers"]["Databricks"]
        del locked["env_http_headers"]["User-Agent"]
        locked.setdefault("http_headers", {})["User-Agent"] = "ucode/1.0 codex/0.1 (old; x86)"
        managed_path.write_text(tomlkit.dumps(doc))
        provider = read_toml_safe(managed_path)["model_providers"]["Databricks"]
        monkeypatch.setattr(codex, "ug_version", lambda: "1.1")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.135.0")
        monkeypatch.setattr("ucode.telemetry.client_platform", lambda: "(new os; arm64)")
        codex.write_tool_config(state(["workspace-write"]))

        doc = read_toml_safe(managed_path)
        assert doc["allowed_sandbox_modes"] == ["workspace-write"]
        assert doc["model_providers"]["Databricks"] == provider

    @pytest.mark.parametrize("opt_out", ["env", "user_scope"])
    def test_skip_env_bypasses_managed_config(self, tmp_path, monkeypatch, opt_out):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        if opt_out == "env":
            monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        else:
            managed_files.set_config_scope("user")
        # A privileged write must never be attempted when the developer opted out.
        monkeypatch.setattr(
            codex, "reconcile_managed_file", lambda *a, **kw: pytest.fail("must not write managed")
        )

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        # The per-user config is still written; the OS-managed file is left untouched.
        assert read_toml_safe(config_path)["model_provider"] == "Databricks"
        assert not managed_path.exists()

    def test_skip_env_trusts_a_stale_managed_file(self, tmp_path, monkeypatch):
        """The opt-out trusts whatever OS-managed file exists: no check, no write, no error."""
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        stale = (
            'model_provider = "Databricks"\n'
            "[model_providers.Databricks]\n"
            'base_url = "https://old-workspace.databricks.com/ai-gateway/openai/v1"\n'
        )
        managed_path.write_text(stale, encoding="utf-8")
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")
        monkeypatch.setattr(
            codex, "reconcile_managed_file", lambda *a, **kw: pytest.fail("must not write managed")
        )

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert config_path.exists()
        assert managed_path.read_text(encoding="utf-8") == stale

    def test_user_scope_launches_over_stale_managed_override(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(
            'model_provider = "Databricks"\n'
            "[model_providers.Databricks]\n"
            'base_url = "https://old-workspace.databricks.com/ai-gateway/openai/v1"\n',
            encoding="utf-8",
        )
        managed_files.set_config_scope("user")

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert read_toml_safe(config_path)["model_provider"] == "Databricks"
        assert "old-workspace" in managed_path.read_text(encoding="utf-8")

    def test_skip_env_no_error_without_stale_override(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert read_toml_safe(config_path)["model_provider"] == "Databricks"
        assert not managed_path.exists()

    @pytest.mark.parametrize("previous_provider", ["ucode-databricks", "databricks"])
    def test_reconfigure_selects_databricks_in_existing_profile_and_managed_config(
        self, tmp_path, monkeypatch, previous_provider
    ):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        for path in (config_path, managed_path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                f'model_provider = "{previous_provider}"\n'
                f'[model_providers.{previous_provider}]\nname = "Previous ug provider"\n'
            )

        codex.write_tool_config({"workspace": WS})

        for path in (config_path, managed_path):
            doc = read_toml_safe(path)
            assert doc["model_provider"] == "Databricks"
            assert doc["model_providers"]["Databricks"]["base_url"].startswith(WS)
            assert "auth" in doc["model_providers"]["Databricks"]

    def test_managed_config_preserves_other_keys(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(
            'model = "my-own"\napproval_policy = "on-request"\n', encoding="utf-8"
        )
        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state)

        doc = read_toml_safe(managed_path)
        # ucode removes its stale model pin, but other keys already in the managed file survive.
        assert doc["approval_policy"] == "on-request"
        assert "model" not in doc

    def _sudo_counting_env(self, tmp_path, monkeypatch, *, non_interactive=False):
        """Real reconcile flow (semantic no-op check included) with sudo writes counted."""
        config_path = tmp_path / ".codex" / "ucode.config.toml"
        managed_path = tmp_path / "etc-codex" / "managed_config.toml"
        sudo_writes: list[str] = []
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "codex-ucode-config.backup.toml")
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: not non_interactive)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
        monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
        monkeypatch.setattr(managed_files.sys.stdin, "isatty", lambda: not non_interactive)
        monkeypatch.setattr(managed_files, "MANAGED_BACKUP_DIR", tmp_path / "managed-backups")
        monkeypatch.setattr(
            managed_files, "MANAGED_BACKUP_MANIFEST_PATH", tmp_path / "managed-backups" / "m.json"
        )

        if non_interactive:
            monkeypatch.setattr(
                managed_files,
                "_print_managed_write_permission",
                lambda *args: pytest.fail("headless repair must not ask for a password"),
            )

        def _write(target, text):
            assert target in (
                managed_path,
                managed_path.with_name(codex.MANAGED_MODEL_CATALOG_NAME),
                managed_files.CODEX_SYSTEM_CONFIG_PATH,
                managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH,
            )
            sudo_writes.append(text)
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            Path(target).write_text(text, encoding="utf-8")

        monkeypatch.setattr(managed_files, "_sudo_replace", _write)
        monkeypatch.setattr(managed_files, "_privileged_remove", lambda path: path.unlink())
        monkeypatch.setitem(
            managed_files._SUDO_REPLACE_TARGETS,
            managed_files.OS.LINUX,
            frozenset({managed_path.with_name(codex.MANAGED_MODEL_CATALOG_NAME)}),
        )
        return managed_path, sudo_writes

    def test_reapply_unchanged_config_invokes_no_sudo(self, tmp_path, monkeypatch):
        # Codex parity: repeated launches with an unchanged config reach a fixed point with no
        # further privileged writes.
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state)
        baseline = len(sudo_writes)
        assert baseline >= 1
        first_bytes = managed_path.read_bytes()
        codex.write_tool_config(state)
        codex.write_tool_config(state)
        assert len(sudo_writes) == baseline  # semantic no-op: no additional privileged writes
        assert managed_path.read_bytes() == first_bytes

    def test_admin_unrelated_edit_invokes_no_sudo(self, tmp_path, monkeypatch):
        # An admin's unrelated top-level key is preserved and does not force a ug rewrite.
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state)
        baseline = len(sudo_writes)
        # Prepend an unrelated top-level key (valid TOML: bare keys precede table headers).
        managed_path.write_text(
            'approval_policy = "on-request"\n' + managed_path.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        before = managed_path.read_bytes()
        codex.write_tool_config(state)
        assert len(sudo_writes) == baseline  # unrelated edit did not force a rewrite
        assert managed_path.read_bytes() == before
        assert read_toml_safe(managed_path)["approval_policy"] == "on-request"

    @pytest.mark.parametrize(
        ("ug_version", "agent_version"),
        [("1.0", "0.135.0"), ("1.0", "unknown"), ("1.1", "0.134.0")],
    )
    def test_version_only_user_agent_change_invokes_no_sudo(
        self, tmp_path, monkeypatch, ug_version, agent_version
    ):
        # Only ug's User-Agent version tokens changed: keep the managed file (accepted telemetry
        # lag) and refresh the private config, which needs no sudo.
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "ug_version", lambda: "1.0")
        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state)
        baseline = len(sudo_writes)
        before = managed_path.read_bytes()
        monkeypatch.setattr(codex, "ug_version", lambda: ug_version)
        monkeypatch.setattr(codex, "agent_version", lambda binary: agent_version)

        codex.write_tool_config(state)

        assert len(sudo_writes) == baseline
        assert managed_path.read_bytes() == before
        private = read_toml_safe(codex.CODEX_CONFIG_PATH)
        provider = private["model_providers"][codex.CODEX_MODEL_PROVIDER_NAME]
        assert (
            provider["http_headers"]["User-Agent"]
            == f"ucode/{ug_version} codex/{agent_version} {client_platform()}"
        )

    def test_version_only_user_agent_change_is_not_a_noninteractive_conflict(
        self, tmp_path, monkeypatch
    ):
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state)
        before = managed_path.read_bytes()
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "unknown")

        codex.write_tool_config(state)  # must not raise "cannot be applied non-interactively"

        assert managed_path.read_bytes() == before

    def test_user_agent_change_with_real_change_writes(self, tmp_path, monkeypatch):
        managed_path, sudo_writes = self._sudo_counting_env(tmp_path, monkeypatch)
        state = {"workspace": WS, "codex_models": ["gpt-5"]}
        codex.write_tool_config(state)
        baseline = len(sudo_writes)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.135.0")
        state["codex_http_headers"] = {"x-team": "eng-ml"}

        codex.write_tool_config(state)

        assert len(sudo_writes) == baseline + 1
        headers = read_toml_safe(managed_path)["model_providers"][codex.CODEX_MODEL_PROVIDER_NAME][
            "http_headers"
        ]
        assert headers["x-team"] == "eng-ml"
        assert headers["User-Agent"].endswith(f" codex/0.135.0 {client_platform()}")

    def test_provider_settings_stay_launch_scoped(self, tmp_path, monkeypatch):
        config_path, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(
            'model_catalog_json = "/tmp/stale.json"\n\n'
            "[model_providers.Databricks.http_headers]\n"
            'Databricks-Model-Provider-Service = "main.default.stale"\n',
            encoding="utf-8",
        )

        codex.write_tool_config(
            {"workspace": WS, "codex_models": ["gpt-5"]},
            provider="main.default.openai",
        )

        local_headers = read_toml_safe(config_path)["model_providers"]["Databricks"]["http_headers"]
        managed = read_toml_safe(managed_path)
        managed_headers = managed["model_providers"]["Databricks"]["http_headers"]
        assert codex.MODEL_PROVIDER_SERVICE_HEADER not in local_headers
        assert codex.MODEL_PROVIDER_SERVICE_HEADER not in managed_headers
        assert managed["model_catalog_json"] == "/tmp/stale.json"

    def test_noninteractive_uses_local_config_when_managed_config_is_compatible(
        self, tmp_path, monkeypatch
    ):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)
        state = {"workspace": WS, "codex_models": ["gpt-5"]}

        codex.write_tool_config(state)

        assert not managed_path.exists()

    def test_noninteractive_compatible_managed_config_is_read_only(self, tmp_path, monkeypatch):
        managed_path, sudo_writes = self._sudo_counting_env(
            tmp_path, monkeypatch, non_interactive=True
        )
        original = 'approval_policy = "on-request"\n'
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(original, encoding="utf-8")
        before = managed_files.managed_file_fingerprint(managed_path)
        state = {"workspace": WS, "codex_models": ["gpt-5"]}

        codex.write_tool_config(state)

        assert read_toml_safe(codex.CODEX_CONFIG_PATH)["model_provider"] == "Databricks"
        assert managed_files.read_managed_file(managed_path) == original
        assert managed_files.managed_file_fingerprint(managed_path) == before
        assert sudo_writes == []
        assert not managed_files.MANAGED_BACKUP_DIR.exists()
        assert state["managed_file_fingerprints"]["codex"]["scope"] == "local-compatible"
        assert codex.managed_config_is_current(state)

    def test_headless_setup_outside_configure_warns_that_the_machine_file_was_not_updated(
        self, tmp_path, monkeypatch
    ):
        # `ug configure` itself always attempts the write; see the explicit-configure tests below.
        managed_path, sudo_writes = self._sudo_counting_env(
            tmp_path, monkeypatch, non_interactive=True
        )
        warnings: list[str] = []
        monkeypatch.setattr(managed_files, "print_warning", warnings.append)

        with managed_files.managed_write_batch(["Codex"]):
            codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert sudo_writes == []
        assert not managed_path.exists()
        assert (
            f"{managed_path} wasn't updated: this run has no terminal to approve sudo. Run `ug configure` to update it."
            in warnings
        )

    def _headless_configure(self, tmp_path, monkeypatch):
        """A headless `ug configure`: no terminal, and the real write policy."""
        managed_path, sudo_writes = self._sudo_counting_env(
            tmp_path, monkeypatch, non_interactive=True
        )
        monkeypatch.setattr(codex, "managed_writes_allowed", managed_files.managed_writes_allowed)
        managed_files.request_explicit_managed_writes()
        return managed_path, sudo_writes

    def test_headless_configure_writes_the_machine_file(self, tmp_path, monkeypatch):
        # Same path as an interactive configure; the write itself settles privilege.
        managed_path, sudo_writes = self._headless_configure(tmp_path, monkeypatch)

        with managed_files.managed_write_batch(["Codex"]):
            codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert len(sudo_writes) == 1
        assert read_toml_safe(managed_path)["model_provider"] == codex.CODEX_MODEL_PROVIDER_NAME

    def test_headless_configure_fails_when_the_machine_file_cannot_be_written(
        self, tmp_path, monkeypatch
    ):
        # No silent fallback to per-user settings: the error names the ways to make it work.
        managed_path, _sudo_writes = self._headless_configure(tmp_path, monkeypatch)

        def denied(target, _text):
            raise CalledProcessError(1, ["sudo", "-n"], stderr="sudo: a password is required")

        monkeypatch.setattr(managed_files, "_sudo_replace", denied)

        with (
            pytest.raises(managed_files.ManagedFileWriteUnavailable) as raised,
            managed_files.managed_write_batch(["Codex"]),
        ):
            codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        message = str(raised.value)
        assert str(managed_path) in message
        assert "sudo: a password is required" in message
        assert "as root" in message and "`--user`" in message

    def test_noninteractive_repairs_conflicting_managed_config_without_prompting(
        self, tmp_path, monkeypatch
    ):
        managed_path, sudo_writes = self._sudo_counting_env(
            tmp_path, monkeypatch, non_interactive=True
        )
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        original = 'model_provider = "enterprise"\napproval_policy = "on-request"\n'
        managed_path.write_text(original, encoding="utf-8")
        state = {"workspace": WS, "codex_models": ["gpt-5"]}

        codex.write_tool_config(state)

        written = read_toml_safe(managed_path)
        local_provider = read_toml_safe(codex.CODEX_CONFIG_PATH)["model_providers"]["Databricks"]
        assert written["model_provider"] == "Databricks"
        assert written["approval_policy"] == "on-request"
        assert written["model_providers"]["Databricks"] == local_provider
        assert len(sudo_writes) == 1

    def test_invalid_managed_toml_is_not_modified(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text("[invalid", encoding="utf-8")

        with pytest.raises(RuntimeError, match="Cannot safely update Codex managed settings"):
            codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert managed_path.read_text(encoding="utf-8") == "[invalid"

    def test_sudo_failure_uses_local_config_when_managed_config_is_compatible(
        self, tmp_path, monkeypatch
    ):
        config_path, _ = self._patch(tmp_path, monkeypatch)
        warnings: list[str] = []
        verified: list[dict] = []

        def deny_managed_write(*args, **kwargs):
            raise managed_files.ManagedFileWriteUnavailable("sudo denied")

        monkeypatch.setattr(
            codex,
            "reconcile_managed_file",
            deny_managed_write,
        )
        monkeypatch.setattr(codex, "print_warning_err", warnings.append)
        monkeypatch.setattr(
            codex,
            "mark_managed_file_verified",
            lambda *args, **kwargs: verified.append(kwargs),
        )

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert config_path.exists()
        assert "continuing with local settings" in warnings[0]
        assert verified == [{"scope": "local-compatible"}]

    @pytest.mark.parametrize("interactive", [False, True])
    def test_sudo_failure_remains_fatal_when_managed_config_conflicts(
        self, tmp_path, monkeypatch, interactive
    ):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text('model_provider = "enterprise"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: interactive)

        def deny_managed_write(*args, **kwargs):
            raise managed_files.ManagedFileWriteUnavailable("sudo denied")

        monkeypatch.setattr(
            codex,
            "reconcile_managed_file",
            deny_managed_write,
        )

        with pytest.raises(managed_files.ManagedFileWriteUnavailable, match="sudo denied"):
            codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

    def test_desktop_tracing_lifecycle(self, tmp_path, monkeypatch, services):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.LINUX)
        app_path = codex._legacy_config_path()
        app_path.parent.mkdir(parents=True, exist_ok=True)
        app_path.write_text('[otel]\nenvironment = "existing"\n')
        tracing = {"workspace": WS, "codex_otel_tracing": True}

        # Without a working service, setup only warns and Codex settings stay untouched.
        with monkeypatch.context() as broken:
            broken.setattr(
                background_service,
                "_run",
                Mock(side_effect=RuntimeError("no systemd user manager")),
            )
            codex.write_tool_config(dict(tracing))
        assert read_toml_safe(app_path)["otel"] == {"environment": "existing"}

        codex.write_tool_config(dict(tracing))
        exporter = codex._otel_proxy_overlay(background_service.url("/codex-otel/v1/traces"))[
            "otel"
        ]
        assert read_toml_safe(app_path)["otel"] == {"environment": "existing", **exporter}
        # The managed file would outrank a `ug codex` session's own -c exporter.
        assert "otel" not in read_toml_safe(managed_path)
        assert background_service.listeners() == {"codex-otel": _otel_listener(WS)}
        assert background_service.installed(background_service.SERVICE)

        codex.write_tool_config(dict(tracing))
        newer = "https://newer.databricks.com"
        codex.write_tool_config({**tracing, "workspace": newer})
        assert background_service.listeners() == {"codex-otel": _otel_listener(newer)}
        assert read_toml_safe(app_path)["otel"] == {"environment": "existing", **exporter}

        codex.write_tool_config({"workspace": newer})
        assert read_toml_safe(app_path)["otel"] == {"environment": "existing"}
        assert background_service.listeners() == {}
        assert not background_service.installed(background_service.SERVICE)

        foreign = "http://127.0.0.1:4318/v1/traces"
        app_path.write_text(f'[otel.trace_exporter.otlp-http]\nendpoint = "{foreign}"\n')
        codex.write_tool_config({**tracing, "workspace": newer})
        assert read_toml_safe(app_path)["otel"]["trace_exporter"]["otlp-http"] == {
            "endpoint": foreign
        }
        assert background_service.listeners() == {}

        app_path.unlink()
        codex.write_tool_config(dict(tracing))
        assert codex.revert_legacy_shared_config() is True
        assert "otel" not in read_toml_safe(app_path)
        assert background_service.listeners() == {}
        assert not background_service.installed(background_service.SERVICE)

    @pytest.mark.parametrize("schema", [None, "main.team"])
    def test_desktop_model_service_relay_lifecycle(self, tmp_path, monkeypatch, services, schema):
        managed, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.LINUX)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-login")
        catalog = {"models": [{"slug": "main.team.mixed"}, {"slug": "main.team.stored"}]}
        discover = Mock(return_value=catalog)
        monkeypatch.setattr(codex, "_fetch_codex_model_catalog", discover)
        monkeypatch.setattr(codex, "_launch_token", lambda *args: "workspace-token")
        lookup = Mock(return_value=["main.team.mixed"])
        monkeypatch.setattr(codex, "relay_model_services", lookup)
        monkeypatch.setattr(codex, "prepare_codex_catalog", Mock(return_value=catalog))
        monkeypatch.setattr(codex, "validate_codex_catalog", Mock())
        state = {"workspace": WS}
        if not schema:
            state["codex_static_models"] = codex.catalog_slugs(catalog)

        def configure():
            return codex.write_tool_config(dict(state), parent_schema=schema, relayed=not schema)

        assert bool(configure().get("codex_relayed")) is (schema is None)
        cli_config = read_toml_safe(codex.CODEX_CONFIG_PATH)
        cli_provider = cli_config["model_providers"][cli_config["model_provider"]]
        assert ("auth" in cli_provider) is bool(schema)
        assert cli_provider.get("requires_openai_auth", False) is (schema is None)
        app_path = codex._legacy_config_path()
        doc = read_toml_safe(app_path)
        block = doc["model_providers"][doc["model_provider"]]
        assert block["base_url"] == background_service.url("/codex-relay/v1")
        assert block["requires_openai_auth"] and "auth" not in block
        assert codex.MODEL_PROVIDER_SERVICE_HEADER not in block["http_headers"]
        assert "gateway_oauth" not in block
        if schema:
            assert block["http_headers"][codex.MODEL_SERVICE_PARENT_SCHEMA_HEADER] == schema
            discover.assert_called_once()
            assert lookup.call_args.args[1] == codex.catalog_slugs(catalog)
        else:
            discover.assert_not_called()
        path = Path(doc["model_catalog_json"])
        assert json.loads(path.read_text()) == catalog
        managed_doc = read_toml_safe(managed)
        assert "model_provider" not in managed_doc
        assert "auth" in managed_doc["model_providers"]["Databricks"]
        assert background_service.listeners() == {
            "codex-relay": _relay_listener(WS, model_service=True)
        }
        configure()
        assert read_toml_safe(app_path) == doc

        if not schema:
            # A repeat configure under UG_SKIP_CODEX_CATALOG_BUILD must leave the relay
            # catalog file and its app reference exactly as they are.
            catalog_bytes = path.read_bytes()
            with pytest.MonkeyPatch.context() as skip:
                skip.setattr(
                    codex, "prepare_codex_catalog", Mock(side_effect=RuntimeError("no build"))
                )
                skip.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")
                configure()
            assert read_toml_safe(app_path) == doc
            assert path.read_bytes() == catalog_bytes

        monkeypatch.setattr(codex, "_explicit_configure", False)
        configured = managed.read_bytes()
        with pytest.MonkeyPatch.context() as launch_patch:
            launch_patch.setattr(
                managed_files,
                "_privileged_replace",
                lambda *args: pytest.fail("launch must not write machine auth"),
            )
            codex.write_tool_config(dict(state), parent_schema=schema)
        assert managed.read_bytes() == configured
        registered = background_service.listeners()
        monkeypatch.setattr(codex, "workspace_headers", lambda _ws: {"X-Databricks-Org-Id": "222"})
        assert not codex._sync_desktop_tracing(WS)
        assert background_service.listeners() == registered
        codex.sync_app_model_catalog({"models": [{"slug": "another-workspace"}]})
        codex.write_tool_config({"workspace": "https://other.example"})
        assert "model_provider" not in read_toml_safe(managed)
        assert "auth" in read_toml_safe(managed)["model_providers"]["Databricks"]
        codex.detach_app_model_catalog()
        assert read_toml_safe(app_path)["model_catalog_json"] == str(path)
        assert json.loads(path.read_text()) == catalog
        assert codex.revert_legacy_shared_config()
        assert background_service.listeners() == {}
        assert not background_service.installed(background_service.SERVICE)
        assert not path.exists()
        assert "model_catalog_json" not in read_toml_safe(app_path)

    def test_skip_env_var_still_removes_a_torn_down_relay(self, tmp_path, monkeypatch, services):
        managed, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.LINUX)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-login")
        monkeypatch.setattr(codex, "_launch_token", lambda *args: "workspace-token")
        catalog = {"models": [{"slug": "main.team.mixed"}]}
        monkeypatch.setattr(codex, "prepare_codex_catalog", Mock(return_value=catalog))
        state = {"workspace": WS, "codex_static_models": codex.catalog_slugs(catalog)}

        codex.write_tool_config(dict(state), relayed=True)

        app_path = codex._legacy_config_path()
        relay_catalog = codex._desktop_relay_catalog_path()
        doc = read_toml_safe(app_path)
        assert doc["model_provider"] == codex.CODEX_APP_RELAY_PROVIDER_NAME
        assert doc["model_catalog_json"] == str(relay_catalog)
        assert json.loads(relay_catalog.read_text()) == catalog

        monkeypatch.setattr(
            codex, "prepare_codex_catalog", Mock(side_effect=RuntimeError("no build"))
        )
        monkeypatch.setattr(codex, "relay_model_services", Mock(return_value=[]))
        monkeypatch.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")
        codex.write_tool_config(dict(state))

        doc = read_toml_safe(app_path)
        assert codex.CODEX_APP_RELAY_PROVIDER_NAME not in (doc.get("model_providers") or {})
        assert doc.get("model_provider") != codex.CODEX_APP_RELAY_PROVIDER_NAME
        assert "model_catalog_json" not in doc
        assert not relay_catalog.exists()

    def test_skip_env_var_keeps_a_legacy_lock_reference(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        self._patch_catalog(tmp_path, monkeypatch, managed_path)
        catalog_path = self._managed_catalog(managed_path)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(f"model_catalog_json = {json.dumps(str(catalog_path))}\n")
        catalog_path.write_text(json.dumps(self.CATALOG), encoding="utf-8")
        catalog_before = catalog_path.read_bytes()
        monkeypatch.setattr(
            codex, "prepare_codex_catalog", Mock(side_effect=RuntimeError("no build"))
        )
        monkeypatch.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")

        codex.write_tool_config({"workspace": WS, "codex_static_models": ["gpt-5"]})

        assert read_toml_safe(managed_path)["model_catalog_json"] == str(catalog_path)
        assert catalog_path.read_bytes() == catalog_before

    def test_skip_env_var_still_builds_for_a_saved_model_location(self, tmp_path, monkeypatch):
        _, managed_path = self._patch(tmp_path, monkeypatch)
        catalog_path = self._patch_catalog(tmp_path, monkeypatch, managed_path)
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text(f"model_catalog_json = {json.dumps(str(catalog_path))}\n")
        catalog_path.write_text(json.dumps(self.CATALOG), encoding="utf-8")
        builds = []
        monkeypatch.setattr(
            codex, "prepare_codex_catalog", lambda *a, **k: builds.append(a) or self.CATALOG
        )
        monkeypatch.setattr(codex, "launch_token", lambda *a, **k: "token")
        monkeypatch.setenv(constants.UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")
        state = {"workspace": WS, "codex_static_models": ["gpt-5"]}

        codex.write_tool_config(dict(state), parent_schema="main.team")

        # A saved model location disables the skip, so the build runs and the legacy
        # lock reference is cleared exactly as without the var.
        assert len(builds) == 1
        assert "model_catalog_json" not in read_toml_safe(managed_path)
        with_location = {**state, "model_locations": {"codex": "main.team"}}
        assert str(codex.CODEX_MODEL_CATALOG_PATH) in codex.configured_paths(with_location)
        assert str(codex.CODEX_MODEL_CATALOG_PATH) not in codex.configured_paths(dict(state))
        # A launch drops the saved location from its arguments; the skip stays off anyway.
        codex.write_tool_config(dict(with_location))
        assert len(builds) == 2
        assert read_toml_safe(codex.CODEX_CONFIG_PATH)["model_catalog_json"] == str(
            codex.CODEX_MODEL_CATALOG_PATH
        )

    @pytest.mark.parametrize(
        "failure", ["_launch_token", "_fetch_codex_model_catalog", "validate_codex_catalog"]
    )
    def test_schema_reconfigure_keeps_existing_managed_auth(
        self, tmp_path, monkeypatch, services, failure
    ):
        managed, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.LINUX)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-login")
        monkeypatch.setattr(codex, "_launch_token", lambda *args: "workspace-token")
        discover = Mock(return_value={"models": [{"slug": "main.team.mixed"}]})
        monkeypatch.setattr(codex, "_fetch_codex_model_catalog", discover)
        lookup = Mock(return_value=["main.team.mixed"])
        monkeypatch.setattr(codex, "relay_model_services", lookup)
        monkeypatch.setattr(codex, "validate_codex_catalog", Mock())
        state = codex.write_tool_config({"workspace": WS})
        assert read_toml_safe(managed)["model_provider"] == "Databricks"
        gateway = read_toml_safe(managed)["model_providers"]["Databricks"]

        state = codex.write_tool_config(state, parent_schema="main.team")

        assert discover.called
        assert lookup.called
        assert not state.get("codex_relayed")
        assert "model_provider" not in read_toml_safe(managed)
        updated = read_toml_safe(managed)["model_providers"]["Databricks"]
        assert updated["auth"] == gateway["auth"]
        assert updated["base_url"] == gateway["base_url"]
        assert updated["http_headers"][codex.MODEL_SERVICE_PARENT_SCHEMA_HEADER] == "main.team"
        assert codex._desktop_relay_catalog_path().exists()
        assert background_service.listeners() == {
            "codex-relay": _relay_listener(WS, model_service=True)
        }

        paths = (
            managed,
            codex.CODEX_CONFIG_PATH,
            codex._legacy_config_path(),
            codex._desktop_relay_catalog_path(),
            background_service.config_path(),
            background_service.service_path(background_service.SERVICE),
            managed_files.CODEX_SYSTEM_CONFIG_PATH,
            managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH,
        )
        configured = {path: path.read_bytes() if path.exists() else None for path in paths}
        with pytest.MonkeyPatch.context() as failed_discovery:
            failed_discovery.setattr(
                codex, failure, Mock(side_effect=RuntimeError("discovery unavailable"))
            )
            with pytest.raises(RuntimeError, match="preserved"):
                codex.write_tool_config(dict(state), parent_schema="main.team")
        assert {path: path.read_bytes() if path.exists() else None for path in paths} == configured

        codex.write_tool_config(dict(state), parent_schema="main.team")
        assert {path: path.read_bytes() if path.exists() else None for path in paths} == configured

    def test_invalid_desktop_schema_catalog_keeps_cli_workspace_auth(
        self, tmp_path, monkeypatch, capsys
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-login")
        monkeypatch.setattr(codex, "_launch_token", lambda *args: "workspace-token")
        monkeypatch.setattr(
            codex,
            "_fetch_codex_model_catalog",
            lambda *args, **kwargs: {"models": [{"slug": "main.team.mixed"}]},
        )
        monkeypatch.setattr(
            codex, "relay_model_services", lambda *args, **kwargs: ["main.team.mixed"]
        )
        monkeypatch.setattr(
            codex, "validate_codex_catalog", Mock(side_effect=RuntimeError("invalid catalog"))
        )
        state = codex.write_tool_config({"workspace": WS}, parent_schema="main.team")
        assert not state.get("codex_relayed")
        assert "auth" in read_toml_safe(codex.CODEX_CONFIG_PATH)["model_providers"]["Databricks"]
        assert "invalid catalog" in " ".join(capsys.readouterr().err.split())
        assert not codex._desktop_relay_catalog_path().exists()

    @pytest.mark.parametrize(
        "value",
        [
            'model_providers = "edited"',
            '[model_providers]\nDatabricksRelay = "edited"',
            '[model_providers.DatabricksRelay]\ngateway_oauth = "edited"',
            '[model_providers.DatabricksRelay.gateway_oauth]\ncredential_export = "edited"',
        ],
    )
    def test_tracing_preserves_hand_edited_desktop_provider(
        self, tmp_path, monkeypatch, services, value
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        path = codex._legacy_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        background_service.enable(_relay_listener(WS, model_service=True))
        enable = Mock()
        monkeypatch.setattr(background_service, "enable", enable)
        assert not codex._sync_desktop_tracing(WS)
        assert path.read_text() == value
        enable.assert_not_called()

    def test_revert_detaches_relay_catalog_after_provider_table_is_removed(
        self, tmp_path, monkeypatch
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        path = codex._legacy_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        catalog = codex._desktop_relay_catalog_path()
        catalog.parent.mkdir(parents=True, exist_ok=True)
        catalog.write_text('{"models":[]}')
        path.write_text(
            tomlkit.dumps(
                {
                    "model_provider": "DatabricksRelay",
                    "model_catalog_json": str(catalog),
                    "projects": {"mine": {"trust_level": "trusted"}},
                }
            )
        )
        assert codex.revert_legacy_shared_config()
        assert read_toml_safe(path) == {"projects": {"mine": {"trust_level": "trusted"}}}
        assert not catalog.exists()

    @pytest.mark.parametrize("inactive", [False, True])
    def test_reconfigure_removes_old_credential_export(
        self, tmp_path, monkeypatch, services, inactive
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        app_path = codex._legacy_config_path()
        app_path.parent.mkdir(parents=True, exist_ok=True)
        app = {
            "model_provider": "mine" if inactive else "DatabricksRelay",
            "projects": {"mine": {"trust_level": "trusted"}},
            "model_providers": {
                "DatabricksRelay": {
                    "gateway_oauth": {
                        "credential_export": {
                            "command": "ug",
                            "args": ["codex-desktop-relay-token", "--host", WS, "--port", "43198"],
                        }
                    }
                }
            },
        }
        if inactive:
            app["model_providers"]["mine"] = {"name": "mine", "base_url": "https://mine.example"}
        app_path.write_text(tomlkit.dumps(app))
        codex.write_tool_config({"workspace": WS}, relayed=True)
        updated = read_toml_safe(app_path)
        provider = updated["model_providers"][updated["model_provider"]]
        assert "gateway_oauth" not in provider
        assert updated["projects"] == app["projects"]
        if inactive:
            assert updated["model_providers"] == {"mine": app["model_providers"]["mine"]}
        else:
            assert provider["requires_openai_auth"] and "auth" not in provider
            assert provider["base_url"] == background_service.url("/codex-relay/v1")

    def test_providerless_relay_retries_listener_cleanup_after_config_write(
        self, tmp_path, monkeypatch
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        cleanup = Mock(side_effect=[RuntimeError("busy"), True])
        monkeypatch.setattr(background_service, "disable", cleanup)
        path = codex._legacy_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            'model_provider = "DatabricksRelay"\n[model_providers.DatabricksRelay]\nrequires_openai_auth = true\n'
        )
        state = {"workspace": WS}
        codex._sync_desktop_relay(
            state,
            WS,
            None,
            parent_schema=None,
            catalog=None,
            model_service_relay=False,
        )
        assert "model_provider" not in read_toml_safe(path)
        write = Mock()
        monkeypatch.setattr(codex, "write_toml_file", write)
        codex._sync_desktop_relay(
            state,
            WS,
            None,
            parent_schema=None,
            catalog=None,
            model_service_relay=False,
        )
        assert [call.args for call in cleanup.call_args_list] == [("codex-relay",)] * 2
        write.assert_not_called()

    def test_desktop_relay_lifecycle(self, tmp_path, monkeypatch, services):
        managed_path, _ = self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.LINUX)
        app_path = codex._legacy_config_path()
        app_path.parent.mkdir(parents=True, exist_ok=True)
        relayed = {"workspace": WS}

        # Like Claude Desktop, a launch's --provider never changes the app; only `ug configure` does.
        codex.write_tool_config(dict(relayed), provider="cat.s.mps", relayed=True)
        assert not app_path.exists() and background_service.listeners() == {}
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")
        codex.write_tool_config(dict(relayed), provider="cat.s.mps", relayed=True)
        provider = read_toml_safe(app_path)["model_providers"]["DatabricksRelay"]
        assert read_toml_safe(app_path)["model_provider"] == "DatabricksRelay"
        assert provider["base_url"] == background_service.url("/codex-relay/v1")
        assert provider["requires_openai_auth"] is True
        assert "auth" not in provider
        assert provider["http_headers"][codex.MODEL_PROVIDER_SERVICE_HEADER] == "cat.s.mps"
        assert background_service.listeners() == {
            "codex-relay": _relay_listener(WS, model_service=False)
        }

        # A different workspace's CLI discovery cannot pin its picker to Desktop's direct relay.
        app_before = app_path.read_bytes()
        monkeypatch.setattr(codex, "_explicit_configure", False)
        other_catalog = {"models": [{"slug": "other.workspace.model"}]}
        codex.sync_app_model_catalog(other_catalog)
        assert app_path.read_bytes() == app_before
        assert json.loads(codex.CODEX_MODEL_CATALOG_PATH.read_text()) == other_catalog
        monkeypatch.setattr(codex, "_explicit_configure", True)

        # The URL is stable across reconfigures, and tracing shares the one service.
        codex.write_tool_config(
            {**relayed, "codex_otel_tracing": True}, provider="cat.s.mps", relayed=True
        )
        assert read_toml_safe(app_path)["model_providers"]["DatabricksRelay"] == provider
        assert set(background_service.listeners()) == {"codex-otel", "codex-relay"}
        assert read_toml_safe(app_path)["otel"]["trace_exporter"]

        # Dropping relay keeps the service for tracing and removes only ug's provider entries.
        codex.write_tool_config({**relayed, "codex_otel_tracing": True})
        doc = read_toml_safe(app_path)
        assert "model_provider" not in doc and "model_providers" not in doc
        assert background_service.listeners() == {"codex-otel": _otel_listener(WS)}

        managed_path.unlink(missing_ok=True)  # a non-relayed run owns it; relay refuses that file
        codex.write_tool_config(dict(relayed), provider="cat.s.mps", relayed=True)
        codex.write_tool_config(dict(relayed))
        assert background_service.listeners() == {}
        assert not background_service.installed(background_service.SERVICE)
        assert "model_providers" not in read_toml_safe(app_path)

        managed_path.unlink(missing_ok=True)
        codex.write_tool_config(dict(relayed), provider="cat.s.mps", relayed=True)
        assert codex.revert_legacy_shared_config() is True
        assert "model_providers" not in read_toml_safe(app_path)
        assert background_service.listeners() == {}

        # The name marks the entry as ug's, so it is replaced even after its service is lost.
        codex.write_tool_config(dict(relayed), provider="cat.s.mps", relayed=True)
        background_service.config_path().unlink()
        codex.write_tool_config(dict(relayed), provider="cat.s.mps", relayed=True)
        relay = read_toml_safe(app_path)["model_providers"]["DatabricksRelay"]
        assert relay["base_url"] == background_service.url("/codex-relay/v1")
        assert background_service.listeners() == {
            "codex-relay": _relay_listener(WS, model_service=False)
        }

        # A traced launch in another workspace leaves the service, and so the relay, on this one.
        monkeypatch.setattr(codex, "_explicit_configure", False)
        codex.write_tool_config({"workspace": "https://other.example", "codex_otel_tracing": True})
        assert background_service.listeners() == {
            "codex-relay": _relay_listener(WS, model_service=False)
        }

        # Removal writes the config first, so a failed write keeps the relay served.
        monkeypatch.setattr(codex, "write_toml_file", Mock(side_effect=OSError("denied")))
        assert (
            codex._sync_desktop_relay(
                {},
                WS,
                None,
                parent_schema=None,
                catalog=None,
                model_service_relay=False,
            )
            is False
        )
        assert "codex-relay" in background_service.listeners()

    @pytest.mark.parametrize("long_path", [False, True], ids=["standard", "long-path"])
    def test_desktop_relay_preserves_user_provider_and_dry_run(
        self, tmp_path, monkeypatch, capsys, long_path
    ):
        monkeypatch.setattr(ui.err_console, "_width", 4096)
        if long_path:
            # Align the warning with Rich's default 80-column wrap boundary.
            extra = (130 - len(str(tmp_path / ".codex/config.toml")) - 1) % 80 or 80
            tmp_path = tmp_path / ("x" * extra)
        self._sudo_counting_env(tmp_path, monkeypatch)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files.OS.LINUX)
        app_path = codex._legacy_config_path()
        app_path.parent.mkdir(parents=True, exist_ok=True)
        user = 'model_provider = "mine"\n[model_providers.mine]\nbase_url = "https://x"\n'
        app_path.write_text(user)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")

        codex.write_tool_config({"workspace": WS}, provider="cat.s.mps", relayed=True)
        assert app_path.read_text() == user
        assert "model provider" in capsys.readouterr().err
        assert background_service.listeners() == {}

        app_path.write_text("")
        monkeypatch.setattr(codex, "is_dry_run", lambda: True)
        assert (
            codex._sync_desktop_relay(
                {},
                WS,
                "cat.s.mps",
                parent_schema=None,
                catalog=None,
                model_service_relay=False,
            )
            is False
        )
        assert app_path.read_text() == ""

    @staticmethod
    def _install_legacy_service(monkeypatch, target, relay_flag):
        """The per-feature service an earlier ug installed for the Codex app, in its own format."""
        monkeypatch.setattr(codex, "current_os", lambda: target)
        monkeypatch.setattr(background_service, "current_os", lambda: target)
        marker = background_service.MARKER
        argv = ["otel-proxy", "--host", WS, *relay_flag, "--port", "43199"]
        argv += ["--workspace-id", "1234"]
        path = background_service.service_path(background_service.LEGACY_SERVICES[0])
        path.parent.mkdir(parents=True, exist_ok=True)
        if target == managed_files.OS.MACOS:
            text = plistlib.dumps(
                {
                    "Label": "com.databricks.ug-codex-otel",
                    "ProgramArguments": ["/opt/ug", *argv],
                    "EnvironmentVariables": {"PATH": "/opt/homebrew/bin"},
                    "RunAtLoad": True,
                    "KeepAlive": {"SuccessfulExit": False},
                }
            ).decode()
            path.write_text(text.replace("<plist", f"<!-- {marker} -->\n<plist", 1))
        elif target == managed_files.OS.WINDOWS:
            args = " ".join(["-m", "ucode.cli", *argv])
            path.write_text(
                '<?xml version="1.0" encoding="UTF-16"?>\n<Task version="1.2">\n'
                f"  <RegistrationInfo><Description>{marker}</Description></RegistrationInfo>\n"
                '  <Actions Context="Author">\n    <Exec>\n'
                "      <Command>C:\\Python\\pythonw.exe</Command>\n"
                f"      <Arguments>{args}</Arguments>\n"
                "    </Exec>\n  </Actions>\n</Task>\n",
                encoding="utf-16",
            )
        else:
            path.write_text(
                f"{marker}\n[Service]\n"
                f'ExecStart="/opt/ug" otel-proxy --host "{WS}" '
                + " ".join([*relay_flag, "--port", "43199"])
                + ' "--workspace-id" "1234"\n'
                'Restart=on-failure\nRestartSec=1s\nEnvironment="PATH=/usr/bin"\n\n'
                "[Install]\nWantedBy=default.target\n"
            )
        assert background_service.installed(background_service.LEGACY_SERVICES[0])
        return path

    @staticmethod
    def _legacy_app_config(*, relay: bool) -> dict:
        app = codex._otel_proxy_overlay("http://127.0.0.1:43199/v1/traces")
        app["projects"] = {"mine": {"trust_level": "trusted"}}
        if relay:
            app["model_provider"] = "DatabricksRelay"
            app["model_providers"] = {
                "DatabricksRelay": {
                    "name": "Databricks",
                    "base_url": "http://127.0.0.1:43198/v1",
                    "requires_openai_auth": True,
                }
            }
        return app

    @pytest.mark.parametrize("mode", ["relay-port", "model-service-relay-port"])
    @pytest.mark.parametrize(
        "target", [managed_files.OS.LINUX, managed_files.OS.MACOS, managed_files.OS.WINDOWS]
    )
    def test_launch_moves_an_earlier_codex_service_to_the_background_service(
        self, tmp_path, monkeypatch, services, target, mode
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        legacy = self._install_legacy_service(monkeypatch, target, [f"--{mode}", "43198"])
        monkeypatch.setattr(codex, "workspace_id_args", lambda host: ["--workspace-id", "1234"])
        app_path = codex._legacy_config_path()
        app_path.parent.mkdir(parents=True, exist_ok=True)
        app_path.write_text(tomlkit.dumps(self._legacy_app_config(relay=True)))

        codex._sync_desktop_tracing(WS)

        assert not legacy.exists()
        assert background_service.listeners() == {
            "codex-relay": _relay_listener(
                WS, "1234", model_service=mode == "model-service-relay-port"
            ),
            "codex-otel": _otel_listener(WS, "1234"),
        }
        assert background_service.installed(background_service.SERVICE)
        doc = read_toml_safe(app_path)
        exporter = codex._otel_proxy_overlay(background_service.url("/codex-otel/v1/traces"))
        assert doc["otel"] == exporter["otel"]
        assert doc["model_provider"] == "DatabricksRelay"
        assert doc["model_providers"]["DatabricksRelay"]["base_url"] == background_service.url(
            "/codex-relay/v1"
        )
        assert doc["projects"] == {"mine": {"trust_level": "trusted"}}

        # Once moved, a launch leaves the Codex app's settings alone.
        before = app_path.read_bytes()
        assert not codex._sync_desktop_tracing(WS)
        assert app_path.read_bytes() == before

    def test_earlier_codex_service_nothing_points_at_is_only_removed(
        self, tmp_path, monkeypatch, services
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        legacy = self._install_legacy_service(monkeypatch, managed_files.OS.LINUX, [])
        app_path = codex._legacy_config_path()
        app_path.parent.mkdir(parents=True, exist_ok=True)
        foreign = (
            'model = "o3"\n[otel.trace_exporter.otlp-http]\nendpoint = "http://127.0.0.1:4318"\n'
        )
        app_path.write_text(foreign)

        assert not codex._sync_desktop_tracing(WS)

        assert not legacy.exists()
        assert background_service.listeners() == {}
        assert not background_service.installed(background_service.SERVICE)
        assert app_path.read_text() == foreign

    def test_revert_takes_out_an_earlier_codex_service_without_starting_the_background_service(
        self, tmp_path, monkeypatch, services
    ):
        self._sudo_counting_env(tmp_path, monkeypatch)
        legacy = self._install_legacy_service(
            monkeypatch, managed_files.OS.LINUX, ["--relay-port", "43198"]
        )
        app_path = codex._legacy_config_path()
        app_path.parent.mkdir(parents=True, exist_ok=True)
        app_path.write_text(tomlkit.dumps(self._legacy_app_config(relay=True)))

        assert codex.revert_legacy_shared_config() is True

        assert not legacy.exists()
        assert read_toml_safe(app_path) == {"projects": {"mine": {"trust_level": "trusted"}}}
        assert background_service.listeners() == {}
        assert not background_service.installed(background_service.SERVICE)
        assert not any(background_service.SERVICE.unit in argv for argv in services)

    @pytest.mark.parametrize("model_service", [False, True])
    def test_background_service_entry_points_serve_the_saved_workspace(
        self, monkeypatch, model_service
    ):
        from ucode.state import save_state

        save_state({"workspace": WS, "profile": "saved"})
        monkeypatch.setattr(codex, "_launch_token", lambda state, ws, **kw: f"{state['profile']}")
        otel_server, relay_server = object(), object()
        start_otel = Mock(return_value=(otel_server, Mock(), Mock()))
        start_relay = Mock(return_value=(relay_server, Mock(), Mock()))
        monkeypatch.setattr(gateway_proxy, "start_otel_proxy", start_otel)
        monkeypatch.setattr(gateway_proxy, "start_relay_proxy", start_relay)

        assert codex.otel_route({"host": WS, "workspace_id": None}, 24001) is otel_server
        assert start_otel.call_args.args[0] == WS
        assert start_otel.call_args.args[1](False) == "saved"
        assert start_otel.call_args.kwargs == {"port": 24001, "bind": False}

        args = {"host": WS, "workspace_id": None, "model_service": model_service}
        assert codex.relay_route(args, 24001) is relay_server
        assert start_relay.call_args.args[0] == WS
        assert start_relay.call_args.args[1](False) == "saved"
        assert start_relay.call_args.args[2] == 24001
        kwargs = start_relay.call_args.kwargs
        assert (kwargs["agent"], kwargs["bind"]) == ("codex", False)
        assert (kwargs["routes_to_subscription_relay"] is not None) is model_service

        with pytest.raises(RuntimeError, match="No saved configuration"):
            codex.otel_route({"host": "https://unsaved.example", "workspace_id": None}, 24001)


class TestWriteConfigBackup:
    """A re-configure must not snapshot the file ucode itself generated."""

    def _patch(self, monkeypatch, tmp_path):
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "backup.toml")
        monkeypatch.setattr("ucode.config_io.APP_DIR", tmp_path)
        monkeypatch.setattr(codex, "agent_version", lambda binary: "0.134.0")
        monkeypatch.setattr(codex, "save_state", lambda state: None)

    def test_first_configure_backs_up_user_owned_profile(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, tmp_path)
        (tmp_path / "ucode.config.toml").write_text("# user comment\n", encoding="utf-8")

        codex.write_tool_config({"workspace": WS, "codex_models": ["gpt-5"]})

        assert (tmp_path / "backup.toml").read_text(encoding="utf-8") == "# user comment\n"

    def test_reconfigure_does_not_back_up_generated_profile(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, tmp_path)
        state = {
            "workspace": WS,
            "codex_models": ["gpt-5"],
            # load_state after a first configure: ucode already manages this file.
            "managed_configs": {"codex": {"keys": [["model_provider"]]}},
        }

        codex.write_tool_config(state)

        assert not (tmp_path / "backup.toml").exists()

    def test_clear_model_preferences_does_not_back_up_generated_profile(
        self, tmp_path, monkeypatch
    ):
        self._patch(monkeypatch, tmp_path)
        (tmp_path / "ucode.config.toml").write_text('model = "system.ai.gpt-5"\n', encoding="utf-8")

        changed = codex.clear_model_preferences(
            {"workspace": WS, "managed_configs": {"codex": {"keys": []}}}
        )

        assert changed is True
        assert "model" not in read_toml_safe(tmp_path / "ucode.config.toml")
        assert not (tmp_path / "backup.toml").exists()


class TestCodexManagedMcpUsesManagedFile:
    def test_true_when_supported_and_interactive(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        monkeypatch.setattr(codex, "managed_files_supported", lambda: True)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        assert codex.managed_mcp_uses_managed_file() is True

    def test_false_without_a_codex_managed_path(self, monkeypatch):
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: None)
        monkeypatch.setattr(codex, "managed_files_supported", lambda: True)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        assert codex.managed_mcp_uses_managed_file() is False

    def test_false_when_non_interactive(self, monkeypatch):
        monkeypatch.setattr(codex, "managed_files_supported", lambda: True)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)
        assert codex.managed_mcp_uses_managed_file() is False

    def test_false_for_windows_requirements(self, monkeypatch, tmp_path):
        # requirements.toml's [mcp_servers] is an allowlist, not server definitions.
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: tmp_path / "requirements.toml"
        )
        monkeypatch.setattr(codex, "managed_files_supported", lambda: True)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)

        assert codex.managed_mcp_uses_managed_file() is False
        assert codex.reconcile_managed_mcp({}, {}) is False
        assert codex.read_managed_mcp_urls() == {}


class TestCodexManagedMcpEntriesPresent:
    @pytest.mark.parametrize(
        "contents,expected",
        [
            (None, False),
            ('model = "gpt-5"\n', False),
            ('[mcp_servers.fixture]\nurl = "https://ws.example.com/mcp"\n', True),
        ],
    )
    def test_reads_machine_entries(self, tmp_path, monkeypatch, contents, expected):
        path = tmp_path / "managed_config.toml"
        if contents is not None:
            path.write_text(contents)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        assert codex.managed_mcp_entries_present() is expected

    def test_malformed_machine_file_does_not_appear_empty(self, tmp_path, monkeypatch):
        path = tmp_path / "managed_config.toml"
        path.write_text("not valid = = toml")
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        with pytest.raises(RuntimeError, match="invalid TOML"):
            codex.managed_mcp_entries_present()


class TestCodexReconcileManagedMcp:
    URL = "https://w/ai-gateway/mcp-services/system.ai.github"
    ARGV = ["/opt/ug", "mcp-proxy", "--url", URL, "--host", WS]

    def _wire(self, monkeypatch, existing_text, captured):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(codex, "read_managed_file", lambda path: existing_text)
        monkeypatch.setattr(codex, "mark_managed_file_verified", lambda *a, **k: None)

        def fake_reconcile(path, desired_text, *, tool, display, owned_paths, **kwargs):
            captured.update(text=desired_text, tool=tool, owned_paths=owned_paths)

        monkeypatch.setattr(codex, "reconcile_managed_file", fake_reconcile)

    def test_writes_mcp_servers_preserving_model_keys(self, monkeypatch):
        import tomllib

        captured: dict = {}
        self._wire(monkeypatch, 'model_provider = "Databricks"\n', captured)
        used = codex.reconcile_managed_mcp(
            {}, {"system-ai-github": codex.managed_mcp_entry(self.ARGV)}
        )
        assert used is True
        doc = tomllib.loads(captured["text"])
        assert doc["model_provider"] == "Databricks"
        assert doc["mcp_servers"]["system-ai-github"]["command"] == "/opt/ug"
        assert doc["mcp_servers"]["system-ai-github"]["args"][:2] == ["mcp-proxy", "--url"]
        assert doc["mcp_servers"]["system-ai-github"]["env_vars"] == [
            "DATABRICKS_BEARER",
            "DATABRICKS_BEARER_COMMAND",
            "DATABRICKS_CONFIG_FILE",
        ]
        assert captured["owned_paths"] == [["mcp_servers"]]
        assert captured["tool"] == "codex"

    def test_drops_user_entry_of_the_other_transport(self, monkeypatch, tmp_path):
        # Codex merges the managed entry over a same-name user entry key by key, so a stdio user
        # copy under a managed HTTP one would carry both `command` and `url`.
        user_path = tmp_path / "config.toml"
        user_path.write_text(
            '[mcp_servers.stdio-now-http]\ncommand = "/opt/ug"\nargs = []\n\n'
            '[mcp_servers.same]\nurl = "u"\n\n[mcp_servers.mine]\ncommand = "x"\n',
            encoding="utf-8",
        )
        monkeypatch.setattr(codex, "user_mcp_config_path", lambda: user_path)
        self._wire(monkeypatch, None, {})
        http = codex.managed_mcp_http_entry("u", "client")
        codex.reconcile_managed_mcp({}, {"stdio-now-http": http, "same": http})
        assert set(read_toml_safe(user_path)["mcp_servers"]) == {"same", "mine"}

    def test_global_flag_keeps_user_entry_and_skips_the_conflicting_server(
        self, monkeypatch, tmp_path, capsys
    ):
        import tomllib

        user_path = tmp_path / "config.toml"
        original = '[mcp_servers.stdio-now-http]\ncommand = "/opt/ug"\nargs = []\n'
        user_path.write_text(original, encoding="utf-8")
        monkeypatch.setattr(codex, "user_mcp_config_path", lambda: user_path)
        captured: dict = {}
        self._wire(monkeypatch, None, captured)
        managed_files.set_machine_wide_only(True)
        http = codex.managed_mcp_http_entry("u", "client")

        codex.reconcile_managed_mcp({}, {"stdio-now-http": http, "other": http})

        assert user_path.read_text(encoding="utf-8") == original
        assert set(tomllib.loads(captured["text"])["mcp_servers"]) == {"other"}
        assert "stdio-now-http" in " ".join(capsys.readouterr().err.split())

    @pytest.mark.parametrize("machine_wide_only", [False, True])
    def test_denied_write_fails_only_a_global_run(self, monkeypatch, machine_wide_only):
        # Without --global the caller falls back to user scope; `--global` has none, so it fails.
        self._wire(monkeypatch, None, {})

        def deny(*a, **k):
            raise managed_files.ManagedFileWriteUnavailable("sudo denied")

        monkeypatch.setattr(codex, "reconcile_managed_file", deny)
        managed_files.set_machine_wide_only(machine_wide_only)
        servers = {"system-ai-github": codex.managed_mcp_entry(self.ARGV)}

        if machine_wide_only:
            with pytest.raises(managed_files.ManagedFileWriteUnavailable, match="sudo denied"):
                codex.reconcile_managed_mcp({}, servers)
        else:
            assert codex.reconcile_managed_mcp({}, servers) is False

    def test_empty_map_clears_table_preserving_model_keys(self, monkeypatch):
        import tomllib

        captured: dict = {}
        existing = 'model_provider = "Databricks"\n\n[mcp_servers.old]\ncommand = "x"\nargs = []\n'
        self._wire(monkeypatch, existing, captured)
        used = codex.reconcile_managed_mcp({}, {})
        assert used is True
        doc = tomllib.loads(captured["text"])
        assert "mcp_servers" not in doc
        assert doc["model_provider"] == "Databricks"

    def test_clearing_an_absent_table_never_writes(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(codex, "read_managed_file", lambda path: None)
        monkeypatch.setattr(codex, "mark_managed_file_verified", lambda *a, **k: None)
        monkeypatch.setattr(
            codex, "reconcile_managed_file", lambda *a, **k: pytest.fail("must not write")
        )
        assert codex.reconcile_managed_mcp({}, {}) is True

    def test_non_interactive_returns_false_without_writing(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: False)
        monkeypatch.setattr(
            codex, "reconcile_managed_file", lambda *a, **k: pytest.fail("must not write")
        )
        assert codex.reconcile_managed_mcp({}, {"s": codex.managed_mcp_entry(self.ARGV)}) is False

    def test_user_scope_returns_false_without_touching_managed_file(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(
            codex, "read_managed_file", lambda path: pytest.fail("must not read managed")
        )
        monkeypatch.setattr(
            codex, "reconcile_managed_file", lambda *a, **k: pytest.fail("must not write")
        )
        managed_files.set_config_scope("user")
        assert codex.reconcile_managed_mcp({}, {"s": codex.managed_mcp_entry(self.ARGV)}) is False

    def test_preserves_prior_verification_scope(self, monkeypatch):
        # An MCP-only write must refresh the fingerprint without downgrading the model reconcile's
        # scope (e.g. local-compatible).
        captured: dict = {}
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(
            codex, "read_managed_file", lambda path: 'model_provider = "Databricks"\n'
        )
        monkeypatch.setattr(codex, "reconcile_managed_file", lambda *a, **k: None)

        def fake_mark(state, tool, path, *, scope="managed"):
            captured["scope"] = scope

        monkeypatch.setattr(codex, "mark_managed_file_verified", fake_mark)
        state = {"managed_file_fingerprints": {"codex": {"scope": "local-compatible"}}}
        codex.reconcile_managed_mcp(state, {"gh": codex.managed_mcp_entry(self.ARGV)})
        assert captured["scope"] == "local-compatible"


class TestCodexReadManagedMcpUrls:
    def test_reads_native_http_url(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        monkeypatch.setattr(
            codex,
            "read_managed_file",
            lambda path: '[mcp_servers.gh]\nurl = "https://w/mcp-services/x"\n',
        )
        assert codex.read_managed_mcp_urls() == {"gh": "https://w/mcp-services/x"}

    def test_reads_url_from_proxy_args(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        text = (
            '[mcp_servers.gh]\ncommand = "/opt/ug"\n'
            'args = ["mcp-proxy", "--url", "https://w/mcp-services/x", "--host", "https://w"]\n'
        )
        monkeypatch.setattr(codex, "read_managed_file", lambda path: text)
        assert codex.read_managed_mcp_urls() == {"gh": "https://w/mcp-services/x"}

    def test_proxy_entry_only_matches_its_selected_workspace(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        text = (
            '[mcp_servers.gh]\ncommand = "/opt/ug"\n'
            'args = ["mcp-proxy", "--url", "https://w/mcp-services/x", '
            '"--host", "https://w", "--workspace-id", "111"]\n'
        )
        monkeypatch.setattr(codex, "read_managed_file", lambda path: text)
        assert codex.read_managed_mcp_urls("https://w?w=111") == {"gh": "https://w/mcp-services/x"}
        assert codex.read_managed_mcp_urls("https://w?w=222") == {}
        assert codex.read_managed_mcp_urls("https://w") == {}

    def test_native_http_entry_only_matches_its_selected_workspace(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )
        text = (
            '[mcp_servers.gh]\nurl = "https://w/mcp-services/x"\n'
            '[mcp_servers.gh.http_headers]\nX-Databricks-Workspace-Id = "111"\n'
        )
        monkeypatch.setattr(codex, "read_managed_file", lambda path: text)
        assert codex.read_managed_mcp_urls("https://w?w=111") == {"gh": "https://w/mcp-services/x"}
        assert codex.read_managed_mcp_urls("https://w?w=222") == {}

    def test_empty_when_file_unreadable(self, monkeypatch):
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: Path("/etc/codex/managed_config.toml")
        )

        def boom(path):
            raise RuntimeError("permission denied")

        monkeypatch.setattr(codex, "read_managed_file", boom)
        assert codex.read_managed_mcp_urls() == {}

    def test_reads_system_config_toml_and_lets_managed_config_override(self, tmp_path, monkeypatch):
        sys_cfg = tmp_path / "config.toml"
        sys_cfg.write_text(
            '[mcp_servers.gh]\nurl = "https://w/ai-gateway/mcp-services/from-config"\n'
            '[mcp_servers.ws]\ncommand = "/opt/ug"\n'
            'args = ["mcp-proxy", "--url", "https://w/api/2.0/mcp/functions/system/ai", '
            '"--host", "https://w"]\n'
        )
        managed_cfg = tmp_path / "managed_config.toml"
        managed_cfg.write_text(
            '[mcp_servers.gh]\nurl = "https://w/ai-gateway/mcp-services/from-managed"\n'
        )
        monkeypatch.setattr(
            codex,
            "published_agent_config_marker",
            lambda: {"agents": {"codex": {"mcp_servers": ["gh", "ws"]}}},
        )
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: sys_cfg)
        monkeypatch.setattr(
            codex, "codex_managed_config_path", lambda: tmp_path / "requirements.toml"
        )
        assert codex.read_managed_mcp_urls() == {
            "gh": "https://w/ai-gateway/mcp-services/from-config",
            "ws": "https://w/api/2.0/mcp/functions/system/ai",
        }
        assert codex.managed_mcp_entries_present() is True

        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_cfg)
        assert codex.read_managed_mcp_urls() == {
            "gh": "https://w/ai-gateway/mcp-services/from-managed",
            "ws": "https://w/api/2.0/mcp/functions/system/ai",
        }

    def test_unrelated_admin_mcp_in_system_config_is_excluded(self, tmp_path, monkeypatch):
        sys_cfg = tmp_path / "config.toml"
        sys_cfg.write_text(
            '[mcp_servers.admin-genie]\nurl = "https://w/api/2.0/mcp/genie/123"\n'
            '[mcp_servers.gh]\nurl = "https://w/ai-gateway/mcp-services/system.ai.github"\n'
        )
        monkeypatch.setattr(
            codex,
            "published_agent_config_marker",
            lambda: {"agents": {"codex": {"mcp_servers": ["gh"]}}},
        )
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: sys_cfg)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: None)
        assert codex.read_managed_mcp_urls() == {
            "gh": "https://w/ai-gateway/mcp-services/system.ai.github"
        }

        monkeypatch.setattr(
            codex,
            "published_agent_config_marker",
            lambda: {"agents": {"codex": {"paths": [str(sys_cfg)]}}},
        )
        assert codex.read_managed_mcp_urls() == {}
        assert codex.managed_mcp_entries_present() is False

    def test_managed_config_entry_shadows_system_config_for_other_workspace(
        self, tmp_path, monkeypatch
    ):
        sys_cfg = tmp_path / "config.toml"
        sys_cfg.write_text(
            '[mcp_servers.gh]\nurl = "https://w/ai-gateway/mcp-services/x"\n'
            '[mcp_servers.gh.http_headers]\nX-Databricks-Workspace-Id = "222"\n'
        )
        managed_cfg = tmp_path / "managed_config.toml"
        managed_cfg.write_text(
            '[mcp_servers.gh]\nurl = "https://w/ai-gateway/mcp-services/x"\n'
            '[mcp_servers.gh.http_headers]\nX-Databricks-Workspace-Id = "111"\n'
        )
        monkeypatch.setattr(
            codex,
            "published_agent_config_marker",
            lambda: {"agents": {"codex": {"mcp_servers": ["gh"]}}},
        )
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: sys_cfg)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_cfg)
        assert codex.read_managed_mcp_urls("https://w?w=222") == {}
        assert codex.read_managed_mcp_urls("https://w?w=111") == {
            "gh": "https://w/ai-gateway/mcp-services/x"
        }

    def test_malformed_system_config_toml_fails_strict_presence_check(self, tmp_path, monkeypatch):
        sys_cfg = tmp_path / "config.toml"
        sys_cfg.write_text("not valid = = toml")
        monkeypatch.setattr(
            codex,
            "published_agent_config_marker",
            lambda: {"agents": {"codex": {"mcp_servers": ["gh"]}}},
        )
        monkeypatch.setattr(codex, "codex_system_config_path", lambda: sys_cfg)
        with pytest.raises(RuntimeError, match="invalid TOML"):
            codex.managed_mcp_entries_present()


class TestOtelTokenProvider:
    def test_token_provider_uses_default_profile(self, monkeypatch):
        get_token = Mock(return_value="token")
        monkeypatch.setattr(custom_oauth, "get_databricks_token", get_token)
        provider = codex._otel_token_provider({"profile": "myprof"}, WS)
        assert provider(True) == "token"
        get_token.assert_called_once_with(WS, "myprof", force_refresh=True)

    def test_token_provider_uses_custom_oauth_when_configured(self, monkeypatch):
        get_custom_token = Mock(return_value="custom-token")
        get_default_token = Mock()
        monkeypatch.setattr(custom_oauth, "get_custom_client_token", get_custom_token)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", get_default_token)
        state = {
            "custom_oauth": {
                "client_id": "cid",
                "redirect_url": "http://localhost:8020/callback",
                "scopes": ["offline_access", "model-serving"],
            }
        }
        provider = codex._otel_token_provider(state, WS)
        assert provider(True) == "custom-token"
        assert get_custom_token.call_args.kwargs["force_refresh"] is True
        get_default_token.assert_not_called()


class TestWriteUserMcpServers:
    """Batched user-scope `[mcp_servers]` writes for the workspace-managed reconcile path."""

    def test_replaces_proxy_entry_without_starting_cli(self, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text(
            'model = "gpt-5"\n\n[mcp_servers.mine]\ncommand = "x"\n\n'
            '[mcp_servers.github]\ncommand = "old-proxy"\n'
        )
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", path)
        import ucode.mcp as mcp_mod

        monkeypatch.setattr(
            mcp_mod,
            "add_codex_mcp_server",
            lambda *args: pytest.fail("batched write should not invoke Codex CLI"),
        )
        entry = codex.managed_mcp_entry(["ug", "mcp-proxy", "https://ws/x"])
        removed = codex.write_user_mcp_servers({"github": entry}, {"github"})

        doc = read_toml_safe(path)
        assert removed == {"github"}
        assert doc["model"] == "gpt-5"
        assert doc["mcp_servers"]["mine"]["command"] == "x"
        assert dict(doc["mcp_servers"]["github"]) == entry

    def test_adds_and_preserves_other_tables(self, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text('model = "gpt-5"\n\n[mcp_servers.mine]\ncommand = "x"\nargs = []\n')
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", path)

        entry = codex.managed_mcp_entry(["ug", "mcp-proxy", "https://ws/svc"])
        codex.write_user_mcp_servers({"system-ai-github": entry}, set())

        doc = read_toml_safe(path)
        assert doc["model"] == "gpt-5"  # untouched
        assert dict(doc["mcp_servers"]["mine"]) == {
            "command": "x",
            "args": [],
        }  # developer's own kept
        assert dict(doc["mcp_servers"]["system-ai-github"]) == {
            "command": "ug",
            "args": ["mcp-proxy", "https://ws/svc"],
            "env_vars": [
                "DATABRICKS_BEARER",
                "DATABRICKS_BEARER_COMMAND",
                "DATABRICKS_CONFIG_FILE",
            ],
        }

    def test_removes_named_entries_only(self, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text('[mcp_servers.gone]\ncommand = "a"\n\n[mcp_servers.mine]\ncommand = "b"\n')
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", path)

        codex.write_user_mcp_servers({}, {"gone"})

        table = read_toml_safe(path)["mcp_servers"]
        assert "gone" not in table
        assert "mine" in table

    def test_writes_to_a_missing_file(self, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", path)

        codex.write_user_mcp_servers({"a": {"command": "ug", "args": ["x"]}}, set())

        assert dict(read_toml_safe(path)["mcp_servers"]["a"]) == {"command": "ug", "args": ["x"]}

    def test_unparseable_file_falls_back_to_cli_and_does_not_clobber(self, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text("this is = = not valid toml [[[")
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", path)
        monkeypatch.setattr(codex.shutil, "which", lambda binary: "/fake/codex")
        added: list[tuple[str, list]] = []
        removed: list[str] = []
        import ucode.mcp as mcp_mod

        monkeypatch.setattr(
            mcp_mod, "add_codex_mcp_server", lambda n, argv: added.append((n, argv))
        )
        monkeypatch.setattr(mcp_mod, "remove_codex_mcp_server", lambda n: removed.append(n) or True)

        # A malformed file is left intact while stdio registration uses the CLI fallback.
        codex.write_user_mcp_servers(
            {"svc": {"command": "ug", "args": ["mcp-proxy", "u"]}},
            {"old"},
        )

        assert path.read_text() == "this is = = not valid toml [[["  # never overwritten
        assert added == [("svc", ["ug", "mcp-proxy", "u"])]
        assert removed == ["old"]

    def test_unparseable_file_does_not_start_native_oauth_login(self, tmp_path, monkeypatch):
        path = tmp_path / "config.toml"
        path.write_text("this is = = not valid toml [[[", encoding="utf-8")
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", path)
        monkeypatch.setattr(codex.shutil, "which", lambda binary: "/fake/codex")
        with pytest.raises(RuntimeError, match="invalid TOML"):
            codex.write_user_mcp_servers(
                {"github": codex.managed_mcp_http_entry("https://ws/mcp", "https://client/id")},
                {"github"},
            )
        assert path.read_text(encoding="utf-8") == "this is = = not valid toml [[["

    @pytest.fixture(autouse=True)
    def _clear_codex_home_env(self, monkeypatch):
        monkeypatch.delenv("CODEX_HOME", raising=False)

    def test_honors_codex_home_env(self, tmp_path, monkeypatch):
        # Regression: `codex mcp add` writes config.toml under $CODEX_HOME when set, so a direct
        # write must too.
        codex_home = tmp_path / "codexhome"
        codex_home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        default_path = tmp_path / "default-config.toml"
        monkeypatch.setattr(codex, "LEGACY_CODEX_CONFIG_PATH", default_path)

        codex.write_user_mcp_servers({"svc": {"command": "ug", "args": ["x"]}}, set())

        written = codex_home / "config.toml"
        assert dict(read_toml_safe(written)["mcp_servers"]["svc"]) == {
            "command": "ug",
            "args": ["x"],
        }
        assert not default_path.exists()


class TestManagedUserAgent:
    def test_requirements_without_static_user_agent_omits_codex_fetch_token(
        self, tmp_path, monkeypatch
    ):
        from ucode.agents import claude, copilot

        path = tmp_path / "requirements.toml"
        path.write_text(
            '[model_providers.Databricks.env_http_headers]\nUser-Agent = "UG_CODEX_USER_AGENT"\n'
        )
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)
        monkeypatch.setattr(claude, "managed_user_agent", lambda: None)
        monkeypatch.setattr(copilot, "managed_user_agent", lambda: None)
        monkeypatch.setattr(databricks, "ug_version", lambda: "2.0")
        monkeypatch.setattr(codex, "agent_version", lambda *_: pytest.fail("must not probe Codex"))
        assert databricks._managed_config_user_agent() == f"ucode/2.0 {client_platform()}"

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            (
                '[model_providers.Databricks.http_headers]\n"User-Agent" = "ucode/1.0 codex/0.154.0"\n',
                "ucode/1.0 codex/0.154.0",
            ),
            ("[model_providers.Databricks]\nname = 'x'\n", None),
            ("model_providers = 1\n", None),
            ("not = = toml", None),
            (b"\xff\xfe not utf-8", None),
            (None, None),
        ],
    )
    def test_reads_user_agent_from_managed_config(self, tmp_path, monkeypatch, content, expected):
        path = tmp_path / "managed_config.toml"
        if isinstance(content, bytes):
            path.write_bytes(content)
        elif content is not None:
            path.write_text(content)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: path)

        assert codex.managed_user_agent() == expected
