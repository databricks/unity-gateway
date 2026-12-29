"""Tests for managed_resolve.py / managed_apply.py — resolving and writing managed agent settings."""

from __future__ import annotations

import json

import pytest

import ucode.agents.claude as claude
import ucode.agents.opencode as opencode
import ucode.config_io as config_io
import ucode.databricks as db_mod
import ucode.state as state_mod
from ucode.managed_config import normalize_managed_config
from ucode.managed_resolve import (
    kilo_provider_allow_lists,
    managed_default_model,
    managed_enabled_tools,
    managed_launch_model,
    managed_otel_tracing_enabled,
    managed_provider_service,
    managed_state_overrides,
    managed_static_models,
    managed_supplies_models,
    managed_unity_catalog_location,
    managed_unservable_models,
    opencode_family_provider_allow_lists,
    opencode_provider_allow_lists,
    recommended_agent,
    resolve_state,
)
from ucode.state import MANAGED_OVERLAY_KEY

WORKSPACE = "https://ws.example.com"

# A normalized managed config, as `managed_config.normalize_managed_config` produces it.
MANAGED = {
    "name": "coding-agent-configs/abc-123",
    "default_agent": "claude",
    "enabled_agents": {
        "claude": {
            "model_config": {
                "default_model": "system.ai.claude-opus-5",
                "default_models_by_model_family": {
                    "default_opus_model": "system.ai.claude-opus-5",
                    "default_sonnet_model": "system.ai.claude-sonnet-4-6",
                    "default_haiku_model": "system.ai.claude-haiku-4-5",
                },
            },
        },
        "codex": {
            "model_config": {
                "default_model": "databricks-gpt-5-3-codex",
                "models": ["databricks-gpt-5-3-codex", "databricks-gpt-5-2-codex"],
            }
        },
    },
    "budget_policy": {"display_name": "paved-path", "tiers": []},
}


def _state(**overrides) -> dict:
    state = {
        "workspace": WORKSPACE,
        "managed_configs": {"claude": {"keys": []}, "codex": {"keys": []}},
    }
    state.update(overrides)
    return state


def _unauthenticated(*_args, **_kwargs):
    raise RuntimeError("Databricks CLI is not authenticated")


class TestOtelTracing:
    def test_accessor_reads_only_per_agent_flag(self):
        managed = {"enabled_agents": {"claude": {"otel_tracing_enabled": True}}}
        assert managed_otel_tracing_enabled(managed, "claude") is True
        assert managed_otel_tracing_enabled({"otel_tracing_enabled": True}, "claude") is False

    def test_state_overrides_enable_supported_agents(self):
        for tool in ("claude", "codex", "copilot"):
            managed = {"enabled_agents": {tool: {"otel_tracing_enabled": True}}}
            assert managed_state_overrides(managed, tool)[f"{tool}_otel_tracing"] is True

    def test_state_overrides_ignore_unsupported_agents(self):
        managed = {"enabled_agents": {"gemini": {"otel_tracing_enabled": True}}}
        assert "gemini_otel_tracing" not in managed_state_overrides(managed, "gemini")

    def test_disabled_tracing_adds_no_override(self):
        managed = {"enabled_agents": {"claude": {"otel_tracing_enabled": False}}}
        assert "claude_otel_tracing" not in managed_state_overrides(managed, "claude")

    def test_resolve_state_layers_tracing_flag(self):
        managed = {"enabled_agents": {"codex": {"otel_tracing_enabled": True}}}
        assert resolve_state(managed, _state(), "codex")["codex_otel_tracing"] is True


class TestVsCodeIntegration:
    def test_disabled_vscode_overrides_copilot_state(self):
        managed = {"enabled_agents": {"copilot": {"vscode_integration_enabled": False}}}
        assert managed_state_overrides(managed, "copilot")["copilot_vscode_integration"] is False
        assert resolve_state(managed, _state(), "copilot")["copilot_vscode_integration"] is False

    def test_enabled_or_unset_vscode_adds_no_override(self):
        for entry in ({"vscode_integration_enabled": True}, {}):
            managed = {"enabled_agents": {"copilot": entry}}
            assert "copilot_vscode_integration" not in managed_state_overrides(managed, "copilot")

    def test_vscode_switch_is_copilot_only(self):
        managed = {"enabled_agents": {"claude": {"vscode_integration_enabled": False}}}
        assert "copilot_vscode_integration" not in managed_state_overrides(managed, "claude")


class TestHttpHeaders:
    def test_state_override_carries_manifest_headers(self):
        for tool in ("claude", "codex"):
            managed = {
                "enabled_agents": {tool: {"http_headers": {"x-databricks-workspace": "eng-ml"}}}
            }
            assert managed_state_overrides(managed, tool)[f"{tool}_http_headers"] == {
                "x-databricks-workspace": "eng-ml"
            }

    def test_no_headers_adds_no_override(self):
        assert "claude_http_headers" not in managed_state_overrides(MANAGED, "claude")

    def test_non_string_values_are_dropped(self):
        managed = {"enabled_agents": {"claude": {"http_headers": {"ok": "v", "bad": 1}}}}
        assert managed_state_overrides(managed, "claude")["claude_http_headers"] == {"ok": "v"}

    def test_resolve_state_layers_headers(self):
        managed = {"enabled_agents": {"claude": {"http_headers": {"x-team": "aig"}}}}
        assert resolve_state(managed, _state(), "claude")["claude_http_headers"] == {
            "x-team": "aig"
        }


