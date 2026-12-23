"""Offline catalog construction and subprocess boundary tests (no installed CLI required)."""

import copy
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ucode import databricks as db_mod
from ucode import metrics
from ucode.agents import codex_catalog as catalog
from ucode.constants import CODEX_HOSTED_MODELS


@pytest.fixture
def bundled():
    return [
        {
            "slug": slug,
            "display_name": slug,
            "base_instructions": f"Prompt for {slug}",
            "model_messages": {"instructions_template": f"Template for {slug}"},
            "future_field": {"nested": [1]},
            "tool_mode": None if slug == "gpt-5.2" else "code_mode_only",
            "input_modalities": ["text", "image"],
            "context_window": 272000,
            "priority": 99,
            "visibility": "hide",
            "supported_reasoning_levels": [{"effort": "high", "description": "Deep"}],
        }
        for slug in ("gpt-5.2", "gpt-5.6-sol", "gpt-6-astra")
    ]


@pytest.mark.parametrize("multi_agent_tools_in_code_mode", [False, True, None])
def test_gpt_metadata_preserved_with_admin_identity_and_order(
    bundled, multi_agent_tools_in_code_mode
):
    for model in bundled:
        model["multi_agent_tools_in_code_mode"] = multi_agent_tools_in_code_mode
        model["multi_agent_version"] = "v2"
    original = copy.deepcopy(bundled)
    names = ["system.ai.gpt-6-astra", "gpt-5-6-sol", "system.ai.gpt-5-2"]
    result = catalog.build_codex_catalog(bundled, names + names)["models"]
    models = [model for model in result if model["visibility"] == "list"]
    assert any(model["visibility"] == "hide" for model in result)
    assert all(
        model["multi_agent_tools_in_code_mode"] is multi_agent_tools_in_code_mode
        for model in result
    )
    assert all(model["multi_agent_version"] == "v2" for model in result)
    assert [m["slug"] for m in models] == names
    for priority, (model, native) in enumerate(zip(models, reversed(bundled), strict=True)):
        for key, value in native.items():
            if key not in {
                "slug",
                "display_name",
                "visibility",
                "priority",
            }:
                assert model[key] == value
        assert model["priority"] == priority
        assert model["visibility"] == "list"
        assert model["display_name"] == native["display_name"]
        assert model["supported_in_api"] is True
    models[0]["future_field"]["nested"].append(2)
    assert bundled == original


def test_hosted_services_get_readable_labels_and_keep_full_slugs(bundled):
    names = ["system.ai.kimi-k3", "main.team.custom", "plain"]
    models = catalog.build_codex_catalog(bundled, names)["models"]
    assert [(m["slug"], m["display_name"]) for m in models] == [
        ("system.ai.kimi-k3", "Kimi K3"),
        ("main.team.custom", "Custom"),
        ("plain", "Plain"),
    ]


def test_duplicate_labels_fall_back_to_full_ids_but_not_hidden_aliases(bundled):
    names = ["system.ai.kimi-k3", "main.team.kimi-k3", "system.ai.other", "system.ai.gpt-6-astra"]
    models = catalog.build_codex_catalog(bundled, names)["models"]
    assert [m["display_name"] for m in models[:4]] == [
        "system.ai.kimi-k3",
        "main.team.kimi-k3",
        "Other",
        "gpt-6-astra",
    ]
    assert models[4]["slug"] == "gpt-6-astra"
    assert models[4]["visibility"] == "hide"


def test_provider_labels_keep_dotted_versions_and_full_slugs(bundled):
    names = ["main.default.lill-oai.gpt-6.1-sol", "main.default.lill-oai.gpt-6.1-terra"]
    models = catalog.build_codex_catalog(bundled, names)["models"]

    assert [(m["slug"], m["display_name"]) for m in models] == list(
        zip(names, ["GPT 6.1 Sol", "GPT 6.1 Terra"], strict=True)
    )


def test_only_selected_gpt_models_get_hidden_routing_aliases(bundled):
    names = ["system.ai.gpt-6-astra", "system.ai.gpt-5-2", "gpt-5.2"]
    models = catalog.build_codex_catalog(bundled, names)["models"]
    assert [m["slug"] for m in models if m["visibility"] == "list"] == names
    assert [m["slug"] for m in models if m["visibility"] == "hide"] == ["gpt-6-astra"]
    assert "gpt-5.6-sol" not in {m["slug"] for m in models}


@pytest.mark.parametrize("name", ["gpt-99", "system.ai.gpt-99", "databricks-gpt-99", "eu/gpt-99"])
def test_missing_gpt_uses_generic_compatibility_metadata(bundled, name):
    warnings = []

    models = catalog.build_codex_catalog(bundled, [name], warn=warnings.append)["models"]

    model = models[0]
    assert model["slug"] == name
    assert model["base_instructions"] == bundled[0]["base_instructions"]
    assert model["tool_mode"] is None
    assert model["input_modalities"] == ["text"]
    assert model["context_window"] == catalog._DEFAULT_CONTEXT_WINDOW
    assert model["default_reasoning_level"] == "medium"
    assert model["supported_reasoning_levels"] == [
        {"effort": "low", "description": "Low reasoning"},
        {"effort": "medium", "description": "Medium reasoning"},
        {"effort": "high", "description": "High reasoning"},
    ]
    assert warnings == [
        f"Codex is missing metadata for managed GPT model '{name}', so UG is falling "
        "back to default metadata. Try updating Codex with `ug codex update`."
    ]


@pytest.mark.parametrize("name", ["system.ai.gpt-4o", "gpt-4.1", "databricks-gpt-4o-mini"])
def test_missing_pre_reasoning_gpt_keeps_none_only_reasoning(bundled, name):
    model = catalog.build_codex_catalog(bundled, [name])["models"][0]

    assert model["default_reasoning_level"] == "none"
    assert model["supported_reasoning_levels"] == [
        {"effort": "none", "description": "Default model behavior"}
    ]


def test_missing_managed_gpt_keeps_hidden_native_alias(bundled):
    models = catalog.build_codex_catalog(bundled, ["system.ai.gpt-6-1-sol"])["models"]

    assert [(model["slug"], model["visibility"]) for model in models] == [
        ("system.ai.gpt-6-1-sol", "list"),
        ("gpt-6.1-sol", "hide"),
    ]
    assert models[1]["default_reasoning_level"] == "medium"
    assert models[1]["supported_reasoning_levels"] == [
        {"effort": "low", "description": "Low reasoning"},
        {"effort": "medium", "description": "Medium reasoning"},
        {"effort": "high", "description": "High reasoning"},
    ]
    assert models[1]["supported_reasoning_levels"] is not models[0]["supported_reasoning_levels"]


