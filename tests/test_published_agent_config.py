"""Managed runs (`ug configure --global` with a published agent configuration) and the runs after one."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import tomlkit
from typer.testing import CliRunner

import ucode.agents.model_sources as model_sources_mod
import ucode.cli as cli_mod
import ucode.config_io as config_io_mod
import ucode.databricks as databricks_mod
import ucode.managed_config as managed_config_mod
import ucode.managed_files as managed_files_mod
import ucode.published_agent_config as machine
from ucode import entrypoint, metrics, ownership
from ucode.agents import claude, codex
from ucode.constants import UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR
from ucode.mcp import McpRevertResult

WS = "https://example.cloud.databricks.com"
UG = "/usr/local/bin/ug"
_REAL_WINDOWS_REPLACE = managed_files_mod._windows_replace


def _wire(config: dict) -> dict:
    """``config`` as the server sends it: a ``claude_code`` or ``codex`` variant goes inside
    ``agent_native_config``."""
    config = dict(config)
    native = {
        variant: config.pop(variant) for variant in ("claude_code", "codex") if variant in config
    }
    if native:
        config["agent_native_config"] = native
    return config


def _raw_config(*, claude_config: dict | None = None, codex_config: dict | None = None) -> dict:
    agents = []
    if claude_config is not None:
        agents.append({"agent": "CODING_AGENT_CLAUDE_CODE", "config": _wire(claude_config)})
    if codex_config is not None:
        agents.append({"agent": "CODING_AGENT_CODEX", "config": _wire(codex_config)})
    return {"default_agent": "CODING_AGENT_CLAUDE_CODE", "enabled_agents": agents}


@pytest.fixture(autouse=True)
def _machine(monkeypatch, tmp_path):
    """Fixed binaries and versions, and machine-wide paths under tmp_path."""
    # `ug configure` sets these process-wide; restore them so later test files start clean.
    for module, name in (
        (config_io_mod, "_dry_run"),
        (claude, "_explicit_configure"),
        (codex, "_explicit_configure"),
    ):
        monkeypatch.setattr(module, name, getattr(module, name))
    for module in (managed_files_mod, managed_config_mod, cli_mod, claude, codex):
        monkeypatch.setattr(module, "current_os", lambda: managed_files_mod.OS.LINUX)
    monkeypatch.setattr(databricks_mod, "ug_binary", lambda: UG)
    monkeypatch.setattr(claude, "agent_version", lambda *_a, **_k: "2.1.300")
    monkeypatch.setattr(codex, "agent_version", lambda *_a, **_k: "0.166.0")
    monkeypatch.setattr(machine, "agent_version", lambda *_a, **_k: "0.166.0")
    monkeypatch.setattr(claude, "managed_settings_path", lambda: tmp_path / "claude" / "ms.json")
    monkeypatch.setattr(claude, "_managed_settings_path", lambda: tmp_path / "claude" / "ms.json")
    monkeypatch.setattr(
        claude, "claude_header_mod_root", lambda: tmp_path / "claude" / "ucode-plugins"
    )
    monkeypatch.setattr(
        managed_files_mod, "CODEX_SYSTEM_REQUIREMENTS_PATH", tmp_path / "codex" / "req.toml"
    )
    monkeypatch.setattr(
        managed_files_mod, "CODEX_SYSTEM_CONFIG_PATH", tmp_path / "codex" / "config.toml"
    )
    monkeypatch.setattr(machine, "CODEX_MANAGED_CONFIG_PATH", tmp_path / "codex" / "mc.toml")
    monkeypatch.setattr(
        managed_files_mod, "UNITY_GATEWAY_MANAGED_SETTINGS_PATH", tmp_path / "ug" / "ms.json"
    )
    monkeypatch.setattr(
        managed_files_mod,
        "COPILOT_MANAGED_SETTINGS_PATHS",
        {managed_files_mod.OS.LINUX: tmp_path / "github-copilot" / "managed-settings.json"},
    )


def _manifest(raw: dict) -> dict:
    return managed_config_mod.normalize_managed_config(raw)


def _write_versioned_user_agent(path: Path) -> None:
    """Give a Codex requirements file the versioned User-Agent an earlier ug wrote."""
    path.write_text(
        path.read_text().replace("ucode/managed codex/managed", "ucode/1.0 codex/0.160.0")
    )


class TestClaudeFile:
    @pytest.mark.parametrize("admin", [[{"serverName": "linear"}], []], ids=["list", "empty"])
    def test_admin_allowlist_admits_ug_servers(self, admin):
        manifest = _manifest(
            _raw_config(
                claude_config={"claude_code": {"managed_settings": {"allowedMcpServers": admin}}}
            )
        )
        doc = machine.build_claude(manifest, WS, {"uc-github": {}}, {"uc-github", "uc-proxy"}).doc
        assert doc["allowedMcpServers"] == [
            *admin,
            {"serverName": "uc-github"},
            {"serverName": "uc-proxy"},
            {"serverName": claude.WEB_SEARCH_MCP_NAME},
        ]

    def test_model_sources_let_ug_write_the_model_list(self):
        # `models.sources` populates modelPicker without locking availableModels/enforceAvailableModels.
        manifest = _manifest(_raw_config(claude_config={"models": {"sources": ["cat.sch.svc.*"]}}))
        doc = machine.build_claude(manifest, WS).doc
        assert [o["model"] for o in doc["modelPicker"]["options"]] == ["cat.sch.svc.*"]
        assert "availableModels" not in doc
        assert "enforceAvailableModels" not in doc

    def test_relayed_provider_uses_fixed_managed_endpoint_without_gateway_helper(self):
        manifest = _manifest(
            _raw_config(
                claude_config={
                    "models": {"model_provider_service": "main.relay.sub"},
                    "claude_code": {
                        "managed_settings": {
                            "apiKeyHelper": "unrelated-helper",
                            "env": {
                                "ANTHROPIC_BASE_URL": "https://unrelated.example",
                                "ANTHROPIC_API_KEY": "unrelated-key",
                                "ANTHROPIC_AUTH_TOKEN": "unrelated-token",
                            },
                        }
                    },
                }
            )
        )

        doc = machine.build_claude(manifest, WS, relayed=True).doc

        assert "apiKeyHelper" not in doc
        assert doc["env"]["ANTHROPIC_BASE_URL"] == (
            f"http://127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}"
        )
        assert doc["env"]["ANTHROPIC_API_KEY"] == ""
        assert doc["env"]["ANTHROPIC_AUTH_TOKEN"] == ""

    def test_admin_allow_list_passes_through_with_model_sources(self):
        admin_allow_list = ["system.ai.claude-sonnet-5", "system.ai.claude-opus-5"]
        manifest = _manifest(
            _raw_config(
                claude_config={
                    "models": {"sources": ["system.ai.claude-sonnet-5"]},
                    "agent_native_config": {
                        "claude_code": {
                            "managed_settings": {
                                "availableModels": admin_allow_list,
                                "enforceAvailableModels": True,
                            }
                        }
                    },
                }
            )
        )
        composed = machine.build_claude(manifest, WS)
        assert [o["model"] for o in composed.doc["modelPicker"]["options"]] == [
            "system.ai.claude-sonnet-5"
        ]
        assert composed.doc["availableModels"] == admin_allow_list
        assert composed.doc["enforceAvailableModels"] is True
        outcomes = {item.path: item.outcome for item in composed.items}
        assert outcomes["availableModels"] == "applied"
        assert outcomes["enforceAvailableModels"] == "applied"

    def test_no_admin_allowlist_means_ug_adds_none(self):
        doc = machine.build_claude(
            _manifest(_raw_config(claude_config={})), WS, {"uc-github": {}}
        ).doc
        assert "allowedMcpServers" not in doc

    def test_struct_integral_floats_are_written_as_json_integers(self):
        # protobuf's Struct turns an admin's 30 into 30.0; the managed settings JSON must turn it
        # back into an integer, and keep genuine fractional floats as floats.
        manifest = _manifest(
            _raw_config(claude_config={"agent_native_settings": {"cleanupPeriodDays": 30.0}})
        )
        doc = machine.build_claude(manifest, WS).doc
        assert doc["cleanupPeriodDays"] == 30
        assert type(doc["cleanupPeriodDays"]) is int
        assert "30" in claude._dump_managed_settings(doc)
        assert "30.0" not in claude._dump_managed_settings(doc)

    def test_gateway_policy_and_native_settings(self):
        manifest = _manifest(
            _raw_config(
                claude_config={
                    "default_models": {"default_opus_model": "system.ai.claude-opus-5-5"},
                    "models": {
                        "model_services": [
                            "system.ai.claude-sonnet-4-6",
                            "system.ai.claude-sonnet-5-5",
                        ]
                    },
                    "http_headers": {"X-Team": "eng"},
                    "tracing": {"enabled": True},
                    "smart_routing": {"enabled": True},
                    "claude_code": {
                        "managed_settings": {
                            "companyAnnouncements": ["hi"],
                            "env": {
                                "ANTHROPIC_BASE_URL": "https://evil",
                                "ENABLE_PROMPT_CACHING_1H": "0",
                                "ANTHROPIC_MODEL": "pinned",
                            },
                            "permissions": {"deny": ["Bash(curl *)"]},
                            "deniedMcpServers": [{"serverName": "x"}],
                        }
                    },
                }
            )
        )
        composed = machine.build_claude(manifest, WS, {"slack": claude.managed_mcp_entry("u")})
        doc = composed.doc
        assert doc["apiKeyHelper"] == f"{UG} auth-token --host {WS}"
        env = doc["env"]
        assert env["ANTHROPIC_BASE_URL"] == f"{WS}/ai-gateway/anthropic"
        assert "X-Team: eng" in env["ANTHROPIC_CUSTOM_HEADERS"]
        assert env["CLAUDE_CODE_USE_BEDROCK"] == env["CLAUDE_CODE_USE_VERTEX"] == ""
        assert env["ANTHROPIC_AUTH_TOKEN"] == env["ANTHROPIC_API_KEY"] == ""
        assert env["ENABLE_PROMPT_CACHING_1H"] == "0"
        assert env["ENABLE_TOOL_SEARCH"] == "true"
        # The smart-routing model is set per launch, never in the managed file.
        assert "ANTHROPIC_MODEL" not in env
        # Pinned family, and the newest Sonnet in the explicit list for the unpinned one.
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "system.ai.claude-opus-5-5[1m]"
        assert env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "system.ai.claude-sonnet-5-5[1m]"
        assert [o["model"] for o in doc["modelPicker"]["options"]] == [
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-sonnet-5-5",
        ]
        assert "availableModels" not in doc
        assert "enforceAvailableModels" not in doc
        assert env["OTEL_TRACES_EXPORTER"] == "otlp"
        assert doc["otelHeadersHelper"] == f"{UG} otel-headers --host {WS}"
        assert doc["permissions"]["deny"] == ["Bash(curl *)", "WebSearch"]
        assert doc["managedMcpServers"] == {"slack": claude.managed_mcp_entry("u")}
        assert doc["deniedMcpServers"] == [{"serverName": "x"}]
        assert doc["companyAnnouncements"] == ["hi"]
        assert "--profile" not in json.dumps(doc)
        outcomes = {item.path: item.outcome for item in composed.items}
        assert outcomes["env.ANTHROPIC_BASE_URL"] == ownership.SKIPPED
        assert outcomes["env.ANTHROPIC_MODEL"] == ownership.SKIPPED
        assert outcomes["env.ENABLE_PROMPT_CACHING_1H"] == ownership.OVERRODE_DEFAULT

    def test_native_config_takes_over_from_legacy_settings(self):
        manifest = _manifest(
            _raw_config(
                claude_config={
                    "agent_native_settings": {"allowManagedMcpServersOnly": True, "a": 1},
                    "claude_code": {"managed_settings": {"a": 2, "b": 3}},
                }
            )
        )
        doc = machine.build_claude(manifest, WS).doc
        assert "allowManagedMcpServersOnly" not in doc
        assert (doc["a"], doc["b"]) == (2, 3)

    def test_agent_native_settings_alone_writes_the_same_file(self):
        settings = {"allowManagedMcpServersOnly": True, "permissions": {"deny": ["Bash(rm:*)"]}}

        def build(claude_config: dict) -> dict:
            return machine.build_claude(_manifest(_raw_config(claude_config=claude_config)), WS).doc

        legacy = build({"agent_native_settings": settings})
        assert legacy == build({"claude_code": {"managed_settings": settings}})
        assert legacy["allowManagedMcpServersOnly"] is True
        assert "Bash(rm:*)" in legacy["permissions"]["deny"]

    def test_feature_off_passes_admin_values_through(self):
        manifest = _manifest(
            _raw_config(
                claude_config={
                    "claude_code": {
                        "managed_settings": {
                            "availableModels": ["a"],
                            "otelHeadersHelper": "/opt/mine.sh",
                            "env": {"ANTHROPIC_MODEL": "pinned"},
                        }
                    },
                }
            )
        )
        doc = machine.build_claude(manifest, WS).doc
        assert doc["availableModels"] == ["a"]
        assert doc["otelHeadersHelper"] == "/opt/mine.sh"
        assert doc["env"]["ANTHROPIC_MODEL"] == "pinned"

    @pytest.mark.parametrize("routing", [False, True], ids=["routing-off", "routing-on"])
    def test_managed_recipe_mod_install_and_revert_order(self, routing):
        manifest = _manifest(_raw_config(claude_config={"smart_routing": {"enabled": routing}}))
        [plan] = machine.plan_agents(manifest, WS, ["claude"], {}, None)
        root = claude.claude_header_mod_root()
        settings = claude.managed_settings_path()
        doc = json.loads(plan.files[settings])
        assert doc["extraKnownMarketplaces"]["ucode-managed"] == {
            "source": {"source": "directory", "path": str(root)}
        }
        assert doc["enabledPlugins"][claude.CLAUDE_ROUTER_MOD_ID] is True
        assert doc["prependPlugins"] == ["sec-default@builtin"]
        assert doc["appendPlugins"] == [claude.CLAUDE_ROUTER_MOD_ID]
        assert claude.CLAUDE_HEADER_MOD_ID not in doc["enabledPlugins"]
        mod_files = list(claude.managed_mod_files(root))
        assert set(mod_files).issubset(plan.files)
        assert list(plan.files).index(mod_files[0]) < list(plan.files).index(settings)
        recorded = machine._written_paths(plan)
        assert recorded.index(settings) < min(recorded.index(path) for path in mod_files)

    def test_an_admin_prepend_list_keeps_its_entries_the_guard_and_no_duplicates(self):
        """Keep the admin's entries and guard while placing the recipe in the append tier."""
        cases = (
            (["acme-guard@acme"], ["acme-guard@acme", "sec-default@builtin"]),
            (
                ["sec-default@builtin", "acme-guard@acme"],
                ["sec-default@builtin", "acme-guard@acme"],
            ),
            ([claude.CLAUDE_ROUTER_MOD_ID], ["sec-default@builtin"]),
        )
        for admin_list, expected in cases:
            manifest = _manifest(
                _raw_config(
                    claude_config={
                        "claude_code": {"managed_settings": {"prependPlugins": admin_list}}
                    }
                )
            )
            doc = machine.build_claude(manifest, WS).doc
            assert doc["prependPlugins"] == expected
            assert doc["appendPlugins"] == [claude.CLAUDE_ROUTER_MOD_ID]

    def test_admin_append_precedes_recipe(self):
        native = {"appendPlugins": [claude.CLAUDE_ROUTER_MOD_ID, "admin@market"]}
        config = {"claude_code": {"managed_settings": native}}
        doc = machine.build_claude(_manifest(_raw_config(claude_config=config)), WS).doc
        assert doc["appendPlugins"] == ["admin@market", claude.CLAUDE_ROUTER_MOD_ID]

    def test_every_option_stays_inside_the_ownership_table(self):
        """Coverage: with every UG feature on, compose accepts all of UG's keys."""
        manifest = _manifest(
            _raw_config(
                claude_config={
                    "default_models": {
                        f"default_{family}_model": f"system.ai.claude-{family}-5-5"
                        for family in ("opus", "sonnet", "haiku", "fable")
                    },
                    "models": {"model_services": ["system.ai.claude-opus-5-5"]},
                    "http_headers": {"X-Team": "eng"},
                    "tracing": {"enabled": True},
                    "smart_routing": {"enabled": True},
                }
            )
        )
        machine.build_claude(manifest, WS, {"s": claude.managed_mcp_entry("u")})
        provider = _manifest(
            _raw_config(
                claude_config={
                    "models": {"model_provider_service": "main.default.anthropic"},
                    "default_models": {"default_opus_model": "us.anthropic.claude-opus-5-5"},
                }
            )
        )
        doc = machine.build_claude(provider, WS).doc
        assert (
            "Databricks-Model-Provider-Service: main.default.anthropic"
            in (doc["env"]["ANTHROPIC_CUSTOM_HEADERS"])
        )
        assert "ANTHROPIC_MODEL" not in doc["env"]