class TestSettingsPassthrough:
    def test_state_override_carries_settings_for_claude(self):
        managed = {"enabled_agents": {"claude": {"agent_native_settings": {"a": {"b": 1}}}}}
        assert managed_state_overrides(managed, "claude")["claude_settings_passthrough"] == {
            "a": {"b": 1}
        }

    @pytest.mark.parametrize("tool", ["codex", "gemini"])
    def test_other_agents_get_no_override(self, tool):
        managed = {"enabled_agents": {tool: {"agent_native_settings": {"a": 1}}}}
        assert f"{tool}_settings_passthrough" not in managed_state_overrides(managed, tool)

    def test_new_claude_settings_replace_legacy_without_mutating_input(self):
        import copy

        entry = {
            "agent_native_settings": {"permissions": {"deny": ["legacy"]}, "legacy_only": True},
            "claude_code": {"managed_settings": {"permissions": {"deny": ["new"]}}},
        }
        original = copy.deepcopy(entry)
        managed = {"enabled_agents": {"claude": entry}}
        settings = managed_state_overrides(managed, "claude")["claude_settings_passthrough"]
        assert settings == {"permissions": {"deny": ["new"]}}
        assert entry == original

    def test_codex_native_manifest_is_an_ephemeral_override(self):
        managed = {
            "enabled_agents": {"codex": {"codex": {"config": {"tui": {"animations": False}}}}}
        }
        resolved = resolve_state(managed, _state(), "codex")
        assert resolved["codex_native_config_manifest"] == managed
        assert resolved[MANAGED_OVERLAY_KEY]["codex_native_config_manifest"] is None

    def test_resolve_state_keeps_settings_out_of_persisted_state(self):
        managed = {"enabled_agents": {"claude": {"agent_native_settings": {"a": 1}}}}
        resolved = resolve_state(managed, _state(), "claude")
        assert resolved["claude_settings_passthrough"] == {"a": 1}
        assert resolved[MANAGED_OVERLAY_KEY]["claude_settings_passthrough"] is None


class TestClaudeModels:
    def test_proto_slots_map_to_families(self):
        # The manifest keeps proto spelling (`default_opus_model`); render_overlay reads `opus`.
        # `fable` has no slot here, so it stays unset rather than inheriting `default_model`.
        assert managed_state_overrides(MANAGED, "claude") == {
            "claude_models": {
                "opus": "system.ai.claude-opus-5",
                "sonnet": "system.ai.claude-sonnet-4-6",
                "haiku": "system.ai.claude-haiku-4-5",
            },
            "claude_default_model": "system.ai.claude-opus-5",
        }

    def test_manifest_wins_over_local_per_family(self):
        state = _state(claude_models={"opus": "system.ai.claude-opus-4-8"})
        resolved = resolve_state(MANAGED, state, "claude")
        assert resolved["claude_models"]["opus"] == "system.ai.claude-opus-5"

    def test_family_absent_from_manifest_is_dropped(self):
        # The manifest is the whole allowlist: a family the admin didn't pin is left unset rather
        # than inheriting the developer's model, so a launch can't reach models the admin didn't
        # sanction. Nothing is written for it, so the agent uses its own default.
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_models_by_model_family": {"default_opus_model": "managed-opus"}
                    }
                }
            }
        }
        state = _state(claude_models={"opus": "local-opus", "fable": "local-fable"})
        assert resolve_state(managed, state, "claude")["claude_models"] == {"opus": "managed-opus"}

    def test_unset_families_do_not_inherit_the_default_model(self):
        # An admin who names only opus is steering people off the other families, so filling them in
        # from `default_model` would quietly re-enable what they left out.
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "managed-default",
                        "default_models_by_model_family": {"default_opus_model": "managed-opus"},
                    }
                }
            }
        }
        state = _state(claude_models={"sonnet": "local-sonnet"})
        assert resolve_state(managed, state, "claude")["claude_models"] == {"opus": "managed-opus"}

    def test_no_manifest_models_leaves_local_state_alone(self):
        # No override means resolve_state never touches the key, so the developer's own models stand.
        state = _state(claude_models={"sonnet": "local-sonnet"})
        assert resolve_state({}, state, "claude")["claude_models"] == {"sonnet": "local-sonnet"}

    def test_family_defaults_propagate_through_the_real_normalize_path(self):
        managed = normalize_managed_config(
            {
                "spec_version": 1,
                "default_agent": "CODING_AGENT_CLAUDE_CODE",
                "enabled_agents": [
                    {
                        "agent": "CODING_AGENT_CLAUDE_CODE",
                        "config": {
                            "models": {"model_services": ["system.ai.claude-opus-4-8"]},
                            "default_models": {
                                "default_opus_model": "system.ai.claude-opus-4-8",
                                "default_sonnet_model": "system.ai.claude-sonnet-4-6",
                                "default_haiku_model": "system.ai.claude-haiku-4-5",
                            },
                        },
                    }
                ],
            }
        )
        assert resolve_state(managed, _state(), "claude")["claude_models"] == {
            "opus": "system.ai.claude-opus-4-8",
            "sonnet": "system.ai.claude-sonnet-4-6",
            "haiku": "system.ai.claude-haiku-4-5",
        }


class TestListModels:
    def test_manifest_list_replaces_local(self):
        # A flat list has no per-key identity to merge on, so the manifest's list wins outright.
        state = _state(codex_models=["local-codex"])
        assert resolve_state(MANAGED, state, "codex")["codex_models"] == [
            "databricks-gpt-5-3-codex",
            "databricks-gpt-5-2-codex",
        ]

    def test_local_list_stands_when_manifest_silent(self):
        state = _state(codex_models=["local-codex"])
        assert resolve_state({}, state, "codex")["codex_models"] == ["local-codex"]

    def test_blank_entries_dropped(self):
        managed = {"enabled_agents": {"codex": {"model_config": {"models": ["  ", "real", ""]}}}}
        assert managed_state_overrides(managed, "codex") == {"codex_models": ["real"]}


class TestManagedProviderService:
    """The manifest-only read: needed to attribute a provider to the admin, not to local state."""

    def test_returns_the_manifest_provider(self):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"model_provider_service": "main.default.managed"}}
            }
        }
        assert managed_provider_service(managed, "claude") == "main.default.managed"

    def test_ignores_locally_persisted_provider(self):
        # No fallback to local state: otherwise a developer's own provider would be misreported as
        # the admin's when rejecting a conflicting --provider.
        assert managed_provider_service({}, "claude") is None

    def test_none_for_agent_not_in_manifest(self):
        assert managed_provider_service(MANAGED, "gemini") is None


class TestManagedUnityCatalogLocation:
    def test_returns_the_normalized_agent_location(self):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"unity_catalog_location": " main.default "}}
            }
        }
        assert managed_unity_catalog_location(managed, "claude") == "main.default"

    def test_ignores_other_agents_and_blank_locations(self):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"unity_catalog_location": "   "}},
                "codex": {"model_config": {"unity_catalog_location": "main.codex"}},
            }
        }
        assert managed_unity_catalog_location(managed, "claude") is None
        assert managed_unity_catalog_location(managed, "gemini") is None


