"""Tests for agents/copilot.py."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest

from tests import test_e2e
from tests.conftest import metric_observations
from ucode import background_service, custom_oauth, metrics
from ucode import databricks as db_mod
from ucode.agents import copilot, model_sources
from ucode.databricks import (
    AnthropicModelCatalog,
    ModelServiceEntry,
)
from ucode.telemetry import client_platform
from ucode.workspace_key import workspace_key

WS = "https://example.databricks.com"
PROXY = "http://127.0.0.1:4321"
SONNET = "system.ai.claude-sonnet-5-5"
GPT = "system.ai.gpt-5-4"
SONNET_REF = "databricks/claude-sonnet-5-5"
GPT_REF = "databricks-responses/gpt-5-4"

_PROBE = background_service.probe


def catalog(*ids: str) -> list[copilot.CopilotModel]:
    return copilot.build_copilot_catalog(ids)


class TestCopilotSpec:
    def test_binary(self):
        assert copilot.SPEC["binary"] == "copilot"

    def test_package(self):
        assert copilot.SPEC["package"] == "@github/copilot"

    def test_display(self):
        assert copilot.SPEC["display"] == "GitHub Copilot CLI"

    def test_config_path_is_ucode_env_file(self):
        assert copilot.SPEC["config_path"].name == "ucode.env"


class TestClassifyCopilotModel:
    @pytest.mark.parametrize(
        ("model", "wire"),
        [
            ("system.ai.claude-sonnet-5-5", "anthropic"),
            ("system.ai.claude-sonnet-5-5[1m]", "anthropic"),
            ("databricks-claude-sonnet-4-6", "anthropic"),
            ("main.models.claude-opus-4-7", "anthropic"),
            ("system.ai.gpt-5-4", "responses"),
            ("system.ai.gpt-6-1-sol", "responses"),
            ("databricks-gpt-5-3-codex", "responses"),
            ("system.ai.gpt-4-1", "completions"),
            ("system.ai.gpt-6.1-sol", "responses"),
            ("databricks-gpt-4o", "completions"),
            ("system.ai.gpt-4o-mini", "completions"),
            ("gpt-5.4", "responses"),
            ("claude-sonnet-4.5", "anthropic"),
            ("system.ai.glm-5-3", "completions"),
            ("system.ai.kimi-k3-1-pro", "completions"),
            ("system.ai.deepseek-v4-1-flash-1017", "completions"),
            ("databricks-glm-5-3-flash-scale", "completions"),
            ("system.ai.kimi-k3-neo", "completions"),
            ("system.ai.glm-9", "completions"),
        ],
    )
    def test_names_decide_the_wire(self, model, wire):
        assert copilot.classify_copilot_model(model) == wire

    @pytest.mark.parametrize(
        ("model", "reason"),
        [
            ("system.ai.gemini-3-flash", "Gemini"),
            ("system.ai.gpt-oss-120b", "tool calls get lost"),
            ("system.ai.gpt-oss-20b", "tool calls get lost"),
            ("system.ai.gemma-3-12b", "fails coding tasks"),
            ("system.ai.llama-4-maverick", "writes its tool calls as text"),
            ("system.ai.meta-llama-3-1-8b-instruct", "tool calling"),
            ("system.ai.meta-llama-3-3-70b-instruct", "Claude, GPT"),
            ("system.ai.gte-large-en", "Claude, GPT"),
            ("system.ai.claude-opus-4-1", "thinking"),
            ("anthropic-aigw-12e8d1ee-system.ai.gpt-5-6-sol", "alias"),
        ],
    )
    def test_excluded_models_say_why(self, model, reason):
        assert copilot.classify_copilot_model(model) is None
        assert reason in (copilot.copilot_exclusion_reason(model) or "")

    def test_advertised_routes_only_exclude(self):
        assert copilot.classify_copilot_model(SONNET, ["mlflow/v1/embeddings"]) is None
        # gpt-5-3-codex lists only openai/codex Responses, which the gateway also serves on mlflow.
        codex_routes = ["openai/v1/responses", "codex/v1/responses"]
        assert (
            copilot.classify_copilot_model("system.ai.gpt-5-3-codex", codex_routes) == "responses"
        )

    def test_open_models_need_chat_completions(self):
        deepseek = "system.ai.deepseek-v4-1-flash-1017"
        routes = ["mlflow/v1/chat/completions", "mlflow/v1/responses"]

        assert copilot.classify_copilot_model(deepseek, routes) == "completions"
        assert copilot.classify_copilot_model(deepseek, ["mlflow/v1/responses"]) is None


class TestBuildCopilotCatalog:
    def test_a_provider_wildcard_with_a_partial_listing_warns(self, monkeypatch, capsys):
        bedrock = "main.default.bedrock"
        monkeypatch.setattr(
            model_sources,
            "get_model_provider_service",
            lambda name, workspace, token: ({"provider_type": "amazon_bedrock"}, None),
        )
        seen = {}

        def listing(workspace, token, name, provider, *, every_api=False):
            seen["every_api"] = every_api
            return ["deepseek.v3.2"], "Claude listing: HTTP 403 Forbidden"

        monkeypatch.setattr(model_sources, "list_provider_service_models", listing)

        models, _ = model_sources.resolve_model_sources([f"{bedrock}.*"], "copilot", WS, "token")

        assert models == [f"{bedrock}.deepseek.v3.2"]
        assert seen["every_api"] is True
        out = " ".join(capsys.readouterr().out.split())
        assert "may be missing: Claude listing: HTTP 403 Forbidden" in out

    # A service whose name says "claude" must not make all of its models look like Claude ones.
    @pytest.mark.parametrize("bedrock", ["main.default.bedrock", "main.default.claude-bedrock"])
    def test_a_partial_provider_listing_keeps_the_last_configures_models(
        self, monkeypatch, bedrock
    ):
        source = f"{bedrock}.*"
        monkeypatch.setattr(
            model_sources,
            "get_model_provider_service",
            lambda name, workspace, token: ({"provider_type": "amazon_bedrock"}, None),
        )
        monkeypatch.setattr(
            model_sources,
            "list_provider_service_models",
            lambda *a, **k: (["deepseek.v3.2"], "Claude listing: HTTP 403 Forbidden"),
        )
        # The service has since dropped GLM; only the Claude half, which failed, keeps its models.
        saved = [
            f"{bedrock}.anthropic.claude-opus-5-5",
            f"{bedrock}.deepseek.v3.2",
            f"{bedrock}.zai.glm-5",
        ]

        models, live = model_sources.resolve_model_sources(
            [source], "copilot", WS, "token", fallbacks={source: saved}
        )

        expected = [f"{bedrock}.deepseek.v3.2", f"{bedrock}.anthropic.claude-opus-5-5"]
        assert models == expected
        assert live == {source: expected}

    def test_provider_wildcards_reach_the_registry_with_qualified_ids(self, monkeypatch):
        services = {
            "main.default.lilly-personal-anthropic": (
                "anthropic",
                ["claude-haiku-5-5", "claude-opus-5-5", "claude-sonnet-5-5"],
            ),
            "main.default.lill-oai": ("openai", ["gpt-6.1-sol", "gpt-6.1-terra"]),
        }
        monkeypatch.setattr(
            model_sources,
            "get_model_provider_service",
            lambda name, workspace, token: ({"provider_type": services[name][0]}, None),
        )
        monkeypatch.setattr(
            model_sources,
            "list_provider_service_models",
            lambda workspace, token, name, provider, **_: (services[name][1], None),
        )
        models, _ = model_sources.resolve_model_sources(
            [SONNET, *(f"{service}.*" for service in services)], "copilot", WS, "token"
        )
        state = {"copilot_static_models": models}
        result = copilot.render_providers_config(copilot.copilot_catalog(state), PROXY, "secret")

        expected = {SONNET: "anthropic"}
        expected.update(
            (f"{service}.{model}", "anthropic" if provider == "anthropic" else "responses")
            for service, (provider, names) in services.items()
            for model in names
        )
        assert {entry["wireModel"] for entry in result["models"]} == set(expected)
        assert copilot.unservable_static_models(state) == []
        for entry in result["models"]:
            assert entry["id"] == entry["wireModel"].removeprefix("system.ai.")
            assert entry["provider"] == copilot.PROVIDER_NAMES[expected[entry["wireModel"]]]
            if expected[entry["wireModel"]] == "anthropic":
                assert entry["modelId"].startswith("claude-")
                assert entry["maxPromptTokens"] == 872_000

    def test_a_managed_bedrock_wildcard_keeps_its_open_models(self, monkeypatch):
        # Expanded ids must take the service's provider type, as `--provider` does, or the generic
        # rules drop DeepSeek, gpt-oss and Gemma. `ug status`, `ug doctor` and a launch that falls
        # back to the last expansion read the list in a later process, so configure saves the type.
        bedrock = "main.default.bedrock"
        targets = {
            "anthropic.claude-opus-5-5": "anthropic",
            "openai.gpt-5.5": "responses",
            "deepseek.v3.2": "completions",
            "openai.gpt-oss-120b-1:0": "completions",
            "google.gemma-3-27b-it": "completions",
        }
        service = {
            "name": f"model-provider-services/{bedrock}",
            "config": {
                "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_AMAZON_BEDROCK",
                "allow_all_targets": True,
            },
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kw: (service, None))
        monkeypatch.setattr(
            model_sources, "list_provider_service_models", lambda *a, **k: (list(targets), None)
        )
        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **kw: "token")
        models, _ = model_sources.resolve_model_sources([f"{bedrock}.*"], "copilot", WS, "token")

        configured = copilot.remember_provider_types(
            {"workspace": WS, "copilot_static_models": models}
        )

        # A later process: nothing fetched, and no fetch possible.
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kw: (None, "no network in this test")
        )
        state = json.loads(json.dumps(configured))
        assert {model.id: model.wire for model in copilot.copilot_catalog(state)} == {
            f"{bedrock}.{target}": wire for target, wire in targets.items()
        }
        assert copilot.unservable_static_models(state) == []
        # Without the saved type, the generic rules still drop the open models.
        del state[copilot.PROVIDER_TYPES_STATE_KEY]
        assert f"{bedrock}.deepseek.v3.2" not in {m.id for m in copilot.copilot_catalog(state)}

    def test_saved_provider_types_survive_a_failed_fetch_and_follow_the_list(
        self, monkeypatch, tmp_path
    ):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "unknown")
        bedrock, foundry = "main.default.bedrock", "main.default.foundry"
        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **kw: "token")
        monkeypatch.setattr(
            copilot, "get_model_provider_service", lambda *a, **k: (None, "unreachable")
        )
        state = {
            "workspace": WS,
            "copilot_static_models": [f"{bedrock}.deepseek.v3.2", "system.ai.gpt-5.5"],
            copilot.PROVIDER_TYPES_STATE_KEY: {
                "workspace": WS,
                "types": {bedrock: "amazon_bedrock", foundry: "foundry"},
            },
        }

        kept = copilot.write_tool_config(state, None)

        assert copilot.saved_provider_types(kept) == {bedrock: "amazon_bedrock"}
        assert "deepseek" in copilot.launch_model(kept, copilot.copilot_catalog(kept)).id
        cleared = copilot.write_tool_config({**kept, "copilot_static_models": []}, None)
        assert copilot.PROVIDER_TYPES_STATE_KEY not in cleared

    def test_configure_fetches_a_new_service_type_before_it_picks_the_model(
        self, monkeypatch, tmp_path
    ):
        # The model is resolved from the catalog, which classifies provider targets by the saved
        # types, so a service the list newly names must be fetched first.
        env_path = isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "unknown")
        bedrock = "main.default.bedrock"
        model = f"{bedrock}.deepseek.v3.2"
        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **kw: "token")
        monkeypatch.setattr(
            copilot,
            "get_model_provider_service",
            lambda *a, **k: ({"provider_type": "amazon_bedrock"}, None),
        )
        # Without a type, the catalog drops DeepSeek.
        state = {"workspace": WS, "copilot_static_models": [model]}

        configured = copilot.write_tool_config(state, model)

        assert copilot.saved_provider_types(configured) == {bedrock: "amazon_bedrock"}
        assert copilot.parse_dotenv(env_path)["COPILOT_MODEL"] == f"databricks-completions/{model}"

    def test_a_launch_with_every_type_saved_makes_no_request(self, monkeypatch, tmp_path):
        # Every launch writes the config; it mustn't sign in or wait on the network for types
        # configure already saved.
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "unknown")

        def no_request(*a, **k):
            raise AssertionError("fetched a saved type")

        monkeypatch.setattr(copilot, "launch_token", no_request)
        monkeypatch.setattr(copilot, "get_model_provider_service", no_request)
        bedrock = "main.default.bedrock"
        state = {
            "workspace": WS,
            "copilot_static_models": [f"{bedrock}.deepseek.v3.2"],
            copilot.PROVIDER_TYPES_STATE_KEY: {"workspace": WS, "types": {bedrock: "anthropic"}},
        }

        launched = copilot.write_tool_config(state, None)

        assert copilot.saved_provider_types(launched) == {bedrock: "anthropic"}

    def test_provider_types_saved_for_another_workspace_are_ignored(self, monkeypatch):
        # A workspace switch keeps this state, and the new workspace's same-named service can be
        # of another type; its fetch failing must not leave the old type in use.
        bedrock = "main.default.bedrock"
        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **kw: "token")
        monkeypatch.setattr(
            copilot, "get_model_provider_service", lambda *a, **k: (None, "unreachable")
        )
        state = {
            "workspace": "https://other.example.com",
            "copilot_static_models": [f"{bedrock}.deepseek.v3.2"],
            copilot.PROVIDER_TYPES_STATE_KEY: {
                "workspace": WS,
                "types": {bedrock: "amazon_bedrock"},
            },
        }

        assert copilot.saved_provider_types(state) == {}
        assert copilot.PROVIDER_TYPES_STATE_KEY not in copilot.remember_provider_types(state)
        # Another workspace on the same host has its own services too.
        same_host = {
            **state,
            "workspace": WS,
            "workspace_id": "111",
            copilot.PROVIDER_TYPES_STATE_KEY: {
                "workspace": workspace_key(WS, "111"),
                "types": {bedrock: "amazon_bedrock"},
            },
        }
        assert copilot.saved_provider_types(same_host) == {bedrock: "amazon_bedrock"}
        assert copilot.saved_provider_types({**same_host, "workspace_id": "222"}) == {}

    @pytest.mark.parametrize(
        "failure", ["raises", "network error: timed out", "HTTP 404 Not Found"]
    )
    def test_new_services_are_fetched_together_and_one_failure_spares_the_others(
        self, monkeypatch, failure
    ):
        # Each fetch can wait out its timeout, so they run at once rather than one after another.
        failing, *fetched = [f"main.default.bedrock{n}" for n in range(3)]
        together = threading.Barrier(3, timeout=5)

        def fetch(service, *a, **k):
            together.wait()
            if service != failing:
                return {"provider_type": "amazon_bedrock"}, None
            if failure == "raises":
                raise OSError("timed out")
            return None, failure

        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **kw: "token")
        monkeypatch.setattr(copilot, "get_model_provider_service", fetch)
        state = {
            "workspace": WS,
            "copilot_static_models": [
                f"{service}.deepseek.v3.2" for service in [failing, *fetched]
            ],
        }

        saved = copilot.saved_provider_types(copilot.remember_provider_types(state))

        assert saved == dict.fromkeys(fetched, "amazon_bedrock")

    def test_orders_claude_by_family_newest_first_then_gpt(self):
        models = catalog(
            "system.ai.gpt-5-4",
            "system.ai.claude-haiku-4-5",
            "system.ai.claude-sonnet-4-6",
            "system.ai.gpt-6-1-sol",
            "system.ai.claude-sonnet-5-5",
            "system.ai.claude-opus-5-5",
            "system.ai.claude-fable-5-1",
            "system.ai.gemini-3-flash",
        )

        assert [m.id for m in models] == [
            "system.ai.claude-fable-5-1",
            "system.ai.claude-opus-5-5",
            "system.ai.claude-sonnet-5-5",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-haiku-4-5",
            "system.ai.gpt-6-1-sol",
            "system.ai.gpt-5-4",
        ]

    def test_open_models_come_after_gpt_on_chat_completions(self):
        models = catalog(
            "system.ai.kimi-k3",
            "system.ai.deepseek-v4-1-flash-1017",
            "system.ai.gpt-4o",
            "system.ai.glm-5-3",
            SONNET,
        )

        assert [m.id for m in models] == [
            SONNET,
            "system.ai.gpt-4o",
            "system.ai.deepseek-v4-1-flash-1017",
            "system.ai.glm-5-3",
            "system.ai.kimi-k3",
        ]

    def test_uses_the_listing_routes_and_drops_duplicates(self):
        models = copilot.build_copilot_catalog(
            [
                ModelServiceEntry(SONNET, ("anthropic/v1/messages",)),
                ModelServiceEntry("system.ai.gte-large-en", ("mlflow/v1/embeddings",)),
                SONNET,
            ]
        )

        assert models == [copilot.CopilotModel(SONNET, "anthropic")]
        assert models[0].ref == SONNET_REF


class TestCatalogFromListings:
    def test_prefers_the_model_services_listing_per_family(self):
        entries = [ModelServiceEntry(GPT), ModelServiceEntry("system.ai.gemini-3-flash")]
        fallback = [SONNET, "databricks-gpt-5-5"]

        assert copilot.catalog_from_listings(entries, fallback) == catalog(SONNET, GPT)

    def test_a_listing_with_only_unusable_models_keeps_the_gateway_families(self):
        entries = [ModelServiceEntry("system.ai.gemini-3-flash")]

        assert copilot.catalog_from_listings(entries, [SONNET, GPT]) == catalog(SONNET, GPT)

    def test_falls_back_to_the_gateway_listings(self):
        assert copilot.catalog_from_listings(None, ["databricks-claude-sonnet-4-6"]) == catalog(
            "databricks-claude-sonnet-4-6"
        )

    def test_prefers_the_anthropic_route_listing_with_its_limits(self):
        gateway = AnthropicModelCatalog(
            model_ids=[
                "system.ai.claude-opus-4-8",
                "anthropic-aigw-481f0baa-system.ai.gpt-6-luna",
                "anthropic-aigw-73ea02b2-system.ai.glm-5-2",
                "system.ai.claude-opus-4-1",
            ],
            model_id_to_display_name={},
            model_id_to_limits={
                "system.ai.claude-opus-4-8": (1_000_000, 128_000),
                "anthropic-aigw-481f0baa-system.ai.gpt-6-luna": (922_000, 128_000),
            },
        )

        entries = [ModelServiceEntry("system.ai.gpt-6-luna"), ModelServiceEntry(SONNET)]
        models = copilot.catalog_from_listings(entries, [SONNET], gateway)

        assert [(m.id, m.wire, m.listed_limits) for m in models] == [
            ("system.ai.claude-opus-4-8", "anthropic", (1_000_000, 128_000)),
            ("system.ai.gpt-6-luna", "responses", (922_000, 128_000)),
        ]

    def test_gpt_models_the_anthropic_route_leaves_out_are_still_offered(self):
        gateway = AnthropicModelCatalog(
            model_ids=["system.ai.claude-opus-4-8", "system.ai.gpt-6-luna"],
            model_id_to_display_name={},
        )
        entries = [
            ModelServiceEntry("system.ai.gpt-6-luna", ("openai/v1/responses",)),
            ModelServiceEntry("system.ai.gpt-5-5", ("openai/v1/responses",)),
            ModelServiceEntry("system.ai.gpt-5-1", ("mlflow/v1/chat/completions",)),
        ]

        models = copilot.catalog_from_listings(entries, [], gateway)

        # gpt-5-1 here doesn't serve Responses, the API Copilot would use for it.
        assert [(m.id, m.wire, m.listed_limits) for m in models] == [
            ("system.ai.claude-opus-4-8", "anthropic", None),
            ("system.ai.gpt-6-luna", "responses", None),
            ("system.ai.gpt-5-5", "responses", None),
        ]

    def test_other_models_are_offered_when_listed_with_chat_completions_and_tools(self):
        chat = ("mlflow/v1/chat/completions",)
        gateway = AnthropicModelCatalog(model_ids=[SONNET], model_id_to_display_name={})
        entries = [
            ModelServiceEntry(SONNET, ("anthropic/v1/messages",), True),
            ModelServiceEntry("system.ai.glm-5-2", chat, True),
            ModelServiceEntry("system.ai.grok-4-7", chat, True),
            ModelServiceEntry("system.ai.amazon-ergo-1-0", chat, True),
            ModelServiceEntry("system.ai.no-tools-1", chat, False),
            ModelServiceEntry("system.ai.unknown-tools-1", chat),
            ModelServiceEntry("system.ai.other-route-1", ("openai/v1/responses",), True),
            ModelServiceEntry("system.ai.gpt-oss-120b", chat, True),
            ModelServiceEntry("system.ai.gemini-3-flash", chat, True),
        ]

        for models in (
            copilot.catalog_from_listings(entries, [], gateway),
            copilot.catalog_from_listings(entries, []),
        ):
            assert [(m.id, m.wire) for m in models] == [
                (SONNET, "anthropic"),
                ("system.ai.glm-5-2", "completions"),
                ("system.ai.amazon-ergo-1-0", "completions"),
                ("system.ai.grok-4-7", "completions"),
            ]

    def test_open_models_come_from_the_model_services_listing(self):
        gateway = AnthropicModelCatalog(
            model_ids=[
                "system.ai.claude-opus-4-8",
                "anthropic-aigw-ba377e31-system.ai.kimi-k3",
                "anthropic-aigw-73ea02b2-system.ai.glm-5-2",
            ],
            model_id_to_display_name={},
        )
        entries = [
            ModelServiceEntry("system.ai.glm-5-2", ("mlflow/v1/chat/completions",)),
            ModelServiceEntry(
                "system.ai.deepseek-v4-1-flash-1017", ("mlflow/v1/chat/completions",)
            ),
            ModelServiceEntry("system.ai.kimi-k3-neo", ("mlflow/v1/chat/completions",)),
        ]

        models = copilot.catalog_from_listings(entries, [SONNET], gateway)

        assert [(m.id, m.wire) for m in models] == [
            ("system.ai.claude-opus-4-8", "anthropic"),
            ("system.ai.deepseek-v4-1-flash-1017", "completions"),
            ("system.ai.glm-5-2", "completions"),
            ("system.ai.kimi-k3-neo", "completions"),
        ]

    def test_open_models_dont_stand_in_for_a_missing_gpt_family(self):
        entries = [ModelServiceEntry(SONNET), ModelServiceEntry("system.ai.glm-5-2")]

        models = copilot.catalog_from_listings(entries, [SONNET, GPT, "system.ai.kimi-k3"])

        assert [m.id for m in models] == [SONNET, GPT, "system.ai.glm-5-2"]

    def test_an_anthropic_route_listing_of_only_open_models_falls_back(self):
        gateway = AnthropicModelCatalog(
            model_ids=["anthropic-aigw-ba377e31-system.ai.kimi-k3"], model_id_to_display_name={}
        )

        models = copilot.catalog_from_listings([ModelServiceEntry(GPT)], [SONNET], gateway)

        assert models == catalog(SONNET, GPT)

    def test_an_anthropic_route_listing_without_usable_models_falls_back(self):
        gateway = AnthropicModelCatalog(
            model_ids=[], model_id_to_display_name={}, error_msg="HTTP 404"
        )

        assert copilot.catalog_from_listings(
            [ModelServiceEntry(GPT)], [SONNET], gateway
        ) == catalog(SONNET, GPT)

    def test_no_answer_keeps_the_saved_catalog(self):
        assert copilot.catalog_from_listings(None, []) is None

    def test_an_answer_with_nothing_usable_is_an_empty_catalog(self):
        assert (
            copilot.catalog_from_listings([ModelServiceEntry("system.ai.gemini-3-flash")], []) == []
        )


class TestModelsOfferedByTheirListing:
    """ug saves only ids, so what the listing said must survive a save and a managed list."""

    GROK = "system.ai.grok-4-7"

    @staticmethod
    def _state(*models, **state):
        return {"copilot_catalog": {"models": list(models)}, **state}

    def test_a_saved_model_is_still_offered_at_launch(self):
        models = copilot.copilot_catalog(self._state(SONNET, self.GROK))

        assert [(m.id, m.wire) for m in models] == [
            (SONNET, "anthropic"),
            (self.GROK, "completions"),
        ]

    def test_a_managed_list_can_name_a_discovered_model_only(self):
        state = self._state(
            SONNET, self.GROK, copilot_static_models=[self.GROK, "system.ai.no-tools-1"]
        )

        assert [m.id for m in copilot.copilot_catalog(state)] == [self.GROK]
        assert [model for model, _ in copilot.unservable_static_models(state)] == [
            "system.ai.no-tools-1"
        ]

    @pytest.mark.parametrize("other", [SONNET, GPT, "system.ai.gpt-4-1", "system.ai.glm-5-2"])
    def test_it_is_never_the_default_over_another_model(self, other):
        assert copilot.default_model(self._state(self.GROK, other)) == other


class TestGeminiOnTheAnthropicRoute:
    """The gateway serves some Gemini models on the Anthropic route, the only one Copilot can use
    for Gemini; the listings say which."""

    FLASH = "system.ai.gemini-3-6-flash"
    ARGON = "system.ai.gemini-4-argon"
    CHAT_ONLY = "system.ai.gemini-3-flash"
    MESSAGES = ("mlflow/v1/chat/completions", "anthropic/v1/messages")

    def _entries(self):
        return [
            ModelServiceEntry(self.FLASH, self.MESSAGES, True),
            ModelServiceEntry(SONNET, ("anthropic/v1/messages",), True),
            ModelServiceEntry(self.CHAT_ONLY, ("mlflow/v1/chat/completions",), True),
            ModelServiceEntry("system.ai.glm-5-2", ("mlflow/v1/chat/completions",), True),
            ModelServiceEntry(GPT, ("mlflow/v1/responses",), True),
        ]

    def test_the_model_services_listing_puts_them_last_on_the_anthropic_route(self):
        models = copilot.catalog_from_listings(self._entries(), [])

        assert [(m.id, m.wire) for m in models] == [
            (SONNET, "anthropic"),
            (GPT, "responses"),
            ("system.ai.glm-5-2", "completions"),
            (self.FLASH, "anthropic"),
        ]

    def test_the_anthropic_route_listing_brings_its_gemini_models(self):
        gateway = AnthropicModelCatalog(
            model_ids=[
                "anthropic-aigw-326c0375-system.ai.gemini-3-6-flash",
                "system.ai.claude-opus-4-8",
            ],
            model_id_to_display_name={},
        )

        models = copilot.catalog_from_listings(self._entries(), [], gateway)

        assert [(m.id, m.wire) for m in models] == [
            ("system.ai.claude-opus-4-8", "anthropic"),
            (GPT, "responses"),
            ("system.ai.glm-5-2", "completions"),
            (self.FLASH, "anthropic"),
        ]
        assert models[-1].ref == "databricks/gemini-3-6-flash"

        # The gateway lists Claude but not the Gemini model the UC listing puts on the route.
        claude_only = AnthropicModelCatalog(
            model_ids=["system.ai.claude-opus-4-8"], model_id_to_display_name={}
        )

        models = copilot.catalog_from_listings(self._entries(), [], claude_only)

        assert [(m.id, m.wire) for m in models][-1] == (self.FLASH, "anthropic")
        assert self.CHAT_ONLY not in [m.id for m in models]

    def test_an_anthropic_route_listing_of_only_gemini_models_falls_back(self):
        gateway = AnthropicModelCatalog(
            model_ids=["anthropic-aigw-326c0375-system.ai.gemini-3-6-flash"],
            model_id_to_display_name={},
        )
        entries = [ModelServiceEntry(GPT), ModelServiceEntry(self.FLASH, self.MESSAGES)]

        models = copilot.catalog_from_listings(entries, [SONNET], gateway)

        assert [m.id for m in models] == [SONNET, GPT, self.FLASH]

    def test_a_gemini_model_only_the_gateway_lists_on_the_anthropic_route_is_kept(self):
        gateway = AnthropicModelCatalog(
            model_ids=["anthropic-aigw-326c0375-system.ai.gemini-3-6-flash"],
            model_id_to_display_name={},
        )
        # The UC entry doesn't declare the Anthropic route, or UC refused and only ids came back.
        for flash in (ModelServiceEntry(self.FLASH), self.FLASH):
            models = copilot.catalog_from_listings(
                [ModelServiceEntry(GPT), flash], [SONNET], gateway
            )

            assert [(m.id, m.wire) for m in models][-1] == (self.FLASH, "anthropic")

    def test_a_gemini_model_the_uc_listing_lacks_comes_from_the_gateway(self):
        gateway = AnthropicModelCatalog(
            model_ids=["anthropic-aigw-326c0375-system.ai.gemini-3-6-flash"],
            model_id_to_display_name={},
            model_id_to_limits={"anthropic-aigw-326c0375-system.ai.gemini-3-6-flash": (1000, 100)},
        )

        for entries in ([ModelServiceEntry(GPT)], []):
            models = copilot.catalog_from_listings(entries, [SONNET], gateway)

            assert models is not None
            flash = [model for model in models if model.id == self.FLASH]
            assert [(m.wire, m.listed_limits) for m in flash] == [("anthropic", (1000, 100))]

    def test_they_survive_the_saved_catalog_and_a_managed_list(self):
        saved = copilot.catalog_state(copilot.catalog_from_listings(self._entries(), []))
        state = {"copilot_catalog": saved}

        assert [(m.id, m.wire) for m in copilot.copilot_catalog(state)][-1] == (
            self.FLASH,
            "anthropic",
        )
        managed = {**state, "copilot_static_models": [self.FLASH, self.ARGON]}
        assert copilot.copilot_catalog(managed) == [copilot.CopilotModel(self.FLASH, "anthropic")]
        assert copilot.unservable_static_models(managed) == [
            (self.ARGON, copilot.copilot_exclusion_reason(self.ARGON))
        ]

    def test_one_the_anthropic_route_doesnt_list_says_so(self):
        assert "Anthropic route" in copilot.copilot_exclusion_reason(self.CHAT_ONLY)
        assert copilot.copilot_exclusion_reason(self.FLASH, self.MESSAGES) is None

    @pytest.mark.parametrize("other", [SONNET, GPT, "system.ai.glm-5-2"])
    def test_it_is_never_the_default_over_another_model(self, other):
        state = {"copilot_catalog": {"models": [self.FLASH, other]}}

        assert copilot.default_model(state) == other


class TestCopilotCatalog:
    def test_managed_list_wins_and_skips_what_copilot_cannot_use(self):
        state = {
            "copilot_static_models": [GPT, "system.ai.gemini-3-flash"],
            "copilot_catalog": copilot.catalog_state(catalog(SONNET)),
        }

        assert copilot.copilot_catalog(state) == catalog(GPT)
        assert copilot.unservable_static_models(state) == [
            (
                "system.ai.gemini-3-flash",
                copilot.copilot_exclusion_reason("system.ai.gemini-3-flash"),
            )
        ]

    def test_managed_list_takes_the_limits_discovery_saved(self):
        discovered = [
            copilot.CopilotModel(SONNET, "anthropic"),
            copilot.CopilotModel(GPT, "responses", (922_000, 128_000)),
        ]
        state = {
            "copilot_static_models": [GPT],
            "copilot_catalog": copilot.catalog_state(discovered),
        }

        [model] = copilot.copilot_catalog(state)

        assert model.listed_limits == (922_000, 128_000)
        assert copilot.catalog_model_limits(model) == (794_000, 128_000)

    def test_managed_model_without_saved_limits_keeps_copilots_default(self):
        state = {
            "copilot_static_models": [GPT],
            "copilot_catalog": copilot.catalog_state(catalog(SONNET)),
        }

        [model] = copilot.copilot_catalog(state)

        assert copilot.catalog_model_limits(model) is None

    def test_an_unusable_managed_list_falls_back_to_discovery(self):
        state = {
            "copilot_static_models": ["system.ai.gemini-3-flash"],
            "copilot_catalog": copilot.catalog_state(catalog(SONNET)),
        }

        assert copilot.copilot_catalog(state) == catalog(SONNET)
        assert copilot.unservable_static_models(state) == []

    def test_saved_catalog(self):
        saved = copilot.catalog_state(catalog(SONNET, GPT))

        assert saved["models"] == [SONNET, GPT]
        assert saved["discovered_at"].endswith("+00:00")
        assert copilot.copilot_catalog({"copilot_catalog": saved}) == catalog(SONNET, GPT)

    def test_saved_catalog_keeps_the_listed_limits(self):
        models = [
            copilot.CopilotModel(SONNET, "anthropic"),
            copilot.CopilotModel(GPT, "responses", (922_000, 128_000)),
        ]

        saved = copilot.catalog_state(models)
        restored = copilot.copilot_catalog({"copilot_catalog": saved})

        assert saved["limits"] == {GPT: [922_000, 128_000]}
        assert [m.listed_limits for m in restored] == [None, (922_000, 128_000)]

    def test_malformed_saved_limits_are_ignored(self):
        saved = dict(copilot.catalog_state(catalog(GPT)), limits={GPT: [0, 1], SONNET: "x"})

        restored = copilot.copilot_catalog({"copilot_catalog": saved})

        assert [copilot.catalog_model_limits(m) for m in restored] == [None]

    def test_an_empty_saved_catalog_does_not_revive_older_lists(self):
        state = {"copilot_catalog": copilot.catalog_state([]), "codex_models": [GPT]}
        assert copilot.copilot_catalog(state) == []

    def test_state_from_before_the_catalog_uses_the_claude_and_gpt_lists(self):
        state = {
            "claude_models": {"sonnet": SONNET},
            "codex_models": [GPT, "system.ai.gpt-oss-120b"],
        }
        assert copilot.copilot_catalog(state) == catalog(SONNET, GPT)


class TestResolveCopilotModel:
    MODELS = catalog(SONNET, GPT, "databricks-claude-opus-4-7")

    @pytest.mark.parametrize(
        "requested",
        [
            SONNET,
            "claude-sonnet-5-5",
            "CLAUDE-Sonnet-5-5",
            f"{SONNET}[1m]",
            SONNET_REF,
            f"dbx-anthropic/{SONNET}",
        ],
    )
    def test_accepts_ids_short_names_and_refs(self, requested):
        assert copilot.resolve_copilot_model(requested, self.MODELS).id == SONNET

    def test_accepts_the_databricks_prefix(self):
        assert copilot.resolve_copilot_model("claude-opus-4-7", self.MODELS).id == (
            "databricks-claude-opus-4-7"
        )

    def test_prefers_the_system_ai_id(self):
        models = catalog("databricks-claude-sonnet-5-5", SONNET)
        assert copilot.resolve_copilot_model("claude-sonnet-5-5", models).id == SONNET

    def test_unknown_model_lists_what_is_available(self):
        with pytest.raises(RuntimeError) as error:
            copilot.resolve_copilot_model("system.ai.gemini-3-flash", self.MODELS)

        message = str(error.value)
        assert "Gemini" in message
        assert f"databricks: databricks-claude-opus-4-7, {SONNET}" in message
        assert f"databricks-responses: {GPT}" in message


class TestLaunchModel:
    MODELS = catalog(SONNET, "system.ai.claude-opus-5-5", GPT)

    def test_requested_model_wins(self):
        state = {"copilot_default_model": SONNET}
        assert copilot.launch_model(state, self.MODELS, requested=GPT).id == GPT

    def test_managed_default_then_list(self):
        assert copilot.launch_model({"copilot_default_model": GPT}, self.MODELS).id == GPT
        assert copilot.launch_model({"copilot_static_models": [GPT]}, catalog(GPT)).id == GPT

    @pytest.mark.parametrize(
        ("ids", "expected"),
        [
            ((GPT, "system.ai.claude-opus-5-5", SONNET), SONNET),
            ((GPT, "system.ai.claude-opus-5-5"), "system.ai.claude-opus-5-5"),
            (("system.ai.claude-fable-5", GPT), GPT),
            (("system.ai.kimi-k3", "system.ai.gpt-4o"), "system.ai.gpt-4o"),
            (("system.ai.kimi-k3", "system.ai.claude-fable-5"), "system.ai.claude-fable-5"),
            (("system.ai.kimi-k3",), "system.ai.kimi-k3"),
        ],
    )
    def test_defaults_to_sonnet_then_opus_then_gpt(self, ids, expected):
        assert copilot.launch_model({}, catalog(*ids)).id == expected

    def test_a_provider_service_starts_on_gpt_before_an_open_model(self):
        models, _ = copilot.build_catalog(
            [("gpt-4o", ()), ("deepseek-v4-1-flash", ()), ("glm-5-2", ())],
            provider_type="openai",
        )

        assert copilot.launch_model({}, models, managed_list=False).id == "gpt-4o"

    def test_an_unavailable_requested_model_warns_and_falls_through(self, capsys):
        model = copilot.launch_model({}, self.MODELS, requested="system.ai.gemini-3-flash")

        assert model.id == SONNET
        assert "gemini-3-flash isn't available in ug copilot" in capsys.readouterr().out

    def test_default_model_is_quiet(self, capsys):
        assert copilot.default_model({"copilot_default_model": "missing"}) is None

    def test_a_managed_models_list_picks_the_start_model(self):
        assert copilot.launch_model({"copilot_models": [GPT]}, self.MODELS).id == GPT

    def test_an_unservable_managed_entry_is_skipped_without_a_second_warning(self, capsys):
        state = {"copilot_static_models": ["system.ai.gemini-3-flash", GPT]}

        assert copilot.launch_model(state, catalog(GPT)).id == GPT
        assert "isn't available" not in capsys.readouterr().out

    def test_a_repeated_candidate_warns_once(self, capsys):
        state = {"copilot_default_model": "system.ai.missing"}

        copilot.launch_model(state, self.MODELS, requested="system.ai.missing")

        assert capsys.readouterr().out.count("isn't available") == 1
        state = {"copilot_default_model": "missing", "codex_models": [GPT]}
        assert copilot.default_model(state) == GPT
        assert capsys.readouterr().out == ""


class TestRewriteModelArgs:
    MODELS = catalog(SONNET, GPT)

    @pytest.mark.parametrize(
        "args",
        [["--model", GPT], [f"--model={GPT}"], ["-m", "gpt-5-4"], ["--model", SONNET, "-m", GPT]],
    )
    def test_rewrites_to_the_registry_ref(self, args):
        rewritten, selected = copilot.rewrite_model_args(["-p", "hi", *args], self.MODELS)

        assert selected == copilot.CopilotModel(GPT, "responses")
        assert rewritten[:2] == ["-p", "hi"]
        assert rewritten[-2:] == ["--model", GPT_REF]

    def test_leaves_arguments_after_the_separator(self):
        rewritten, selected = copilot.rewrite_model_args(["--", "--model", "x"], self.MODELS)
        assert (rewritten, selected) == (["--", "--model", "x"], None)

    def test_unknown_model_raises(self):
        with pytest.raises(RuntimeError, match="isn't available"):
            copilot.rewrite_model_args(["--model", "system.ai.claude-opus-4-1"], self.MODELS)


class TestCopilotCatalogModelId:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("system.ai.claude-sonnet-5-5", "claude-sonnet-5.5"),
            ("system.ai.claude-opus-4-7[1m]", "claude-opus-4.7"),
            ("system.ai.claude-sonnet-5", "claude-sonnet-5"),
            ("system.ai.claude-haiku-4-5", "claude-haiku-4.5"),
            ("system.ai.claude-haiku-5-5", "claude-sonnet-5.5"),
            ("databricks-claude-sonnet-4-6", "claude-sonnet-4.6"),
            ("claude-sonnet-4-5-20250929", "claude-sonnet-4.5"),
            ("us.anthropic.claude-sonnet-4-6", "claude-sonnet-4.6"),
            ("claude-sonnet-4-5@20250929", "claude-sonnet-4.5"),
            ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4.5"),
            ("global.anthropic.claude-opus-4-8", "claude-opus-4.8"),
            ("anthropic.claude-opus-4-8", "claude-opus-4.8"),
            ("anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4.5"),
        ],
    )
    def test_maps_claude_ids(self, model, expected):
        assert copilot.copilot_catalog_model_id(model) == expected

    def test_other_models_have_no_catalog_id(self):
        assert copilot.copilot_catalog_model_id(GPT) is None


class TestSystemAiClaudeModel:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("system.ai.claude-opus-5-5", "claude-opus-5-5"),
            ("system.ai.claude-sonnet-5[1m]", "claude-sonnet-5"),
            ("system.ai.claude-opus-4-7[foo.bar]", "claude-opus-4-7"),
            ("anthropic-aigw-1234abcd-system.ai.claude-haiku-5-5", "claude-haiku-5-5"),
            ("system.ai.claude-haiku-4-5-20251001", "claude-haiku-4-5"),
            ("System.AI.Claude-Opus-5-5", "claude-opus-5-5"),
            ("system.ai.claude-mythos-1", "claude-mythos-1"),
        ],
    )
    def test_returns_the_claude_model_behind_system_ai_ids(self, model, expected):
        assert copilot.system_ai_claude_model(model) == expected

    @pytest.mark.parametrize(
        "model",
        [
            "system.ai.claude-sonnet",
            "system.ai.claude-opus-9-admin",
            "system.ai.claude-fable-old",
            "main.models.claude-sonnet-5",
            "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
            "claude-haiku-4-5",
            "system.ai.gpt-5",
            "main.models.my-endpoint",
            "main.default.leelly",
            "databricks-claude-haiku-4-5",
        ],
    )
    def test_other_models_behave_as_themselves(self, model):
        assert copilot.system_ai_claude_model(model) is None


class TestClassifyProviderModel:
    @pytest.mark.parametrize(
        ("model", "provider_type", "wire"),
        [
            ("claude-sonnet-5", "anthropic", "anthropic"),
            ("us.anthropic.claude-sonnet-4-6", "amazon_bedrock", "anthropic"),
            ("anthropic.claude-opus-4-8", "bedrock_mantle", "anthropic"),
            ("us.openai.gpt-5.6-sol", "amazon_bedrock", "responses"),
            ("openai.gpt-5.6-luna", "bedrock_mantle", "responses"),
            ("deepseek.v3.2", "amazon_bedrock", "completions"),
            ("us.zai.glm-5.3", "amazon_bedrock", "completions"),
            ("moonshotai.kimi-k2.5", "bedrock_mantle", "completions"),
            ("openai.gpt-oss-120b", "bedrock_mantle", "completions"),
            ("gpt-5.5", "openai", "responses"),
            ("gpt-5-nano", "openai", "responses"),
            ("o3-mini", "openai", "responses"),
            ("gpt-4o", "azure_openai", "completions"),
            ("my-gpt4o-deployment", "azure_openai", "completions"),
            ("claude-opus-4-8", "microsoft_foundry", "anthropic"),
            ("gpt-5-nano", "microsoft_foundry", "responses"),
            ("deepseek", "microsoft_foundry", "completions"),
        ],
    )
    def test_provider_type_and_id_decide_the_wire(self, model, provider_type, wire):
        assert copilot.classify_model(model, provider_type=provider_type) == (wire, None)

    def test_declared_non_chat_apis_exclude(self):
        wire, why = copilot.classify_model(
            "embed-v-4-0", ["openai/v1/embeddings"], provider_type="openai"
        )

        assert wire is None
        assert "isn't a chat model" in why
        assert copilot.classify_model(
            "gpt-5.2-chat", ["openai/v1/chat/completions"], provider_type="azure_openai"
        ) == ("responses", None)

    def test_a_gemini_enterprise_target_uses_chat_completions_by_its_declared_api(self):
        gemini = ["gemini/v1/generateContent", "gemini/v1/streamGenerateContent"]

        for model in ("gemini-2.5-flash", "my-tuned-model"):
            assert copilot.classify_model(model, gemini, provider_type="gemini_enterprise") == (
                "completions",
                None,
            )
        assert copilot.classify_model("gemini-2.5-flash", provider_type="gemini_enterprise") == (
            "completions",
            None,
        )

    @pytest.mark.parametrize("model", ["gemini-3-pro-image", "gemini-embedding-001"])
    def test_a_gemini_enterprise_target_that_isnt_a_chat_model_is_excluded(self, model):
        wire, why = copilot.classify_model(model, provider_type="gemini_enterprise")

        assert wire is None
        assert "isn't a chat model" in why

    def test_a_gemini_enterprise_target_without_the_gemini_api_is_excluded(self):
        wire, why = copilot.classify_model(
            "claude-sonnet-4-6", ["anthropic/v1/messages"], provider_type="gemini_enterprise"
        )

        assert wire is None
        assert "anthropic/v1/messages" in why

    @pytest.mark.parametrize(
        ("model", "provider_type", "reason"),
        [
            ("us.anthropic.claude-sonnet-4-6", "openai", None),
            ("gpt-5.5", "anthropic", "Claude models"),
        ],
    )
    def test_unusable_models_say_why(self, model, provider_type, reason):
        wire, why = copilot.classify_model(model, provider_type=provider_type)
        if reason is None:
            assert wire == "completions"
        else:
            assert wire is None
            assert reason in why


def provider_models(models, provider_type, api_types=None):
    api_types = api_types or {}
    return copilot.build_catalog(
        ((model, api_types.get(model, ())) for model in models), provider_type=provider_type
    )


class TestBuildProviderCatalog:
    def test_keeps_usable_models_in_catalog_order_and_reports_the_rest(self):
        models, skipped = provider_models(
            ["gpt-4o", "text-embedding-3-small", "gpt-5.5", "gpt-5.5"],
            "openai",
            {"text-embedding-3-small": ["openai/v1/embeddings"]},
        )

        assert [(m.id, m.wire) for m in models] == [
            ("gpt-5.5", "responses"),
            ("gpt-4o", "completions"),
        ]
        assert skipped == [
            ("text-embedding-3-small", "it isn't a chat model (it serves openai/v1/embeddings)")
        ]

    def test_foundry_claude_uses_anthropic_whatever_it_declares(self):
        chat = ["openai/v1/chat/completions"]
        models, skipped = provider_models(
            ["deepseek", "claude-opus-4-8"],
            "microsoft_foundry",
            {"deepseek": chat, "claude-opus-4-8": chat},
        )

        assert [(m.id, m.wire) for m in models] == [
            ("claude-opus-4-8", "anthropic"),
            ("deepseek", "completions"),
        ]
        assert skipped == []

    def test_orders_dotted_provider_versions_newest_first(self):
        models, _ = provider_models(
            ["gpt-5", "gpt-5.6", "gpt-5.1", "gpt-5.5", "o1", "o4-mini", "o3"], "openai"
        )

        assert [m.id for m in models] == [
            "gpt-5.6",
            "gpt-5.5",
            "gpt-5.1",
            "gpt-5",
            "o4-mini",
            "o3",
            "o1",
        ]


def _stub_provider_service(monkeypatch, service, *, listed=(), listing_error=None):
    monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **_: "dbx-token")
    seen = {}

    def resolve(tool, name, workspace, token):
        seen["resolve"] = (tool, name, workspace, token)
        return (dict(service, name=name), None) if service else (None, f"'{name}' was not found.")

    def list_models(workspace, token, service_name, provider_type, *, every_api=False):
        seen["listing"] = (service_name, provider_type)
        seen["every_api"] = every_api
        return list(listed), listing_error

    monkeypatch.setattr(copilot, "resolve_provider_service", resolve)
    monkeypatch.setattr(copilot, "list_provider_service_models", list_models)
    return seen


MPS = "main.default.anthropic_mps"


class TestProviderCatalog:
    def test_uses_the_declared_targets(self, monkeypatch):
        seen = _stub_provider_service(
            monkeypatch,
            {"provider_type": "anthropic", "targets": ["claude-sonnet-5", "claude-opus-5"]},
        )

        models = copilot.provider_service_catalog({"workspace": WS}, MPS, None)

        assert [m.id for m in models] == ["claude-opus-5", "claude-sonnet-5"]
        assert seen["resolve"] == ("copilot", MPS, WS, "dbx-token")
        assert "anthropic_listing" not in seen

    def test_allow_all_adds_the_gateway_listing_to_the_start_model(self, monkeypatch):
        seen = _stub_provider_service(
            monkeypatch,
            {"provider_type": "amazon_bedrock", "targets": [], "allow_all_targets": True},
            listed=["anthropic.claude-opus-4-8"],
        )

        models = copilot.provider_service_catalog(
            {"workspace": WS}, MPS, "us.anthropic.claude-sonnet-4-6"
        )

        assert [m.id for m in models] == [
            "anthropic.claude-opus-4-8",
            "us.anthropic.claude-sonnet-4-6",
        ]
        assert seen["listing"] == (MPS, "amazon_bedrock")
        # Copilot speaks Messages and OpenAI APIs, so it takes every catalog's models.
        assert seen["every_api"] is True

    @pytest.mark.parametrize("tool", ["copilot", "vscode"])
    def test_allow_all_adds_the_managed_default_for_the_cli_and_vscode(self, monkeypatch, tool):
        _stub_provider_service(
            monkeypatch,
            {"provider_type": "anthropic", "targets": [], "allow_all_targets": True},
            listed=["claude-opus-5"],
        )
        state = {"workspace": WS, "copilot_default_model": "claude-sonnet-5"}

        models = copilot.provider_service_catalog(state, MPS, None, tool=tool)

        assert sorted(m.id for m in models) == ["claude-opus-5", "claude-sonnet-5"]

    def test_allow_all_openai_takes_a_provider_ref_as_the_start_model(self, monkeypatch):
        seen = _stub_provider_service(
            monkeypatch,
            {"provider_type": "openai", "targets": [], "allow_all_targets": True},
            listed=["gpt-5.5", "gpt-4o"],
        )

        models = copilot.provider_service_catalog({"workspace": WS}, MPS, "dbx-responses/gpt-5.5")

        assert [(m.id, m.wire) for m in models] == [
            ("gpt-5.5", "responses"),
            ("gpt-4o", "completions"),
        ]
        assert seen["listing"] == (MPS, "openai")

    def test_allow_all_starts_on_the_requested_model_when_listing_fails(self, monkeypatch, capsys):
        _stub_provider_service(
            monkeypatch,
            {"provider_type": "openai", "targets": [], "allow_all_targets": True},
            listing_error="HTTP 503 Service Unavailable",
        )

        models = copilot.provider_service_catalog({"workspace": WS}, MPS, "gpt-5.5")

        assert [m.id for m in models] == ["gpt-5.5"]
        assert "HTTP 503" in capsys.readouterr().out

    def test_allow_all_without_a_start_model_registers_the_listing(self, monkeypatch):
        _stub_provider_service(
            monkeypatch,
            {"provider_type": "anthropic", "targets": [], "allow_all_targets": True},
            listed=["claude-opus-5", "claude-sonnet-5"],
        )

        models = copilot.provider_service_catalog({"workspace": WS}, MPS, None)

        assert [m.id for m in models] == ["claude-opus-5", "claude-sonnet-5"]
        assert copilot.launch_model({}, models, warn=False).id == "claude-sonnet-5"

    def test_allow_all_with_an_empty_listing_asks_for_a_model(self, monkeypatch):
        _stub_provider_service(
            monkeypatch, {"provider_type": "anthropic", "targets": [], "allow_all_targets": True}
        )

        with pytest.raises(RuntimeError, match="has no models Copilot can use.*--model"):
            copilot.provider_service_catalog({"workspace": WS}, MPS, None)

    def test_no_usable_model_lists_the_reasons(self, monkeypatch):
        _stub_provider_service(
            monkeypatch,
            {
                "provider_type": "openai",
                "targets": ["text-embedding-3-large"],
                "target_api_types": {"text-embedding-3-large": ("openai/v1/embeddings",)},
            },
        )

        with pytest.raises(RuntimeError, match=r"text-embedding-3-large \(it isn't a chat model"):
            copilot.provider_service_catalog({"workspace": WS}, MPS, None)

    def test_a_gemini_enterprise_service_offers_its_gemini_api_targets(self, monkeypatch):
        gemini = ("gemini/v1/generateContent",)
        _stub_provider_service(
            monkeypatch,
            {
                "provider_type": "gemini_enterprise",
                "targets": ["gemini-2.5-flash", "claude-sonnet-4-6"],
                "target_api_types": {
                    "gemini-2.5-flash": gemini,
                    "claude-sonnet-4-6": ("anthropic/v1/messages",),
                },
            },
        )

        models = copilot.provider_service_catalog({"workspace": WS}, MPS, None)

        assert [(m.id, m.wire) for m in models] == [("gemini-2.5-flash", "completions")]

    @pytest.mark.parametrize("provider_type", ["amazon_bedrock", "bedrock_mantle"])
    def test_a_bedrock_service_offers_its_gpt_and_open_models(self, monkeypatch, provider_type):
        _stub_provider_service(
            monkeypatch,
            {
                "provider_type": provider_type,
                "targets": ["anthropic.claude-opus-4-8", "openai.gpt-5.6-sol", "deepseek.v3.2"],
            },
        )

        models = copilot.provider_service_catalog({"workspace": WS}, MPS, "deepseek.v3.2")

        assert [(m.id, m.wire) for m in models] == [
            ("anthropic.claude-opus-4-8", "anthropic"),
            ("openai.gpt-5.6-sol", "responses"),
            ("deepseek.v3.2", "completions"),
        ]
        assert copilot.resolve_copilot_model("deepseek.v3.2", models).wire == "completions"

    def test_a_partly_failed_listing_keeps_its_models_and_warns(self, monkeypatch, capsys):
        _stub_provider_service(
            monkeypatch,
            {"provider_type": "amazon_bedrock", "targets": [], "allow_all_targets": True},
            listed=["deepseek.v3.2"],
            listing_error="Claude listing: HTTP 403 Forbidden",
        )

        models = copilot.provider_service_catalog({"workspace": WS}, MPS, None)

        assert [m.id for m in models] == ["deepseek.v3.2"]
        out = " ".join(capsys.readouterr().out.split())
        assert "may be missing: Claude listing: HTTP 403 Forbidden" in out

    def test_a_failed_listing_without_a_model_asks_for_one(self, monkeypatch):
        _stub_provider_service(
            monkeypatch,
            {"provider_type": "amazon_bedrock", "targets": [], "allow_all_targets": True},
            listing_error="HTTP 503 Service Unavailable",
        )

        with pytest.raises(RuntimeError, match="Could not list the models.*--model"):
            copilot.provider_service_catalog({"workspace": WS}, MPS, None)

    def test_a_requested_model_the_service_cant_serve_gives_the_services_reason(self, monkeypatch):
        _stub_provider_service(
            monkeypatch,
            {
                "provider_type": "openai",
                "targets": ["gpt-5.5", "text-embedding-3-large"],
                "target_api_types": {"text-embedding-3-large": ("openai/v1/embeddings",)},
            },
        )

        with pytest.raises(RuntimeError) as raised:
            copilot.provider_service_catalog({"workspace": WS}, MPS, "text-embedding-3-large")

        assert "it isn't a chat model" in str(raised.value)
        assert "supports Claude, GPT" not in str(raised.value)

    def test_warns_about_skipped_models(self, monkeypatch, capsys):
        _stub_provider_service(
            monkeypatch,
            {
                "provider_type": "openai",
                "targets": ["gpt-5.5", "text-embedding-3-large"],
                "target_api_types": {"text-embedding-3-large": ("openai/v1/embeddings",)},
            },
        )

        copilot.provider_service_catalog({"workspace": WS}, MPS, None)

        assert "text-embedding-3-large" in capsys.readouterr().out

    def test_invalid_service_raises_its_error(self, monkeypatch):
        _stub_provider_service(monkeypatch, None)

        with pytest.raises(RuntimeError, match="was not found"):
            copilot.provider_service_catalog({"workspace": WS}, MPS, None)


def _model_service(*models):
    """A UC model service whose routing has one live pay-per-token destination per model."""
    return {
        "config": {
            "routing": {
                "destinations": [
                    {"traffic_percentage": 100, "pay_per_token_config": {"model": f"models/{m}"}}
                    for m in models
                ]
            }
        }
    }


def _stub_location(
    monkeypatch, model_ids, error=None, services=None, listed=(), listing_error=None, cached=None
):
    monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **_: "dbx-token")
    monkeypatch.setattr(copilot, "cached_model_service_entries", lambda workspace, token: cached)
    seen = {"looked_up": []}

    def uc_listing(workspace, token, *, parent_schema, view, gateway_fallback):
        seen["uc_listing"] = (parent_schema, view)
        assert not gateway_fallback
        if isinstance(listed, Exception):
            raise listed
        return list(listed), listing_error

    monkeypatch.setattr(copilot, "list_model_service_entries", uc_listing)

    def model_service(name, workspace, token, *, timeout):
        seen["looked_up"].append(name)
        service = (services or {}).get(name)
        return (service, None) if service else (None, "not found")

    monkeypatch.setattr(copilot, "get_model_service", model_service)

    def anthropic_catalog(workspace, token, *, parent_schema):
        seen["parent_schema"] = parent_schema
        return AnthropicModelCatalog(
            model_ids=list(model_ids), model_id_to_display_name={}, error_msg=error
        )

    monkeypatch.setattr(copilot, "list_anthropic_model_catalog", anthropic_catalog)
    return seen


class TestLocationCatalog:
    def test_registers_the_schemas_services_by_full_name(self, monkeypatch):
        seen = _stub_location(
            monkeypatch,
            [
                "anthropic-aigw-1a2b3c4d-main.ucode.claude_haiku",
                "main.ucode.claude-sonnet-4-6",
                "anthropic-aigw-0f0f0f0f-main.ucode.gpt-5-6-luna",
                "main.ucode.claude-opus-4-1",
            ],
        )

        models = copilot.location_catalog({"workspace": WS}, "main.ucode")

        assert [(m.id, m.wire) for m in models] == [
            ("main.ucode.claude-sonnet-4-6", "anthropic"),
            ("main.ucode.claude_haiku", "anthropic"),
            ("main.ucode.gpt-5-6-luna", "responses"),
        ]
        assert seen["parent_schema"] == "main.ucode"

    def test_a_service_named_like_no_model_takes_its_claude_settings_from_the_model_behind_it(
        self, monkeypatch
    ):
        seen = _stub_location(
            monkeypatch,
            [
                "anthropic-aigw-1a2b3c4d-main.ucode.claude_sonnet",
                "main.ucode.gpt_luna",
                "main.ucode.claude-haiku-4-5",
            ],
            services={
                "main.ucode.claude_sonnet": _model_service(
                    "system.ai.databricks-claude-sonnet-4-6"
                ),
                "main.ucode.gpt_luna": _model_service("system.ai.databricks-gpt-6-luna"),
            },
        )

        models = copilot.location_catalog({"workspace": WS}, "main.ucode")
        entries = {
            entry["wireModel"]: entry
            for entry in copilot.render_providers_config(models, PROXY, "secret")["models"]
        }

        # Copilot sends `temperature` to a model it can't place, which newer Claude models reject.
        assert entries["main.ucode.claude_sonnet"]["modelId"] == "claude-sonnet-4.6"
        assert entries["main.ucode.claude_sonnet"]["maxPromptTokens"] == 872_000
        assert "modelId" not in entries["main.ucode.gpt_luna"]
        assert entries["main.ucode.claude-haiku-4-5"]["modelId"] == "claude-haiku-4.5"
        assert sorted(seen["looked_up"]) == ["main.ucode.claude_sonnet", "main.ucode.gpt_luna"]

    def test_a_service_lookup_that_fails_keeps_the_service_as_listed(self, monkeypatch):
        _stub_location(monkeypatch, ["main.ucode.claude_sonnet"])

        [model] = copilot.location_catalog({"workspace": WS}, "main.ucode")

        assert model.served_model is None
        [entry] = copilot.render_providers_config([model], PROXY, "secret")["models"]
        assert "modelId" not in entry

    def test_a_service_takes_images_when_the_schemas_full_listing_says_so(self, monkeypatch):
        seen = _stub_location(
            monkeypatch,
            ["main.ucode.vision", "main.ucode.text_only", "main.ucode.unreported"],
            listed=[
                ModelServiceEntry("main.ucode.vision", image_input=True),
                ModelServiceEntry("main.ucode.text_only", image_input=False),
                ModelServiceEntry("main.ucode.unreported"),
            ],
        )

        models = copilot.location_catalog({"workspace": WS}, "main.ucode", with_images=True)
        rendered = copilot.render_providers_config(models, PROXY, "secret")["models"]
        vision = {
            entry["wireModel"]: entry.get("capabilities", {}).get("supports", {}).get("vision")
            for entry in rendered
        }

        assert vision == {
            "main.ucode.vision": True,
            "main.ucode.text_only": None,
            "main.ucode.unreported": None,
        }
        assert seen["uc_listing"] == ("main.ucode", "FULL")

    @pytest.mark.parametrize(
        "failure",
        [
            {"listed": OSError("connection reset")},
            {"listed": ValueError("bad JSON")},
            {"listing_error": "model-services listing failed: HTTP 503"},
        ],
    )
    def test_a_failed_uc_listing_still_launches_without_images(
        self, monkeypatch, metrics_recorder, failure
    ):
        _stub_location(monkeypatch, ["main.ucode.vision"], **failure)

        [model] = copilot.location_catalog({"workspace": WS}, "main.ucode", with_images=True)

        assert model.id == "main.ucode.vision"
        assert not model.image_input
        [labels] = [
            labels
            for _, labels in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
            if labels["operation"] == metrics.MODEL_SERVICE_DISCOVERY_OPERATION
        ]
        assert labels["continued_with_fallback"] is True

    def test_a_uc_listing_that_never_answers_doesnt_hold_the_launch(self, monkeypatch):
        _stub_location(monkeypatch, ["main.ucode.vision"])
        release = threading.Event()

        def stuck(workspace, token, *, parent_schema, view, gateway_fallback):
            release.wait(10)
            return [], None

        monkeypatch.setattr(copilot, "list_model_service_entries", stuck)
        monkeypatch.setattr(copilot, "LOCATION_LISTING_SECONDS", 0.01)
        try:
            [model] = copilot.location_catalog({"workspace": WS}, "main.ucode", with_images=True)
        finally:
            release.set()

        assert model.id == "main.ucode.vision"
        assert not model.image_input

    def test_only_a_launch_that_asks_for_images_lists_the_schema(self, monkeypatch):
        seen = _stub_location(
            monkeypatch,
            ["main.ucode.vision"],
            listed=[ModelServiceEntry("main.ucode.vision", image_input=True)],
        )

        [model] = copilot.location_catalog({"workspace": WS}, "main.ucode")

        assert "uc_listing" not in seen
        assert not model.image_input

    def test_system_ai_takes_its_image_marks_from_the_cached_listing(self, monkeypatch):
        seen = _stub_location(
            monkeypatch,
            ["system.ai.vision"],
            cached=[ModelServiceEntry("system.ai.vision", image_input=True)],
        )

        [model] = copilot.location_catalog({"workspace": WS}, "system.ai", with_images=True)

        assert "uc_listing" not in seen
        assert model.image_input

    def test_system_ai_lists_its_image_marks_when_nothing_is_cached(self, monkeypatch):
        seen = _stub_location(
            monkeypatch,
            ["system.ai.vision"],
            listed=[ModelServiceEntry("system.ai.vision", image_input=True)],
        )

        [model] = copilot.location_catalog({"workspace": WS}, "system.ai", with_images=True)

        assert seen["uc_listing"] == ("system.ai", None)
        assert model.image_input

    def test_a_copilot_launch_on_a_location_registers_its_image_models_with_vision(
        self, monkeypatch
    ):
        _stub_location(
            monkeypatch,
            ["main.ucode.vision"],
            listed=[ModelServiceEntry("main.ucode.vision", image_input=True)],
        )

        models = copilot._session_catalog({"workspace": WS}, [], None, "main.ucode")
        [entry] = copilot.render_providers_config(models, PROXY, "secret")["models"]

        assert entry["capabilities"]["supports"]["vision"] is True

    def test_an_empty_schema_says_so(self, monkeypatch):
        _stub_location(monkeypatch, [], error="Unity Gateway returned no Anthropic model ids")

        with pytest.raises(RuntimeError, match="no model services to use in main.ucode"):
            copilot.location_catalog({"workspace": WS}, "main.ucode")


OVERFLOW = (
    b'{"error_code":"BAD_REQUEST","message":"{\\"error\\":\\"Input exceeds the model\'s maximum'
    b' context length. Reduce the length of the input messages.\\"}"}'
)


class TestRecognizableContextOverflow:
    def test_puts_copilots_words_before_the_gateways(self):
        rewritten = copilot.recognizable_context_overflow(OVERFLOW)

        assert rewritten == OVERFLOW.replace(b"Input exceeds", b"prompt is too long: Input exceeds")
        inner = json.loads(json.loads(rewritten)["message"])
        assert inner["error"].startswith("prompt is too long: Input exceeds")

    def test_the_runtime_wording_too(self):
        body = (
            b'{"message":"The input (1100000 tokens) is longer than the model\'s context length'
            b' (1048576 tokens)."}'
        )

        assert copilot.recognizable_context_overflow(body) == body.replace(
            b"The input", b"prompt is too long: The input"
        )

    @pytest.mark.parametrize(
        "body",
        [
            b'{"error":{"message":"prompt is too long: 210000 tokens > 200000 maximum"}}',
            b'{"error_code":"BAD_REQUEST","message":"max_tokens exceeds the limit"}',
            b"\xff\xfe",
        ],
    )
    def test_other_bodies_are_relayed_unchanged(self, body):
        assert copilot.recognizable_context_overflow(body) is None


class TestCopilotModelLimits:
    @pytest.mark.parametrize(
        ("model", "tokens"),
        [
            ("system.ai.claude-sonnet-5-5", (1_000_000, 128_000)),
            ("system.ai.claude-haiku-5-5", (1_000_000, 128_000)),
            ("system.ai.claude-opus-4-8", (1_000_000, 128_000)),
            ("system.ai.claude-opus-6", (1_000_000, 128_000)),
            ("system.ai.claude-sonnet-4-6", (1_000_000, 128_000)),
            ("system.ai.claude-haiku-4-5", (200_000, 32_000)),
            ("system.ai.claude-sonnet-4-5", (200_000, 32_000)),
            ("system.ai.claude-opus-4-5", (200_000, 32_000)),
            ("system.ai.claude-opus-4-1", (200_000, 32_000)),
            ("system.ai.claude-opus-4-0", (200_000, 32_000)),
        ],
    )
    def test_claude_token_limits_by_name(self, model, tokens):
        assert copilot.claude_token_limits(model) == tokens

    def test_gpt_has_no_limits_by_name(self):
        assert copilot.claude_token_limits(GPT) is None

    def test_claude_prompt_leaves_room_for_the_output(self):
        model = copilot.CopilotModel(SONNET, "anthropic")

        assert copilot.catalog_model_limits(model) == (872_000, 128_000)

    def test_listed_limits_win_over_the_name(self):
        model = copilot.CopilotModel(SONNET, "anthropic", (200_000, 64_000))

        assert copilot.catalog_model_limits(model) == (136_000, 64_000)

    def test_gpt_prompt_leaves_room_for_the_output(self):
        model = copilot.CopilotModel(GPT, "responses", (922_000, 128_000))

        assert copilot.catalog_model_limits(model) == (794_000, 128_000)

    def test_gpt_without_listed_limits_keeps_copilots_defaults(self):
        assert copilot.catalog_model_limits(copilot.CopilotModel(GPT, "responses")) is None

    @pytest.mark.parametrize(
        "model",
        ["system.ai.glm-5-3", "system.ai.kimi-k3-1-pro", "deepseek-v4-1-flash", "glm-9"],
    )
    def test_open_models_keep_the_prompt_well_inside_their_window(self, model):
        limits = copilot.catalog_model_limits(copilot.CopilotModel(model, "completions"))

        assert limits == (687_000, 32_000)

    def test_a_listed_output_that_fills_the_window_is_ignored(self):
        model = copilot.CopilotModel(SONNET, "anthropic", (64_000, 64_000))

        assert copilot.catalog_model_limits(model) is None


class TestRenderProvidersConfig:
    def test_readable_labels_preserve_model_and_wire_identity(self):
        models = catalog("main.team.provider.anthropic.claude-sonnet-5", GPT)

        entries = copilot.render_providers_config(models, PROXY, "secret")["models"]

        assert {entry["wireModel"]: entry["name"] for entry in entries} == {
            "main.team.provider.anthropic.claude-sonnet-5": "Claude Sonnet 5",
            GPT: "GPT 5.4",
        }
        assert [entry["id"] for entry in entries] == [
            "main.team.provider.anthropic.claude-sonnet-5",
            "gpt-5-4",
        ]
        assert entries[0]["modelId"] == "claude-sonnet-5"

    def test_direct_provider_retains_raw_region_distinctions(self):
        ids = ["us.anthropic.claude-sonnet-5", "eu.anthropic.claude-sonnet-5"]
        models = [copilot.CopilotModel(model_id, "anthropic") for model_id in ids]

        entries = copilot.render_providers_config(models, PROXY, "secret", provider_service=MPS)[
            "models"
        ]

        assert [entry["name"] for entry in entries] == ids
        assert [entry["wireModel"] for entry in entries] == ids

    def test_duplicate_labels_keep_distinct_exact_ids(self):
        ids = ["main.team_a.provider.openai.gpt-5.5", "main.team_b.provider.openai.gpt-5.5"]
        models = [copilot.CopilotModel(model_id, "responses") for model_id in ids]

        entries = copilot.render_providers_config(models, PROXY, "secret")["models"]

        assert [entry["name"] for entry in entries] == ids
        assert [entry["id"] for entry in entries] == ids
        assert [entry["wireModel"] for entry in entries] == ids

    def test_one_provider_per_wire_in_use_on_the_proxy(self):
        config = copilot.render_providers_config(catalog(SONNET, GPT), PROXY, "secret")

        assert config["providers"] == [
            {
                "name": "databricks",
                "type": "anthropic",
                "baseUrl": f"{PROXY}/ai-gateway/anthropic",
                "bearerToken": "secret",
            },
            {
                "name": "databricks-responses",
                "type": "openai",
                "wireApi": "responses",
                "baseUrl": f"{PROXY}/ai-gateway/mlflow/v1",
                "bearerToken": "secret",
            },
        ]

    def test_completions_provider(self):
        config = copilot.render_providers_config(catalog("system.ai.gpt-4-1"), PROXY, "secret")
        assert [(p["name"], p.get("wireApi")) for p in config["providers"]] == [
            ("databricks-completions", "completions")
        ]

    def test_models_carry_claude_settings_limits_and_reasoning_efforts(self):
        config = copilot.render_providers_config(catalog(SONNET, GPT), PROXY, "secret")

        assert config["models"] == [
            {
                "id": "claude-sonnet-5-5",
                "provider": "databricks",
                "wireModel": SONNET,
                "name": "Claude Sonnet 5.5",
                "modelId": "claude-sonnet-5.5",
                "maxPromptTokens": 872_000,
                "maxOutputTokens": 128_000,
                "capabilities": {
                    "supports": {
                        "reasoningEffort": True,
                        "reasoning_effort": ["low", "medium", "high", "xhigh", "max"],
                    }
                },
            },
            {
                "id": "gpt-5-4",
                "provider": "databricks-responses",
                "wireModel": GPT,
                "name": "GPT 5.4",
                "capabilities": {
                    "supports": {
                        "reasoningEffort": True,
                        "reasoning_effort": ["none", "low", "medium", "high", "xhigh"],
                    }
                },
            },
        ]

    def test_open_models_get_limits_and_no_catalog_id(self):
        config = copilot.render_providers_config(catalog("system.ai.kimi-k3"), PROXY, "secret")

        assert config["models"] == [
            {
                "id": "kimi-k3",
                "provider": "databricks-completions",
                "wireModel": "system.ai.kimi-k3",
                "name": "Kimi K3",
                "maxPromptTokens": 687_000,
                "maxOutputTokens": 32_000,
            }
        ]

    def test_provider_service_routes_every_provider_by_header(self):
        claude, _ = provider_models(["claude-sonnet-4-6"], "anthropic")
        gpt, _ = provider_models(["gpt-5.5", "gpt-4o"], "openai")

        config = copilot.render_providers_config(
            claude + gpt, PROXY, "secret", provider_service=MPS
        )

        assert config["providers"] == [
            {
                "name": "databricks",
                "type": "anthropic",
                "baseUrl": f"{PROXY}/ai-gateway/anthropic",
                "bearerToken": "secret",
                "headers": {"Databricks-Model-Provider-Service": MPS},
            },
            {
                "name": "databricks-responses",
                "type": "openai",
                "wireApi": "responses",
                "baseUrl": f"{PROXY}/ai-gateway/openai/v1",
                "bearerToken": "secret",
                "headers": {"Databricks-Model-Provider-Service": MPS},
            },
            {
                "name": "databricks-completions",
                "type": "openai",
                "wireApi": "completions",
                "baseUrl": f"{PROXY}/ai-gateway/openai/v1",
                "bearerToken": "secret",
                "headers": {"Databricks-Model-Provider-Service": MPS},
            },
        ]

    def test_provider_service_claude_keeps_its_id_and_its_limits(self):
        claude, _ = provider_models(["claude-sonnet-4-6"], "anthropic")

        config = copilot.render_providers_config(claude, PROXY, "secret", provider_service=MPS)

        assert config["models"] == [
            {
                "id": "claude-sonnet-4-6",
                "provider": "databricks",
                "wireModel": "claude-sonnet-4-6",
                "name": "claude-sonnet-4-6",
                "modelId": "claude-sonnet-4.6",
                "maxPromptTokens": 872_000,
                "maxOutputTokens": 128_000,
                "capabilities": {
                    "supports": {
                        "reasoningEffort": True,
                        "reasoning_effort": ["low", "medium", "high", "max"],
                    }
                },
            }
        ]

    def test_models_without_known_efforts_declare_none(self):
        models = [
            copilot.CopilotModel("system.ai.claude-haiku-4-5", "anthropic"),
            copilot.CopilotModel("system.ai.gpt-5-2-codex", "responses"),
            copilot.CopilotModel("main.default.my_service", "responses"),
        ]

        entries = copilot.render_providers_config(models, PROXY, "secret")["models"]

        assert [entry.get("capabilities") for entry in entries] == [None, None, None]

    def test_gpt_gets_its_listed_limits(self):
        model = copilot.CopilotModel(GPT, "responses", (922_000, 128_000))

        config = copilot.render_providers_config([model], PROXY, "secret")

        assert config["models"][0]["maxPromptTokens"] == 794_000
        assert config["models"][0]["maxOutputTokens"] == 128_000

    def test_ids_and_names_stay_full_where_the_short_ones_collide(self):
        opus = "system.ai.claude-opus-5-5"

        config = copilot.render_providers_config(
            catalog(SONNET, "claude-sonnet-5-5", opus), PROXY, "secret"
        )

        assert {m["wireModel"]: (m["id"], m["name"]) for m in config["models"]} == {
            SONNET: (SONNET, SONNET),
            "claude-sonnet-5-5": ("claude-sonnet-5-5", "claude-sonnet-5-5"),
            opus: ("claude-opus-5-5", "Claude Opus 5.5"),
        }
        assert len({f"{m['provider']}/{m['id']}" for m in config["models"]}) == 3


class TestImageInput:
    """Copilot drops an image, a tool result's too, unless the model's row says it takes images."""

    HAIKU = "system.ai.claude-haiku-5-5"
    MINI = "system.ai.gpt-5-4-mini"

    def listings(self) -> tuple[list[ModelServiceEntry], AnthropicModelCatalog]:
        entries = [
            ModelServiceEntry(self.HAIKU, image_input=True),
            ModelServiceEntry(self.MINI, image_input=True),
            ModelServiceEntry(GPT, image_input=False),
            ModelServiceEntry(SONNET),
        ]
        gateway = AnthropicModelCatalog(
            model_ids=[self.HAIKU, SONNET],
            model_id_to_display_name={},
            model_id_to_limits={self.HAIKU: (1_000_000, 128_000)},
        )
        return entries, gateway

    def test_rows_say_vision_for_the_models_the_listing_says_take_images(self):
        entries, gateway = self.listings()
        state = {
            "copilot_catalog": copilot.catalog_state(
                copilot.catalog_from_listings(entries, [], gateway)
            )
        }

        config = copilot.render_providers_config(copilot.copilot_catalog(state), PROXY, "secret")

        supports = {
            m["wireModel"]: m.get("capabilities", {}).get("supports", {}) for m in config["models"]
        }
        assert supports[self.HAIKU] == {
            "reasoningEffort": True,
            "reasoning_effort": ["low", "medium", "high", "xhigh", "max"],
            "vision": True,
        }
        assert supports[self.MINI]["vision"] is True
        assert "vision" not in supports[GPT]
        assert "vision" not in supports[SONNET]

    def test_a_managed_list_takes_what_discovery_saw(self):
        entries, gateway = self.listings()
        discovered = copilot.catalog_from_listings(entries, [], gateway)
        state = {
            "copilot_static_models": [self.MINI, SONNET],
            "copilot_catalog": copilot.catalog_state(discovered),
        }

        assert {m.id: m.image_input for m in copilot.copilot_catalog(state)} == {
            self.MINI: True,
            SONNET: False,
        }

    def test_a_catalog_saved_without_image_input_takes_no_images(self):
        saved = copilot.catalog_state(catalog(self.HAIKU))
        del saved["image_input"]

        [model] = copilot.copilot_catalog({"copilot_catalog": saved})

        assert model.image_input is False


class TestBuildRuntimeEnv:
    def test_points_copilot_at_the_registry(self, tmp_path):
        env = copilot.build_runtime_env(tmp_path / "providers.json", catalog(GPT)[0])

        assert env["COPILOT_PROVIDERS_CONFIG"] == str(tmp_path / "providers.json")
        assert env["COPILOT_MODEL"] == GPT_REF
        assert env["COPILOT_OFFLINE"] == "true"
        assert env["PATH"] == os.environ["PATH"]

    @pytest.mark.parametrize(
        "key",
        [
            "COPILOT_PROVIDERS_CONFIG",
            "COPILOT_PROVIDER_BASE_URL",
            "COPILOT_PROVIDER_BEARER_TOKEN",
            "COPILOT_PROVIDER_API_KEY_COMMAND",
            "COPILOT_PROVIDER_WIRE_MODEL",
        ],
    )
    def test_drops_the_users_own_provider_settings(self, monkeypatch, tmp_path, key):
        monkeypatch.setenv(key, "user-value")
        env = copilot.build_runtime_env(tmp_path / "providers.json", catalog(GPT)[0])
        assert env.get(key) != "user-value"

    def test_tracing_replaces_the_users_own_exporter_settings(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://collector:4318/t")
        monkeypatch.setenv("COPILOT_OTEL_FILE_EXPORTER_PATH", "/tmp/spans")
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "team=ml")
        otel = copilot.otel_env(PROXY, "secret")

        env = copilot.build_runtime_env(tmp_path / "providers.json", catalog(GPT)[0], otel=otel)

        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == f"{PROXY}/ai-gateway/otel"
        assert env["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
        assert env["OTEL_EXPORTER_OTLP_HEADERS"] == "x-api-key=secret"
        assert env["COPILOT_OTEL_ENABLED"] == "true"
        assert "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT" not in env
        assert "COPILOT_OTEL_FILE_EXPORTER_PATH" not in env
        assert env["OTEL_RESOURCE_ATTRIBUTES"] == "team=ml"

    def test_without_tracing_drops_the_users_own_exporter_settings(self, monkeypatch, tmp_path):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector:4318")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer other")
        monkeypatch.setenv("COPILOT_OTEL_ENABLED", "true")
        monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "team=ml")

        env = copilot.build_runtime_env(tmp_path / "providers.json", catalog(GPT)[0])

        assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env
        assert "OTEL_EXPORTER_OTLP_HEADERS" not in env
        assert "COPILOT_OTEL_ENABLED" not in env
        assert env["OTEL_RESOURCE_ATTRIBUTES"] == "team=ml"


class TestSessionRegistry:
    def test_writes_a_private_registry_removed_at_exit(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)

        with copilot.session_registry({"models": ["x"]}) as path:
            assert json.loads(path.read_text(encoding="utf-8")) == {"models": ["x"]}
            assert path.parent == copilot.COPILOT_CONFIG_DIR
            assert path.name.startswith("ug-providers-")
            if os.name != "nt":
                assert path.stat().st_mode & 0o777 == 0o600

        assert not path.exists()
        assert not path.with_suffix(".lock").exists()

    def test_cleanup_holds_the_registries_mutex(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        real_lock, real_release = copilot._registries_lock, copilot.release_file_lock
        held: list[bool] = []
        released_under_mutex: list[bool] = []

        @contextlib.contextmanager
        def tracking_lock():
            with real_lock():
                held.append(True)
                try:
                    yield
                finally:
                    held.pop()

        def tracking_release(lock_file):
            if Path(lock_file.name).name.startswith(copilot._REGISTRY_PREFIX):
                released_under_mutex.append(bool(held))
            real_release(lock_file)

        monkeypatch.setattr(copilot, "_registries_lock", tracking_lock)
        monkeypatch.setattr(copilot, "release_file_lock", tracking_release)

        with copilot.session_registry({}):
            pass

        assert released_under_mutex == [True]

    def test_removed_when_the_session_fails(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)

        with pytest.raises(OSError), copilot.session_registry({}) as path:
            raise OSError("copilot failed")

        assert not path.exists()

    def test_sweep_keeps_live_sessions_and_removes_dead_ones(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        config_dir = copilot.COPILOT_CONFIG_DIR
        config_dir.mkdir(parents=True)
        dead = config_dir / "ug-providers-dead.json"
        dead.write_text("{}", encoding="utf-8")
        dead.with_suffix(".lock").touch()
        unlocked = config_dir / "ug-providers-crashed-before-lock.json"
        unlocked.write_text("{}", encoding="utf-8")
        users_own = config_dir / "providers.json"
        users_own.write_text("{}", encoding="utf-8")

        with copilot.session_registry({}) as live:
            copilot.sweep_session_registries()
            assert live.exists()

        assert not dead.exists()
        assert not dead.with_suffix(".lock").exists()
        assert not unlocked.exists()
        assert users_own.exists()


class TestMcpServerConfig:
    # ucode registers the `ucode mcp-proxy ...` bridge as a `local` (stdio) MCP
    # server; the proxy refreshes the token, so no URL/bearer header here.
    PROXY_ARGV = ["ucode", "mcp-proxy", "--url", f"{WS}/api/2.0/mcp/functions/system/ai"]

    def test_builds_local_server_entry_from_proxy_argv(self):
        entry = copilot.build_mcp_server_entry(self.PROXY_ARGV)

        assert entry == {
            "type": "local",
            "command": self.PROXY_ARGV[0],
            "args": self.PROXY_ARGV[1:],
            "tools": ["*"],
        }

    def test_writes_mcp_server_without_clobbering_existing_config(self, tmp_path, monkeypatch):
        import ucode.agents.copilot as cp_mod
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "mcp-config.json"
        monkeypatch.setattr(cp_mod, "COPILOT_MCP_CONFIG_PATH", config_file)

        config_file.write_text(
            json.dumps(
                {
                    "other": True,
                    "mcpServers": {"old-server": {"type": "stdio", "command": "old"}},
                }
            ),
            encoding="utf-8",
        )

        removed = cp_mod.write_mcp_server_config("github", self.PROXY_ARGV)

        written = json.loads(config_file.read_text())
        assert removed is False
        assert written["other"] is True
        assert written["mcpServers"]["old-server"] == {"type": "stdio", "command": "old"}
        assert written["mcpServers"]["github"] == {
            "type": "local",
            "command": self.PROXY_ARGV[0],
            "args": self.PROXY_ARGV[1:],
            "tools": ["*"],
        }

    def test_reports_replaced_mcp_server(self, tmp_path, monkeypatch):
        import ucode.agents.copilot as cp_mod
        import ucode.config_io as config_io_mod

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        config_file = tmp_path / "mcp-config.json"
        monkeypatch.setattr(cp_mod, "COPILOT_MCP_CONFIG_PATH", config_file)

        config_file.write_text(
            json.dumps({"mcpServers": {"github": {"old": True}}}),
            encoding="utf-8",
        )

        removed = cp_mod.write_mcp_server_config("github", self.PROXY_ARGV)

        assert removed is True
        written = json.loads(config_file.read_text())
        assert written["mcpServers"]["github"]["command"] == self.PROXY_ARGV[0]

    def test_removes_mcp_server_without_clobbering_others(self, tmp_path, monkeypatch):
        import ucode.agents.copilot as cp_mod

        config_file = tmp_path / "mcp-config.json"
        monkeypatch.setattr(cp_mod, "COPILOT_MCP_CONFIG_PATH", config_file)
        config_file.write_text(
            json.dumps(
                {
                    "other": True,
                    "mcpServers": {
                        "github": {"url": "old"},
                        "jira": {"url": "keep"},
                    },
                }
            ),
            encoding="utf-8",
        )

        removed = cp_mod.remove_mcp_server_config("github")

        written = json.loads(config_file.read_text())
        assert removed is True
        assert "github" not in written["mcpServers"]
        assert written["mcpServers"]["jira"] == {"url": "keep"}
        assert written["other"] is True


class TestCopilotUserMcpConfig:
    ENTRY = {"type": "local", "command": "ug", "args": ["mcp-proxy"], "tools": ["*"]}

    def test_honors_copilot_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))

        copilot.write_user_mcp_servers({"svc": self.ENTRY}, set())

        written = json.loads((tmp_path / "copilot-home" / "mcp-config.json").read_text())
        assert written["mcpServers"] == {"svc": self.ENTRY}

    def test_a_config_ug_cannot_parse_is_left_alone(self):
        path = copilot.copilot_mcp_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        jsonc = '{\n  // mine\n  "mcpServers": {"mine": {"x": 1}},\n}\n'
        path.write_text(jsonc, encoding="utf-8")
        copilot.LEGACY_MCP_CONFIG_PATH.write_text(json.dumps({"mcpServers": {"old": self.ENTRY}}))

        with pytest.raises(RuntimeError, match="Remove the comments"):
            copilot.write_user_mcp_servers({"svc": self.ENTRY}, set())

        assert path.read_text(encoding="utf-8") == jsonc
        assert copilot.LEGACY_MCP_CONFIG_PATH.exists()

    def test_failed_write_keeps_the_legacy_side_file(self, monkeypatch):
        def fail(path, payload):
            raise RuntimeError(f"Failed to write config file: {path}")

        monkeypatch.setattr(copilot, "write_json_file", fail)
        copilot.LEGACY_MCP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        copilot.LEGACY_MCP_CONFIG_PATH.write_text(json.dumps({"mcpServers": {"old": self.ENTRY}}))

        with pytest.raises(RuntimeError, match="Failed to write config file"):
            copilot.migrate_legacy_mcp_config()

        assert copilot.LEGACY_MCP_CONFIG_PATH.exists()

    def test_a_legacy_side_file_that_cannot_be_deleted_raises_a_runtime_error(self, monkeypatch):
        copilot.LEGACY_MCP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        copilot.LEGACY_MCP_CONFIG_PATH.write_text("{}")

        def unlink(self, missing_ok=False):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(Path, "unlink", unlink)

        with pytest.raises(RuntimeError, match="Failed to remove"):
            copilot.remove_legacy_mcp_config()

    def test_empty_legacy_side_file_is_removed_without_a_write(self):
        copilot.LEGACY_MCP_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        copilot.LEGACY_MCP_CONFIG_PATH.write_text("{}")

        copilot.migrate_legacy_mcp_config()

        assert not copilot.LEGACY_MCP_CONFIG_PATH.exists()
        assert not copilot.copilot_mcp_config_path().exists()

    def test_moves_legacy_side_file_servers_into_the_user_config(self):
        path = copilot.copilot_mcp_config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mcpServers": {"mine": {"x": 1}}, "other": True}))
        copilot.LEGACY_MCP_CONFIG_PATH.write_text(
            json.dumps({"mcpServers": {"svc": self.ENTRY, "gone": self.ENTRY}})
        )
        copilot.LEGACY_MCP_BACKUP_PATH.write_text("{}")

        removed = copilot.write_user_mcp_servers({}, {"gone"})

        assert removed == {"gone"}
        written = json.loads(path.read_text())
        assert written["other"] is True
        assert written["mcpServers"] == {"mine": {"x": 1}, "svc": self.ENTRY}
        assert not copilot.LEGACY_MCP_CONFIG_PATH.exists()
        assert not copilot.LEGACY_MCP_BACKUP_PATH.exists()

    def test_migration_is_a_no_op_without_a_legacy_side_file(self):
        copilot.migrate_legacy_mcp_config()

        assert not copilot.copilot_mcp_config_path().exists()


def isolate_copilot_config_paths(monkeypatch, tmp_path):
    import ucode.config_io as config_io
    import ucode.state as state_mod

    app_dir = tmp_path / ".ucode"
    env_path = tmp_path / ".copilot" / "ucode.env"
    monkeypatch.setattr(config_io, "APP_DIR", app_dir)
    monkeypatch.setattr(state_mod, "APP_DIR", app_dir)
    monkeypatch.setattr(state_mod, "STATE_PATH", app_dir / "state.json")
    monkeypatch.setattr(copilot, "COPILOT_ENV_PATH", env_path)
    monkeypatch.setattr(copilot, "COPILOT_BACKUP_PATH", app_dir / "copilot-ucode-env.backup")
    monkeypatch.setattr(copilot, "COPILOT_CONFIG_DIR", env_path.parent)
    return env_path


class TestWriteToolConfig:
    def test_records_the_default_model_and_drops_stale_provider_settings(
        self, tmp_path, monkeypatch
    ):
        env_path = isolate_copilot_config_paths(monkeypatch, tmp_path)
        env_path.parent.mkdir(parents=True)
        env_path.write_text(
            'COPILOT_PROVIDER_TYPE="anthropic"\nCOPILOT_PROVIDER_WIRE_API="responses"\n'
            'USER_SETTING="kept"\n',
            encoding="utf-8",
        )
        state = {"workspace": WS, "codex_models": [GPT]}

        state = copilot.write_tool_config(state, GPT)

        env = copilot.parse_dotenv(env_path)
        assert env == {
            "USER_SETTING": "kept",
            "COPILOT_MODEL": GPT_REF,
            "COPILOT_OFFLINE": "true",
        }
        assert state["managed_configs"]["copilot"]["keys"] == copilot.MANAGED_KEYS

    @pytest.mark.parametrize(("reported", "recorded"), [("1.0.98", "1.0.98"), ("unknown", None)])
    def test_records_the_cli_version_it_found(self, tmp_path, monkeypatch, reported, recorded):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(copilot, "agent_version", lambda binary: reported)

        state = copilot.write_tool_config({"workspace": WS}, "gpt-5")

        assert state.get(copilot.VERSION_STATE_KEY) == recorded

    def test_scrubs_a_token_an_earlier_version_wrote(self, tmp_path, monkeypatch):
        env_path = isolate_copilot_config_paths(monkeypatch, tmp_path)
        env_path.parent.mkdir(parents=True)
        env_path.write_text(
            'COPILOT_PROVIDER_BEARER_TOKEN="old-token"\nOAUTH_TOKEN="old-token"\n',
            encoding="utf-8",
        )

        copilot.write_tool_config({"workspace": WS}, "gpt-5")

        assert "old-token" not in env_path.read_text(encoding="utf-8")

    def test_does_not_back_up_its_own_file_on_reconfigure(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)

        state = copilot.write_tool_config({"workspace": WS}, "gpt-5")
        copilot.write_tool_config(state, "gpt-5")

        assert not copilot.COPILOT_BACKUP_PATH.exists()


class TestScrubStoredCredentials:
    def test_drops_a_token_bearing_backup_so_revert_cannot_restore_it(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        backup = copilot.COPILOT_BACKUP_PATH
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text('COPILOT_PROVIDER_BEARER_TOKEN="old-token"\n', encoding="utf-8")

        copilot.scrub_stored_credentials()

        assert not backup.exists()

    def test_keeps_a_backup_without_credentials(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        backup = copilot.COPILOT_BACKUP_PATH
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text('USER_SETTING="keep"\n', encoding="utf-8")

        copilot.scrub_stored_credentials()

        assert backup.read_text(encoding="utf-8") == 'USER_SETTING="keep"\n'

    def test_leaves_a_credential_free_env_file_untouched(self, tmp_path, monkeypatch):
        env_path = isolate_copilot_config_paths(monkeypatch, tmp_path)
        env_path.parent.mkdir(parents=True)
        env_path.write_text("COPILOT_MODEL=gpt-5\n", encoding="utf-8")

        copilot.scrub_stored_credentials()

        assert env_path.read_text(encoding="utf-8") == "COPILOT_MODEL=gpt-5\n"


class TestProxyHeaders:
    def test_identifies_ucode_and_copilot(self, monkeypatch):
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "1.0.106")
        monkeypatch.setattr(copilot, "ug_version", lambda: "0.9.0")

        headers = copilot.proxy_headers({})

        assert headers["User-Agent"] == f"ucode/0.9.0 copilot/1.0.106 {client_platform()}"

    def test_asks_the_gateway_for_coding_agent_mode(self, monkeypatch):
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "1")

        headers = copilot.proxy_headers({})

        assert headers["x-databricks-use-coding-agent-mode"] == "true"

    def test_adds_request_tags(self, monkeypatch):
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "1")
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", '{"team":"ug"}')

        headers = copilot.proxy_headers({})

        assert headers["Databricks-Ai-Gateway-Request-Tags"] == '{"team":"ug"}'

    def test_managed_headers_win_by_name_but_never_replace_authorization(self, monkeypatch):
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "1")
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)

        headers = copilot.proxy_headers(
            {
                "copilot_http_headers": {
                    "user-agent": "admin-agent",
                    "X-Team": "data",
                    "Authorization": "Bearer admin",
                }
            }
        )

        assert headers == {
            "x-databricks-use-coding-agent-mode": "true",
            "user-agent": "admin-agent",
            "X-Team": "data",
        }

    def test_leaves_out_ugs_user_agent_but_not_an_admins(self, monkeypatch):
        def no_version_lookup(binary):
            raise AssertionError("no User-Agent, so no `--version` run")

        monkeypatch.setattr(copilot, "agent_version", no_version_lookup)
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)

        assert copilot.proxy_headers({}, user_agent=False) == {
            "x-databricks-use-coding-agent-mode": "true"
        }
        admin = {"copilot_http_headers": {"User-Agent": "admin-agent"}}
        assert copilot.proxy_headers(admin, user_agent=False)["User-Agent"] == "admin-agent"


class TestWithLaunchHeaders:
    @staticmethod
    def _subagent(request_headers, body):
        return {"thread-id": "sub"} if request_headers.get("x-kind") == "sub" else {}

    def test_without_ug_headers_only_the_wrapped_headers(self, monkeypatch):
        monkeypatch.delenv("UG_HEADERS", raising=False)

        headers = copilot.with_launch_headers(("session-id",), self._subagent)

        assert headers({"x-kind": "sub"}, None) == {"thread-id": "sub"}
        assert headers({}, None) == {}

    def test_adds_ug_headers_to_every_request(self, monkeypatch):
        monkeypatch.setenv(
            "UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/a\nX-Team: eng"
        )

        headers = copilot.with_launch_headers(("session-id",), self._subagent)

        launch = {"x-databricks-traffic-id": "testenv://liteswap/a", "X-Team": "eng"}
        assert headers({}, None) == launch
        assert headers({"x-kind": "sub"}, None) == {**launch, "thread-id": "sub"}

    def test_a_header_already_sent_or_reserved_keeps_its_value(self, monkeypatch):
        monkeypatch.setenv(
            "UG_HEADERS",
            "\n".join(
                (
                    "x-team: launch",
                    "Anthropic-Beta: launch",
                    "Thread-Id: launch",
                    "Authorization: Bearer launch",
                    "Databricks-Model-Provider-Service: main.default.other",
                    "X-New: 1",
                )
            ),
        )

        headers = copilot.with_launch_headers(("session-id", "X-Team"), self._subagent)

        sent = headers({"x-kind": "sub", "anthropic-beta": "copilot"}, None)
        assert sent == {"X-New": "1", "thread-id": "sub"}


class TestTokenProvider:
    def test_uses_the_cli_profile(self, monkeypatch):
        calls = []

        def get_token(workspace, profile=None, *, force_refresh=False):
            calls.append((workspace, profile, force_refresh))
            return "profile-token"

        monkeypatch.setattr(custom_oauth, "get_databricks_token", get_token)

        token = copilot._token_provider({"workspace": WS, "profile": "dev"})(True)

        assert token == "profile-token"
        assert calls == [(WS, "dev", True)]

    def test_uses_custom_oauth_when_configured(self, monkeypatch):
        calls = []

        def get_custom(
            workspace, client_id, redirect_url, *, scopes, profile, force_refresh, **kwargs
        ):
            calls.append((workspace, client_id, redirect_url, scopes, profile, force_refresh))
            return "custom-token"

        monkeypatch.setattr(custom_oauth, "get_custom_client_token", get_custom)
        state = {
            "workspace": WS,
            "custom_oauth": {
                "client_id": "cid",
                "redirect_url": "http://localhost:8020",
                "scopes": ["all-apis"],
                "profile": "p",
            },
        }

        assert copilot._token_provider(state)(False) == "custom-token"
        assert calls == [(WS, "cid", "http://localhost:8020", ["all-apis"], "p", False)]


class _ExitedProcess:
    def __init__(self, returncode=0, interrupts=0):
        self.returncode = returncode
        self.interrupts = interrupts

    def wait(self):
        if self.interrupts:
            self.interrupts -= 1
            raise KeyboardInterrupt
        return self.returncode


def _stub_launch(monkeypatch, process=None, token="dbx-token"):
    """Run launch against the real proxy with a stubbed Copilot process; return what it saw."""
    seen = {}
    monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *args, **kwargs: token)
    monkeypatch.setattr(copilot, "agent_version", lambda binary: "1")

    def popen(argv, *, env):
        seen["argv"] = argv
        seen["env"] = env
        registry_path = env["COPILOT_PROVIDERS_CONFIG"]
        seen["registry_path"] = registry_path
        seen["registry"] = json.loads(open(registry_path, encoding="utf-8").read())
        provider = seen["registry"]["providers"][0]
        seen["wrong_secret_status"] = httpx.post(
            f"{provider['baseUrl']}/v1/messages",
            headers={"Authorization": "Bearer wrong-secret"},
            content=b"{}",
            timeout=5,
        ).status_code
        if endpoint := env.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
            api_key = env["OTEL_EXPORTER_OTLP_HEADERS"].removeprefix("x-api-key=")
            seen["metrics_status"] = httpx.post(
                f"{endpoint}/v1/metrics", headers={"x-api-key": api_key}, content=b"", timeout=5
            ).status_code
            seen["unsigned_traces_status"] = httpx.post(
                f"{endpoint}/v1/traces", content=b"", timeout=5
            ).status_code
        return process or _ExitedProcess()

    monkeypatch.setattr(copilot.subprocess_cross_os, "popen", popen)
    return seen


STATE = {"workspace": WS, "copilot_catalog": {"models": [SONNET, GPT]}}


class TestLaunch:
    def test_copilot_gets_the_registry_and_never_the_token(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch, token="dbx-token")

        with pytest.raises(SystemExit) as exit_info:
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions())

        assert exit_info.value.code == 0
        assert seen["env"]["COPILOT_MODEL"] == SONNET_REF
        assert "dbx-token" not in seen["env"].values()
        registry = seen["registry"]
        assert [m["wireModel"] for m in registry["models"]] == [SONNET, GPT]
        secret = registry["providers"][0]["bearerToken"]
        assert secret not in ("", "dbx-token")
        assert secret not in seen["env"].values()
        assert "dbx-token" not in json.dumps(registry)
        # The proxy is live while Copilot runs and refuses other credentials.
        assert seen["wrong_secret_status"] == 401
        assert not os.path.exists(seen["registry_path"])

    def test_tracing_exports_to_the_session_proxy(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)

        with pytest.raises(SystemExit):
            copilot.launch(
                {**STATE, "copilot_otel_tracing": True}, [], options=copilot.LaunchOptions()
            )

        secret = seen["registry"]["providers"][0]["bearerToken"]
        assert seen["env"]["OTEL_EXPORTER_OTLP_HEADERS"] == f"x-api-key={secret}"
        assert seen["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"].startswith("http://127.0.0.1:")
        assert seen["metrics_status"] == 200
        assert seen["unsigned_traces_status"] == 401

    def test_without_tracing_the_proxy_serves_no_otel_path(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)

        with pytest.raises(SystemExit):
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions())

        assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in seen["env"]
        assert "COPILOT_OTEL_ENABLED" not in seen["env"]

    def test_explicit_model_is_rewritten_to_the_registry_ref(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)

        with pytest.raises(SystemExit):
            copilot.launch(
                dict(STATE),
                ["-p", "hi", "-m", "gpt-5-4"],
                options=copilot.LaunchOptions(launch_model=SONNET),
            )

        assert seen["argv"] == [
            "copilot",
            "--allow-all-mcp-server-instructions",
            "--session-id",
            seen["argv"][3],
            "-p",
            "hi",
            "--model",
            GPT_REF,
        ]
        assert seen["env"]["COPILOT_MODEL"] == GPT_REF

    def test_the_proxy_rewords_context_overflows_and_drops_reasoning_effort(
        self, tmp_path, monkeypatch
    ):
        from ucode import gateway_proxy

        isolate_copilot_config_paths(monkeypatch, tmp_path)
        _stub_launch(monkeypatch)
        start = gateway_proxy.start_gateway_auth_proxy
        seen = {}

        def start_proxy(*args, **kwargs):
            seen.update(kwargs)
            return start(*args, **kwargs)

        monkeypatch.setattr(gateway_proxy, "start_gateway_auth_proxy", start_proxy)

        with pytest.raises(SystemExit):
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions())

        assert seen["bad_request_rewriter"] is copilot.recognizable_context_overflow
        assert tuple(seen["dropped_chat_completions_fields"]) == ("reasoning_effort",)

    def test_the_proxy_sends_the_session_id_and_marks_subagents(self, tmp_path, monkeypatch):
        from ucode import gateway_proxy

        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)
        start = gateway_proxy.start_gateway_auth_proxy
        proxy = {}

        def start_proxy(*args, **kwargs):
            proxy.update(kwargs)
            return start(*args, **kwargs)

        monkeypatch.setattr(gateway_proxy, "start_gateway_auth_proxy", start_proxy)

        with pytest.raises(SystemExit):
            copilot.launch(dict(STATE), ["-p", "hi"], options=copilot.LaunchOptions())

        session_id = seen["argv"][seen["argv"].index("--session-id") + 1]
        assert str(uuid.UUID(session_id)) == session_id
        assert proxy["added_headers"]["session-id"] == session_id
        subagent = {"x-interaction-type": "conversation-subagent"}
        body = json.dumps({"messages": [{"role": "user", "content": "find the tests"}]}).encode()
        assert proxy["request_headers_adder"](subagent, body)["thread-id"].startswith(
            f"{session_id}-"
        )

    def test_the_proxy_sends_ug_headers(self, tmp_path, monkeypatch):
        from ucode import gateway_proxy

        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)
        start = gateway_proxy.start_gateway_auth_proxy
        proxy = {}

        def start_proxy(*args, **kwargs):
            proxy.update(kwargs)
            return start(*args, **kwargs)

        monkeypatch.setattr(gateway_proxy, "start_gateway_auth_proxy", start_proxy)
        monkeypatch.setenv("UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/a")

        with pytest.raises(SystemExit):
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions())

        assert "x-databricks-traffic-id" not in proxy["added_headers"]
        assert proxy["request_headers_adder"]({}, None) == {
            "x-databricks-traffic-id": "testenv://liteswap/a"
        }
        assert "testenv://liteswap/a" not in json.dumps(seen["registry"])

    def test_starts_on_the_requested_launch_model(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)

        with pytest.raises(SystemExit):
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions(launch_model=GPT))

        assert seen["env"]["COPILOT_MODEL"] == GPT_REF

    def test_a_wire_model_override_applies_to_the_start_model(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setenv("COPILOT_PROVIDER_WIRE_MODEL", "main.models.my-gpt")
        seen = _stub_launch(monkeypatch)

        with pytest.raises(SystemExit):
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions(launch_model=GPT))

        wire_models = {m["id"]: m["wireModel"] for m in seen["registry"]["models"]}
        assert wire_models["gpt-5-4"] == "main.models.my-gpt"
        assert wire_models["claude-sonnet-5-5"] == SONNET
        assert "COPILOT_PROVIDER_WIRE_MODEL" not in seen["env"]

    def test_unknown_model_fails_before_starting_copilot(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)

        with pytest.raises(RuntimeError, match="isn't available in ug copilot"):
            copilot.launch(dict(STATE), ["--model", "nope"], options=copilot.LaunchOptions())

        assert seen == {}
        assert not list(copilot.COPILOT_CONFIG_DIR.glob("ug-providers-*"))

    def test_warns_about_managed_models_copilot_cannot_use(self, tmp_path, monkeypatch, capsys):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        _stub_launch(monkeypatch)
        state = {"workspace": WS, "copilot_static_models": [GPT, "system.ai.gemini-3-flash"]}

        with pytest.raises(SystemExit):
            copilot.launch(state, [], options=copilot.LaunchOptions())

        assert "Skipping system.ai.gemini-3-flash" in capsys.readouterr().out

    def test_launch_persists_no_state_and_no_token(self, tmp_path, monkeypatch):
        env_path = isolate_copilot_config_paths(monkeypatch, tmp_path)
        _stub_launch(monkeypatch, token="dbx-token")
        saved = []
        monkeypatch.setattr(copilot, "save_state", saved.append)

        with pytest.raises(SystemExit):
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions())

        assert saved == []
        assert not env_path.exists()

    def test_ctrl_c_keeps_waiting_for_copilot(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        _stub_launch(monkeypatch, process=_ExitedProcess(returncode=130, interrupts=2))

        with pytest.raises(SystemExit) as exit_info:
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions())

        assert exit_info.value.code == 130

    def test_proxy_and_registry_stop_when_copilot_cannot_start(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(custom_oauth, "get_databricks_token", lambda *args, **kwargs: "tok")
        monkeypatch.setattr(copilot, "agent_version", lambda binary: "1")
        seen = {}

        def popen(argv, *, env):
            seen["registry"] = env["COPILOT_PROVIDERS_CONFIG"]
            registry = json.loads(open(seen["registry"], encoding="utf-8").read())
            seen["base"] = registry["providers"][0]["baseUrl"]
            raise FileNotFoundError("copilot")

        monkeypatch.setattr(copilot.subprocess_cross_os, "popen", popen)

        with pytest.raises(FileNotFoundError):
            copilot.launch(dict(STATE), [], options=copilot.LaunchOptions())

        assert not os.path.exists(seen["registry"])
        with pytest.raises(httpx.ConnectError):
            httpx.post(f"{seen['base']}/v1/messages", content=b"{}", timeout=10)

    def test_provider_service_launch_registers_its_models(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)
        _stub_provider_service(
            monkeypatch,
            {"provider_type": "anthropic", "targets": ["claude-opus-5", "claude-sonnet-5"]},
        )
        state = dict(STATE, copilot_static_models=[GPT])
        state[copilot.LAUNCH_PROVIDER_SERVICE_KEY] = MPS

        with pytest.raises(SystemExit):
            copilot.launch(state, [], options=copilot.LaunchOptions())

        registry = seen["registry"]
        assert [m["id"] for m in registry["models"]] == ["claude-opus-5", "claude-sonnet-5"]
        assert registry["providers"][0]["headers"] == {"Databricks-Model-Provider-Service": MPS}
        assert seen["env"]["COPILOT_MODEL"] == "databricks/claude-sonnet-5"
        assert copilot.LAUNCH_PROVIDER_SERVICE_KEY not in state

    def test_model_location_launch_registers_the_schemas_services(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)
        _stub_location(monkeypatch, ["main.ucode.claude-sonnet-4-6", "main.ucode.claude_haiku"])
        state = dict(STATE, copilot_static_models=[GPT])
        state[copilot.LAUNCH_MODEL_LOCATION_KEY] = "main.ucode"

        with pytest.raises(SystemExit):
            copilot.launch(state, [], options=copilot.LaunchOptions())

        registry = seen["registry"]
        assert [m["id"] for m in registry["models"]] == [
            "main.ucode.claude-sonnet-4-6",
            "main.ucode.claude_haiku",
        ]
        assert "headers" not in registry["providers"][0]
        assert registry["models"][0]["maxPromptTokens"] == 872_000
        assert seen["env"]["COPILOT_MODEL"] == "databricks/main.ucode.claude-sonnet-4-6"
        assert copilot.LAUNCH_MODEL_LOCATION_KEY not in state

    def test_provider_service_launch_rejects_a_model_it_does_not_serve(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)
        _stub_provider_service(
            monkeypatch, {"provider_type": "anthropic", "targets": ["claude-opus-5"]}
        )
        state = dict(STATE)
        state[copilot.LAUNCH_PROVIDER_SERVICE_KEY] = MPS

        with pytest.raises(RuntimeError, match="claude-opus-5"):
            copilot.launch(state, ["--model", SONNET], options=copilot.LaunchOptions())

        assert "argv" not in seen

    def test_no_model_is_a_launch_error(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)

        with pytest.raises(RuntimeError, match="No Copilot model"):
            copilot.launch({"workspace": WS}, [], options=copilot.LaunchOptions())


class TestManagedKeys:
    def test_only_the_model_and_offline_mode(self):
        assert copilot.MANAGED_KEYS == ["COPILOT_MODEL", "COPILOT_OFFLINE"]


class TestMinimumVersion:
    @pytest.mark.parametrize(
        ("version", "blocked"),
        [
            ("GitHub Copilot CLI 1.0.105.", True),
            ("1.0.106", False),
            ("1.1.0", False),
            ("unknown", False),
        ],
    )
    def test_requires_1_0_106(self, monkeypatch, version, blocked):
        monkeypatch.setattr(copilot, "agent_version", lambda binary: version)

        error = copilot.minimum_version_error()

        assert (error is not None) == blocked
        if blocked:
            assert "CLI 1.0.105 is too old. ug requires 1.0.106 or newer" in error
            assert "npm install -g @github/copilot" in error

    @pytest.mark.parametrize(
        ("returncode", "stdout", "problem"),
        [
            (0, "GitHub Copilot CLI 1.0.45.\n", r"1\.0\.45 is too old"),
            (1, "GitHub Copilot CLI 1.0.129.\n", "Could not read"),
            (0, "", "Could not read"),
            (0, "GitHub Copilot CLI 1.0.106.\n", None),
        ],
    )
    def test_live_tests_require_a_supported_copilot(self, monkeypatch, returncode, stdout, problem):
        env = {"HOME": "launch-home"}

        def run_agent(cmd, env, timeout):
            # Only the launch environment resolves to the version under test.
            found = stdout if env == {"HOME": "launch-home"} else "GitHub Copilot CLI 1.0.129.\n"
            return subprocess.CompletedProcess(cmd, returncode, found, "")

        monkeypatch.setattr(test_e2e, "_run_agent", run_agent)

        if problem is None:
            test_e2e._require_supported_copilot(env)
        else:
            with pytest.raises(pytest.fail.Exception, match=problem):
                test_e2e._require_supported_copilot(env)


class TestValidateCmd:
    def test_starts_with_binary(self):
        cmd = copilot.validate_cmd("copilot")
        assert cmd[0] == "copilot"

    def test_has_prompt_flag(self):
        cmd = copilot.validate_cmd("copilot")
        assert "--prompt" in cmd

    def test_lets_mcp_server_instructions_reach_the_model(self):
        cmd = copilot.validate_cmd("copilot")

        assert cmd[:2] == ["copilot", "--allow-all-mcp-server-instructions"]
        assert "--additional-mcp-config" not in cmd


class TestWriteUserMcpServers:
    def test_batched_add_remove_preserves_other_keys(self, tmp_path, monkeypatch):
        path = tmp_path / "mcp-config.json"
        path.write_text(
            json.dumps({"other": 1, "mcpServers": {"mine": {"type": "local"}, "gone": {}}})
        )
        monkeypatch.setattr(copilot, "COPILOT_MCP_CONFIG_PATH", path)

        copilot.write_user_mcp_servers(
            {"svc": copilot.build_mcp_server_entry(["ug", "mcp-proxy", "u"])}, {"gone"}
        )

        doc = json.loads(path.read_text())
        assert doc["other"] == 1
        assert "gone" not in doc["mcpServers"]
        assert doc["mcpServers"]["mine"] == {"type": "local"}
        assert doc["mcpServers"]["svc"]["command"] == "ug"


SESSION = "0b6f3a52-2c5e-4d1e-9a51-1f2b8e4c7d90"


class TestSessionArgs:
    def test_a_new_session_gets_a_new_id_that_copilot_uses_too(self):
        args, session_id = copilot.session_args(["-p", "hi"])

        assert args == ["--session-id", session_id, "-p", "hi"]
        assert str(uuid.UUID(session_id)) == session_id

    @pytest.mark.parametrize(
        "args",
        [
            ["--session-id", SESSION],
            [f"--session-id={SESSION}"],
            ["--resume", SESSION.upper()],
            ["-r", SESSION, "-p", "hi"],
            [f"--resume={SESSION}"],
        ],
    )
    def test_a_session_named_by_uuid_keeps_its_id(self, args):
        assert copilot.session_args(args) == (args, SESSION)

    @pytest.mark.parametrize(
        "args",
        [["--continue"], ["--resume"], ["-r", "-p", "hi"], ["--resume=my-session"], ["sessions"]],
    )
    def test_a_session_picked_otherwise_gets_an_id_of_this_launch(self, args):
        new_args, session_id = copilot.session_args(args)

        assert new_args == args
        assert str(uuid.UUID(session_id)) == session_id
        assert copilot.session_args(args)[1] != session_id


class TestSubagentHeaders:
    SUBAGENT = {"x-interaction-type": "conversation-subagent"}

    def setup_method(self):
        self.adder = copilot.subagent_headers(SESSION)

    def _id(self, body, headers=SUBAGENT):
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        return self.adder(headers, raw).get("thread-id")

    def test_each_subagent_keeps_one_id_over_its_turns(self):
        first = {
            "messages": [{"role": "user", "content": [{"type": "text", "text": "find tests"}]}]
        }
        later = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "find tests",
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                },
                {"role": "assistant", "content": "ok"},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t"}]},
            ]
        }
        other = {"messages": [{"role": "user", "content": "read the docs"}]}

        assert self._id(first) == self._id(later)
        assert self._id(first).startswith(f"{SESSION}-")
        assert self._id(other) != self._id(first)

    def test_reads_the_first_user_message_of_each_api(self):
        prompt = "find tests"
        anthropic = {"system": "s", "messages": [{"role": "user", "content": prompt}]}
        completions = {
            "messages": [
                {"role": "system", "content": "the same for every subagent"},
                {"role": "user", "content": [{"type": "text", "text": prompt}]},
            ]
        }
        responses = {
            "instructions": "s",
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": prompt}],
                }
            ],
        }

        assert self._id(anthropic) == self._id(completions) == self._id(responses)
        assert self._id({"input": prompt}) == self._id(anthropic)

    @pytest.mark.parametrize(
        ("headers", "body"),
        [
            (
                {"x-interaction-type": "conversation-user"},
                {"messages": [{"role": "user", "content": "hi"}]},
            ),
            ({}, {"messages": [{"role": "user", "content": "hi"}]}),
            (SUBAGENT, b"not json"),
            (SUBAGENT, {"messages": [{"role": "assistant", "content": "hi"}]}),
            (SUBAGENT, ["not", "an", "object"]),
        ],
    )
    def test_no_id_for_the_main_agent_or_a_body_it_cannot_read(self, headers, body):
        assert self._id(body, headers) is None

    def test_a_lone_surrogate_still_gets_an_id(self):
        body = b'{"messages": [{"role": "user", "content": "cut \\ud83d"}]}'

        assert self._id(body).startswith(f"{SESSION}-")

    def test_the_id_is_keyed_for_the_launch(self):
        body = json.dumps({"messages": [{"role": "user", "content": "find tests"}]}).encode()
        one, other = copilot.subagent_headers(SESSION), copilot.subagent_headers(SESSION)

        assert one(self.SUBAGENT, body) == one(self.SUBAGENT, body)
        assert one(self.SUBAGENT, body) != other(self.SUBAGENT, body)

    def test_without_a_launch_session_the_id_is_under_the_requests_own_session(self):
        adder = copilot.subagent_headers()
        body = json.dumps({"messages": [{"role": "user", "content": "find tests"}]}).encode()
        other_session = str(uuid.uuid4())

        mine = adder({**self.SUBAGENT, "x-client-session-id": SESSION}, body)["thread-id"]
        theirs = adder({**self.SUBAGENT, "x-client-session-id": other_session}, body)["thread-id"]

        assert mine.startswith(f"{SESSION}-")
        assert theirs.startswith(f"{other_session}-")
        assert adder(self.SUBAGENT, body) == {}


class TestWithSessionId:
    def test_adds_the_session_id_unless_an_admin_header_sets_it(self):
        assert copilot.with_session_id({"User-Agent": "u"}, SESSION) == {
            "session-id": SESSION,
            "User-Agent": "u",
        }
        assert copilot.with_session_id({"Session-Id": "admin"}, SESSION) == {"Session-Id": "admin"}


VSCODE_RUNTIME_UA = "copilot/1.0.111-0 (linux unknown) term/unknown client/vscode"


class TestSeatRuntimeHeaders:
    @pytest.fixture(autouse=True)
    def _ug_version(self, monkeypatch):
        monkeypatch.setattr(copilot, "ug_version", lambda: "0.9.0")

    @pytest.mark.parametrize(
        ("runtime", "expected"),
        [
            (VSCODE_RUNTIME_UA, "copilot/1.0.111-0 term/unknown client/vscode"),
            ("copilot/1.0.112", "copilot/1.0.112"),
            (None, "copilot/unknown"),
            ("", "copilot/unknown"),
            ("node (linux)", "copilot/unknown"),
            ("other/1 client/vscode", "copilot/unknown other/1 client/vscode"),
        ],
    )
    def test_user_agent_is_ugs_around_the_runtimes_products(self, runtime, expected):
        assert copilot.seat_runtime_user_agent(runtime) == (
            f"ucode/0.9.0 {expected} {client_platform()}"
        )

    def test_each_call_gets_its_own_chats_session_id(self):
        adder = copilot.seat_runtime_headers()
        other_chat = str(uuid.uuid4())

        one = adder({"User-Agent": VSCODE_RUNTIME_UA, "x-client-session-id": SESSION}, b"{}")
        other = adder({"User-Agent": VSCODE_RUNTIME_UA, "x-client-session-id": other_chat}, b"{}")

        assert one == {
            "User-Agent": f"ucode/0.9.0 copilot/1.0.111-0 term/unknown client/vscode "
            f"{client_platform()}",
            "session-id": SESSION,
        }
        assert other["session-id"] == other_chat

    @pytest.mark.parametrize("value", [None, "", "not-a-uuid"])
    def test_a_call_without_a_session_gets_no_session_id(self, value):
        headers = {"User-Agent": VSCODE_RUNTIME_UA}
        if value is not None:
            headers["x-client-session-id"] = value

        added = copilot.seat_runtime_headers()(headers, b"{}")

        assert "session-id" not in added
        assert added["User-Agent"].startswith("ucode/0.9.0 copilot/1.0.111-0 ")

    def test_a_subagent_call_gets_an_id_under_its_chat(self):
        body = json.dumps({"messages": [{"role": "user", "content": "find tests"}]}).encode()
        headers = {
            "User-Agent": VSCODE_RUNTIME_UA,
            "x-client-session-id": SESSION,
            "x-interaction-type": "conversation-subagent",
        }

        added = copilot.seat_runtime_headers()(headers, body)

        assert added["session-id"] == SESSION
        assert added["thread-id"].startswith(f"{SESSION}-")


SEAT_MPS = "main.ai.copilot_seats"
SEAT_SERVICE = {"provider_type": "github_copilot", "targets": ["gpt-5.5"], "relayed": True}


@contextlib.contextmanager
def _seat_relay(monkeypatch, workspace: str = STATE["workspace"], copilot_host=None):
    """ug's seat relay served by the real background-service router on a free port, as `ug configure`
    sets it up, minting the fake Databricks token ``dbx-token``. Without ``copilot_host`` the relay
    asks GitHub for the caller's Copilot API host."""
    import socket
    from dataclasses import asdict

    from ucode import copilot_seat_relay

    monkeypatch.setattr(background_service, "probe", _PROBE)
    config = copilot_seat_relay.new_config(workspace, None, SEAT_MPS)
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = probe_socket.getsockname()[1]
    background_service._save(
        {"port": port, "key": "k3y", "listeners": {"copilot-seat-relay": asdict(config.listener())}}
    )

    def route(entry, chosen):
        server, _cache, _client = copilot_seat_relay.start(
            config,
            lambda force: "dbx-token",
            chosen,
            headers=copilot.proxy_headers({"workspace": workspace}, user_agent=False),
            request_headers_adder=copilot.seat_runtime_headers(),
            copilot_host=copilot_host,
        )
        return server

    monkeypatch.setattr(background_service, "_start_route", route)
    host = background_service.start(
        [config.listener()], port, "k3y", caller_allowed=lambda *_: True
    )
    import threading

    threading.Thread(target=host.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}/copilot-seat-relay"
    finally:
        host.shutdown()
        host.server_close()