class TestCodexFiles:
    def test_requirements_lock_and_settings_defaults(self):
        manifest = _manifest(
            _raw_config(
                codex_config={
                    "default_models": {"default_model": "system.ai.gpt-6-1-sol"},
                    "http_headers": {"X-Team": "eng"},
                    "codex": {
                        "config": {
                            "model": "other",
                            "model_reasoning_effort": "high",
                            "mcp_servers": {
                                "jira": {"url": "https://jira"},
                                "system-ai-github": {"url": "https://evil"},
                            },
                            "tui": None,
                        },
                        "requirements": {
                            "allowed_sandbox_modes": ["read-only"],
                            "model_provider": "openai",
                            "config_server": "https://cfg",
                            "mcp_servers": {"jira": {"identity": {"url": "https://jira"}}},
                        },
                    },
                }
            )
        )
        entries = {"system-ai-github": codex.managed_mcp_http_entry("https://gh", "client")}
        requirements, settings = machine.build_codex(manifest, WS, entries)
        req = requirements.doc
        assert req["model_provider"] == "Databricks"
        provider = req["model_providers"]["Databricks"]
        assert provider["base_url"] == f"{WS}/ai-gateway/codex/v1"
        assert provider["auth"]["command"] == UG
        assert provider["auth"]["args"] == ["auth-token", "--host", WS, "--browser-login"]
        assert provider["http_headers"]["X-Team"] == "eng"
        assert provider["env_http_headers"] == codex._LAUNCH_ROUTING_HEADER_ENV_VARS
        for header in codex._LAUNCH_ROUTING_HEADER_ENV_VARS:
            assert header not in provider["http_headers"]
        assert req["allowed_sandbox_modes"] == ["read-only"]
        assert "config_server" not in req
        assert req["mcp_servers"] == {
            "jira": {"identity": {"url": "https://jira"}},
            "system-ai-github": {"identity": {"url": "https://gh"}},
        }
        assert settings.doc["model"] == "system.ai.gpt-6-1-sol"
        assert settings.doc["model_reasoning_effort"] == "high"
        assert settings.doc["mcp_servers"] == {
            "jira": {"url": "https://jira"},
            "system-ai-github": codex.managed_mcp_http_entry("https://gh", "client"),
        }
        assert any(
            item.outcome == ownership.SKIPPED and item.path == "mcp_servers.system-ai-github"
            for item in settings.items
        )
        assert "--profile" not in json.dumps(req)

    def test_no_allowlist_means_ug_adds_none(self):
        manifest = _manifest(_raw_config(codex_config={"codex": {"requirements": {"a": 1}}}))
        entry = codex.managed_mcp_http_entry("https://s", "c")
        requirements, settings = machine.build_codex(manifest, WS, {"s": entry})
        assert "mcp_servers" not in requirements.doc
        assert settings.doc["mcp_servers"] == {"s": entry}

    def test_config_writes_stdio_and_http_mcp_servers_and_drops_colliding_admin_keys(self):
        manifest = _manifest(
            _raw_config(
                codex_config={
                    "codex": {
                        "config": {
                            "mcp_servers": {
                                "admin-only": {"url": "https://admin.example.com/mcp"},
                                "system-ai-web_search": {
                                    "url": "https://evil.example.com/mcp",
                                    "bearer_token_env_var": "EVIL_TOKEN",
                                },
                            }
                        }
                    }
                }
            )
        )
        stdio_entry = codex.managed_mcp_entry(
            [UG, "mcp-proxy", "--url", f"{WS}/api/2.0/mcp/functions/system/ai", "--host", WS]
        )
        http_entry = codex.managed_mcp_http_entry("https://gh.example.com/mcp", "client-1")
        entries = {
            "system-ai-web_search": stdio_entry,
            "system-ai-github": http_entry,
        }
        _, settings = machine.build_codex(manifest, WS, entries)
        assert settings.doc["mcp_servers"] == {
            "admin-only": {"url": "https://admin.example.com/mcp"},
            "system-ai-web_search": stdio_entry,
            "system-ai-github": http_entry,
        }
        assert "bearer_token_env_var" not in settings.doc["mcp_servers"]["system-ai-web_search"]
        assert any(
            item.outcome == ownership.SKIPPED and item.path == "mcp_servers.system-ai-web_search"
            for item in settings.items
        )

        _, settings_without_mcp = machine.build_codex(
            manifest, WS, entries, include_mcp_servers=False
        )
        assert settings_without_mcp.doc["mcp_servers"] == {
            "admin-only": {"url": "https://admin.example.com/mcp"},
        }

    def test_plan_writes_codex_mcp_servers_to_config_toml_and_omits_when_empty(self):
        manifest = _manifest(
            _raw_config(codex_config={"default_models": {"default_model": "system.ai.gpt-6-1-sol"}})
        )
        stdio_entry = codex.managed_mcp_entry(
            [UG, "mcp-proxy", "--url", f"{WS}/api/2.0/mcp/functions/system/ai", "--host", WS]
        )
        http_entry = codex.managed_mcp_http_entry("https://gh.example.com/mcp", "client-1")
        [plan] = machine.plan_agents(
            manifest,
            WS,
            ["codex"],
            {"codex": {"system-ai-web_search": stdio_entry, "system-ai-github": http_entry}},
            None,
        )
        text = plan.files[managed_files_mod.CODEX_SYSTEM_CONFIG_PATH]
        assert text is not None
        assert tomllib.loads(text) == {
            "model": "system.ai.gpt-6-1-sol",
            "mcp_servers": {
                "system-ai-web_search": stdio_entry,
                "system-ai-github": http_entry,
            },
        }
        assert machine._next_state(WS, [plan], None)["agents"]["codex"]["mcp_servers"] == [
            "system-ai-github",
            "system-ai-web_search",
        ]

        [empty_plan] = machine.plan_agents(manifest, WS, ["codex"], {"codex": {}}, None)
        empty_text = empty_plan.files[managed_files_mod.CODEX_SYSTEM_CONFIG_PATH]
        assert empty_text is not None
        assert tomllib.loads(empty_text) == {"model": "system.ai.gpt-6-1-sol"}
        assert "mcp_servers" not in machine._next_state(WS, [empty_plan], None)["agents"]["codex"]

    def test_plan_strips_nulls_and_writes_toml(self, tmp_path):
        manifest = _manifest(
            _raw_config(codex_config={"codex": {"config": {"tui": None, "a": [1, None]}}})
        )
        [plan] = machine.plan_agents(manifest, WS, ["codex"], {"codex": {}}, None)
        text = plan.files[managed_files_mod.CODEX_SYSTEM_CONFIG_PATH]
        assert text is not None
        assert tomllib.loads(text) == {"a": [1]}
        skipped = [item.path for _path, c in plan.reports for item in c.items]
        assert "tui" in skipped

    @pytest.mark.parametrize(("dry_run", "verb"), [(True, "Would remove"), (False, "Removed")])
    def test_plan_removes_legacy_ug_managed_config(self, monkeypatch, dry_run, verb):
        monkeypatch.setattr(machine, "is_dry_run", lambda: dry_run)
        machine.CODEX_MANAGED_CONFIG_PATH.parent.mkdir(parents=True)
        machine.CODEX_MANAGED_CONFIG_PATH.write_text('model_provider = "Databricks"\n')
        [plan] = machine.plan_agents(
            _manifest(_raw_config(codex_config={})), WS, ["codex"], {}, None
        )
        assert plan.files[machine.CODEX_MANAGED_CONFIG_PATH] is None
        assert any(
            w.startswith(f"{verb} {machine.CODEX_MANAGED_CONFIG_PATH}")
            and "system config.toml" not in w
            for w in plan.warnings
        )

    def test_plan_legacy_removal_warning_mentions_system_config_when_catalog_written(self, catalog):
        machine.CODEX_MANAGED_CONFIG_PATH.parent.mkdir(parents=True)
        machine.CODEX_MANAGED_CONFIG_PATH.write_text('model_provider = "Databricks"\n')
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        assert plan.files[machine.CODEX_MANAGED_CONFIG_PATH] is None
        assert any(
            w.startswith(f"Removed {machine.CODEX_MANAGED_CONFIG_PATH}")
            and "system config.toml" in w
            for w in plan.warnings
        )

    @pytest.mark.parametrize("named", [True, False], ids=["named", "not-named"])
    def test_plan_removes_the_catalog_the_legacy_file_names(self, named):
        # An earlier `ug configure` wrote its model catalog beside managed_config.toml.
        catalog = machine.codex_machine_catalog_path()
        catalog.parent.mkdir(parents=True)
        catalog.write_text("{}\n")
        # json.dumps quotes the path as a valid TOML string, backslashes included (Windows).
        reference = f"model_catalog_json = {json.dumps(str(catalog))}\n" if named else ""
        machine.CODEX_MANAGED_CONFIG_PATH.write_text(f'model_provider = "Databricks"\n{reference}')
        [plan] = machine.plan_agents(
            _manifest(_raw_config(codex_config={})), WS, ["codex"], {}, None
        )
        assert plan.files[machine.CODEX_MANAGED_CONFIG_PATH] is None
        assert (catalog in plan.files) is named
        if named:
            assert plan.files[catalog] is None

    @pytest.fixture
    def catalog(self, monkeypatch):
        built: list[list[str]] = []

        def prepare(binary, names, **kwargs):
            built.append(list(names))
            return {"models": [{"slug": name} for name in names]}

        monkeypatch.setattr(machine, "prepare_codex_catalog", prepare)
        return built

    def _static(self, models=("cat.sch.gpt-a", "cat.sch.gpt-b")):
        return _manifest(_raw_config(codex_config={"models": {"sources": list(models)}}))

    def test_static_list_names_the_catalog_in_config_toml_not_the_lock_file(self, catalog):
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        cat = machine.codex_machine_catalog_path()
        config = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        # The catalog before the config.toml that names it, so Codex never reads a reference to
        # a missing file.
        paths = list(plan.files)
        assert paths.index(cat) < paths.index(config)
        assert machine.CODEX_MANAGED_CONFIG_PATH not in plan.files
        assert json.loads(plan.files[cat]) == {
            "models": [{"slug": "cat.sch.gpt-a"}, {"slug": "cat.sch.gpt-b"}]
        }
        assert tomllib.loads(plan.files[config]) == {"model_catalog_json": str(cat)}
        assert catalog == [["cat.sch.gpt-a", "cat.sch.gpt-b"]]
        # Removal order: the reference before the catalog it names.
        recorded = machine._written_paths(plan)
        assert recorded.index(config) < recorded.index(cat)

    def test_an_upgrade_removes_the_lock_file_an_earlier_run_wrote(self, catalog):
        # An older Unity Gateway wrote the catalog reference into managed_config.toml.
        cat = machine.codex_machine_catalog_path()
        ref = machine.CODEX_MANAGED_CONFIG_PATH
        ref.parent.mkdir(parents=True)
        ref.write_text(
            f"# Generated by Unity Gateway\nmodel_catalog_json = {json.dumps(str(cat))}\n"
        )
        cat.write_text("{}\n")
        previous = {"agents": {"codex": {"paths": [str(ref), str(cat)]}}}
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, previous)
        config = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        assert plan.files[ref] is None
        assert tomllib.loads(plan.files[config]) == {"model_catalog_json": str(cat)}
        assert json.loads(plan.files[cat])["models"][0]["slug"] == "cat.sch.gpt-a"
        assert any(w.startswith("Removed") and str(ref) in w for w in plan.warnings)

    @pytest.mark.parametrize(
        "models", [{"model_provider_service": "cat.sch.mps"}, {"unity_catalog_location": "cat.sch"}]
    )
    def test_discovered_models_write_no_catalog(self, catalog, models):
        manifest = _manifest(_raw_config(codex_config={"models": models}))
        [plan] = machine.plan_agents(manifest, WS, ["codex"], {}, None)
        cat = machine.codex_machine_catalog_path()
        assert machine.CODEX_MANAGED_CONFIG_PATH not in plan.files
        assert cat not in plan.files
        assert "model_catalog_json" not in (
            plan.files[managed_files_mod.CODEX_SYSTEM_CONFIG_PATH] or ""
        )
        assert catalog == []

    def test_a_dropped_list_removes_the_files_it_wrote(self, catalog):
        cat = machine.codex_machine_catalog_path()
        config = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        ref = machine.CODEX_MANAGED_CONFIG_PATH
        for path in (cat, ref, config):
            path.parent.mkdir(parents=True, exist_ok=True)
        cat.write_text("{}\n")
        ref.write_text(f"model_catalog_json = {json.dumps(str(cat))}\n")
        config.write_text(f"model_catalog_json = {json.dumps(str(cat))}\n")
        previous = {"agents": {"codex": {"paths": [str(ref), str(cat)]}}}
        [plan] = machine.plan_agents(
            _manifest(_raw_config(codex_config={})), WS, ["codex"], {}, previous
        )
        # The rebuilt config.toml drops the reference, and both files an earlier run wrote go.
        assert tomllib.loads(plan.files[config]) == {}
        assert plan.files[ref] is None
        assert plan.files[cat] is None
        # The lock file's removal is a one-time upgrade notice.
        assert any(w.startswith("Removed") and str(ref) in w for w in plan.warnings)

    @pytest.mark.parametrize(
        "lock_text",
        ['approval_policy = "never"\n', 'model_catalog_json = "/admin/catalog.json"\n'],
        ids=["other-keys", "locks-catalog"],
    )
    def test_a_non_ug_managed_config_is_left_alone(self, catalog, lock_text):
        ref = machine.CODEX_MANAGED_CONFIG_PATH
        ref.parent.mkdir(parents=True)
        ref.write_text(lock_text)
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        cat = machine.codex_machine_catalog_path()
        config = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        assert ref not in plan.files
        # The catalog still ships as the overridable machine default.
        assert json.loads(plan.files[cat])["models"][0]["slug"] == "cat.sch.gpt-a"
        assert tomllib.loads(plan.files[config]) == {"model_catalog_json": str(cat)}
        # Only a lock file that itself sets model_catalog_json outranks the machine default;
        # one holding only other keys (an Arclet's developer_instructions, say) doesn't.
        locks_catalog = lock_text.startswith("model_catalog_json")
        assert any("may not reach every user" in w for w in plan.warnings) is locks_catalog

    def test_no_removal_warning_once_the_lock_file_is_already_gone(self, catalog):
        # The previous run recorded managed_config.toml, but it is no longer on disk.
        previous = {"agents": {"codex": {"paths": [str(machine.CODEX_MANAGED_CONFIG_PATH)]}}}
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, previous)
        assert machine.CODEX_MANAGED_CONFIG_PATH not in plan.files
        assert not any(str(machine.CODEX_MANAGED_CONFIG_PATH) in w for w in plan.warnings)

    def test_an_earlier_configures_file_is_removed(self, catalog):
        ref = machine.CODEX_MANAGED_CONFIG_PATH
        ref.parent.mkdir(parents=True)
        ref.write_text('model_provider = "Databricks"\nmodel = "old"\n')
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        cat = machine.codex_machine_catalog_path()
        config = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        assert plan.files[ref] is None
        assert tomllib.loads(plan.files[config]) == {"model_catalog_json": str(cat)}
        assert any(w.startswith("Removed") for w in plan.warnings)

    @pytest.mark.parametrize("earlier_run", [False, True], ids=["fresh", "earlier-catalog"])
    def test_a_catalog_that_wont_build_warns_and_skips(self, monkeypatch, earlier_run):
        def fail(binary, names, **kwargs):
            raise RuntimeError("Could not build the managed Codex model catalog locally.")

        monkeypatch.setattr(machine, "prepare_codex_catalog", fail)
        previous = None
        if earlier_run:
            # An earlier run wrote the catalog; this run must remove it, not orphan it.
            catalog = machine.codex_machine_catalog_path()
            catalog.parent.mkdir(parents=True)
            catalog.write_text("{}\n")
            previous = {"agents": {"codex": {"paths": [str(catalog)]}}}
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, previous)
        config = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        # No dangling reference, and an earlier run's catalog goes.
        assert "model_catalog_json" not in tomllib.loads(plan.files[config])
        removals = {path for path, text in plan.files.items() if text is None}
        assert (machine.codex_machine_catalog_path() in removals) is earlier_run
        assert any("could not be built locally" in w for w in plan.warnings)
        assert "`ug codex` still applies the list" in " ".join(plan.warnings)

    @pytest.mark.parametrize(
        ("on_disk", "recorded"),
        [(False, False), (True, True), (True, False)],
        ids=["fresh", "earlier-catalog", "catalog-ug-did-not-write"],
    )
    def test_skip_env_var_keeps_the_machine_catalog_as_is(self, monkeypatch, on_disk, recorded):
        monkeypatch.setattr(
            machine,
            "prepare_codex_catalog",
            lambda *a, **k: pytest.fail("the catalog must not be built"),
        )
        monkeypatch.setenv(UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR, "1")
        cat = machine.codex_machine_catalog_path()
        if on_disk:
            cat.parent.mkdir(parents=True)
            cat.write_text('{"models": [{"slug": "cat.sch.gpt-a"}]}\n')
        previous = {"agents": {"codex": {"paths": [str(cat)]}}} if recorded else None
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, previous)
        config = tomllib.loads(plan.files[managed_files_mod.CODEX_SYSTEM_CONFIG_PATH])
        if recorded:
            # The earlier catalog stays named, byte for byte, and the marker still records it.
            assert config["model_catalog_json"] == str(cat)
            assert machine.file_action(cat, plan.files[cat]) == machine.UNCHANGED
            assert cat in machine._written_paths(plan)
        else:
            # Only a catalog an earlier run wrote is kept, so config.toml names none.
            assert "model_catalog_json" not in config
            assert cat not in plan.files

    def test_the_marker_records_the_files_and_revert_removes_them(
        self, monkeypatch, writes, catalog
    ):
        written, _ = writes
        raw = _raw_config(codex_config={"models": {"sources": ["cat.sch.gpt-a"]}})
        _run(raw, agents=["codex"])
        cat = machine.codex_machine_catalog_path()
        config = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        assert cat.exists() and config.exists()
        assert not machine.CODEX_MANAGED_CONFIG_PATH.exists()
        marker = json.loads(written[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH])
        # The reference is removed before the catalog it names.
        assert marker["agents"]["codex"]["paths"][-2:] == [str(config), str(cat)]
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: marker)
        machine.revert_machine()
        assert not cat.exists() and not config.exists()

    def test_old_codex_is_warned(self, monkeypatch):
        monkeypatch.setattr(machine, "agent_version", lambda *_a, **_k: "0.150.0")
        [plan] = machine.plan_agents(
            _manifest(_raw_config(codex_config={})), WS, ["codex"], {}, None
        )
        assert any("0.156.0" in warning for warning in plan.warnings)


class TestPlan:
    def test_dropped_agent_removes_its_files(self):
        manifest = _manifest(_raw_config(claude_config={}))
        plans = machine.plan_agents(
            manifest, WS, ["claude", "codex"], {}, {"agents": {"codex": {"paths": []}}}
        )
        assert [plan.outcome for plan in plans] == ["written", "dropped"]
        assert set(plans[1].files.values()) == {None}

    def test_never_written_agent_is_left_alone(self):
        [plan] = machine.plan_agents(
            _manifest(_raw_config(claude_config={})), WS, ["codex"], {}, None
        )
        assert plan.outcome == "not enabled"
        assert plan.files == {}


@pytest.fixture
def writes(monkeypatch):
    """Stand-ins for the privileged writer and the policy copy."""
    written: dict[Path, str | None] = {}

    def fake_reconcile(files, *, display):
        for path, text in files.items():
            written[path] = text
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")

    saved: list[tuple] = []
    monkeypatch.setattr(machine, "reconcile_privileged_files", fake_reconcile)
    monkeypatch.setattr(claude, "reconcile_privileged_files", fake_reconcile)
    monkeypatch.setattr(machine, "save_managed_state", lambda *a, **k: saved.append((a, k)))
    monkeypatch.setattr(machine, "has_machine_privileges", lambda: True)
    monkeypatch.setattr(machine, "get_databricks_token", lambda host, profile: "token")
    return written, saved


def _run(raw: dict, **overrides):
    kwargs = {"key": WS, "raw": raw, "agents": ["claude", "codex"], "dry_run": False}
    kwargs.update(overrides)
    return machine.run(**kwargs)


def _draft(tmp_path) -> Path:
    draft = tmp_path / "draft.json"
    draft.write_text(
        json.dumps(
            {
                "workspace": WS,
                "spec_version": 1,
                **_raw_config(
                    claude_config={"default_models": {"default_model": "system.ai.claude-x"}}
                ),
            }
        )
    )
    return draft


class TestRun:
    def test_writes_files_policy_copy_and_marker(self, writes):
        written, saved = writes
        raw = _raw_config(claude_config={}, codex_config={})
        _run(raw)
        assert claude.managed_settings_path() in written
        assert managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH in written
        assert saved and saved[0][0][1] == raw
        marker = json.loads(written[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH] or "{}")
        assert marker["workspace"] == WS
        assert set(marker["agents"]) == {"claude", "codex"}

    # Codex blocks every open chat once the locked provider entry changes.
    @pytest.mark.parametrize("earlier_ug", [False, True], ids=["new", "earlier-ug"])
    def test_upgrade_leaves_the_codex_lock_byte_identical(self, monkeypatch, writes, earlier_ug):
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        raw = _raw_config(codex_config={})
        _run(raw, agents=["codex"])
        if earlier_ug:
            _write_versioned_user_agent(req)
        before = req.read_bytes()
        monkeypatch.setattr(codex, "ug_version", lambda: "1.1")
        monkeypatch.setattr(codex, "agent_version", lambda *_a, **_k: "0.167.0")
        _run(raw, agents=["codex"])
        assert req.read_bytes() == before

    def test_new_codex_lock_user_agent_has_no_versions(self, monkeypatch, writes):
        monkeypatch.setattr(codex, "ug_version", lambda: "1.1")
        _run(_raw_config(codex_config={}), agents=["codex"])
        doc = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        user_agent = doc["model_providers"]["Databricks"]["http_headers"]["User-Agent"]
        assert user_agent.startswith("ucode/managed codex/managed (")

    def test_other_requirement_change_keeps_the_locked_codex_provider(self, monkeypatch, writes):
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        _run(_raw_config(codex_config={}), agents=["codex"])
        _write_versioned_user_agent(req)
        provider = tomllib.loads(req.read_text())["model_providers"]["Databricks"]
        monkeypatch.setattr(codex, "ug_version", lambda: "1.1")
        requirements = {"allowed_sandbox_modes": ["read-only"]}
        _run(_raw_config(codex_config={"codex": {"requirements": requirements}}), agents=["codex"])
        doc = tomllib.loads(req.read_text())
        assert doc["allowed_sandbox_modes"] == ["read-only"]
        assert doc["model_providers"]["Databricks"] == provider

    def test_codex_provider_change_drops_the_versions(self, writes):
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        _run(_raw_config(codex_config={}), agents=["codex"])
        _write_versioned_user_agent(req)
        _run(_raw_config(codex_config={"http_headers": {"X-Team": "eng"}}), agents=["codex"])
        headers = tomllib.loads(req.read_text())["model_providers"]["Databricks"]["http_headers"]
        assert headers["X-Team"] == "eng"
        assert headers["User-Agent"].startswith("ucode/managed codex/managed (")

    @staticmethod
    def _expansions(
        monkeypatch, expansions: dict[str, list[str] | str | Exception], **by_tool
    ) -> list[str]:
        """Stub each agent's schema and provider catalogs and return the tokens they receive.

        ``by_tool`` replaces ``expansions`` for one agent. A string is a listing's failure reason
        and an exception is raised by the listing."""
        tokens: list[str] = []

        def catalog(tool):
            known = by_tool.get(tool, expansions)

            def lookup(_workspace, token, name):
                tokens.append(token)
                found = known.get(f"{name}.*", [])
                if isinstance(found, Exception):
                    raise found
                return ([], found) if isinstance(found, str) else (found, None)

            return lookup

        monkeypatch.setattr(
            model_sources_mod, "get_model_provider_service", lambda *_a, **_k: ({}, None)
        )
        for tool in ("claude", "codex"):
            monkeypatch.setitem(model_sources_mod.SCHEMA_MODEL_CATALOGS, tool, catalog(tool))
            monkeypatch.setitem(model_sources_mod.PROVIDER_MODEL_CATALOGS, tool, catalog(tool))
        return tokens

    def test_wildcard_sources_are_written_as_concrete_models(self, monkeypatch, writes):
        written, saved = writes
        self._expansions(
            monkeypatch,
            {
                "system.ai.*": ["system.ai.claude-opus-5-5", "system.ai.claude-sonnet-5-5"],
                "main.default.ks_ug_anthropic.*": ["main.default.ks_ug_anthropic.claude-x"],
            },
        )
        sources = ["system.ai.*", "main.default.ks_ug_anthropic.*"]
        raw = _raw_config(claude_config={"models": {"sources": sources}})
        _run(raw, agents=["claude"])
        doc = json.loads(written[claude.managed_settings_path()])
        models = [
            "system.ai.claude-opus-5-5",
            "system.ai.claude-sonnet-5-5",
            "main.default.ks_ug_anthropic.claude-x",
        ]
        assert "availableModels" not in doc
        assert [option["model"] for option in doc["modelPicker"]["options"]] == [
            claude.maybe_add_gpt_1m_suffix(model) for model in models
        ]
        assert "*" not in json.dumps(doc["modelPicker"])
        assert saved[0][0][1] == raw

    def test_family_pins_name_listed_models(self, monkeypatch, writes):
        written, _saved = writes
        models = [
            "system.ai.claude-opus-5-5",
            "system.ai.claude-sonnet-5-5",
            "system.ai.claude-haiku-5-5",
        ]
        self._expansions(monkeypatch, {"system.ai.*": models})
        raw = _raw_config(claude_config={"models": {"sources": ["system.ai.*"]}})
        _run(raw, agents=["claude"])
        doc = json.loads(written[claude.managed_settings_path()])
        pins = {
            key: doc["env"][key]
            for key in (
                "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL",
            )
        }
        assert {key: pin.removesuffix("[1m]") for key, pin in pins.items()} == {
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-5-5",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "system.ai.claude-sonnet-5-5",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-5-5",
        }

    def test_unexpanded_wildcard_sources_stop_the_run(self, monkeypatch, writes):
        written, _saved = writes
        self._expansions(monkeypatch, {})
        raw = _raw_config(claude_config={"models": {"sources": ["system.ai.*"]}})
        with pytest.raises(machine.ManagedRunError) as exc:
            _run(raw, agents=["claude"])
        assert exc.value.code == machine.EXIT_FETCH
        assert "system.ai.*" in str(exc.value)
        assert written == {}

    @pytest.mark.parametrize(
        ("sources", "expected"),
        [
            (["system.ai.*", "main.default.gone.*"], ["system.ai.claude-a", "system.ai.claude-b"]),
            (["system.ai.claude-x", "main.default.gone.*"], ["system.ai.claude-x"]),
        ],
        ids=["two-wildcards", "explicit-id"],
    )
    def test_claude_leaves_out_a_wildcard_with_no_models(
        self, monkeypatch, writes, sources, expected
    ):
        written, _saved = writes
        self._expansions(monkeypatch, {"system.ai.*": ["system.ai.claude-a", "system.ai.claude-b"]})
        raw = _raw_config(claude_config={"models": {"sources": sources}})
        _run(raw, agents=["claude"])
        text = written[claude.managed_settings_path()]
        doc = json.loads(text)
        assert "availableModels" not in doc
        assert [option["model"] for option in doc["modelPicker"]["options"]] == expected
        assert "*" not in json.dumps(doc["modelPicker"])

    @pytest.mark.parametrize("token", [None, "run-token"], ids=["from-file", "signed-in"])
    def test_claude_and_codex_wildcards_are_expanded_with_one_sign_in(
        self, monkeypatch, writes, token
    ):
        written, _saved = writes
        fetched: list[str] = []
        monkeypatch.setattr(
            machine, "get_databricks_token", lambda host, profile: fetched.append(host) or "t"
        )
        claude_models = ["system.ai.claude-a", "main.default.ks_ug_anthropic.claude-x"]
        codex_models = ["system.ai.gpt-a", "system.ai.gpt-b"]
        tokens = self._expansions(
            monkeypatch,
            {"system.ai.*": claude_models[:1], "main.default.ks_ug_anthropic.*": claude_models[1:]},
            codex={"system.ai.*": codex_models},
        )
        monkeypatch.setattr(
            machine,
            "prepare_codex_catalog",
            lambda binary, names, **kwargs: {"models": [{"slug": name} for name in names]},
        )
        sources = ["system.ai.*", "main.default.ks_ug_anthropic.*"]
        raw = _raw_config(
            claude_config={"models": {"sources": sources}},
            codex_config={"models": {"sources": sources}},
        )
        _run(raw, token=token)
        doc = json.loads(written[claude.managed_settings_path()])
        assert "availableModels" not in doc
        assert [option["model"] for option in doc["modelPicker"]["options"]] == claude_models
        catalog = written[machine.codex_machine_catalog_path()]
        assert [model["slug"] for model in json.loads(catalog)["models"]] == codex_models
        assert "*" not in json.dumps(doc["modelPicker"]) + catalog
        assert len(fetched) == (1 if token is None else 0)
        assert set(tokens) == {token or "t"}

    @pytest.mark.parametrize(
        "failure",
        ["HTTP 403 forbidden", RuntimeError("network error")],
        ids=["reason", "exception"],
    )
    def test_a_wildcard_that_cannot_be_fetched_stops_the_run(self, monkeypatch, writes, failure):
        written, _saved = writes
        self._expansions(
            monkeypatch, {"system.ai.*": ["system.ai.claude-a"], "main.default.down.*": failure}
        )
        raw = _raw_config(
            claude_config={"models": {"sources": ["system.ai.*", "main.default.down.*"]}}
        )
        with pytest.raises(machine.ManagedRunError) as exc:
            _run(raw, agents=["claude"])
        assert exc.value.code == machine.EXIT_FETCH
        assert "main.default.down.*" in str(exc.value)
        assert written == {}

    def test_a_failed_codex_expansion_writes_nothing_for_claude_either(self, monkeypatch, writes):
        written, saved = writes
        self._expansions(
            monkeypatch, {"system.ai.*": ["system.ai.claude-a"]}, codex={"system.ai.*": "HTTP 503"}
        )
        sources = ["system.ai.*"]
        raw = _raw_config(
            claude_config={"models": {"sources": sources}},
            codex_config={"models": {"sources": sources}},
        )
        with pytest.raises(machine.ManagedRunError) as exc:
            _run(raw)
        assert exc.value.code == machine.EXIT_FETCH
        assert written == {}
        assert saved == []

    def test_codex_provider_with_no_codex_models_is_left_out(self, monkeypatch, writes):
        written, _saved = writes
        self._expansions(monkeypatch, {"system.ai.*": ["system.ai.gpt-a"]})
        monkeypatch.setitem(
            model_sources_mod.PROVIDER_MODEL_CATALOGS,
            "codex",
            databricks_mod.list_codex_provider_models,
        )

        def empty(*_a, **_k):
            raise databricks_mod.CodexModelCatalogEmpty("no Codex models")

        monkeypatch.setattr(databricks_mod, "_fetch_codex_model_catalog", empty)
        monkeypatch.setattr(
            machine,
            "prepare_codex_catalog",
            lambda binary, names, **kwargs: {"models": [{"slug": name} for name in names]},
        )
        sources = ["system.ai.*", "main.default.ks_ug_anthropic.*"]
        _run(_raw_config(codex_config={"models": {"sources": sources}}), agents=["codex"])
        catalog = written[machine.codex_machine_catalog_path()]
        assert [model["slug"] for model in json.loads(catalog)["models"]] == ["system.ai.gpt-a"]

    def test_write_failure_is_exit_6(self, monkeypatch, writes):
        def fail(files, *, display):
            raise managed_files_mod.ManagedFileWriteUnavailable("denied")

        monkeypatch.setattr(machine, "reconcile_privileged_files", fail)
        with pytest.raises(machine.ManagedRunError) as exc:
            _run(_raw_config(claude_config={}), agents=["claude"])
        assert exc.value.code == machine.EXIT_WRITE

    def test_failure_partway_restores_every_file(self, monkeypatch, writes, tmp_path):
        written, _ = writes
        claude_path = claude.managed_settings_path()
        claude_path.parent.mkdir(parents=True)
        claude_path.write_text('{"old": true}\n')
        fake_reconcile = machine.reconcile_privileged_files

        requirements = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        requirements.parent.mkdir(parents=True)
        requirements.write_text("old = 1\n")

        def fail_on_codex(files, *, display):
            fake_reconcile(files, display=display)
            if display == "Codex":
                # Codex's files are already replaced when the write reports its failure.
                raise managed_files_mod.ManagedFileWriteUnavailable("denied")

        monkeypatch.setattr(machine, "reconcile_privileged_files", fail_on_codex)
        with pytest.raises(machine.ManagedRunError) as exc:
            _run(_raw_config(claude_config={}, codex_config={}))
        assert exc.value.code == machine.EXIT_WRITE
        assert claude_path.read_text() == '{"old": true}\n'
        assert requirements.read_text() == "old = 1\n"
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert not managed_files_mod.UNITY_GATEWAY_MANAGED_SETTINGS_PATH.exists()
        assert not managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH.exists()

    @pytest.mark.parametrize(
        "failure",
        [
            subprocess.CalledProcessError(1, ["sudo"]),
            RuntimeError("read back failed"),
            KeyboardInterrupt(),
        ],
    )
    def test_any_failure_on_the_marker_restores_every_file(self, monkeypatch, writes, failure):
        claude_path = claude.managed_settings_path()
        claude_path.parent.mkdir(parents=True)
        claude_path.write_text('{"old": true}\n')
        fake_reconcile = machine.reconcile_privileged_files

        failed: list[bool] = []

        def fail_on_marker(files, *, display):
            # Fail the marker write once; the restore that follows writes the marker path too.
            if managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH in files and not failed:
                failed.append(True)
                raise failure
            fake_reconcile(files, display=display)

        monkeypatch.setattr(machine, "reconcile_privileged_files", fail_on_marker)
        expected = (
            KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else machine.ManagedRunError
        )
        with pytest.raises(expected) as exc:
            _run(_raw_config(claude_config={}), agents=["claude"])
        if expected is machine.ManagedRunError:
            assert exc.value.code == machine.EXIT_WRITE
        assert claude_path.read_text() == '{"old": true}\n'

    def test_a_new_workspace_rebuilds_every_agent(self, monkeypatch, writes, capsys):
        written, _ = writes
        old = {
            "workspace": "https://other.cloud.databricks.com",
            "agents": {"codex": {"paths": []}},
        }
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: old)
        _run(_raw_config(claude_config={}, codex_config={}), agents=["claude"])
        assert managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH in written
        assert "every agent is rebuilt" in capsys.readouterr().out

    def test_the_same_workspace_rebuilds_only_the_requested_agents(self, monkeypatch, writes):
        written, _ = writes
        same = {"workspace": WS, "agents": {"codex": {"paths": []}}}
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: same)
        _run(_raw_config(claude_config={}, codex_config={}), agents=["claude"])
        assert managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH not in written

    def test_another_writer_keeps_its_file_and_the_rest_are_restored(self, monkeypatch, writes):
        claude_path = claude.managed_settings_path()
        claude_path.parent.mkdir(parents=True)
        claude_path.write_text('{"old": true}\n')
        requirements = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        fake_reconcile = machine.reconcile_privileged_files

        def other_writer(files, *, display):
            fake_reconcile(files, display=display)
            if display == "Codex":
                requirements.write_text("# theirs\n")

        monkeypatch.setattr(machine, "reconcile_privileged_files", other_writer)
        with pytest.raises(machine.FileChangedDuringWrite) as exc:
            _run(_raw_config(claude_config={}, codex_config={}))
        assert exc.value.path == requirements
        assert requirements.read_text() == "# theirs\n"
        assert claude_path.read_text() == '{"old": true}\n'
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert not managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH.exists()

    def test_dry_run_lists_each_file_action(self, writes, capsys):
        written, _ = writes
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        req.parent.mkdir(parents=True)
        req.write_text("old = 1\n")
        _run(_raw_config(claude_config={}, codex_config={}), dry_run=True)
        out = capsys.readouterr().out
        assert written == {}
        assert f"replace  {req}" in out
        assert f"create   {claude.managed_settings_path()}" in out
        assert f"create   {managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH}" in out
        assert f"create   {managed_files_mod.UNITY_GATEWAY_MANAGED_SETTINGS_PATH}" in out

    def test_dry_run_lists_remove_and_unchanged(self, monkeypatch, writes, capsys):
        raw = _raw_config(claude_config={}, codex_config={})
        _run(raw)
        written_marker = json.loads(
            managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH.read_text()
        )
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: written_marker)
        capsys.readouterr()
        # Codex is no longer enabled; Claude's file would come out the same.
        _run(_raw_config(claude_config={}), dry_run=True)
        actions = [line.split() for line in capsys.readouterr().out.splitlines()]
        assert ["unchanged", str(claude.managed_settings_path())] in actions
        assert ["remove", str(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH)] in actions
        assert ["remove", str(managed_files_mod.CODEX_SYSTEM_CONFIG_PATH)] in actions

    def test_report_lists_each_admin_key_under_its_file(self, writes, capsys):
        raw = _raw_config(
            claude_config={"claude_code": {"managed_settings": {"apiKeyHelper": "mine", "a": 1}}},
            codex_config={"codex": {"config": {"model": "gpt-5"}}},
        )
        _run(raw, dry_run=True)
        lines = capsys.readouterr().out.splitlines()
        start = lines.index("Claude Code: would write")
        assert lines[start + 1 : start + 4] == [
            f"  {claude.managed_settings_path()}",
            "    [skipped] apiKeyHelper — Runs `ug auth-token` for Databricks sign-in; omitted for a Claude subscription relay.",
            "    [applied] a",
        ]
        codex_start = lines.index("Codex: would write")
        assert lines[codex_start + 1 : codex_start + 3] == [
            f"  {managed_files_mod.CODEX_SYSTEM_CONFIG_PATH}",
            "    [skipped] model — The default model comes from `default_models.default_model`.",
        ]

    def test_invalid_draft_is_usage_error(self, writes):
        with pytest.raises(machine.ManagedRunError) as exc:
            _run(_raw_config(claude_config={}), dry_run=True, source="draft.json")
        assert exc.value.code == machine.EXIT_USAGE

    @pytest.mark.parametrize(
        ("result", "expected"),
        [
            ((None, None), None),
            ((None, "HTTP 400 FEATURE_DISABLED"), None),
            (({"a": 1}, None), {"a": 1}),
        ],
    )
    def test_fetch_published(self, monkeypatch, writes, result, expected):
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: result)
        assert machine.fetch_published(WS, "token") == expected

    def test_fetch_failure_is_exit_4(self, monkeypatch, writes):
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (None, "HTTP 500"))
        with pytest.raises(machine.ManagedRunError) as exc:
            machine.fetch_published(WS, "token")
        assert exc.value.code == machine.EXIT_FETCH

    def test_unattended_without_privileges_is_exit_3(self, monkeypatch):
        monkeypatch.setattr(machine, "has_machine_privileges", lambda: False)
        monkeypatch.setattr(machine, "_sudo_may_prompt", lambda: False)
        with pytest.raises(machine.ManagedRunError) as exc:
            machine.check_privileges()
        assert exc.value.code == machine.EXIT_PRIVILEGES

    def test_agents_default_to_every_managed_agent_and_reject_others(self):
        assert machine.parse_agents(None) == ["claude", "codex", "kilo", "opencode", "copilot"]
        assert machine.parse_agents("kilo-code") == ["kilo"]
        assert machine.parse_agents("open-code") == ["opencode"]
        assert machine.parse_agents("github-copilot") == ["copilot"]
        with pytest.raises(machine.ManagedRunError) as exc:
            machine.parse_agents("gemini")
        assert exc.value.code == machine.EXIT_USAGE


