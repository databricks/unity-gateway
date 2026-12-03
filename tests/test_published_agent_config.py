"""Managed runs (`ug configure --global` with a published agent configuration) and the runs after one."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
from typer.testing import CliRunner

import ucode.cli as cli_mod
import ucode.config_io as config_io_mod
import ucode.databricks as databricks_mod
import ucode.managed_config as managed_config_mod
import ucode.managed_files as managed_files_mod
import ucode.published_agent_config as machine
from ucode import ownership
from ucode.agents import claude, codex

WS = "https://example.cloud.databricks.com"
UG = "/usr/local/bin/ug"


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
        machine, "CODEX_MANAGED_CATALOG_PATH", tmp_path / "codex" / "ug-model-catalog.json"
    )
    monkeypatch.setattr(
        managed_files_mod, "UNITY_GATEWAY_MANAGED_SETTINGS_PATH", tmp_path / "ug" / "ms.json"
    )


def _manifest(raw: dict) -> dict:
    return managed_config_mod.normalize_managed_config(raw)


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
        # `models.sources` is the newer static model list; ug writes availableModels for it.
        manifest = _manifest(_raw_config(claude_config={"models": {"sources": ["cat.sch.svc.*"]}}))
        doc = machine.build_claude(manifest, WS).doc
        assert doc["availableModels"] == ["cat.sch.svc.*"]
        assert doc["enforceAvailableModels"] is True

    def test_no_admin_allowlist_means_ug_adds_none(self):
        doc = machine.build_claude(
            _manifest(_raw_config(claude_config={})), WS, {"uc-github": {}}
        ).doc
        assert "allowedMcpServers" not in doc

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
        assert doc["availableModels"] == [
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-sonnet-5-5",
        ]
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
        assert doc["prependPlugins"] == [claude.CLAUDE_ROUTER_MOD_ID, "sec-default@builtin"]
        assert claude.CLAUDE_HEADER_MOD_ID not in doc["enabledPlugins"]
        mod_files = list(claude.managed_mod_files(root))
        assert set(mod_files).issubset(plan.files)
        assert list(plan.files).index(mod_files[0]) < list(plan.files).index(settings)
        recorded = machine._written_paths(plan)
        assert recorded.index(settings) < min(recorded.index(path) for path in mod_files)

    def test_an_admin_prepend_list_keeps_its_entries_the_guard_and_no_duplicates(self):
        """The recipe mod joins an administrator's `prependPlugins` without displacing it, and a
        set list still names the built-in guard, which an admin's list may omit."""
        cases = (
            # The admin's entries stay ahead of ug's, and the guard ug adds is no duplicate.
            (
                ["acme-guard@acme"],
                ["acme-guard@acme", claude.CLAUDE_ROUTER_MOD_ID, "sec-default@builtin"],
            ),
            (
                ["sec-default@builtin", "acme-guard@acme"],
                ["sec-default@builtin", "acme-guard@acme", claude.CLAUDE_ROUTER_MOD_ID],
            ),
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
        assert settings.doc["mcp_servers"] == {"jira": {"url": "https://jira"}}
        assert "--profile" not in json.dumps(req)

    def test_no_allowlist_means_ug_adds_none(self):
        manifest = _manifest(_raw_config(codex_config={"codex": {"requirements": {"a": 1}}}))
        requirements, _ = machine.build_codex(
            manifest, WS, {"s": codex.managed_mcp_http_entry("https://s", "c")}
        )
        assert "mcp_servers" not in requirements.doc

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
            w.startswith(f"{verb} {machine.CODEX_MANAGED_CONFIG_PATH}") for w in plan.warnings
        )

    @pytest.mark.parametrize("named", [True, False], ids=["named", "not-named"])
    def test_plan_removes_the_catalog_the_legacy_file_names(self, named):
        # An earlier `ug configure` wrote its model catalog beside managed_config.toml.
        catalog = machine.CODEX_MANAGED_CATALOG_PATH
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

    def test_static_list_writes_the_catalog_then_its_reference(self, catalog):
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        paths = list(plan.files)
        cat, ref = machine.CODEX_MANAGED_CATALOG_PATH, machine.CODEX_MANAGED_CONFIG_PATH
        assert paths.index(cat) < paths.index(ref)
        assert json.loads(plan.files[cat]) == {
            "models": [{"slug": "cat.sch.gpt-a"}, {"slug": "cat.sch.gpt-b"}]
        }
        assert tomllib.loads(plan.files[ref]) == {"model_catalog_json": str(cat)}
        assert catalog == [["cat.sch.gpt-a", "cat.sch.gpt-b"]]
        # Removal order: the reference before the catalog it names.
        recorded = machine._written_paths(plan)
        assert recorded.index(ref) < recorded.index(cat)

    @pytest.mark.parametrize(
        "models", [{"model_provider_service": "cat.sch.mps"}, {"unity_catalog_location": "cat.sch"}]
    )
    def test_discovered_models_write_no_catalog(self, catalog, models):
        manifest = _manifest(_raw_config(codex_config={"models": models}))
        [plan] = machine.plan_agents(manifest, WS, ["codex"], {}, None)
        assert machine.CODEX_MANAGED_CONFIG_PATH not in plan.files
        assert machine.CODEX_MANAGED_CATALOG_PATH not in plan.files
        assert catalog == []

    def test_a_dropped_list_removes_both_files_this_run_wrote(self, catalog):
        cat, ref = machine.CODEX_MANAGED_CATALOG_PATH, machine.CODEX_MANAGED_CONFIG_PATH
        cat.parent.mkdir(parents=True)
        cat.write_text("{}\n")
        ref.write_text(f"model_catalog_json = {json.dumps(str(cat))}\n")
        previous = {"agents": {"codex": {"paths": [str(ref), str(cat)]}}}
        [plan] = machine.plan_agents(
            _manifest(_raw_config(codex_config={})), WS, ["codex"], {}, previous
        )
        assert list(plan.files)[-2:] == [ref, cat]
        assert plan.files[ref] is None and plan.files[cat] is None
        assert not plan.warnings

    def test_another_writers_managed_config_is_left_alone(self, catalog):
        ref = machine.CODEX_MANAGED_CONFIG_PATH
        ref.parent.mkdir(parents=True)
        ref.write_text('approval_policy = "never"\n')
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        assert ref not in plan.files
        assert machine.CODEX_MANAGED_CATALOG_PATH not in plan.files
        assert any("isn't enforced for every user" in w for w in plan.warnings)
        assert catalog == []

    def test_an_earlier_configures_file_is_replaced_by_the_reference(self, catalog):
        ref = machine.CODEX_MANAGED_CONFIG_PATH
        ref.parent.mkdir(parents=True)
        ref.write_text('model_provider = "Databricks"\nmodel = "old"\n')
        [plan] = machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        assert tomllib.loads(plan.files[ref]) == {
            "model_catalog_json": str(machine.CODEX_MANAGED_CATALOG_PATH)
        }
        assert any(w.startswith("Replaced") for w in plan.warnings)

    def test_a_catalog_that_wont_build_stops_the_run(self, monkeypatch):
        def fail(binary, names, **kwargs):
            raise RuntimeError("Could not build the managed Codex model catalog locally.")

        monkeypatch.setattr(machine, "prepare_codex_catalog", fail)
        with pytest.raises(machine.ManagedRunError) as exc:
            machine.plan_agents(self._static(), WS, ["codex"], {}, None)
        assert exc.value.code == machine.EXIT_USAGE

    def test_the_marker_records_the_files_and_revert_removes_them(
        self, monkeypatch, writes, catalog
    ):
        written, _ = writes
        raw = _raw_config(codex_config={"models": {"sources": ["cat.sch.gpt-a"]}})
        _run(raw, agents=["codex"])
        cat, ref = machine.CODEX_MANAGED_CATALOG_PATH, machine.CODEX_MANAGED_CONFIG_PATH
        assert cat.exists() and ref.exists()
        marker = json.loads(written[managed_files_mod.PUBLISHED_AGENT_CONFIG_MARKER_PATH])
        assert marker["agents"]["codex"]["paths"][-2:] == [str(ref), str(cat)]
        monkeypatch.setattr(machine, "published_agent_config_marker", lambda: marker)
        machine.revert_machine()
        assert not cat.exists() and not ref.exists()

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
            "    [skipped] apiKeyHelper — Runs `ug auth-token`, which signs in as the developer.",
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

    def test_agents_default_to_both_and_reject_others(self):
        assert machine.parse_agents(None) == ["claude", "codex"]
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

    @pytest.mark.parametrize("agent", ["claude", "codex"])
    def test_a_relayed_provider_service_is_rejected_before_any_write(
        self, monkeypatch, writes, global_cli, agent
    ):
        written, _ = writes
        config = {"models": {"model_provider_service": "main.relay.sub"}}
        raw = _raw_config(**{f"{agent}_config": config})
        monkeypatch.setattr(machine, "get_managed_config", lambda host, token: (raw, None))
        monkeypatch.setattr(
            machine,
            "get_model_provider_service",
            lambda name, host, token: ({"name": name, "relayed": True}, None),
        )
        result = _configure("--agents", agent)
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
        agents.refuse_user_scope_over_managed_config(WS, {"enabled_agents": {}})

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
        monkeypatch.setattr(cli_mod, "revert_mcp_configs", lambda state: {})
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
            lambda workspace, **k: calls.append(("custom", k["client_id"], k["profile"])) or "t",
        )
        result = CliRunner().invoke(cli_mod.app, ["auth-token", "--host", host])
        assert result.exit_code == 0, result.output
        return calls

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
        state = {
            "workspace": WS,
            "profile": "plain",
            "custom_oauth": {
                "client_id": "cid",
                "redirect_url": "http://localhost:8020",
                "scopes": ["all-apis"],
                "profile": "oauth-profile",
            },
        }
        calls = self._invoke(monkeypatch, state, WS)
        assert calls == [("custom", "cid", "oauth-profile")]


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