def test_legacy_gpt_alias_uses_native_metadata(bundled):
    models = catalog.build_codex_catalog(bundled, ["databricks-gpt-5-6-sol"])["models"]
    assert models[0]["base_instructions"] == bundled[1]["base_instructions"]
    assert models[0]["slug"] == "databricks-gpt-5-6-sol"
    assert models[1]["slug"] == "gpt-5.6-sol"
    assert models[1]["visibility"] == "hide"


@pytest.mark.parametrize(
    "target,alias_slugs",
    [
        ("system.ai.gpt-6-astra", ["system.ai.gpt-6-astra", "gpt-6-astra"]),
        ("system.ai.kimi-k3", ["system.ai.kimi-k3"]),
    ],
)
def test_custom_service_gets_hidden_system_destination_aliases(bundled, target, alias_slugs):
    name = "main.team.opaque"
    bundled[2]["experimental_supported_tools"] = ["tool_search"]
    original = copy.deepcopy(bundled)

    models = catalog.build_codex_catalog(bundled, [name], model_ids={name: [target]})["models"]

    assert [model["slug"] for model in models if model["visibility"] == "list"] == [name]
    aliases = {model["slug"]: model for model in models if model["visibility"] == "hide"}
    assert set(aliases) == set(alias_slugs)
    for slug, alias in aliases.items():
        assert alias == {**models[0], "slug": slug, "visibility": "hide"}
        alias["future_field"]["nested"].append(2)
    assert models[0]["future_field"]["nested"] == [1]
    assert bundled == original


@pytest.mark.parametrize(
    "targets",
    [
        [],
        ["gpt-6-astra"],
        ["another.team.opaque"],
        ["gpt-6-astra", "gpt-5.6-sol"],
    ],
)
def test_custom_service_without_system_destinations_gets_no_aliases(bundled, targets):
    name = "main.team.opaque"

    models = catalog.build_codex_catalog(bundled, [name], model_ids={name: targets})["models"]

    assert [(model["slug"], model["visibility"]) for model in models] == [(name, "list")]


@pytest.mark.parametrize("fallback_native_available", [True, False])
@pytest.mark.parametrize(
    "primary,fallback,short_aliases",
    [
        (
            "system.ai.databricks-gpt-6-luna",
            "system.ai.databricks-gpt-5-6-luna",
            [],
        ),
        ("system.ai.gpt-6-luna", "system.ai.gpt-5-6-luna", ["gpt-6-luna", "gpt-5.6-luna"]),
    ],
)
def test_multiple_system_destinations_get_primary_and_fallback_metadata(
    bundled, fallback_native_available, primary, fallback, short_aliases
):
    name = "ai_devtools_prod.default.gpt-6-luna"
    primary_native = {**bundled[2], "slug": "gpt-6-luna"}
    fallback_native = {
        **bundled[1],
        "slug": "gpt-5.6-luna",
        "context_window": 128000,
        "input_modalities": ["text"],
        "experimental_supported_tools": ["tool_search"],
    }
    native = [*bundled, primary_native]
    if fallback_native_available:
        native.append(fallback_native)
    original = copy.deepcopy(native)

    models = catalog.build_codex_catalog(native, [name], model_ids={name: [primary, fallback]})[
        "models"
    ]

    service = models[0]
    assert (service["slug"], service["visibility"]) == (name, "list")
    aliases = {model["slug"]: model for model in models[1:]}
    assert set(aliases) == {primary, fallback, *short_aliases}
    fallback_source = fallback_native if fallback_native_available else service
    for slug, alias in aliases.items():
        source = fallback_source if slug in {fallback, "gpt-5.6-luna"} else service
        assert alias == {**source, "slug": slug, "visibility": "hide"}
        alias["future_field"]["nested"].append(2)
    assert service["future_field"]["nested"] == [1]
    assert native == original
    if fallback_native_available:
        assert aliases[fallback]["tool_mode"] == "code_mode_only"
        assert aliases[fallback]["experimental_supported_tools"] == ["tool_search"]
        assert service["tool_mode"] is None


@pytest.mark.parametrize(
    "targets,system_target",
    [
        (["gpt-6-astra", "system.ai.gpt-6-astra"], "system.ai.gpt-6-astra"),
        (["system.ai.gpt-6-astra", "gpt-6-astra"], "system.ai.gpt-6-astra"),
        (["gpt-6-astra", "system.ai.kimi-k3"], "system.ai.kimi-k3"),
    ],
)
def test_mixed_destination_identities_alias_only_system_targets(bundled, targets, system_target):
    name = "main.team.opaque"

    models = catalog.build_codex_catalog(bundled, [name], model_ids={name: targets})["models"]

    aliases = {model["slug"] for model in models if model["visibility"] == "hide"}
    expected = {system_target}
    if system_target == "system.ai.gpt-6-astra":
        expected.add("gpt-6-astra")
    assert aliases == expected


@pytest.mark.parametrize("visible_slug", ["system.ai.gpt-6-astra", "gpt-6-astra"])
@pytest.mark.parametrize("custom_first", [True, False])
@pytest.mark.parametrize("destination_index", [0, 1])
def test_destination_alias_does_not_replace_explicit_model(
    bundled, visible_slug, custom_first, destination_index
):
    name = "main.team.opaque"
    names = [name, visible_slug] if custom_first else [visible_slug, name]
    targets = ["system.ai.gpt-5-6-sol"]
    targets.insert(destination_index, "system.ai.gpt-6-astra")

    models = catalog.build_codex_catalog(bundled, names, model_ids={name: targets})["models"]

    assert [model["slug"] for model in models if model["visibility"] == "list"] == names
    matches = [model for model in models if model["slug"] == visible_slug]
    assert len(matches) == 1
    assert matches[0]["visibility"] == "list"
    assert matches[0]["display_name"] == bundled[2]["display_name"]
    assert matches[0]["priority"] == names.index(visible_slug)


@pytest.mark.parametrize("second_order", ["same", "reversed"])
@pytest.mark.parametrize("first_destination_index", [0, 1])
def test_shared_destination_aliases_keep_first_selected_service(
    bundled, first_destination_index, second_order
):
    names = ["main.team.first", "main.team.second"]
    target = "system.ai.gpt-6-astra"
    other = "system.ai.gpt-5-6-sol"
    targets = [other]
    targets.insert(first_destination_index, target)
    second_targets = targets if second_order == "same" else list(reversed(targets))

    models = catalog.build_codex_catalog(
        bundled, names, model_ids={names[0]: targets, names[1]: second_targets}
    )["models"]

    for slug in (target, "gpt-6-astra"):
        aliases = [model for model in models if model["slug"] == slug]
        source = bundled[2] if first_destination_index else models[0]
        assert aliases == [{**source, "slug": slug, "visibility": "hide"}]


