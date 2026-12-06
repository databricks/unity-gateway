"""Tests for the admin-write half of the managed coding-agent config.

The most valuable case here is the round-trip: ``serialize_managed_config`` followed by
``managed_config.normalize_managed_config`` must return the manifest it started from. That single
property pins the write side to the read side, so the two cannot drift as the proto grows.
"""

from __future__ import annotations

import pytest

from tests.owners import TestOwner
from ucode.managed_config import (
    AGENT_ENUM_TO_TOOL,
    normalize_managed_config,
)
from ucode.managed_setup import (
    AGENT_TOOL_TO_ENUM,
    claude_family_for_model,
    claude_model_slots,
    model_families_for_agent,
    model_options_for_agent,
    serialize_managed_config,
    supports_provider_service,
    validate_manifest,
)

WORKSPACE = "https://ws.example.com"

# The server requires `smart_defaults.budget_id` to parse as a UUID, so fixtures that aren't
# *testing* that rule need a real one.
BUDGET_ID = "11111111-1111-1111-1111-111111111111"

# A workspace state shaped like `configure_shared_state` produces.
STATE = {
    "workspace": WORKSPACE,
    "claude_models": {
        "opus": "system.ai.claude-opus-4-8",
        "sonnet": "system.ai.claude-sonnet-4-6",
        "haiku": "system.ai.claude-haiku-4-5",
    },
    "codex_models": ["system.ai.gpt-5-6"],
    "gemini_models": ["system.ai.gemini-3-flash"],
    "oss_models": ["system.ai.kimi-k2-6"],
}


def _minimal_manifest() -> dict:
    """The smallest manifest that passes validation: one agent, which is the default."""
    return {
        "default_agent": "claude",
        "enabled_agents": {
            "claude": {
                "model_config": {"default_model": "system.ai.claude-opus-4-8"},
            }
        },
    }


def _full_manifest() -> dict:
    """A manifest exercising the fields the current wire shape round-trips."""
    return {
        "default_agent": "claude",
        "enabled_agents": {
            "claude": {
                "http_headers": {"x-databricks-workspace": "eng-ml-inference"},
                "otel_tracing_enabled": True,
                "agent_native_settings": {"allowManagedMcpServersOnly": True},
                "model_config": {
                    "default_model": "system.ai.claude-opus-4-8",
                    "default_models_by_model_family": {
                        "default_opus_model": "system.ai.claude-opus-4-8",
                        "default_sonnet_model": "system.ai.claude-sonnet-4-6",
                    },
                },
            },
            "codex": {
                "otel_tracing_enabled": False,
                "model_config": {"default_model": "system.ai.gpt-5-6"},
                "codex": {
                    "config": {"model_reasoning_effort": "high"},
                    "requirements": {"allowed_sandbox_modes": ["read-only"]},
                },
            },
            "copilot": {
                "vscode_integration_enabled": False,
                "model_config": {
                    "default_model": "system.ai.claude-opus-4-8",
                    "model_services": ["system.ai.claude-opus-4-8"],
                },
            },
            "opencode": {
                "model_config": {
                    "default_model": "system.ai.claude-opus-4-8",
                    "model_services": ["system.ai.claude-opus-4-8", "system.ai.kimi-k2-6"],
                },
            },
        },
        "mcp_servers": {"names": ["system.ai.github", "main.default.jira"]},
        "skills": {"names": ["system.ai.pdf-extraction"]},
        "smart_defaults": {
            "budget_id": "c6563b45-df9a-4b19-afb2-d42dc2b52576",
            "tiers": [
                {
                    "spending_percentage": 0.8,
                    "recommended_agent": "claude",
                    "recommended_model": "system.ai.claude-sonnet-4-6",
                },
                {
                    "spending_percentage": 1.0,
                    "recommended_agent": "opencode",
                    "recommended_model": "system.ai.kimi-k2-6",
                },
            ],
        },
    }


class TestEnumMaps:
    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_agent_map_is_the_inverse_of_the_read_side(self):
        assert AGENT_TOOL_TO_ENUM == {tool: enum for enum, tool in AGENT_ENUM_TO_TOOL.items()}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_agent_map_round_trips(self):
        for tool, enum in AGENT_TOOL_TO_ENUM.items():
            assert AGENT_ENUM_TO_TOOL[enum] == tool

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_inversion_is_lossless(self):
        # A duplicated tool name on the read side would silently collapse an entry here.
        assert len(AGENT_TOOL_TO_ENUM) == len(AGENT_ENUM_TO_TOOL)