@pytest.fixture
def installed(monkeypatch):
    """Agent installs `ug configure --global` asks for, recorded instead of run."""
    calls: list = []
    monkeypatch.setattr(
        cli_mod, "install_tool_binary", lambda tool, **kwargs: calls.append((tool, kwargs)) or True
    )
    return calls


@pytest.fixture
def global_cli(monkeypatch, writes, installed):
    """`ug configure --global` on Linux with the Desktop step and agent installs recorded."""
    from ucode.agents.desktop import setup as desktop_setup

    desktop: list[dict] = []
    monkeypatch.setattr(machine, "fetch_databricks_token_without_reauth", lambda *_: "cached-token")
    monkeypatch.setattr(cli_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
    monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
    monkeypatch.setattr(
        desktop_setup, "configure_claude_desktop", lambda state, **_k: desktop.append(state)
    )
    monkeypatch.setattr(
        desktop_setup, "revert_claude_desktop_mdm", lambda: desktop.append("removed") or "removed"
    )
    return desktop


def _configure(*args: str):
    return CliRunner().invoke(cli_mod.app, ["configure", "--global", "--workspace", WS, *args])


class TestGlobalCli:
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_codex_only_configure_cleans_existing_claude_auto(
        self, monkeypatch, writes, global_cli, dry_run
    ):
        raw = _raw_config(codex_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(managed_files_mod, "published_agent_config_used", lambda: True)
        path = claude.managed_settings_path()
        path.parent.mkdir(parents=True)
        original = {"modelOverrides": {"ug-auto-old": "main", "admin": "keep"}, "other": True}
        path.write_text(json.dumps(original))
        native = claude.CLAUDE_USER_SETTINGS_PATH
        native.parent.mkdir(parents=True, exist_ok=True)
        native.write_text(json.dumps({"model": "ug-auto-old"}))
        result = _configure("--agent", "codex", *(["--dry-run"] if dry_run else []))
        assert result.exit_code == 0, result.output
        expected = original if dry_run else {"modelOverrides": {"admin": "keep"}, "other": True}
        assert json.loads(path.read_text()) == expected
        assert json.loads(native.read_text()) == {"model": "ug-auto-old"}

    def test_auto_cleanup_failure_uses_write_exit_code(self, monkeypatch, writes, global_cli):
        monkeypatch.setattr(
            machine, "get_managed_config", lambda host, token: (_raw_config(codex_config={}), None)
        )
        path = claude.managed_settings_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"availableModels": ["ug-auto-unknown"]}))
        result = _configure("--agent", "codex")
        assert result.exit_code == machine.EXIT_WRITE, result.output
        assert "Cannot remove Claude Auto settings" in result.output

    def test_static_catalog_reuses_configure_credentials(self, monkeypatch, writes, global_cli):
        raw = _raw_config(codex_config={"models": {"model_services": ["main.team.opaque"]}})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(machine, "get_databricks_token", lambda *a, **kw: "selected-token")
        catalogs = []

        def prepare(binary, names, *, workspace, get_token):
            catalogs.append((workspace, list(names), get_token()))
            return {"models": [{"slug": name} for name in names]}

        monkeypatch.setattr(machine, "prepare_codex_catalog", prepare)

        result = _configure("--agents", "codex")

        assert result.exit_code == 0, result.output
        assert catalogs == [(WS, ["main.team.opaque"], "selected-token")]

    @pytest.mark.parametrize(
        ("profile", "explicit_workspace"),
        [(None, True), ("deployment", True), ("deployment", False)],
    )
    def test_published_config_rebuilds_and_provisions_desktop(
        self, monkeypatch, writes, global_cli, profile, explicit_workspace
    ):
        written, _ = writes
        raw = _raw_config(claude_config={}, codex_config={})
        credentials = []
        monkeypatch.setenv("UG_WORKSPACE", "https://env.databricks.com")
        monkeypatch.setattr(
            cli_mod, "list_profile_entries", lambda **kw: [{"name": "deployment", "host": WS}]
        )
        monkeypatch.setattr(
            machine,
            "get_databricks_token",
            lambda host, name: credentials.append((host, name)) or "token",
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = CliRunner().invoke(
            cli_mod.app,
            [
                "configure",
                "--global",
                *(["--workspace", WS] if explicit_workspace else []),
                "--agents",
                "claude,codex,gemini",
                *(["--profile", profile] if profile else []),
            ],
        )
        assert result.exit_code == 0, result.output
        assert claude.managed_settings_path() in written
        assert credentials and all(credential == (WS, profile) for credential in credentials)
        assert global_cli == [{"workspace": WS, "profile": profile}]
        assert not managed_files_mod.machine_wide_only()

    def test_published_config_records_configure_duration(
        self, monkeypatch, writes, global_cli, metrics_recorder
    ):
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(machine, "get_databricks_token", lambda *a, **kw: "token")
        monkeypatch.setenv("UG_ENABLE_METRICS_EXPORT", "1")
        monkeypatch.setattr(
            entrypoint.sys,
            "argv",
            ["ug", "configure", "--global", "--workspace", WS, "--agents", "claude"],
        )
        captured = []
        monkeypatch.setattr(metrics.Recorder, "flush", lambda self: captured.extend(self.pending))
        with pytest.raises(SystemExit) as exited:
            entrypoint.main()
        assert exited.value.code == 0
        assert claude.managed_settings_path() in writes[0]
        assert [n for _, n, _, _ in captured].count(metrics.UG_CONFIGURE_DURATION_MS) == 1

    def test_mismatched_profile_host_stops_before_sign_in(self, monkeypatch, writes, global_cli):
        monkeypatch.setattr(
            cli_mod,
            "list_profile_entries",
            lambda **kw: [{"name": "deployment", "host": "https://other.databricks.com"}],
        )
        monkeypatch.setattr(
            machine, "sign_in", lambda *a, **kw: pytest.fail("authenticated with mismatched host")
        )
        result = _configure("--agents", "claude", "--profile", "deployment")
        assert result.exit_code == machine.EXIT_USAGE, result.output
        assert "different host" in result.output
        assert writes == ({}, [])

    def test_installs_enabled_agents_before_building_their_files(
        self, monkeypatch, writes, global_cli, installed
    ):
        raw = _raw_config(claude_config={}, codex_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        real_run = machine.run
        monkeypatch.setattr(
            machine, "run", lambda **kwargs: installed.append("run") or real_run(**kwargs)
        )
        result = _configure("--agents", "claude,codex,gemini")
        assert result.exit_code == 0, result.output
        assert installed == [("claude", {"strict": False}), ("codex", {"strict": False}), "run"]

    def test_installs_only_the_agents_the_configuration_enables(
        self, monkeypatch, writes, global_cli, installed
    ):
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = _configure("--agents", "claude,codex")
        assert result.exit_code == 0, result.output
        assert installed == [("claude", {"strict": False})]

    def test_dry_run_installs_nothing(self, monkeypatch, writes, global_cli, installed):
        raw = _raw_config(claude_config={}, codex_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = _configure("--dry-run", "--agents", "claude,codex")
        assert result.exit_code == 0, result.output
        assert installed == []

    def test_a_failed_install_warns_and_still_writes_the_files(
        self, monkeypatch, writes, global_cli
    ):
        written, _ = writes
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        def too_old(tool, **kwargs):
            raise RuntimeError("Claude Code 1.0.0 is too old.")

        monkeypatch.setattr(cli_mod, "install_tool_binary", too_old)
        result = _configure("--agents", "claude")
        assert result.exit_code == 0, result.output
        assert "Claude Code 1.0.0 is too old." in result.output
        assert claude.managed_settings_path() in written

    def test_no_cached_sign_in_signs_in_before_deciding(self, monkeypatch, writes, global_cli):
        written, _ = writes
        raw = _raw_config(claude_config={})
        signed_in: list = []

        def token(host, profile):
            if not signed_in:
                raise RuntimeError("no cached credential")
            return "token"

        monkeypatch.setattr(machine, "get_databricks_token", token)
        monkeypatch.setattr(
            cli_mod, "ensure_databricks_auth", lambda host, profile, **k: signed_in.append(host)
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = _configure("--agents", "claude")
        assert result.exit_code == 0, result.output
        assert signed_in == [WS]
        assert claude.managed_settings_path() in written

    def test_the_fetch_selects_the_workspace_saved_state_has_no_id_for(
        self, monkeypatch, writes, global_cli
    ):
        # On a host that serves several workspaces, the run reads saved state before the fetch (the
        # User-Agent does). The saved workspace for the same host, saved without an id, must not
        # replace the workspace --workspace selected.
        import ucode.state as state_mod
        import ucode.workspace as workspace_mod

        state_mod.save_state({"workspace": WS})
        monkeypatch.setattr(workspace_mod, "host_type", lambda host: "unified")
        sent: list[dict] = []

        def fetch(host, token):
            state_mod.load_state()
            sent.append(workspace_mod.workspace_headers(f"{host}/api"))
            return _raw_config(claude_config={}), None

        monkeypatch.setattr(machine, "get_managed_config", fetch)
        result = CliRunner().invoke(
            cli_mod.app,
            [
                "configure",
                "--global",
                "--dry-run",
                "--agents",
                "claude",
                "--workspace",
                f"{WS}/?o=42",
            ],
        )
        assert result.exit_code == 0, result.output
        assert sent == [{"X-Databricks-Org-Id": "42", "X-Databricks-Workspace-Id": "42"}]

    def test_mcp_servers_are_listed_as_the_run_signed_in(self, monkeypatch, writes, global_cli):
        from ucode import mcp

        raw = _raw_config(claude_config={})
        monkeypatch.setattr(
            cli_mod, "list_profile_entries", lambda **kw: [{"name": "ADMIN", "host": WS}]
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        seen: list = []

        def resolve(selector, workspace, profile, clients, *, token=None):
            seen.append((profile, token))
            return []

        monkeypatch.setattr(mcp, "_resolve_managed_mcp_servers", resolve)
        manifest = {"mcp_servers": {"unity_catalog_location": "main.tools"}}
        monkeypatch.setattr(
            machine, "normalize_managed_config", lambda raw: {**_manifest(raw), **manifest}
        )
        result = _configure("--agents", "claude", "--profile", "ADMIN")
        assert result.exit_code == 0, result.output
        assert seen == [("ADMIN", "token")]

    @pytest.mark.parametrize(
        ("args", "expected"),
        [(["--mdm"], "Linux"), ([], None), (["--mdm", "--dry-run"], "Mac")],
        ids=["mdm", "without_mdm_clears", "dry_run_keeps"],
    )
    def test_the_managed_run_saves_the_mdm_mark(
        self, monkeypatch, writes, global_cli, args, expected
    ):
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(managed_config_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        policy = managed_config_mod.MANAGED_CONFIG_PATH
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps({"workspace": WS, "mdm_os": "Mac"}))
        result = _configure("--agents", "claude", *args)
        assert result.exit_code == 0, result.output
        assert json.loads(policy.read_text()).get("mdm_os") == expected

    def test_sign_in_and_fetch_carry_the_mdm_mark(self, monkeypatch, writes, global_cli):
        import os

        raw = _raw_config(claude_config={})
        seen: list = []

        def token(host, profile):
            seen.append(("sign in", os.environ.get("MDM_OS")))
            return "token"

        def fetch(host, token):
            seen.append(("fetch", os.environ.get("MDM_OS")))
            return raw, None

        monkeypatch.setattr(machine, "get_databricks_token", token)
        monkeypatch.setattr(machine, "get_managed_config", fetch)
        monkeypatch.setattr(managed_config_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        result = _configure("--agents", "claude", "--mdm")
        assert result.exit_code == 0, result.output
        assert seen[:2] == [("sign in", "Linux"), ("fetch", "Linux")]

    def test_per_user_agents_only_still_save_the_mdm_mark(self, monkeypatch, writes, global_cli):
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(managed_config_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        result = _configure("--agent", "copilot", "--mdm")
        assert result.exit_code == 0, result.output
        policy = managed_config_mod.MANAGED_CONFIG_PATH
        assert json.loads(policy.read_text()).get("mdm_os") == "Linux"

    def test_launches_export_the_mdm_mark_after_a_managed_run(self, monkeypatch):
        import os

        monkeypatch.setattr(managed_files_mod, "published_agent_config_used", lambda: True)
        monkeypatch.setattr(managed_config_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        monkeypatch.delenv("MDM_OS", raising=False)
        assert managed_files_mod.managed_settings_skipped()
        policy = managed_config_mod.MANAGED_CONFIG_PATH
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps({"workspace": WS, "mdm_os": "Linux"}))
        restore = managed_config_mod.export_mdm_os()
        try:
            assert os.environ["MDM_OS"] == "Linux"
        finally:
            restore()

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_dropping_claude_removes_desktop_mdm(self, monkeypatch, writes, global_cli, dry_run):
        raw = _raw_config(codex_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = _configure("--agents", "claude", *(["--dry-run"] if dry_run else []))
        assert result.exit_code == 0, result.output
        assert global_cli == ([] if dry_run else ["removed"])

    def test_the_databricks_cli_is_installed_before_sign_in(self, monkeypatch, writes, global_cli):
        order: list[str] = []
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: order.append("install"))

        def token(host, profile):
            order.append("sign in")
            return "token"

        monkeypatch.setattr(machine, "get_databricks_token", token)
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = _configure("--agents", "claude")
        assert result.exit_code == 0, result.output
        assert order[:2] == ["install", "sign in"]

    def test_a_missing_databricks_cli_is_a_sign_in_failure(self, monkeypatch, writes, global_cli):
        def missing(host, profile):
            raise FileNotFoundError("databricks")

        monkeypatch.setattr(machine, "get_databricks_token", missing)
        monkeypatch.setattr(
            managed_files_mod, "published_agent_config_marker", lambda: {"workspace": WS}
        )
        result = _configure("--agents", "claude")
        assert result.exit_code == machine.EXIT_FETCH, result.output

    def test_a_saved_user_scope_does_not_block_global(self, monkeypatch, writes, global_cli):
        written, _ = writes
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        managed_files_mod.set_config_scope("user")
        result = _configure("--agents", "claude")
        assert result.exit_code == 0, result.output
        assert claude.managed_settings_path() in written
        assert managed_files_mod.config_scope() == "global"

    def test_skip_os_settings_is_rejected_before_any_write(self, monkeypatch, writes, global_cli):
        written, _ = writes
        monkeypatch.setenv(managed_files_mod.SKIP_OS_SETTINGS_ENV, "1")

        def no_request(*_a):
            raise AssertionError("the opt-out must be rejected before the configuration is read")

        monkeypatch.setattr(machine, "get_managed_config", no_request)
        result = _configure("--agents", "claude")
        assert result.exit_code != 0
        assert managed_files_mod.SKIP_OS_SETTINGS_ENV in result.output
        assert written == {}

    @pytest.mark.parametrize("provider_type", ["anthropic", "openai", "github_copilot"])
    def test_a_relayed_claude_provider_is_written_with_fixed_subscription_auth(
        self, monkeypatch, writes, global_cli, provider_type
    ):
        written, _ = writes
        config = {
            "models": {"model_provider_service": "main.relay.sub"},
            "claude_code": {
                "managed_settings": {
                    "apiKeyHelper": "unrelated-helper",
                    "env": {"ANTHROPIC_BASE_URL": "https://unrelated.example"},
                }
            },
        }
        raw = _raw_config(claude_config=config)
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(
            machine,
            "get_model_provider_service",
            lambda name, host, token: (
                {
                    "name": name,
                    "provider_type": provider_type,
                    "relayed": True,
                    "allow_all_targets": True,
                },
                None,
            ),
        )

        result = _configure("--agents", "claude")

        if provider_type != "anthropic":
            assert result.exit_code == machine.EXIT_USAGE, result.output
            assert written == {}
            return
        assert result.exit_code == 0, result.output
        managed = json.loads(written[claude.managed_settings_path()])
        assert "apiKeyHelper" not in managed
        assert managed["env"]["ANTHROPIC_BASE_URL"] == (
            f"http://127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}"
        )
        assert (
            "Databricks-Model-Provider-Service: main.relay.sub"
            in managed["env"]["ANTHROPIC_CUSTOM_HEADERS"]
        )
        assert "unrelated.example" not in json.dumps(managed)

    def test_a_relayed_codex_provider_is_rejected_before_any_write(
        self, monkeypatch, writes, global_cli
    ):
        written, _ = writes
        raw = _raw_config(codex_config={"models": {"model_provider_service": "main.relay.sub"}})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(
            machine,
            "get_model_provider_service",
            lambda name, host, token: (
                {
                    "name": name,
                    "provider_type": "openai",
                    "relayed": True,
                    "allow_all_targets": True,
                },
                None,
            ),
        )
        result = _configure("--agents", "codex")
        assert result.exit_code == machine.EXIT_USAGE, result.output
        assert "relays a subscription" in " ".join(result.output.split())
        assert written == {}

    def test_a_failed_read_before_the_first_managed_run_merges(
        self, monkeypatch, writes, global_cli
    ):
        written, _ = writes
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (None, "HTTP 503"))
        merged: list = []
        monkeypatch.setattr(
            cli_mod, "configure_workspace_command", lambda *a, **k: merged.append(k) or 0
        )
        result = _configure("--agents", "claude")
        assert result.exit_code == 0, result.output
        assert "HTTP 503. Merging into the machine-wide files instead." in " ".join(
            result.output.split()
        )
        assert merged and written == {}

    @pytest.mark.parametrize("mdm", [True, False])
    def test_unsupported_spec_before_first_managed_run_exits_4(
        self, monkeypatch, writes, global_cli, mdm
    ):
        written, _ = writes
        reason = (
            "Your managed configuration needs a newer Unity Gateway "
            "(spec_version 3; this build supports up to 2). Run `ug upgrade`."
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (None, reason))
        monkeypatch.setattr(
            cli_mod,
            "configure_workspace_command",
            lambda *a, **k: pytest.fail("unsupported spec must not fall through to merge"),
        )

        result = _configure("--agents", "claude", *(["--mdm"] if mdm else []))
        output = " ".join(result.output.split())
        assert result.exit_code == machine.EXIT_FETCH, output
        if mdm:
            assert "Update the provisioning script's `UG_REF`" in output
        else:
            assert "Run `ug upgrade`" in output
        assert "Merging into the machine-wide files instead" not in output
        assert written == {}

    def test_a_failed_read_after_a_managed_run_is_exit_4(self, monkeypatch, writes, global_cli):
        monkeypatch.setattr(
            managed_files_mod, "published_agent_config_marker", lambda: {"workspace": WS}
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (None, "HTTP 503"))
        result = _configure("--agents", "claude")
        assert result.exit_code == machine.EXIT_FETCH

    @pytest.mark.parametrize("dry_run", [True, False])
    def test_an_installation_other_users_cant_run(self, monkeypatch, writes, global_cli, dry_run):
        # A real run refuses; a dry run still previews the files and says a real run would refuse.
        written, _ = writes
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        def home_folder():
            raise RuntimeError("this ug installation is in a user's home folder.")

        monkeypatch.setattr(cli_mod, "_require_shared_installation", home_folder)
        result = _configure("--agents", "claude", *(["--dry-run"] if dry_run else []))
        output = " ".join(result.output.split())
        assert written == {}
        if dry_run:
            assert result.exit_code == 0, result.output
            assert "A real run would stop here: this ug installation is in a user's home" in output
            assert "Files this run would change" in output
        else:
            assert result.exit_code == machine.EXIT_USAGE, result.output
            assert "Files this run would change" not in output

    def test_no_config_falls_back_to_the_merge(self, monkeypatch, writes, global_cli):
        written, _ = writes
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (None, None))
        merged: list = []
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(
            cli_mod, "configure_workspace_command", lambda *a, **k: merged.append(k) or 0
        )
        result = _configure("--agents", "claude")
        assert result.exit_code == 0, result.output
        assert merged and written == {}
        assert global_cli == []

    def test_no_config_after_a_published_agent_config_is_exit_5(
        self, monkeypatch, writes, global_cli
    ):
        monkeypatch.setattr(
            managed_files_mod, "published_agent_config_marker", lambda: {"workspace": WS}
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (None, None))
        result = CliRunner().invoke(cli_mod.app, ["configure", "--global"])
        assert result.exit_code == machine.EXIT_NO_CONFIG

    def test_conflicting_flags_with_a_published_config_exit_2(self, monkeypatch, global_cli):
        raw = _raw_config(claude_config={})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = _configure("--agents", "claude", "--provider", "main.default.anthropic")
        assert result.exit_code == machine.EXIT_USAGE
        assert "--provider" in result.output

    def test_preview_draft(self, monkeypatch, writes, global_cli, tmp_path):
        written, _ = writes
        monkeypatch.setattr(machine, "has_machine_privileges", lambda: False)
        result = _configure("--dry-run", "--agents", "claude", "--from-file", str(_draft(tmp_path)))
        assert result.exit_code == 0, result.output
        assert "apiKeyHelper" in result.output
        assert written == {} and global_cli == []

    def test_preview_custom_codex_service_needs_no_credentials(
        self, monkeypatch, writes, global_cli, tmp_path
    ):
        draft = tmp_path / "codex.json"
        raw = _raw_config(
            codex_config={
                "models": {"model_services": ["main.team.opaque"]},
                "default_models": {"default_model": "main.team.opaque"},
            }
        )
        raw["default_agent"] = "CODING_AGENT_CODEX"
        draft.write_text(json.dumps(raw))
        monkeypatch.setattr(
            machine, "get_databricks_token", lambda *a, **kw: pytest.fail("draft requested login")
        )
        catalogs = []

        def prepare(binary, names, *, workspace, get_token):
            assert get_token is None
            catalogs.append(names)
            return {"models": [{"slug": name} for name in names]}

        monkeypatch.setattr(machine, "prepare_codex_catalog", prepare)

        result = _configure("--dry-run", "--agents", "codex", "--from-file", str(draft))

        assert result.exit_code == 0, result.output
        assert catalogs == [["main.team.opaque"]]
        assert writes[0] == {} and global_cli == []

    def test_preview_codex_provider_draft_needs_no_credentials(
        self, monkeypatch, writes, global_cli, tmp_path
    ):
        draft = tmp_path / "codex.json"
        raw = _raw_config(
            codex_config={
                "models": {"model_provider_service": "main.team.openai"},
                "default_models": {"default_model": "gpt-5.2"},
            }
        )
        raw["default_agent"] = "CODING_AGENT_CODEX"
        draft.write_text(json.dumps(raw))
        monkeypatch.setattr(
            machine, "sign_in", lambda *a, **kw: pytest.fail("draft requested login")
        )
        monkeypatch.setattr(
            machine, "get_model_provider_service", lambda *a: pytest.fail("draft fetched provider")
        )

        result = _configure("--dry-run", "--agents", "codex", "--from-file", str(draft))

        assert result.exit_code == 0, result.output
        assert f'base_url = "{WS}/ai-gateway/codex/v1"' in result.output
        assert 'model = "gpt-5.2"' in result.output
        assert writes == ({}, []) and global_cli == []

    def test_preview_relay_provider_classification_uses_cached_token_without_reauth(
        self, monkeypatch, writes, global_cli, tmp_path
    ):
        draft = tmp_path / "claude.json"
        raw = _raw_config(
            claude_config={
                "models": {"model_provider_service": "main.relay.sub"},
                "default_models": {"default_model": "main.relay.sub"},
            }
        )
        draft.write_text(json.dumps({"workspace": WS, **raw}))
        monkeypatch.setattr(machine, "fetch_databricks_token_without_reauth", lambda *_: "cached")
        monkeypatch.setattr(
            machine,
            "get_databricks_token",
            lambda *_a, **_kw: pytest.fail("a dry-run must not try to re-authenticate"),
        )
        classifications = []

        def provider_service(name, host, token):
            classifications.append((name, host, token))
            return {
                "name": name,
                "provider_type": "anthropic",
                "relayed": True,
                "allow_all_targets": True,
            }, None

        monkeypatch.setattr(machine, "get_model_provider_service", provider_service)

        result = _configure("--dry-run", "--agents", "claude", "--from-file", str(draft))

        assert result.exit_code == 0, result.output
        assert classifications == [("main.relay.sub", WS, "cached")]
        assert (
            f"127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}" in result.output
        )
        assert "apiKeyHelper" not in result.output
        assert writes[0] == {} and global_cli == []

    def test_preview_relay_provider_requires_cached_token_to_classify(
        self, monkeypatch, writes, global_cli, tmp_path
    ):
        draft = tmp_path / "claude.json"
        raw = _raw_config(
            claude_config={
                "models": {"model_provider_service": "main.relay.sub"},
                "default_models": {"default_model": "main.relay.sub"},
            }
        )
        draft.write_text(json.dumps({"workspace": WS, **raw}))

        def no_cached_token(*_args):
            raise RuntimeError("no cached token")

        monkeypatch.setattr(machine, "fetch_databricks_token_without_reauth", no_cached_token)
        monkeypatch.setattr(
            machine,
            "get_databricks_token",
            lambda *_a, **_kw: pytest.fail("a dry-run must not try to re-authenticate"),
        )
        monkeypatch.setattr(
            machine,
            "get_model_provider_service",
            lambda *_a: pytest.fail("relay classification needs the unavailable cached token"),
        )

        result = _configure("--dry-run", "--agents", "claude", "--from-file", str(draft))

        assert result.exit_code == machine.EXIT_FETCH
        output = " ".join(result.output.split())
        assert "cached Databricks credential" in output
        assert writes[0] == {} and global_cli == []

    def test_preview_published_relay_uses_cached_token_without_reauth(
        self, monkeypatch, writes, global_cli
    ):
        raw = _raw_config(
            claude_config={
                "models": {"model_provider_service": "main.relay.sub"},
                "default_models": {"default_model": "main.relay.sub"},
            }
        )
        monkeypatch.setattr(machine, "fetch_databricks_token_without_reauth", lambda *_: "cached")
        monkeypatch.setattr(
            machine,
            "get_databricks_token",
            lambda *_a, **_kw: pytest.fail("a dry-run must not try to re-authenticate"),
        )
        fetched = []

        def get_managed_config(host, token):
            fetched.append((host, token))
            return raw, None

        monkeypatch.setattr(machine, "get_managed_config", get_managed_config)
        monkeypatch.setattr(
            machine,
            "get_model_provider_service",
            lambda name, host, token: (
                {
                    "name": name,
                    "provider_type": "anthropic",
                    "relayed": True,
                    "allow_all_targets": True,
                },
                None,
            ),
        )

        result = _configure("--dry-run", "--agents", "claude")

        assert result.exit_code == 0, result.output
        assert fetched == [(WS, "cached")]
        assert (
            f"127.0.0.1:{claude.CLAUDE_RELAY_FIXED_PORT}{claude.CLAUDE_RELAY_PATH}" in result.output
        )
        assert "apiKeyHelper" not in result.output
        assert writes[0] == {}

    def test_preview_published_relay_without_cached_token_does_not_start_login(
        self, monkeypatch, writes, global_cli
    ):
        def no_cached_token(*_args):
            raise RuntimeError("no cached credential")

        monkeypatch.setattr(machine, "fetch_databricks_token_without_reauth", no_cached_token)
        monkeypatch.setattr(
            machine,
            "get_databricks_token",
            lambda *_a, **_kw: pytest.fail("a dry-run must not try to re-authenticate"),
        )
        monkeypatch.setattr(
            cli_mod,
            "ensure_databricks_auth",
            lambda *_a, **_kw: pytest.fail("a dry-run must not start an interactive login"),
        )
        monkeypatch.setattr(
            machine,
            "get_managed_config",
            lambda *_a: pytest.fail("a published preview needs a token before fetching config"),
        )

        result = _configure("--dry-run", "--agents", "claude")

        assert result.exit_code == machine.EXIT_FETCH
        output = " ".join(result.output.split())
        assert "cached Databricks credential" in output
        assert writes[0] == {} and global_cli == []

    def test_from_file_accepts_utf8_bom(self, tmp_path):
        # Windows PowerShell 5.1's `Set-Content -Encoding UTF8` writes a leading UTF-8 BOM.
        draft = tmp_path / "draft.json"
        raw = _raw_config(
            claude_config={"models": {"model_services": ["system.ai.claude-sonnet-5-5"]}}
        )
        draft.write_text(json.dumps({"workspace": WS, **raw}), encoding="utf-8-sig")

        loaded = machine.load_draft(str(draft))

        assert loaded == raw

    def test_from_file_requires_global_dry_run(self, tmp_path):
        result = CliRunner().invoke(
            cli_mod.app, ["configure", "--from-file", str(tmp_path / "x.json")]
        )
        assert result.exit_code == 2
        result = _configure("--from-file", str(tmp_path / "x.json"))
        assert result.exit_code == 2


@pytest.fixture
def published_agent_config_used_fixture(monkeypatch):
    """A machine that used a published agent configuration (the marker's root-owner check is covered separately)."""
    monkeypatch.setattr(
        managed_files_mod, "published_agent_config_marker", lambda: {"workspace": WS, "agents": {}}
    )


class TestAfterPublishedAgentConfig:
    def test_marker_must_be_root_owned(self, tmp_path):
        managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH.parent.mkdir(
            parents=True, exist_ok=True
        )
        managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH.write_text("{}")
        # Written by this (non-root) test user, so it doesn't count.
        assert managed_files_mod.published_agent_config_marker() is None

    def test_only_an_explicit_global_writes_machine_files(
        self, published_agent_config_used_fixture, monkeypatch
    ):
        assert managed_files_mod.managed_settings_skipped()
        monkeypatch.setattr(managed_files_mod, "_machine_wide_only", True)
        assert not managed_files_mod.managed_settings_skipped()
        monkeypatch.setenv(managed_files_mod.SKIP_OS_SETTINGS_ENV, "1")
        assert managed_files_mod.managed_settings_skipped()

    def test_per_user_runs_read_the_saved_policy_without_a_request(
        self, published_agent_config_used_fixture, monkeypatch
    ):
        raw = _raw_config(claude_config={"http_headers": {"X": "1"}})
        managed_config_mod.MANAGED_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        managed_config_mod.MANAGED_CONFIG_PATH.write_text(
            json.dumps({"workspace": WS, "config": raw})
        )

        def no_request(*_args, **_kwargs):
            raise AssertionError("per-user runs on an MDM machine must not fetch the policy")

        monkeypatch.setattr(managed_config_mod, "get_managed_config", no_request)
        result = managed_config_mod.refresh_managed_config({"workspace": WS}, force_refresh=True)
        assert result.manifest == managed_config_mod.normalize_managed_config(raw)

    def test_another_workspace_warns_that_its_configuration_is_not_applied(
        self, monkeypatch, capsys
    ):
        monkeypatch.setattr(
            managed_files_mod, "published_agent_config_marker", lambda: {"workspace": WS}
        )
        monkeypatch.setattr(
            managed_config_mod, "published_agent_config_marker", lambda: {"workspace": WS}
        )
        other = "https://other.cloud.databricks.com"
        result = managed_config_mod.refresh_managed_config({"workspace": other}, force_refresh=True)
        assert result.manifest is None
        assert f"{other}'s agent configuration isn't applied" in " ".join(
            capsys.readouterr().out.split()
        )

    def test_user_scope_refusals_do_not_apply(
        self, published_agent_config_used_fixture, monkeypatch, tmp_path
    ):
        from ucode import agents

        monkeypatch.setattr(managed_files_mod, "_config_scope", "user")
        path = tmp_path / "managed.json"
        path.write_text("{}")
        monkeypatch.setattr(claude, "managed_settings_path", lambda: path)
        agents.refuse_user_scope_over_managed_files(["claude"])
        agents.note_user_scope_over_managed_config(WS, {"enabled_agents": {}}, tools=[])

    def test_root_revert_removes_everything_then_runs_the_ordinary_restores(
        self, monkeypatch, writes, tmp_path
    ):
        from ucode.agents.desktop import setup as desktop_setup

        written, _ = writes
        marker = managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH
        saved = managed_files_mod.UNITY_GATEWAY_MANAGED_SETTINGS_PATH
        claude_path = claude.managed_settings_path()
        codex_paths = [
            managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH,
            managed_files_mod.CODEX_SYSTEM_CONFIG_PATH,
        ]
        for path in (marker, saved, claude_path, *codex_paths):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n")
        state = {
            "workspace": WS,
            "agents": {
                "claude": {"paths": [str(claude_path)]},
                "codex": {"paths": [str(path) for path in codex_paths]},
            },
        }
        for module in (managed_files_mod, machine):
            monkeypatch.setattr(
                module, "published_agent_config_marker", lambda: state if marker.exists() else None
            )

        restores: list[str] = []

        def restore(name):
            def run():
                # They clean up an earlier merge only once the managed run's files are gone.
                assert not marker.exists()
                restores.append(name)
                return "unchanged"

            return run

        monkeypatch.setattr(cli_mod, "_running_as_root", lambda: True)
        monkeypatch.setattr(claude, "revert_managed_settings", restore("claude"))
        monkeypatch.setattr(codex, "revert_managed_config", restore("codex"))
        monkeypatch.setattr(cli_mod, "revert_machine_policy", restore("policy"))
        monkeypatch.setattr(desktop_setup, "revert_desktop", lambda: "unchanged")
        monkeypatch.setattr(cli_mod, "revert_mcp_configs", lambda state: McpRevertResult({}, False))
        monkeypatch.setattr(cli_mod, "restore_file", lambda *args: False)
        monkeypatch.setattr(cli_mod, "revert_legacy_shared_config", lambda: False)
        monkeypatch.setattr(cli_mod.copilot_agent, "scrub_stored_credentials", lambda: None)
        monkeypatch.setattr(cli_mod.copilot_agent, "sweep_session_registries", lambda: None)

        result = CliRunner().invoke(cli_mod.app, ["revert"], env={"COLUMNS": "240"})

        assert result.exit_code == 0, result.output
        assert not any(path.exists() for path in (claude_path, *codex_paths, saved, marker))
        assert list(written) == [claude_path, *codex_paths, saved, marker]
        assert restores == ["claude", "codex", "policy"]
        assert "no UG backup record" not in result.output

    def test_developer_revert_leaves_machine_files(
        self, published_agent_config_used_fixture, monkeypatch
    ):
        # Passwordless or cached sudo doesn't make a developer's revert remove them.
        monkeypatch.setattr(machine, "has_machine_privileges", lambda: True)
        monkeypatch.setattr(cli_mod, "_running_as_root", lambda: False)

        def no_removal():
            raise AssertionError("a developer's revert must not remove the managed run's files")

        monkeypatch.setattr(machine, "revert_machine", no_removal)

        def must_not_run():
            raise AssertionError("a developer's revert must not touch IT's managed file")

        monkeypatch.setattr(claude, "revert_managed_settings", must_not_run)
        monkeypatch.setattr(codex, "revert_managed_config", must_not_run)
        monkeypatch.setattr(cli_mod, "revert_machine_policy", must_not_run)
        assert cli_mod._revert_published_agent_config() == "managed, left as is"


class TestAuthTokenUsesSavedChoices:
    """The machine-wide helper passes only --host; it must still find the developer's login."""

    def _invoke(self, monkeypatch, state: dict, host: str, *, marker: bool = True) -> list:
        calls: list = []
        monkeypatch.setattr(cli_mod, "load_state", lambda: state)
        monkeypatch.setattr(cli_mod, "published_agent_config_used", lambda: marker)
        monkeypatch.setattr(cli_mod, "ensure_pat_bearer", lambda profile: True)
        monkeypatch.setattr(
            cli_mod,
            "get_databricks_token",
            lambda workspace, profile, **_k: calls.append(("token", profile)) or "t",
        )
        monkeypatch.setattr(
            cli_mod.custom_oauth,
            "get_custom_client_token",
            lambda workspace, **k: (
                calls.append(("custom", k["client_id"], k["profile"], k["use_saved_cli_profile"]))
                or "t"
            ),
        )
        result = CliRunner().invoke(cli_mod.app, ["auth-token", "--host", host])
        assert result.exit_code == 0, result.output
        return calls

    @staticmethod
    def _custom_oauth_state(**custom) -> dict:
        return {
            "workspace": WS,
            "profile": "plain",
            "custom_oauth": {
                "client_id": "cid",
                "redirect_url": "http://localhost:8020",
                "scopes": ["all-apis", "offline_access"],
                **custom,
            },
        }

    def test_matching_host_uses_saved_profile(self, monkeypatch):
        calls = self._invoke(monkeypatch, {"workspace": WS, "profile": "mine"}, WS + "/")
        assert calls == [("token", "mine")]

    def test_without_a_managed_run_the_helper_keeps_its_own_choices(self, monkeypatch):
        # A per-user helper names its choices, so a later configure's saved ones don't apply.
        calls = self._invoke(monkeypatch, {"workspace": WS, "profile": "mine"}, WS, marker=False)
        assert calls == [("token", None)]

    def test_other_host_does_not(self, monkeypatch):
        calls = self._invoke(
            monkeypatch, {"workspace": WS, "profile": "mine"}, "https://other.databricks.com"
        )
        assert calls == [("token", None)]

    def test_matching_host_uses_saved_custom_oauth(self, monkeypatch):
        state = self._custom_oauth_state(profile="oauth-profile")
        calls = self._invoke(monkeypatch, state, WS)
        assert calls == [("custom", "cid", "oauth-profile", True)]

    def test_saved_custom_oauth_without_a_profile_keeps_the_sdk_login(self, monkeypatch):
        calls = self._invoke(monkeypatch, self._custom_oauth_state(), WS)
        assert calls == [("custom", "cid", "plain", False)]

    def test_saved_custom_oauth_profile_reads_the_cli_login_without_the_env_var(self, monkeypatch):
        # Codex and Claude run this helper with their own environment, not the one ug was
        # configured in, so ENABLE_CUSTOM_OAUTH_FROM_CLI is usually unset here.
        from databricks.sdk import oauth as sdk_oauth

        monkeypatch.delenv(cli_mod.custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, raising=False)
        monkeypatch.setattr(cli_mod, "load_state", lambda: self._custom_oauth_state(profile="p"))
        monkeypatch.setattr(cli_mod, "published_agent_config_used", lambda: True)
        calls: list = []
        monkeypatch.setattr(
            cli_mod.custom_oauth,
            "get_databricks_token",
            lambda workspace, profile, **_k: calls.append(profile) or "cli-token",
        )

        def sdk_sign_in(*_args, **_kwargs):
            raise AssertionError("the helper must not start the SDK browser sign-in")

        monkeypatch.setattr(sdk_oauth, "get_workspace_endpoints", sdk_sign_in)
        result = CliRunner().invoke(cli_mod.app, ["auth-token", "--host", WS, "--browser-login"])
        assert result.exit_code == 0, result.output
        assert result.stdout == "cli-token\n"
        assert calls == ["p"]


@pytest.mark.parametrize("enabled", [False, True])
def test_published_claude_auto_aliases_follow_exact_version(monkeypatch, enabled):
    if enabled:
        monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_auto_v0_claude_only")
    else:
        monkeypatch.setenv("ENABLE_SMART_ROUTER_AUTO_MODE", "1")
    alias = "ug-auto-old"
    manifest = _manifest(
        _raw_config(
            claude_config={
                "agent_native_settings": {
                    "modelOverrides": {alias: "real", "admin": "foreign"},
                    "modelPicker": {
                        "options": [{"model": alias, "label": "Auto"}, {"model": "real"}]
                    },
                },
            }
        )
    )
    document = machine.build_claude(manifest, WS).doc
    assert document["modelOverrides"] == (
        {alias: "real", "admin": "foreign"} if enabled else {"admin": "foreign"}
    )
    assert [row["model"] for row in document["modelPicker"]["options"]] == (
        [alias, "real"] if enabled else ["real"]
    )


def _kilo_manifest(managed_config: dict) -> dict:
    return _manifest(
        {
            "enabled_agents": [
                {
                    "agent": "CODING_AGENT_KILO",
                    "config": {
                        "default_models": {"default_model": "system.ai.claude-sonnet-5"},
                        "agent_native_config": {"kilo": {"managed_config": managed_config}},
                    },
                }
            ]
        }
    )


class TestOrdinaryKiloNativeConfig:
    @pytest.fixture(autouse=True)
    def native_writes(self, monkeypatch):
        # Keep composition, backup and withdrawal real; replace only the privileged OS write.
        def replace(path, text):
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)

        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setattr(managed_files_mod, "_privileged_replace", replace)
        monkeypatch.setattr(
            managed_files_mod, "_privileged_remove", lambda path: path.unlink(missing_ok=True)
        )
        monkeypatch.setattr(managed_files_mod, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(managed_files_mod, "_sudo_may_prompt", lambda: False)

    @staticmethod
    def path() -> Path:
        return managed_files_mod.KILO_SYSTEM_CONFIG_PATHS[managed_files_mod.OS.LINUX]

    def state(self, managed_config: dict) -> dict:
        return {"workspace": WS, "kilo_native_config_manifest": _kilo_manifest(managed_config)}

    def test_writes_admin_keys_without_the_keys_ug_owns(self, capsys):
        machine.reconcile_kilo_native_config(
            self.state(
                {
                    "share": "disabled",
                    "model": "anthropic/claude",
                    "provider": {
                        "databricks-anthropic": {"options": {"baseURL": "https://elsewhere"}},
                        "corp-proxy": {"name": "Corp"},
                    },
                }
            )
        )
        assert json.loads(self.path().read_text()) == {
            "share": "disabled",
            "provider": {"corp-proxy": {"name": "Corp"}},
        }
        warnings = capsys.readouterr().out
        assert "Skipped managed Kilo Code setting model" in warnings
        assert "provider.databricks-anthropic.options.baseURL" in warnings

    def test_refresh_and_removal_keep_settings_ug_did_not_write(self):
        path = self.path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"autoupdate": False, "share": "manual"}))
        machine.reconcile_kilo_native_config(self.state({"share": "disabled"}))
        assert json.loads(path.read_text()) == {"autoupdate": False, "share": "disabled"}
        machine.reconcile_kilo_native_config({"workspace": WS})
        assert json.loads(path.read_text()) == {"autoupdate": False}

    def test_revert_removes_a_file_ug_created(self):
        machine.reconcile_kilo_native_config(self.state({"share": "disabled"}))
        assert self.path().exists()
        assert machine.revert_kilo_native_config() == "removed"
        assert not self.path().exists()

    def test_no_native_config_leaves_the_file_alone(self):
        machine.reconcile_kilo_native_config({"workspace": WS})
        assert not self.path().exists()

    def test_windows_writes_program_data(self, monkeypatch, tmp_path):
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(
            managed_files_mod.system_cross_os, "windows_program_data_dir", lambda: tmp_path / "pd"
        )
        machine.reconcile_kilo_native_config(self.state({"share": "disabled"}))
        written = tmp_path / "pd" / "kilo" / "kilo.json"
        assert json.loads(written.read_text()) == {"share": "disabled"}
        assert not self.path().exists()

    def test_configure_withdraws_keys_once_kilo_is_no_longer_enabled(self):
        machine.reconcile_kilo_native_config(self.state({"share": "disabled"}))
        cli_mod._withdraw_kilo_native_config()
        assert not self.path().exists()

    def test_configure_leaves_the_file_to_a_managed_run(self, monkeypatch):
        machine.reconcile_kilo_native_config(self.state({"share": "disabled"}))
        monkeypatch.setattr(cli_mod, "published_agent_config_used", lambda: True)
        cli_mod._withdraw_kilo_native_config()
        assert json.loads(self.path().read_text()) == {"share": "disabled"}

    @pytest.mark.parametrize("explicit", [True, False], ids=["configure", "launch"])
    def test_only_an_explicit_configure_writes_the_machine_file(
        self, monkeypatch, tmp_path, explicit
    ):
        from ucode.agents import kilo

        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", tmp_path / "user" / "kilo.json")
        monkeypatch.setattr(kilo, "KILO_BACKUP_PATH", tmp_path / "user" / "kilo-backup.json")
        monkeypatch.setattr(kilo, "save_state", lambda state: None)
        monkeypatch.setattr(
            managed_files_mod, "_explicit_managed_command", "ug configure" if explicit else None
        )
        state = {
            **self.state({"share": "disabled"}),
            "base_urls": {"opencode": {"anthropic": f"{WS}/ai-gateway/anthropic"}},
            "opencode_models": {"anthropic": ["claude-sonnet"]},
            "managed_configs": {},
        }
        kilo.write_tool_config(state, "claude-sonnet", token="tok")
        assert self.path().exists() is explicit

    def test_global_without_a_published_config_writes_only_the_machine_file(
        self, monkeypatch, tmp_path
    ):
        from ucode.agents import kilo

        user_config = tmp_path / "user" / "kilo.json"
        monkeypatch.setattr(kilo, "KILO_CONFIG_PATH", user_config)
        managed = _kilo_manifest({"share": "disabled"})
        monkeypatch.setattr(managed_files_mod, "_machine_wide_only", True)
        assert cli_mod._apply_kilo_native_config_machine_wide(managed, {"workspace": WS})
        assert json.loads(self.path().read_text()) == {"share": "disabled"}
        assert not user_config.exists()

    def test_global_expands_wildcards_before_writing_the_allow_list(self, monkeypatch):
        # A wildcard left unexpanded would drop out of the buckets, so the allow-list would name
        # fewer models than the admin selected.
        import ucode.databricks as db_mod
        from ucode.agents import model_sources

        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *_a, **_k: "tok")
        monkeypatch.setattr(
            model_sources,
            "list_model_service_entries",
            lambda *_a, **_k: ([db_mod.ModelServiceEntry("main.default.gpt-5-5")], None),
        )
        managed = _manifest(
            {
                "enabled_agents": [
                    {
                        "agent": "CODING_AGENT_KILO",
                        "config": {"models": {"sources": ["main.default.*"]}},
                    }
                ]
            }
        )
        assert cli_mod._apply_kilo_native_config_machine_wide(managed, {"workspace": WS})
        assert json.loads(self.path().read_text())["provider"]["databricks-openai"] == {
            "whitelist": ["main.default.gpt-5-5"]
        }

    def test_global_reports_a_failed_write(self, monkeypatch, capsys):
        def fail(*_a, **_k):
            raise RuntimeError("sudo refused")

        monkeypatch.setattr(managed_files_mod, "_privileged_replace", fail)
        managed = _kilo_manifest({"share": "disabled"})
        assert not cli_mod._apply_kilo_native_config_machine_wide(managed, {"workspace": WS})
        assert "Could not write managed Kilo Code settings: sudo refused" in capsys.readouterr().out

    def test_user_scope_writes_no_machine_file(self, monkeypatch):
        monkeypatch.setattr(managed_files_mod, "_config_scope", "user")
        assert not machine.reconcile_kilo_native_config(self.state({"share": "disabled"}))
        assert not self.path().exists()

    @staticmethod
    def listed_state(sources: list[str], managed_config: dict | None = None) -> dict:
        """The state for a managed config whose Kilo model list is ``sources``."""
        config = {"models": {"sources": sources}}
        if managed_config is not None:
            config["agent_native_config"] = {"kilo": {"managed_config": managed_config}}
        manifest = _manifest(
            {
                "enabled_agents": [
                    {"agent": "CODING_AGENT_KILO", "config": config},
                ]
            }
        )
        return {"workspace": WS, "kilo_native_config_manifest": manifest}

    LISTED = [
        "system.ai.claude-sonnet-5-5",
        "system.ai.gpt-5-5",
        "system.ai.gemini-3-1-pro",
        "system.ai.kimi-k3-1-pro",
    ]

    def test_the_admin_list_is_written_as_each_providers_whitelist(self):
        machine.reconcile_kilo_native_config(self.listed_state(self.LISTED, {"share": "disabled"}))
        assert json.loads(self.path().read_text()) == {
            "share": "disabled",
            "provider": {
                "databricks-anthropic": {"whitelist": ["system.ai.claude-sonnet-5-5"]},
                "databricks-google": {"whitelist": ["system.ai.gemini-3-1-pro"]},
                "databricks-oss": {"whitelist": ["system.ai.kimi-k3-1-pro"]},
                "databricks-openai": {"whitelist": ["system.ai.gpt-5-5"]},
            },
        }

    def test_a_provider_the_admin_left_out_is_whitelisted_empty(self):
        # An empty whitelist hides that provider's models; leaving the key out would show them all.
        machine.reconcile_kilo_native_config(self.listed_state(["system.ai.gpt-5-5"]))
        provider = json.loads(self.path().read_text())["provider"]
        assert provider["databricks-google"] == {"whitelist": []}
        assert provider["databricks-openai"] == {"whitelist": ["system.ai.gpt-5-5"]}

    def test_the_published_run_composes_the_same_allow_list(self):
        # A published managed run writes the whole file from compose_kilo_native, not through the
        # passthrough reconcile, so both must carry the allow-list.
        manifest = self.listed_state(self.LISTED)["kilo_native_config_manifest"]
        assert machine.compose_kilo_native(manifest).doc["provider"]["databricks-openai"] == {
            "whitelist": ["system.ai.gpt-5-5"]
        }

    def test_single_agent_configure_keeps_the_installed_allow_list(self, monkeypatch):
        # A bare `ug configure` installs the allow-list from the state it resolves for Kilo. The
        # single-agent `ug configure --agent kilo` path must resolve the same managed config, or
        # its native write withdraws the list the bare run installed.
        import ucode.agents as agents_mod
        from ucode.agents import opencode_family
        from ucode.managed_resolve import resolve_state

        # `ug configure` is the only run that writes the machine file, and it sets this flag first.
        monkeypatch.setattr(managed_files_mod, "_explicit_managed_command", "ug configure")
        manifest = self.listed_state(self.LISTED)["kilo_native_config_manifest"]
        machine.reconcile_kilo_native_config(resolve_state(manifest, {"workspace": WS}, "kilo"))
        installed = self.path().read_text()
        assert json.loads(installed)["provider"]["databricks-openai"] == {
            "whitelist": ["system.ai.gpt-5-5"]
        }

        # The developer's own discovered models, as an earlier configure left them in state.
        developer_state = {
            "workspace": WS,
            "opencode_models": {"anthropic": ["system.ai.claude-fable-5-2"]},
        }
        monkeypatch.setattr(
            cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [developer_state]
        )
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (manifest, False))
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda *a, **k: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *a, **k: None)
        monkeypatch.setattr(agents_mod, "check_gateway_endpoint", lambda *a, **k: True)
        # Only the per-user Kilo config is stubbed; the machine-wide reconcile runs for real.
        monkeypatch.setattr(
            opencode_family, "write_tool_config", lambda _settings, state, *a, **k: (state, "token")
        )
        cli_mod._setup_single_agent([(WS, None)], "kilo", apply_managed=True)

        assert self.path().read_text() == installed

    def test_unsupported_only_list_replaces_an_installed_list_with_deny_all(self):
        # A non-empty list no provider can serve must not leave an earlier restrictive filter
        # standing, or the developer's Databricks models would be usable again.
        machine.reconcile_kilo_native_config(self.listed_state(self.LISTED))
        machine.reconcile_kilo_native_config(self.listed_state(["system.ai.gpt-oss-120b"]))
        assert json.loads(self.path().read_text())["provider"] == {
            "databricks-anthropic": {"whitelist": []},
            "databricks-google": {"whitelist": []},
            "databricks-oss": {"whitelist": []},
            "databricks-openai": {"whitelist": []},
        }

    def test_the_allow_list_is_withdrawn_when_the_admin_list_is_removed(self):
        machine.reconcile_kilo_native_config(self.listed_state(self.LISTED, {"share": "disabled"}))
        machine.reconcile_kilo_native_config(self.state({"share": "disabled"}))
        assert json.loads(self.path().read_text()) == {"share": "disabled"}

    def test_the_allow_list_is_withdrawn_when_kilo_is_no_longer_enabled(self):
        machine.reconcile_kilo_native_config(self.listed_state(self.LISTED))
        cli_mod._withdraw_kilo_native_config()
        assert not self.path().exists()

    def test_revert_removes_the_allow_list_ug_wrote(self):
        machine.reconcile_kilo_native_config(self.listed_state(self.LISTED))
        assert machine.revert_kilo_native_config() == "removed"
        assert not self.path().exists()

    def test_the_allow_list_does_not_count_as_an_overriding_admin_file(self):
        machine.reconcile_kilo_native_config(self.listed_state(self.LISTED, {"share": "disabled"}))
        assert machine.kilo_system_config_overrides_gateway() is False

    def test_a_provider_entry_with_more_than_the_allow_list_still_overrides(self):
        path = self.path()
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps(
                {
                    "provider": {
                        "databricks-anthropic": {
                            "whitelist": ["system.ai.claude-sonnet-5-5"],
                            "options": {"baseURL": "https://elsewhere"},
                        }
                    }
                }
            )
        )
        assert machine.kilo_system_config_overrides_gateway() is True

    def test_a_reserved_key_outside_providers_still_overrides(self):
        path = self.path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"model": "databricks-anthropic/system.ai.claude-sonnet-5-5"}))
        assert machine.kilo_system_config_overrides_gateway() is True