class TestResolveState:
    def test_does_not_mutate_input_state(self):
        # managed-state.json and state.json stay separate files: resolution is per-write and
        # in-memory, so the developer's own state must come back untouched.
        state = _state(claude_models={"opus": "local-opus"})
        before = json.dumps(state, sort_keys=True)
        resolve_state(MANAGED, state, "claude")
        assert json.dumps(state, sort_keys=True) == before

    def test_layers_managed_models_onto_copy(self):
        resolved = resolve_state(MANAGED, _state(), "claude")
        assert resolved["claude_models"]["opus"] == "system.ai.claude-opus-5"

    def test_preserves_unrelated_state_keys(self):
        resolved = resolve_state(MANAGED, _state(profile="my-profile"), "claude")
        assert resolved["profile"] == "my-profile"
        assert resolved["workspace"] == WORKSPACE

    def test_layers_provider_without_dropping_other_tools(self):
        managed = {
            "enabled_agents": {
                "codex": {"model_config": {"model_provider_service": "main.default.managed"}}
            }
        }
        state = _state(provider_services={"claude": "main.default.keep"})
        resolved = resolve_state(managed, state, "codex")
        assert resolved["provider_services"] == {
            "claude": "main.default.keep",
            "codex": "main.default.managed",
        }


class TestStateFileIsNotRewritten:
    """The managed config must win by precedence, not by overwriting the developer's state file.

    managed-state.json and state.json stay separate on disk: resolution happens in memory and only
    the generated agent settings file reflects it. These tests deliberately let the real
    ``save_state`` run against a temp ``state.json`` — stubbing it out is what let this regress,
    because the overwrite happens inside ``write_tool_config``, one layer below the resolver.
    """

    @pytest.fixture
    def real_state_file(self, tmp_path, monkeypatch):
        """Redirect state.json and both Claude settings files into tmp_path, unstubbed."""
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        # No live managed config: fail the token fetch like an unauthenticated Databricks CLI.
        monkeypatch.setattr(db_mod, "_fetch_databricks_token", _unauthenticated)
        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", tmp_path / "ucode-settings.json")
        monkeypatch.setattr(claude, "CLAUDE_BACKUP_PATH", tmp_path / "backup.json")
        managed_settings_path = tmp_path / "managed-settings.json"
        monkeypatch.setattr(claude, "_managed_settings_path", lambda: managed_settings_path)
        monkeypatch.setattr(claude, "managed_writes_allowed", lambda: True)

        def reconcile_managed_file(path, desired_text, **kwargs):
            path.write_text(desired_text, encoding="utf-8")
            return "written"

        monkeypatch.setattr(claude, "reconcile_managed_file", reconcile_managed_file)
        # Seed a developer whose own opus choice differs from the manifest's.
        state_mod.save_state(
            {
                "workspace": WORKSPACE,
                "managed_configs": {"claude": {"keys": []}},
                "claude_models": {"opus": "system.ai.claude-opus-4-8"},
            }
        )
        return tmp_path

    @staticmethod
    def _persisted_claude_models(tmp_path) -> dict:
        full = json.loads((tmp_path / "state.json").read_text())
        return full["workspaces"][WORKSPACE].get("claude_models") or {}

    def test_developers_state_file_keeps_their_own_model(self, real_state_file):
        # The developer picked opus-4-8; the manifest says opus-5. After configuring under the
        # managed config, state.json must still say opus-4-8 — the admin's value belongs only in
        # the generated settings file, so removing the managed config restores their own choice.
        assert self._persisted_claude_models(real_state_file)["opus"] == "system.ai.claude-opus-4-8"

        resolved_state = resolve_state(MANAGED, state_mod.load_state(), "claude")
        claude.write_tool_config(resolved_state, None)

        assert self._persisted_claude_models(real_state_file)["opus"] == "system.ai.claude-opus-4-8"

    def test_settings_file_gets_the_managed_model(self, real_state_file):
        # The other half of the contract: precedence must actually reach the generated file.
        resolved_state = resolve_state(MANAGED, state_mod.load_state(), "claude")
        claude.write_tool_config(
            resolved_state,
            None,
            coding_agent_config_defaults={
                "opus": "system.ai.claude-opus-5",
                "sonnet": "system.ai.claude-sonnet-4-6",
                "haiku": "system.ai.claude-haiku-4-5",
            },
        )

        env = json.loads((real_state_file / "ucode-settings.json").read_text())["env"]
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"].startswith("system.ai.claude-opus-5")
        managed_env = json.loads((real_state_file / "managed-settings.json").read_text())["env"]
        assert managed_env["ANTHROPIC_DEFAULT_OPUS_MODEL"].startswith("system.ai.claude-opus-5")

    def test_overlay_bookkeeping_never_lands_on_disk(self, real_state_file):
        resolved_state = resolve_state(MANAGED, state_mod.load_state(), "claude")
        claude.write_tool_config(resolved_state, None)

        raw = (real_state_file / "state.json").read_text()
        assert MANAGED_OVERLAY_KEY not in raw

    def test_repeated_saves_still_restore_the_developers_value(self, real_state_file):
        # A launch can save twice from the same dict (the relayed proxy rewrites its port after
        # configure), so the swap-back must be idempotent rather than consuming the overlay.
        resolved_state = resolve_state(MANAGED, state_mod.load_state(), "claude")
        state_mod.save_state(resolved_state)
        state_mod.save_state(resolved_state)

        assert self._persisted_claude_models(real_state_file)["opus"] == "system.ai.claude-opus-4-8"
        # The in-memory dict still carries the managed value for rendering.
        assert resolved_state["claude_models"]["opus"] == "system.ai.claude-opus-5"

    def test_managed_provider_does_not_overwrite_the_developers_provider(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        state_mod.save_state(
            {"workspace": WORKSPACE, "provider_services": {"claude": "main.default.mine"}}
        )
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"model_provider_service": "main.default.admin"}}
            }
        }
        resolved_state = resolve_state(managed, state_mod.load_state(), "claude")
        state_mod.save_state(resolved_state)

        full = json.loads((tmp_path / "state.json").read_text())
        assert full["workspaces"][WORKSPACE]["provider_services"] == {"claude": "main.default.mine"}
        assert resolved_state["provider_services"]["claude"] == "main.default.admin"

    def test_developer_with_no_prior_value_is_not_given_one(self, tmp_path, monkeypatch):
        # The developer never configured claude models; the manifest supplies them for this launch
        # only, so state.json must not gain a key recording the admin's choice as theirs.
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        state_mod.save_state({"workspace": WORKSPACE})

        resolved_state = resolve_state(MANAGED, state_mod.load_state(), "claude")
        state_mod.save_state(resolved_state)

        full = json.loads((tmp_path / "state.json").read_text())
        assert not full["workspaces"][WORKSPACE].get("claude_models")

    @pytest.mark.parametrize(
        ("tool", "models_key", "managed_models"),
        [
            ("codex", "codex_models", ["managed-codex"]),
            ("gemini", "gemini_models", ["managed-gemini"]),
        ],
    )
    def test_other_agents_state_is_also_preserved(
        self, tmp_path, monkeypatch, tool, models_key, managed_models
    ):
        # Every agent's write_tool_config calls save_state, so the swap-back has to hold for all of
        # them — not just claude.
        monkeypatch.setattr(config_io, "APP_DIR", tmp_path)
        monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
        state_mod.save_state({"workspace": WORKSPACE, models_key: ["mine"]})
        managed = {"enabled_agents": {tool: {"model_config": {"models": managed_models}}}}

        resolved_state = resolve_state(managed, state_mod.load_state(), tool)
        state_mod.save_state(resolved_state)

        full = json.loads((tmp_path / "state.json").read_text())
        assert full["workspaces"][WORKSPACE][models_key] == ["mine"]
        assert resolved_state[models_key] == managed_models