class TestRoundTrip:
    """serialize -> normalize is the identity on a current-wire-shape ucode-native manifest.

    The serialize/publish authoring path is being retired, so the inverse is only claimed over the
    current wire shape. See test_round_trip_boundary_current_wire_shape_only for what is out.
    """

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_full_manifest_round_trips(self):
        manifest = _full_manifest()
        assert normalize_managed_config(serialize_managed_config(manifest)) == manifest

    @pytest.mark.owner(test_owner=TestOwner.DMAKWANA)
    def test_claude_code_native_config_round_trips(self):
        manifest = {
            "enabled_agents": {
                "claude": {"claude_code": {"managed_settings": {"cleanupPeriodDays": 7}}}
            }
        }
        raw = serialize_managed_config(manifest)
        assert raw["enabled_agents"][0]["config"] == {
            "agent_native_config": {"claude_code": {"managed_settings": {"cleanupPeriodDays": 7}}}
        }
        assert normalize_managed_config(raw) == manifest

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_minimal_manifest_round_trips(self):
        manifest = _minimal_manifest()
        assert normalize_managed_config(serialize_managed_config(manifest)) == manifest

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_every_known_agent_round_trips(self):
        # Each agent's oneof variant must survive a round trip, including the flat-list agents and
        # codex (which has no model list at all). Claude uses 'default_models_by_model_family' (a dict of slots); flat-list
        # agents use 'model_services' (a list); codex uses neither.
        for tool in AGENT_TOOL_TO_ENUM:
            model_config: dict = {"default_model": "system.ai.some-model"}
            if tool == "claude":
                model_config["default_models_by_model_family"] = {
                    "default_opus_model": "system.ai.claude-opus-4-8"
                }
            elif tool != "codex":
                model_config["model_services"] = ["system.ai.some-model"]
            manifest = {
                "default_agent": tool,
                "enabled_agents": {tool: {"model_config": model_config}},
            }
            assert normalize_managed_config(serialize_managed_config(manifest)) == manifest, tool

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_mcp_and_skills_names_round_trip(self):
        manifest = {
            "mcp_servers": {"names": ["main.default.github", "system.ai.jira"]},
            "skills": {"names": ["system.ai.pdf-extraction"]},
        }
        assert normalize_managed_config(serialize_managed_config(manifest)) == manifest

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_mcp_sources_round_trip(self):
        # Serializing must keep `sources`, or a publish would clear an admin's multi-schema list.
        manifest = {"mcp_servers": {"sources": ["system.ai.*", "main.exa.*", "main.tools.foo"]}}
        assert normalize_managed_config(serialize_managed_config(manifest)) == manifest

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_mcp_and_skills_location_round_trip(self):
        manifest = {
            "mcp_servers": {"unity_catalog_location": "main.mcp"},
            "skills": {"unity_catalog_location": "main.skills"},
        }
        assert normalize_managed_config(serialize_managed_config(manifest)) == manifest