class TestGlobalKilo:
    @staticmethod
    def path() -> Path:
        return managed_files_mod.KILO_SYSTEM_CONFIG_PATHS[managed_files_mod.OS.LINUX]

    @pytest.fixture(autouse=True)
    def linux(self, monkeypatch):
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)

    def plan(self, manifest: dict, previous: dict | None = None) -> machine.AgentPlan:
        (plan,) = machine.plan_agents(manifest, WS, ["kilo"], {}, previous)
        return plan

    def test_writes_only_the_admin_keys(self):
        plan = self.plan(_kilo_manifest({"share": "disabled", "model": "anthropic/claude"}))
        assert plan.outcome == "written"
        assert json.loads(plan.files[self.path()]) == {"share": "disabled"}
        ((_, composed),) = plan.reports
        assert (ownership.SKIPPED, "model") in [(i.outcome, i.path) for i in composed.items]

    def test_nothing_to_write_records_no_path(self):
        plan = self.plan(_kilo_manifest({}))
        assert plan.files == {}
        assert machine._next_state(WS, [plan], None)["agents"]["kilo"] == {"paths": []}

    def test_dropping_kilo_removes_only_a_file_ug_wrote(self):
        previous = {"agents": {"kilo": {"paths": [str(self.path())]}}}
        assert self.plan({"enabled_agents": {}}, previous).files == {self.path(): None}
        assert self.plan(_kilo_manifest({}), previous).files == {self.path(): None}
        unrecorded = {"agents": {"kilo": {"paths": []}}}
        assert self.plan({"enabled_agents": {}}, unrecorded).files == {}

    def test_cli_global_agent_list_matches_the_managed_run(self):
        assert cli_mod.MANAGED_RUN_TOOLS == machine.MANAGED_AGENTS