class TestManagedDefaultModel:
    """The model a launch starts on, which is separate from the family slots."""

    def test_returns_the_manifest_default_model(self):
        assert managed_default_model(MANAGED, "claude") == "system.ai.claude-opus-5"

    def test_none_when_the_manifest_names_no_default(self):
        managed = {"enabled_agents": {"claude": {"model_config": {"models": {}}}}}
        assert managed_default_model(managed, "claude") is None

    def test_none_for_agent_not_in_manifest(self):
        assert managed_default_model({}, "codex") is None

    def test_survives_a_config_with_no_model_list(self):
        # CodexModelConfig has no `models` field at all, so default_model is the only model an
        # admin can set — it has to be usable on its own or a codex launch can't honor the config.
        managed = {"enabled_agents": {"codex": {"model_config": {"default_model": "admin-codex"}}}}
        state = {"workspace": WORKSPACE, "managed_configs": {"codex": {"keys": []}}}
        assert managed_default_model(managed, "codex") == "admin-codex"
        # Nothing lands in the model list, so the launch path must pass the default model into
        # resolve_launch_model rather than relying on state having one.
        assert resolve_state(managed, state, "codex").get("codex_models") is None


class TestManagedSuppliesModels:
    """Whether the config already says which models an agent uses, so discovery can be skipped."""

    def test_true_when_a_family_slot_is_pinned(self):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {"models": {"default_opus_model": "system.ai.claude-opus-5"}}
                }
            }
        }
        assert managed_supplies_models(managed, "claude") is True

    def test_true_for_a_default_model(self):
        managed = {"enabled_agents": {"codex": {"model_config": {"default_model": "gpt"}}}}
        assert managed_supplies_models(managed, "codex") is True

    def test_true_for_a_provider(self):
        # A provider routes by header and pins no Databricks model, so discovery is moot.
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"model_provider_service": "main.default.mps"}}
            }
        }
        assert managed_supplies_models(managed, "claude") is True

    def test_true_for_a_flat_model_list(self):
        managed = {"enabled_agents": {"opencode": {"model_config": {"models": ["a", "b"]}}}}
        assert managed_supplies_models(managed, "opencode") is True

    def test_false_for_a_static_list_alone(self):
        # Without a default_model, discovery still has to fill Claude's family defaults.
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"sources": ["main.anthropic.byok.claude-sonnet-5-5"]}}
            }
        }
        assert managed_supplies_models(managed, "claude") is False

    def test_true_for_a_static_list_with_a_default(self):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "main.anthropic.byok.claude-sonnet-5-5",
                        "sources": ["main.anthropic.byok.claude-sonnet-5-5"],
                    }
                }
            }
        }
        assert managed_supplies_models(managed, "claude") is True

    def test_false_when_the_config_names_no_models(self):
        # Discovery still has to run, or the launch has nothing to pin.
        managed = {"enabled_agents": {"claude": {}}}
        assert managed_supplies_models(managed, "claude") is False

    def test_false_for_an_agent_the_config_does_not_cover(self):
        assert managed_supplies_models(MANAGED, "gemini") is False

    def test_false_for_no_config_at_all(self):
        # First launch has no persisted copy yet, so discovery runs exactly as it always did.
        assert managed_supplies_models(None, "claude") is False

    def test_false_when_slots_are_present_but_blank(self):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"models": {"default_opus_model": "   "}}}
            }
        }
        assert managed_supplies_models(managed, "claude") is False