class TestSerialize:
    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_maps_tool_names_to_proto_enums(self):
        payload = serialize_managed_config(_minimal_manifest())
        assert payload["default_agent"] == "CODING_AGENT_CLAUDE_CODE"
        assert payload["enabled_agents"][0]["agent"] == "CODING_AGENT_CLAUDE_CODE"

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_claude_model_config_uses_family_slots(self):
        payload = serialize_managed_config(_full_manifest())
        claude = next(
            entry
            for entry in payload["enabled_agents"]
            if entry["agent"] == "CODING_AGENT_CLAUDE_CODE"
        )
        assert claude["config"]["default_models"] == {
            "default_model": "system.ai.claude-opus-4-8",
            "default_opus_model": "system.ai.claude-opus-4-8",
            "default_sonnet_model": "system.ai.claude-sonnet-4-6",
        }

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_agent_tracing_uses_the_per_agent_wire_field(self):
        payload = serialize_managed_config(_full_manifest())
        agents = {entry["agent"]: entry["config"] for entry in payload["enabled_agents"]}
        assert agents["CODING_AGENT_CLAUDE_CODE"]["tracing"] == {"enabled": True}
        assert agents["CODING_AGENT_CODEX"]["tracing"] == {"enabled": False}
        assert "tracing" not in payload

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_codex_model_config_has_no_model_list(self):
        # Codex carries only default_models, no model_services list.
        manifest = {
            "default_agent": "codex",
            "enabled_agents": {
                "codex": {
                    "model_config": {
                        "default_model": "system.ai.gpt-5-6",
                        # Even if a caller passes a default_models_by_model_family, it must not be serialized for codex.
                        "default_models_by_model_family": ["system.ai.gpt-5-6"],
                    }
                }
            },
        }
        payload = serialize_managed_config(manifest)
        config = payload["enabled_agents"][0]["config"]
        assert "models" not in config
        assert config["default_models"]["default_model"] == "system.ai.gpt-5-6"

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_flat_list_agents_use_repeated_models(self):
        payload = serialize_managed_config(_full_manifest())
        opencode = next(
            entry
            for entry in payload["enabled_agents"]
            if entry["agent"] == "CODING_AGENT_OPENCODE"
        )
        assert opencode["config"]["models"]["model_services"] == [
            "system.ai.claude-opus-4-8",
            "system.ai.kimi-k2-6",
        ]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_model_provider_service_is_carried_through(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "model_provider_service": "main.default.anthropic-mps",
                        "default_model": "claude-sonnet-4-6",
                    }
                }
            },
        }
        payload = serialize_managed_config(manifest)
        config = payload["enabled_agents"][0]["config"]
        assert config["models"]["model_provider_service"] == "main.default.anthropic-mps"

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_mcp_names_serialize_to_the_wire_selector(self):
        payload = serialize_managed_config(_full_manifest())
        assert payload["mcp_servers"] == {"names": ["system.ai.github", "main.default.jira"]}

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_mcp_and_skills_location_serialize_to_unity_catalog_location(self):
        payload = serialize_managed_config(
            {
                "mcp_servers": {"unity_catalog_location": "main.mcp"},
                "skills": {"unity_catalog_location": "main.skills"},
            }
        )
        assert payload["mcp_servers"] == {"unity_catalog_location": "main.mcp"}
        assert payload["skills"] == {"unity_catalog_location": "main.skills"}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_budget_tiers_keep_fractions(self):
        # The server validates 0 <= spending_percentage <= 1, so these stay fractions.
        payload = serialize_managed_config(_full_manifest())
        tiers = payload["smart_defaults"]["tiers"]
        assert [tier["spending_percentage"] for tier in tiers] == [0.8, 1.0]
        assert tiers[1]["recommended_agent"] == "CODING_AGENT_OPENCODE"

    @pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
    def test_budget_id_appears_only_under_smart_defaults(self):
        # The budget id must appear under smart_defaults, not at the top level.
        payload = serialize_managed_config(_full_manifest())
        assert "budget_id" not in payload
        assert "spend_tiers" not in payload
        assert payload["smart_defaults"]["budget_id"] == "c6563b45-df9a-4b19-afb2-d42dc2b52576"

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_a_manifest_carrying_a_top_level_budget_id_still_omits_it(self):
        # A hand-written `--from-file` manifest could set it; the serializer must not pass it on.
        payload = serialize_managed_config({**_full_manifest(), "budget_id": BUDGET_ID})
        assert "budget_id" not in payload

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_unknown_agent_is_dropped(self):
        payload = serialize_managed_config(
            {
                "default_agent": "claude",
                "enabled_agents": {
                    "claude": {"model_config": {"default_model": "m"}},
                    "some-future-agent": {"model_config": {"default_model": "m"}},
                },
            }
        )
        assert [entry["agent"] for entry in payload["enabled_agents"]] == [
            "CODING_AGENT_CLAUDE_CODE"
        ]

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_empty_mcp_selector_is_dropped(self):
        # A selector with no names and no location serializes to nothing, not an empty object.
        assert serialize_managed_config({"mcp_servers": {"names": []}}) == {}
        assert serialize_managed_config({"skills": {}}) == {}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_empty_manifest_serializes_to_empty_payload(self):
        assert serialize_managed_config({}) == {}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_output_only_fields_are_never_emitted(self):
        # A caller (or a round-tripped GET) may carry server-owned fields; they must not be sent.
        payload = serialize_managed_config(
            {
                **_minimal_manifest(),
                "workspace_id": 12345,
                "create_time": "2026-01-01T00:00:00Z",
                "created_user_id": 42,
            }
        )
        assert "workspace_id" not in payload
        assert "create_time" not in payload
        assert "created_user_id" not in payload

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_name_is_carried_through_when_present(self):
        payload = serialize_managed_config(
            {**_minimal_manifest(), "name": "coding-agent-configs/abc"}
        )
        assert payload["name"] == "coding-agent-configs/abc"