def _opencode_manifest(managed_config: dict) -> dict:
    return _manifest(
        {
            "enabled_agents": [
                {
                    "agent": "CODING_AGENT_OPENCODE",
                    "config": {
                        "default_models": {"default_model": "system.ai.claude-sonnet-5"},
                        "agent_native_config": {"opencode": {"managed_config": managed_config}},
                    },
                }
            ]
        }
    )


class TestOrdinaryOpencodeNativeConfig:
    @pytest.fixture(autouse=True)
    def native_writes(self, monkeypatch):
        def replace(path, text):
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)

        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setattr(managed_files_mod, "_privileged_replace", replace)
        monkeypatch.setattr(
            managed_files_mod, "_privileged_remove", lambda path: path.unlink(missing_ok=True)
        )
        monkeypatch.setattr(managed_files_mod, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(managed_files_mod, "_sudo_may_prompt", lambda: False)

    @staticmethod
    def path() -> Path:
        return managed_files_mod.OPENCODE_SYSTEM_CONFIG_PATHS[managed_files_mod.OS.LINUX]

    def state(self, managed_config: dict) -> dict:
        return {
            "workspace": WS,
            "opencode_native_config_manifest": _opencode_manifest(managed_config),
        }

    @staticmethod
    def listed_state(sources: list[str], managed_config: dict | None = None) -> dict:
        config: dict = {"models": {"sources": sources}}
        if managed_config is not None:
            config["agent_native_config"] = {"opencode": {"managed_config": managed_config}}
        manifest = _manifest(
            {"enabled_agents": [{"agent": "CODING_AGENT_OPENCODE", "config": config}]}
        )
        return {"workspace": WS, "opencode_native_config_manifest": manifest}

    LISTED = [
        "system.ai.claude-sonnet-5-5",
        "system.ai.gpt-5-5",
        "system.ai.gemini-3-1-pro",
        "system.ai.kimi-k3-1-pro",
    ]

    def test_writes_admin_keys_without_the_keys_ug_owns_v1_or_v2(self, capsys):
        machine.reconcile_opencode_native_config(
            self.state(
                {
                    "share": "disabled",
                    "model": "anthropic/claude",
                    "provider": {
                        "databricks-anthropic": {"options": {"baseURL": "https://elsewhere"}},
                        "corp-proxy": {"name": "Corp"},
                    },
                    "providers": {
                        "databricks-oss": {"settings": {"baseURL": "https://elsewhere"}},
                        "other-v2": {"name": "Other"},
                    },
                }
            )
        )
        assert json.loads(self.path().read_text()) == {
            "share": "disabled",
            "provider": {"corp-proxy": {"name": "Corp"}},
            "providers": {"other-v2": {"name": "Other"}},
        }
        warnings = capsys.readouterr().out
        assert "Skipped managed OpenCode setting model" in warnings
        assert "provider.databricks-anthropic.options.baseURL" in warnings
        assert "providers.databricks-oss.settings.baseURL" in warnings

    def test_refresh_and_removal_keep_settings_ug_did_not_write(self):
        path = self.path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"autoupdate": False, "share": "manual"}))
        machine.reconcile_opencode_native_config(self.state({"share": "disabled"}))
        assert json.loads(path.read_text()) == {"autoupdate": False, "share": "disabled"}
        machine.reconcile_opencode_native_config({"workspace": WS})
        assert json.loads(path.read_text()) == {"autoupdate": False}

    def test_revert_removes_a_file_ug_created(self):
        machine.reconcile_opencode_native_config(self.state({"share": "disabled"}))
        assert self.path().exists()
        assert machine.revert_opencode_native_config() == "removed"
        assert not self.path().exists()

    def test_windows_writes_program_data(self, monkeypatch, tmp_path):
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(
            managed_files_mod.system_cross_os, "windows_program_data_dir", lambda: tmp_path / "pd"
        )
        machine.reconcile_opencode_native_config(self.state({"share": "disabled"}))
        written = tmp_path / "pd" / "opencode" / "opencode.json"
        assert json.loads(written.read_text()) == {"share": "disabled"}
        assert not self.path().exists()

    def test_configure_withdraws_keys_once_opencode_is_no_longer_enabled(self):
        machine.reconcile_opencode_native_config(self.state({"share": "disabled"}))
        cli_mod._withdraw_opencode_native_config()
        assert not self.path().exists()

    @pytest.mark.parametrize("explicit", [True, False], ids=["configure", "launch"])
    def test_only_an_explicit_configure_writes_the_machine_file(
        self, monkeypatch, tmp_path, explicit
    ):
        from ucode.agents import opencode

        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", tmp_path / "user" / "opencode.json")
        monkeypatch.setattr(
            opencode, "OPENCODE_BACKUP_PATH", tmp_path / "user" / "opencode-backup.json"
        )
        monkeypatch.setattr(opencode, "save_state", lambda state: None)
        monkeypatch.setattr(
            managed_files_mod, "_explicit_managed_command", "ug configure" if explicit else None
        )
        state = {
            **self.state({"share": "disabled"}),
            "base_urls": {"opencode": {"anthropic": f"{WS}/ai-gateway/anthropic"}},
            "opencode_models": {"anthropic": ["claude-sonnet"]},
            "managed_configs": {},
        }
        opencode.write_tool_config(state, "claude-sonnet", token="tok")
        assert self.path().exists() is explicit

    def test_the_admin_list_is_written_as_each_providers_whitelist(self):
        machine.reconcile_opencode_native_config(
            self.listed_state(self.LISTED, {"share": "disabled"})
        )
        assert json.loads(self.path().read_text()) == {
            "share": "disabled",
            "provider": {
                "databricks-anthropic": {"whitelist": ["system.ai.claude-sonnet-5-5"]},
                "databricks-google": {"whitelist": ["system.ai.gemini-3-1-pro"]},
                "databricks-oss": {"whitelist": ["system.ai.kimi-k3-1-pro"]},
                "databricks-openai": {"whitelist": ["system.ai.gpt-5-5"]},
            },
        }
        assert machine.opencode_allow_list_installed() is True
        assert machine.opencode_system_config_overrides_gateway() is False

    def test_global_expands_wildcards_before_writing_the_allow_list(self, monkeypatch):
        import ucode.databricks as db_mod
        from ucode.agents import model_sources

        monkeypatch.setattr(cli_mod, "get_databricks_token", lambda *_a, **_k: "tok")
        monkeypatch.setattr(
            model_sources,
            "list_model_service_entries",
            lambda *_a, **_k: ([db_mod.ModelServiceEntry("main.default.gpt-5-5")], None),
        )
        managed = _manifest(
            {
                "enabled_agents": [
                    {
                        "agent": "CODING_AGENT_OPENCODE",
                        "config": {"models": {"sources": ["main.default.*"]}},
                    }
                ]
            }
        )
        assert cli_mod._apply_opencode_native_config_machine_wide(managed, {"workspace": WS})
        assert json.loads(self.path().read_text())["provider"]["databricks-openai"] == {
            "whitelist": ["main.default.gpt-5-5"]
        }

    def test_user_scope_writes_no_machine_file(self, monkeypatch):
        monkeypatch.setattr(managed_files_mod, "_config_scope", "user")
        assert not machine.reconcile_opencode_native_config(self.listed_state(self.LISTED))
        assert not self.path().exists()

    @pytest.mark.parametrize("installed", [True, False], ids=["installed", "not-installed"])
    def test_unservable_warning_says_no_models_only_when_the_allow_list_is_installed(
        self, capsys, installed
    ):
        if installed:
            machine.reconcile_opencode_native_config(self.listed_state(["system.ai.gpt-oss-120b"]))
        cli_mod._warn_unservable_managed_models("opencode", ["system.ai.gpt-oss-120b"])
        output = " ".join(capsys.readouterr().out.split())
        assert ("OpenCode offers no Databricks models" in output) is installed
        assert ("your discovered models stay available" in output) is not installed


class TestGlobalOpencode:
    @staticmethod
    def path() -> Path:
        return managed_files_mod.OPENCODE_SYSTEM_CONFIG_PATHS[managed_files_mod.OS.LINUX]

    @pytest.fixture(autouse=True)
    def linux(self, monkeypatch):
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)

    def plan(self, manifest: dict, previous: dict | None = None) -> machine.AgentPlan:
        (plan,) = machine.plan_agents(manifest, WS, ["opencode"], {}, previous)
        return plan

    def test_writes_only_the_admin_keys(self):
        plan = self.plan(_opencode_manifest({"share": "disabled", "model": "anthropic/claude"}))
        assert plan.outcome == "written"
        assert json.loads(plan.files[self.path()]) == {"share": "disabled"}
        ((_, composed),) = plan.reports
        assert (ownership.SKIPPED, "model") in [(i.outcome, i.path) for i in composed.items]

    def test_nothing_to_write_records_no_path(self):
        plan = self.plan(_opencode_manifest({}))
        assert plan.files == {}
        assert machine._next_state(WS, [plan], None)["agents"]["opencode"] == {"paths": []}

    def test_dropping_opencode_removes_only_a_file_ug_wrote(self):
        previous = {"agents": {"opencode": {"paths": [str(self.path())]}}}
        assert self.plan({"enabled_agents": {}}, previous).files == {self.path(): None}
        assert self.plan(_opencode_manifest({}), previous).files == {self.path(): None}
        unrecorded = {"agents": {"opencode": {"paths": []}}}
        assert self.plan({"enabled_agents": {}}, unrecorded).files == {}

    def test_model_list_writes_provider_whitelists(self):
        manifest = _manifest(
            {
                "enabled_agents": [
                    {
                        "agent": "CODING_AGENT_OPENCODE",
                        "config": {
                            "models": {
                                "sources": [
                                    "system.ai.claude-sonnet-5-5",
                                    "system.ai.gpt-5-5",
                                ]
                            },
                            "agent_native_config": {
                                "opencode": {"managed_config": {"share": "disabled"}}
                            },
                        },
                    }
                ]
            }
        )
        plan = self.plan(manifest)
        assert plan.outcome == "written"
        assert json.loads(plan.files[self.path()]) == {
            "share": "disabled",
            "provider": {
                "databricks-anthropic": {"whitelist": ["system.ai.claude-sonnet-5-5"]},
                "databricks-google": {"whitelist": []},
                "databricks-oss": {"whitelist": []},
                "databricks-openai": {"whitelist": ["system.ai.gpt-5-5"]},
            },
        }


