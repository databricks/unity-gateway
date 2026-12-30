"""Tests for agents/model_sources.py."""

from __future__ import annotations

import pytest

import ucode.databricks as db_mod
from ucode.agents import model_sources

WS = "https://example.databricks.com"


class TestProviderWildcardCatalogSelection:
    @pytest.mark.parametrize(
        ("provider_type", "tool", "codex_catalog", "expected"),
        [
            # Claude expands from the Anthropic catalog even on a provider type that the
            # provider-based selection used to route to an empty Codex catalog.
            ("microsoft_foundry", "claude", [], ["claude-a", "claude-b", "claude-c"]),
            # Codex expands from the Codex catalog even on an Anthropic-API provider type.
            ("amazon_bedrock", "codex", [{"slug": "gpt-a"}], ["gpt-a"]),
            # Other tools fall back to provider-based selection: Anthropic-API provider
            # types use the Anthropic catalog, everything else the Codex catalog.
            ("anthropic", "copilot", [], ["claude-a", "claude-b", "claude-c"]),
            ("microsoft_foundry", "copilot", [{"slug": "gpt-a"}], ["gpt-a"]),
        ],
    )
    def test_provider_wildcard_uses_tool_catalog(
        self, monkeypatch, provider_type, tool, codex_catalog, expected
    ):
        service = "main.test.provider"
        source = f"{service}.*"

        def get_json(url, token, **kwargs):
            if "/unity-catalog/model-provider-services/" in url:
                return {
                    "name": f"model-provider-services/{service}",
                    "config": {
                        "provider_type": provider_type,
                        "targets": [
                            {"model": "claude-a", "native_api_types": ["anthropic/v1/messages"]}
                        ],
                    },
                }, None
            if "/anthropic/" in url:
                headers = {name.lower(): value for name, value in kwargs["headers"].items()}
                assert headers[db_mod.MODEL_PROVIDER_SERVICE_HEADER.lower()] == service
                return {
                    "data": [
                        {"id": name} for name in ("claude-a", "claude-b", f"{service}.claude-c")
                    ]
                }, None
            assert "/codex/" in url
            assert kwargs["headers"][db_mod.MODEL_PROVIDER_SERVICE_HEADER] == service
            return {"models": codex_catalog}, None

        monkeypatch.setattr(db_mod, "_http_get_json", get_json)

        models, live = model_sources.resolve_model_sources([source], tool, WS, "token")

        qualified = [f"{service}.{name}" for name in expected]
        assert models == qualified
        assert live == ({source: qualified} if qualified else {})


class TestSchemaWildcardOutcomes:
    @pytest.fixture
    def listing(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_get_anthropic_models_json",
            lambda *_a, **_k: ({"data": []}, None, "fixture-digest"),
        )

        def codex_empty(*_a, **_k):
            raise db_mod.CodexModelCatalogEmpty("no Codex models")

        monkeypatch.setattr(db_mod, "_fetch_codex_model_catalog", codex_empty)

    @pytest.mark.parametrize("tool", ["claude", "codex"])
    def test_a_schema_with_no_models_is_empty_not_an_error(self, listing, tool):
        assert model_sources.SCHEMA_MODEL_CATALOGS[tool](WS, "token", "main.default") == ([], None)

    @pytest.fixture
    def failing(self, monkeypatch):
        def fail(*_a, **_k):
            raise RuntimeError("network error")

        monkeypatch.setattr(db_mod, "_fetch_codex_model_catalog", fail)

    def test_an_error_only_warns_unless_strict(self, failing, warnings):
        sources = ["system.ai.claude-x", "main.default.*"]
        assert model_sources.resolve_model_sources(sources, "codex", WS, "token") == (
            ["system.ai.claude-x"],
            {},
        )
        assert len(warnings) == 1
        warnings.clear()
        with pytest.raises(RuntimeError, match=r"main\.default\.\*"):
            model_sources.resolve_model_sources(sources, "codex", WS, "token", strict=True)
        assert warnings == []

    @pytest.fixture
    def warnings(self, monkeypatch) -> list[str]:
        warnings: list[str] = []
        monkeypatch.setattr(model_sources, "print_warning", warnings.append)
        return warnings

    def test_strict_uses_a_fallback_for_an_error_with_a_warning(self, failing, warnings):
        models, _live = model_sources.resolve_model_sources(
            ["main.default.*"],
            "codex",
            WS,
            "token",
            fallbacks={"main.default.*": ["main.default.gpt-a"]},
            strict=True,
        )
        assert models == ["main.default.gpt-a"]
        assert len(warnings) == 1

    def test_strict_leaves_out_an_empty_wildcard_with_a_note_not_a_warning(
        self, listing, warnings, monkeypatch
    ):
        notes: list[str] = []
        monkeypatch.setattr(model_sources, "print_note", notes.append)
        sources = ["system.ai.claude-x", "main.default.*"]
        assert model_sources.resolve_model_sources(sources, "codex", WS, "token", strict=True) == (
            ["system.ai.claude-x"],
            {},
        )
        assert warnings == []
        assert len(notes) == 1
        assert "main.default.*" in notes[0]


@pytest.mark.parametrize(
    ("schema", "offers_listed_model"), [("system.ai", True), ("main.default", False)]
)
def test_copilot_schema_wildcard_keeps_only_models_launch_can_offer(
    monkeypatch, schema, offers_listed_model
):
    listed = f"{schema}.grok-4-7"
    gemini = f"{schema}.gemini-3-5-flash"
    entries = [
        db_mod.ModelServiceEntry(f"{schema}.claude-sonnet-5-5"),
        db_mod.ModelServiceEntry(
            listed, api_types=("mlflow/v1/chat/completions",), tool_calling=True
        ),
        db_mod.ModelServiceEntry(gemini, api_types=("anthropic/v1/messages",)),
    ]
    monkeypatch.setattr(
        model_sources, "list_model_service_entries", lambda *_a, **_k: (entries, None)
    )
    models, _live = model_sources.resolve_model_sources([f"{schema}.*"], "copilot", WS, "token")
    assert f"{schema}.claude-sonnet-5-5" in models
    assert (listed in models) is offers_listed_model
    # Launch rebuilds a Gemini model's route only from discovery, which covers `system.ai` alone.
    assert (gemini in models) is offers_listed_model


class TestOpenCodeFamilySchemaWildcards:
    """Kilo and OpenCode expand a schema wildcard to every model the schema lists, as discovery does."""

    @pytest.mark.parametrize("tool", ["opencode", "kilo"])
    def test_schema_wildcard_expands_to_the_schema_models(self, monkeypatch, tool):
        entries = [
            db_mod.ModelServiceEntry("main.default.claude-sonnet-5-5"),
            db_mod.ModelServiceEntry("main.default.gpt-5-5"),
            db_mod.ModelServiceEntry("main.default.gemini-3-1-flash-image"),
            db_mod.ModelServiceEntry("main.default.gemini-embedding-001"),
        ]
        seen = []

        def list_entries(workspace, token, *, parent_schema=None, **_kwargs):
            seen.append(parent_schema)
            return entries, None

        monkeypatch.setattr(model_sources, "list_model_service_entries", list_entries)

        models, live = model_sources.resolve_model_sources(["main.default.*"], tool, WS, "token")

        assert seen == ["main.default"]
        assert models == ["main.default.claude-sonnet-5-5", "main.default.gpt-5-5"]
        assert live == {"main.default.*": models}

    def test_kilo_and_opencode_are_expandable_tools(self):
        assert {"kilo", "opencode"} <= set(model_sources.SCHEMA_MODEL_CATALOGS)