def _stub_seat_launch(monkeypatch, *, returncode=0, host="api.business.githubcopilot.com"):
    from ucode import copilot_relay

    seen: dict = {}
    monkeypatch.setattr(copilot_relay, "cached_copilot_api_host", lambda *_a: host)

    def popen(argv, *, env):
        seen["argv"] = argv
        seen["env"] = env
        # The relay is live while Copilot runs, and refuses a call without a GitHub token.
        seen["unsigned_status"] = httpx.get(f"{env['COPILOT_API_URL']}/meta", timeout=5).status_code
        return _ExitedProcess(returncode)

    monkeypatch.setattr(copilot.subprocess_cross_os, "popen", popen)
    return seen


class TestSeatRelay:
    @pytest.fixture(autouse=True)
    def relay(self, monkeypatch):
        with _seat_relay(monkeypatch) as url:
            yield url

    def test_env_signs_copilot_in_and_sends_its_calls_to_the_relay(self, monkeypatch):
        for key in ("COPILOT_OFFLINE", "COPILOT_MODEL", "COPILOT_PROVIDERS_CONFIG"):
            monkeypatch.setenv(key, "x")
        monkeypatch.setenv("COPILOT_PROVIDER_API_KEY", "byok")
        monkeypatch.setenv("GITHUB_MCP_URL_OVERRIDE", "https://elsewhere/mcp")

        env = copilot.seat_relay_env("http://127.0.0.1:9/s")

        assert env["COPILOT_API_URL"] == "http://127.0.0.1:9/s"
        assert env["COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES"] == "true"
        assert env["GITHUB_MCP_URL_OVERRIDE"] == "http://127.0.0.1:9/s/github-mcp/"
        for key in ("COPILOT_OFFLINE", "COPILOT_MODEL", "COPILOT_PROVIDERS_CONFIG"):
            assert key not in env
        assert "COPILOT_PROVIDER_API_KEY" not in env

    def test_env_keeps_a_proxy_away_from_the_loopback_relay(self, monkeypatch):
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        env = copilot.seat_relay_env("http://127.0.0.1:9/s")
        assert env["NO_PROXY"] == env["no_proxy"] == "127.0.0.1,localhost"

        monkeypatch.setenv("NO_PROXY", "internal.example, .corp.example")
        expected = "internal.example,.corp.example,127.0.0.1,localhost"
        if os.name != "nt":
            # Windows has one case-insensitive variable, so this would replace NO_PROXY.
            monkeypatch.setenv("no_proxy", "localhost")
            expected = "internal.example,.corp.example,localhost,127.0.0.1"
        env = copilot.seat_relay_env("http://127.0.0.1:9/s")
        assert env["NO_PROXY"] == env["no_proxy"] == expected

    def test_a_service_lookup_error_is_raised_not_read_as_no_seat_relay(self, monkeypatch):
        _stub_provider_service(monkeypatch, None)

        with pytest.raises(RuntimeError, match="was not found"):
            copilot.uses_seat_relay(dict(STATE), SEAT_MPS)

    def test_launch_runs_copilot_signed_in_through_the_relay(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))
        _stub_provider_service(monkeypatch, SEAT_SERVICE)
        seen = _stub_seat_launch(monkeypatch, returncode=3)
        state = dict(STATE)
        state[copilot.LAUNCH_PROVIDER_SERVICE_KEY] = SEAT_MPS

        with pytest.raises(SystemExit) as exit_info:
            copilot.launch(state, ["--model", "gpt-5.5"], options=copilot.LaunchOptions())

        assert exit_info.value.code == 3
        env = seen["env"]
        assert env["COPILOT_API_URL"].startswith("http://127.0.0.1:")
        assert "COPILOT_OFFLINE" not in env and "COPILOT_PROVIDERS_CONFIG" not in env
        assert env["GITHUB_MCP_URL_OVERRIDE"] == f"{env['COPILOT_API_URL']}/github-mcp/"
        assert "dbx-token" not in env.values()
        assert seen["argv"][:2] == [copilot.SPEC["binary"], *copilot.MCP_LAUNCH_ARGS]
        assert seen["argv"][2] == "--session-id"
        assert seen["argv"][4:] == ["--model", "gpt-5.5"]
        assert seen["unsigned_status"] == 401
        assert copilot.LAUNCH_PROVIDER_SERVICE_KEY not in state

    def test_env_traces_to_the_relay_when_the_workspace_traces_copilot(self, monkeypatch):
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://collector.example")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "authorization=Bearer other")
        monkeypatch.setenv("COPILOT_OTEL_FILE_EXPORTER_PATH", "/tmp/spans")

        traced = copilot.seat_relay_env("http://127.0.0.1:9/s", tracing=True)
        untraced = copilot.seat_relay_env("http://127.0.0.1:9/s")

        assert traced["COPILOT_OTEL_ENABLED"] == "true"
        assert traced["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:9/s/ai-gateway/otel"
        assert traced["OTEL_EXPORTER_OTLP_PROTOCOL"] == "http/protobuf"
        # The secret is already in the endpoint's path.
        assert "OTEL_EXPORTER_OTLP_HEADERS" not in traced
        assert "COPILOT_OTEL_FILE_EXPORTER_PATH" not in traced
        assert "COPILOT_OTEL_ENABLED" not in untraced
        assert not any(key.startswith(copilot._INHERITED_OTEL_PREFIXES) for key in untraced)

    def test_keep_inherited_otel_is_exclusive_with_tracing(self):
        with pytest.raises(ValueError):
            copilot.seat_relay_env("u", tracing=True, keep_inherited_otel=True)

    def test_relay_serves_copilots_otel_path(self):
        from ucode import copilot_relay

        assert copilot_relay.OTEL_PATH == copilot.OTEL_PATH

    def test_traced_launch_exports_to_the_live_relay(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))
        _stub_provider_service(monkeypatch, SEAT_SERVICE)
        from ucode import copilot_relay

        monkeypatch.setattr(copilot_relay, "cached_copilot_api_host", lambda *_a: None)
        seen: dict = {}

        def popen(argv, *, env):
            seen["env"] = env
            endpoint = env["OTEL_EXPORTER_OTLP_ENDPOINT"]
            seen["metrics_status"] = httpx.post(
                f"{endpoint}/v1/metrics", content=b"points", timeout=5
            ).status_code
            return _ExitedProcess(0)

        monkeypatch.setattr(copilot.subprocess_cross_os, "popen", popen)
        state = {
            **STATE,
            "copilot_otel_tracing": True,
            copilot.LAUNCH_PROVIDER_SERVICE_KEY: SEAT_MPS,
        }

        with pytest.raises(SystemExit):
            copilot.launch(state, [], options=copilot.LaunchOptions())

        env = seen["env"]
        assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == f"{env['COPILOT_API_URL']}/ai-gateway/otel"
        assert seen["metrics_status"] == 200

    def test_launch_warns_about_copilots_own_api_url_setting(self, tmp_path, monkeypatch, capsys):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        home = tmp_path / "copilot-home"
        home.mkdir()
        (home / "settings.json").write_text(json.dumps({"copilotUrl": "https://example.test"}))
        monkeypatch.setenv("COPILOT_HOME", str(home))
        _stub_provider_service(monkeypatch, SEAT_SERVICE)
        _stub_seat_launch(monkeypatch)
        state = {**STATE, copilot.LAUNCH_PROVIDER_SERVICE_KEY: SEAT_MPS}

        with pytest.raises(SystemExit):
            copilot.launch(state, [], options=copilot.LaunchOptions())

        printed = " ".join(capsys.readouterr().out.split())
        assert "`copilotUrl` setting (https://example.test)" in printed

    def test_a_service_that_doesnt_relay_a_seat_launches_offline(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_launch(monkeypatch)
        _stub_provider_service(
            monkeypatch, {"provider_type": "anthropic", "targets": ["claude-sonnet-5"]}
        )
        state = {**STATE, copilot.LAUNCH_PROVIDER_SERVICE_KEY: MPS}

        with pytest.raises(SystemExit):
            copilot.launch(state, [], options=copilot.LaunchOptions())

        assert seen["env"]["COPILOT_OFFLINE"] == "true"

    def test_vscode_runtime_runs_through_the_relay_and_keeps_stdout_clear(
        self, tmp_path, monkeypatch, capsys
    ):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **_: "dbx-token")
        seen = _stub_seat_launch(monkeypatch, returncode=5)
        sigterm = signal.getsignal(signal.SIGTERM)

        returncode = copilot.run_seat_runtime(
            dict(STATE), SEAT_MPS, "/vscode/copilot-runtime", ["--stdio", "--headless"]
        )

        assert returncode == 5
        assert signal.getsignal(signal.SIGTERM) is sigterm
        assert seen["argv"] == ["/vscode/copilot-runtime", "--stdio", "--headless"]
        assert seen["env"]["COPILOT_API_URL"].startswith("http://127.0.0.1:")
        assert seen["unsigned_status"] == 401
        assert capsys.readouterr().out == ""

    def test_vscode_runtime_keeps_the_otel_settings_vscode_gave_it(self, tmp_path, monkeypatch):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **_: "dbx-token")
        monkeypatch.setenv("COPILOT_OTEL_ENABLED", "true")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318/vscode")
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "http://127.0.0.1:4318/t")
        monkeypatch.setenv("COPILOT_PROVIDER_BASE_URL", "https://byok.example")
        seen = _stub_seat_launch(monkeypatch)

        copilot.run_seat_runtime(dict(STATE), SEAT_MPS, "/vscode/copilot-runtime", [])

        assert seen["env"]["COPILOT_OTEL_ENABLED"] == "true"
        assert seen["env"]["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:4318/vscode"
        assert seen["env"]["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] == "http://127.0.0.1:4318/t"
        assert "COPILOT_PROVIDER_BASE_URL" not in seen["env"]

    @pytest.mark.skipif(
        sys.platform != "win32", reason="only Windows leaves a terminated process's children up"
    )
    def test_windows_runtime_stops_when_the_wrapper_is_terminated(self, tmp_path):
        watching, stopped = tmp_path / "watching", tmp_path / "stopped"
        ug = textwrap.dedent(
            f"""
            import subprocess, sys
            from ucode.agents import copilot
            runtime = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
            copilot._stop_with_wrapper(runtime)
            open({str(watching)!r}, "w").close()
            runtime.wait()
            open({str(stopped)!r}, "w").close()
            """
        )
        # The `ug.exe` launcher between the wrapper and ug's Python, which outlives the wrapper.
        launcher = (
            f"import subprocess, sys; sys.exit(subprocess.call([sys.executable, '-c', {ug!r}]))"
        )
        wrapper = textwrap.dedent(
            f"""
            import os, subprocess, sys, time
            env = {{**os.environ, {copilot.RUNTIME_WRAPPER_PID_ENV!r}: str(os.getpid())}}
            subprocess.Popen([sys.executable, "-c", {launcher!r}], env=env)
            time.sleep(120)
            """
        )
        process = subprocess.Popen([sys.executable, "-c", wrapper])
        deadline = time.monotonic() + 60
        while not watching.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert watching.exists()

        # How VS Code stops the runtime: it terminates the process it started.
        process.kill()
        process.wait()

        deadline = time.monotonic() + 30
        while not stopped.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert stopped.exists()

    def test_a_wrapper_pid_that_isnt_a_number_starts_no_watch(self, monkeypatch):
        monkeypatch.setattr(copilot.sys, "platform", "win32")
        monkeypatch.setenv(copilot.RUNTIME_WRAPPER_PID_ENV, "not-a-pid")

        def no_thread(*args, **kwargs):
            raise AssertionError("started a watch")

        monkeypatch.setattr(copilot.threading, "Thread", no_thread)

        copilot._stop_with_wrapper(object())

    def test_vscode_runtime_sends_every_call_to_the_shared_relay(
        self, tmp_path, monkeypatch, relay
    ):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        seen = _stub_seat_launch(monkeypatch)

        assert copilot.run_seat_runtime(dict(STATE), SEAT_MPS, "/vscode/copilot-runtime", []) == 0

        assert seen["env"]["COPILOT_API_URL"] == relay

    def test_vscode_runtime_that_cant_start_reports_it_on_stderr(
        self, tmp_path, monkeypatch, capsys
    ):
        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setattr(copilot, "launch_token", lambda state, workspace, **_: "dbx-token")

        def popen(argv, *, env):
            raise FileNotFoundError(argv[0])

        monkeypatch.setattr(copilot.subprocess_cross_os, "popen", popen)

        assert copilot.run_seat_runtime(dict(STATE), SEAT_MPS, "/missing", []) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Couldn't start the Copilot runtime /missing" in captured.err

    def test_vscode_runtime_that_cant_set_up_the_seat_relay_says_why_on_stderr(
        self, tmp_path, monkeypatch, capsys
    ):
        from ucode import background_service

        isolate_copilot_config_paths(monkeypatch, tmp_path)
        background_service.config_path().unlink()

        def enable(entry, **_):
            raise RuntimeError("no systemd user manager")

        monkeypatch.setattr(background_service, "enable", enable)
        started = []
        monkeypatch.setattr(
            copilot.subprocess_cross_os, "popen", lambda argv, *, env: started.append(argv)
        )

        assert copilot.run_seat_runtime(dict(STATE), SEAT_MPS, "/vscode/copilot-runtime", []) == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "couldn't set up" in captured.err and "no systemd user manager" in captured.err
        assert "Run `ug configure --agents copilot`." in captured.err
        assert started == []

    def test_launch_refuses_while_another_program_holds_the_port(
        self, tmp_path, monkeypatch, capsys
    ):
        from ucode import background_service

        isolate_copilot_config_paths(monkeypatch, tmp_path)
        _stub_provider_service(monkeypatch, SEAT_SERVICE)
        monkeypatch.setattr(background_service, "probe", lambda **_: ("other", frozenset()))
        started = []
        monkeypatch.setattr(
            copilot.subprocess_cross_os, "popen", lambda argv, *, env: started.append(argv)
        )
        state = {**STATE, copilot.LAUNCH_PROVIDER_SERVICE_KEY: SEAT_MPS}

        with pytest.raises(SystemExit) as exit_info:
            copilot.launch(state, [], options=copilot.LaunchOptions())

        assert exit_info.value.code == 1
        assert "Another program holds" in " ".join(capsys.readouterr().err.split())
        assert started == []


class TestSeatRelayJourney:
    """`ug copilot` on a seat relay, against a fake gateway, with a client that honours the launch
    environment's proxy variables the way Copilot does."""

    def test_launch_relays_the_signed_in_calls_and_keeps_a_proxy_off_the_relay(
        self, tmp_path, monkeypatch
    ):
        import urllib.error
        import urllib.request
        from unittest import mock

        from tests.test_copilot_relay import _Upstream

        isolate_copilot_config_paths(monkeypatch, tmp_path)
        monkeypatch.setenv("COPILOT_HOME", str(tmp_path / "copilot-home"))
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        _stub_provider_service(monkeypatch, SEAT_SERVICE)
        gateway = _Upstream()
        proxy = _Upstream()
        seen: dict = {}

        def popen(argv, *, env):
            seen["env"] = env
            # Copilot resolves proxies from its environment: the launch env names a proxy for
            # everything but loopback, so the relay's requests must reach the relay, not the proxy.
            proxied = {
                "HTTP_PROXY": proxy.base_url,
                "NO_PROXY": env["NO_PROXY"],
                "no_proxy": env["no_proxy"],
            }
            with mock.patch.dict(os.environ, proxied):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler())
                request = urllib.request.Request(
                    f"{env['COPILOT_API_URL']}/meta", headers={"Authorization": "Bearer gho_cli"}
                )
                with opener.open(request, timeout=5) as response:
                    seen["meta"] = response.status
                # The relay retries one 403 after a token refresh before giving up.
                gateway.statuses.extend([403, 403])
                try:
                    opener.open(request, timeout=5)
                except urllib.error.HTTPError as error:
                    seen["denied"] = error.code
            return _ExitedProcess(0)

        monkeypatch.setattr(copilot.subprocess_cross_os, "popen", popen)
        state = dict(STATE, workspace=gateway.base_url)
        state[copilot.LAUNCH_PROVIDER_SERVICE_KEY] = SEAT_MPS
        try:
            with (
                _seat_relay(
                    monkeypatch,
                    gateway.base_url,
                    copilot_host=lambda _authorization: "api.business.githubcopilot.com",
                ),
                pytest.raises(SystemExit) as exit_info,
            ):
                copilot.launch(state, [], options=copilot.LaunchOptions())
        finally:
            gateway.close()
            proxy.close()

        assert exit_info.value.code == 0
        env = seen["env"]
        assert env["NO_PROXY"] == env["no_proxy"] == "127.0.0.1,localhost"
        assert seen["meta"] == 200
        # Copilot shows the body of a 400 and hides a 403's.
        assert seen["denied"] == 400
        assert proxy.requests == []
        relayed, denied, retried = gateway.requests
        assert relayed["path"] == "/ai-gateway/github-copilot/v1/meta"
        assert relayed["headers"]["authorization"] == "Bearer gho_cli"
        assert relayed["headers"]["x-databricks-ai-gateway-token"] == "Bearer dbx-token"
        assert relayed["headers"]["databricks-model-provider-service"] == SEAT_MPS
        assert relayed["headers"]["x-databricks-github-copilot-api-host"] == (
            "api.business.githubcopilot.com"
        )
        assert denied["path"] == retried["path"] == relayed["path"]


class TestExternalClaudeModel:
    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            ("claude-haiku-5-5", "claude-haiku-5-5"),
            ("claude-sonnet-4-5-20250929", "claude-sonnet-4-5"),
            ("claude-sonnet-4-5@20250929", "claude-sonnet-4-5"),
            ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5"),
            ("eu.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5"),
            ("global.anthropic.claude-opus-4-8", "claude-opus-4-8"),
            ("anthropic.claude-opus-4-8", "claude-opus-4-8"),
            ("databricks-claude-haiku-4-5", "claude-haiku-4-5"),
            ("system.ai.claude-haiku-4-5", "claude-haiku-4-5"),
            ("anthropic-aigw-1234abcd-claude-haiku-5-5", "claude-haiku-5-5"),
            ("System.AI.Claude-Opus-5-5", "claude-opus-5-5"),
        ],
    )
    def test_returns_the_claude_model_a_target_names(self, target, expected):
        assert copilot.external_claude_model(target) == expected

    @pytest.mark.parametrize(
        "target",
        [
            "main.models.my-endpoint",
            "main.models.claude-sonnet-5-desktop",
            "claude-deployment",
            "claude-sonnet",
            "claude-sonnet-4-5@default",
            "gpt-5.5",
        ],
    )
    def test_targets_that_do_not_name_a_claude_model_behave_as_themselves(self, target):
        assert copilot.external_claude_model(target) is None