def test_prepared_aliases_follow_live_primary_then_error_and_budget_fallbacks(monkeypatch, bundled):
    name = "main.team.opaque"
    primary = "system.ai.gpt-6-astra"
    fallback = "system.ai.gpt-5-6-sol"
    budget = "system.ai.kimi-k3"

    def destination(target, **kwargs):
        return {"pay_per_token_config": {"model": f"models/{target}"}, **kwargs}

    service = {
        "config": {
            "routing": {
                "fallback": {"destinations": [destination(fallback)]},
                "budget_fallbacks": [{"destination": destination(budget)}],
                "destinations": [
                    destination("system.ai.deleted", is_deleted=True),
                    destination("system.ai.idle", traffic_percentage=0),
                    destination(primary, traffic_percentage=100),
                ],
            }
        }
    }
    monkeypatch.setattr(catalog, "get_model_service", lambda *a, **kw: (service, None))
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    models = catalog.prepare_codex_catalog(
        "/selected/codex", [name], workspace="https://selected", get_token=lambda: "token"
    )["models"]

    aliases = {model["slug"]: model for model in models if model["visibility"] == "hide"}
    assert set(aliases) == {primary, "gpt-6-astra", fallback, "gpt-5.6-sol", budget}
    assert aliases[primary] == {**models[0], "slug": primary, "visibility": "hide"}
    assert aliases[fallback] == {**bundled[1], "slug": fallback, "visibility": "hide"}
    assert aliases[budget] == {**models[0], "slug": budget, "visibility": "hide"}


def test_custom_services_use_destination_metadata_and_keep_request_identity(bundled):
    names = [
        "mlops_ont.models.codegen-gpt-6-luna",
        "main.team.opaque",
        "main.team.gpt-4o",
        "main.team.another",
    ]
    targets = dict(
        zip(
            names,
            [["gpt-6-astra"], ["system.ai.kimi-k3"], ["gpt-6.1-sol"], ["gpt-6-astra"]],
            strict=True,
        )
    )
    original = copy.deepcopy(bundled)

    models = catalog.build_codex_catalog(bundled, names, model_ids=targets)["models"]

    assert [model["slug"] for model in models if model["visibility"] == "list"] == names
    for key, value in bundled[2].items():
        if key not in {"slug", "display_name", "priority", "visibility", "supported_in_api"}:
            assert models[0][key] == value
    assert models[1]["default_reasoning_level"] == "max"
    assert models[1]["input_modalities"] == ["text", "image"]
    assert models[2]["default_reasoning_level"] == "medium"
    assert models[3]["display_name"] == "Another"
    assert models[0]["display_name"] != models[3]["display_name"]
    assert [level["effort"] for level in models[2]["supported_reasoning_levels"]] == [
        "low",
        "medium",
        "high",
    ]
    assert bundled == original


@pytest.mark.parametrize(
    "target,expected_default",
    [("gpt-4o", "none"), ("unknown-deployment", "medium"), ("eu/unknown-deployment", "medium")],
)
def test_destination_identity_overrides_misleading_gpt_service_name(
    bundled, target, expected_default
):
    name = "main.team.gpt-6-astra"
    model = catalog.build_codex_catalog(bundled, [name], model_ids={name: [target]})["models"][0]

    assert model["slug"] == name
    assert model["default_reasoning_level"] == expected_default
    assert model["context_window"] == catalog._DEFAULT_CONTEXT_WINDOW


@pytest.mark.parametrize(
    "target",
    ["system.ai.databricks-gpt-6-astra", "databricks-gpt-6-astra", "eu/gpt-6-astra"],
)
def test_destination_model_resource_uses_native_metadata(bundled, target):
    name = "main.team.opaque"
    models = catalog.build_codex_catalog(bundled, [name], model_ids={name: [target]})["models"]

    assert [model["slug"] for model in models if model["visibility"] == "list"] == [name]
    assert models[0]["base_instructions"] == bundled[2]["base_instructions"]
    assert models[0]["supported_reasoning_levels"] == bundled[2]["supported_reasoning_levels"]
    assert models[0]["context_window"] == bundled[2]["context_window"]


@pytest.mark.parametrize("target", ["gpt-6-astra", "eu/gpt-6-astra", "openai/gpt-6-astra"])
def test_multiple_destinations_with_same_model_use_native_metadata(monkeypatch, bundled, target):
    service = {
        "config": {
            "routing": {
                "destinations": [
                    {
                        "traffic_percentage": 50,
                        "external_model_config": {"target": {"model": target}},
                    },
                    {
                        "traffic_percentage": 50,
                        "pay_per_token_config": {
                            "model": "models/system.ai.databricks-gpt-6-astra"
                        },
                    },
                ]
            }
        }
    }
    monkeypatch.setattr(catalog, "get_model_service", lambda *a, **kw: (service, None))
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    result = catalog.prepare_codex_catalog(
        "/selected/codex",
        ["main.team.opaque"],
        workspace="https://selected",
        get_token=lambda: "token",
    )

    assert result["models"][0]["slug"] == "main.team.opaque"
    assert result["models"][0]["base_instructions"] == bundled[2]["base_instructions"]


@pytest.mark.parametrize("native_available", [True, False])
def test_provider_prefixed_gpt_fallback_preserves_service_identity(bundled, native_available):
    name = "main.team.opaque"
    if native_available:
        bundled.append({**bundled[1], "slug": "gpt-6.1-sol"})

    model = catalog.build_codex_catalog(
        bundled,
        [name],
        model_ids={name: ["gpt-6.1-sol", "openai/gpt-6.1-sol"]},
    )["models"][0]

    assert model["slug"] == name
    expected_efforts = ["high"] if native_available else ["low", "medium", "high"]
    assert [level["effort"] for level in model["supported_reasoning_levels"]] == expected_efforts
    assert model["context_window"] == (
        bundled[1]["context_window"] if native_available else catalog._DEFAULT_CONTEXT_WINDOW
    )