class TestModelOptions:
    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_claude_only_sees_claude_models(self):
        options = model_options_for_agent("claude", STATE)
        assert options == [
            "system.ai.claude-opus-4-8",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-haiku-4-5",
        ]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_gemini_only_sees_gemini_models(self):
        assert model_options_for_agent("gemini", STATE) == ["system.ai.gemini-3-flash"]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_codex_sees_gpt_and_oss(self):
        assert model_options_for_agent("codex", STATE) == [
            "system.ai.gpt-5-6",
            "system.ai.kimi-k2-6",
        ]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_multi_provider_agents_see_everything(self):
        for tool in ("opencode", "pi"):
            options = model_options_for_agent(tool, STATE)
            assert "system.ai.claude-opus-4-8" in options, tool
            assert "system.ai.gpt-5-6" in options, tool
            assert "system.ai.gemini-3-flash" in options, tool
            assert "system.ai.kimi-k2-6" in options, tool

    @pytest.mark.owner(test_owner=TestOwner.XI_DB)
    def test_copilot_sees_claude_gpt_and_open_models_but_not_gemini(self):
        options = model_options_for_agent("copilot", STATE)
        assert "system.ai.claude-opus-4-8" in options
        assert "system.ai.gpt-5-6" in options
        assert "system.ai.kimi-k2-6" in options
        assert "system.ai.gemini-3-flash" not in options

    @pytest.mark.owner(test_owner=TestOwner.XI_DB)
    def test_copilot_sees_glm_kimi_and_deepseek(self):
        state = {
            "oss_models": ["system.ai.kimi-k3", "system.ai.qwen3-next-80b", "system.ai.glm-5-3"]
        }

        assert model_options_for_agent("copilot", state) == [
            "system.ai.kimi-k3",
            "system.ai.glm-5-3",
        ]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_empty_state_yields_no_options(self):
        assert model_options_for_agent("claude", {}) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_options_are_deduplicated(self):
        # An id can land in two family buckets (e.g. an OSS model also listed under gpt).
        state = {"codex_models": ["system.ai.kimi-k2-6"], "oss_models": ["system.ai.kimi-k2-6"]}
        assert model_options_for_agent("codex", state) == ["system.ai.kimi-k2-6"]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_unknown_agent_has_no_families(self):
        assert model_families_for_agent("not-an-agent") == ()
        assert model_options_for_agent("not-an-agent", STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_malformed_state_is_ignored(self):
        state = {"claude_models": "not-a-dict", "codex_models": {"not": "a list"}}
        assert model_options_for_agent("claude", state) == []
        assert model_options_for_agent("codex", state) == []


class TestProviderServiceSupport:
    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_claude_supports_anthropic_and_bedrock(self):
        assert supports_provider_service("claude", "anthropic")
        assert supports_provider_service("claude", "amazon_bedrock")
        assert supports_provider_service("claude", "bedrock_mantle")

    @pytest.mark.owner(test_owner=TestOwner.MASONC08)
    def test_codex_supports_openai_azure_foundry_and_bedrock(self):
        assert supports_provider_service("codex", "openai")
        assert supports_provider_service("codex", "azure_openai")
        assert supports_provider_service("codex", "microsoft_foundry")
        assert supports_provider_service("codex", "amazon_bedrock")
        assert supports_provider_service("codex", "bedrock_mantle")

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_claude_does_not_support_openai(self):
        assert not supports_provider_service("claude", "openai")

    @pytest.mark.owner(test_owner=TestOwner.XI_DB)
    def test_copilot_supports_anthropic_openai_bedrock_and_foundry(self):
        for provider_type in (
            "anthropic",
            "amazon_bedrock",
            "openai",
            "azure_openai",
            "microsoft_foundry",
        ):
            assert supports_provider_service("copilot", provider_type), provider_type
        assert not supports_provider_service("copilot", "gemini_enterprise")

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_other_agents_have_no_provider_support(self):
        for tool in ("gemini", "opencode", "pi"):
            assert not supports_provider_service(tool, "anthropic"), tool


class TestClaudeSlots:
    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("system.ai.claude-opus-4-8", "opus"),
            ("databricks-claude-sonnet-4-6", "sonnet"),
            ("system.ai.claude-haiku-4-5", "haiku"),
            ("system.ai.claude-fable-5", "fable"),
            ("system.ai.gpt-5-6", None),
            ("claude-without-family", None),
        ],
    )
    def test_family_detection(self, model, expected):
        assert claude_family_for_model(model) == expected

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_groups_models_into_slots(self):
        slots = claude_model_slots(["system.ai.claude-opus-4-8", "system.ai.claude-sonnet-4-6"])
        assert slots == {
            "default_opus_model": "system.ai.claude-opus-4-8",
            "default_sonnet_model": "system.ai.claude-sonnet-4-6",
        }

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_first_model_wins_within_a_family(self):
        slots = claude_model_slots(["system.ai.claude-opus-4-8", "system.ai.claude-opus-4-7"])
        assert slots == {"default_opus_model": "system.ai.claude-opus-4-8"}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_unidentifiable_models_are_skipped(self):
        assert claude_model_slots(["system.ai.gpt-5-6"]) == {}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_slots_serialize_into_the_default_models_map(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "default_models_by_model_family": claude_model_slots(
                            ["system.ai.claude-opus-4-8"]
                        ),
                    }
                }
            },
        }
        payload = serialize_managed_config(manifest)
        config = payload["enabled_agents"][0]["config"]
        assert config["default_models"] == {
            "default_model": "system.ai.claude-opus-4-8",
            "default_opus_model": "system.ai.claude-opus-4-8",
        }

    @pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
    def test_smart_routing_serializes_into_agent_config(self):
        manifest = {
            "enabled_agents": {"codex": {"smart_routing_enabled": True}},
        }
        payload = serialize_managed_config(manifest)
        assert payload["enabled_agents"][0]["config"]["smart_routing"] == {"enabled": True}