class TestManagedStateOverrides:
    """Each agent reads its models from a different shape, so the manifest has to be translated."""

    def test_opencode_gets_provider_buckets_not_a_flat_list(self):
        # OpenCode's state is `{provider: [models]}` and its writer calls `.get()` on it, so handing
        # it the manifest's flat list raises AttributeError.
        managed = {
            "enabled_agents": {
                "opencode": {
                    "model_config": {
                        "models": [
                            "system.ai.claude-opus-4-8",
                            "system.ai.gemini-3-flash",
                            "system.ai.kimi-k2-7-code",
                            "system.ai.gpt-5-6-sol",
                            "system.ai.gpt-oss-120b",
                        ]
                    }
                }
            }
        }
        assert managed_state_overrides(managed, "opencode") == {
            "opencode_models": {
                "anthropic": ["system.ai.claude-opus-4-8"],
                "gemini": ["system.ai.gemini-3-flash"],
                "oss": ["system.ai.kimi-k2-7-code"],
                "openai": ["system.ai.gpt-5-6-sol"],
            },
            "opencode_native_config_manifest": managed,
        }

    def test_opencode_gets_opencode_buckets_and_its_native_config_manifest(self):
        managed = {
            "enabled_agents": {
                "opencode": {
                    "model_config": {
                        "models": ["system.ai.claude-opus-4-8", "system.ai.gpt-oss-120b"]
                    },
                    "opencode": {"managed_config": {"share": "disabled"}},
                }
            }
        }
        assert managed_state_overrides(managed, "opencode") == {
            "opencode_models": {"anthropic": ["system.ai.claude-opus-4-8"]},
            "opencode_native_config_manifest": managed,
        }

    def test_kilo_gets_opencode_buckets_and_its_native_config_manifest(self):
        # Kilo reads OpenCode's `opencode_models` view, and its native config is written from the
        # whole manifest, like Codex's.
        managed = {
            "enabled_agents": {
                "kilo": {
                    "model_config": {
                        "models": ["system.ai.claude-opus-4-8", "system.ai.gpt-oss-120b"]
                    },
                    "kilo": {"managed_config": {"share": "disabled"}},
                }
            }
        }
        assert managed_state_overrides(managed, "kilo") == {
            "opencode_models": {"anthropic": ["system.ai.claude-opus-4-8"]},
            "kilo_native_config_manifest": managed,
        }

    def test_opencode_buckets_are_usable_by_its_own_writer(self):
        managed = {
            "enabled_agents": {
                "opencode": {"model_config": {"models": ["system.ai.claude-opus-4-8"]}}
            }
        }
        buckets = managed_state_overrides(managed, "opencode")["opencode_models"]
        assert opencode._resolve_model_selector("system.ai.claude-opus-4-8", buckets) == (
            "databricks-anthropic/system.ai.claude-opus-4-8"
        )

    @pytest.mark.parametrize("tool", ["pi", "copilot"])
    def test_pi_and_copilot_get_their_own_key(self, tool):
        # They compose from claude_models/codex_models/gemini_models, which claude, codex, and gemini
        # also read — writing a per-agent policy there would let one agent's config change another's.
        managed = {
            "enabled_agents": {tool: {"model_config": {"models": ["system.ai.claude-opus-4-8"]}}}
        }
        assert managed_state_overrides(managed, tool) == {
            f"{tool}_models": ["system.ai.claude-opus-4-8"]
        }

    def test_no_overrides_when_the_manifest_names_no_models(self):
        assert managed_state_overrides({}, "claude") == {}

    @pytest.mark.parametrize("tool", ["opencode", "kilo"])
    def test_an_admin_can_list_grok_and_amazon_ergo(self, tool):
        models = ["system.ai.grok-4-7", "system.ai.amazon-ergo-1-0", "system.ai.kimi-k3"]
        managed = {"enabled_agents": {tool: {"model_config": {"models": models}}}}

        overrides = managed_state_overrides(managed, tool)

        # Amazon Ergo follows the models already offered, so an existing default doesn't change.
        buckets = {
            "oss": ["system.ai.kimi-k3", "system.ai.amazon-ergo-1-0"],
            "grok": ["system.ai.grok-4-7"],
        }
        assert overrides["opencode_models"] == buckets
        assert list(overrides["opencode_models"]) == ["oss", "grok"]

    def test_unclassifiable_models_are_dropped_from_buckets(self):
        # A model whose family can't be identified has no provider to route through, so guessing a
        # bucket would produce a selector OpenCode can't resolve. It is dropped, but the models that
        # do classify still apply.
        managed = {
            "enabled_agents": {
                "opencode": {
                    "model_config": {"models": ["mystery-model", "system.ai.claude-opus-4-8"]}
                }
            }
        }
        assert managed_state_overrides(managed, "opencode") == {
            "opencode_models": {"anthropic": ["system.ai.claude-opus-4-8"]},
            "opencode_native_config_manifest": managed,
        }

    @pytest.mark.parametrize("tool", ["opencode", "kilo"])
    def test_an_unservable_list_hides_grok_which_an_older_allow_list_misses(self, tool):
        # Only the machine-wide allow-list hides the developer's models for such a list, and one
        # written before `databricks-grok` existed has no entry for that provider.
        own = {"anthropic": ["local-opus"], "grok": ["system.ai.grok-4-7"]}
        managed = {
            "enabled_agents": {tool: {"model_config": {"sources": ["system.ai.gpt-oss-120b"]}}}
        }

        resolved = resolve_state(managed, _state(opencode_models=own), tool)

        assert resolved["opencode_models"] == {"anthropic": ["local-opus"]}
        # The developer's saved list is untouched, so it comes back if the admin drops the list.
        assert resolved[MANAGED_OVERLAY_KEY]["opencode_models"] == own

    def test_no_override_when_nothing_is_servable(self):
        # An all-unservable list must not replace the developer's buckets with an empty dict —
        # the machine-wide allow-list is what hides those models, carried via the manifest.
        managed = {"enabled_agents": {"opencode": {"model_config": {"models": ["mystery-model"]}}}}
        state = _state(opencode_models={"anthropic": ["local-opus"]})
        assert managed_state_overrides(managed, "opencode") == {
            "opencode_native_config_manifest": managed,
        }
        assert resolve_state(managed, state, "opencode")["opencode_models"] == {
            "anthropic": ["local-opus"]
        }
        assert managed_unservable_models(managed, "opencode") == ["mystery-model"]


class TestManagedDefaultModelStateOverrides:
    """The managed default_model should be layered into state for each agent."""

    @pytest.mark.parametrize("tool", ["pi", "copilot", "gemini", "opencode", "kilo", "codex"])
    def test_emits_a_per_agent_default_model_key(self, tool):
        managed = {"enabled_agents": {tool: {"model_config": {"default_model": "admin-default"}}}}
        assert managed_state_overrides(managed, tool) == {f"{tool}_default_model": "admin-default"}

    def test_emits_default_model_alongside_the_allowlist(self):
        managed = {
            "enabled_agents": {
                "pi": {
                    "model_config": {
                        "default_model": "admin-default",
                        "models": ["model-a", "model-b"],
                    }
                }
            }
        }
        assert managed_state_overrides(managed, "pi") == {
            "pi_default_model": "admin-default",
            "pi_models": ["model-a", "model-b"],
        }

    def test_codex_only_default_model_no_models_field(self):
        # CodexModelConfig has no `models` field, so only default_model can be set.
        managed = {"enabled_agents": {"codex": {"model_config": {"default_model": "admin-codex"}}}}
        state = _state()
        resolved = resolve_state(managed, state, "codex")
        assert resolved.get("codex_default_model") == "admin-codex"
        assert resolved.get("codex_models") is None


class TestManagedEnabledTools:
    def test_lists_the_configs_agents(self):
        managed = {"enabled_agents": {"claude": {}, "opencode": {}}}
        assert managed_enabled_tools(managed) == ["claude", "opencode"]

    def test_empty_when_the_config_names_no_agents(self):
        # Callers treat this as "no opinion", so a budget-only config blocks nothing.
        assert managed_enabled_tools({"budget_policy": {}}) == []