def test_mixed_destinations_use_only_shared_capabilities(bundled):
    first = {
        **bundled[1],
        "default_reasoning_level": "high",
        "supported_reasoning_levels": catalog._reasoning_levels(["low", "medium", "high", "max"]),
        "context_window": 64000,
        "max_context_window": 128000,
        "effective_context_window_percent": 80,
        "additional_speed_tiers": ["fast"],
        "experimental_supported_tools": ["clock", "other"],
        "supports_search_tool": True,
        "support_verbosity": True,
        "node_repl_disabled": True,
        "use_responses_lite": True,
        "service_tiers": [{"id": "priority"}],
    }
    second = {
        **bundled[2],
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": catalog._reasoning_levels(["medium", "high", "xhigh"]),
        "context_window": 96000,
        "max_context_window": 192000,
        "effective_context_window_percent": 75,
        "input_modalities": ["text"],
        "additional_speed_tiers": ["fast", "other"],
        "experimental_supported_tools": ["clock"],
        "use_responses_lite": True,
        "service_tiers": [{"id": "priority"}, {"id": "other"}],
    }
    baseline = {**bundled[0], "default_service_tier": "priority", "node_repl_disabled": False}
    native = [baseline, first, second]
    original = copy.deepcopy(native)
    name = "main.team.opaque"

    result = catalog.build_codex_catalog(
        native,
        [name],
        model_ids={name: [first["slug"], second["slug"]]},
    )["models"]

    assert [model["slug"] for model in result] == [name]
    model = result[0]
    assert model["default_reasoning_level"] == "medium"
    assert [level["effort"] for level in model["supported_reasoning_levels"]] == ["medium", "high"]
    assert model["input_modalities"] == ["text"]
    assert (model["context_window"], model["max_context_window"]) == (64000, 128000)
    assert model["effective_context_window_percent"] == 75
    assert model["additional_speed_tiers"] == ["fast"]
    assert model["experimental_supported_tools"] == ["clock"]
    assert model["service_tiers"] == [{"id": "priority"}]
    assert model["use_responses_lite"] is True
    assert model["supports_search_tool"] is False
    assert model["support_verbosity"] is False
    assert model["default_verbosity"] is None
    assert model["default_service_tier"] is None
    assert model["node_repl_disabled"] is True
    assert model["tool_mode"] is None
    assert model["multi_agent_version"] is None
    assert model["base_instructions"] == baseline["base_instructions"]
    assert native == original


@pytest.mark.parametrize(
    "targets,expected_default,expected_efforts",
    [
        (["gpt-6-astra", "gpt-5.6-sol"], "high", ["high"]),
        (["gpt-99", "gpt-98"], "medium", ["low", "medium", "high"]),
        (["gpt-99", "system.ai.kimi-k3"], "low", ["low", "high"]),
        (["gpt-6-astra", "eu/unknown-deployment"], "high", ["high"]),
        (
            ["system.ai.databricks-kimi-k3", "system.ai.databricks-kimi-k3-1-pro"],
            "max",
            ["low", "high", "max"],
        ),
        (
            ["system.ai.databricks-kimi-k3", "system.ai.databricks-kimi-k3-1-pro-fast"],
            "max",
            ["low", "high", "max"],
        ),
        (
            ["system.ai.databricks-glm-5-3", "system.ai.databricks-glm-5-3-datadog"],
            "max",
            ["low", "high", "max"],
        ),
        (
            ["system.ai.databricks-glm-5-2", "system.ai.databricks-glm-5-2-fast"],
            "max",
            ["high", "max"],
        ),
        (
            [
                "system.ai.databricks-deepseek-v4-1-flash",
                "system.ai.databricks-deepseek-v4-1-flash-1017-fast",
            ],
            "max",
            ["low", "high", "xhigh", "max"],
        ),
    ],
)
def test_mixed_reasoning_uses_shared_native_or_fallback_levels(
    bundled, targets, expected_default, expected_efforts
):
    name = "main.team.opaque"
    model = catalog.build_codex_catalog(bundled, [name], model_ids={name: targets})["models"][0]

    assert model["default_reasoning_level"] == expected_default
    assert [level["effort"] for level in model["supported_reasoning_levels"]] == expected_efforts


@pytest.mark.parametrize(
    "targets",
    [["gpt-6-astra", "gpt-4o"], ["gpt-6-astra", "eu/gpt-4o"], ["gpt-4o", "eu/unknown-deployment"]],
)
def test_mixed_destinations_without_shared_effort_fail_actionably(bundled, targets):
    with pytest.raises(RuntimeError, match="no reasoning effort supported by every destination"):
        catalog.build_codex_catalog(
            bundled, ["main.team.opaque"], model_ids={"main.team.opaque": targets}
        )


def test_mixed_destinations_without_shared_input_fail_actionably(bundled):
    bundled[1]["input_modalities"] = ["text"]
    bundled[2]["input_modalities"] = ["image"]
    with pytest.raises(RuntimeError, match="no input modality supported by every destination"):
        catalog.build_codex_catalog(
            bundled,
            ["main.team.opaque"],
            model_ids={"main.team.opaque": ["gpt-5.6-sol", "gpt-6-astra"]},
        )


@pytest.mark.parametrize("fallback", ["gpt-5.6-sol", "eu/gpt-5.6-sol", "openai/gpt-5.6-sol"])
def test_mixed_primary_and_fallback_models_are_resolved(monkeypatch, bundled, fallback):
    def destination(model):
        return {"external_model_config": {"target": {"model": model}}}

    service = {
        "config": {
            "routing": {
                "destinations": [destination("gpt-6-astra")],
                "fallback": {"destinations": [destination(fallback)]},
                "budget_fallbacks": [{"destination": destination("gpt-99")}],
            }
        }
    }
    monkeypatch.setattr(catalog, "get_model_service", lambda *a, **kw: (service, None))
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    result = catalog.prepare_codex_catalog(
        "/selected/codex",
        ["main.team.opaque"],
        workspace="https://selected",
        get_token=lambda: "token",
    )

    model = result["models"][0]
    assert model["slug"] == "main.team.opaque"
    assert [level["effort"] for level in model["supported_reasoning_levels"]] == ["high"]
    assert model["default_reasoning_level"] == "high"