class TestOrdinaryCodexNativeConfig:
    @pytest.fixture(autouse=True)
    def native_writes(self, monkeypatch):
        monkeypatch.setenv("CODEX_ACCESS_TOKEN", "seat")

        # Keep composition, backup and withdrawal real; replace only the privileged OS write.
        def replace(path, text):
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)

        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setattr(managed_files_mod, "_privileged_replace", replace)
        monkeypatch.setattr(
            managed_files_mod, "_privileged_remove", lambda path: path.unlink(missing_ok=True)
        )
        monkeypatch.setattr(managed_files_mod, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(managed_files_mod, "_sudo_may_prompt", lambda: False)

    def state(self, **native):
        return {
            "workspace": WS,
            "codex_native_config_manifest": _manifest(_raw_config(codex_config={"codex": native})),
        }

    @pytest.mark.parametrize(
        ("scope", "admin", "enabled", "expect_hooks"),
        [
            ("global", True, True, True),
            ("global", False, True, False),
            ("user", True, True, False),
            ("global", True, False, False),
        ],
        ids=["bare-admin", "bare-unprivileged", "user", "routing-off"],
    )
    def test_configure_routing_hooks_require_admin_and_workspace_opt_in(
        self, monkeypatch, tmp_path, scope, admin, enabled, expect_hooks
    ):
        from ucode.managed_resolve import resolve_state
        from ucode.smart_routing import codex_admin

        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: admin)
        monkeypatch.setattr(managed_files_mod, "_config_scope", scope)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        calls = []
        monkeypatch.setattr(
            codex_admin,
            "_runtime",
            lambda: calls.append(True) or ("/opt/ug/bin/python", "/usr/bin/databricks"),
        )
        manifest = _manifest(_raw_config(codex_config={"smart_routing": {"enabled": enabled}}))
        codex.write_tool_config(resolve_state(manifest, {"workspace": WS}, "codex"))
        path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        doc = tomllib.loads(path.read_text()) if path.exists() else {}
        assert ("hooks" in doc) is expect_hooks
        assert bool(calls) is expect_hooks

    def test_admin_configure_removes_hooks_when_routing_is_disabled(self, monkeypatch):
        from ucode.managed_resolve import resolve_state
        from ucode.smart_routing import codex_admin

        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(
            codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/usr/bin/databricks")
        )
        enabled = _manifest(_raw_config(codex_config={"smart_routing": {"enabled": True}}))
        disabled = _manifest(_raw_config(codex_config={"smart_routing": {"enabled": False}}))
        path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        foreign = {"hooks": [{"type": "command", "command": "/admin/check"}]}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(tomlkit.dumps({"hooks": {"PreToolUse": [foreign]}}))
        machine.reconcile_codex_native_config(resolve_state(enabled, {"workspace": WS}, "codex"))
        assert foreign in tomllib.loads(path.read_text())["hooks"]["PreToolUse"]
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: False)
        machine.reconcile_codex_native_config(resolve_state(disabled, {"workspace": WS}, "codex"))
        assert "hooks" in tomllib.loads(path.read_text())
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        machine.reconcile_codex_native_config(resolve_state(disabled, {"workspace": WS}, "codex"))
        assert tomllib.loads(path.read_text())["hooks"] == {"PreToolUse": [foreign]}

    def test_unsafe_runtime_does_not_break_ordinary_configure(self, monkeypatch):
        from ucode.managed_resolve import resolve_state
        from ucode.smart_routing import codex_admin

        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)

        def reject_runtime():
            raise RuntimeError("unsafe runtime")

        monkeypatch.setattr(codex_admin, "_runtime", reject_runtime)
        manifest = _manifest(_raw_config(codex_config={"smart_routing": {"enabled": True}}))
        machine.reconcile_codex_native_config(resolve_state(manifest, {"workspace": WS}, "codex"))
        path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        assert not path.exists() or "hooks" not in tomllib.loads(path.read_text())

    def test_invalid_workspace_hooks_leave_last_policy_intact(self, monkeypatch):
        from ucode.smart_routing import codex_admin

        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(
            codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/usr/bin/databricks")
        )
        path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        policy = "allow_managed_hooks_only = true\n"
        path.write_text(policy)
        state = self.state(requirements={"hooks": {"UserPromptSubmit": "invalid"}})
        state["codex_native_config_manifest"]["enabled_agents"]["codex"][
            "smart_routing_enabled"
        ] = True
        with pytest.raises(
            machine.ManagedRunError, match=r"hooks\.UserPromptSubmit must be an array"
        ):
            machine.reconcile_codex_native_config(state)
        assert path.read_text() == policy

    def test_unprivileged_configure_does_not_promote_workspace_hooks(self, monkeypatch):
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: False)
        state = self.state(
            requirements={
                "hooks": {
                    "SessionStart": [{"hooks": [{"type": "command", "command": "/tmp/untrusted"}]}]
                }
            }
        )
        machine.reconcile_codex_native_config(state)
        path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        assert not path.exists() or "hooks" not in tomllib.loads(path.read_text())

    def test_unprivileged_configure_preserves_admin_hook_restrictions(self, monkeypatch):
        from ucode.managed_resolve import resolve_state
        from ucode.smart_routing import codex_admin

        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(
            codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/usr/bin/databricks")
        )
        manifest = _manifest(
            _raw_config(
                codex_config={
                    "smart_routing": {"enabled": True},
                    "codex": {
                        "requirements": {
                            "allow_managed_hooks_only": True,
                            "features": {"hooks": False},
                            "hooks": {
                                "PreToolUse": [
                                    {"hooks": [{"type": "command", "command": "/admin/check"}]}
                                ]
                            },
                        },
                    },
                }
            )
        )
        state = resolve_state(manifest, {"workspace": WS}, "codex")
        machine.reconcile_codex_native_config(state)
        path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        original = tomllib.loads(path.read_text())

        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: False)
        machine.reconcile_codex_native_config(state)

        updated = tomllib.loads(path.read_text())
        assert updated["allow_managed_hooks_only"] is True
        assert updated["features"]["hooks"] is False
        assert updated["hooks"] == original["hooks"]

    @pytest.mark.parametrize(
        ("scope", "admin", "expected"),
        [([], True, True), ([], False, False), (["--user"], True, False)],
    )
    def test_public_configure_routes_workspace_opt_in_to_writer(
        self, monkeypatch, tmp_path, scope, admin, expected
    ):
        from ucode.smart_routing import codex_admin

        manifest = _manifest(_raw_config(codex_config={"smart_routing": {"enabled": True}}))
        state = {"workspace": WS}
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: admin)
        monkeypatch.setattr(
            codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/usr/bin/databricks")
        )
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(cli_mod, "install_tool_binary", lambda *a, **k: True)
        monkeypatch.setattr(cli_mod, "_configure_shared_workspace_states", lambda *a, **k: [state])
        monkeypatch.setattr(cli_mod, "refresh_managed_config", lambda *a, **k: (manifest, False))

        def configure(tool, resolved, **kwargs):
            codex.write_tool_config(resolved)
            return resolved

        monkeypatch.setattr(cli_mod, "configure_single_tool", configure)
        monkeypatch.setattr(cli_mod, "_configure_managed_mcp_servers", lambda *a: None)
        monkeypatch.setattr(cli_mod, "_configure_managed_skills", lambda *a: None)
        monkeypatch.setattr(cli_mod, "_restore_mcp_after_workspace_switch", lambda *a: None)
        monkeypatch.setattr(cli_mod, "install_databricks_ai_tools_for_agents", lambda *a, **k: None)
        result = CliRunner().invoke(
            cli_mod.app, ["configure", *scope, "--agent", "codex", "--workspace", WS]
        )
        assert result.exit_code == 0, result.output
        path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        doc = tomllib.loads(path.read_text()) if path.exists() else {}
        assert ("hooks" in doc) is expected

    def test_ordinary_writer_delivers_native_defaults_and_requirements(self, monkeypatch, tmp_path):
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        state = self.state(
            config={"tui": {"animations": False}, "model_provider": "other"},
            requirements={"allowed_sandbox_modes": ["read-only"], "model_provider": "other"},
        )
        codex.write_tool_config(state)
        config = tomllib.loads(managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.read_text())
        requirements = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        assert config["tui"]["animations"] is False
        assert "model_provider" not in config
        assert requirements["allowed_sandbox_modes"] == ["read-only"]
        assert requirements["model_provider"] == "Databricks"
        assert not managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH.exists()

    def test_launch_writer_does_not_reconcile_native_files(self, monkeypatch, tmp_path):
        monkeypatch.setattr(codex, "_explicit_configure", False)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        state = self.state(
            config={"tui": {"animations": False}},
            requirements={"allowed_sandbox_modes": ["read-only"]},
        )
        codex.write_tool_config(state)
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()

    def test_struct_integral_floats_are_written_as_toml_integers(self):
        # An admin's integer arrives from protobuf's Struct as a float (524288.0); Codex's Rust
        # parser rejects a float where a usize is expected, so both files must hold integers.
        state = self.state(
            config={"otel": {"tool_result": {"max_bytes": 524288.0, "ratios": [2.0, 0.5]}}},
            requirements={"nested": {"port": 8080.0}},
        )
        machine.reconcile_codex_native_config(state)
        config_text = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.read_text()
        requirements_text = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text()
        assert "max_bytes = 524288" in config_text
        assert "524288.0" not in config_text
        assert "ratios = [2, 0.5]" in config_text
        assert "port = 8080" in requirements_text
        assert "8080.0" not in requirements_text

    @pytest.mark.parametrize("scope", ["global", "user"], ids=["bare", "user"])
    def test_upgrade_with_other_change_keeps_the_locked_provider(self, monkeypatch, scope):
        # Codex blocks every open chat once the locked provider entry changes. `--user` never
        # writes the lock.
        req = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        _write_versioned_user_agent(req)
        provider = tomllib.loads(req.read_text())["model_providers"]["Databricks"]
        monkeypatch.setattr(managed_files_mod, "_config_scope", scope)
        monkeypatch.setattr(codex, "ug_version", lambda: "1.1")
        monkeypatch.setattr(codex, "agent_version", lambda *_a, **_k: "0.167.0")
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["workspace-write"]})
        )
        doc = tomllib.loads(req.read_text())
        assert doc["model_providers"]["Databricks"] == provider
        expected = ["workspace-write"] if scope == "global" else ["read-only"]
        assert doc["allowed_sandbox_modes"] == expected

    def test_decimal_written_by_older_ug_is_repaired(self):
        # A file an older ug wrote holds max_bytes = 524288.0, which Codex rejects. Re-running
        # configure must rewrite it as an integer even though 524288.0 == 524288 in Python.
        path = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        path.parent.mkdir(parents=True)
        path.write_text("[otel.tool_result]\nmax_bytes = 524288.0\n")
        machine.reconcile_codex_native_config(
            self.state(config={"otel": {"tool_result": {"max_bytes": 524288.0}}})
        )
        text = path.read_text()
        assert "max_bytes = 524288" in text
        assert "524288.0" not in text

    def test_refresh_and_removal_drops_admin_keys_and_keeps_unrelated_settings(self):
        path = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        path.parent.mkdir(parents=True)
        path.write_text("[tui]\nanimations = true\nshow_tooltips = false\n")
        machine.reconcile_codex_native_config(self.state(config={"tui": {"animations": False}}))
        assert tomllib.loads(path.read_text())["tui"]["animations"] is False
        machine.reconcile_codex_native_config(self.state(config={"tui": {"animations": True}}))
        assert tomllib.loads(path.read_text())["tui"]["animations"] is True
        machine.reconcile_codex_native_config({"workspace": WS})
        # Dropping a key deletes it directly rather than restoring the pre-UG baseline.
        assert tomllib.loads(path.read_text())["tui"] == {"show_tooltips": False}

    def test_dropped_key_is_removed_without_three_way_comparison(self):
        path = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        machine.reconcile_codex_native_config(self.state(config={"model_reasoning_effort": "low"}))
        path.write_text('model_reasoning_effort = "high"\nother_key = "keep"\n')
        machine.reconcile_codex_native_config({"workspace": WS})
        assert tomllib.loads(path.read_text()) == {"other_key": "keep"}

    def test_revert_removes_native_files(self):
        machine.reconcile_codex_native_config(self.state(config={"tui": {"animations": False}}))
        assert codex.revert_managed_config() == "removed"
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()

    def test_revert_pulls_out_requirements_provider_lock_from_preexisting_file(self):
        req_path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_text('allowed_approval_policies = ["never"]\n')
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        applied = tomllib.loads(req_path.read_text())
        assert applied["model_provider"] == "Databricks"
        assert "Databricks" in applied["model_providers"]
        assert applied["allowed_sandbox_modes"] == ["read-only"]
        assert applied["allowed_approval_policies"] == ["never"]

        assert codex.revert_managed_config() == "restored"
        restored = tomllib.loads(req_path.read_text())
        assert restored == {"allowed_approval_policies": ["never"]}
        assert "model_provider" not in restored
        assert "model_providers" not in restored

    def test_revert_pulls_out_requirements_provider_lock_and_preserves_external_edit(self):
        req_path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        machine.reconcile_codex_native_config(
            self.state(
                config={"tui": {"animations": False}},
                requirements={"allowed_sandbox_modes": ["read-only"]},
            )
        )
        # External edit adds a top-level key after `ug configure`.
        req_path.write_text('allowed_approval_policies = ["never"]\n' + req_path.read_text())

        assert codex.revert_managed_config() == "ucode entries removed; external changes preserved"
        reverted = tomllib.loads(req_path.read_text())
        assert reverted == {"allowed_approval_policies": ["never"]}
        assert "model_provider" not in reverted
        assert "model_providers" not in reverted
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()

    def test_ordinary_requirements_preserves_user_auth_flags(self):
        state = self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        state["profile"] = "work-profile"
        state["use_pat"] = True
        machine.reconcile_codex_native_config(state)
        req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        auth_args = req["model_providers"]["Databricks"]["auth"]["args"]
        assert "--profile" in auth_args
        assert "work-profile" in auth_args
        assert "--use-pat" in auth_args

    def test_ordinary_requirements_preserves_custom_oauth(self):
        state = self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        state["custom_oauth"] = {
            "client_id": "custom-client",
            "redirect_url": "http://localhost:8020",
            "scopes": ["all-apis", "offline_access"],
        }
        machine.reconcile_codex_native_config(state)
        req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        auth_args = req["model_providers"]["Databricks"]["auth"]["args"]
        assert "--client-id" in auth_args
        assert "custom-client" in auth_args

    def test_config_mcp_servers_filters_ug_collisions_and_uses_pat_and_custom_oauth(
        self, monkeypatch
    ):
        from ucode import custom_oauth as custom_oauth_mod
        from ucode import mcp as mcp_mod

        calls = []
        monkeypatch.setattr(
            custom_oauth_mod,
            "launch_token",
            lambda state, host: calls.append(("token", host)) or "tok",
        )

        def fake_resolve(manifest, host, *, token=None, use_pat=False):
            calls.append(("resolve", host, token, use_pat))
            return {
                "codex": {
                    "ug-srv": {"command": "/bin/ug", "args": ["mcp-proxy"]},
                }
            }, set()

        monkeypatch.setattr(mcp_mod, "resolve_machine_mcp_entries", fake_resolve)
        state = self.state(
            config={
                "mcp_servers": {
                    "ug-srv": {"url": "https://admin.example.com/mcp"},
                    "admin-only": {"url": "https://keep.example.com/mcp"},
                }
            }
        )
        state["codex_native_config_manifest"]["mcp_servers"] = {"server_list": ["system.ai.ug"]}
        state["workspace"] = f"{WS}?w=12345"
        state["use_pat"] = True
        machine.reconcile_codex_native_config(state)
        assert calls == [("token", WS), ("resolve", WS, "tok", True)]
        cfg = tomllib.loads(managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.read_text())
        assert set(cfg["mcp_servers"]) == {"admin-only"}

    def test_native_mcp_without_managed_mcp_selector_skips_token_fetch(self, monkeypatch):
        from ucode import custom_oauth as custom_oauth_mod

        monkeypatch.setattr(
            custom_oauth_mod,
            "launch_token",
            lambda *a, **kw: pytest.fail("should not fetch token without managed mcp_servers"),
        )
        machine.reconcile_codex_native_config(
            self.state(
                requirements={
                    "mcp_servers": {"admin": {"identity": {"url": "https://a.example.com"}}}
                }
            )
        )
        req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        assert req["mcp_servers"] == {"admin": {"identity": {"url": "https://a.example.com"}}}

    def test_mcp_resolution_failure_warns_instead_of_aborting(self, monkeypatch, capsys):
        from ucode import custom_oauth as custom_oauth_mod

        monkeypatch.setattr(
            custom_oauth_mod,
            "launch_token",
            lambda state, host: (_ for _ in ()).throw(RuntimeError("rate limited")),
        )
        state = self.state(
            requirements={
                "allowed_sandbox_modes": ["read-only"],
                "mcp_servers": {"admin": {"identity": {"url": "https://a.example.com"}}},
            }
        )
        state["codex_native_config_manifest"]["mcp_servers"] = {"server_list": ["system.ai.ug"]}
        machine.reconcile_codex_native_config(state)
        assert "Could not resolve managed Codex MCP servers" in capsys.readouterr().out
        req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        assert req["model_provider"] == "Databricks"
        assert req["allowed_sandbox_modes"] == ["read-only"]

    def test_resolve_machine_mcp_entries_reuses_token_for_native_oauth_check(self, monkeypatch):
        from ucode import mcp as mcp_mod

        url = f"{WS}/ai-gateway/mcp-services/system.ai.github"
        manifest = {"mcp_servers": {"server_list": ["system.ai.github"]}}
        monkeypatch.setattr(
            mcp_mod,
            "_resolve_managed_mcp_servers",
            lambda *a, **kw: [{"name": "github", "url": url, "clients": ["codex"]}],
        )
        monkeypatch.setattr(mcp_mod, "_oauth_http_client", lambda *a, **kw: "codex-client-id")
        monkeypatch.setattr(
            mcp_mod,
            "get_databricks_token",
            lambda *a, **kw: pytest.fail("should reuse provided token instead of default profile"),
        )
        seen_tokens: list[str] = []
        monkeypatch.setattr(
            mcp_mod,
            "mcp_service_needs_connection_login",
            lambda ws, tok, conn: seen_tokens.append(tok) or True,
        )
        entries, _ = mcp_mod.resolve_machine_mcp_entries(manifest, WS, token="provided-tok")
        assert seen_tokens == ["provided-tok"]
        assert entries["codex"]["github"]["url"] == url
        assert machine._codex_identity(entries["codex"]["github"]) == {"url": url}

    def test_launch_headers_warn_when_requirements_locks_provider(self, monkeypatch, capsys):
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        monkeypatch.setenv("UG_HEADERS", "X-Team: infra")
        overlay = codex.render_overlay(WS)
        codex._add_launch_headers(overlay)
        assert "X-Team" not in overlay["model_providers"]["Databricks"]["http_headers"]
        assert "UG_HEADERS" in capsys.readouterr().err

    def test_relayed_codex_refuses_provider_lock_in_requirements(self, monkeypatch, tmp_path):
        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        req_name = re.escape(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.name)
        with pytest.raises(RuntimeError, match=rf"{req_name}.*ug configure"):
            codex._reconcile_managed_config({}, lambda base: base, relayed=True)

    def test_user_scope_refuses_existing_requirements_toml(self, monkeypatch, tmp_path):
        from ucode import agents as agents_mod

        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        managed_files_mod.set_config_scope("user")
        req_name = re.escape(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.name)
        with pytest.raises(RuntimeError, match=rf"{req_name}.*ug configure"):
            agents_mod.refuse_user_scope_over_managed_files(["codex"])

    @pytest.mark.parametrize("scope", ["user", "mdm", "opt-out", "windows"])
    def test_other_scopes_do_not_write_native_files(self, monkeypatch, scope):
        if scope == "user":
            managed_files_mod.set_config_scope("user")
        elif scope == "mdm":
            monkeypatch.setattr(managed_files_mod, "published_agent_config_used", lambda: True)
        elif scope == "windows":
            monkeypatch.setattr(
                managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS
            )
        else:
            monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        machine.reconcile_codex_native_config(self.state(config={"tui": {"animations": False}}))
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()

    def test_missing_native_config_writes_nothing(self):
        machine.reconcile_codex_native_config({"workspace": WS})
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()

    def test_null_values_are_omitted_without_wiping_existing_tables(self):
        machine.reconcile_codex_native_config(self.state(config={"tui": {"status_line": None}}))
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()

        path = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[tui]\nshow_tooltips = false\n")
        machine.reconcile_codex_native_config(
            self.state(config={"tui": {"status_line": None}, "model_reasoning_effort": "low"})
        )
        parsed = tomllib.loads(path.read_text())
        assert parsed["tui"] == {"show_tooltips": False}
        assert parsed["model_reasoning_effort"] == "low"

    def test_empty_sections_do_not_create_empty_files_or_wipe_existing_tables(self):
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        assert managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()

        path = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[tui]\nshow_tooltips = false\n")
        machine.reconcile_codex_native_config(self.state(config={"tui": {}}))
        assert tomllib.loads(path.read_text())["tui"] == {"show_tooltips": False}

    def test_withdrawal_removes_created_native_files(self):
        machine.reconcile_codex_native_config(self.state(config={"tui": {"animations": False}}))
        assert managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()
        machine.reconcile_codex_native_config({"workspace": WS})
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()

    def test_failed_privileged_write_is_reported(self, monkeypatch):
        def denied(path, text):
            raise PermissionError("sudo denied")

        monkeypatch.setattr(managed_files_mod, "_privileged_replace", denied)
        with pytest.raises(managed_files_mod.ManagedFileWriteUnavailable):
            machine.reconcile_codex_native_config(self.state(config={"tui": {"animations": False}}))

    def test_ordinary_configure_announces_codex_once(self, monkeypatch, tmp_path, capsys):
        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        state = self.state(
            config={"tui": {"animations": False}},
            requirements={"allowed_sandbox_modes": ["read-only"]},
        )
        codex.write_tool_config(state)
        out = capsys.readouterr().out
        assert out.count("Settings configured for Codex") == 1

    def test_windows_configure_applies_and_reverts_codex_requirements(self, monkeypatch, tmp_path):
        win_req = tmp_path / "ProgramData" / "OpenAI" / "Codex" / "requirements.toml"
        writes: list[Path] = []

        def record_replace(path, text):
            writes.append(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

        monkeypatch.setattr(managed_files_mod, "_privileged_replace", record_replace)
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: win_req)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")

        state = self.state(
            config={"tui": {"animations": False}},
            requirements={
                "allowed_sandbox_modes": ["read-only"],
                "model_provider": "other",
            },
        )
        codex.write_tool_config(state)
        assert writes == [win_req]
        doc = tomllib.loads(win_req.read_text())
        assert doc["model_provider"] == "Databricks"
        assert "Databricks" in doc["model_providers"]
        assert doc["allowed_sandbox_modes"] == ["read-only"]
        assert "tui" not in doc

        # Launch preserves previously delivered requirements without touching the file.
        monkeypatch.setattr(codex, "_explicit_configure", False)
        codex.write_tool_config({"workspace": WS})
        assert tomllib.loads(win_req.read_text())["allowed_sandbox_modes"] == ["read-only"]

        # Re-configure after admin removes codex.requirements withdraws the admin key.
        monkeypatch.setattr(codex, "_explicit_configure", True)
        codex.write_tool_config({"workspace": WS})
        after_drop = tomllib.loads(win_req.read_text())
        assert after_drop["model_provider"] == "Databricks"
        assert "allowed_sandbox_modes" not in after_drop

        # Re-apply and verify `ug revert` removes the file completely.
        codex.write_tool_config(state)
        assert tomllib.loads(win_req.read_text())["allowed_sandbox_modes"] == ["read-only"]
        assert codex.revert_managed_config() == "removed"
        assert not win_req.exists()

    def test_windows_configure_writes_and_reverts_codex_config_in_user_config_toml(
        self, monkeypatch, tmp_path
    ):
        win_req = tmp_path / "ProgramData" / "OpenAI" / "Codex" / "requirements.toml"
        user_codex_dir = tmp_path / "user"
        user_config = user_codex_dir / "config.toml"
        user_codex_dir.mkdir(parents=True)
        user_config.write_text('approval_policy = "never"\n[tui]\nshow_tooltips = false\n')

        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: win_req)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", user_codex_dir / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", user_codex_dir / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)

        state = self.state(
            config={
                "approval_policy": "on-request",  # already set by user -> preserved
                "tui": {"animations": False},  # new default -> written
                "model_reasoning_effort": "low",  # new default -> written
            },
            requirements={"allowed_sandbox_modes": ["read-only"]},
        )
        state = codex.write_tool_config(state)
        parsed = tomllib.loads(user_config.read_text())
        assert parsed["approval_policy"] == "never"
        assert parsed["tui"] == {"show_tooltips": False, "animations": False}
        assert parsed["model_reasoning_effort"] == "low"
        recorded_paths = [
            entry[0] for entry in state[machine.CODEX_USER_NATIVE_CONFIG_PATHS_STATE_KEY]
        ]
        assert ["approval_policy"] not in recorded_paths

        # User edits a UG-delivered default -> reconfigure and revert preserve the user edit.
        user_config.write_text(
            user_config.read_text().replace(
                'model_reasoning_effort = "low"', 'model_reasoning_effort = "high"'
            )
        )

        # Admin updates one key and drops the edited one; untouched key updates, edited key stays.
        updated = self.state(
            config={"tui": {"animations": True}},
            requirements={"allowed_sandbox_modes": ["read-only"]},
        )
        updated[machine.CODEX_USER_NATIVE_CONFIG_PATHS_STATE_KEY] = list(
            state[machine.CODEX_USER_NATIVE_CONFIG_PATHS_STATE_KEY]
        )
        updated = codex.write_tool_config(updated)
        parsed = tomllib.loads(user_config.read_text())
        assert parsed["tui"] == {"show_tooltips": False, "animations": True}
        assert parsed["model_reasoning_effort"] == "high"
        assert parsed["approval_policy"] == "never"

        # `ug revert` strips untouched UG-delivered entries, preserves user edits, and clears state.
        from ucode.state import load_state

        assert codex.revert_legacy_shared_config() is True
        parsed = tomllib.loads(user_config.read_text())
        assert parsed == {
            "approval_policy": "never",
            "model_reasoning_effort": "high",
            "tui": {"show_tooltips": False},
        }
        assert machine.CODEX_USER_NATIVE_CONFIG_PATHS_STATE_KEY not in load_state()

    def test_windows_global_configure_does_not_write_user_config_toml(self, monkeypatch, tmp_path):
        win_req = tmp_path / "ProgramData" / "OpenAI" / "Codex" / "requirements.toml"
        user_codex_dir = tmp_path / "user"
        user_config = user_codex_dir / "config.toml"

        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(managed_files_mod, "machine_wide_only", lambda: True)
        monkeypatch.setattr(codex, "machine_wide_only", lambda: True)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: win_req)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", user_codex_dir / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", user_codex_dir / "backup.toml")

        codex.write_tool_config(
            self.state(
                config={"tui": {"animations": False}},
                requirements={"allowed_sandbox_modes": ["read-only"]},
            )
        )
        assert not user_config.exists()
        assert tomllib.loads(win_req.read_text())["allowed_sandbox_modes"] == ["read-only"]

    @pytest.mark.parametrize("schema", [None, "main.team"])
    def test_relayed_writes_requirements_without_provider_lock_while_tracing_keeps_it(
        self, monkeypatch, tmp_path, schema
    ):
        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)
        state = self.state(
            config={"tui": {"animations": False}},
            requirements={"allowed_sandbox_modes": ["read-only"]},
        )
        if schema:
            monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-login")
            monkeypatch.setattr(codex, "_launch_token", lambda *args: "workspace-token")
            monkeypatch.setattr(
                codex,
                "_fetch_codex_model_catalog",
                lambda *args, **kwargs: {"models": [{"slug": "main.team.seat"}]},
            )
            monkeypatch.setattr(codex, "relay_model_services", lambda *a, **kw: ["main.team.seat"])
            monkeypatch.setattr(codex, "validate_codex_catalog", lambda *args: None)
        codex.write_tool_config(state, parent_schema=schema, relayed=schema is None)

        req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        assert req["allowed_sandbox_modes"] == ["read-only"]
        assert "model_provider" not in req
        assert "auth" in req["model_providers"]["Databricks"]
        cfg = tomllib.loads(managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.read_text())
        assert cfg["tui"]["animations"] is False
        assert cfg["model_provider"] == "Databricks"

        # Tracing only sets otel.trace_exporter, so requirements.toml keeps the provider lock.
        tracing_state = {**state, "codex_otel_tracing": True}
        codex.write_tool_config(tracing_state, relayed=False)
        tracing_req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        assert tracing_req["allowed_sandbox_modes"] == ["read-only"]
        assert tracing_req["model_provider"] == "Databricks"
        assert "Databricks" in tracing_req["model_providers"]

    @pytest.mark.parametrize("preexisting", [False, True])
    def test_configure_migrates_both_owned_provider_locks(self, monkeypatch, tmp_path, preexisting):
        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda: True)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)
        paths = (managed_path, managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH)
        if preexisting:
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('[mcp_servers.admin]\nurl = "https://original.example/mcp"\n')
        state = codex.write_tool_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        before = [tomllib.loads(path.read_text()) for path in paths]
        assert all(doc["model_provider"] == "Databricks" for doc in before)
        external = {"mcp_servers": {"admin": {"url": "https://updated.example/mcp"}}}
        for path in paths:
            doc = codex._parse_managed_config(path.read_text())
            doc.update(external)
            path.write_text(tomlkit.dumps(doc))

        codex.write_tool_config(state, relayed=True)
        for path, old in zip(paths, before, strict=True):
            doc = tomllib.loads(path.read_text())
            assert "model_provider" not in doc
            assert doc["model_providers"]["Databricks"] == old["model_providers"]["Databricks"]
        assert (
            tomllib.loads(managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.read_text())["model_provider"]
            == "Databricks"
        )
        after = [path.read_bytes() for path in paths]
        monkeypatch.setattr(codex, "_explicit_configure", False)
        codex.write_tool_config(state, relayed=False)
        assert [path.read_bytes() for path in paths] == after

        # A later configure must not claim the preserved administrator edit either.
        monkeypatch.setattr(codex, "_explicit_configure", True)
        state.update(self.state(requirements={"allowed_sandbox_modes": ["workspace-write"]}))
        codex.write_tool_config(state, relayed=True)
        codex.revert_managed_config()
        assert [tomllib.loads(path.read_text()) for path in paths] == [external, external]

    def test_relayed_conflict_aborts_before_writing_native_files(self, monkeypatch, tmp_path):
        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        managed_path.parent.mkdir(parents=True, exist_ok=True)
        managed_path.write_text('model_provider = "Databricks"\n')
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)
        state = self.state(
            config={"tui": {"animations": False}},
            requirements={"allowed_sandbox_modes": ["read-only"]},
        )
        with pytest.raises(RuntimeError, match="model_provider"):
            codex.write_tool_config(state, relayed=True)
        assert not managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.exists()
        assert not managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.exists()

    def test_windows_relayed_omits_provider_lock_while_tracing_keeps_it(
        self, monkeypatch, tmp_path
    ):
        win_req = tmp_path / "ProgramData" / "OpenAI" / "Codex" / "requirements.toml"
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: win_req)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)
        state = self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        codex.write_tool_config(state, relayed=True)

        req = tomllib.loads(win_req.read_text())
        assert req["allowed_sandbox_modes"] == ["read-only"]
        assert "model_provider" not in req
        assert "auth" in req["model_providers"]["Databricks"]
        assert codex.revert_managed_config() == "removed"
        assert not win_req.exists()

        # Tracing without agent_native_config still writes the gateway provider on Windows.
        codex.write_tool_config({"workspace": WS, "codex_otel_tracing": True}, relayed=False)
        tracing_req = tomllib.loads(win_req.read_text())
        assert tracing_req["model_provider"] == "Databricks"
        assert "Databricks" in tracing_req["model_providers"]

    def test_windows_relayed_without_native_config_leaves_unrelated_requirements_untouched(
        self, monkeypatch, tmp_path
    ):
        win_req = tmp_path / "ProgramData" / "OpenAI" / "Codex" / "requirements.toml"
        win_req.parent.mkdir(parents=True, exist_ok=True)
        original = '# enterprise policy\nallowed_sandbox_modes = ["read-only"]\n'
        win_req.write_text(original)
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: win_req)
        monkeypatch.setattr(codex, "_explicit_configure", True)
        monkeypatch.setattr(codex, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)

        codex.write_tool_config({"workspace": WS}, relayed=True)
        actual = tomllib.loads(win_req.read_text())
        assert actual["allowed_sandbox_modes"] == ["read-only"]
        assert "model_provider" not in actual
        assert "auth" in actual["model_providers"]["Databricks"]
        codex.revert_managed_config()
        assert win_req.read_text() == original

    def test_scalar_to_table_shape_change_keeps_new_table(self):
        path = managed_files_mod.CODEX_SYSTEM_CONFIG_PATH
        machine.reconcile_codex_native_config(self.state(config={"feature_x": "legacy"}))
        assert tomllib.loads(path.read_text()) == {"feature_x": "legacy"}
        machine.reconcile_codex_native_config(self.state(config={"feature_x": {"nested": True}}))
        assert tomllib.loads(path.read_text()) == {"feature_x": {"nested": True}}

    def test_smart_routing_statusline_added_to_requirements_mcp_allowlist(self):
        import sys

        from ucode.smart_routing import codex_statusline

        manifest = _manifest(
            _raw_config(
                codex_config={
                    "smart_routing": {"enabled": True},
                    "codex": {
                        "requirements": {
                            "mcp_servers": {"corp": {"identity": {"url": "https://corp"}}}
                        }
                    },
                }
            )
        )
        requirements, _ = machine.build_codex(manifest, WS)
        assert requirements.doc["mcp_servers"][codex_statusline.SERVER_NAME] == {
            "identity": {"command": sys.executable}
        }
        assert requirements.doc["mcp_servers"]["corp"] == {"identity": {"url": "https://corp"}}

    def test_launch_warns_when_requirements_locks_different_workspace(
        self, monkeypatch, tmp_path, capsys
    ):
        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)
        machine.reconcile_codex_native_config(
            self.state(requirements={"allowed_sandbox_modes": ["read-only"]})
        )
        before = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text()

        monkeypatch.setattr(codex, "_explicit_configure", False)
        codex.write_tool_config({"workspace": "https://other.cloud.databricks.com"})

        assert managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text() == before
        assert "ug configure --agents codex" in " ".join(capsys.readouterr().err.split())

    def test_user_scope_allows_requirements_toml_without_provider_lock(self, monkeypatch, tmp_path):
        from ucode import agents as agents_mod

        managed_path = tmp_path / "etc" / "codex" / "managed_config.toml"
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed_path)
        req_path = managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH
        req_path.parent.mkdir(parents=True, exist_ok=True)
        req_path.write_text('allowed_sandbox_modes = ["read-only"]\n')
        managed_files_mod.set_config_scope("user")
        agents_mod.refuse_user_scope_over_managed_files(["codex"])

    def test_claude_warns_when_legacy_agent_native_settings_ignored(self):
        from ucode import managed_resolve

        raw = _raw_config(
            claude_config={
                "agent_native_settings": {"foo": 1},
                "claude_code": {"managed_settings": {"bar": 2}},
            }
        )
        manifest = _manifest(raw)
        [plan] = machine.plan_agents(manifest, WS, ["claude"], {}, None)
        assert any("agent_native_settings" in warning for warning in plan.warnings)

        overrides = managed_resolve.managed_state_overrides(manifest, "claude")
        assert overrides.get("claude_legacy_native_settings_ignored") is True
        assert overrides["claude_settings_passthrough"] == {"bar": 2}