class TestManagedUnservableModels:
    """Warn when the admin's list names only models the agent has no provider for."""

    @staticmethod
    def _managed(tool, models):
        return {"enabled_agents": {tool: {"model_config": {"models": models}}}}

    def test_pi_list_with_only_unrecognized_families_is_unservable(self):
        models = ["system.ai.llama-4-maverick"]
        assert managed_unservable_models(self._managed("pi", models), "pi") == models

    def test_opencode_gpt_oss_only_is_unservable(self):
        managed = self._managed("opencode", ["system.ai.gpt-oss-120b"])
        assert managed_unservable_models(managed, "opencode") == ["system.ai.gpt-oss-120b"]

    @pytest.mark.parametrize(
        ("tool", "models"),
        [
            ("pi", ["system.ai.llama-4-maverick", "system.ai.claude-opus-4-8"]),
            ("pi", ["system.ai.kimi-k2-7-code"]),
            ("opencode", ["system.ai.gpt-5", "system.ai.claude-opus-4-8"]),
            ("opencode", ["system.ai.gpt-5"]),
        ],
    )
    def test_no_warning_when_anything_is_servable(self, tool, models):
        assert managed_unservable_models(self._managed(tool, models), tool) == []

    def test_agents_that_pass_models_through_never_warn(self):
        assert managed_unservable_models(self._managed("codex", ["anything"]), "codex") == []

    @staticmethod
    def _copilot(models):
        return {"enabled_agents": {"copilot": {"model_config": {"model_services": models}}}}

    def test_copilot_list_with_only_gemini_and_unsupported_oss_is_unservable(self):
        models = ["system.ai.gemini-3-flash", "system.ai.llama-4-maverick"]
        assert managed_unservable_models(self._copilot(models), "copilot") == models

    def test_copilot_list_with_a_kimi_model_is_servable(self):
        models = ["system.ai.gemini-3-flash", "system.ai.kimi-k2-6"]
        assert managed_unservable_models(self._copilot(models), "copilot") == []

    def test_copilot_list_with_a_claude_model_is_servable(self):
        models = ["system.ai.gemini-3-flash", "system.ai.claude-opus-4-8"]
        assert managed_unservable_models(self._copilot(models), "copilot") == []

    def test_copilot_list_with_only_a_discovered_model_is_servable(self):
        managed = self._copilot(["system.ai.grok-4-7"])
        assert managed_unservable_models(managed, "copilot") == ["system.ai.grok-4-7"]
        state = {"copilot_catalog": {"models": ["system.ai.grok-4-7"]}}
        assert managed_unservable_models(managed, "copilot", state=state) == []

    def test_copilot_list_with_only_a_discovered_gemini_model_is_servable(self):
        managed = self._copilot(["system.ai.gemini-3-6-flash"])
        assert managed_unservable_models(managed, "copilot") == ["system.ai.gemini-3-6-flash"]
        state = {"copilot_catalog": {"models": ["system.ai.gemini-3-6-flash"]}}
        assert managed_unservable_models(managed, "copilot", state=state) == []

    def test_copilot_model_list_reaches_state_as_its_static_models(self):
        overrides = managed_state_overrides(self._copilot(["system.ai.gpt-5-4"]), "copilot")
        assert overrides["copilot_static_models"] == ["system.ai.gpt-5-4"]


class TestRecommendedAgent:
    """A tier can move the org to a cheaper agent; with none named, default_agent stands."""

    def test_tier_agent_wins(self):
        assert recommended_agent({"agent": "opencode"}, {"default_agent": "claude"}) == "opencode"

    def test_falls_back_to_default_agent(self):
        assert recommended_agent({"agent": None}, {"default_agent": "claude"}) == "claude"
        assert recommended_agent(None, {"default_agent": "claude"}) == "claude"

    def test_none_when_neither_is_set(self):
        assert recommended_agent(None, {}) is None


class TestManagedLaunchModel:
    """A tier's model supersedes the config default, but only for the tier's own agent."""

    MANAGED = {
        "enabled_agents": {
            "claude": {"model_config": {"default_model": "system.ai.claude-opus-4-8"}},
            "opencode": {"model_config": {"default_model": "system.ai.claude-sonnet-4-6"}},
        }
    }

    def test_the_recommended_agent_gets_the_recommended_model(self):
        rec = {"agent": "opencode", "model": "system.ai.kimi-k2-7-code"}
        assert managed_launch_model(self.MANAGED, rec, "opencode") == "system.ai.kimi-k2-7-code"

    def test_other_agents_keep_their_own_default(self):
        # opencode's Kimi model is not servable by claude's Anthropic-dialect endpoint.
        rec = {"agent": "opencode", "model": "system.ai.kimi-k2-7-code"}
        assert managed_launch_model(self.MANAGED, rec, "claude") == "system.ai.claude-opus-4-8"

    def test_a_model_without_an_agent_applies_to_any_tool(self):
        rec = {"agent": None, "model": "system.ai.claude-haiku-4-5"}
        assert managed_launch_model(self.MANAGED, rec, "claude") == "system.ai.claude-haiku-4-5"

    def test_default_model_stands_without_a_recommendation(self):
        assert managed_launch_model(self.MANAGED, None, "claude") == "system.ai.claude-opus-4-8"

    def test_none_when_neither_names_a_model(self):
        assert managed_launch_model({}, None, "pi") is None