def test_prepare_catalog_resolves_custom_destinations_with_selected_credentials(
    monkeypatch, bundled
):
    monkeypatch.setattr(catalog, "monotonic", lambda: 100.0)
    names = ["mlops_ont.models.codegen-gpt-6-luna", "main.team.opaque", "main.team.oss"]
    native = {**bundled[2], "slug": "gpt-6-luna", "default_reasoning_level": "high"}
    services = [
        {"external_model_config": {"target": {"model": "gpt-6-luna"}}},
        {"pay_per_token_config": {"model": "models/system.ai.databricks-gpt-6-1-sol"}},
        {"pay_per_token_config": {"model": "models/system.ai.databricks-kimi-k3"}},
    ]
    requests = []
    auth_calls = []
    validated = []

    def get_json(url, token, *, timeout):
        requests.append((url, token, timeout))
        destination = services[names.index(url.rsplit("/", 1)[-1])]
        return {"config": {"routing": {"destinations": [destination]}}}, None

    def get_token():
        auth_calls.append(True)
        return "selected-token"

    def run(binary, args, home):
        if args == ["debug", "models", "--bundled"]:
            return subprocess.CompletedProcess([], 0, json.dumps({"models": [*bundled, native]}))
        validated.append(json.loads((Path(home) / "catalog.json").read_text()))

    monkeypatch.setattr(db_mod, "_http_get_json", get_json)
    monkeypatch.setattr(catalog, "_run_catalog_command", run)
    # Keep deadline arithmetic exact rather than depending on the platform clock resolution.
    monkeypatch.setattr(catalog, "monotonic", lambda: 1_000.0)

    result = catalog.prepare_codex_catalog(
        "/selected/codex", names + names[:1], workspace="https://selected", get_token=get_token
    )

    assert sorted((url, token) for url, token, _timeout in requests) == sorted(
        (f"https://selected/api/2.1/unity-catalog/model-services/{name}", "selected-token")
        for name in names
    )
    assert all(0 < timeout <= 5 for _url, _token, timeout in requests)
    assert auth_calls == [True]
    assert validated == [result]
    assert [model["slug"] for model in result["models"] if model["visibility"] == "list"] == names
    assert {model["slug"] for model in result["models"] if model["visibility"] == "hide"} == {
        "system.ai.databricks-gpt-6-1-sol",
        "system.ai.databricks-kimi-k3",
    }
    assert result["models"][0]["default_reasoning_level"] == "high"
    assert result["models"][0]["base_instructions"] == native["base_instructions"]
    assert result["models"][1]["default_reasoning_level"] == "medium"
    assert result["models"][2]["default_reasoning_level"] == "max"


@pytest.mark.parametrize(
    "service,reason",
    [
        (None, "HTTP 403"),
        ({"config": {}}, None),
    ],
    ids=["unreadable", "unresolved"],
)
def test_unresolved_destinations_warn_without_guessing_metadata(
    monkeypatch, bundled, service, reason
):
    warnings = []
    monkeypatch.setattr(db_mod, "_http_get_json", lambda *a, **kw: (service, reason))
    monkeypatch.setattr(catalog, "print_warning", warnings.append)
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    result = catalog.prepare_codex_catalog(
        "/selected/codex",
        ["main.team.gpt-6-astra"],
        workspace="https://selected",
        get_token=lambda: "token",
    )

    assert result["models"][0]["default_reasoning_level"] == "medium"
    assert len(warnings) == 1
    assert "Could not resolve Codex metadata" in warnings[0]
    assert (reason or "backing model identities") in warnings[0]


def test_native_models_do_not_require_destination_lookup(monkeypatch, bundled):
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    result = catalog.prepare_codex_catalog(
        "/selected/codex",
        ["system.ai.gpt-6-astra", "gpt-5.2"],
        workspace="https://selected",
        get_token=lambda: pytest.fail("unneeded authentication"),
    )

    assert result["models"][0]["base_instructions"] == bundled[2]["base_instructions"]


@pytest.mark.parametrize("error", [RuntimeError("expired"), OSError("unavailable")])
def test_service_metadata_auth_failure_warns_and_keeps_catalog(monkeypatch, bundled, error):
    def token():
        raise error

    warnings = []
    monkeypatch.setattr(catalog, "print_warning", warnings.append)
    monkeypatch.setattr(
        catalog, "get_model_service", lambda *a, **kw: pytest.fail("lookup without credentials")
    )
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    result = catalog.prepare_codex_catalog(
        "/selected/codex", ["main.team.opaque"], workspace="https://selected", get_token=token
    )

    assert result["models"][0]["slug"] == "main.team.opaque"
    assert "check your workspace login" in warnings[0]


@pytest.fixture
def model_service_server():
    """Loopback model-services endpoint; ``routes`` maps a service name to its handler."""
    routes: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status, body = routes[self.path.rsplit("/", 1)[-1]]()
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", routes
    server.shutdown()
    server.server_close()


def _routed(model):
    return 200, {
        "config": {"routing": {"destinations": [{"pay_per_token_config": {"model": model}}]}}
    }


def _prepare_with_bundled(monkeypatch, bundled, names, workspace):
    warnings = []
    monkeypatch.setattr(catalog, "print_warning", warnings.append)
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )
    result = catalog.prepare_codex_catalog(
        "/selected/codex", names, workspace=workspace, get_token=lambda: "token"
    )
    return result, [
        warning for warning in warnings if "Could not resolve Codex metadata" in warning
    ]


def test_service_metadata_lookups_run_concurrently_in_admin_order(
    monkeypatch, bundled, model_service_server, metrics_recorder
):
    workspace, routes = model_service_server
    names = ["main.team.first", "main.team.missing", "main.team.second", "main.team.denied"]
    # Every lookup must be in flight before any answers, so sequential lookups fail here.
    in_flight = threading.Barrier(len(names), timeout=4)

    def answer(response):
        def handler():
            in_flight.wait()
            return response

        return handler

    routes.update(
        {
            "main.team.first": answer(_routed("models/system.ai.databricks-gpt-6-1-sol")),
            "main.team.missing": answer((404, {"error_code": "NOT_FOUND"})),
            "main.team.second": answer(_routed("models/system.ai.databricks-kimi-k3")),
            "main.team.denied": answer((403, {"error_code": "PERMISSION_DENIED"})),
        }
    )

    with metrics.measure(metrics.AGENT_CONFIGURATION_DURATION_MS, workspace=workspace):
        result, warnings = _prepare_with_bundled(monkeypatch, bundled, names, workspace)

    listed = [model for model in result["models"] if model["visibility"] == "list"]
    assert [model["slug"] for model in listed] == names
    hidden = {model["slug"] for model in result["models"] if model["visibility"] == "hide"}
    assert {"system.ai.databricks-gpt-6-1-sol", "system.ai.databricks-kimi-k3"} <= hidden
    assert len(warnings) == 2
    assert "'main.team.missing': HTTP 404" in warnings[0]
    assert "'main.team.denied': HTTP 403" in warnings[1]
    # Lookups on worker threads still attribute their HTTP samples to the caller's workspace.
    samples = [
        sample_workspace
        for sample_workspace, name, _value, labels in metrics_recorder.pending
        if name == metrics.HTTP_REQUEST_DURATION_MS and labels.get("api_operation")
    ]
    assert samples
    assert set(samples) == {metrics.destination(workspace)}
    # Their statuses don't relabel the caller's own measurement.
    [configuration] = [
        labels
        for _workspace, name, _value, labels in metrics_recorder.pending
        if name == metrics.AGENT_CONFIGURATION_DURATION_MS
    ]
    assert "http_status_code" not in configuration