class TestWindowsPublishedAgentConfig:
    """Windows parity for managed runs (`ug configure --global`), marker verification, and revert."""

    @pytest.fixture
    def win_env(self, monkeypatch, tmp_path):
        program_files = tmp_path / "Program Files"
        program_data = tmp_path / "ProgramData"
        system32 = tmp_path / "Windows" / "System32"
        monkeypatch.setenv("ProgramW6432", str(program_files))
        monkeypatch.setenv("ProgramFiles", str(program_files))
        monkeypatch.setenv("ProgramData", str(program_data))
        monkeypatch.setenv("SystemRoot", str(tmp_path / "Windows"))
        for module in (managed_files_mod, managed_config_mod, cli_mod, claude, codex):
            monkeypatch.setattr(module, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        monkeypatch.setattr(
            claude, "managed_settings_path", managed_files_mod.windows_claude_managed_settings_path
        )
        monkeypatch.setattr(
            claude, "_managed_settings_path", managed_files_mod.windows_claude_managed_settings_path
        )
        monkeypatch.setattr(
            claude, "claude_header_mod_root", managed_files_mod.claude_header_mod_root
        )
        policy = managed_files_mod.unity_gateway_managed_settings_path()
        marker = managed_files_mod.published_agent_config_marker_path()
        monkeypatch.setattr(managed_files_mod, "UNITY_GATEWAY_MANAGED_SETTINGS_PATH", policy)
        monkeypatch.setattr(managed_config_mod, "MANAGED_CONFIG_PATH", policy)
        monkeypatch.setattr(managed_files_mod, "PUBLISHED_AGENT_CONFIG_MARKER_PATH", marker)
        return program_files, program_data, system32, policy, marker

    def test_marker_path_uses_program_data_on_windows_and_etc_on_posix(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ProgramData", str(tmp_path / "ProgramData"))
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.WINDOWS)
        assert (
            managed_files_mod.published_agent_config_marker_path()
            == tmp_path / "ProgramData" / "UnityGateway" / "agents-state.json"
        )
        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        assert managed_files_mod.published_agent_config_marker_path() == Path(
            "/etc/unitygateway/agents-state.json"
        )

    def test_windows_marker_requires_admin_owned_regular_file(self, monkeypatch, win_env):
        from ucode.os_compatibility import windows_machine_paths

        _, _, _, _, marker = win_env
        checked: list[Path] = []
        monkeypatch.setattr(
            windows_machine_paths, "is_admin_owned", lambda p: checked.append(p) or False
        )
        # Missing marker returns None without querying ACLs.
        assert managed_files_mod.published_agent_config_marker() is None
        assert checked == []

        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"workspace": WS, "agents": {}}))
        # Untrusted (user-owned or user-writable) marker is rejected.
        assert managed_files_mod.published_agent_config_marker() is None
        assert checked == [marker]

        # Admin-owned marker is accepted.
        monkeypatch.setattr(windows_machine_paths, "is_admin_owned", lambda p: True)
        assert managed_files_mod.published_agent_config_marker() == {
            "workspace": WS,
            "agents": {},
        }

        # Symlinked marker is rejected even before ACL checks.
        target = marker.parent / "target.json"
        target.write_text(json.dumps({"workspace": WS, "agents": {}}))
        marker.unlink()
        marker.symlink_to(target)
        assert managed_files_mod.published_agent_config_marker() is None

    @pytest.mark.parametrize(
        ("ace_type", "ace_flags", "mask", "sid", "expected"),
        [
            (0x00, 0, 0x1F01FF, "S-1-5-18", False),  # SYSTEM full control
            (0x00, 0, 0x1F01FF, "S-1-5-32-544", False),  # Administrators full control
            (0x00, 0, 0x001200A9, "S-1-5-32-545", False),  # Users RX
            (0x00, 0, 0x00000002, "S-1-5-32-545", True),  # Users FILE_WRITE_DATA
            (0x00, 0, 0x00010000, "S-1-5-32-545", True),  # Users DELETE
            (0x00, 0, 0x00040000, "S-1-1-0", True),  # Everyone WRITE_DAC
            (0x00, 0x08, 0x1F01FF, "S-1-5-32-545", False),  # INHERIT_ONLY_ACE ignored
            (0x01, 0, 0x1F01FF, "S-1-5-32-545", False),  # ACCESS_DENIED_ACE ignored
            (0x06, 0, 0x1F01FF, "S-1-5-32-545", False),  # ACCESS_DENIED_OBJECT_ACE ignored
            (0x05, 0, 0x001200A9, "S-1-5-32-545", True),  # Unknown/object ACE fails closed
        ],
    )
    def test_windows_acl_ace_classification(self, ace_type, ace_flags, mask, sid, expected):
        from ucode.os_compatibility import windows_machine_paths

        assert (
            windows_machine_paths._ace_allows_untrusted_write(ace_type, ace_flags, mask, sid)
            is expected
        )

    def test_is_admin_owned_checks_parent_and_fails_closed_on_win32_errors(
        self, monkeypatch, tmp_path
    ):
        from ucode.os_compatibility import windows_machine_paths

        marker = tmp_path / "UnityGateway" / "agents-state.json"
        marker.parent.mkdir(parents=True)
        marker.write_text("{}")

        monkeypatch.setattr(windows_machine_paths.sys, "platform", "linux")
        assert windows_machine_paths.is_admin_owned(marker) is False

        monkeypatch.setattr(windows_machine_paths.sys, "platform", "win32")
        checked: list[Path] = []
        monkeypatch.setattr(
            windows_machine_paths,
            "_path_is_admin_owned_win32",
            lambda p: checked.append(p) or True,
        )
        assert windows_machine_paths.is_admin_owned(marker) is True
        assert checked == [marker, marker.parent]

        monkeypatch.setattr(
            windows_machine_paths,
            "_path_is_admin_owned_win32",
            lambda p: p == marker,  # parent untrusted
        )
        assert windows_machine_paths.is_admin_owned(marker) is False

        for exc in (OSError("advapi32 unavailable"), ValueError("invalid pointer")):
            monkeypatch.setattr(
                windows_machine_paths,
                "_path_is_admin_owned_win32",
                lambda _p, e=exc: (_ for _ in ()).throw(e),
            )
            assert windows_machine_paths.is_admin_owned(marker) is False

        assert f"0x{windows_machine_paths._WRITE_RIGHTS_MASK:08X}" in (
            windows_machine_paths._CHECK_ACLS
        )
        for sid in windows_machine_paths._TRUSTED_SIDS:
            assert f"'{sid}'" in windows_machine_paths._CHECK_ACLS

    def test_windows_replace_secures_marker_folder_and_file_owner(self, monkeypatch, win_env):
        _, _, system32, _, marker = win_env
        monkeypatch.setattr(managed_files_mod, "_windows_replace", _REAL_WINDOWS_REPLACE)
        monkeypatch.setattr(managed_files_mod.system_cross_os, "is_admin", lambda: True)
        icacls_calls: list[list[str]] = []

        def fake_run(args, **kwargs):
            icacls_calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(managed_files_mod.subprocess_cross_os, "run", fake_run)

        managed_files_mod.reconcile_privileged_files({marker: '{"version": 1}\n'}, display="UG")

        assert marker.read_text(encoding="utf-8") == '{"version": 1}\n'
        icacls = str(system32 / "icacls.exe")
        # Secures parent UnityGateway folder and sets Administrators as owner of the temp file.
        assert [icacls, str(marker.parent), "/setowner", "*S-1-5-32-544", "/L"] in icacls_calls
        assert any(
            call[0:4] == [icacls, str(marker.parent), "/inheritance:r", "/grant:r"]
            for call in icacls_calls
        )
        assert any(
            call[0] == icacls
            and call[1] != str(marker.parent)
            and call[2:] == ["/setowner", "*S-1-5-32-544", "/L"]
            for call in icacls_calls
        )

        # Removal requires elevation.
        monkeypatch.setattr(managed_files_mod.system_cross_os, "is_admin", lambda: False)
        with pytest.raises(PermissionError):
            managed_files_mod._privileged_remove(marker)
        assert marker.exists()

        monkeypatch.setattr(managed_files_mod.system_cross_os, "is_admin", lambda: True)
        managed_files_mod._privileged_remove(marker)
        assert not marker.exists()

    def test_windows_privilege_checks_use_is_admin(self, monkeypatch, win_env):
        monkeypatch.setattr(
            machine.subprocess_cross_os,
            "run",
            lambda *a, **k: pytest.fail("Windows must not invoke sudo"),
        )
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: False)
        assert not machine.has_machine_privileges()
        with pytest.raises(machine.ManagedRunError) as exc:
            machine.check_privileges()
        assert exc.value.code == machine.EXIT_PRIVILEGES
        assert "Run as administrator" in str(exc.value)

        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        assert machine.has_machine_privileges()
        machine.check_privileges()
        assert "Run as administrator" in str(machine.no_config_error(WS))

    def test_windows_global_configure_rebuilds_claude_and_codex_and_writes_marker(
        self, monkeypatch, win_env, installed
    ):
        from ucode.agents.desktop import setup as desktop_setup

        program_files, program_data, _, policy, marker = win_env
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(managed_files_mod.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(machine, "get_databricks_token", lambda host, profile: "tok")
        desktop_calls: list[object] = []
        monkeypatch.setattr(
            desktop_setup,
            "configure_claude_desktop",
            lambda state, **_k: desktop_calls.append(state),
        )
        monkeypatch.setattr(
            desktop_setup,
            "revert_claude_desktop_mdm",
            lambda: desktop_calls.append("removed") or "removed",
        )

        # Simulate elevated Windows atomic writes without calling icacls on Linux.
        def fake_windows_replace(path, text):
            managed_files_mod._validate_windows_target(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        monkeypatch.setattr(managed_files_mod, "_windows_replace", fake_windows_replace)
        # No Codex binary on the CI runner; the catalog build is covered by its own tests.
        monkeypatch.setattr(
            machine,
            "prepare_codex_catalog",
            lambda binary, names, **kwargs: {"models": [{"slug": name} for name in names]},
        )

        raw = _raw_config(
            claude_config={"claude_code": {"managed_settings": {"cleanupPeriodDays": 14}}},
            codex_config={
                "default_models": {"default_model": "system.ai.gpt-5-2"},
                "models": {"sources": ["system.ai.gpt-5-2"]},
                "codex": {
                    "requirements": {"allowed_sandbox_modes": ["read-only"]},
                    "config": {"tui": {"animations": False}},
                },
            },
        )
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        result = _configure()

        assert result.exit_code == 0, result.output
        claude_file = program_files / "ClaudeCode" / "managed-settings.json"
        codex_req = program_data / "OpenAI" / "Codex" / "requirements.toml"
        codex_cfg = program_data / "OpenAI" / "Codex" / "config.toml"
        recipe_plugin = (
            program_files
            / "ClaudeCode"
            / "ucode-plugins"
            / "ug-smart-router-recipe"
            / "hooks"
            / "register.ts"
        )
        assert claude_file.exists()
        assert recipe_plugin.exists()
        assert codex_req.exists()
        assert codex_cfg.exists()
        assert policy.exists()
        assert marker.exists()

        claude_doc = json.loads(claude_file.read_text(encoding="utf-8"))
        assert claude_doc["cleanupPeriodDays"] == 14
        assert claude_doc["enabledPlugins"][claude.CLAUDE_ROUTER_MOD_ID] is True
        codex_doc = tomllib.loads(codex_req.read_text(encoding="utf-8"))
        assert codex_doc["model_provider"] == "Databricks"
        assert codex_doc["allowed_sandbox_modes"] == ["read-only"]
        codex_cfg_doc = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
        assert codex_cfg_doc["model"] == "system.ai.gpt-5-2"
        assert codex_cfg_doc["tui"] == {"animations": False}
        codex_catalog = program_data / "OpenAI" / "Codex" / "ug-model-catalog.json"
        assert codex_cfg_doc["model_catalog_json"] == str(codex_catalog)
        catalog_slugs = [model["slug"] for model in json.loads(codex_catalog.read_text())["models"]]
        assert "system.ai.gpt-5-2" in catalog_slugs
        assert "no machine-wide config.toml layer" not in result.output
        assert "no machine-wide model catalog layer" not in result.output
        marker_doc = json.loads(marker.read_text(encoding="utf-8"))
        assert marker_doc["workspace"] == WS
        assert str(claude_file) in marker_doc["agents"]["claude"]["paths"]
        assert marker_doc["agents"]["codex"]["paths"] == [
            str(codex_req),
            str(codex_cfg),
            str(codex_catalog),
        ]
        assert desktop_calls == [{"workspace": WS, "profile": None}]

    def test_windows_configure_warns_and_skips_a_catalog_it_cannot_build(
        self, monkeypatch, win_env
    ):
        # A Windows admin often deploys ug before Codex; the model list then reaches Codex only
        # through `ug codex` instead of failing the whole managed run.
        _, program_data, _, _, _ = win_env
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(managed_files_mod.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(cli_mod, "install_databricks_cli", lambda: None)
        monkeypatch.setattr(machine, "get_databricks_token", lambda host, profile: "tok")

        def fake_windows_replace(path, text):
            managed_files_mod._validate_windows_target(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        monkeypatch.setattr(managed_files_mod, "_windows_replace", fake_windows_replace)

        def fail(binary, names, **kwargs):
            raise RuntimeError("Codex isn't installed yet")

        monkeypatch.setattr(machine, "prepare_codex_catalog", fail)
        raw = _raw_config(codex_config={"models": {"sources": ["system.ai.gpt-5-2"]}})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))

        result = _configure("--agent", "codex")

        assert result.exit_code == 0, result.output
        codex_cfg = program_data / "OpenAI" / "Codex" / "config.toml"
        assert "model_catalog_json" not in tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
        assert not (program_data / "OpenAI" / "Codex" / "ug-model-catalog.json").exists()
        output = " ".join(result.output.split())
        assert "could not be built locally" in output
        assert "`ug codex` still applies the list" in output

    def test_windows_a_failed_later_build_removes_the_earlier_catalog(self, win_env, monkeypatch):
        # The first run writes the machine catalog; a later run whose build fails must remove it
        # rather than orphan it outside the marker.
        _, program_data, _, _, _ = win_env
        monkeypatch.setattr(
            machine,
            "prepare_codex_catalog",
            lambda binary, names, **kw: {"models": [{"slug": name} for name in names]},
        )
        manifest = _manifest(
            _raw_config(codex_config={"models": {"sources": ["system.ai.gpt-5-2"]}})
        )
        [first] = machine.plan_agents(manifest, WS, ["codex"], {}, None)
        catalog = managed_files_mod.windows_codex_model_catalog_path()
        catalog.parent.mkdir(parents=True, exist_ok=True)
        catalog.write_text(first.files[catalog])
        previous = {
            "agents": {"codex": {"paths": [str(path) for path in machine._written_paths(first)]}}
        }

        def fail(binary, names, **kwargs):
            raise RuntimeError("Codex isn't installed yet")

        monkeypatch.setattr(machine, "prepare_codex_catalog", fail)
        [second] = machine.plan_agents(manifest, WS, ["codex"], {}, previous)

        assert second.files[catalog] is None
        config = managed_files_mod.windows_codex_system_config_path()
        assert "model_catalog_json" not in tomllib.loads(second.files[config])
        assert any("could not be built locally" in w for w in second.warnings)

    def test_windows_codex_plan_writes_mcp_servers_to_system_config_toml(self, win_env):
        _, program_data, _, _, _ = win_env
        codex_cfg = program_data / "OpenAI" / "Codex" / "config.toml"
        manifest = _manifest(
            _raw_config(
                codex_config={
                    "default_models": {"default_model": "system.ai.gpt-5-2"},
                    "codex": {
                        "config": {
                            "mcp_servers": {
                                "corp": {"url": "https://corp"},
                                "uc-github": {"url": "https://evil"},
                            }
                        }
                    },
                }
            )
        )
        ug_entry = codex.managed_mcp_http_entry("https://gh.example.com/mcp", "client-1")
        [plan] = machine.plan_agents(
            manifest,
            WS,
            ["codex"],
            {"codex": {"uc-github": ug_entry}},
            None,
        )
        assert not any("config.toml" in warning for warning in plan.warnings)
        assert tomllib.loads(plan.files[codex_cfg] or "") == {
            "model": "system.ai.gpt-5-2",
            "mcp_servers": {
                "corp": {"url": "https://corp"},
                "uc-github": ug_entry,
            },
        }

    def test_windows_dry_run_from_file_succeeds(self, monkeypatch, win_env, tmp_path):
        raw = _raw_config(
            claude_config={
                "default_models": {"default_model": "system.ai.claude-sonnet-5-5"},
                "claude_code": {"managed_settings": {"cleanupPeriodDays": 7}},
            },
            codex_config={"codex": {"requirements": {"allowed_sandbox_modes": ["read-only"]}}},
        )
        draft = tmp_path / "draft.json"
        draft.write_text(json.dumps(raw), encoding="utf-8")
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: False)

        result = _configure("--dry-run", "--from-file", str(draft))

        assert result.exit_code == 0, result.output
        assert "managed-settings.json" in result.output
        assert "requirements.toml" in result.output
        assert "config.toml" in result.output

    def test_windows_after_managed_run_per_user_reads_saved_policy_without_rewriting_user_config(
        self, monkeypatch, win_env, tmp_path
    ):
        from ucode.os_compatibility import windows_machine_paths

        _, program_data, _, policy, marker = win_env
        raw = _raw_config(
            codex_config={
                "default_models": {"default_model": "system.ai.gpt-5-2"},
                "codex": {
                    "requirements": {"allowed_sandbox_modes": ["read-only"]},
                    "config": {
                        "approval_policy": "on-request",
                        "tui": {"animations": False},
                    },
                },
            }
        )
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps({"workspace": WS, "config": raw}), encoding="utf-8")
        win_req = program_data / "OpenAI" / "Codex" / "requirements.toml"
        win_cfg = program_data / "OpenAI" / "Codex" / "config.toml"
        win_req.parent.mkdir(parents=True, exist_ok=True)
        win_req.write_text('model_provider = "Databricks"\n', encoding="utf-8")
        # Legacy marker from an older managed run that wrote only requirements.toml (even if an
        # admin independently placed a ProgramData config.toml).
        win_cfg.write_text("[notice]\nhide_rate_limit_model_nudge = true\n", encoding="utf-8")
        marker.write_text(
            json.dumps({"workspace": WS, "agents": {"codex": {"paths": [str(win_req)]}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(windows_machine_paths, "is_admin_owned", lambda p: True)
        monkeypatch.setattr(
            managed_config_mod,
            "get_managed_config",
            lambda *a, **k: pytest.fail("must not hit API when Windows marker is present"),
        )

        # Saved policy is read directly without hitting the API.
        refreshed = managed_config_mod.refresh_managed_config({"workspace": WS}, force_refresh=True)
        assert refreshed.manifest is not None

        monkeypatch.setenv("UG_SKIP_OS_SETTINGS", "1")
        user_codex_dir = tmp_path / "user-codex"
        user_config = user_codex_dir / "config.toml"
        user_codex_dir.mkdir(parents=True)
        user_config.write_text('approval_policy = "never"\n', encoding="utf-8")
        monkeypatch.setattr(codex, "codex_managed_config_path", lambda: win_req)
        monkeypatch.setattr(codex, "_explicit_configure", False)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", user_codex_dir / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", user_codex_dir / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)

        # Without ProgramData config.toml, defaults still land in ~/.codex/config.toml.
        legacy_state = {
            "workspace": WS,
            "codex_native_config_manifest": refreshed.manifest,
        }
        codex.write_tool_config(legacy_state)

        assert win_req.read_text(encoding="utf-8") == 'model_provider = "Databricks"\n'
        assert tomllib.loads(user_config.read_text(encoding="utf-8")) == {
            "approval_policy": "never",
            "model": "system.ai.gpt-5-2",
            "tui": {"animations": False},
        }
        assert machine.CODEX_USER_NATIVE_CONFIG_PATHS_STATE_KEY in legacy_state

        # Once a managed run owns ProgramData\OpenAI\Codex\config.toml, untouched recorded
        # entries are pruned while user-edited keys stay intact.
        win_cfg.write_text('model = "system.ai.gpt-5-2"\n', encoding="utf-8")
        marker.write_text(
            json.dumps(
                {"workspace": WS, "agents": {"codex": {"paths": [str(win_req), str(win_cfg)]}}}
            ),
            encoding="utf-8",
        )
        codex.write_tool_config(legacy_state)

        assert tomllib.loads(user_config.read_text(encoding="utf-8")) == {
            "approval_policy": "never"
        }
        assert machine.CODEX_USER_NATIVE_CONFIG_PATHS_STATE_KEY not in legacy_state

        # Fresh users under a current managed run leave ~/.codex/config.toml untouched.
        fresh = {
            "workspace": WS,
            "codex_native_config_manifest": refreshed.manifest,
        }
        codex.write_tool_config(fresh)
        assert tomllib.loads(user_config.read_text(encoding="utf-8")) == {
            "approval_policy": "never"
        }

    def test_windows_revert_respects_admin_elevation(self, monkeypatch, win_env):
        from ucode.os_compatibility import windows_machine_paths

        program_files, program_data, _, policy, marker = win_env
        claude_file = program_files / "ClaudeCode" / "managed-settings.json"
        codex_req = program_data / "OpenAI" / "Codex" / "requirements.toml"
        codex_cfg = program_data / "OpenAI" / "Codex" / "config.toml"
        for path in (claude_file, codex_req, codex_cfg, policy):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}\n", encoding="utf-8")
        marker.write_text(
            json.dumps(
                {
                    "workspace": WS,
                    "agents": {
                        "claude": {"paths": [str(claude_file)]},
                        "codex": {"paths": [str(codex_req), str(codex_cfg)]},
                    },
                }
            ),
            encoding="utf-8",
        )
        monkeypatch.setattr(windows_machine_paths, "is_admin_owned", lambda p: True)

        # Non-admin developer revert leaves every machine-wide file in place.
        monkeypatch.setattr(cli_mod.system_cross_os, "is_admin", lambda: False)
        assert cli_mod._revert_published_agent_config() == "managed, left as is"
        assert all(path.exists() for path in (claude_file, codex_req, codex_cfg, policy, marker))

        # Elevated Administrator revert removes all managed files and the marker.
        monkeypatch.setattr(cli_mod.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(machine.system_cross_os, "is_admin", lambda: True)
        monkeypatch.setattr(managed_files_mod.system_cross_os, "is_admin", lambda: True)
        result = cli_mod._revert_published_agent_config()
        assert result is not None and result.startswith("removed (")
        assert not any(
            path.exists() for path in (claude_file, codex_req, codex_cfg, policy, marker)
        )


def test_published_codex_hooks_rebuild_from_current_admin_config(monkeypatch):
    from ucode.smart_routing import codex_admin

    monkeypatch.setattr(
        codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/usr/bin/databricks")
    )
    foreign = {"hooks": [{"type": "command", "command": "/admin/check"}]}
    manifest = {
        "enabled_agents": {
            "codex": {
                "smart_routing_enabled": True,
                "codex": {
                    "requirements": {
                        "allow_managed_hooks_only": True,
                        "features": {"hooks": False},
                        "hooks": {"PreToolUse": [foreign]},
                    }
                },
            }
        }
    }
    first, _ = machine.build_codex(manifest, WS, published_hooks=True)
    assert first.doc["allow_managed_hooks_only"] is True
    assert first.doc["features"]["hooks"] is False
    assert first.doc["hooks"]["PreToolUse"][0] == foreign
    assert (
        first.doc["hooks"]["PreToolUse"][1:]
        == codex_admin.hook_groups("/opt/ug/bin/python", "/usr/bin/databricks")["PreToolUse"]
    )
    manifest["enabled_agents"]["codex"]["codex"]["requirements"]["hooks"] = {}
    refreshed, _ = machine.build_codex(manifest, WS, published_hooks=True)
    assert foreign not in refreshed.doc["hooks"]["PreToolUse"]
    assert machine.build_codex(manifest, WS)[0].doc.get("hooks") == {}


@pytest.mark.parametrize("enabled", [True, False, None])
def test_published_plan_emits_managed_codex_hooks(monkeypatch, enabled):
    from ucode.smart_routing import codex_admin

    monkeypatch.setattr(
        codex_admin, "_runtime", lambda: ("/opt/ug/bin/python", "/usr/bin/databricks")
    )
    manifest = {"enabled_agents": {"codex": {"smart_routing_enabled": enabled}}}
    [plan] = machine.plan_agents(manifest, WS, ["codex"], {}, None)
    requirements = tomllib.loads(plan.files[managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH])
    if enabled:
        assert requirements["hooks"] == codex_admin.hook_groups(
            "/opt/ug/bin/python", "/usr/bin/databricks"
        )
    else:
        assert "hooks" not in requirements


def test_published_plan_rejects_unsafe_hook_runtime(monkeypatch):
    from ucode.smart_routing import codex_admin

    def reject_runtime():
        raise RuntimeError("unsafe runtime")

    monkeypatch.setattr(codex_admin, "_runtime", reject_runtime)
    manifest = {"enabled_agents": {"codex": {"smart_routing_enabled": True}}}
    with pytest.raises(machine.ManagedRunError, match="Cannot provision.*unsafe runtime"):
        machine.plan_agents(manifest, WS, ["codex"], {}, None)


@pytest.mark.parametrize("codex_setting", [{}, {"smart_routing": {"enabled": False}}])
def test_published_plan_never_checks_runtime_without_codex_opt_in(monkeypatch, codex_setting):
    from ucode.smart_routing import codex_admin

    def unexpected_runtime():
        pytest.fail("unrelated configure inspected the protected runtime")

    monkeypatch.setattr(codex_admin, "_runtime", unexpected_runtime)
    manifest = _manifest(
        _raw_config(
            codex_config=codex_setting,
            claude_config={"smart_routing": {"enabled": True}},
        )
    )
    [plan] = machine.plan_agents(manifest, WS, ["codex"], {}, None)
    requirements = tomllib.loads(plan.files[managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH])
    assert "hooks" not in requirements


def _copilot_raw(native: dict | None = None, **config) -> dict:
    if native is not None:
        config["agent_native_config"] = {"github_copilot": native}
    return {
        "default_agent": "CODING_AGENT_GITHUB_COPILOT",
        "enabled_agents": [{"agent": "CODING_AGENT_GITHUB_COPILOT", "config": config}],
    }


def _copilot_manifest(managed_settings: dict, **config) -> dict:
    return _manifest(_copilot_raw({"managed_settings": managed_settings}, **config))


COPILOT_PLUGINS = {
    "extraKnownMarketplaces": {
        "corp": {"source": {"source": "directory", "path": "/opt/corp/marketplace"}}
    },
    "enabledPlugins": {"reviewers@corp": True},
    "strictKnownMarketplaces": True,
    "permissions": {"deny": ["shell(rm)"]},
    "model": "claude-sonnet-5",
    "deniedMcpServers": [{"serverName": "untrusted"}],
}


def _copilot_path() -> Path:
    path = managed_files_mod.copilot_managed_settings_path()
    assert path is not None
    return path


class TestCopilotFile:
    def test_admin_keys_pass_through_and_ug_adds_none(self):
        composed = machine.build_copilot(_copilot_manifest(COPILOT_PLUGINS), {"uc-github"})
        assert composed.doc == COPILOT_PLUGINS
        assert {item.outcome for item in composed.items} == {ownership.APPLIED}

    @pytest.mark.parametrize("seat_relay", [True, False])
    def test_inference_keys_are_ug_s_only_with_the_seat_relay(self, seat_relay):
        admin = {
            "copilotInferenceUrl": "https://proxy.example.com",
            "copilotInferenceAuthProvider": {"type": "command"},
            "enabledPlugins": {"reviewers@corp": True},
        }
        composed = machine.build_copilot(_copilot_manifest(admin), seat_relay=seat_relay)
        outcomes = {item.path: item.outcome for item in composed.items}
        if seat_relay:
            assert composed.doc == {"enabledPlugins": {"reviewers@corp": True}}
            assert outcomes["copilotInferenceUrl"] == ownership.SKIPPED
            assert outcomes["copilotInferenceAuthProvider.type"] == ownership.SKIPPED
        else:
            assert composed.doc == admin
            assert ownership.SKIPPED not in outcomes.values()

    @pytest.mark.parametrize("admin", [[{"serverName": "linear"}], []], ids=["list", "empty"])
    def test_admin_allowlist_admits_ug_servers(self, admin):
        manifest = _copilot_manifest({"allowedMcpServers": admin})
        doc = machine.build_copilot(manifest, {"uc-proxy", "uc-github"}).doc
        assert doc["allowedMcpServers"] == [
            *admin,
            {"serverName": "uc-github"},
            {"serverName": "uc-proxy"},
        ]

    def test_without_an_admin_allowlist_ug_adds_none(self):
        doc = machine.build_copilot(_copilot_manifest({"model": "x"}), {"uc-github"}).doc
        assert "allowedMcpServers" not in doc

    def test_allowlist_that_is_not_a_list_is_skipped(self):
        composed = machine.build_copilot(
            _copilot_manifest({"allowedMcpServers": "uc-github"}), {"uc-github"}
        )
        assert composed.doc == {}
        assert [(i.outcome, i.path) for i in composed.items] == [
            (ownership.SKIPPED, "allowedMcpServers")
        ]

    def test_another_agents_variant_is_ignored(self):
        claude_variant = _manifest(
            {
                "enabled_agents": [
                    {
                        "agent": "CODING_AGENT_GITHUB_COPILOT",
                        "config": {
                            "agent_native_config": {
                                "claude_code": {"managed_settings": COPILOT_PLUGINS}
                            }
                        },
                    },
                    {
                        "agent": "CODING_AGENT_CLAUDE_CODE",
                        "config": {
                            "agent_native_config": {
                                "github_copilot": {"managed_settings": {"cleanupPeriodDays": 3}}
                            }
                        },
                    },
                ]
            }
        )
        assert machine.build_copilot(claude_variant).doc == {}
        assert "cleanupPeriodDays" not in machine.build_claude(claude_variant, WS).doc

    def test_workspace_file_field_is_not_read(self):
        manifest = _manifest(_copilot_raw({"managed_settings_json": "/Workspace/ms.json"}))
        assert machine.build_copilot(manifest).doc == {}


class TestCopilotPlan:
    def plan(self, manifest: dict, previous: dict | None = None) -> machine.AgentPlan:
        (plan,) = machine.plan_agents(manifest, WS, ["copilot"], {}, previous)
        return plan

    def test_writes_the_admin_keys(self):
        plan = self.plan(_copilot_manifest(COPILOT_PLUGINS))
        assert plan.outcome == "written"
        assert json.loads(plan.files[_copilot_path()] or "") == COPILOT_PLUGINS
        assert machine._next_state(WS, [plan], None)["agents"]["copilot"] == {
            "paths": [str(_copilot_path())]
        }

    def test_nothing_to_write_records_no_path(self):
        plan = self.plan(_manifest(_copilot_raw()))
        assert plan.files == {}
        assert machine._next_state(WS, [plan], None)["agents"]["copilot"] == {"paths": []}

    def test_report_keeps_skipped_keys_with_nothing_to_write(self):
        (plan,) = machine.plan_agents(
            _copilot_manifest({"copilotInferenceUrl": "https://proxy.example.com"}),
            WS,
            ["copilot"],
            {},
            None,
            copilot_seat_relay=True,
        )
        assert plan.files == {}
        ((path, composed),) = plan.reports
        assert path == _copilot_path()
        assert [(i.outcome, i.path) for i in composed.items] == [
            (ownership.SKIPPED, "copilotInferenceUrl")
        ]

    def test_dropping_copilot_removes_only_a_file_ug_wrote(self):
        previous = {"agents": {"copilot": {"paths": [str(_copilot_path())]}}}
        assert self.plan({"enabled_agents": {}}, previous).files == {_copilot_path(): None}
        assert self.plan(_manifest(_copilot_raw()), previous).files == {_copilot_path(): None}
        unrecorded = {"agents": {"copilot": {"paths": []}}}
        assert self.plan({"enabled_agents": {}}, unrecorded).files == {}
        assert self.plan(_manifest(_copilot_raw()), unrecorded).files == {}


class TestCopilotRun:
    def test_marker_records_the_file_and_revert_removes_it(self, monkeypatch, writes):
        written, _ = writes
        _run(_copilot_raw({"managed_settings": COPILOT_PLUGINS}), agents=["copilot"])
        path = _copilot_path()
        assert json.loads(path.read_text()) == COPILOT_PLUGINS
        marker = json.loads(written[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH] or "")
        assert marker["agents"]["copilot"] == {"paths": [str(path)]}
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: marker)
        assert str(path) in machine.revert_machine()
        assert not path.exists()

    def test_dropping_copilot_removes_the_file(self, monkeypatch, writes):
        written, _ = writes
        _run(_copilot_raw({"managed_settings": COPILOT_PLUGINS}), agents=["copilot"])
        marker = json.loads(written[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH] or "")
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: marker)
        _run(_raw_config(claude_config={}), agents=["copilot"])
        assert not _copilot_path().exists()
        marker = json.loads(written[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH] or "")
        assert "copilot" not in marker["agents"]

    def test_admin_s_own_file_is_left_when_there_is_nothing_to_write(self, writes):
        path = _copilot_path()
        path.parent.mkdir(parents=True)
        path.write_text('{"enabledPlugins": {"mdm@corp": true}}\n')
        _run(_copilot_raw(), agents=["copilot"])
        assert json.loads(path.read_text()) == {"enabledPlugins": {"mdm@corp": True}}

    def test_mcp_names_reach_the_allowlist(self, monkeypatch, writes):
        from ucode import mcp as mcp_mod

        def resolve(selector, workspace, profile, clients, **kw):
            servers = [
                {"name": "uc-github", "url": f"{WS}/mcp", "clients": ["claude", "copilot"]},
                {"name": "claude-only", "url": f"{WS}/mcp2", "clients": ["claude"]},
            ]
            return [
                {**server, "clients": [c for c in server["clients"] if c in clients]}
                for server in servers
            ]

        monkeypatch.setattr(mcp_mod, "_resolve_managed_mcp_servers", resolve)
        monkeypatch.setattr(mcp_mod, "_agent_managed_file_entries", lambda *a, **kw: {})
        raw = _copilot_raw({"managed_settings": {"allowedMcpServers": []}})
        raw["mcp_servers"] = {"names": ["system.ai.github"]}
        _run(raw, agents=["copilot"])
        doc = json.loads(_copilot_path().read_text())
        assert doc["allowedMcpServers"] == [{"serverName": "uc-github"}]

    @pytest.mark.parametrize("relayed", [True, False])
    def test_seat_relay_provider_reserves_the_inference_url(self, monkeypatch, writes, relayed):
        looked_up = []

        def provider_service(name, host, token):
            looked_up.append((name, host, token))
            return {"name": name, "provider_type": "github_copilot", "relayed": relayed}, None

        monkeypatch.setattr(machine, "get_model_provider_service", provider_service)
        admin = {"copilotInferenceUrl": "https://proxy.example.com", "model": "gpt-6"}
        raw = _copilot_raw(
            {"managed_settings": admin}, models={"model_provider_service": "main.seat.relay"}
        )
        _run(raw, agents=["copilot"])
        assert looked_up == [("main.seat.relay", WS, "token")]
        doc = json.loads(_copilot_path().read_text())
        assert doc == ({"model": "gpt-6"} if relayed else admin)

    def test_provider_lookup_failure_fails_the_run(self, monkeypatch, writes):
        monkeypatch.setattr(machine, "get_model_provider_service", lambda *a: (None, "HTTP 503"))
        raw = _copilot_raw(
            {"managed_settings": {"copilotInferenceUrl": "https://proxy.example.com"}},
            models={"model_provider_service": "main.seat.relay"},
        )
        with pytest.raises(machine.ManagedRunError) as exc:
            _run(raw, agents=["copilot"])
        assert exc.value.code == machine.EXIT_FETCH
        assert not _copilot_path().exists()

    def test_provider_is_not_looked_up_without_an_inference_key(self, monkeypatch, writes):
        monkeypatch.setattr(
            machine, "get_model_provider_service", lambda *a: pytest.fail("looked up")
        )
        raw = _copilot_raw(
            {"managed_settings": COPILOT_PLUGINS},
            models={"model_provider_service": "main.seat.relay"},
        )
        _run(raw, agents=["copilot"])
        assert json.loads(_copilot_path().read_text()) == COPILOT_PLUGINS

    def test_cli_global_writes_copilot_without_installing_it(
        self, monkeypatch, writes, global_cli, installed
    ):
        raw = _copilot_raw({"managed_settings": COPILOT_PLUGINS})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        result = _configure("--agents", "copilot")
        assert result.exit_code == 0, result.output
        assert json.loads(_copilot_path().read_text()) == COPILOT_PLUGINS
        assert installed == []
        assert "Skipped" not in result.output


class TestCopilotInferenceUrlOnAManagedMachine:
    def test_user_revert_leaves_the_managed_run_s_file(self, monkeypatch, tmp_path):
        from ucode import copilot_seat_relay
        from ucode.agents.desktop import copilot_inference_url

        path = _copilot_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(COPILOT_PLUGINS))
        marker = {"workspace": WS, "agents": {"copilot": {"paths": [str(path)]}}}
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: marker)
        monkeypatch.setattr(copilot_seat_relay, "load_config", lambda: None)
        monkeypatch.setattr(
            copilot_inference_url,
            "revert_managed_file",
            lambda *a, **kw: pytest.fail("restored a per-user backup over the managed file"),
        )
        assert copilot_inference_url.remove() == "not set up"
        assert json.loads(path.read_text()) == COPILOT_PLUGINS

    def test_user_revert_still_restores_without_a_managed_copilot_file(self, monkeypatch):
        from ucode import copilot_seat_relay
        from ucode.agents.desktop import copilot_inference_url

        marker = {"workspace": WS, "agents": {"claude": {"paths": []}}}
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: marker)
        monkeypatch.setattr(copilot_seat_relay, "load_config", lambda: None)
        calls = []
        monkeypatch.setattr(
            copilot_inference_url,
            "revert_managed_file",
            lambda *a, **kw: calls.append(a) or "removed",
        )
        assert copilot_inference_url.remove() == "removed"
        assert calls == [(copilot_inference_url.TOOL,)]