class TestClaudeFamilyCandidates:
    """Discovery keeps one id per family for the launch path; authoring needs the alternatives."""

    ALL = [
        "system.ai.claude-opus-4-1",
        "system.ai.claude-opus-4-8",
        "system.ai.claude-opus-5",
        "system.ai.claude-sonnet-4-6",
        "system.ai.claude-sonnet-5",
        "system.ai.claude-haiku-4-5",
        "system.ai.gpt-5-6",
    ]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_groups_by_family(self):
        from ucode.managed_setup import claude_family_candidates

        got = claude_family_candidates(self.ALL)
        assert set(got) == {"opus", "sonnet", "haiku"}
        assert got["haiku"] == ["system.ai.claude-haiku-4-5"]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_newest_first_within_a_family(self):
        from ucode.managed_setup import claude_family_candidates

        assert claude_family_candidates(self.ALL)["opus"] == [
            "system.ai.claude-opus-5",
            "system.ai.claude-opus-4-8",
            "system.ai.claude-opus-4-1",
        ]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_non_claude_models_are_ignored(self):
        from ucode.managed_setup import claude_family_candidates

        assert not any(
            "gpt" in m for models in claude_family_candidates(self.ALL).values() for m in models
        )

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_deduplicates(self):
        from ucode.managed_setup import claude_family_candidates

        got = claude_family_candidates(["system.ai.claude-opus-5", "system.ai.claude-opus-5"])
        assert got["opus"] == ["system.ai.claude-opus-5"]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_falls_back_to_the_per_family_picks(self):
        # Without the full listing, the bucketed state is all that's available — one per family, but
        # enough for the per-slot prompts to work.
        from ucode.managed_setup import claude_family_candidates

        got = claude_family_candidates([], {"claude_models": {"opus": "system.ai.claude-opus-5"}})
        assert got == {"opus": ["system.ai.claude-opus-5"]}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_empty_everything_yields_nothing(self):
        from ucode.managed_setup import claude_family_candidates

        assert claude_family_candidates([], {}) == {}

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_slot_names_match_the_proto(self):
        # ClaudeDefaultModels fields, verified against ai-gateway-api service.proto.
        from ucode.managed_setup import CLAUDE_SLOT_FOR_FAMILY

        assert set(CLAUDE_SLOT_FOR_FAMILY.values()) == {
            "default_fable_model",
            "default_opus_model",
            "default_sonnet_model",
            "default_haiku_model",
        }