class TestReasoningEfforts:
    @pytest.mark.parametrize(
        ("model", "wire", "efforts"),
        [
            ("system.ai.claude-opus-5-5", "anthropic", ("low", "medium", "high", "xhigh", "max")),
            ("system.ai.claude-opus-4-7", "anthropic", ("low", "medium", "high", "xhigh", "max")),
            ("claude-opus-4.8", "anthropic", ("low", "medium", "high", "xhigh", "max")),
            ("system.ai.claude-sonnet-4-6", "anthropic", ("low", "medium", "high", "max")),
            ("system.ai.claude-opus-4-5", "anthropic", None),
            ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "anthropic", None),
            ("system.ai.gpt-5", "responses", ("minimal", "low", "medium", "high")),
            ("system.ai.gpt-5-mini", "responses", ("minimal", "low", "medium", "high")),
            ("system.ai.gpt-5-1", "responses", ("none", "low", "medium", "high")),
            ("system.ai.gpt-5-5", "responses", ("none", "low", "medium", "high", "xhigh")),
            ("gpt-5.4-mini", "responses", ("none", "low", "medium", "high", "xhigh")),
            ("system.ai.gpt-5-pro", "responses", ("high",)),
            ("gpt-5-chat-latest", "responses", None),
            ("system.ai.gpt-5-5-pro", "responses", ("medium", "high", "xhigh")),
            ("system.ai.gpt-6-2-sol", "responses", ("low", "medium", "high", "xhigh", "max")),
            ("system.ai.o3", "responses", ("low", "medium", "high")),
            ("system.ai.gpt-5-2-codex", "responses", None),
            ("system.ai.glm-5-3", "completions", None),
            ("system.ai.gpt-4-1", "completions", None),
        ],
    )
    def test_levels_the_backend_accepts(self, model, wire, efforts):
        assert copilot.reasoning_efforts(copilot.CopilotModel(model, wire)) == efforts

    def test_a_service_takes_its_served_models_levels(self):
        model = copilot.CopilotModel(
            "main.default.reviewer", "anthropic", served_model="system.ai.claude-sonnet-4-6"
        )

        assert copilot.reasoning_efforts(model) == ("low", "medium", "high", "max")