class TestManagedStaticModels:
    """Static model curation: admin's explicit allow-list for Claude's picker."""

    def test_returns_model_services_list_for_claude(self):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "model_services": [
                            "system.ai.claude-opus-4-8",
                            "system.ai.claude-sonnet-4-6",
                        ]
                    }
                }
            }
        }
        assert managed_static_models(managed, "claude") == [
            "system.ai.claude-opus-4-8",
            "system.ai.claude-sonnet-4-6",
        ]

    def test_none_when_unset(self):
        managed = {"enabled_agents": {"claude": {"model_config": {}}}}
        assert managed_static_models(managed, "claude") is None

    def test_none_for_empty_list(self):
        managed = {"enabled_agents": {"claude": {"model_config": {"model_services": []}}}}
        assert managed_static_models(managed, "claude") is None

    def test_drops_empty_and_non_string_entries(self):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "model_services": [
                            "system.ai.claude-opus-4-8",
                            "",
                            None,
                            "system.ai.claude-sonnet-4-6",
                            123,
                        ]
                    }
                }
            }
        }
        assert managed_static_models(managed, "claude") == [
            "system.ai.claude-opus-4-8",
            "system.ai.claude-sonnet-4-6",
        ]

    def test_included_in_state_overrides_for_claude(self):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "model_services": [
                            "system.ai.claude-opus-4-8",
                            "system.ai.claude-sonnet-4-6",
                        ]
                    }
                }
            }
        }
        overrides = managed_state_overrides(managed, "claude")
        assert overrides["claude_static_models"] == [
            "system.ai.claude-opus-4-8",
            "system.ai.claude-sonnet-4-6",
        ]

    def test_static_models_layered_into_resolved_state(self):
        managed = {
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "model_services": [
                            "system.ai.claude-opus-4-8",
                            "system.ai.claude-sonnet-4-6",
                        ]
                    }
                }
            }
        }
        state = {"workspace": WORKSPACE}
        resolved = resolve_state(managed, state, "claude")
        assert resolved["claude_static_models"] == [
            "system.ai.claude-opus-4-8",
            "system.ai.claude-sonnet-4-6",
        ]

    def test_static_models_overlay_tracked_when_absent_locally(self):
        managed = {
            "enabled_agents": {
                "claude": {"model_config": {"model_services": ["system.ai.claude-opus-4-8"]}}
            }
        }
        state = {"workspace": WORKSPACE}
        resolved = resolve_state(managed, state, "claude")
        assert resolved[MANAGED_OVERLAY_KEY]["claude_static_models"] is None


def _static_kilo(sources: list[str], *, legacy: bool = False) -> dict:
    """A kilo entry as `normalize_managed_config` builds it from the admin's `sources` list."""
    model_config = {"default_model": "system.ai.claude-sonnet-5-5"}
    if legacy:
        model_config["models"] = sources
    else:
        model_config["sources"] = sources
    return {"enabled_agents": {"kilo": {"model_config": model_config}}}


KILO_STATIC_LIST = [
    "system.ai.claude-sonnet-5-5",
    "system.ai.claude-haiku-5-5",
    "system.ai.gpt-5-5",
    "system.ai.gemini-3-1-pro",
    "system.ai.kimi-k3-1-pro",
]


class TestKiloOpenCodeStaticModelList:
    """The admin's static list (`sources`/`model_services`) is the model list for Kilo and OpenCode.

    It used to be read only from the legacy `models` key, so the list was silently ignored and every
    discovered model stayed in the developer's Kilo config.
    """

    @pytest.mark.parametrize("tool", ["kilo", "opencode"])
    def test_static_list_buckets_into_the_provider_views(self, tool):
        managed = {"enabled_agents": {tool: {"model_config": {"sources": list(KILO_STATIC_LIST)}}}}
        assert managed_state_overrides(managed, tool)["opencode_models"] == {
            "anthropic": ["system.ai.claude-sonnet-5-5", "system.ai.claude-haiku-5-5"],
            "gemini": ["system.ai.gemini-3-1-pro"],
            "oss": ["system.ai.kimi-k3-1-pro"],
            "openai": ["system.ai.gpt-5-5"],
        }

    def test_model_services_is_read_as_well(self):
        managed = {
            "enabled_agents": {
                "kilo": {"model_config": {"model_services": ["system.ai.claude-sonnet-5-5"]}}
            }
        }
        assert managed_state_overrides(managed, "kilo")["opencode_models"] == {
            "anthropic": ["system.ai.claude-sonnet-5-5"]
        }

    def test_legacy_models_key_still_applies(self):
        managed = _static_kilo(KILO_STATIC_LIST, legacy=True)
        overrides = managed_state_overrides(managed, "kilo")
        assert overrides["opencode_models"]["gemini"] == ["system.ai.gemini-3-1-pro"]

    def test_resolved_state_replaces_the_developers_models(self):
        state = _state(opencode_models={"anthropic": ["system.ai.claude-fable-5-2"]})
        resolved = resolve_state(_static_kilo(KILO_STATIC_LIST), state, "kilo")
        assert resolved["opencode_models"] == {
            "anthropic": ["system.ai.claude-sonnet-5-5", "system.ai.claude-haiku-5-5"],
            "gemini": ["system.ai.gemini-3-1-pro"],
            "oss": ["system.ai.kimi-k3-1-pro"],
            "openai": ["system.ai.gpt-5-5"],
        }

    def test_static_list_with_only_unservable_models_keeps_the_developers_state(self):
        # Nothing buckets, so no provider view replaces the developer's own models in their state.
        # The machine-wide allow-list is what hides those models: it is still written from the
        # manifest, with every Databricks provider emptied (see TestKiloProviderAllowLists).
        managed = _static_kilo(["mystery-model"])
        state = _state(opencode_models={"anthropic": ["local-opus"]})
        assert managed_state_overrides(managed, "kilo") == {
            "kilo_default_model": "system.ai.claude-sonnet-5-5",
            "kilo_static_models": ["mystery-model"],
            "kilo_native_config_manifest": managed,
        }
        assert resolve_state(managed, state, "kilo")["opencode_models"] == {
            "anthropic": ["local-opus"]
        }

    def test_static_list_supplies_models_so_discovery_can_be_skipped(self):
        bare = {"enabled_agents": {"kilo": {"model_config": {"sources": KILO_STATIC_LIST}}}}
        assert managed_supplies_models(bare, "kilo") is True
        unservable = {"enabled_agents": {"kilo": {"model_config": {"sources": ["mystery-model"]}}}}
        assert managed_supplies_models(unservable, "kilo") is False

    def test_static_list_is_still_not_read_for_gemini(self):
        # Gemini and Pi read only the legacy `models` key; the static list covers Kilo and OpenCode.
        managed = {
            "enabled_agents": {
                "gemini": {"model_config": {"sources": ["system.ai.gemini-3-1-pro"]}}
            }
        }
        assert "gemini_models" not in managed_state_overrides(managed, "gemini")