def test_service_metadata_lookups_stop_at_the_shared_deadline(
    monkeypatch, bundled, model_service_server
):
    workspace, routes = model_service_server
    monkeypatch.setattr(catalog, "_SERVICE_LOOKUP_SECONDS", 0.5)
    stalled = []
    release = threading.Event()
    slow = [f"main.team.slow{index}" for index in range(8)]

    def stall():
        stalled.append(True)
        release.wait(timeout=10)
        return _routed("models/system.ai.databricks-kimi-k3")

    queued_calls = []
    routes.update(
        {
            "main.team.fast": lambda: _routed("models/system.ai.databricks-gpt-6-1-sol"),
            **dict.fromkeys(slow, stall),
            "main.team.queued": lambda: queued_calls.append(True) or _routed("models/unused"),
        }
    )
    try:
        # The fast lookup frees its worker for the last slow one, so all eight workers stall
        # and the queued lookup waits behind them until the deadline.
        result, warnings = _prepare_with_bundled(
            monkeypatch, bundled, ["main.team.fast", *slow, "main.team.queued"], workspace
        )
        # The build returned while the stalled requests were still held open by the server.
        assert len(stalled) == len(slow) and not release.is_set()
    finally:
        release.set()

    hidden = {model["slug"] for model in result["models"] if model["visibility"] == "hide"}
    assert "system.ai.databricks-gpt-6-1-sol" in hidden
    assert "system.ai.databricks-kimi-k3" not in hidden
    assert not queued_calls
    assert len(warnings) == len(slow) + 1
    assert all("time budget exhausted" in w or "timed out" in w for w in warnings[:-1])
    assert "'main.team.queued'" in warnings[-1] and "time budget exhausted" in warnings[-1]


def test_generic_non_gpt_uses_conservative_ordinary_tool_defaults(bundled):
    models = catalog.build_codex_catalog(bundled, ["main.team.custom", "another"])["models"]
    first = models[0]
    assert first["base_instructions"] == bundled[0]["base_instructions"]
    assert first["model_messages"] == bundled[0]["model_messages"]
    assert first["future_field"] == bundled[0]["future_field"]
    assert first["tool_mode"] is None
    assert first["input_modalities"] == ["text"]
    assert first["context_window"] == first["max_context_window"] == 200_000
    assert first["default_reasoning_level"] == "medium"
    assert [level["effort"] for level in first["supported_reasoning_levels"]] == [
        "low",
        "medium",
        "high",
    ]
    assert first["default_reasoning_summary"] == "none"
    assert first["supports_search_tool"] is False
    assert first["use_responses_lite"] is False
    assert first["experimental_supported_tools"] == []
    assert first["upgrade"] is None
    first["input_modalities"].append("image")
    assert models[1]["input_modalities"] == ["text"]
    assert catalog._HOSTED_DEFAULTS["input_modalities"] == ["text"]


@pytest.mark.parametrize(
    "name,modalities,efforts",
    [
        ("system.ai.glm-5-2", ["text"], ["high", "max"]),
        ("system.ai.databricks-glm-5-2-fast", ["text"], ["high", "max"]),
        ("glm-5-3", ["text"], ["low", "high", "max"]),
        ("system.ai.databricks-glm-5-3-datadog", ["text"], ["low", "high", "max"]),
        ("system.ai.glm-5-3-flash", ["text", "image"], ["low", "high", "max"]),
        ("system.ai.databricks-glm-5-3-flash-datadog", ["text", "image"], ["low", "high", "max"]),
        ("system.ai.databricks-glm-5-3-flash-fast", ["text", "image"], ["low", "high", "max"]),
        ("databricks-glm-5.3-flash-fast", ["text", "image"], ["low", "high", "max"]),
        ("system.ai.kimi-k3", ["text", "image"], ["low", "high", "max"]),
        ("system.ai.kimi-k3-1-pro", ["text", "image"], ["low", "high", "max"]),
        ("system.ai.kimi-k3.1-pro", ["text", "image"], ["low", "high", "max"]),
        ("system.ai.databricks-kimi-k3-1-pro-fast", ["text", "image"], ["low", "high", "max"]),
        ("system.ai.deepseek-v4-1-flash", ["text", "image"], ["low", "high", "xhigh", "max"]),
        ("system.ai.deepseek-v4-1-flash-1017", ["text", "image"], ["low", "high", "xhigh", "max"]),
        (
            "system.ai.databricks-deepseek-v4-1-flash-1017-fast",
            ["text", "image"],
            ["low", "high", "xhigh", "max"],
        ),
    ],
)
def test_known_hosted_capabilities(bundled, name, modalities, efforts):
    model = catalog.build_codex_catalog(bundled, [name])["models"][0]
    assert model["input_modalities"] == modalities
    assert [level["effort"] for level in model["supported_reasoning_levels"]] == efforts
    assert model["context_window"] == 1048576
    assert model["default_reasoning_level"] == efforts[-1]


_GEMINI_4_BASE = ["low", "medium", "high"]
_GEMINI_4_DEEP = [*_GEMINI_4_BASE, "xhigh"]


@pytest.mark.parametrize(
    "name,efforts,default,window",
    [
        *[
            (f"{prefix}gemini-4-{model}", efforts, default, 1048576)
            for model, efforts, default in (
                ("argon", _GEMINI_4_BASE, "medium"),
                ("carbon", _GEMINI_4_BASE, "medium"),
                ("hydrogen", _GEMINI_4_DEEP, "high"),
                ("neon", _GEMINI_4_DEEP, "medium"),
            )
            for prefix in ("", "system.ai.", "system.ai.databricks-")
        ],
        ("system.ai.databricks-gemini-4-neon-fast", _GEMINI_4_DEEP, "medium", 1048576),
        *[
            (f"{prefix}gemini-3-5-flash", ["minimal", "low", "medium", "high"], "low", 1048576)
            for prefix in ("", "system.ai.", "system.ai.databricks-")
        ],
    ],
)
def test_gemini_hosted_profiles(bundled, name, efforts, default, window):
    model = catalog.build_codex_catalog(bundled, [name])["models"][0]
    assert model["input_modalities"] == ["text", "image"]
    assert [level["effort"] for level in model["supported_reasoning_levels"]] == efforts
    assert model["context_window"] == model["max_context_window"] == window
    assert model["default_reasoning_level"] == default


def test_hosted_profile_defaults_are_supported_efforts():
    assert all(p.default_effort in p.efforts for p in CODEX_HOSTED_MODELS.values())


@pytest.mark.parametrize(
    "name",
    [
        "custom.schema.kimi-k3",
        "main.team.gemini-4-neon",
        "kimi-k3.prod.custom",
        "eu/kimi-k3",
        "system.ai.kimi-k30",
    ],
)
def test_unknown_uc_names_do_not_infer_gpt_or_hosted_capabilities(bundled, name):
    model = catalog.build_codex_catalog(bundled, [name])["models"][0]
    assert model["input_modalities"] == ["text"]
    assert model["context_window"] == catalog._DEFAULT_CONTEXT_WINDOW
    assert model["default_reasoning_level"] == "medium"