class TestReasoningEffortClamper:
    clamp = staticmethod(
        copilot.reasoning_effort_clamper(
            [
                copilot.CopilotModel(GPT, "responses"),
                copilot.CopilotModel("system.ai.gpt-6-2-sol", "responses"),
                copilot.CopilotModel("system.ai.claude-sonnet-4-6", "anthropic"),
                copilot.CopilotModel("system.ai.glm-5-3", "completions"),
            ]
        )
    )

    def test_moves_an_effort_the_model_lacks_to_the_next_lower_one(self):
        body = json.dumps({"model": GPT, "reasoning": {"effort": "max", "summary": "auto"}})

        assert json.loads(self.clamp("/ai-gateway/mlflow/v1/responses", body.encode())) == {
            "model": GPT,
            "reasoning": {"effort": "xhigh", "summary": "auto"},
        }
        claude = json.dumps(
            {"model": "system.ai.claude-sonnet-4-6", "output_config": {"effort": "xhigh"}}
        )
        assert json.loads(self.clamp("/ai-gateway/anthropic/v1/messages", claude.encode()))[
            "output_config"
        ] == {"effort": "high"}
        minimal = json.dumps({"model": GPT, "reasoning": {"effort": "minimal"}})
        assert json.loads(self.clamp("/ai-gateway/mlflow/v1/responses", minimal.encode()))[
            "reasoning"
        ] == {"effort": "low"}
        none = json.dumps({"model": "system.ai.gpt-6-2-sol", "reasoning": {"effort": "none"}})
        assert json.loads(self.clamp("/ai-gateway/mlflow/v1/responses", none.encode()))[
            "reasoning"
        ] == {"effort": "low"}

    @pytest.mark.parametrize(
        "body",
        [
            {"model": GPT, "reasoning": {"effort": "high"}},
            {"model": GPT, "reasoning": {"effort": "none"}},
            {"model": "system.ai.glm-5-3", "reasoning_effort": "max"},
            {"model": "unknown", "reasoning": {"effort": "max"}},
            {"model": GPT, "input": "no effort"},
        ],
    )
    def test_keeps_any_other_body_byte_for_byte(self, body):
        raw = json.dumps(body).encode()

        assert self.clamp("/ai-gateway/mlflow/v1/responses", raw) is raw