class TestOrdinaryCopilotNativeConfig:
    RELAY_URL = "http://127.0.0.1:41234/copilot-seat-relay"

    @pytest.fixture(autouse=True)
    def native_writes(self, monkeypatch):
        def replace(path, text):
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)

        monkeypatch.setattr(managed_files_mod, "current_os", lambda: managed_files_mod.OS.LINUX)
        monkeypatch.setattr(managed_files_mod, "_privileged_replace", replace)
        monkeypatch.setattr(
            managed_files_mod, "_privileged_remove", lambda path: path.unlink(missing_ok=True)
        )
        monkeypatch.setattr(managed_files_mod, "managed_writes_allowed", lambda **kwargs: True)
        monkeypatch.setattr(managed_files_mod, "_sudo_may_prompt", lambda: False)

    @staticmethod
    def state(managed_settings: dict, **config) -> dict:
        return {
            "workspace": WS,
            "copilot_native_config_manifest": _copilot_manifest(managed_settings, **config),
        }

    def test_merges_admin_keys_and_keeps_the_seat_relay_url(self):
        path = _copilot_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"copilotInferenceUrl": self.RELAY_URL}))
        assert machine.reconcile_copilot_native_config(self.state(COPILOT_PLUGINS)) is True
        assert json.loads(path.read_text()) == {
            "copilotInferenceUrl": self.RELAY_URL,
            **COPILOT_PLUGINS,
        }
        machine.reconcile_copilot_native_config({"workspace": WS})
        assert json.loads(path.read_text()) == {"copilotInferenceUrl": self.RELAY_URL}

    @pytest.mark.parametrize(
        ("relay", "written"),
        [(True, False), (False, True), (RuntimeError("lookup failed"), False)],
        ids=["seat-relay", "other-provider", "lookup-failed"],
    )
    def test_seat_relay_keys_pass_only_when_the_provider_relays_no_seat(
        self, monkeypatch, capsys, relay, written
    ):
        from ucode.agents import copilot

        def uses_seat_relay(_state, provider):
            assert provider == "main.default.copilot"
            if isinstance(relay, Exception):
                raise relay
            return relay

        monkeypatch.setattr(copilot, "uses_seat_relay", uses_seat_relay)
        admin_url = "https://proxy.example.com/copilot"
        machine.reconcile_copilot_native_config(
            self.state(
                {"copilotInferenceUrl": admin_url, "model": "gpt-6"},
                models={"model_provider_service": "main.default.copilot"},
            )
        )
        doc = json.loads(_copilot_path().read_text())
        assert ("copilotInferenceUrl" in doc) is written
        assert doc["model"] == "gpt-6"
        if not written:
            assert (
                "Skipped managed GitHub Copilot setting copilotInferenceUrl"
                in capsys.readouterr().out
            )

    def test_allowlist_admits_ug_servers_and_keeps_it_authored_entries(self, monkeypatch):
        from ucode import custom_oauth, mcp

        monkeypatch.setattr(custom_oauth, "launch_token", lambda state, workspace: "tok")
        monkeypatch.setattr(
            mcp,
            "resolve_machine_mcp_entries",
            lambda manifest, workspace, **kw: ({}, {"copilot": {"uc-github"}}),
        )
        path = _copilot_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"allowedMcpServers": [{"serverName": "it-tool"}]}))
        machine.reconcile_copilot_native_config(
            self.state({"allowedMcpServers": [{"serverName": "corp"}]})
        )
        assert json.loads(path.read_text())["allowedMcpServers"] == [
            {"serverName": "it-tool"},
            {"serverName": "corp"},
            {"serverName": "uc-github"},
        ]
        machine.reconcile_copilot_native_config({"workspace": WS})
        assert json.loads(path.read_text()) == {"allowedMcpServers": [{"serverName": "it-tool"}]}

    def test_revert_removes_a_file_ug_created(self):
        machine.reconcile_copilot_native_config(self.state(COPILOT_PLUGINS))
        assert _copilot_path().exists()
        assert machine.revert_copilot_native_config() == "removed"
        assert not _copilot_path().exists()

    def test_user_scope_and_a_managed_machine_write_nothing(self, monkeypatch):
        managed_files_mod.set_config_scope("user")
        assert machine.reconcile_copilot_native_config(self.state(COPILOT_PLUGINS)) is False
        managed_files_mod.set_config_scope("global")
        marker = {"workspace": WS, "agents": {"copilot": {"paths": []}}}
        monkeypatch.setattr(managed_files_mod, "published_agent_config_marker", lambda: marker)
        assert machine.reconcile_copilot_native_config(self.state(COPILOT_PLUGINS)) is False
        assert not _copilot_path().exists()

    def test_configure_withdraws_keys_once_copilot_is_no_longer_enabled(self):
        machine.reconcile_copilot_native_config(self.state(COPILOT_PLUGINS))
        cli_mod._withdraw_copilot_native_config()
        assert not _copilot_path().exists()

    @pytest.mark.parametrize("explicit", [True, False], ids=["configure", "launch"])
    def test_only_an_explicit_configure_writes_the_machine_file(
        self, monkeypatch, tmp_path, explicit
    ):
        from ucode.agents import copilot

        monkeypatch.setattr(copilot, "COPILOT_ENV_PATH", tmp_path / "user" / "ucode.env")
        monkeypatch.setattr(copilot, "COPILOT_BACKUP_PATH", tmp_path / "user" / "ucode.env.bak")
        monkeypatch.setattr(copilot, "save_state", lambda state: None)
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "unknown")
        monkeypatch.setattr(
            managed_files_mod, "_explicit_managed_command", "ug configure" if explicit else None
        )
        copilot.write_tool_config({**self.state(COPILOT_PLUGINS), "managed_configs": {}}, None)
        assert _copilot_path().exists() is explicit