@pytest.mark.parametrize(
    "name,targets",
    [
        ("main.team.custom", None),
        ("system.ai.kimi-k3", None),
        ("main.team.opaque", ["gpt-6-astra", "eu/unknown-deployment"]),
    ],
)
@pytest.mark.parametrize("baseline_limit", [2_000_000, 250_000])
def test_fallback_caps_inherited_compaction_limit_at_its_window(
    bundled, name, targets, baseline_limit
):
    bundled[0]["auto_compact_token_limit"] = baseline_limit
    model_ids = {name: targets} if targets else None
    model = catalog.build_codex_catalog(bundled, [name], model_ids=model_ids)["models"][0]
    assert model["auto_compact_token_limit"] == min(baseline_limit, model["context_window"])


def test_fallback_clears_baseline_comp_hash_while_native_gpt_keeps_its_own(bundled):
    bundled[0]["comp_hash"] = "2911"
    bundled[2]["comp_hash"] = "3000"
    fallback, native = catalog.build_codex_catalog(bundled, ["main.team.custom", "gpt-6-astra"])[
        "models"
    ][:2]
    assert fallback["comp_hash"] is None
    assert native["comp_hash"] == "3000"


@pytest.mark.parametrize("name", ["kimi-k3", "gemini-4-neon"])
def test_native_non_gpt_metadata_takes_precedence(bundled, name):
    native = {**bundled[0], "slug": name, "context_window": 123456}
    model = catalog.build_codex_catalog([*bundled, native], [f"system.ai.{name}"])["models"][0]
    assert model["context_window"] == 123456


def test_baseline_is_any_ordinary_tool_model_not_a_pinned_slug(bundled):
    # gpt-5.2 gone; the remaining ordinary-tool model serves as the skeleton.
    without_gpt52 = [{**bundled[1], "tool_mode": None}, bundled[2]]
    model = catalog.build_codex_catalog(without_gpt52, ["kimi-k3"])["models"][0]
    assert model["base_instructions"] == without_gpt52[0]["base_instructions"]
    assert model["tool_mode"] is None


def test_missing_baseline_does_not_affect_gpt(bundled):
    without_baseline = bundled[1:]  # leaves only code-mode models, no ordinary-tool skeleton
    assert catalog.build_codex_catalog(without_baseline, ["gpt-6-astra"])["models"]
    with pytest.raises(RuntimeError, match="no ordinary-tool bundled model"):
        catalog.build_codex_catalog(without_baseline, ["kimi-k3"])


def test_extract_and_validate_with_same_binary_in_isolation(monkeypatch, bundled):
    calls = []
    homes = []

    def run(argv, **kwargs):
        calls.append(argv)
        home = Path(kwargs["env"]["CODEX_HOME"])
        homes.append(home)
        assert kwargs["cwd"] == str(home)
        assert home.exists()
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["timeout"] == 30
        assert kwargs["check"] is True
        if len(calls) == 1:
            assert argv == ["/selected/codex", "debug", "models", "--bundled"]
            return subprocess.CompletedProcess(argv, 0, json.dumps({"models": bundled}))
        assert argv[:2] == ["/selected/codex", "-c"]
        assert argv[-2:] == ["debug", "models"]
        path = Path(json.loads(argv[2].split("=", 1)[1]))
        assert path.parent == home
        assert json.loads(path.read_text())["models"][0]["slug"] == "system.ai.gpt-6-astra"
        return subprocess.CompletedProcess(argv, 0, "")

    monkeypatch.setattr(catalog.subprocess, "run", run)
    result = catalog.prepare_codex_catalog("/selected/codex", ["system.ai.gpt-6-astra"])
    assert result["models"][0]["base_instructions"] == bundled[-1]["base_instructions"]
    assert len(calls) == 2
    assert homes[0] == homes[1]
    assert not homes[0].exists()


def test_unscoped_routing_catalog_retains_native_menu(monkeypatch, bundled):
    original = copy.deepcopy(bundled)
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    result = catalog.prepare_codex_catalog(
        "codex", ["system.ai.gpt-6-astra", "system.ai.glm-5-3-flash"], include_bundled=True
    )["models"]

    assert result[: len(bundled)] == original
    assert [m["slug"] for m in result[len(bundled) :]] == ["system.ai.glm-5-3-flash"]
    assert result[-1]["visibility"] == "list"
    assert result[-1]["priority"] > max(m["priority"] for m in bundled)
    assert bundled == original


@pytest.mark.parametrize("native_slug", ["gpt-6-astra", "system.ai.gpt-6-astra"])
def test_unscoped_destination_alias_preserves_bundled_entry(monkeypatch, bundled, native_slug):
    name = "main.team.opaque"
    target = "system.ai.gpt-6-astra"
    bundled[2]["slug"] = native_slug
    bundled[2]["visibility"] = "list"
    original = copy.deepcopy(bundled)
    service = {
        "config": {
            "routing": {"destinations": [{"pay_per_token_config": {"model": f"models/{target}"}}]}
        }
    }
    monkeypatch.setattr(catalog, "get_model_service", lambda *a, **kw: (service, None))
    monkeypatch.setattr(
        catalog,
        "_run_catalog_command",
        lambda *a: subprocess.CompletedProcess([], 0, json.dumps({"models": bundled})),
    )

    models = catalog.prepare_codex_catalog(
        "/selected/codex",
        [name],
        workspace="https://selected",
        get_token=lambda: "token",
        include_bundled=True,
    )["models"]

    assert models[: len(bundled)] == original
    slugs = [model["slug"] for model in models]
    assert len(slugs) == len(set(slugs))
    assert {model["slug"] for model in models[len(bundled) :] if model["visibility"] == "list"} == {
        name
    }
    alias = next(
        model
        for model in models
        if model["visibility"] == "hide" and model["slug"] in {target, "gpt-6-astra"}
    )
    custom = next(model for model in models if model["slug"] == name)
    assert alias["base_instructions"] == custom["base_instructions"]
    assert bundled == original


