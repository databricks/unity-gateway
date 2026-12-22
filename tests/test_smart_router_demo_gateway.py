"""Gateway adapter discovery checks at fake external boundaries, without authentication."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from tests.smart_router_demo_helpers import FIXTURE, FakeGateway
from ucode import databricks, workspace
from ucode.agents import claude, codex
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing import v2
from ucode.smart_routing.demo import preflight as preflight_module
from ucode.smart_routing.demo.preflight import WorkspaceGateway


@pytest.fixture
def configured_gateway(monkeypatch, tmp_path):
    monkeypatch.setattr(workspace, "_pinned", False)
    monkeypatch.setattr(workspace, "_active_host", None)
    monkeypatch.setattr(workspace, "_active_workspace_id", None)
    monkeypatch.setattr(
        databricks, "fetch_databricks_token_without_reauth", lambda *args: "synthetic"
    )
    monkeypatch.setattr(preflight_module, "executable", lambda name: sys.executable)
    monkeypatch.setattr(
        subprocess_cross_os,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout="3.0.0", returncode=0),
    )
    settings = tmp_path / "settings.json"
    settings.write_text("{}")
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings)
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", settings)
    monkeypatch.setattr(
        databricks,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: databricks.AnthropicModelCatalog(
            ["system.ai.main", "system.ai.workspace-extra"], {}
        ),
    )
    return WorkspaceGateway(
        {
            "workspace": "https://workspace.invalid",
            "codex_models": ["system.ai.saved"],
            "oss_models": ["system.ai.other"],
        }
    )


def test_claude_route_inventory_uses_launch_picker_and_resolves_family_aliases(
    configured_gateway, monkeypatch
):
    picker = databricks.AnthropicModelCatalog(["databricks-claude-main", "system.ai.cheap"], {})
    monkeypatch.setattr(v2, "model_picker_catalog", lambda: picker)

    # Workspace enumeration is separate; it cannot replace the session's picker candidates.
    monkeypatch.setattr(
        databricks,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: databricks.AnthropicModelCatalog(["system.ai.workspace-extra"], {}),
    )
    monkeypatch.setattr(claude, "native_settings_paths", lambda **kwargs: ())
    monkeypatch.setattr(
        claude,
        "_compose_v2_settings",
        lambda args: (
            {
                "env": {
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-main",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.cheap",
                }
            },
            [],
        ),
    )
    monkeypatch.setattr(claude, "settings_default_model", lambda state, **kwargs: "opus")
    inventory = configured_gateway.inventory("claude", None)
    assert inventory.ready
    assert inventory.main_model == "system.ai.claude-main"
    assert set(inventory.defaults) == {"system.ai.claude-main", "system.ai.cheap"}
    assert inventory.route_models == ["system.ai.claude-main", "system.ai.cheap"]


def test_claude_without_picker_uses_gateway_catalog(configured_gateway, monkeypatch):
    monkeypatch.setattr(v2, "model_picker_catalog", lambda: None)
    monkeypatch.setattr(
        databricks,
        "list_anthropic_model_catalog",
        lambda *args, **kwargs: databricks.AnthropicModelCatalog(["system.ai.claude-main"], {}),
    )
    monkeypatch.setattr(claude, "native_settings_paths", lambda **kwargs: ())
    monkeypatch.setattr(claude, "_compose_v2_settings", lambda args: ({"env": {}}, []))
    monkeypatch.setattr(claude, "settings_default_model", lambda state, **kwargs: None)
    inventory = configured_gateway.inventory("claude", None)
    assert inventory.main_model is None  # A catalog's first model is not a native default.
    assert inventory.route_models == ["system.ai.claude-main"]


def test_codex_external_catalog_precedes_saved_models_and_does_not_guess_main(
    configured_gateway, monkeypatch
):
    monkeypatch.setattr(
        codex,
        "configured_external_catalog",
        lambda args: SimpleNamespace(models=["system.ai.external"]),
    )
    monkeypatch.setattr(codex, "settings_default_model", lambda state: None)
    inventory = configured_gateway.inventory("codex", None)
    assert inventory.ready
    assert inventory.route_models == ["system.ai.external"]
    assert inventory.main_model is None


@pytest.mark.parametrize("source", ["provider", "schema"])
def test_codex_selected_source_discovers_exact_launch_catalog(
    configured_gateway, monkeypatch, source
):
    state_key = "provider_services" if source == "provider" else "model_locations"
    configured_gateway.state[state_key] = {
        "codex": "catalog.schema.provider" if source == "provider" else "catalog.schema"
    }
    monkeypatch.setattr(codex, "configured_external_catalog", lambda args: None)
    monkeypatch.setattr(codex, "settings_default_model", lambda state: "system.ai.main")
    calls = []

    def catalog(*args, **kwargs):
        calls.append(kwargs)
        return {"models": [{"slug": "system.ai.source"}]}

    monkeypatch.setattr(databricks, "_fetch_codex_model_catalog", catalog)
    inventory = configured_gateway.inventory("codex", None)
    assert inventory.route_models == ["system.ai.source"]
    assert calls[0]["identifier"] == configured_gateway.state[state_key]["codex"]
    assert calls[0]["source"] == (
        databricks.CodexCatalogSource.PROVIDER
        if source == "provider"
        else databricks.CodexCatalogSource.PARENT_SCHEMA
    )


def test_validation_keeps_full_recipe_payload(configured_gateway, monkeypatch):
    from ucode.smart_routing import route_validation

    payload = {
        "is_supported": False,
        "metadata": {"routing_unsupported_reason": "missing_required_tier_option"},
        "available_route_options": [{"model": "system.ai.expected", "harness": "codex"}],
        "unrelated": "not persisted",
    }
    monkeypatch.setattr(
        route_validation, "inspect_route_options", lambda *args, **kwargs: (payload, None)
    )
    result, reason = configured_gateway.validate("codex", ["system.ai.main"])
    assert reason is None
    assert result["unrelated"] == "not persisted"
    assert result["available_route_options"][0]["model"] == "system.ai.expected"


def test_relayed_harness_is_blocked_not_misrepresented(configured_gateway):
    configured_gateway.state["codex_relayed"] = True
    with pytest.raises(RuntimeError, match="Subscription-relayed"):
        configured_gateway.inventory("codex", None)


@pytest.mark.parametrize(
    "name,harness",
    [("supported", "claude"), ("unsupported", "codex"), ("supported-opaque", "claude")],
)
def test_recipe_doctor_preserves_payload_and_reports_missing_lists(name, harness):
    import json

    from ucode.smart_routing.demo.preflight import preflight

    payload = json.loads((FIXTURE / f"recipe-{name}.json").read_text())
    client = FakeGateway()
    client.validation = payload
    result = preflight(None, client, harnesses=(harness,))
    assert result.recipe_inventory[harness] == payload
    table = result.recipe_tables[harness]
    if name == "supported-opaque":
        assert "recipe model list not returned" in table["notice"]
        assert not table["rows"]
    else:
        assert any(
            row["status"] == "recipe uses and your session offers"
            and row["priced"]
            and row["callable"]
            for row in table["rows"]
        )
        assert any(row["status"] == "ineligible" and row["reason"] for row in table["rows"])
        assert any(
            row["status"] == "not offered by this session" and row["model"] == "system.ai.extra"
            for row in table["rows"]
        )
        assert not any(row["model"] == "system.ai.wrong-harness" for row in table["rows"])
    assert not any(row["check"] == "demo repository" for row in result.checks)


def test_source_classification_is_read_only_and_checks_family_defaults(tmp_path, monkeypatch):
    import json

    from ucode.smart_routing.demo.configuration import source_configuration

    settings = tmp_path / "ucode-settings.json"
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": "https://workspace.invalid/ai-gateway/anthropic",
                    "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-main",
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "other.models.small",
                }
            }
        )
    )
    monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", settings)
    monkeypatch.setattr(claude, "native_settings_paths", lambda **kwargs: ())
    monkeypatch.setattr(
        claude, "settings_default_model", lambda state, **kwargs: "system.ai.claude-main"
    )
    before = settings.read_bytes()
    result = source_configuration({"workspace": "https://workspace.invalid"}, "claude")
    assert result.databricks_hosted  # UC namespace alone says nothing about external hosting.
    assert "other.models.small" in result.models
    assert "--model-location system.ai" in result.command
    assert settings.read_bytes() == before


@pytest.mark.parametrize(
    "harness,setting", [("claude", "provider"), ("codex", "location"), ("codex", "relay")]
)
def test_source_classifies_provider_location_and_subscription(
    configured_gateway, monkeypatch, harness, setting
):
    from ucode.smart_routing.demo.configuration import source_configuration

    state = dict(configured_gateway.state)
    if setting == "provider":
        state["provider_services"] = {harness: "catalog.schema.provider"}
    elif setting == "location":
        state["model_locations"] = {harness: "catalog.schema"}
    else:
        state[f"{harness}_relayed"] = True
    result = source_configuration(state, harness)
    assert not result.databricks_hosted
    assert (
        setting in result.description
        if setting != "location"
        else "non-gateway" in result.description
    )


def test_custom_source_decline_and_noninteractive_never_configure_or_change_files(tmp_path):
    from ucode.smart_routing.demo.configuration import SourceConfiguration, ensure_hosted_sources

    files = [
        tmp_path / name
        for name in ("state.json", "ucode-settings.json", ".claude.json", "config.toml")
    ]
    for path in files:
        path.write_text("user-owned content")

    class Client:
        def source(self, harness, model=None):
            return SourceConfiguration(
                harness,
                "provider custom.models.p",
                False,
                ["ug", "configure", "--agent", harness, "--model-location", "system.ai"],
            )

    calls = []
    for interactive in (False, True):
        with pytest.raises(ValueError, match="ug configure.*--model-location system.ai"):
            ensure_hosted_sources(
                Client(),
                ("claude",),
                model=None,
                interactive=interactive,
                confirm=lambda question: False,
                reconfigure=lambda harness: calls.append(harness),
            )
    assert not calls
    assert all(path.read_text() == "user-owned content" for path in files)


def test_reconfigure_requires_separate_consent_and_rechecks_source():
    from ucode.smart_routing.demo.configuration import SourceConfiguration, ensure_hosted_sources

    class Client:
        configured = False

        def source(self, harness, model=None):
            return SourceConfiguration(
                harness,
                "system.ai" if self.configured else "custom provider",
                self.configured,
                ["ug", "configure", "--agent", harness, "--model-location", "system.ai"],
            )

    client = Client()
    questions = []

    def confirm(question):
        questions.append(question)
        return True

    def reconfigure(harness):
        assert questions
        assert "future" in questions[-1]
        client.configured = True

    changes = ensure_hosted_sources(
        client, ("claude",), model=None, interactive=True, confirm=confirm, reconfigure=reconfigure
    )
    assert changes and client.configured


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_real_persistent_writers_never_receive_demo_tags_and_claude_is_byte_identical(
    tmp_path, monkeypatch, harness
):
    import json

    from ucode.config_io import read_toml_safe
    from ucode.constants import SMART_ROUTING_CONFIG_KEYS
    from ucode.smart_routing.demo.runner import child_environment

    module = claude if harness == "claude" else codex
    monkeypatch.setattr(
        module,
        "agent_version",
        lambda *args, **kwargs: "0.178.0" if harness == "codex" else "2.1.331",
    )
    if harness == "claude":
        monkeypatch.setattr(
            claude, "refresh_managed_config", lambda *args, **kwargs: SimpleNamespace(manifest=None)
        )
    state = {
        "workspace": "https://workspace.invalid",
        "claude_models": {"opus": "system.ai.claude-main"},
        "codex_models": [],
        "codex_default_model": "system.ai.main",
    }
    outputs = []
    docs = []
    for arm in ("off", "on"):
        child = child_environment({}, "demo-private-run", arm, "fix")
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        monkeypatch.setenv("UG_HEADERS", child["UG_HEADERS"])
        for key in SMART_ROUTING_CONFIG_KEYS:
            monkeypatch.setenv(
                key, "1" if arm == "on" and key == "ENABLE_SMART_ROUTING_V2" else "0"
            )
        module.write_tool_config(state, "system.ai.main")
        path = module.CLAUDE_SETTINGS_PATH if harness == "claude" else module.CODEX_CONFIG_PATH
        outputs.append(path.read_bytes())
        assert b"demo-private-run" not in outputs[-1]
        assert b"demo_arm" not in outputs[-1]
        docs.append(json.loads(outputs[-1]) if harness == "claude" else read_toml_safe(path))
    if harness == "claude":
        assert outputs[0] == outputs[1]
    else:
        # Existing Codex core behavior is intentionally unchanged: only the recipe header differs.
        for doc in docs:
            doc["model_providers"]["Databricks"]["http_headers"].pop(
                codex.SMART_ROUTER_RECIPE_HEADER, None
            )
        assert docs[0] == docs[1]


def test_read_only_doctor_blocks_custom_source_before_authentication(tmp_path, monkeypatch):
    from ucode.smart_routing.demo.preflight import preflight

    profile = tmp_path / "ucode.config.toml"
    profile.write_text(
        'model_provider = "Other"\n[model_providers.Other]\nbase_url = "https://provider.invalid/v1"\n'
    )
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", profile)
    monkeypatch.setattr(codex, "settings_default_model", lambda state: "custom.models.main")

    def no_auth(*args, **kwargs):
        raise AssertionError("An unsupported source must block before authentication.")

    monkeypatch.setattr(databricks, "fetch_databricks_token_without_reauth", no_auth)
    client = WorkspaceGateway({"workspace": "https://workspace.invalid"})
    before = profile.read_bytes()
    result = preflight(None, client, harnesses=("codex",))
    assert result.blocked
    assert any(row["check"] == "Models source" and not row["ok"] for row in result.checks)
    assert profile.read_bytes() == before


@pytest.mark.real_validation_transport
def test_public_recipe_inspection_keeps_success_payload(monkeypatch):
    import json

    from ucode.smart_routing import route_validation

    payload = json.loads((FIXTURE / "recipe-supported.json").read_text())
    calls = []

    def post(url, token, body, **kwargs):
        calls.append(body)
        return payload, None

    monkeypatch.setattr(route_validation, "_http_post_json", post)
    result, reason = route_validation.inspect_route_options(
        "https://workspace.invalid",
        "synthetic",
        [("system.ai.main", "claude")],
        router_name="stable",
    )
    assert reason is None and result == payload
    assert calls[0]["route_selector"]["router_name"] == "stable"


def test_uc_namespace_prices_use_own_rates_and_hosted_check_remains_separate(
    configured_gateway, monkeypatch
):
    import json

    from ucode.smart_routing.pricing import model_key

    rates = json.loads((FIXTURE / "workspace-endpoint-rates.json").read_text())
    rates.append(
        {
            "model_service": "MAIN.MODELS.MODEL-A[1m]",
            "costs": [
                {"unit": "USD", "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": "7"}]}
            ],
        }
    )
    lookups = []

    def service(name, *args, **kwargs):
        lookups.append(name)
        if name.endswith("external"):
            destination = {"external_model_config": {"target": {"model": "external-model"}}}
        else:
            destination = {"pay_per_token_config": {"model": "system.ai.model-a"}}
        routing = {"destinations": [destination]}
        if name.endswith("mixed"):
            routing["fallback"] = {
                "destinations": [{"pay_per_token_config": {"model": "system.ai.model-b"}}]
            }
        return {"config": {"routing": routing}}, None

    monkeypatch.setattr(databricks, "get_model_service", service)
    requested = []

    def endpoint_rates(workspace, token, models):
        requested.extend(models)
        keys = {model_key(model) for model in models}
        return [rate for rate in rates if model_key(rate["model_service"]) in keys], None

    monkeypatch.setattr(databricks, "fetch_endpoint_rates", endpoint_rates)
    prices = configured_gateway.prices(
        [
            "main.models.model-a[1m]",
            "main.models.mixed",
            "main.models.external",
            "system.ai.model-a",
            "system.ai.model-unpriced",
        ]
    )
    assert str(prices["MAIN.MODELS.MODEL-A[1m]"].input) == "7"
    assert prices["MAIN.MODELS.MODEL-A[1m]"].input != prices["system.ai.model-a"].input
    assert "main.models.mixed" not in prices and "main.models.external" not in prices
    assert "system.ai.model-unpriced" not in prices
    assert set(requested) == {
        "main.models.model-a",
        "main.models.mixed",
        "main.models.external",
        "system.ai.model-a",
        "system.ai.model-unpriced",
    }
    assert lookups == []
    assert configured_gateway.hosted("main.models.model-a[1m]")[0] is True
    assert configured_gateway.hosted("main.models.mixed")[0] is True  # hosted, but no single price
    assert configured_gateway.hosted("main.models.external")[0] is False
    assert model_key("main.models.model-a[1m]") == "main.models.model-a"


@pytest.mark.parametrize("source", ["main.models.worker", "main.providers.example.model"])
def test_demo_legacy_rates_leave_custom_source_unpriced(configured_gateway, monkeypatch, source):
    hosted = "system.ai.example"
    requests = []

    def post(_url, _token, payload, **_kwargs):
        assert set(payload["model_sources"]) == {source, hosted}
        return None, "HTTP 404"

    def get(url, _token, **_kwargs):
        requests.append(url)
        assert "/endpoint-rates:batchGet?" in url
        assert source not in url
        return {
            "model_service_rates": [
                {
                    "model_service": hosted,
                    "costs": [
                        {
                            "unit": "USD",
                            "token_costs": [{"token_type": "TOKEN_TYPE_INPUT", "cost": 1}],
                        }
                    ],
                }
            ]
        }, None

    monkeypatch.setattr(databricks, "_http_post_json", post)
    monkeypatch.setattr(databricks, "_http_get_json", get)
    prices = configured_gateway.prices([source, hosted])
    assert set(prices) == {hosted}
    assert prices[hosted].input == 1
    assert len(requests) == 1


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_probe_strips_context_suffix_and_codex_uses_minimum_output_limit(
    configured_gateway, monkeypatch, harness
):
    calls = []

    def post(url, token, body, **kwargs):
        calls.append((url, body))
        return {"usage": {"input_tokens": 1, "output_tokens": 1}}, None

    monkeypatch.setattr(databricks, "_http_post_json", post)
    assert configured_gateway.probe(harness, "team.models.example[1m]") is None
    assert calls[0][1]["model"] == "team.models.example"
    assert calls[0][1]["max_tokens" if harness == "claude" else "max_output_tokens"] == (
        1 if harness == "claude" else 16
    )


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_synthetic_recipe_payload_partitions_union_without_claiming_missing_models(harness):
    import json

    from ucode.smart_routing.demo.preflight import recipe_table

    payload = json.loads((FIXTURE / f"workspace-validate-{harness}.json").read_text())["payload"]
    eligible = [row["model"] for row in payload["eligible_route_options"]]
    ineligible = [row["model"] for row in payload["ineligible_route_options"]]
    offered = eligible[:1]
    table = recipe_table(
        payload, harness, offered, ["missing.models.expected"], {}, eligible + ineligible
    )
    assert any(row["status"] == "recipe uses and your session offers" for row in table["rows"])
    assert any(row["status"].startswith("recipe could use") for row in table["rows"])
    assert any(
        row["status"] == "ineligible" and row["reason"] == "model_not_in_recipe"
        for row in table["rows"]
    )
    assert any(row["status"] == "expected by demo but not in workspace" for row in table["rows"])
    assert not table["available_options_returned"]
    assert "unknowable" in table["caveat"]


def test_demo_validates_only_offered_models():
    from dataclasses import replace

    from ucode.smart_routing.demo.content import load_manifest
    from ucode.smart_routing.demo.preflight import preflight

    class UnionGateway(FakeGateway):
        def __init__(self):
            super().__init__()
            self.calls = []

        def inventory(self, harness, model):
            original = super().inventory(harness, model)
            return replace(original, listed_models=[*original.listed_models, "system.ai.extra"])

        def validate(self, harness, models):
            self.calls.append((harness, models))
            return {"is_supported": True}, None

    client = UnionGateway()
    manifest = replace(
        load_manifest(FIXTURE),
        expected_route_models={"claude": ["system.ai.expected"], "codex": []},
    )
    preflight(manifest, client, harnesses=("claude",), skip_missing=True)
    assert len(client.calls) == 1
    assert set(client.calls[0][1]) == {
        "system.ai.main",
        "system.ai.cheap",
    }


def test_synthetic_workspace_fixtures_preserve_protocol_edges_without_identifiers():
    import json

    calls = json.loads((FIXTURE / "workspace-test-calls.json").read_text())
    rates = json.loads((FIXTURE / "workspace-endpoint-rates.json").read_text())
    assert any(row["model"].endswith("[1m]") and "404" in (row["reason"] or "") for row in calls)
    assert any(
        "max_output_tokens" in (row["reason"] or "") and ">= 16" in row["reason"] for row in calls
    )
    assert any(row["reason"] is None and row["model"] == "main.models.model-a" for row in calls)
    assert "system.ai.model-unpriced" not in {row["model_service"] for row in rates}

    def check(value):
        if isinstance(value, dict):
            assert not {"id", "request_id", "session_id", "workspace_id", "host"}.intersection(
                value
            )
            for child in value.values():
                check(child)
        elif isinstance(value, list):
            for child in value:
                check(child)

    for path in FIXTURE.glob("workspace-*.json"):
        check(json.loads(path.read_text()))


@pytest.mark.parametrize("tag_source", ["user", "managed", None])
def test_codex_request_tags_respect_both_config_layers(tmp_path, monkeypatch, tag_source):
    from ucode.constants import AI_GATEWAY_REQUEST_TAGS_HEADER

    user, managed = tmp_path / "ucode.config.toml", tmp_path / "managed_config.toml"
    monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", user)
    monkeypatch.setattr(codex, "codex_managed_config_path", lambda: managed)
    monkeypatch.setattr(codex, "published_agent_config_used", lambda: False)
    monkeypatch.setattr(codex, "_requirements_locks_provider", lambda: False)
    for name, path in [("user", user), ("managed", managed)]:
        key = AI_GATEWAY_REQUEST_TAGS_HEADER.lower() if name == tag_source else "Other"
        path.write_text(f'[model_providers.Databricks.http_headers]\n"{key}" = "existing"\n')
    assert codex.launch_request_tags_supported() is (tag_source is None)