class TestValidate:
    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_full_manifest_is_valid(self):
        assert validate_manifest(_full_manifest(), STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_minimal_manifest_is_valid(self):
        assert validate_manifest(_minimal_manifest(), STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_empty_manifest_is_valid(self):
        # Nothing configured is not an error here; the wizard decides whether to publish it.
        assert validate_manifest({}, STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
    def test_mps_model_refs_in_sources_are_not_checked_against_the_inventory(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "sources": [
                            "main.anthropic.byok.claude-opus-5-5",
                            "system.ai.claude-opus-4-8",
                            "system.ai.not-on-this-workspace",
                        ],
                    }
                }
            },
        }
        assert validate_manifest(manifest, STATE) == [
            "claude: model 'system.ai.not-on-this-workspace' is not available on this workspace."
        ]

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_default_agent_required_when_agents_present(self):
        manifest = {"enabled_agents": {"claude": {"model_config": {"default_model": "m"}}}}
        errors = validate_manifest(manifest)
        assert any("default_agent is required" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_default_agent_must_be_enabled(self):
        manifest = {
            "default_agent": "codex",
            "enabled_agents": {"claude": {"model_config": {"default_model": "m"}}},
        }
        errors = validate_manifest(manifest)
        assert any("must appear in enabled_agents" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_default_agent_needs_a_default_model(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {"claude": {}},
        }
        errors = validate_manifest(manifest)
        assert any("model_config.default_model" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_unknown_agent_is_rejected(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-opus-4-8"}},
                "not-an-agent": {},
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("not a supported agent" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_unknown_model_is_rejected(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {"claude": {"model_config": {"default_model": "system.ai.nope"}}},
        }
        errors = validate_manifest(manifest, STATE)
        assert any("not available on this workspace" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_older_claude_version_is_recognized(self):
        # `claude_models` holds only the newest per family, so without the full listing an older
        # version the per-family prompts offered would be wrongly rejected.
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "default_models_by_model_family": {
                            "default_opus_model": "system.ai.claude-opus-4-8"
                        },
                    }
                }
            },
        }
        state = {
            "claude_models": {"opus": "system.ai.claude-opus-5"},
            "all_claude_models": ["system.ai.claude-opus-5", "system.ai.claude-opus-4-8"],
        }
        assert validate_manifest(manifest, state) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_unknown_claude_version_is_still_rejected(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {"model_config": {"default_model": "system.ai.claude-opus-9-9"}}
            },
        }
        state = {
            "claude_models": {"opus": "system.ai.claude-opus-5"},
            "all_claude_models": ["system.ai.claude-opus-5", "system.ai.claude-opus-4-8"],
        }
        errors = validate_manifest(manifest, state)
        assert any("not available on this workspace" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_model_check_skipped_without_state(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {"claude": {"model_config": {"default_model": "anything"}}},
        }
        assert validate_manifest(manifest) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_model_check_skipped_for_provider_service(self):
        # MPS model ids come from the provider's catalog, not the UC inventory.
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "model_provider_service": "main.default.anthropic-mps",
                        "default_model": "claude-sonnet-5",
                    }
                }
            },
        }
        assert validate_manifest(manifest, STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_mcp_names_and_location_are_mutually_exclusive(self):
        errors = validate_manifest(
            {"mcp_servers": {"names": ["a.b.c"], "unity_catalog_location": "a.b"}}
        )
        assert any("either names or unity_catalog_location" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_empty_mcp_location_is_rejected(self):
        errors = validate_manifest({"mcp_servers": {"unity_catalog_location": ""}})
        assert any("mcp_servers.unity_catalog_location" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_selector_requires_names_or_location(self):
        # A degenerate selector (neither set) would serialize to nothing and break the round-trip.
        assert any(
            "set either names or unity_catalog_location" in e
            for e in validate_manifest({"mcp_servers": {}})
        )
        assert any(
            "set either names or unity_catalog_location" in e
            for e in validate_manifest({"skills": {"names": []}})
        )

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_mcp_sources_are_accepted(self):
        manifest = {"mcp_servers": {"sources": ["system.ai.*", "main.exa.*", "main.tools.foo"]}}
        assert validate_manifest(manifest) == []

    # Representative boundaries; the full grammar is covered by test_mcp_source_kind.
    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    @pytest.mark.parametrize("bad", ["system.*", "main.tools.c*"])
    def test_malformed_mcp_source_is_rejected(self, bad):
        errors = validate_manifest({"mcp_servers": {"sources": ["system.ai.*", bad]}})
        assert any("mcp_servers.sources must be" in e and bad in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_mcp_sources_exclude_the_other_selectors(self):
        errors = validate_manifest(
            {"mcp_servers": {"sources": ["system.ai.*"], "unity_catalog_location": "a.b"}}
        )
        assert any("not more than one" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.SUNISHSHETH2009)
    def test_skills_reject_sources(self):
        errors = validate_manifest({"skills": {"sources": ["system.ai.*"]}})
        assert any("skills.sources is not supported" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_non_fqn_mcp_name_is_rejected(self):
        errors = validate_manifest({"mcp_servers": {"names": ["main.default.ok", "not-an-fqn"]}})
        assert any("must be <catalog>.<schema>.<name> FQNs" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.DAVID_SIQI_LIU)
    def test_bad_location_shape_is_rejected(self):
        errors = validate_manifest({"skills": {"unity_catalog_location": "a.b.c"}})
        assert any("must be a <catalog>.<schema>" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_empty_skill_name_is_rejected(self):
        errors = validate_manifest({"skills": {"names": ["ok", ""]}})
        assert any("skills.names" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_budget_policy_needs_a_budget_id(self):
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {
                "tiers": [
                    {
                        "spending_percentage": 0.5,
                        "recommended_agent": "claude",
                        "recommended_model": "system.ai.claude-opus-4-8",
                    }
                ]
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("smart_defaults.budget_id is required" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    @pytest.mark.parametrize("pct", [1.5, -0.1, 80])
    def test_tier_percentage_must_be_a_fraction(self, pct):
        # 80 is the classic mistake: the spec doc writes percents, the API wants fractions.
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": pct,
                        "recommended_agent": "claude",
                        "recommended_model": "system.ai.claude-opus-4-8",
                    }
                ],
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("fraction" in e for e in errors), errors

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_percentages_must_be_unique(self):
        tier = {
            "spending_percentage": 0.5,
            "recommended_agent": "claude",
            "default_model": "system.ai.claude-opus-4-8",
        }
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {"budget_id": BUDGET_ID, "tiers": [tier, dict(tier)]},
        }
        errors = validate_manifest(manifest, STATE)
        assert any("must be unique" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_agent_model_pairs_must_differ(self):
        # Distinct percentages, same agent+model: the higher tier is a no-op, because the server
        # picks the highest crossed tier and it selects the same pair the lower one already did.
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": 0.5,
                        "recommended_agent": "claude",
                        "recommended_model": "system.ai.claude-opus-4-8",
                    },
                    {
                        "spending_percentage": 0.9,
                        "recommended_agent": "claude",
                        "recommended_model": "system.ai.claude-opus-4-8",
                    },
                ],
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("no-op" in e for e in errors), errors

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_same_agent_different_model_across_tiers_is_allowed(self):
        # A real step-down: same agent, cheaper model. Must not be flagged as a duplicate. Both
        # models are configured on the agent, so the tier-model check passes and only the
        # duplicate-combo rule is under test.
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "default_models_by_model_family": {
                            "default_opus_model": "system.ai.claude-opus-4-8",
                            "default_sonnet_model": "system.ai.claude-sonnet-4-6",
                        },
                    }
                }
            },
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": 0.5,
                        "recommended_agent": "claude",
                        "recommended_model": "system.ai.claude-opus-4-8",
                    },
                    {
                        "spending_percentage": 0.9,
                        "recommended_agent": "claude",
                        "recommended_model": "system.ai.claude-sonnet-4-6",
                    },
                ],
            },
        }
        assert validate_manifest(manifest, STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_agent_must_be_enabled(self):
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": 0.5,
                        "recommended_agent": "opencode",
                        "recommended_model": "system.ai.kimi-k2-6",
                    }
                ],
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("must appear in enabled_agents" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_needs_a_default_model(self):
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [{"spending_percentage": 0.5, "recommended_agent": "claude"}],
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("recommended_model is required" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_model_must_be_one_the_agent_has(self):
        # The server only checks that the tier's agent is enabled, so without this a tier activates
        # and hands the developer a model their agent was never configured with.
        manifest = {
            "default_agent": "pi",
            "enabled_agents": {
                "pi": {
                    "model_config": {
                        "recommended_model": "system.ai.kimi-k2-6",
                        "model_services": ["system.ai.kimi-k2-6"],
                    }
                }
            },
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": 0.8,
                        "recommended_agent": "pi",
                        "recommended_model": "system.ai.gpt-5-6",
                    }
                ],
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("is not one of the models configured for 'pi'" in e for e in errors), errors

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_model_from_the_agents_list_is_accepted(self):
        manifest = {
            "default_agent": "pi",
            "enabled_agents": {
                "pi": {
                    "model_config": {
                        "default_model": "system.ai.kimi-k2-6",
                        "model_services": ["system.ai.kimi-k2-6", "system.ai.gpt-5-6"],
                    }
                }
            },
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": 0.8,
                        "recommended_agent": "pi",
                        "recommended_model": "system.ai.gpt-5-6",
                    }
                ],
            },
        }
        assert validate_manifest(manifest, STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_model_matching_a_claude_family_slot_is_accepted(self):
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "default_model": "system.ai.claude-opus-4-8",
                        "default_models_by_model_family": {
                            "default_sonnet_model": "system.ai.claude-sonnet-4-6"
                        },
                    }
                }
            },
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": 0.8,
                        "recommended_agent": "claude",
                        "recommended_model": "system.ai.claude-sonnet-4-6",
                    }
                ],
            },
        }
        assert validate_manifest(manifest, STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_model_check_skipped_when_the_agent_lists_nothing(self):
        # A provider-service agent has no enumerable catalog, so there is nothing to check against.
        manifest = {
            "default_agent": "claude",
            "enabled_agents": {
                "claude": {
                    "model_config": {
                        "model_provider_service": "main.default.anthropic-mps",
                        "default_model": "claude-sonnet-5",
                    }
                }
            },
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [
                    {
                        "spending_percentage": 0.8,
                        "recommended_agent": "claude",
                        "recommended_model": "claude-sonnet-5",
                    }
                ],
            },
        }
        assert validate_manifest(manifest, STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.ANDY_XU_DB)
    def test_smart_defaults_alone_still_requires_a_default_agent(self):
        errors = validate_manifest({"smart_defaults": {"budget_id": BUDGET_ID}})
        assert any("default_agent is required" in e for e in errors)

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    @pytest.mark.parametrize("bad_id", ["not-a-uuid", "b", "1111", "11111111-1111-1111-1111"])
    def test_budget_id_must_be_a_uuid(self, bad_id):
        # The server requires a parseable UUID. The wizard can only offer real ids, but
        # `--from-file` can carry anything, and rejecting it here beats a round-trip failure.
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {"budget_id": bad_id, "tiers": []},
        }
        errors = validate_manifest(manifest, STATE)
        assert any("must be a UUID" in e for e in errors), errors

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_a_real_uuid_is_accepted(self):
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {"budget_id": "c6563b45-df9a-4b19-afb2-d42dc2b52576", "tiers": []},
        }
        assert validate_manifest(manifest, STATE) == []

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_tier_positions_are_reported_zero_based(self):
        # The server indexes tiers with `zipWithIndex`, so an admin comparing ucode's message with
        # the API's must see the same number for the same tier.
        manifest = {
            **_minimal_manifest(),
            "smart_defaults": {
                "budget_id": BUDGET_ID,
                "tiers": [{"spending_percentage": 0.5, "recommended_agent": "claude"}],
            },
        }
        errors = validate_manifest(manifest, STATE)
        assert any("tiers[0]" in e for e in errors), errors
        assert not any("tiers[1]" in e for e in errors), errors

    @pytest.mark.owner(test_owner=TestOwner.TT_LE)
    def test_errors_accumulate(self):
        manifest = {
            "default_agent": "codex",
            "enabled_agents": {"claude": {}},
            "mcp_servers": {"names": ["a.b.c"], "unity_catalog_location": "a.b"},
            "skills": {"names": [""]},
        }
        assert len(validate_manifest(manifest, STATE)) >= 3