def test_validate_discovered_catalog_with_same_binary_in_isolation(monkeypatch):
    discovered = {
        "models": [
            {
                "slug": "system.ai.gpt-6-astra",
                "future_field": {"nested": [1, "keep"]},
                "visibility": "list",
            }
        ],
        "future_catalog_field": {"enabled": True},
    }
    original = copy.deepcopy(discovered)
    calls = []
    homes = []

    def run(argv, **kwargs):
        calls.append(argv)
        home = Path(kwargs["env"]["CODEX_HOME"])
        homes.append(home)
        assert argv[0] == "/selected/codex"
        assert argv[-2:] == ["debug", "models"]
        assert kwargs["cwd"] == str(home)
        assert kwargs["env"]["CODEX_HOME"] != "/user/codex-home"
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["timeout"] == 30
        assert kwargs["check"] is True
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        setting = json.loads(argv[2].split("=", 1)[1])
        candidate = Path(setting)
        assert candidate.parent == home
        assert json.loads(candidate.read_text()) == discovered
        return subprocess.CompletedProcess(argv, 0, "")

    monkeypatch.setenv("CODEX_HOME", "/user/codex-home")
    monkeypatch.setattr(catalog.subprocess, "run", run)

    assert catalog.validate_codex_catalog("/selected/codex", discovered) is None

    assert len(calls) == 1
    assert calls[0][1] == "-c"
    assert discovered == original
    assert not homes[0].exists()


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("codex not found"),
        subprocess.TimeoutExpired("codex", 30),
        subprocess.CalledProcessError(1, ["codex"], stderr="catalog secret"),
    ],
    ids=["missing-binary", "timeout", "rejected-catalog"],
)
def test_validate_discovered_catalog_failure_is_actionable_without_payload(monkeypatch, error):
    catalog_payload = {"models": [{"slug": "system.ai.secret-model"}]}

    def run(*args, **kwargs):
        raise error

    monkeypatch.setattr(catalog.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="Update Codex") as raised:
        catalog.validate_codex_catalog("/selected/codex", catalog_payload)

    assert "secret-model" not in str(raised.value)
    assert "catalog secret" not in str(raised.value)


def test_missing_gpt_warning_is_printed_after_validation(monkeypatch, bundled):
    calls = []
    warnings = []

    def run(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"models": bundled}))
        assert warnings == []
        return subprocess.CompletedProcess(argv, 0, "")

    monkeypatch.setattr(catalog.subprocess, "run", run)
    monkeypatch.setattr(catalog, "print_warning", warnings.append)

    result = catalog.prepare_codex_catalog("codex", ["system.ai.gpt-99"])

    assert result["models"][0]["slug"] == "system.ai.gpt-99"
    assert warnings == [
        "Codex is missing metadata for managed GPT model 'system.ai.gpt-99', so UG is "
        "falling back to default metadata. Try updating Codex with `ug codex update`."
    ]


@pytest.mark.parametrize(
    "stdout",
    [
        "bad json",
        "null",
        "[]",
        "{}",
        '{"models": []}',
        '{"models": [null]}',
        '{"models": [{"slug": 1}]}',
        '{"models": [{"slug": ""}]}',
    ],
)
def test_invalid_bundled_catalog_blocks_without_validation(monkeypatch, stdout):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout)

    monkeypatch.setattr(catalog.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="Gateway discovery was not used"):
        catalog.prepare_codex_catalog("codex", ["kimi-k3"])
    assert len(calls) == 1


@pytest.mark.parametrize("fail_validation", [False, True])
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (FileNotFoundError(), "Codex is not installed"),
        (subprocess.TimeoutExpired("codex", 30), "Upgrade the active Codex"),
        (subprocess.CalledProcessError(1, "codex"), "Upgrade the active Codex"),
    ],
)
def test_subprocess_failure_never_falls_back(monkeypatch, bundled, fail_validation, error, reason):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if fail_validation and len(calls) == 1:
            return subprocess.CompletedProcess(argv, 0, json.dumps({"models": bundled}))
        raise error

    monkeypatch.setattr(catalog.subprocess, "run", run)
    # A missing binary is only "not installed" when PATH can't resolve it either.
    monkeypatch.setattr(catalog.shutil, "which", lambda _binary: None)
    with pytest.raises(RuntimeError, match=reason) as raised:
        catalog.prepare_codex_catalog("codex", ["kimi-k3"])
    # A missing binary is its own error type, so configure can degrade on it alone, and its
    # message names the next step.
    assert isinstance(raised.value, catalog.CodexNotInstalledError) is isinstance(
        error, FileNotFoundError
    )
    if isinstance(error, FileNotFoundError):
        assert "Install Codex (or put it on PATH) and retry `ug configure`." in str(raised.value)
    assert len(calls) == (2 if fail_validation else 1)


def test_a_binary_that_resolves_but_fails_to_launch_is_not_reported_missing(monkeypatch):
    # A shim whose shebang names a missing absolute interpreter raises ENOENT even though
    # PATH resolves the binary: that is a real catalog failure, never the degrade-on-missing
    # case.
    def launch_fails(argv, **kwargs):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(catalog.subprocess, "run", launch_fails)
    monkeypatch.setattr(catalog.shutil, "which", lambda _binary: "/usr/bin/codex")

    with pytest.raises(RuntimeError, match="Upgrade the active Codex") as raised:
        catalog.prepare_codex_catalog("codex", ["kimi-k3"])

    assert not isinstance(raised.value, catalog.CodexNotInstalledError)


class TestRunCatalogCommand:
    def test_decodes_utf8_output_even_when_locale_defaults_to_cp1252(self, tmp_path, monkeypatch):
        # Force the dependency's omitted encoding to behave like Windows on every host.
        real_run = catalog.subprocess.run

        def run_with_cp1252_default(*args, **kwargs):
            if kwargs.get("text") and "encoding" not in kwargs:
                kwargs["encoding"] = "cp1252"
            return real_run(*args, **kwargs)

        monkeypatch.setattr(catalog.subprocess, "run", run_with_cp1252_default)
        script = r"import sys; sys.stdout.buffer.write('“fast” — ok'.encode('utf-8'))"
        result = catalog._run_catalog_command(sys.executable, ["-c", script], str(tmp_path))
        assert result.stdout == "“fast” — ok"


class TestConfiguredPaths:
    def test_lists_catalog_when_a_static_model_list_drives_codex(self):
        from ucode.agents.codex import CODEX_MODEL_CATALOG_PATH, configured_paths

        paths = configured_paths({"codex_static_models": ["system.ai.gpt-5-6-sol"]})
        assert str(CODEX_MODEL_CATALOG_PATH) in paths

    def test_omits_catalog_without_a_static_list_or_under_a_provider(self):
        from ucode.agents.codex import CODEX_MODEL_CATALOG_PATH, configured_paths

        assert str(CODEX_MODEL_CATALOG_PATH) not in configured_paths({})
        under_provider = configured_paths(
            {
                "codex_static_models": ["system.ai.gpt-5-6-sol"],
                "provider_services": {"codex": "main.ucode.ci_openai_mps"},
            }
        )
        assert str(CODEX_MODEL_CATALOG_PATH) not in under_provider