class TestOrdinaryCodexNativeConfig:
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
        with pytest.raises(RuntimeError, match=rf"{req_name}.*ug revert"):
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
        with pytest.raises(RuntimeError, match=rf"{req_name}.*ug revert"):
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

    def test_relayed_writes_requirements_without_provider_lock_while_tracing_keeps_it(
        self, monkeypatch, tmp_path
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
        codex.write_tool_config(state, relayed=True)

        req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        assert req == {"allowed_sandbox_modes": ["read-only"]}
        assert "model_provider" not in req
        assert "model_providers" not in req
        cfg = tomllib.loads(managed_files_mod.CODEX_SYSTEM_CONFIG_PATH.read_text())
        assert cfg["tui"]["animations"] is False

        # Tracing only sets otel.trace_exporter, so requirements.toml keeps the provider lock.
        tracing_state = {**state, "codex_otel_tracing": True}
        codex.write_tool_config(tracing_state, relayed=False)
        tracing_req = tomllib.loads(managed_files_mod.CODEX_SYSTEM_REQUIREMENTS_PATH.read_text())
        assert tracing_req["allowed_sandbox_modes"] == ["read-only"]
        assert tracing_req["model_provider"] == "Databricks"
        assert "Databricks" in tracing_req["model_providers"]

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
        assert req == {"allowed_sandbox_modes": ["read-only"]}
        assert "model_provider" not in req
        assert "model_providers" not in req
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
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", tmp_path / "user" / "ucode.config.toml")
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "user" / "backup.toml")
        monkeypatch.setattr(codex, "_sync_desktop_relay", lambda *a, **kw: False)
        monkeypatch.setattr(codex, "_sync_desktop_tracing", lambda *a, **kw: False)

        writes: list[Path] = []
        monkeypatch.setattr(
            managed_files_mod,
            "_privileged_replace",
            lambda path, text: writes.append(path),
        )
        codex.write_tool_config({"workspace": WS}, relayed=True)
        assert writes == []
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