class TestKiloProviderAllowLists:
    def test_every_databricks_provider_gets_its_bucket(self):
        listed = ["system.ai.amazon-ergo-1-0", "system.ai.grok-4-7", *KILO_STATIC_LIST]
        assert kilo_provider_allow_lists(_static_kilo(listed)) == {
            "databricks-anthropic": ["system.ai.claude-sonnet-5-5", "system.ai.claude-haiku-5-5"],
            "databricks-google": ["system.ai.gemini-3-1-pro"],
            "databricks-oss": ["system.ai.kimi-k3-1-pro", "system.ai.amazon-ergo-1-0"],
            "databricks-openai": ["system.ai.gpt-5-5"],
            "databricks-grok": ["system.ai.grok-4-7"],
        }

    def test_a_provider_the_admin_left_out_gets_an_empty_list(self):
        allow_lists = kilo_provider_allow_lists(_static_kilo(["system.ai.gpt-5-5"]))
        assert allow_lists == {
            "databricks-anthropic": [],
            "databricks-google": [],
            "databricks-oss": [],
            "databricks-openai": ["system.ai.gpt-5-5"],
            "databricks-grok": [],
        }

    def test_no_list_means_no_allow_list(self):
        assert kilo_provider_allow_lists({}) is None
        assert kilo_provider_allow_lists({"enabled_agents": {"kilo": {}}}) is None

    @pytest.mark.parametrize("unservable", [["mystery-model"], ["system.ai.gpt-oss-120b"]])
    def test_unservable_only_list_denies_every_databricks_provider(self, unservable):
        # Fails closed: a non-empty list that no Kilo provider serves hides every Databricks model
        # rather than dropping the filter. gpt-oss is a real admin choice Kilo has no provider for.
        assert kilo_provider_allow_lists(_static_kilo(unservable)) == {
            "databricks-anthropic": [],
            "databricks-google": [],
            "databricks-oss": [],
            "databricks-openai": [],
            "databricks-grok": [],
        }

    def test_opencode_entry_does_not_leak_into_kilo_allow_list(self):
        managed = {"enabled_agents": {"opencode": {"model_config": {"sources": KILO_STATIC_LIST}}}}
        assert kilo_provider_allow_lists(managed) is None

    def test_opencode_gets_its_own_provider_allow_lists(self):
        managed = {"enabled_agents": {"opencode": {"model_config": {"sources": KILO_STATIC_LIST}}}}
        assert opencode_provider_allow_lists(managed) == {
            "databricks-anthropic": ["system.ai.claude-sonnet-5-5", "system.ai.claude-haiku-5-5"],
            "databricks-google": ["system.ai.gemini-3-1-pro"],
            "databricks-oss": ["system.ai.kimi-k3-1-pro"],
            "databricks-openai": ["system.ai.gpt-5-5"],
            "databricks-grok": [],
        }
        assert opencode_provider_allow_lists(_static_kilo(KILO_STATIC_LIST)) is None
        assert opencode_provider_allow_lists(
            {
                "enabled_agents": {
                    "opencode": {"model_config": {"sources": ["system.ai.gpt-oss-120b"]}}
                }
            }
        ) == {
            "databricks-anthropic": [],
            "databricks-google": [],
            "databricks-oss": [],
            "databricks-openai": [],
            "databricks-grok": [],
        }


@pytest.mark.parametrize("tool", ["opencode", "kilo"])
@pytest.mark.parametrize("key", ["sources", "models"])
def test_a_provider_services_list_is_not_sorted_by_model_name(tool, key):
    """`deepseek.v3.2` names no family ug knows, but the admin allowed it all the same."""
    service = "main.default.bedrock"
    managed = {
        "enabled_agents": {
            tool: {
                "model_config": {
                    "model_provider_service": service,
                    key: ["deepseek.v3.2", f"{service}.us.anthropic.claude-sonnet-5-5"],
                }
            }
        }
    }
    allowed = ["deepseek.v3.2", "us.anthropic.claude-sonnet-5-5"]

    lists = opencode_family_provider_allow_lists(managed, tool)

    assert lists == {
        "databricks-anthropic": allowed,
        "databricks-oss": allowed,
        "databricks-openai": allowed,
        # No provider launch uses these.
        "databricks-google": [],
        "databricks-grok": [],
    }
    assert managed_unservable_models(managed, tool) == []
    # The launch reads the same list from state.
    assert managed_state_overrides(managed, tool)[f"{tool}_static_models"] == [
        "deepseek.v3.2",
        f"{service}.us.anthropic.claude-sonnet-5-5",
    ]


@pytest.mark.parametrize("key", ["sources", "models"])
def test_pi_keeps_the_admins_list_for_a_provider_service(key):
    """Pi has no machine-wide allow-list, so the launch is what holds it to the admin's models."""
    managed = {
        "enabled_agents": {
            "pi": {
                "model_config": {
                    "model_provider_service": "main.default.bedrock",
                    key: ["deepseek.v3.2"],
                }
            }
        }
    }

    assert managed_unservable_models(managed, "pi") == []
    assert managed_state_overrides(managed, "pi")["pi_static_models"] == ["deepseek.v3.2"]


@pytest.mark.parametrize("tool", ["opencode", "kilo"])
def test_a_provider_services_list_of_only_unknown_models_is_kept(tool):
    service = "main.default.bedrock"
    managed = {
        "enabled_agents": {
            tool: {
                "model_config": {"model_provider_service": service, "sources": ["deepseek.v3.2"]}
            }
        }
    }

    lists = opencode_family_provider_allow_lists(managed, tool)

    assert lists == {
        "databricks-anthropic": ["deepseek.v3.2"],
        "databricks-google": [],
        "databricks-oss": ["deepseek.v3.2"],
        "databricks-openai": ["deepseek.v3.2"],
        "databricks-grok": [],
    }
    assert managed_unservable_models(managed, tool) == []
    assert managed_state_overrides(managed, tool)[f"{tool}_static_models"] == ["deepseek.v3.2"]


@pytest.mark.parametrize("sources", [["deepseek.v3.2"], []])
@pytest.mark.parametrize("tool", ["opencode", "kilo"])
def test_a_provider_services_whole_service_entry_lists_no_model_it_allows(tool, sources):
    service = "main.default.bedrock"
    managed = {
        "enabled_agents": {
            tool: {
                "model_config": {
                    "model_provider_service": service,
                    "sources": [f"{service}.*", *sources],
                }
            }
        }
    }

    # A list of ids can't name every model of the service, so the providers that serve it get none,
    # and the others stay closed.
    assert opencode_family_provider_allow_lists(managed, tool) == {
        "databricks-google": [],
        "databricks-grok": [],
    }
