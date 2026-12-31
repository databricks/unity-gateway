"""Tests for databricks.py — pure helpers and URL builders that don't hit the network."""

from __future__ import annotations

import configparser
import dataclasses
import hashlib
import json
import os
import ssl
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs

import pytest

import ucode.custom_oauth as custom_oauth_mod
import ucode.databricks as db_mod
from tests.auth_test_helpers import isolate_auth_paths
from tests.conftest import (
    _clear_proxy_env,
    _force_pooled,
    _reset_pooled_client,
    _stub_tls_apply,
    metric_observations,
    write_fake_databricks_cli,
    write_fake_executable,
)
from ucode import metrics
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER
from ucode.databricks import (
    _format_subprocess_result,
    _parse_databricks_cli_version,
    _run_databricks_cli_installer,
    _scrub_databrickscfg,
    _scrub_json,
    all_users_can_use_schema,
    build_auth_shell_command,
    build_auth_token_argv,
    build_databricks_cli_env,
    build_opencode_base_urls,
    build_otel_headers_argv,
    build_otel_headers_shell_command,
    build_otel_traces_endpoint,
    build_shared_base_urls,
    build_skills_mcp_url,
    build_tool_base_url,
    classify_model_family,
    clear_databricks_cli_cache,
    databricks_cli_installed,
    databricks_cli_path,
    databricks_cli_version,
    ensure_databricks_cli_version,
    ensure_pat_bearer,
    fetch_databricks_token_untimed,
    get_databricks_profiles,
    get_databricks_token,
    install_ai_tools,
    install_databricks_cli,
    list_databricks_apps,
    list_workspace_budgets,
    upgrade_databricks_cli,
    workspace_hostname,
    workspace_origin,
)

WS = "https://example.databricks.com"
WS_HOST = "example.databricks.com"


class _FakeResponse:
    """Minimal urlopen context manager returning a JSON body, or raw bytes as given."""

    status = 200

    def __init__(self, payload: dict | bytes):
        self._body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class TestFetchCodexMpsModelCatalog:
    def test_sends_provider_header(self, monkeypatch):
        seen = {}

        def fake_get(url, token, **kwargs):
            seen.update(url=url, token=token, **kwargs)
            return {"models": [{"slug": "gpt-mps"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        result = db_mod._fetch_codex_model_catalog(
            WS,
            "tok",
            source=db_mod.CodexCatalogSource.PROVIDER,
            identifier="main.default.openai",
        )

        assert result["models"][0]["slug"] == "gpt-mps"
        assert seen["url"] == f"{WS}/ai-gateway/codex/v1/models"
        assert seen["headers"] == {"Databricks-Model-Provider-Service": "main.default.openai"}

    def test_rejects_empty_catalog(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda *args, **kwargs: ({"models": []}, None)
        )

        with pytest.raises(RuntimeError, match="returned no Codex models"):
            db_mod._fetch_codex_model_catalog(
                WS,
                "tok",
                source=db_mod.CodexCatalogSource.PROVIDER,
                identifier="main.default.openai",
            )


class TestFetchCodexParentModelCatalog:
    def test_sends_parent_header(self, monkeypatch):
        seen = {}

        def fake_get(url, token, **kwargs):
            seen.update(url=url, token=token, **kwargs)
            return {"models": [{"slug": "gpt-parent"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        result = db_mod._fetch_codex_model_catalog(
            WS,
            "tok",
            source=db_mod.CodexCatalogSource.PARENT_SCHEMA,
            identifier="main.default",
        )

        assert result["models"][0]["slug"] == "gpt-parent"
        assert seen["url"] == f"{WS}/ai-gateway/codex/v1/models"
        assert seen["headers"] == {"Databricks-Model-Service-Parent-Schema": "main.default"}

    def test_rejects_empty_catalog(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda *args, **kwargs: ({"models": []}, None)
        )

        with pytest.raises(
            RuntimeError, match="Parent schema main.default returned no Codex models"
        ):
            db_mod._fetch_codex_model_catalog(
                WS,
                "tok",
                source=db_mod.CodexCatalogSource.PARENT_SCHEMA,
                identifier="main.default",
            )

    def test_reports_disabled_route_as_unavailable(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda *args, **kwargs: (
                None,
                "HTTP 404 Not Found: codex/v1/models is not enabled for this workspace",
            ),
        )

        with pytest.raises(db_mod.CodexMpsModelCatalogUnavailable):
            db_mod._fetch_codex_model_catalog(
                WS,
                "tok",
                source=db_mod.CodexCatalogSource.PROVIDER,
                identifier="main.default.openai",
            )

    def test_keeps_other_discovery_errors_fatal(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda *args, **kwargs: (None, "HTTP 403 Forbidden"),
        )

        with pytest.raises(RuntimeError, match="HTTP 403 Forbidden") as exc_info:
            db_mod._fetch_codex_model_catalog(
                WS,
                "tok",
                source=db_mod.CodexCatalogSource.PROVIDER,
                identifier="main.default.openai",
            )

        assert not isinstance(exc_info.value, db_mod.CodexMpsModelCatalogUnavailable)


class TestWorkspaceHostname:
    def test_extracts_hostname(self):
        assert workspace_hostname(WS) == "example.databricks.com"

    def test_handles_path(self):
        assert (
            workspace_hostname("https://foo.azuredatabricks.net/some/path")
            == "foo.azuredatabricks.net"
        )

    def test_invalid_url_raises(self):
        with pytest.raises((RuntimeError, ValueError)):
            workspace_hostname("")

    def test_origin_preserves_explicit_scheme_and_port(self):
        assert workspace_origin("http://127.0.0.1:54321/path") == "http://127.0.0.1:54321"


class _FakeResponseWithHeaders(_FakeResponse):
    def __init__(self, payload: dict, headers: dict):
        super().__init__(payload)
        self.headers = headers


class TestWorkspaceOrgId:
    def _stub_response(self, monkeypatch, headers: dict) -> None:
        monkeypatch.setattr(
            db_mod,
            "_http_open",
            lambda request, timeout=None: _FakeResponseWithHeaders({"ok": True}, headers),
        )

    def test_captures_org_id_header_from_get(self, monkeypatch):
        self._stub_response(monkeypatch, {"X-Databricks-Org-Id": "1234567890"})

        db_mod._http_get_json(f"{WS}/api/2.1/unity-catalog/skills", "token")

        assert db_mod.workspace_org_id(WS) == "1234567890"

    def test_absent_until_a_response_reveals_it(self):
        assert db_mod.workspace_org_id(WS) is None

    def test_missing_header_leaves_it_absent(self, monkeypatch):
        self._stub_response(monkeypatch, {})

        db_mod._http_get_json(f"{WS}/api/x", "token")

        assert db_mod.workspace_org_id(WS) is None


class TestBuildDatabricksCliEnv:
    def test_sets_databricks_host(self):
        env = build_databricks_cli_env(WS)
        assert env["DATABRICKS_HOST"] == WS

    def test_strips_ambient_profile_without_explicit_profile(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "other-workspace")

        env = build_databricks_cli_env(WS)

        assert env["DATABRICKS_HOST"] == WS
        assert "DATABRICKS_CONFIG_PROFILE" not in env

    def test_preserves_ambient_profile_with_explicit_profile(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "other-workspace")

        env = build_databricks_cli_env(WS, profile="stablebox")

        assert env["DATABRICKS_HOST"] == WS
        assert env["DATABRICKS_CONFIG_PROFILE"] == "other-workspace"


class TestBuildToolBaseUrl:
    def test_codex(self):
        url = build_tool_base_url("codex", WS)
        assert url == f"{WS}/ai-gateway/codex/v1"

    def test_claude(self):
        url = build_tool_base_url("claude", WS)
        assert url == f"{WS}/ai-gateway/anthropic"

    def test_gemini(self):
        url = build_tool_base_url("gemini", WS)
        assert url == f"{WS}/ai-gateway/gemini"

    def test_opencode_raises(self):
        with pytest.raises(RuntimeError, match="multiple base URLs"):
            build_tool_base_url("opencode", WS)

    def test_unsupported_tool_raises(self):
        with pytest.raises(RuntimeError, match="Unsupported"):
            build_tool_base_url("unknown", WS)


class TestBuildOtelTracesEndpoint:
    def test_appends_full_traces_path(self):
        assert build_otel_traces_endpoint(WS) == f"{WS}/ai-gateway/otel/v1/traces"

    def test_strips_trailing_slash(self):
        assert build_otel_traces_endpoint(WS + "/") == f"{WS}/ai-gateway/otel/v1/traces"


class TestBuildOpencodeBaseUrls:
    def test_returns_anthropic_gemini_and_oss(self):
        urls = build_opencode_base_urls(WS)
        assert urls["anthropic"] == f"{WS}/ai-gateway/anthropic/v1"
        assert urls["gemini"] == f"{WS}/ai-gateway/gemini/v1beta"
        assert urls["oss"] == f"{WS}/ai-gateway/mlflow/v1"


class TestBuildSharedBaseUrls:
    def test_contains_all_tools(self):
        urls = build_shared_base_urls(WS)
        assert "codex" in urls
        assert "claude" in urls
        assert "gemini" in urls
        assert "opencode" in urls

    def test_opencode_is_dict(self):
        urls = build_shared_base_urls(WS)
        assert isinstance(urls["opencode"], dict)

    def test_codex_url_format(self):
        urls = build_shared_base_urls(WS)
        assert urls["codex"] == f"{WS}/ai-gateway/codex/v1"


class TestBuildSkillsMcpUrl:
    def test_empty_locations_returns_bare_route(self):
        assert build_skills_mcp_url(WS, []) == f"{WS}/ai-gateway/skills/"

    def test_single_location_appends_schema_query(self):
        assert build_skills_mcp_url(WS, ["main.default"]) == (
            f"{WS}/ai-gateway/skills/?schema=main.default"
        )

    def test_multiple_locations_preserve_order(self):
        assert build_skills_mcp_url(WS, ["a.b", "c.d"]) == (
            f"{WS}/ai-gateway/skills/?schema=a.b&schema=c.d"
        )


class TestFetchAnthropicGatewayModels:
    def test_stops_before_accepting_an_unbounded_catalog(self, monkeypatch):
        pages = iter(range(101))

        def fetch(*args, **kwargs):
            cursor = str(next(pages))
            return {"data": [{"id": cursor}], "has_more": True, "last_id": cursor}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fetch)
        models, reason = db_mod.fetch_anthropic_gateway_models(WS, "token", headers={})
        assert models is None
        assert "100 pages" in reason

    def test_preserves_metadata_and_scope_across_pages(self, monkeypatch):
        first = {"id": "claude/first", "display_name": "First", "description": "Model"}
        second = {"id": "claude-second"}
        requests = []
        pages = iter(
            [
                {"data": [first], "has_more": True, "last_id": first["id"]},
                {"data": [second], "has_more": False},
            ]
        )

        def fetch(url, token, **kwargs):
            requests.append((url, token, kwargs))
            return next(pages), None

        monkeypatch.setattr(db_mod, "_http_get_json", fetch)
        headers = {"Databricks-Model-Provider-Service": "main.default.mps"}
        assert db_mod.fetch_anthropic_gateway_models(WS, "token", headers=headers) == (
            [first, second],
            None,
        )
        assert [request[0] for request in requests] == [
            f"{WS}/ai-gateway/anthropic/v1/models?limit=1000",
            f"{WS}/ai-gateway/anthropic/v1/models?limit=1000&after_id=claude%2Ffirst",
        ]
        assert all(
            request[1] == "token"
            and {name.lower(): value for name, value in request[2]["headers"].items()}[
                "databricks-model-provider-service"
            ]
            == headers["Databricks-Model-Provider-Service"]
            and request[2]["max_retries"] == 0
            and 0 < request[2]["timeout"] <= 2
            for request in requests
        )

    def test_skips_malformed_entries_without_rejecting_the_catalog(self, monkeypatch):
        valid = {"id": "claude-valid", "display_name": "Valid"}
        payload = {"data": [valid, {"id": ""}, {"id": None}, {"name": "no id"}, "claude-bare"]}
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *args, **kwargs: (payload, None))
        assert db_mod.fetch_anthropic_gateway_models(WS, "token", headers={}) == ([valid], None)

    @pytest.mark.parametrize(
        "responses",
        [
            [({"data": []}, None)],
            [({"data": [{"id": ""}]}, None)],
            [({"data": [{"id": "claude"}], "has_more": True, "last_id": "claude"}, None)] * 2,
            [
                ({"data": [{"id": "claude"}], "has_more": True, "last_id": "claude"}, None),
                (None, "HTTP 403"),
            ],
        ],
    )
    def test_rejects_failed_or_invalid_catalog(self, monkeypatch, responses):
        pages = iter(responses)
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *args, **kwargs: next(pages))
        models, reason = db_mod.fetch_anthropic_gateway_models(WS, "token", headers={})
        assert models is None
        assert reason


class TestDiscoverClaudeModels:
    def test_preserves_explicit_origin(self, monkeypatch):
        captured = {}

        def fake_get(url, token, **kwargs):
            captured["request"] = (url, token, kwargs)
            return {"data": []}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        db_mod.list_anthropic_models("http://127.0.0.1:43123", "token")

        assert captured["request"][0] == (
            "http://127.0.0.1:43123/ai-gateway/anthropic/v1/models?limit=1000"
        )

    def test_lists_all_anthropic_model_ids_without_legacy_validation(self, monkeypatch):
        captured = {}
        payload = {
            "data": [
                {"id": "system.ai.claude-opus-5"},
                {"id": "databricks-claude-sonnet-5"},
                {"id": "opaque-model-id"},
                {"id": "opaque-model-id"},
                {"id": ""},
            ]
        }

        def fake_get(url, token, **kwargs):
            captured["request"] = (url, token, kwargs)
            return payload, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        models, reason = db_mod.list_anthropic_models(WS, "token")

        assert reason is None
        assert models == [
            "system.ai.claude-opus-5",
            "databricks-claude-sonnet-5",
            "opaque-model-id",
        ]
        assert captured["request"] == (
            f"{WS}/ai-gateway/anthropic/v1/models?limit=1000",
            "token",
            {
                "max_retries": 2,
                "headers": {"Authorization": "Bearer token", "Accept": "application/json"},
            },
        )

    @pytest.mark.parametrize(
        ("scope_kwargs", "expected_headers"),
        [
            (
                {"parent_schema": "main.default"},
                {"Databricks-Model-Service-Parent-Schema": "main.default"},
            ),
            (
                {"provider": "main.default.anthropic"},
                {"Databricks-Model-Provider-Service": "main.default.anthropic"},
            ),
        ],
        ids=["parent-schema", "provider-service"],
    )
    def test_lists_anthropic_display_names_with_model_ids(
        self, monkeypatch, scope_kwargs, expected_headers
    ):
        payload = {
            "data": [
                {
                    "id": "system.ai.glm-5-3-flash",
                    "display_name": "GLM 5.3 Flash",
                    "description": "Fast GLM model",
                },
                {"id": "opaque-model-id"},
            ]
        }
        requests = []

        def fake_get(url, token, **kwargs):
            requests.append((url, token, kwargs))
            return payload, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        catalog = db_mod.list_anthropic_model_catalog(WS, "token", **scope_kwargs)

        assert catalog.model_ids == ["system.ai.glm-5-3-flash", "opaque-model-id"]
        assert catalog.model_id_to_display_name == {"system.ai.glm-5-3-flash": "GLM 5.3 Flash"}
        assert catalog.model_id_to_description == {"system.ai.glm-5-3-flash": "Fast GLM model"}
        assert catalog.error_msg is None
        assert requests == [
            (
                f"{WS}/ai-gateway/anthropic/v1/models?limit=1000",
                "token",
                {
                    "max_retries": 2,
                    "headers": {
                        "Authorization": "Bearer token",
                        "Accept": "application/json",
                        **expected_headers,
                    },
                },
            )
        ]

    def test_keeps_the_listed_token_limits(self, monkeypatch):
        payload = {
            "data": [
                {
                    "id": "system.ai.claude-opus-4-8",
                    "max_input_tokens": 1000000,
                    "max_tokens": 128000,
                },
                {
                    "id": "anthropic-aigw-481f0baa-system.ai.gpt-6-luna",
                    "max_input_tokens": 922000,
                    "max_tokens": 128000,
                },
                {
                    "id": "anthropic-aigw-73ea02b2-system.ai.glm-5-2",
                    "max_input_tokens": 0,
                    "max_tokens": 0,
                },
                {"id": "system.ai.claude-odd", "max_input_tokens": True, "max_tokens": 64000},
                {"id": "system.ai.claude-unlisted"},
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *_args, **_kwargs: (payload, None))

        catalog = db_mod.list_anthropic_model_catalog(WS, "token")

        assert catalog.model_id_to_limits == {
            "system.ai.claude-opus-4-8": (1000000, 128000),
            "anthropic-aigw-481f0baa-system.ai.gpt-6-luna": (922000, 128000),
        }

    def test_selects_opus_4_8_when_advertised(self, monkeypatch):
        payload = {
            "data": [
                {"id": "databricks-claude-opus-4-7"},
                {"id": "databricks-claude-opus-4-8"},
                {"id": "databricks-claude-sonnet-4-6"},
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

        models, reason = db_mod.discover_claude_models(WS, "token")

        assert reason is None
        assert models["opus"] == "databricks-claude-opus-4-8"

    def test_preserves_opus_5_when_opus_4_8_is_also_available(self, monkeypatch):
        payload = {
            "data": [
                {"id": "system.ai.claude-opus-5"},
                {"id": "system.ai.claude-opus-4-8"},
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *a, **k: (payload, None))

        models, reason = db_mod.discover_claude_models(WS, "token")

        assert reason is None
        assert models["opus"] == "system.ai.claude-opus-5"

    def test_buckets_system_ai_claude_models(self, monkeypatch):
        payload = {
            "data": [
                {"id": "system.ai.claude-opus-4-8"},
                {"id": "system.ai.claude-sonnet-4-6"},
                {"id": "system.ai.glm-5-3-flash"},
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *_args, **_kwargs: (payload, None))

        models, reason = db_mod.discover_claude_models(WS, "token")

        assert reason is None
        assert models == {
            "opus": "system.ai.claude-opus-4-8",
            "sonnet": "system.ai.claude-sonnet-4-6",
        }

    def test_buckets_fable_family(self, monkeypatch):
        payload = {
            "data": [
                {"id": "databricks-claude-fable-5"},
                {"id": "databricks-claude-opus-4-8"},
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

        models, reason = db_mod.discover_claude_models(WS, "token")

        assert reason is None
        assert models["fable"] == "databricks-claude-fable-5"


def _model_service(model_id: str) -> dict:
    """A model-services entry whose `name` strips to `model_id`."""
    return {"name": f"model-services/{model_id}"}


class TestModelTokenLimits:
    def test_glm_is_capped(self):
        assert db_mod.model_token_limits("system.ai.glm-5-2") == {
            "context": 200_000,
            "output": 25_000,
        }

    def test_glm_matches_any_version(self):
        assert db_mod.model_token_limits("system.ai.glm-4-6-flash") == {
            "context": 200_000,
            "output": 25_000,
        }

    def test_uncapped_model_returns_none(self):
        assert db_mod.model_token_limits("system.ai.kimi-k2-7-code") is None

    def test_qwen_35_limits_fit_what_the_gateway_accepts(self):
        assert db_mod.model_token_limits("system.ai.qwen35-122b-a10b") == {
            "context": 256_000,
            "output": 25_000,
        }
        assert db_mod.model_token_limits("system.ai.qwen3-next-80b-a3b-instruct") is None


def _patch_gateway_flight_waiting(monkeypatch) -> threading.Event:
    """Signal when a caller starts waiting on an in-flight gateway listing."""
    waiting = threading.Event()

    class _SignallingEvent(threading.Event):
        def wait(self, timeout=None):
            waiting.set()
            return super().wait(timeout)

    @dataclasses.dataclass
    class _Flight(db_mod._GatewayModelListingFlight):
        done: threading.Event = dataclasses.field(default_factory=_SignallingEvent)

    monkeypatch.setattr(db_mod, "_GatewayModelListingFlight", _Flight)
    return waiting


class TestDiscoverModelServices:
    def test_buckets_families_by_name(self, monkeypatch):
        payload = {
            "model_services": [
                _model_service("system.ai.claude-fable-5"),
                _model_service("system.ai.claude-opus-4-7"),
                _model_service("system.ai.claude-opus-4-8"),
                _model_service("system.ai.claude-sonnet-4-6"),
                _model_service("system.ai.gpt-5"),
                _model_service("system.ai.gemini-2-5-flash"),
                _model_service("system.ai.gemini-3-5-flash"),
                _model_service("system.ai.kimi-k2-7-code"),
                _model_service("system.ai.glm-5-2"),
                _model_service("system.ai.deepseek-v4-pro"),
                _model_service("system.ai.llama-4-maverick"),
            ]
        }
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, timeout=10: (payload, None)
        )

        claude, codex, gemini, oss, reason = db_mod.discover_model_services(WS, "token")

        assert reason is None
        # Fable bucketed; newest opus wins; sonnet bucketed; haiku absent.
        assert claude == {
            "fable": "system.ai.claude-fable-5",
            "opus": "system.ai.claude-opus-4-8",
            "sonnet": "system.ai.claude-sonnet-4-6",
        }
        assert codex == ["system.ai.gpt-5"]
        # Gemini ordered newest-first via the shared sort key.
        assert gemini[0] == "system.ai.gemini-3-5-flash"
        # DeepSeek, GLM, and Kimi are allowlisted OSS families; Llama is not.
        assert oss == [
            "system.ai.deepseek-v4-pro",
            "system.ai.glm-5-2",
            "system.ai.kimi-k2-7-code",
        ]

    def test_leaves_out_image_and_embedding_models(self, monkeypatch):
        # Gemini CLI fails on an image model with "Invalid stream: The model returned an empty
        # response or malformed tool call."
        payload = {
            "model_services": [
                _model_service(f"system.ai.{name}")
                for name in (
                    "bge-large-en",
                    "gemini-3-1-flash-image",
                    "gemini-3-1-flash-lite",
                    "gemini-3-8-flash",
                    "gemini-3-pro-image",
                    "gemini-embedding-001",
                    "gemini-nano-banana-2-1",
                    "gpt-5-4-nano",
                    "gpt-image-2",
                    "gte-large-en",
                )
            ]
        }
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, timeout=10: (payload, None)
        )

        claude, codex, gemini, oss, reason = db_mod.discover_model_services(WS, "token")

        assert reason is None
        assert gemini == ["system.ai.gemini-3-8-flash", "system.ai.gemini-3-1-flash-lite"]
        assert codex == ["system.ai.gpt-5-4-nano"]
        assert claude == {}
        assert oss == []

    def test_oss_allowlist_drops_unsupported_families(self, monkeypatch):
        # Only explicitly supported chat families are retained.
        payload = {
            "model_services": [
                _model_service("system.ai.glm-5-2"),
                _model_service("system.ai.kimi-k2-7-code"),
                _model_service("system.ai.qwen-3-coder"),
                _model_service("system.ai.deepseek-v4-pro"),
                _model_service("system.ai.gte-large-embed"),
                _model_service("system.ai.bge-reranker-v2"),
            ]
        }
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, timeout=10: (payload, None)
        )

        claude, codex, gemini, oss, reason = db_mod.discover_model_services(WS, "token")

        assert reason is None
        assert (claude, codex, gemini) == ({}, [], [])
        assert oss == [
            "system.ai.deepseek-v4-pro",
            "system.ai.glm-5-2",
            "system.ai.kimi-k2-7-code",
        ]

    def test_paginates_via_next_page_token(self, monkeypatch):
        pages = {
            None: {
                "model_services": [_model_service("system.ai.gpt-5")],
                "next_page_token": "tok2",
            },
            "tok2": {
                "model_services": [_model_service("system.ai.claude-opus-4-8")],
            },
        }

        def fake_get(url, token, timeout=10):
            token_param = None
            if "page_token=" in url:
                token_param = url.split("page_token=")[1].split("&")[0]
            return pages[token_param], None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        claude, codex, _, _, reason = db_mod.discover_model_services(WS, "token")

        assert reason is None
        assert codex == ["system.ai.gpt-5"]
        assert claude == {"opus": "system.ai.claude-opus-4-8"}

    def test_http_failure_returns_reason(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, timeout=10: (None, "HTTP 500 Server Error")
        )

        claude, codex, gemini, oss, reason = db_mod.discover_model_services(WS, "token")

        assert (claude, codex, gemini, oss) == ({}, [], [], [])
        assert reason == "HTTP 500 Server Error"

    def test_no_matching_families_reports_sample(self, monkeypatch):
        payload = {"model_services": [_model_service("system.ai.llama-4-maverick")]}
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, timeout=10: (payload, None)
        )

        claude, codex, gemini, oss, reason = db_mod.discover_model_services(WS, "token")

        assert (claude, codex, gemini, oss) == ({}, [], [], [])
        assert reason is not None and "llama-4-maverick" in reason

    def test_ignores_non_system_ai_schemas(self, monkeypatch):
        # The metastore listing returns services from every schema; only
        # system.ai.* foundation models should be picked up.
        payload = {
            "model_services": [
                _model_service("system.ai.gpt-5"),
                _model_service("main.schema3.gpt-5-5"),
                _model_service("temp.erni.kimi-k2-7-code"),
                _model_service("temp.erni.claude-opus-4-8"),
                _model_service("dnasi_agent_cuj.default.dnasi-gpt55-test"),
            ]
        }
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, timeout=10: (payload, None)
        )

        claude, codex, gemini, oss, reason = db_mod.discover_model_services(WS, "token")

        assert reason is None
        assert codex == ["system.ai.gpt-5"]
        assert claude == {}  # temp.erni.claude-* must not be bucketed
        assert gemini == []
        assert oss == []

    def test_requests_bounded_page_size(self, monkeypatch):
        # The endpoint 499s without a bounded page_size, so every request must
        # carry one.
        urls: list[str] = []

        def fake_get(url, token, timeout=10):
            urls.append(url)
            return {"model_services": [_model_service("system.ai.gpt-5")]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        ids, reason = db_mod.list_model_services(WS, "token")

        assert ids == ["system.ai.gpt-5"]
        assert reason is None
        assert all("page_size=" in u for u in urls)
        # Scope to the `system.ai` schema so the endpoint returns just the
        # foundation models rather than walking the whole metastore.
        assert all("parent=schemas%2Fsystem.ai" in u for u in urls)

    def test_preserves_http_origin_and_port_for_local_gateway_recorder(self, monkeypatch):
        urls = []

        def fake_page(url, token):
            urls.append(url)
            return {"model_services": [_model_service("system.ai.gpt-5")]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        db_mod.list_model_services("http://127.0.0.1:54321", "token", use_cache=False)

        assert urls[0].startswith("http://127.0.0.1:54321/api/")

    def test_retries_page_before_giving_up(self, monkeypatch):
        payload = {"model_services": [_model_service("system.ai.gpt-5")]}
        calls = {"n": 0}

        def flaky_get(url, token, timeout=10):
            calls["n"] += 1
            if calls["n"] < 3:
                return None, "HTTP 499 Unknown"
            return payload, None

        monkeypatch.setattr(db_mod, "_http_get_json", flaky_get)

        ids, reason = db_mod.list_model_services(WS, "token")

        assert reason is None
        assert ids == ["system.ai.gpt-5"]
        assert calls["n"] == 3  # two failures, third succeeds

    @pytest.mark.parametrize(
        "reason",
        [
            "HTTP 401 Unauthorized",
            "HTTP 429 Too Many Requests",
            "HTTP 499 Unknown",
            "HTTP 500 Internal Server Error",
            "HTTP 503 Service Unavailable",
            "network error: timed out",
        ],
    )
    def test_page_still_retries_non_refusal_failures(self, monkeypatch, reason):
        calls = {"n": 0}

        def failing_get(url, token, timeout=10):
            calls["n"] += 1
            return None, reason

        monkeypatch.setattr(db_mod, "_http_get_json", failing_get)

        result = db_mod._get_model_services_page(f"{WS}/api/2.1/unity-catalog/model-services", "t")

        assert result == (None, reason)
        assert calls["n"] == db_mod._MODEL_SERVICES_PAGE_RETRIES

    def test_page_requests_a_forbidden_listing_once(self, monkeypatch):
        # A 403 is a refusal of the token's grants or scopes, which a retry can't change.
        calls = {"n": 0}

        def refused_get(url, token, timeout=10):
            calls["n"] += 1
            return None, "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"

        monkeypatch.setattr(db_mod, "_http_get_json", refused_get)

        payload, reason = db_mod._get_model_services_page(
            f"{WS}/api/2.1/unity-catalog/model-services", "t"
        )

        assert payload is None
        assert reason == "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"
        assert calls["n"] == 1

    def test_page_returns_a_success_without_retrying(self, monkeypatch):
        payload = {"model_services": [_model_service("system.ai.gpt-5")]}
        calls = {"n": 0}

        def ok_get(url, token, timeout=10):
            calls["n"] += 1
            return payload, None

        monkeypatch.setattr(db_mod, "_http_get_json", ok_get)

        result = db_mod._get_model_services_page(f"{WS}/api/2.1/unity-catalog/model-services", "t")

        assert result == (payload, None)
        assert calls["n"] == 1

    def test_page_does_not_retry_a_rejected_filter(self, monkeypatch):
        calls = {"n": 0}
        rejected = (
            'HTTP 400 Bad Request: {"error_code":"INVALID_PARAMETER_VALUE",'
            '"message":"Unsupported filter. Use can_perform with an operation supported '
            'by this List RPC."}'
        )

        def rejecting_get(url, token, timeout=10):
            calls["n"] += 1
            return None, rejected

        monkeypatch.setattr(db_mod, "_http_get_json", rejecting_get)

        db_mod._get_model_services_page(f"{WS}/api/2.1/unity-catalog/model-services", "t")

        assert calls["n"] == 1

    def test_refused_probe_and_discovery_make_two_uc_requests(self, monkeypatch):
        # Configure runs the preflight probe and model discovery, and both list the same UC
        # endpoint. With every UC call refused, each caller sends one request instead of
        # discovery's four attempts.
        uc_urls: list[str] = []
        refusal = "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"

        def refused_get(url, token, **kwargs):
            if "/unity-catalog/model-services" in url:
                uc_urls.append(url)
            return None, refusal

        monkeypatch.setattr(db_mod, "_http_get_json", refused_get)

        with pytest.raises(RuntimeError, match="model service access could not be verified"):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")
        *_, discovery_reason = db_mod.discover_model_services(WS, "fake-token")

        assert discovery_reason == refusal
        assert len(uc_urls) == 2

    def test_entries_keep_the_advertised_api_types(self, monkeypatch):
        service = {
            **_model_service("system.ai.gte-large-en"),
            "supported_api_types": ["mlflow/v1/embeddings", 3],
        }

        monkeypatch.setattr(
            db_mod,
            "_get_model_services_page",
            lambda url, token: ({"model_services": [service]}, None),
        )

        entries, reason = db_mod.list_model_service_entries(WS, "token")

        assert reason is None
        assert entries == [
            db_mod.ModelServiceEntry("system.ai.gte-large-en", ("mlflow/v1/embeddings",))
        ]
        assert db_mod.cached_model_service_entries(WS, "token") == entries

    @pytest.mark.parametrize(
        ("capabilities", "expected"),
        [
            ({"function_calling": True}, True),
            ({"function_calling": False}, False),
            ({}, None),
            (None, None),
            ({"function_calling": "yes"}, None),
        ],
    )
    def test_entries_say_whether_the_model_can_call_tools(
        self, monkeypatch, capabilities, expected
    ):
        service = {**_model_service("system.ai.grok-4-7"), "capabilities": capabilities}
        listed = {"query_name": "system.ai.grok-4-7", "capabilities": capabilities}
        monkeypatch.setattr(
            db_mod,
            "_get_model_services_page",
            lambda url, token: ({"model_services": [service]}, None),
        )
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: ({"data": [listed]}, None)
        )

        for entries, _ in (
            db_mod.list_model_service_entries(WS, "token"),
            db_mod.list_gateway_model_entries(WS, "token"),
        ):
            assert [entry.tool_calling for entry in entries] == [expected]

    @pytest.mark.parametrize(
        ("capabilities", "expected"),
        [({"image_input": True}, True), ({"image_input": False}, False), ({}, None)],
    )
    def test_entries_say_whether_the_model_takes_images(self, monkeypatch, capabilities, expected):
        service = {**_model_service("system.ai.claude-haiku-5-5"), "capabilities": capabilities}
        listed = {"query_name": "system.ai.claude-haiku-5-5", "capabilities": capabilities}
        monkeypatch.setattr(
            db_mod,
            "_get_model_services_page",
            lambda url, token: ({"model_services": [service]}, None),
        )
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: ({"data": [listed]}, None)
        )

        for entries, _ in (
            db_mod.list_model_service_entries(WS, "token"),
            db_mod.list_gateway_model_entries(WS, "token"),
        ):
            assert [entry.image_input for entry in entries] == [expected]

    def test_failed_listing_is_not_cached(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: (None, "HTTP 503")
        )

        assert db_mod.list_model_service_entries(WS, "token") == ([], "HTTP 503")
        assert db_mod.cached_model_service_entries(WS, "token") is None

    def test_forbidden_listing_falls_back_to_gateway_model_listing(self, monkeypatch):
        uc_reason = "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"
        gateway_urls: list[str] = []

        def fake_get(url, token, **kwargs):
            gateway_urls.append(url)
            return {
                "object": "list",
                "data": [
                    {"query_name": "system.ai.gpt-5", "api_types": ["openai/v1/responses", 3]},
                    {"query_name": "system.ai.claude-opus-4-8", "api_types": []},
                    {"query_name": "system.ai.glm-5-2"},
                    {"query_name": "system.ai.gpt-5"},
                    {"query_name": "provider-model-id"},
                    {"display_name": "no query name"},
                    "not-a-model",
                ],
            }, None

        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: (None, uc_reason)
        )
        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        entries, reason = db_mod.list_model_service_entries(WS, "token")

        assert reason is None
        assert entries == [
            db_mod.ModelServiceEntry("system.ai.claude-opus-4-8"),
            db_mod.ModelServiceEntry("system.ai.glm-5-2"),
            db_mod.ModelServiceEntry("system.ai.gpt-5", ("openai/v1/responses",)),
        ]
        assert len(gateway_urls) == 1
        assert db_mod.cached_model_service_entries(WS, "token") == entries
        assert db_mod.cached_model_service_entries(WS, "other") is None
        claude, codex, _, oss, discovery_reason = db_mod.discover_model_services(WS, "token")
        assert discovery_reason is None
        assert claude["opus"] == "system.ai.claude-opus-4-8"
        assert codex == ["system.ai.gpt-5"]
        assert oss == ["system.ai.glm-5-2"]

    def test_discovery_records_the_gateway_fallback_as_recovered(
        self, monkeypatch, metrics_recorder
    ):
        uc_reason = "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"

        def fake_get(url, token, **kwargs):
            if "/ai-gateway/v1/models" in url:
                return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None
            return None, uc_reason

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        *_, reason = db_mod.discover_model_services(WS, "token")

        assert reason is None
        recoveries = [
            labels
            for _, labels in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
            if labels["operation"] == metrics.MODEL_SERVICE_DISCOVERY_OPERATION
        ]
        assert recoveries and all(labels["continued_with_fallback"] for labels in recoveries)

    def test_concurrent_gateway_listings_share_one_request(self, monkeypatch):
        entered = threading.Event()
        release = threading.Event()
        requests: list[str] = []

        def fake_get(url, token, **kwargs):
            requests.append(url)
            entered.set()
            release.wait(timeout=5)
            return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        waiting = _patch_gateway_flight_waiting(monkeypatch)
        results: list[tuple] = []
        first = threading.Thread(
            target=lambda: results.append(db_mod.list_gateway_model_entries(WS, "token"))
        )
        second = threading.Thread(
            target=lambda: results.append(db_mod.list_gateway_model_entries(WS, "token"))
        )
        first.start()
        assert entered.wait(timeout=5)
        second.start()
        # Release the leader only once the second caller is parked on the in-flight request, so
        # a caller that sent its own request instead would be counted.
        assert waiting.wait(timeout=5)
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)

        assert len(requests) == 1
        assert len(results) == 2
        assert all(entries and reason is None for entries, reason in results)

    def test_concurrent_gateway_listings_share_a_failed_request(self, monkeypatch):
        entered = threading.Event()
        release = threading.Event()
        requests: list[str] = []

        def fake_get(url, token, **kwargs):
            requests.append(url)
            entered.set()
            release.wait(timeout=5)
            return None, "HTTP 503 Service Unavailable"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        waiting = _patch_gateway_flight_waiting(monkeypatch)
        results: list[tuple] = []
        first = threading.Thread(
            target=lambda: results.append(db_mod.list_gateway_model_entries(WS, "token"))
        )
        second = threading.Thread(
            target=lambda: results.append(db_mod.list_gateway_model_entries(WS, "token"))
        )
        first.start()
        assert entered.wait(timeout=5)
        second.start()
        # Release the leader only once the second caller is parked on the in-flight request, so
        # a caller that sent its own request instead would be counted.
        assert waiting.wait(timeout=5)
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)

        assert len(requests) == 1
        assert results == [([], "HTTP 503 Service Unavailable")] * 2
        # The failure ends with its request, so a later caller tries again.
        assert db_mod.list_gateway_model_entries(WS, "token") == (
            [],
            "HTTP 503 Service Unavailable",
        )
        assert len(requests) == 2

    @pytest.mark.parametrize("gateway_lists_models", [True, False])
    def test_cold_listing_reports_the_uc_refusal_with_the_fallback_outcome(
        self, monkeypatch, metrics_recorder, gateway_lists_models
    ):
        # A direct listing (such as a `system.ai.*` wildcard expansion) runs outside discovery's
        # measurement, so the recovery has to come from the listing itself. Stubbing below
        # `_http_get_bytes` keeps the page helper's own failure reporting in the path.
        def fake_urlopen(request, timeout=None):
            if "/ai-gateway/v1/models" in request.full_url and gateway_lists_models:
                return _FakeResponse(
                    {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}
                )
            raise TestHttpGetJsonRetries._http_error(
                403, "Forbidden", "Invalid scope, required scopes: unity-catalog"
            )

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", lambda delay: None)

        entries, reason = db_mod.list_model_service_entries(WS, "token")

        assert bool(entries) is gateway_lists_models
        assert (reason is None) is gateway_lists_models
        uc_failures = [
            labels
            for _, labels in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
            if labels["operation"] == "model_services_list"
        ]
        assert [labels["error_code"] for labels in uc_failures] == ["http_403"]
        assert uc_failures[0]["continued_with_fallback"] is gateway_lists_models

    def test_a_listing_without_the_gateway_fallback_only_says_what_uc_said(
        self, monkeypatch, capsys
    ):
        gateway_urls: list[str] = []
        monkeypatch.setattr(
            db_mod,
            "_get_model_services_page",
            lambda url, token: (None, "HTTP 403: Invalid scope, required scopes: unity-catalog"),
        )

        def gateway(url, token, **kwargs):
            gateway_urls.append(url)
            return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", gateway)

        entries, reason = db_mod.list_model_service_entries(WS, "token", gateway_fallback=False)

        assert entries == [] and reason
        assert gateway_urls == []
        assert capsys.readouterr() == ("", "")

    def test_forbidden_listing_keeps_uc_reason_when_gateway_listing_fails(self, monkeypatch):
        uc_reason = "HTTP 403: Missing Unity Catalog grants"
        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: (None, uc_reason)
        )
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (None, "HTTP 403 Forbidden")
        )

        assert db_mod.list_model_service_entries(WS, "token") == ([], uc_reason)
        assert db_mod.cached_model_service_entries(WS, "token") is None

    def test_uncached_listing_requests_the_gateway_again(self, monkeypatch):
        uc_reason = "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"
        gateway_urls: list[str] = []

        def fake_get(url, token, **kwargs):
            gateway_urls.append(url)
            return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None

        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: (None, uc_reason)
        )
        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        db_mod.list_model_service_entries(WS, "token")
        db_mod.list_model_service_entries(WS, "token", use_cache=False)

        assert len(gateway_urls) == 2

    def test_rejected_token_listing_does_not_query_gateway(self, monkeypatch):
        uc_reason = "HTTP 403 Forbidden: Invalid access token."
        gateway_urls: list[str] = []
        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: (None, uc_reason)
        )
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: gateway_urls.append(url) or (None, "unexpected"),
        )

        assert db_mod.list_model_service_entries(WS, "token") == ([], uc_reason)
        assert gateway_urls == []

    @pytest.mark.parametrize(
        "uc_reason",
        [
            "HTTP 401 Unauthorized",
            "HTTP 429 Too Many Requests",
            "HTTP 500 Internal Server Error",
            "<urlopen error timed out>",
        ],
    )
    def test_non_refusal_listing_failure_does_not_query_gateway(self, monkeypatch, uc_reason):
        gateway_urls: list[str] = []
        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: (None, uc_reason)
        )
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: gateway_urls.append(url) or (None, "unexpected"),
        )

        assert db_mod.list_model_service_entries(WS, "token") == ([], uc_reason)
        assert gateway_urls == []

    def test_gateway_listing_does_not_serve_another_credential(self, monkeypatch):
        # A gateway-only token's listing must not answer for a later token with UC access.
        uc_pages: list[str] = []

        def fake_page(url, token):
            uc_pages.append(token)
            if token == "scoped":
                return None, "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"
            return {
                "model_services": [
                    {"name": "system.ai.claude-sonnet-4-6"},
                    {"name": "system.ai.gpt-5"},
                ]
            }, None

        def fake_get(url, token, **kwargs):
            assert "/ai-gateway/v1/models" in url and token == "scoped"
            return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)
        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        monkeypatch.setattr(db_mod, "print_warning", lambda message: None)

        scoped, _ = db_mod.list_model_service_entries(WS, "scoped")
        assert [entry.id for entry in scoped] == ["system.ai.gpt-5"]
        assert db_mod.cached_model_service_entries(WS, "scoped") == scoped
        assert db_mod.cached_model_service_entries(WS, "full") is None

        full, reason = db_mod.list_model_service_entries(WS, "full")

        assert reason is None
        assert [entry.id for entry in full] == ["system.ai.claude-sonnet-4-6", "system.ai.gpt-5"]
        assert "full" in uc_pages

    def test_discovery_fallback_warns_once_with_the_probe(self, monkeypatch):
        # Discovery can take the fallback while the probe doesn't, and the reverse; either way
        # the user hears about it once per credential.
        warnings: list[str] = []

        def fake_get(url, token, **kwargs):
            if "/ai-gateway/v1/models" in url:
                return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None
            return None, "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: fake_get(url, token)
        )
        monkeypatch.setattr(db_mod, "print_warning", warnings.append)

        entries, _ = db_mod.list_model_service_entries(WS, "token")
        assert entries
        assert len(warnings) == 1
        assert "listed through Unity Gateway" in warnings[0]

        db_mod.list_model_service_entries(WS, "token", use_cache=False)
        assert db_mod.probe_unity_gateway_capabilities(WS, "token").listed_by_gateway
        assert len(warnings) == 1

    def test_forbidden_custom_schema_listing_does_not_query_gateway(self, monkeypatch):
        uc_reason = "HTTP 403: Missing Unity Catalog grants"
        gateway_urls: list[str] = []
        monkeypatch.setattr(
            db_mod, "_get_model_services_page", lambda url, token: (None, uc_reason)
        )
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: gateway_urls.append(url) or (None, "unexpected"),
        )

        assert db_mod.list_model_service_entries(WS, "token", parent_schema="main.agents") == (
            [],
            uc_reason,
        )
        assert gateway_urls == []

    def test_a_requested_view_is_sent_and_reads_the_capabilities_it_brings(self, monkeypatch):
        urls: list[str] = []

        def fake_page(url, token):
            urls.append(url)
            service = {**_model_service("main.team.vision"), "capabilities": {"image_input": True}}
            return {"model_services": [service]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        listed = [
            db_mod.list_model_service_entries(WS, "token", parent_schema="main.team", view="FULL")
            for _ in range(2)
        ]

        assert (
            listed[0]
            == listed[1]
            == ([db_mod.ModelServiceEntry("main.team.vision", (), None, True)], None)
        )
        assert [parse_qs(url.split("?", 1)[1])["view"] for url in urls] == [["FULL"], ["FULL"]]

    def test_the_default_listing_sends_no_view(self, monkeypatch):
        urls: list[str] = []

        def fake_page(url, token):
            urls.append(url)
            return {"model_services": [_model_service("system.ai.gpt-5")]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        db_mod.list_model_service_entries(WS, "token", use_cache=False)

        assert "view" not in parse_qs(urls[0].split("?", 1)[1])

    def test_lists_only_services_the_caller_can_invoke(self, monkeypatch):
        urls: list[str] = []

        def fake_page(url, token):
            urls.append(url)
            return {"model_services": [_model_service("system.ai.gpt-5")]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        db_mod.list_model_service_entries(WS, "token")
        db_mod.list_model_service_entries(WS, "token", parent_schema="main.team")

        assert urls
        for url in urls:
            assert parse_qs(url.split("?", 1)[1])["filter"] == ['can_perform("InvokeModelService")']

    def test_default_skips_a_model_the_caller_cannot_invoke(self, monkeypatch):
        # The server drops services the caller lacks EXECUTE on only when asked to.
        readable = ["system.ai.claude-opus-5-5", "system.ai.claude-opus-4-8"]
        invocable = ["system.ai.claude-opus-4-8"]

        def fake_page(url, token):
            ids = invocable if "filter" in parse_qs(url.split("?", 1)[1]) else readable
            return {"model_services": [_model_service(m) for m in ids]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        claude, _, _, _, reason = db_mod.discover_model_services(WS, "token")

        assert reason is None
        assert claude == {"opus": "system.ai.claude-opus-4-8"}

    def test_every_page_carries_the_invoke_filter(self, monkeypatch):
        urls: list[str] = []

        def fake_page(url, token):
            urls.append(url)
            query = parse_qs(url.split("?", 1)[1])
            if "page_token" not in query:
                return {
                    "model_services": [_model_service("system.ai.gpt-5")],
                    "next_page_token": "page-2",
                }, None
            return {"model_services": [_model_service("system.ai.glm-5-2")]}, None

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        ids, reason = db_mod.list_model_services(WS, "token")

        assert reason is None
        assert ids == ["system.ai.glm-5-2", "system.ai.gpt-5"]
        assert len(urls) == 2
        assert all("filter" in parse_qs(u.split("?", 1)[1]) for u in urls)

    def test_falls_back_to_unfiltered_listing_when_filter_is_rejected(
        self, monkeypatch, metrics_recorder
    ):
        urls: list[str] = []

        def fake_get(url, token, timeout=10):
            urls.append(url)
            if "filter" in parse_qs(url.split("?", 1)[1]):
                return None, (
                    'HTTP 400 Bad Request: {"error_code":"INVALID_PARAMETER_VALUE",'
                    '"message":"Unsupported filter. Use can_perform with an operation supported '
                    'by this List RPC."}'
                )
            return {"model_services": [_model_service("system.ai.gpt-5")]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        ids, reason = db_mod.list_model_services(WS, "token")

        assert reason is None
        assert ids == ["system.ai.gpt-5"]
        # The rejection is deterministic, so it is not retried before falling back.
        assert ["filter" in parse_qs(u.split("?", 1)[1]) for u in urls] == [True, False]
        [(count, error_labels)] = [
            observation
            for observation in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
            if observation[1]["operation"] == metrics.MODEL_SERVICE_DISCOVERY_OPERATION
        ]
        assert count == 1
        assert error_labels["continued_with_fallback"] is True

    def test_does_not_drop_the_filter_on_a_transient_failure(self, monkeypatch):
        urls: list[str] = []

        def fake_page(url, token):
            urls.append(url)
            return None, "HTTP 503 Service Unavailable"

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        assert db_mod.list_model_services(WS, "token") == ([], "HTTP 503 Service Unavailable")
        assert all("filter" in parse_qs(u.split("?", 1)[1]) for u in urls)

    def test_other_invalid_parameters_keep_the_filter(self, monkeypatch):
        urls: list[str] = []
        bad_parent = (
            'HTTP 400 Bad Request: {"error_code":"INVALID_PARAMETER_VALUE",'
            '"message":"Invalid parent: schemas/bad"}'
        )

        def fake_page(url, token):
            urls.append(url)
            return None, bad_parent

        monkeypatch.setattr(db_mod, "_get_model_services_page", fake_page)

        entries, reason = db_mod.list_model_service_entries(WS, "token", parent_schema="bad")

        assert (entries, reason) == ([], bad_parent)
        assert len(urls) == 1
        assert "filter" in parse_qs(urls[0].split("?", 1)[1])


class TestModelServiceExists:
    def test_true_when_listed_in_its_schema(self, monkeypatch):
        urls: list[str] = []

        def fake_get(url, token, timeout=30):
            urls.append(url)
            return {"model_services": [_model_service("main.aarushi.claude-opus-4-5")]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        exists, reason = db_mod.model_service_exists(WS, "token", "main.aarushi.claude-opus-4-5")
        assert (exists, reason) == (True, None)
        # Scoped to the typed name's own schema, not system.ai.
        assert all("parent=schemas%2Fmain.aarushi" in u for u in urls)

    def test_false_when_schema_has_no_such_service(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (
                {"model_services": [_model_service("main.aarushi.some-other-model")]},
                None,
            ),
        )
        exists, reason = db_mod.model_service_exists(WS, "token", "main.aarushi.claude-opus-4-5")
        assert (exists, reason) == (False, None)

    def test_bad_name_is_inconclusive(self, monkeypatch):
        def fail(*a, **k):
            raise AssertionError("should not hit the API for a malformed name")

        monkeypatch.setattr(db_mod, "_http_get_json", fail)
        for bad in ("just-a-name", "main.aarushi", "main..model", "main.aarushi.model.extra"):
            exists, reason = db_mod.model_service_exists(WS, "token", bad)
            assert exists is None and reason

    def test_http_error_is_inconclusive_not_absent(self, monkeypatch):
        # A transient failure must read as "couldn't verify", never "doesn't exist" — the caller
        # would otherwise reject a valid model on a blip.
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (None, "HTTP 500 Server Error"),
        )
        exists, reason = db_mod.model_service_exists(WS, "token", "main.aarushi.claude-opus-4-5")
        assert exists is None
        assert "500" in reason

    def test_not_found_means_absent(self, monkeypatch):
        # A 404 is the catalog/schema not existing, so the model can't either — a definitive "no"
        # the caller re-prompts on, not an inconclusive "couldn't verify".
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (
                None,
                'HTTP 404 Not Found: {"error_code":"NOT_FOUND","message":"Resource not found"}',
            ),
        )
        exists, _ = db_mod.model_service_exists(WS, "token", "maikjn.default.aar")
        assert exists is False

    def test_paginates_until_found(self, monkeypatch):
        pages = {
            None: {
                "model_services": [_model_service("main.aarushi.other")],
                "next_page_token": "n",
            },
            "n": {"model_services": [_model_service("main.aarushi.claude-opus-4-5")]},
        }

        def fake_get(url, token, timeout=30):
            tok = url.split("page_token=")[1].split("&")[0] if "page_token=" in url else None
            return pages[tok], None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        exists, _ = db_mod.model_service_exists(WS, "token", "main.aarushi.claude-opus-4-5")
        assert exists is True


class TestListModelProviderServices:
    _PAYLOAD = {
        "model_provider_services": [
            {
                "name": "model-provider-services/main.schema1.anthropic-svc",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
                    "allow_all_targets": True,
                },
            },
            {
                "name": "model-provider-services/main.schema1.claude-max-svc",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
                    "anthropic": {"relayed": {}},
                    "allow_all_targets": True,
                },
            },
            {
                "name": "model-provider-services/main.schema1.openai-svc",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
                    "allow_all_targets": True,
                },
            },
            {
                "name": "model-provider-services/main.schema2.bedrock-svc",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_AMAZON_BEDROCK",
                    "allow_all_targets": False,
                    "targets": [
                        {
                            "model": "us.anthropic.claude-sonnet-4-6",
                            "native_api_types": ["anthropic/v1/messages"],
                        },
                        {"model": "global.anthropic.claude-opus-4-8"},
                    ],
                },
            },
            {
                "name": "model-provider-services/main.schema2.bedrock-titan-svc",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_AMAZON_BEDROCK",
                    "targets": [{"model": "amazon.titan-text-express-v1"}],
                },
            },
        ]
    }

    def test_strips_prefix_and_tags_provider_type(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (self._PAYLOAD, None)
        )
        services, reason = db_mod.list_model_provider_services(WS, "token")
        assert reason is None
        assert services[0] == {
            "name": "main.schema1.anthropic-svc",
            "provider_type": "anthropic",
            "targets": [],
            "target_api_types": {},
            "allow_all_targets": True,
            "relayed": False,
        }
        assert {s["provider_type"] for s in services} == {
            "anthropic",
            "openai",
            "amazon_bedrock",
        }

    def test_flags_relayed_anthropic(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (self._PAYLOAD, None)
        )
        services, _ = db_mod.list_model_provider_services(WS, "token")
        by_name = {s["name"]: s for s in services}
        assert by_name["main.schema1.claude-max-svc"]["relayed"] is True
        assert by_name["main.schema1.anthropic-svc"]["relayed"] is False

    def test_flags_relayed_openai(self):
        entry = db_mod._provider_service_entry(
            {
                "name": "model-provider-services/main.s.chatgpt",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
                    "openai": {"relayed": {}},
                },
            }
        )
        assert entry["relayed"] is True
        assert entry["provider_type"] == "openai"

    def test_flags_relayed_github_copilot(self):
        entry = db_mod._provider_service_entry(
            {
                "name": "model-provider-services/main.s.copilot-seats",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_GITHUB_COPILOT",
                    "github_copilot": {"relayed": {}},
                    "targets": [{"model": "claude-sonnet-5.5"}],
                },
            }
        )
        assert entry["relayed"] is True
        assert entry["provider_type"] == "github_copilot"
        assert entry["targets"] == ["claude-sonnet-5.5"]

    def test_extracts_targets(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (self._PAYLOAD, None)
        )
        services, _ = db_mod.list_model_provider_services(WS, "token")
        bedrock = next(s for s in services if s["name"] == "main.schema2.bedrock-svc")
        assert bedrock["targets"] == [
            "us.anthropic.claude-sonnet-4-6",
            "global.anthropic.claude-opus-4-8",
        ]

    def test_keeps_each_targets_declared_api_types(self, monkeypatch):
        payload = {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.schema1.foundry-svc",
                    "config": {
                        "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_MICROSOFT_FOUNDRY",
                        "targets": [
                            {"model": "gpt-5.4-nano", "native_api_types": ["openai/v1/responses"]},
                            {"model": "embed-v-4-0", "native_api_types": ["openai/v1/embeddings"]},
                            {"model": "plain"},
                        ],
                    },
                }
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

        services, _ = db_mod.list_model_provider_services(WS, "token")

        assert services[0]["target_api_types"] == {
            "gpt-5.4-nano": ("openai/v1/responses",),
            "embed-v-4-0": ("openai/v1/embeddings",),
        }

    def test_returns_reason_on_failure(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (None, "HTTP 500 Server Error")
        )
        services, reason = db_mod.list_model_provider_services(WS, "token")
        assert services == []
        assert reason == "HTTP 500 Server Error"

    def test_claude_includes_anthropic_and_usable_bedrock(self, monkeypatch):
        def get_json(url, token, **kwargs):
            if db_mod.ANTHROPIC_MODELS_PATH in url:
                # The gateway's Anthropic listing for the OpenAI service serves one model.
                return {"data": [{"id": "gpt-5"}]}, None
            return self._PAYLOAD, None

        monkeypatch.setattr(db_mod, "_http_get_json", get_json)
        names, reason = db_mod.list_tool_provider_services("claude", WS, "token")
        assert reason is None
        # Anthropic (stored-key + relayed), the all-targets OpenAI service the gateway translates
        # Messages for, and the Bedrock service with Claude targets; the Bedrock service exposing
        # only Titan is hidden (no Claude models to pin).
        assert names == [
            "main.schema1.anthropic-svc",
            "main.schema1.claude-max-svc",
            "main.schema1.openai-svc",
            "main.schema2.bedrock-svc",
        ]

    def test_codex_excludes_services_without_responses_targets(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (self._PAYLOAD, None)
        )
        names, _ = db_mod.list_tool_provider_services("codex", WS, "token")
        assert names == ["main.schema1.openai-svc"]


class TestClaudeDiscoveryOfTranslatedServices:
    """Claude discovery offers an OpenAI or Azure OpenAI service only when the gateway's Anthropic
    listing serves one of its models, so the picker matches what launch accepts."""

    @staticmethod
    def _services(provider_type: str) -> dict:
        return {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.a.ant",
                    "config": {"provider_type": "ANTHROPIC", "allow_all_targets": True},
                },
                {
                    "name": "model-provider-services/main.a.gpt",
                    "config": {
                        "provider_type": provider_type,
                        "targets": [
                            {"model": "gpt-5.4", "native_api_types": ["openai/v1/responses"]},
                            {
                                "model": "text-embedding-3-small",
                                "native_api_types": ["openai/v1/embeddings"],
                            },
                        ],
                    },
                },
                {
                    "name": "model-provider-services/main.a.any",
                    "config": {"provider_type": provider_type, "allow_all_targets": True},
                },
            ]
        }

    def _patch(self, monkeypatch, provider_type, served_by_service):
        """Serve ``served_by_service[name]`` per service: a list of ids, a failure reason, a raw
        payload, or a function of the request."""
        listings = []

        def get_json(url, token, **kwargs):
            if db_mod.ANTHROPIC_MODELS_PATH not in url:
                return self._services(provider_type), None
            name = kwargs["headers"][db_mod.MODEL_PROVIDER_SERVICE_HEADER]
            listings.append((name, kwargs.get("timeout", 10), kwargs.get("max_retries")))
            served = served_by_service[name]
            if callable(served):
                return served({"url": url, **kwargs})
            if isinstance(served, str):
                return None, served
            if isinstance(served, dict):
                return served, None
            return {"data": [{"id": model} for model in served]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", get_json)
        return listings

    @pytest.mark.parametrize("provider_type", ["OPENAI", "AZURE_OPENAI"])
    def test_services_the_gateway_serves_are_listed(self, monkeypatch, provider_type):
        listings = self._patch(
            monkeypatch, provider_type, {"main.a.gpt": ["gpt-5.4"], "main.a.any": ["gpt-5-nano"]}
        )

        names, reason = db_mod.list_tool_provider_services("claude", WS, "token")

        assert (names, reason) == (["main.a.ant", "main.a.any", "main.a.gpt"], None)
        # One listing per translated service, and none for the Anthropic one.
        assert sorted(name for name, *_ in listings) == ["main.a.any", "main.a.gpt"]

    @pytest.mark.parametrize("provider_type", ["OPENAI", "AZURE_OPENAI"])
    def test_services_the_gateway_serves_nothing_from_are_hidden(self, monkeypatch, provider_type):
        # An empty listing hides the allow-all service; one serving only an undeclared model hides
        # the service whose declared targets it doesn't serve.
        self._patch(monkeypatch, provider_type, {"main.a.gpt": ["gpt-5-nano"], "main.a.any": []})

        names, reason = db_mod.list_tool_provider_services("claude", WS, "token")

        assert (names, reason) == (["main.a.ant"], None)

    def test_a_failed_listing_keeps_the_service_with_a_warning(self, monkeypatch, capsys):
        # A transient failure says nothing about the service, so it mustn't hide it; launch warns
        # and continues the same way.
        self._patch(
            monkeypatch,
            "OPENAI",
            {"main.a.gpt": "HTTP 503 Service Unavailable", "main.a.any": []},
        )

        names, reason = db_mod.list_tool_provider_services("claude", WS, "token")

        assert (names, reason) == (["main.a.ant", "main.a.gpt"], None)
        warning = " ".join(capsys.readouterr().out.split())
        assert "'main.a.gpt'" in warning
        assert "HTTP 503" in warning
        assert "main.a.any" not in warning

    @pytest.mark.parametrize(
        "payload",
        [
            {"data": None},
            {"data": "gpt-5.4"},
            {"data": [{"id": "gpt-5-nano"}], "has_more": True},
            {"data": [{"id": "gpt-5-nano"}], "has_more": True, "last_id": ""},
        ],
        ids=["null-data", "non-list-data", "has-more-without-cursor", "has-more-empty-cursor"],
    )
    def test_a_malformed_or_incomplete_listing_keeps_the_service_and_is_asked_again(
        self, monkeypatch, capsys, payload
    ):
        served = {"main.a.gpt": payload, "main.a.any": []}
        self._patch(monkeypatch, "OPENAI", served)

        names, reason = db_mod.list_tool_provider_services("claude", WS, "token")

        assert (names, reason) == (["main.a.ant", "main.a.gpt"], None)
        assert "'main.a.gpt'" in " ".join(capsys.readouterr().out.split())
        served["main.a.gpt"] = []
        assert db_mod.list_tool_provider_services("claude", WS, "token")[0] == ["main.a.ant"]

    def test_a_listing_with_more_pages_is_read_to_the_end(self, monkeypatch):
        def pages(kwargs):
            # The declared target is only on the second page.
            if "after_id=gpt-5-nano" in kwargs["url"]:
                return {"data": [{"id": "gpt-5.4"}], "has_more": False}, None
            return {"data": [{"id": "gpt-5-nano"}], "has_more": True, "last_id": "gpt-5-nano"}, None

        self._patch(monkeypatch, "OPENAI", {"main.a.gpt": pages, "main.a.any": []})
        services, _ = db_mod.list_model_provider_services(WS, "token")
        gpt = next(s for s in services if s["name"] == "main.a.gpt")

        assert db_mod.claude_translated_targets(WS, "token", "main.a.gpt", gpt) == (
            ["gpt-5.4"],
            None,
        )

    def test_a_listing_that_outlasts_its_deadline_fails_without_waiting(self, monkeypatch):
        # A response that keeps trickling in never trips the socket timeout, so only a wall-clock
        # deadline bounds it.
        release = threading.Event()
        monkeypatch.setattr(db_mod, "MESSAGES_TRANSLATED_LISTING_TIMEOUT", 0.2)

        def trickle(kwargs):
            release.wait(10)
            return {"data": [{"id": "gpt-5.4"}]}, None

        self._patch(monkeypatch, "OPENAI", {"main.a.gpt": trickle, "main.a.any": []})
        services, _ = db_mod.list_model_provider_services(WS, "token")
        gpt = next(s for s in services if s["name"] == "main.a.gpt")
        started = time.monotonic()
        try:
            targets, reason = db_mod.claude_translated_targets(WS, "token", "main.a.gpt", gpt)
        finally:
            release.set()

        assert time.monotonic() - started < 5
        assert targets == []
        assert reason is not None and "took over" in reason

    def test_listings_are_timed(self, monkeypatch, metrics_recorder):
        self._patch(monkeypatch, "OPENAI", {"main.a.gpt": ["gpt-5.4"], "main.a.any": "timed out"})
        db_mod.list_tool_provider_services("claude", WS, "token")
        services, _ = db_mod.list_model_provider_services(WS, "token")
        gpt = next(s for s in services if s["name"] == "main.a.gpt")

        db_mod.claude_translated_targets(WS, "token", "main.a.gpt", gpt)

        samples = metric_observations(
            metrics_recorder, metrics.MESSAGES_TRANSLATED_LISTING_DURATION_MS
        )
        assert sorted(labels["cache_hit"] for _value, labels in samples) == [False, False, True]

    def test_launch_reuses_the_listing_discovery_fetched(self, monkeypatch):
        listings = self._patch(
            monkeypatch, "OPENAI", {"main.a.gpt": ["gpt-5.4"], "main.a.any": "timed out"}
        )
        db_mod.list_tool_provider_services("claude", WS, "token")
        services, _ = db_mod.list_model_provider_services(WS, "token")
        by_name = {s["name"]: s for s in services}

        served = db_mod.claude_translated_targets(WS, "token", "main.a.gpt", by_name["main.a.gpt"])
        # A failed listing isn't kept, so launch asks again.
        retried = db_mod.claude_translated_targets(WS, "token", "main.a.any", by_name["main.a.any"])

        assert served == (["gpt-5.4"], None)
        assert retried == ([], "timed out")
        assert [name for name, *_ in listings].count("main.a.gpt") == 1
        assert [name for name, *_ in listings].count("main.a.any") == 2

    def test_a_listing_that_serves_nothing_is_asked_again(self, monkeypatch):
        # A malformed listing reads as empty, so it mustn't stick for the rest of the process.
        served = {"main.a.gpt": [], "main.a.any": []}
        self._patch(monkeypatch, "OPENAI", served)
        assert db_mod.list_tool_provider_services("claude", WS, "token")[0] == ["main.a.ant"]

        served["main.a.gpt"] = ["gpt-5.4"]

        assert db_mod.list_tool_provider_services("claude", WS, "token")[0] == [
            "main.a.ant",
            "main.a.gpt",
        ]

    def test_service_qualified_listing_ids_match_bare_targets(self, monkeypatch):
        self._patch(
            monkeypatch,
            "OPENAI",
            {"main.a.gpt": ["main.a.gpt.gpt-5.4"], "main.a.any": ["main.a.any.gpt-5-nano"]},
        )
        services, _ = db_mod.list_model_provider_services(WS, "token")
        by_name = {s["name"]: s for s in services}

        assert db_mod.claude_translated_targets(
            WS, "token", "main.a.gpt", by_name["main.a.gpt"]
        ) == (["gpt-5.4"], None)
        assert db_mod.claude_translated_targets(
            WS, "token", "main.a.any", by_name["main.a.any"]
        ) == (["gpt-5-nano"], None)

    @staticmethod
    def _alias(model_id):
        return f"anthropic-aigw-{hashlib.sha256(model_id.encode()).hexdigest()[:8]}-{model_id}"

    def test_aliased_listing_ids_match_their_targets(self, monkeypatch):
        # With the gateway's model-alias option on, every listed id that names neither Claude nor
        # Anthropic is aliased, which must not make the service look unserved.
        self._patch(
            monkeypatch,
            "OPENAI",
            {
                "main.a.gpt": [
                    self._alias("gpt-5.4"),
                    "gpt-5-nano",
                    self._alias("main.a.gpt.gpt-x"),
                ],
                "main.a.any": [],
            },
        )
        services, _ = db_mod.list_model_provider_services(WS, "token")
        gpt = next(s for s in services if s["name"] == "main.a.gpt")

        served, reason = db_mod.messages_translated_served_models(WS, "token", "main.a.gpt")

        assert (served, reason) == (["gpt-5.4", "gpt-5-nano", "gpt-x"], None)
        assert db_mod.claude_translated_targets(WS, "token", "main.a.gpt", gpt) == (
            ["gpt-5.4"],
            None,
        )

    @pytest.mark.parametrize(
        "listed",
        [
            "anthropic-aigw-00000000-gpt-5.4",
            f"anthropic-aigw-{hashlib.sha256(b'gpt-5-nano').hexdigest()[:8]}-gpt-5.4",
            "anthropic-aigw-1.2-gpt-5.4",
            "anthropic-aigw-1.2",
            "anthropic-aigw-",
        ],
        ids=["wrong-hash", "hash-of-another-id", "desktop-style", "desktop-only", "empty"],
    )
    def test_a_lookalike_alias_is_not_decoded(self, monkeypatch, listed):
        self._patch(monkeypatch, "OPENAI", {"main.a.gpt": [listed], "main.a.any": []})
        services, _ = db_mod.list_model_provider_services(WS, "token")
        gpt = next(s for s in services if s["name"] == "main.a.gpt")

        assert db_mod.messages_translated_served_models(WS, "token", "main.a.gpt") == (
            [listed],
            None,
        )
        assert db_mod.claude_translated_targets(WS, "token", "main.a.gpt", gpt) == ([], None)

    def test_other_agents_do_not_ask_the_gateway(self, monkeypatch):
        listings = self._patch(monkeypatch, "OPENAI", {})

        names, _ = db_mod.list_tool_provider_services("codex", WS, "token")

        assert names == ["main.a.any", "main.a.gpt"]
        assert listings == []


class TestMapClaudeFamilyModels:
    def test_maps_families(self):
        models = db_mod.map_claude_family_models(
            [
                "us.anthropic.claude-sonnet-4-6",
                "global.anthropic.claude-opus-4-8",
                "anthropic.claude-haiku-4-5",
                "amazon.titan-text-express-v1",
            ]
        )
        assert models == {
            "sonnet": "us.anthropic.claude-sonnet-4-6",
            "opus": "global.anthropic.claude-opus-4-8",
            "haiku": "anthropic.claude-haiku-4-5",
        }

    def test_prefers_highest_version(self):
        models = db_mod.map_claude_family_models(
            ["us.anthropic.claude-sonnet-4-5", "us.anthropic.claude-sonnet-4-6"]
        )
        assert models["sonnet"] == "us.anthropic.claude-sonnet-4-6"

    def test_region_tie_break_prefers_global(self):
        models = db_mod.map_claude_family_models(
            [
                "us.anthropic.claude-opus-4-8",
                "global.anthropic.claude-opus-4-8",
                "eu.anthropic.claude-opus-4-8",
            ]
        )
        assert models["opus"] == "global.anthropic.claude-opus-4-8"

    def test_maps_canonical_anthropic_ids(self):
        # An Anthropic service publishes canonical ids (no region prefix); the same mapper groups
        # them by family and picks the highest version, so per-family pinning works there too.
        models = db_mod.map_claude_family_models(
            ["claude-sonnet-5", "claude-haiku-4-5", "claude-opus-4-8"]
        )
        assert models == {
            "sonnet": "claude-sonnet-5",
            "haiku": "claude-haiku-4-5",
            "opus": "claude-opus-4-8",
        }

    def test_empty_when_no_claude(self):
        assert db_mod.map_claude_family_models(["amazon.titan-text-express-v1"]) == {}


class TestMaybeAddGpt1mSuffix:
    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("system.ai.gpt-5-6-sol", "system.ai.gpt-5-6-sol[1m]"),
            ("databricks-gpt-6-astra", "databricks-gpt-6-astra[1m]"),
            (
                "anthropic-aigw-12e8d1ee-system.ai.gpt-5-6-sol",
                "anthropic-aigw-12e8d1ee-system.ai.gpt-5-6-sol[1m]",
            ),
            ("system.ai.gpt-5-6-sol[1m]", "system.ai.gpt-5-6-sol[1m]"),
            ("system.ai.gpt-5-6-sol[200k]", "system.ai.gpt-5-6-sol[200k]"),
            ("system.ai.gpt-5-5", "system.ai.gpt-5-5[1m]"),
            ("system.ai.gpt-5-4-nano", "system.ai.gpt-5-4-nano[1m]"),
            ("gpt-4.1", "gpt-4.1[1m]"),
            ("system.ai.gpt-oss-120b", "system.ai.gpt-oss-120b"),
            ("system.ai.claude-opus-4-8", "system.ai.claude-opus-4-8"),
        ],
    )
    def test_adds_hint_to_versioned_gpt_ids_only(self, model, expected):
        assert db_mod.maybe_add_gpt_1m_suffix(model) == expected


class TestResolveProviderLaunchModel:
    def test_defaults_to_sonnet_when_offered(self):
        # No --model: pin sonnet (Claude Code's own default tier) when the service allows it.
        models = {
            "opus": "claude-opus-4-8",
            "sonnet": "claude-sonnet-5",
            "haiku": "claude-haiku-4-5",
        }
        assert db_mod.resolve_provider_launch_model(None, models) == "claude-sonnet-5"

    def test_falls_back_to_opus_when_no_sonnet(self):
        # Sonnet not offered: pin the next preferred allowed tier (opus) rather than the default.
        models = {"opus": "claude-opus-4-8", "haiku": "claude-haiku-4-5"}
        assert db_mod.resolve_provider_launch_model(None, models) == "claude-opus-4-8"

    def test_falls_back_to_haiku_when_only_haiku(self):
        assert db_mod.resolve_provider_launch_model(None, {"haiku": "claude-haiku-4-5"}) == (
            "claude-haiku-4-5"
        )

    def test_family_alias_resolves_to_declared_target(self):
        models = {"sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"}
        assert db_mod.resolve_provider_launch_model("haiku", models) == "claude-haiku-4-5"

    def test_family_alias_not_offered_raises_with_available_list(self):
        models = {"sonnet": "claude-sonnet-5", "haiku": "claude-haiku-4-5"}
        with pytest.raises(RuntimeError, match="does not offer a 'opus' model.*haiku, sonnet"):
            db_mod.resolve_provider_launch_model("opus", models)

    def test_raw_target_id_is_trusted(self):
        # A non-family value is a raw target the user knows the service allows; pass it through.
        models = {"sonnet": "claude-sonnet-5"}
        assert db_mod.resolve_provider_launch_model("claude-3-7-sonnet", models) == (
            "claude-3-7-sonnet"
        )

    def test_custom_default_does_not_invent_a_family(self):
        with pytest.raises(
            RuntimeError, match="does not offer a 'sonnet' model.*available families: none"
        ):
            db_mod.resolve_provider_launch_model("sonnet", {"default": "team-coding"})

    def test_no_models_and_no_override_is_none(self):
        assert db_mod.resolve_provider_launch_model(None, {}) is None


class TestProviderServicePagination:
    """The listing is paginated; ignoring next_page_token hid services on later pages entirely."""

    @staticmethod
    def _page(names, next_token=None):
        payload = {
            "model_provider_services": [
                {
                    "name": f"model-provider-services/{n}",
                    "config": {"provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI"},
                }
                for n in names
            ]
        }
        if next_token:
            payload["next_page_token"] = next_token
        return payload

    def test_follows_next_page_token(self, monkeypatch):
        pages = [
            self._page(["main.s.one"], next_token="tok2"),
            self._page(["main.s.two"]),
        ]
        seen: list[str] = []

        def fake_get(url, token, **kwargs):
            seen.append(url)
            return pages[len(seen) - 1], None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        services, reason = db_mod.list_model_provider_services("https://ws", "tok")

        assert reason is None
        assert [s["name"] for s in services] == ["main.s.one", "main.s.two"]
        assert "page_token=tok2" in seen[1]

    def test_stops_on_a_repeated_token(self, monkeypatch):
        # A server that echoes the same token would otherwise spin forever.
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kw: (self._page(["main.s.one"], next_token="same"), None),
        )
        services, reason = db_mod.list_model_provider_services("https://ws", "tok")
        assert reason is None
        assert len(services) >= 1

    def test_keeps_earlier_pages_when_a_later_one_fails(self, monkeypatch):
        calls = {"n": 0}

        def fake_get(url, token, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return self._page(["main.s.one"], next_token="tok2"), None
            return None, "HTTP 500 Server Error"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        services, reason = db_mod.list_model_provider_services("https://ws", "tok")

        # A mid-pagination blip should degrade to partial results, not to an error.
        assert reason is None
        assert [s["name"] for s in services] == ["main.s.one"]

    def test_reports_the_failure_when_nothing_was_collected(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kw: (None, "HTTP 403 Forbidden")
        )
        services, reason = db_mod.list_model_provider_services("https://ws", "tok")
        assert services == []
        assert reason == "HTTP 403 Forbidden"

    def test_listing_recovers_from_a_transient_tls_failure(self, monkeypatch):
        requests = []
        sleeps = []

        def open_request(request, *, timeout):
            requests.append(request)
            if len(requests) == 1:
                raise db_mod.urllib_error.URLError(ssl.SSLEOFError("handshake interrupted"))
            return _FakeResponse(self._page(["main.s.one"]))

        monkeypatch.setattr(db_mod, "_http_open", open_request)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)
        services, reason = db_mod.list_model_provider_services("https://ws", "tok")
        assert reason is None
        assert [service["name"] for service in services] == ["main.s.one"]
        assert len(requests) == 2
        assert all(request.get_method() == "GET" for request in requests)
        assert all(request.get_header("Authorization") == "Bearer tok" for request in requests)
        assert len(sleeps) == 1

    def test_parent_scopes_the_listing(self, monkeypatch):
        seen: dict = {}

        def fake_get(url, token, **kwargs):
            seen["url"] = url
            return self._page(["main.tien_le.openai"]), None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        db_mod.list_model_provider_services("https://ws", "tok", parent="main.tien_le")

        assert "parent=schemas%2Fmain.tien_le" in seen["url"]

    def test_page_size_is_always_sent(self, monkeypatch):
        seen: dict = {}

        def fake_get(url, token, **kwargs):
            seen["url"] = url
            return self._page(["main.s.one"]), None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        db_mod.list_model_provider_services("https://ws", "tok")

        assert "page_size=" in seen["url"]

    def test_preserves_loopback_workspace_origin(self, monkeypatch):
        seen: dict = {}

        def fake_get(url, token, **kwargs):
            seen["url"] = url
            return self._page(["main.s.one"]), None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        db_mod.list_model_provider_services("http://127.0.0.1:54321", "tok", use_cache=False)

        assert seen["url"].startswith(
            "http://127.0.0.1:54321/api/2.1/unity-catalog/model-provider-services?"
        )


class TestListGatewayProviderApiTypes:
    def test_asks_the_gateway_listing_for_the_provider_service(self, monkeypatch):
        seen: dict = {}

        def fake_get(url, token, **kwargs):
            seen.update(url=url, headers=kwargs.get("headers"))
            return {"object": "list", "data": []}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        types, reason = db_mod.list_gateway_provider_api_types("https://ws", "tok", "main.s.openai")

        assert (types, reason) == ({}, None)
        assert seen["url"] == "https://ws/ai-gateway/v1/models"
        assert seen["headers"] == {MODEL_PROVIDER_SERVICE_HEADER: "main.s.openai"}

    @pytest.mark.parametrize("query_name", ["gpt-5.6-luna", "main.s.openai.gpt-5.6-luna"])
    def test_keys_each_model_by_its_bare_id(self, monkeypatch, query_name):
        data = [
            {
                "query_name": query_name,
                "api_types": ["openai/v1/chat/completions", "openai/v1/responses"],
            },
            {"id": "not-a-gateway-entry"},
            "junk",
        ]
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: ({"data": data}, None)
        )

        types, reason = db_mod.list_gateway_provider_api_types("https://ws", "tok", "main.s.openai")

        assert reason is None
        assert types == {"gpt-5.6-luna": ("openai/v1/chat/completions", "openai/v1/responses")}

    def test_a_failed_listing_returns_its_reason(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (None, "HTTP 503 Service")
        )

        assert db_mod.list_gateway_provider_api_types("https://ws", "tok", "main.s.openai") == (
            {},
            "HTTP 503 Service",
        )

    def test_antigravity_resolve_carries_the_gateway_types_and_other_tools_do_not_ask(
        self, monkeypatch
    ):
        service = {
            "name": "main.s.bedrock",
            "provider_type": "amazon_bedrock",
            "targets": [],
            "allow_all_targets": True,
        }
        calls: list = []

        def fake_get(url, token, **kwargs):
            calls.append(kwargs["headers"])
            data = [
                {
                    "query_name": "main.s.bedrock.us.anthropic.claude-sonnet-4-6",
                    "api_types": ["openai/v1/chat/completions"],
                }
            ]
            return {"data": data}, None

        monkeypatch.setattr(
            db_mod, "list_model_provider_services", lambda ws, tok, **kw: ([service], None)
        )
        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        found, reason = db_mod.resolve_provider_service(
            "antigravity", "main.s.bedrock", "https://ws", "tok"
        )
        assert reason is None
        assert found[db_mod.GATEWAY_TARGET_API_TYPES] == {
            "us.anthropic.claude-sonnet-4-6": ("openai/v1/chat/completions",)
        }
        assert calls == [{MODEL_PROVIDER_SERVICE_HEADER: "main.s.bedrock"}]

        found, reason = db_mod.resolve_provider_service(
            "claude", "main.s.bedrock", "https://ws", "tok"
        )
        assert reason is None
        assert db_mod.GATEWAY_TARGET_API_TYPES not in found
        assert len(calls) == 1

    def test_a_failed_gateway_listing_leaves_the_service_usable_as_declared(self, monkeypatch):
        service = {
            "name": "main.s.bedrock",
            "provider_type": "amazon_bedrock",
            "targets": [],
            "allow_all_targets": True,
        }
        monkeypatch.setattr(
            db_mod, "list_model_provider_services", lambda ws, tok, **kw: ([service], None)
        )
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (None, "HTTP 503 Service")
        )

        found, reason = db_mod.resolve_provider_service(
            "antigravity", "main.s.bedrock", "https://ws", "tok"
        )

        assert reason is None
        assert found["allow_all_targets"] is True
        assert found[db_mod.GATEWAY_TARGET_API_TYPES] == {}

    def test_a_failed_listing_is_reported_once_as_recovered(self, monkeypatch, metrics_recorder):
        def fake_urlopen(request, timeout=None):
            raise TestHttpGetJsonRetries._http_error(503, "Service Unavailable")

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", lambda delay: None)

        types, reason = db_mod.list_gateway_provider_api_types(WS, "tok", "main.s.openai")

        assert types == {}
        assert reason is not None
        failures = [
            labels
            for _, labels in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
            if labels["operation"] == metrics.MODELS_LIST_OPERATION
        ]
        assert len(failures) == 1
        assert failures[0]["continued_with_fallback"] is True

    def test_a_slow_gateway_gets_one_short_try_per_service(self, monkeypatch):
        timeouts: list = []

        def fake_urlopen(request, timeout=None):
            timeouts.append(timeout)
            raise TestHttpGetJsonRetries._http_error(503, "Service Unavailable")

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", lambda delay: None)

        first = db_mod.list_gateway_provider_api_types(WS, "tok", "main.s.openai")
        again = db_mod.list_gateway_provider_api_types(WS, "tok", "main.s.openai")

        assert first == again
        assert first[1] is not None
        assert len(timeouts) == 1
        assert timeouts[0] <= 5

    def test_the_antigravity_picker_stops_asking_once_the_gateway_listing_fails(self, monkeypatch):
        hidden = [
            {
                "name": f"main.s.openai_{i}",
                "provider_type": "openai",
                "targets": ["gpt-5.6-luna"],
                "target_api_types": {"gpt-5.6-luna": ("openai/v1/responses",)},
            }
            for i in range(3)
        ]
        monkeypatch.setattr(
            db_mod, "list_model_provider_services", lambda ws, tok, **kw: (hidden, None)
        )
        calls: list = []
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: calls.append(kwargs["headers"]) or (None, "HTTP 503"),
        )
        warnings: list[str] = []
        monkeypatch.setattr(db_mod, "print_warning", warnings.append)

        choices, reason = db_mod.tool_provider_service_choices("antigravity", WS, "tok")

        assert (choices, reason) == ([], None)
        assert len(calls) == 1
        assert len(warnings) == 1
        assert "--provider" in warnings[0]
        assert "2 more not checked" in warnings[0]

    @pytest.mark.parametrize(
        ("listed", "offered"),
        [
            (["openai/v1/responses", "openai/v1/chat/completions"], True),
            (["openai/v1/responses"], False),
        ],
    )
    def test_the_antigravity_picker_offers_a_service_as_resolve_accepts_it(
        self, monkeypatch, listed, offered
    ):
        service = {
            "name": "main.s.openai",
            "provider_type": "openai",
            "targets": ["gpt-5.6-luna"],
            "target_api_types": {"gpt-5.6-luna": ("openai/v1/responses",)},
        }
        monkeypatch.setattr(
            db_mod, "list_model_provider_services", lambda ws, tok, **kw: ([service], None)
        )
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: (
                {"data": [{"query_name": "gpt-5.6-luna", "api_types": listed}]},
                None,
            ),
        )

        choices, reason = db_mod.tool_provider_service_choices("antigravity", WS, "tok")
        _, resolve_reason = db_mod.resolve_provider_service(
            "antigravity", "main.s.openai", WS, "tok"
        )

        assert reason is None
        assert bool(choices) is offered
        assert (resolve_reason is None) is offered

    def test_the_antigravity_picker_asks_the_gateway_only_about_services_it_would_hide(
        self, monkeypatch
    ):
        chat = {
            "name": "main.s.azure",
            "provider_type": "azure_openai",
            "targets": ["gpt-5.4"],
            "target_api_types": {"gpt-5.4": ("openai/v1/chat/completions",)},
        }
        monkeypatch.setattr(
            db_mod, "list_model_provider_services", lambda ws, tok, **kw: ([chat], None)
        )
        calls: list = []
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: calls.append(url) or ({"data": []}, None),
        )

        choices, _ = db_mod.tool_provider_service_choices("antigravity", WS, "tok")

        assert [name for name, _ in choices] == ["main.s.azure"]
        assert calls == []

    def test_antigravity_keeps_a_target_the_gateway_lists_on_chat_completions(self):
        service = {
            "provider_type": "openai",
            "targets": ["gpt-5.6-luna", "gpt-5.5"],
            "target_api_types": {
                "gpt-5.6-luna": ("openai/v1/responses",),
                "gpt-5.5": ("openai/v1/responses",),
            },
            db_mod.GATEWAY_TARGET_API_TYPES: {"gpt-5.6-luna": ("openai/v1/chat/completions",)},
        }

        assert db_mod.provider_targets_for_tool("antigravity", service) == ["gpt-5.6-luna"]


class TestGetModelProviderService:
    def test_addresses_the_service_directly(self, monkeypatch):
        seen: dict = {}

        def fake_get(url, token, **kwargs):
            seen["url"] = url
            return {
                "name": "model-provider-services/main.tien_le.openai_all",
                "config": {
                    "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
                    "allow_all_targets": True,
                },
            }, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        service, reason = db_mod.get_model_provider_service(
            "main.tien_le.openai_all", "https://ws", "tok"
        )

        assert reason is None
        assert service is not None
        assert service["name"] == "main.tien_le.openai_all"
        assert service["allow_all_targets"] is True
        assert seen["url"].endswith("/model-provider-services/main.tien_le.openai_all")

    def test_preserves_loopback_workspace_origin(self, monkeypatch):
        seen: dict = {}

        def fake_get(url, token, **kwargs):
            seen["url"] = url
            return {
                "name": "model-provider-services/main.tien_le.openai_all",
                "config": {"provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI"},
            }, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        db_mod.get_model_provider_service(
            "main.tien_le.openai_all", "http://127.0.0.1:54321", "tok"
        )

        assert seen["url"] == (
            "http://127.0.0.1:54321/api/2.1/unity-catalog/"
            "model-provider-services/main.tien_le.openai_all"
        )

    def test_missing_service_returns_the_reason(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kw: (None, "HTTP 404 Not Found")
        )
        service, reason = db_mod.get_model_provider_service("main.a.b", "https://ws", "tok")
        assert service is None
        assert "404" in (reason or "")


class TestResolveProviderService:
    _PAYLOAD = TestListModelProviderServices._PAYLOAD

    def _patch(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (self._PAYLOAD, None)
        )

    def test_anthropic_ok(self, monkeypatch):
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service(
            "claude", "main.schema1.anthropic-svc", WS, "token"
        )
        assert error is None
        assert service["provider_type"] == "anthropic"

    def test_bedrock_with_claude_ok(self, monkeypatch):
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service(
            "claude", "main.schema2.bedrock-svc", WS, "token"
        )
        assert error is None
        assert service["provider_type"] == "amazon_bedrock"

    def test_wrong_type_rejected(self, monkeypatch):
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service(
            "gemini", "main.schema1.openai-svc", WS, "token"
        )
        assert service is None
        assert "can't route to" in error

    def test_openai_with_claude_ok(self, monkeypatch):
        # The gateway translates Messages for an OpenAI service's catalog-approved models.
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service(
            "claude", "main.schema1.openai-svc", WS, "token"
        )
        assert error is None
        assert service["provider_type"] == "openai"

    def test_copilots_supported_list_leaves_out_github_copilot(self):
        error = db_mod._provider_service_unusable_reason(
            "copilot", {"provider_type": "custom"}, "main.a.custom"
        )
        assert error is not None and "(supported: anthropic," in error
        assert "github_copilot" not in error

    def test_copilot_accepts_gemini_enterprise(self):
        assert db_mod.tool_supports_provider_type("copilot", "gemini_enterprise")

    def test_copilot_accepts_openai(self, monkeypatch):
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service(
            "copilot", "main.schema1.openai-svc", WS, "token"
        )
        assert error is None
        assert service["provider_type"] == "openai"

    def test_copilot_accepts_bedrock_without_claude(self, monkeypatch):
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service(
            "copilot", "main.schema2.bedrock-titan-svc", WS, "token"
        )
        assert error is None
        assert service["provider_type"] == "amazon_bedrock"

    def test_copilot_rejects_a_subscription_relay(self, monkeypatch):
        payload = {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.schema1.relay-svc",
                    "config": {
                        "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_ANTHROPIC",
                        "anthropic": {"relayed": {}},
                    },
                }
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))
        service, error = db_mod.resolve_provider_service(
            "copilot", "main.schema1.relay-svc", WS, "token"
        )
        assert service is None
        assert "only Claude Code can use" in error

    def test_bedrock_without_claude_rejected(self, monkeypatch):
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service(
            "claude", "main.schema2.bedrock-titan-svc", WS, "token"
        )
        assert service is None
        assert "no compatible models for claude" in error

    def test_bedrock_allow_all_targets_ok(self, monkeypatch):
        # allow_all_targets routes any model, so no explicit Claude target is needed — the model id
        # comes from the managed config's authored default instead.
        payload = {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.schema2.bedrock-all-svc",
                    "config": {
                        "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_AMAZON_BEDROCK",
                        "allow_all_targets": True,
                    },
                }
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))
        service, error = db_mod.resolve_provider_service(
            "claude", "main.schema2.bedrock-all-svc", WS, "token"
        )
        assert error is None
        assert service["allow_all_targets"] is True
        assert service["targets"] == []

    def test_bedrock_mantle_with_claude_ok(self, monkeypatch):
        payload = {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.schema2.mantle-svc",
                    "config": {
                        "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_BEDROCK_MANTLE",
                        "targets": [
                            {
                                "model": "anthropic.claude-haiku-4-5",
                                "native_api_types": ["anthropic/v1/messages"],
                            }
                        ],
                    },
                }
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))
        service, error = db_mod.resolve_provider_service(
            "claude", "main.schema2.mantle-svc", WS, "token"
        )
        assert error is None
        assert service["provider_type"] == "bedrock_mantle"

    @pytest.mark.parametrize(
        "provider_type",
        [
            "EXTERNAL_MODEL_PROVIDER_TYPE_AMAZON_BEDROCK",
            "EXTERNAL_MODEL_PROVIDER_TYPE_BEDROCK_MANTLE",
        ],
    )
    def test_bedrock_without_claude_ok_for_codex(self, monkeypatch, provider_type):
        payload = {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.schema2.gpt-oss-svc",
                    "config": {
                        "provider_type": provider_type,
                        "targets": [
                            {
                                "model": "openai.gpt-oss-120b",
                                "native_api_types": ["openai/v1/responses"],
                            }
                        ],
                    },
                }
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))
        service, error = db_mod.resolve_provider_service(
            "codex", "main.schema2.gpt-oss-svc", WS, "token"
        )
        assert error is None
        assert service["targets"] == ["openai.gpt-oss-120b"]
        _, claude_error = db_mod.resolve_provider_service(
            "claude", "main.schema2.gpt-oss-svc", WS, "token"
        )
        assert "no compatible models for claude" in claude_error

    @pytest.mark.parametrize(
        "provider_type",
        [
            "openai",
            "azure_openai",
            "microsoft_foundry",
            "amazon_bedrock",
            "bedrock_mantle",
            "custom",
        ],
    )
    @pytest.mark.parametrize(
        ("api_types", "usable"),
        [
            (None, False),
            ([], False),
            (["anthropic/v1/messages"], False),
            (["openai/v1/chat/completions"], False),
            (["openai/v1/embeddings"], False),
            (["openai/v1/responses"], True),
            (["openai/v1/chat/completions", "openai/v1/responses"], True),
        ],
    )
    def test_codex_requires_responses_targets(self, monkeypatch, provider_type, api_types, usable):
        target = {"model": "team-coding"}
        if api_types is not None:
            target["native_api_types"] = api_types
        payload = {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.test.models",
                    "config": {"provider_type": provider_type, "targets": [target]},
                }
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *a, **kw: (payload, None))

        names, reason = db_mod.list_tool_provider_services("codex", WS, "token")
        service, error = db_mod.resolve_provider_service("codex", "main.test.models", WS, "token")

        assert reason is None
        assert names == (["main.test.models"] if usable else [])
        if usable:
            assert error is None
            assert service["targets"] == ["team-coding"]
        else:
            assert service is None
            assert error == (
                "Model provider service 'main.test.models' exposes no compatible models for codex — "
                "add compatible targets, enable allow_all_targets, or pick a different service."
            )

    def test_not_found_lists_usable(self, monkeypatch):
        self._patch(monkeypatch)
        service, error = db_mod.resolve_provider_service("claude", "main.x.missing", WS, "token")
        assert service is None
        assert "was not found" in error
        assert "main.schema1.anthropic-svc" in error

    def test_feature_unavailable(self, monkeypatch):
        reason = "HTTP 400 Bad Request: ModelProviderService feature is not available"
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (None, reason))
        service, error = db_mod.resolve_provider_service("claude", "main.x.y", WS, "token")
        assert service is None
        assert "not available" in error

    def test_gemini_enterprise_ok_for_gemini(self, monkeypatch):
        payload = {
            "model_provider_services": [
                {
                    "name": "model-provider-services/main.schema1.gemini-svc",
                    "config": {
                        "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_GEMINI_ENTERPRISE",
                        "targets": [{"model": "gemini-3.5-flash"}],
                    },
                }
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))
        service, error = db_mod.resolve_provider_service(
            "gemini", "main.schema1.gemini-svc", WS, "token"
        )
        assert error is None
        assert service["provider_type"] == "gemini_enterprise"
        assert service["targets"] == ["gemini-3.5-flash"]


class TestListProviderServiceModels:
    @pytest.mark.parametrize(
        ("provider_type", "response", "expected"),
        [
            (
                "amazon_bedrock",
                ({"data": [{"id": "us.anthropic.claude-sonnet-4-6"}]}, None),
                (["us.anthropic.claude-sonnet-4-6"], None),
            ),
            ("anthropic", ({"data": []}, None), ([], None)),
            ("anthropic", (None, "HTTP 403 Forbidden"), ([], "HTTP 403 Forbidden")),
            ("openai", ({"models": [{"slug": "gpt-5.5"}]}, None), (["gpt-5.5"], None)),
            ("openai", ({"models": []}, None), ([], None)),
            ("microsoft_foundry", ({"models": []}, None), ([], None)),
        ],
    )
    def test_reports_failures_but_not_empty_listings(
        self, monkeypatch, provider_type, response, expected
    ):
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kw: response)

        assert (
            db_mod.list_provider_service_models(WS, "token", "main.a.b", provider_type) == expected
        )

    @pytest.mark.parametrize("provider_type", ["amazon_bedrock", "bedrock_mantle"])
    def test_every_api_lists_a_bedrock_services_claude_and_other_models(
        self, monkeypatch, provider_type
    ):
        monkeypatch.setattr(
            db_mod,
            "list_anthropic_provider_models",
            lambda *a: (["anthropic.claude-opus-5-5"], None),
        )
        monkeypatch.setattr(
            db_mod, "list_codex_provider_models", lambda *a, **k: (["deepseek.v3.2"], None)
        )

        assert db_mod.list_provider_service_models(
            WS, "token", "main.a.b", provider_type, every_api=True
        ) == (["anthropic.claude-opus-5-5", "deepseek.v3.2"], None)
        assert db_mod.list_provider_service_models(WS, "token", "main.a.b", provider_type) == (
            ["anthropic.claude-opus-5-5"],
            None,
        )

    def test_every_api_reports_each_listing_that_fails(self, monkeypatch):
        codex = {"result": ([], "HTTP 503 Service Unavailable")}
        monkeypatch.setattr(
            db_mod, "list_anthropic_provider_models", lambda *a: ([], "HTTP 403 Forbidden")
        )
        monkeypatch.setattr(db_mod, "list_codex_provider_models", lambda *a, **k: codex["result"])

        ids, reason = db_mod.list_provider_service_models(
            WS, "token", "main.a.b", "amazon_bedrock", every_api=True
        )
        assert ids == []
        assert "HTTP 403" in reason
        assert "HTTP 503" in reason

        # One listing failing keeps the other's models and still says which ones are missing.
        codex["result"] = (["deepseek.v3.2"], None)
        ids, reason = db_mod.list_provider_service_models(
            WS, "token", "main.a.b", "amazon_bedrock", every_api=True
        )
        assert ids == ["deepseek.v3.2"]
        assert "HTTP 403" in reason
        assert "HTTP 503" not in reason

    def test_every_api_listings_see_the_callers_context(self, monkeypatch):
        import contextvars

        marker = contextvars.ContextVar("marker", default=None)
        seen = []

        def listing(*a, **k):
            seen.append(marker.get())
            return [], None

        monkeypatch.setattr(db_mod, "list_anthropic_provider_models", listing)
        monkeypatch.setattr(db_mod, "list_codex_provider_models", listing)
        marker.set("launch")

        db_mod.list_provider_service_models(
            WS, "token", "main.a.b", "amazon_bedrock", every_api=True
        )

        assert seen == ["launch", "launch"]

    def test_every_api_treats_a_missing_codex_route_as_no_other_models(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "list_anthropic_provider_models",
            lambda *a: (["anthropic.claude-opus-5-5"], None),
        )

        def no_route(*a, **k):
            raise db_mod.CodexMpsModelCatalogUnavailable(
                "Could not discover Codex models for main.a.b: "
                "codex/v1/models is not enabled for this workspace"
            )

        monkeypatch.setattr(db_mod, "_fetch_codex_model_catalog", no_route)

        assert db_mod.list_provider_service_models(
            WS, "token", "main.a.b", "amazon_bedrock", every_api=True
        ) == (["anthropic.claude-opus-5-5"], None)
        # Without every_api, the missing route is still the listing's failure.
        ids, reason = db_mod.list_provider_service_models(WS, "token", "main.a.b", "openai")
        assert ids == []
        assert "not enabled" in reason

    def test_every_api_reports_a_missing_codex_route_when_nothing_was_listed(self, monkeypatch):
        monkeypatch.setattr(db_mod, "list_anthropic_provider_models", lambda *a: ([], None))

        def no_route(*a, **k):
            raise db_mod.CodexMpsModelCatalogUnavailable(
                "Could not discover Codex models for main.a.b: "
                "codex/v1/models is not enabled for this workspace"
            )

        monkeypatch.setattr(db_mod, "_fetch_codex_model_catalog", no_route)

        ids, reason = db_mod.list_provider_service_models(
            WS, "token", "main.a.b", "amazon_bedrock", every_api=True
        )

        # A service with only non-Claude models must not look empty without a reason.
        assert ids == []
        assert "not enabled for this workspace" in reason

    def test_every_api_listings_leave_the_callers_measurement_alone(
        self, monkeypatch, metrics_recorder
    ):
        from ucode import metrics

        def failing_listing(*a, **k):
            metrics.annotate(http_status_code=403)
            return [], "HTTP 403 Forbidden"

        monkeypatch.setattr(db_mod, "list_anthropic_provider_models", failing_listing)
        monkeypatch.setattr(db_mod, "list_codex_provider_models", failing_listing)

        with metrics.measure("route_validation_duration_ms", workspace=WS):
            db_mod.list_provider_service_models(
                WS, "token", "main.a.b", "amazon_bedrock", every_api=True
            )

        # The listings run in parallel, so their labels would race on the caller's measurement.
        [row] = [
            r for r in metrics_recorder.pending if r[1] == metrics.ROUTE_VALIDATION_DURATION_MS
        ]
        assert "http_status_code" not in row[3]

    def test_reports_a_codex_listing_failure(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kw: (None, "HTTP 503 Service Unavailable"),
        )

        ids, reason = db_mod.list_provider_service_models(WS, "token", "main.a.b", "openai")

        assert ids == []
        assert "HTTP 503" in reason


@pytest.mark.parametrize(
    ("model", "name"),
    [
        ("system.ai.claude-sonnet-4-6", "claude-sonnet-4-6"),
        ("System.AI.Claude-Opus-4-7[1m]", "claude-opus-4-7"),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5-20250929-v1:0"),
        ("anthropic.claude-opus-4-8", "claude-opus-4-8"),
        ("databricks-claude-sonnet-4-6", "claude-sonnet-4-6"),
        ("main.ucode.claude_haiku", "claude_haiku"),
        ("gpt-5.5", "gpt-5.5"),
        ("main.default.gpt-5.5", "gpt-5.5"),
        ("main.default.lilly-personal-anthropic.claude-haiku-5-5", "claude-haiku-5-5"),
        ("main.default.lill-oai.gpt-6.1-sol", "gpt-6.1-sol"),
        ("main.default.lill-oai.gpt-6.1-terra", "gpt-6.1-terra"),
        ("system.ai.claude-opus-4-7[foo.bar]", "claude-opus-4-7"),
        # An Azure deployment names its region with a slash.
        ("eu/gpt-5.6-luna", "gpt-5.6-luna"),
        ("us/gpt-4o-mini-2024-07-18", "gpt-4o-mini-2024-07-18"),
        ("mistralai/Mistral-7B", "mistral-7b"),
        # Only the leading segment is a region; anything deeper is left alone.
        ("publishers/google/models/gemini-4", "google/models/gemini-4"),
    ],
)
def test_bare_model_name(model, name):
    assert db_mod.bare_model_name(model) == name


@pytest.mark.parametrize(
    ("tool", "provider_type"),
    [
        ("copilot", "anthropic"),
        ("copilot", "microsoft_foundry"),
    ],
)
def test_provider_targets_preserve_other_tool_combinations(tool, provider_type):
    targets = ["claude-sonnet-5-5", "gpt-5.4"]
    service = {
        "provider_type": provider_type,
        "targets": targets,
        "target_api_types": {
            "claude-sonnet-5-5": ("anthropic/v1/messages",),
            "gpt-5.4": ("openai/v1/responses",),
        },
    }

    assert db_mod.provider_targets_for_tool(tool, service) == targets


def test_antigravity_is_offered_only_the_chat_targets_of_a_non_vertex_service():
    service = {
        "name": "main.a.b",
        "provider_type": "amazon_bedrock",
        "targets": ["us.anthropic.claude-sonnet-4-6", "openai.gpt-oss-120b-1:0", "undeclared"],
        "target_api_types": {
            "us.anthropic.claude-sonnet-4-6": ("anthropic/v1/messages",),
            "openai.gpt-oss-120b-1:0": ("openai/v1/responses", "openai/v1/chat/completions"),
        },
    }

    assert db_mod.provider_targets_for_tool("antigravity", service) == [
        "openai.gpt-oss-120b-1:0",
        "undeclared",
    ]


def test_antigravity_is_not_offered_a_service_without_chat_targets():
    service = {
        "name": "main.a.anthropic",
        "provider_type": "anthropic",
        "targets": ["claude-sonnet-5-5"],
        "target_api_types": {"claude-sonnet-5-5": ("anthropic/v1/messages",)},
    }

    assert not db_mod.service_usable_for_tool("antigravity", service)
    assert db_mod.service_usable_for_tool("antigravity", {**service, "allow_all_targets": True})


def test_antigravity_keeps_every_target_of_a_vertex_service():
    service = {
        "name": "main.a.g",
        "provider_type": "gemini_enterprise",
        "targets": ["gemini-3.5-flash"],
        "target_api_types": {"gemini-3.5-flash": ("gemini/v1/generateContent",)},
    }

    assert db_mod.provider_targets_for_tool("antigravity", service) == ["gemini-3.5-flash"]


@pytest.mark.parametrize("tool", ["copilot", "vscode"])
@pytest.mark.parametrize("provider_type", ["amazon_bedrock", "bedrock_mantle"])
def test_a_bedrock_service_without_claude_targets_is_usable_in_copilot(tool, provider_type):
    service = {
        "name": "main.a.b",
        "provider_type": provider_type,
        "targets": ["openai.gpt-5.6-sol", "deepseek.v3.2"],
    }

    assert db_mod.provider_targets_for_tool(tool, service) == [
        "openai.gpt-5.6-sol",
        "deepseek.v3.2",
    ]
    assert db_mod.service_usable_for_tool(tool, service)


@pytest.mark.parametrize(
    "provider_type",
    ["anthropic", "amazon_bedrock", "bedrock_mantle", "microsoft_foundry", "custom"],
)
def test_claude_provider_targets_use_messages_metadata_not_names(provider_type):
    service = {
        "provider_type": provider_type,
        "targets": ["team-coding", "claude-sonnet-99", "claude-haiku-5-5", "gpt-5.4"],
        "target_api_types": {
            "team-coding": ("anthropic/v1/messages",),
            "claude-sonnet-99": ("openai/v1/responses",),
            "gpt-5.4": ("openai/v1/responses",),
        },
    }

    assert db_mod.provider_targets_for_tool("claude", service) == ["team-coding"]
    assert db_mod.service_usable_for_tool("claude", service)


@pytest.mark.parametrize("provider_type", ["openai", "azure_openai"])
def test_claude_offers_targets_the_gateway_can_translate_messages_to(provider_type):
    service = {
        "name": "main.a.gpt",
        "provider_type": provider_type,
        "targets": ["gpt-5.4", "gpt-5-nano", "text-embedding-3-small", "undeclared"],
        "target_api_types": {
            "gpt-5.4": ("openai/v1/responses",),
            "gpt-5-nano": ("openai/v1/chat/completions",),
            "text-embedding-3-small": ("openai/v1/embeddings",),
        },
    }

    assert db_mod.provider_targets_for_tool("claude", service) == ["gpt-5.4", "gpt-5-nano"]
    assert db_mod.service_usable_for_tool("claude", service)


@pytest.mark.parametrize(
    "provider_type",
    ["openai", "azure_openai", "microsoft_foundry", "amazon_bedrock", "bedrock_mantle", "custom"],
)
def test_codex_provider_targets_use_responses_metadata_not_names(provider_type):
    service = {
        "provider_type": provider_type,
        "targets": ["team-coding", "backup-coding", "gpt-5.4", "gpt-5-nano", "claude-sonnet-5-5"],
        "target_api_types": {
            "team-coding": ("openai/v1/responses",),
            "backup-coding": ("openai/v1/chat/completions", "openai/v1/responses"),
            "gpt-5.4": ("openai/v1/chat/completions",),
            "claude-sonnet-5-5": ("anthropic/v1/messages",),
        },
    }

    assert db_mod.provider_targets_for_tool("codex", service) == ["team-coding", "backup-coding"]
    assert db_mod.service_usable_for_tool("codex", service)


class TestServiceUsableForTool:
    @pytest.mark.parametrize(
        ("tool", "provider_type"),
        [
            ("claude", "anthropic"),
            ("claude", "microsoft_foundry"),
            ("claude", "custom"),
            ("codex", "openai"),
            ("codex", "custom"),
            ("copilot", "microsoft_foundry"),
            ("gemini", "gemini_enterprise"),
        ],
    )
    def test_empty_restricted_services_are_unusable(self, tool, provider_type):
        service = {"provider_type": provider_type, "targets": []}

        assert not db_mod.service_usable_for_tool(tool, service)
        service["allow_all_targets"] = True
        assert db_mod.service_usable_for_tool(tool, service)

    @pytest.mark.parametrize(
        ("tool", "provider_type"),
        [
            ("claude", "anthropic"),
            ("claude", "microsoft_foundry"),
            ("claude", "custom"),
            ("claude", "amazon_bedrock"),
            ("claude", "bedrock_mantle"),
        ],
    )
    def test_missing_compatible_targets_error(self, tool, provider_type):
        service = {
            "provider_type": provider_type,
            "targets": ["gpt-5.4"],
            "target_api_types": {"gpt-5.4": ("openai/v1/responses",)},
        }

        reason = db_mod._provider_service_unusable_reason(tool, service, "main.test.models")

        assert reason == (
            f"Model provider service 'main.test.models' exposes no compatible models for {tool} — "
            "add compatible targets, enable allow_all_targets, or pick a different service."
        )
        service["allow_all_targets"] = True
        assert db_mod._provider_service_unusable_reason(tool, service, "main.test.models") is None

    @pytest.mark.parametrize(
        ("targets", "target_api_types", "allow_all", "claude_usable", "codex_usable"),
        [
            (["claude-opus-5-5"], {}, False, False, False),
            (["team-coding"], {"team-coding": ("anthropic/v1/messages",)}, False, True, False),
            (["gpt-5-nano"], {"gpt-5-nano": ("openai/v1/responses",)}, False, False, True),
            (
                ["claude-sonnet-5-5"],
                {"claude-sonnet-5-5": ("openai/v1/responses",)},
                False,
                False,
                True,
            ),
            ([], {}, False, False, False),
            ([], {}, True, True, True),
        ],
    )
    def test_foundry_requires_targets_for_the_tools_api(
        self, targets, target_api_types, allow_all, claude_usable, codex_usable
    ):
        service = {
            "provider_type": "microsoft_foundry",
            "targets": targets,
            "target_api_types": target_api_types,
            "allow_all_targets": allow_all,
        }
        assert db_mod.service_usable_for_tool("claude", service) is claude_usable
        assert db_mod.service_usable_for_tool("codex", service) is codex_usable
        assert db_mod.service_usable_for_tool("copilot", service) is bool(targets or allow_all)

    def test_custom_responses_service_is_codex_only(self):
        service = {
            "provider_type": "custom",
            "targets": ["team-coding"],
            "target_api_types": {"team-coding": ("openai/v1/responses",)},
        }
        assert db_mod.service_usable_for_tool("codex", service)
        assert not db_mod.service_usable_for_tool("claude", service)
        assert not db_mod.service_usable_for_tool("copilot", service)

    def test_claude_still_rejects_gemini_enterprise(self):
        service = {"provider_type": "gemini_enterprise", "allow_all_targets": True}
        assert not db_mod.service_usable_for_tool("claude", service)

    def test_bedrock_allow_all_targets_usable_without_targets(self):
        service = {"provider_type": "amazon_bedrock", "targets": [], "allow_all_targets": True}
        assert db_mod.service_usable_for_tool("claude", service)

    def test_bedrock_without_claude_targets_unusable(self):
        service = {
            "provider_type": "amazon_bedrock",
            "targets": ["amazon.titan-text-express-v1"],
            "allow_all_targets": False,
        }
        assert not db_mod.service_usable_for_tool("claude", service)

    @pytest.mark.parametrize("provider_type", ["amazon_bedrock", "bedrock_mantle"])
    def test_bedrock_claude_targets_required_only_for_claude(self, provider_type):
        service = {
            "provider_type": provider_type,
            "targets": ["openai.gpt-oss-120b"],
            "target_api_types": {"openai.gpt-oss-120b": ("openai/v1/responses",)},
            "allow_all_targets": False,
        }
        assert not db_mod.service_usable_for_tool("claude", service)
        assert db_mod.service_usable_for_tool("codex", service)
        assert db_mod.service_usable_for_tool("copilot", service)

    @pytest.mark.parametrize("tool", ["copilot", "opencode", "kilo", "pi"])
    @pytest.mark.parametrize(
        "provider_type",
        [
            "anthropic",
            "amazon_bedrock",
            "bedrock_mantle",
            "openai",
            "azure_openai",
            "microsoft_foundry",
        ],
    )
    def test_multi_api_agents_route_anthropic_and_openai_services(self, tool, provider_type):
        service = {"provider_type": provider_type, "targets": [], "allow_all_targets": True}
        assert db_mod.service_usable_for_tool(tool, service)

    @pytest.mark.parametrize("tool", ["copilot", "opencode", "kilo", "pi"])
    def test_multi_api_agents_skip_custom_providers(self, tool):
        service = {"provider_type": "custom", "targets": [], "allow_all_targets": True}
        assert not db_mod.service_usable_for_tool(tool, service)

    @pytest.mark.parametrize("tool", ["opencode", "kilo", "pi"])
    def test_generate_content_agents_take_a_vertex_service(self, tool):
        service = {
            "provider_type": "gemini_enterprise",
            "targets": [],
            "allow_all_targets": True,
        }
        assert db_mod.service_usable_for_tool(tool, service)

    def test_copilot_takes_a_vertex_service(self):
        service = {
            "provider_type": "gemini_enterprise",
            "targets": [],
            "allow_all_targets": True,
        }
        assert db_mod.service_usable_for_tool("copilot", service)

    def test_openai_relay_is_codex_only(self):
        service = {
            "provider_type": "openai",
            "targets": [],
            "relayed": True,
            "allow_all_targets": True,
        }
        assert db_mod.service_usable_for_tool("codex", service)
        assert not db_mod.service_usable_for_tool("copilot", service)
        assert "ChatGPT" in db_mod._provider_service_unusable_reason("copilot", service, "svc")
        anthropic = {"provider_type": "anthropic", "targets": [], "relayed": True}
        assert not db_mod.service_usable_for_tool("codex", anthropic)

    @pytest.mark.parametrize("provider_type", ["openai", "azure_openai"])
    def test_claude_refuses_a_relayed_translated_service(self, provider_type):
        # The gateway translates Messages only for API-key services, so a relay mustn't pass as a
        # Claude subscription.
        service = {
            "provider_type": provider_type,
            "targets": [],
            "relayed": True,
            "allow_all_targets": True,
        }
        assert not db_mod.service_usable_for_tool("claude", service)
        assert "relays" in db_mod._provider_service_unusable_reason("claude", service, "svc")

    def test_copilot_skips_a_subscription_relay(self):
        service = {
            "provider_type": "anthropic",
            "targets": [],
            "relayed": True,
            "allow_all_targets": True,
        }
        assert not db_mod.service_usable_for_tool("copilot", service)
        assert db_mod.service_usable_for_tool("claude", service)

    _COPILOT_RELAY = {
        "name": "main.s.copilot-seats",
        "provider_type": "github_copilot",
        "targets": ["claude-sonnet-5.5"],
        "relayed": True,
    }

    @pytest.mark.parametrize("tool", ["copilot", "vscode"])
    def test_github_copilot_relay_is_for_copilot_and_vscode(self, tool):
        assert db_mod.service_usable_for_tool(tool, self._COPILOT_RELAY)
        assert not db_mod.service_usable_for_tool("claude", self._COPILOT_RELAY)

    def test_choices_label_a_github_copilot_relay(self, monkeypatch):
        api_key = {"name": "main.s.anthropic", "provider_type": "anthropic", "targets": ["c"]}
        monkeypatch.setattr(
            db_mod,
            "list_model_provider_services",
            lambda *a, **k: ([api_key, self._COPILOT_RELAY], None),
        )

        choices, reason = db_mod.tool_provider_service_choices("copilot", WS, "tok")

        assert reason is None
        assert choices == [
            ("main.s.anthropic", "main.s.anthropic"),
            ("main.s.copilot-seats", "main.s.copilot-seats (GitHub Copilot subscription)"),
        ]

    @pytest.mark.parametrize("tool", ["claude", "codex", "gemini"])
    def test_other_agents_refuse_a_github_copilot_relay(self, tool):
        reason = db_mod._provider_service_unusable_reason(tool, self._COPILOT_RELAY, "svc")
        assert reason is not None
        assert "'github_copilot' provider" in reason

    def test_github_copilot_without_a_relay_is_refused(self):
        service = {**self._COPILOT_RELAY, "relayed": False}
        reason = db_mod._provider_service_unusable_reason("copilot", service, "svc")
        assert reason is not None
        assert "doesn't relay a subscription" in reason

    def test_provider_flag_resolves_a_github_copilot_relay(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "list_model_provider_services", lambda *a, **k: ([self._COPILOT_RELAY], None)
        )

        service, error = db_mod.resolve_provider_service("copilot", "main.s.copilot-seats", WS, "t")

        assert error is None
        assert service is not None and db_mod.is_copilot_seat_relay(service)

    def test_picker_lists_a_github_copilot_relay(self, monkeypatch):
        api_key = {"name": "main.s.anthropic", "provider_type": "anthropic", "targets": ["c"]}
        monkeypatch.setattr(
            db_mod,
            "list_model_provider_services",
            lambda *a, **k: ([api_key, self._COPILOT_RELAY], None),
        )

        assert db_mod.list_tool_provider_services("copilot", WS, "tok") == (
            ["main.s.anthropic", "main.s.copilot-seats"],
            None,
        )


class TestModelProviderFeatureUnavailable:
    def test_detects_feature_not_available(self):
        reason = (
            'HTTP 400 Bad Request: {"error_code":"BAD_REQUEST",'
            '"message":"ModelProviderService feature is not available"}'
        )
        assert db_mod.is_model_provider_feature_unavailable(reason) is True

    def test_false_for_other_errors(self):
        assert db_mod.is_model_provider_feature_unavailable("HTTP 500 Server Error") is False
        assert db_mod.is_model_provider_feature_unavailable(None) is False


class TestListMcpServices:
    def test_accepts_entries_without_connection_status(self, monkeypatch):
        payload = {
            "mcp_services": [
                {
                    "name": "mcp-services/system.ai.github",
                    "config": {"usage_tracking": {"enabled": True}, "tracing": {"enabled": True}},
                },
                {
                    "name": "mcp-services/system.ai.atlassian",
                    "config": {},
                },
                {
                    "name": "mcp-services/system.ai.slack",
                },
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

        names, reason = db_mod.list_mcp_services(WS, "token")

        assert reason is None
        assert names == ["system.ai.atlassian", "system.ai.github", "system.ai.slack"]

    def test_keeps_services_whatever_their_connection_state(self, monkeypatch):
        # A strict listing drives removal of managed servers, so connection health must not
        # hide a service from it; `ug mcp add` warns about broken connections instead.
        payload = {
            "mcp_services": [
                {
                    "name": "mcp-services/system.ai.github",
                    "config": {"source_connection": {"status": "ACTIVE"}},
                },
                {
                    "name": "mcp-services/system.ai.broken",
                    "config": {"source_connection": {"status": "FAILED", "is_deleted": True}},
                },
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

        names, reason = db_mod.list_mcp_services(WS, "token")

        assert reason is None
        assert names == ["system.ai.broken", "system.ai.github"]

    def test_ignores_non_system_ai_entries(self, monkeypatch):
        payload = {
            "mcp_services": [
                {"name": "mcp-services/system.ai.github"},
                {"name": "mcp-services/main.schema3.github_mcp"},
                {"name": "mcp-services/temp.erni.github_mcp"},
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

        names, _reason = db_mod.list_mcp_services(WS, "token")

        assert names == ["system.ai.github"]

    def test_http_failure_propagates_reason(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (None, "HTTP 500 Server Error"),
        )

        names, reason = db_mod.list_mcp_services(WS, "token")

        assert names == []
        assert reason == "HTTP 500 Server Error"

    def test_empty_payload_is_successful_with_no_reason(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, timeout=30: ({"mcp_services": []}, None)
        )

        names, reason = db_mod.list_mcp_services(WS, "token")

        assert names == []
        assert reason is None

    def test_custom_parent_passes_through_to_url(self, monkeypatch):
        captured: dict[str, str] = {}

        def fake_get(url, token, timeout=30):
            captured["url"] = url
            return {"mcp_services": []}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        db_mod.list_mcp_services(WS, "token", parent="main.schema3")

        assert "parent=schemas%2Fmain.schema3" in captured["url"]

    def test_custom_parent_filters_to_namespace(self, monkeypatch):
        payload = {
            "mcp_services": [
                {"name": "mcp-services/main.schema3.github"},
                {"name": "mcp-services/main.schema3.slack"},
                {"name": "mcp-services/system.ai.github"},
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

        names, reason = db_mod.list_mcp_services(WS, "token", parent="main.schema3")

        assert reason is None
        assert names == ["main.schema3.github", "main.schema3.slack"]

    @staticmethod
    def _paged(monkeypatch, second_page):
        """Serve a first page of `main.s.a` with a next token, then ``second_page``."""

        def fake_get(url, token, timeout=30):
            if "page_token" in url:
                return second_page
            return {"mcp_services": [{"name": "main.s.a"}], "next_page_token": "p2"}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

    @pytest.mark.parametrize(
        "second_page",
        [
            (None, "HTTP 404 Not Found: NOT_FOUND"),
            (None, "HTTP 500 Internal Server Error"),
            (None, None),
            (["not", "a", "dict"], None),
            ({"mcp_services": {"name": "main.s.b"}}, None),
            # The same token again: the listing would loop rather than finish.
            ({"mcp_services": [], "next_page_token": "p2"}, None),
        ],
    )
    def test_strict_reports_every_incomplete_scoped_listing(self, monkeypatch, second_page):
        self._paged(monkeypatch, second_page)
        lenient = db_mod.list_mcp_services(WS, "token", parent="main.s")
        strict = db_mod.list_mcp_services(WS, "token", parent="main.s", strict=True)
        assert lenient == (["main.s.a"], None)
        # A later-page failure is marked incomplete, so it never reads as a missing schema.
        assert strict[0] == ["main.s.a"]
        assert strict[1] and strict[1].startswith("incomplete listing: ")

    def test_strict_reports_the_page_limit(self, monkeypatch):
        tokens = iter(range(10))

        def fake_get(url, token, timeout=30):
            return {"mcp_services": [], "next_page_token": f"t{next(tokens)}"}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        _names, reason = db_mod.list_mcp_services(
            WS, "token", parent="main.s", max_pages=3, strict=True
        )
        assert reason == "incomplete listing: MCP listing exceeded 3 pages"

    def test_strict_rejects_a_malformed_first_page(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: ({"mcp_services": "main.s.a"}, None),
        )
        assert db_mod.list_mcp_services(WS, "token", parent="main.s", strict=True) == (
            [],
            "unexpected MCP listing response",
        )

    def test_http_404_reason_surfaces_for_invalid_parent(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (None, "HTTP 404 Not Found: NOT_FOUND"),
        )

        names, reason = db_mod.list_mcp_services(WS, "token", parent="nope.nope")

        assert names == []
        assert reason and reason.startswith("HTTP 404")

    def test_requests_basic_view(self, monkeypatch):
        # Only names are needed; BASIC omits the source-connection resolution that makes FULL
        # costlier (and adds Atlas load) at scale.
        captured: dict[str, str] = {}

        def fake_get(url, token, timeout=30):
            captured["url"] = url
            return {"mcp_services": []}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        db_mod.list_mcp_services(WS, "token")

        assert "view=BASIC" in captured["url"]

    def test_follows_next_page_token(self, monkeypatch):
        # A whole-schema pointer can span more than one page; ignoring next_page_token would
        # silently drop services on later pages.
        pages = [
            (
                {
                    "mcp_services": [{"name": "mcp-services/system.ai.github"}],
                    "next_page_token": "tok2",
                },
                None,
            ),
            ({"mcp_services": [{"name": "mcp-services/system.ai.slack"}]}, None),
        ]
        seen: list[str] = []

        def fake_get(url, token, timeout=30):
            seen.append(url)
            return pages[len(seen) - 1]

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        names, reason = db_mod.list_mcp_services(WS, "token")

        assert reason is None
        assert names == ["system.ai.github", "system.ai.slack"]
        assert "page_token=tok2" in seen[1]

    def test_stops_on_repeated_page_token(self, monkeypatch):
        # A server that echoes the same token must not spin forever.
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (
                {
                    "mcp_services": [{"name": "mcp-services/system.ai.github"}],
                    "next_page_token": "x",
                },
                None,
            ),
        )

        names, reason = db_mod.list_mcp_services(WS, "token")

        assert reason is None
        assert names == ["system.ai.github"]

    def test_keeps_earlier_pages_when_a_later_one_fails(self, monkeypatch):
        calls = {"n": 0}

        def fake_get(url, token, timeout=30):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "mcp_services": [{"name": "mcp-services/system.ai.github"}],
                    "next_page_token": "tok2",
                }, None
            return None, "HTTP 500 Server Error"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        names, reason = db_mod.list_mcp_services(WS, "token")

        # A mid-pagination failure keeps what we already collected rather than erroring out.
        assert names == ["system.ai.github"]
        assert reason is None


class TestWalkCatalogSchemas:
    """The generic catalogs -> schemas -> per-schema probe scaffold, independent of any probe."""

    def _fake_catalog_http(self, catalogs, schemas_by_catalog):
        def fake_get(url, token, timeout=30):
            if "unity-catalog/catalogs" in url:
                return {"catalogs": [{"name": c} for c in catalogs]}, None
            if "unity-catalog/schemas" in url:
                cat = url.split("catalog_name=")[1].split("&")[0]
                return {"schemas": [{"name": s} for s in schemas_by_catalog.get(cat, [])]}, None
            return None, "unexpected url"

        return fake_get

    def test_probes_each_user_schema_and_reports_progress(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            self._fake_catalog_http(
                catalogs=["mycat", "system"],
                schemas_by_catalog={"mycat": ["a", "b", "information_schema"]},
            ),
        )
        probed: list[tuple[str, str]] = []
        collected: list[tuple[str, int, int]] = []

        def probe(catalog, schema):
            probed.append((catalog, schema))
            return f"{catalog}.{schema}"

        def collect(result, done, total):
            collected.append((result, done, total))

        reason = db_mod.walk_catalog_schemas(
            WS, "token", deadline=time.monotonic() + 30, probe=probe, collect=collect
        )

        assert reason is None
        # system is skipped and information_schema is dropped; only user schemas are probed.
        assert sorted(probed) == [("mycat", "a"), ("mycat", "b")]
        assert sorted(r for r, _, _ in collected) == ["mycat.a", "mycat.b"]
        # One collect per probed schema; total is fixed and done climbs to it.
        assert [total for _, _, total in collected] == [2, 2]
        assert sorted(done for _, done, _ in collected) == [1, 2]

    def test_returns_reason_when_all_catalogs_skipped(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            self._fake_catalog_http(catalogs=["system", "samples"], schemas_by_catalog={}),
        )
        probed: list[tuple[str, str]] = []

        reason = db_mod.walk_catalog_schemas(
            WS,
            "token",
            deadline=time.monotonic() + 30,
            probe=lambda catalog, schema: probed.append((catalog, schema)),
            collect=lambda *args: None,
        )

        assert reason == "no user UC catalogs found"
        assert probed == []

    def test_streams_probe_before_other_catalog_finishes_listing(self, monkeypatch):
        slow_catalog_started = threading.Event()
        release_slow_catalog = threading.Event()
        first_result = threading.Event()
        collected: list[str] = []
        failures: list[Exception] = []

        def fake_pages(url, token, *, items_key, **kwargs):
            if items_key == "catalogs":
                return [{"name": "fast"}, {"name": "slow"}], None
            if kwargs["extra_params"]["catalog_name"] == "slow":
                slow_catalog_started.set()
                release_slow_catalog.wait(timeout=5)
                return [{"name": "later"}], None
            return [{"name": "first"}], None

        def collect(result, done, total):
            collected.append(result)
            first_result.set()

        def run_walk():
            try:
                db_mod.walk_catalog_schemas(
                    WS,
                    "token",
                    deadline=time.monotonic() + 5,
                    probe=lambda catalog, schema: f"{catalog}.{schema}",
                    collect=collect,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append(exc)

        monkeypatch.setattr(db_mod, "_paginated_json_items", fake_pages)
        thread = threading.Thread(target=run_walk, daemon=True)
        thread.start()
        try:
            assert slow_catalog_started.wait(timeout=2)
            assert first_result.wait(timeout=2)
            assert collected[0] == "fast.first"
        finally:
            release_slow_catalog.set()
            thread.join(timeout=2)
        assert not thread.is_alive()
        assert not failures
        assert set(collected) == {"fast.first", "slow.later"}

    def test_busy_probe_queue_does_not_starve_catalog_listing(self, monkeypatch):
        third_catalog_started = threading.Event()
        release_probes = threading.Event()
        failures: list[Exception] = []

        def fake_pages(url, token, *, items_key, **kwargs):
            if items_key == "catalogs":
                return [{"name": name} for name in ("first", "second", "third")], None
            catalog = kwargs["extra_params"]["catalog_name"]
            if catalog == "third":
                third_catalog_started.set()
            return ([{"name": f"s{i}"} for i in range(30)] if catalog == "first" else []), None

        def probe(catalog, schema):
            release_probes.wait(timeout=3)
            return f"{catalog}.{schema}"

        def run_walk():
            try:
                db_mod.walk_catalog_schemas(
                    WS,
                    "token",
                    deadline=time.monotonic() + 5,
                    probe=probe,
                    collect=lambda *args: None,
                    max_workers=2,
                )
            except Exception as exc:  # noqa: BLE001
                failures.append(exc)

        monkeypatch.setattr(db_mod, "_paginated_json_items", fake_pages)
        thread = threading.Thread(target=run_walk, daemon=True)
        thread.start()
        try:
            assert third_catalog_started.wait(timeout=1.5)
        finally:
            release_probes.set()
            thread.join(timeout=5)
        assert not thread.is_alive()
        assert not failures


class TestListAllMcpServices:
    """Metastore listing, with the catalog/schema walk as a compatibility fallback."""

    def test_metastore_pages_stream_with_metadata_before_callbacks(self, monkeypatch):
        urls = []
        metadata = {}
        emitted = []

        def fake_get(url, token, timeout=30):
            urls.append(url)
            if len(urls) == 1:
                return {
                    "mcp_services": [
                        {"name": "mcp-services/main.tools.linear", "comment": "Linear"},
                    ],
                    "next_page_token": "second",
                }, None
            return {
                "mcp_services": [
                    {"name": "mcp-services/other.ops.pager", "comment": "Pager"},
                    {"name": "mcp-services/main.tools.linear", "comment": "Linear"},
                ]
            }, None

        def on_services(new_names):
            emitted.append([(name, metadata[name]["comment"]) for name in new_names])

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        names, reason = db_mod.list_all_mcp_services(
            WS, "token", metadata=metadata, on_services=on_services
        )

        assert reason is None
        assert names == ["main.tools.linear", "other.ops.pager"]
        assert emitted == [
            [("main.tools.linear", "Linear")],
            [("other.ops.pager", "Pager")],
        ]
        assert len(urls) == 2
        assert all("parent=" not in url and "view=BASIC" in url for url in urls)
        assert "page_size=200" in urls[0]
        assert "page_token=second" in urls[1]

    def test_metastore_mid_page_failure_keeps_partial_result_and_reason(self, monkeypatch):
        calls = []

        def fake_get(url, token, timeout=30):
            calls.append(url)
            if len(calls) == 1:
                return {
                    "mcp_services": [{"name": "mcp-services/main.tools.linear"}],
                    "next_page_token": "second",
                }, None
            return None, "HTTP 503 Service Unavailable"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        names, reason = db_mod.list_all_mcp_services(WS, "token")
        assert names == ["main.tools.linear"]
        assert reason == "HTTP 503 Service Unavailable"
        assert len(calls) == 2

    def test_invalid_token_does_not_fall_back_to_schema_walk(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (None, "HTTP 401 Unauthorized"),
        )
        monkeypatch.setattr(
            db_mod,
            "walk_catalog_schemas",
            lambda *args, **kwargs: pytest.fail("auth failure must not start schema walk"),
        )
        assert db_mod.list_all_mcp_services(WS, "bad-token") == ([], "HTTP 401 Unauthorized")

    def _fake_http(self, catalogs, schemas_by_catalog, services_by_schema):
        """Route `_http_get_json` by URL to the right stubbed payload."""

        def fake_get(url, token, timeout=30):
            if "unity-catalog/catalogs" in url:
                return {"catalogs": [{"name": c} for c in catalogs]}, None
            if "unity-catalog/schemas" in url:
                cat = url.split("catalog_name=")[1].split("&")[0]
                return {"schemas": [{"name": s} for s in schemas_by_catalog.get(cat, [])]}, None
            if "unity-catalog/mcp-services" in url:
                if "parent=" not in url:
                    return None, "HTTP 400 Bad Request: parent is required"
                # parent is url-encoded as `schemas%2F<cat>.<schema>`
                parent = url.split("parent=")[1].split("&")[0]
                schema_ref = parent.replace("schemas%2F", "").replace("schemas/", "")
                return {
                    "mcp_services": [
                        {"name": f"mcp-services/{full}"}
                        for full in services_by_schema.get(schema_ref, [])
                    ]
                }, None
            return None, "unexpected url"

        return fake_get

    def test_aggregates_services_across_catalogs_and_schemas(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            self._fake_http(
                catalogs=["mycat", "other"],
                schemas_by_catalog={"mycat": ["myschema", "information_schema"], "other": ["ops"]},
                services_by_schema={
                    "mycat.myschema": ["mycat.myschema.weather", "mycat.myschema.news"],
                    "other.ops": ["other.ops.pager"],
                },
            ),
        )

        names, reason = db_mod.list_all_mcp_services(WS, "token")

        assert reason is None
        # information_schema is skipped; results are sorted and de-duplicated.
        assert names == [
            "mycat.myschema.news",
            "mycat.myschema.weather",
            "other.ops.pager",
        ]

    def test_reports_progress_per_schema(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            self._fake_http(
                catalogs=["mycat"],
                schemas_by_catalog={"mycat": ["a", "b"]},
                services_by_schema={"mycat.a": ["mycat.a.one"], "mycat.b": ["mycat.b.two"]},
            ),
        )
        progress: list[tuple[int, int, int]] = []

        names, reason = db_mod.list_all_mcp_services(
            WS,
            "token",
            on_progress=lambda done, total, found: progress.append((done, total, found)),
        )

        assert reason is None
        assert names == ["mycat.a.one", "mycat.b.two"]
        # One callback per schema; the total is fixed and done/found climb.
        assert len(progress) == 2
        assert [p[1] for p in progress] == [2, 2]
        assert progress[-1][0] == 2
        assert progress[-1][2] == 2

    def test_timeout_keeps_streamed_services_and_reports_partial_listing(self, monkeypatch):
        def walk(workspace, token, *, probe, collect, **kwargs):
            collect(probe("main", "tools"), 1, 2)
            return "deadline exceeded while listing UC schemas"

        monkeypatch.setattr(db_mod, "walk_catalog_schemas", walk)
        monkeypatch.setattr(
            db_mod,
            "list_mcp_services",
            lambda workspace, token, parent, **kwargs: (["main.tools.linear"], None),
        )
        streamed: list[list[str]] = []
        names, reason = db_mod.list_all_mcp_services(
            WS, "token", on_services=streamed.append, on_progress=lambda *_: None
        )

        assert names == ["main.tools.linear"]
        assert streamed == [["main.tools.linear"]]
        assert reason == "deadline exceeded while listing MCP services"

    def test_skips_internal_catalogs(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            self._fake_http(
                catalogs=["system", "hive_metastore", "samples", "__databricks_internal"],
                schemas_by_catalog={},
                services_by_schema={},
            ),
        )

        names, reason = db_mod.list_all_mcp_services(WS, "token")

        assert names == []
        assert reason == "no user UC catalogs found"

    def test_returns_reason_when_no_catalogs(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (
                ({"catalogs": []}, None)
                if "unity-catalog/catalogs" in url
                else (None, "HTTP 400 Bad Request: parent is required")
            ),
        )

        names, reason = db_mod.list_all_mcp_services(WS, "token")

        assert names == []
        assert reason == "no UC catalogs found"


def _foundation_models_payload(names):
    return {
        "endpoints": [
            {
                "name": name,
                "config": {
                    "served_entities": [
                        {
                            "foundation_model": {
                                "ai_gateway_v2_supported": True,
                                "api_types": ["gemini/v1/generateContent"],
                            }
                        }
                    ]
                },
            }
            for name in names
        ]
    }


class TestModelVersionSortKey:
    def test_orders_newest_version_first(self):
        names = [
            "databricks-gemini-2-5-flash",
            "databricks-gemini-2-5-pro",
            "databricks-gemini-3-1-flash-lite",
            "databricks-gemini-3-1-pro",
            "databricks-gemini-3-5-flash",
            "databricks-gemini-3-flash",
            "databricks-gemini-3-pro",
        ]
        ordered = sorted(names, key=db_mod.model_version_sort_key)
        assert ordered[0] == "databricks-gemini-3-5-flash"

    def test_treats_bare_major_as_dot_zero(self):
        # 3-flash is 3.0, so 3-5-flash (3.5) must sort ahead of it.
        names = ["databricks-gemini-3-flash", "databricks-gemini-3-5-flash"]
        ordered = sorted(names, key=db_mod.model_version_sort_key)
        assert ordered == [
            "databricks-gemini-3-5-flash",
            "databricks-gemini-3-flash",
        ]

    def test_unversioned_names_sort_last_alphabetically(self):
        names = ["databricks-gemini-2-5-flash", "custom-endpoint", "another-endpoint"]
        ordered = sorted(names, key=db_mod.model_version_sort_key)
        assert ordered[0] == "databricks-gemini-2-5-flash"
        assert ordered[1:] == ["another-endpoint", "custom-endpoint"]


class TestDiscoverGeminiModels:
    def test_returns_newest_flash_first(self, monkeypatch):
        payload = _foundation_models_payload(
            [
                "databricks-gemini-2-5-flash",
                "databricks-gemini-3-5-flash",
                "databricks-gemini-3-flash",
            ]
        )
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token: (payload, None))

        models, reason = db_mod.discover_gemini_models(WS, "token")

        assert reason is None
        assert models[0] == "databricks-gemini-3-5-flash"

    def test_leaves_out_image_models(self, monkeypatch):
        names = ["databricks-gemini-3-1-flash-image", "databricks-gemini-3-flash"]
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token: (_foundation_models_payload(names), None)
        )

        assert db_mod.discover_gemini_models(WS, "token") == (["databricks-gemini-3-flash"], None)

    def test_only_image_models_explains_the_empty_list(self, monkeypatch):
        payload = _foundation_models_payload(["databricks-gemini-3-1-flash-image"])
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token: (payload, None))

        models, reason = db_mod.discover_gemini_models(WS, "token")

        assert models == []
        assert reason

    def test_codex_discovery_orders_newest_version_first(self, monkeypatch):
        # Codex orders newest model version first (like gemini), so the picker's top choice and
        # default is the newest gpt, not the alphabetically-first one.
        payload = {
            "endpoints": [
                {
                    "name": name,
                    "config": {
                        "served_entities": [
                            {
                                "foundation_model": {
                                    "ai_gateway_v2_supported": True,
                                    "api_types": ["openai/v1/responses"],
                                }
                            }
                        ]
                    },
                }
                for name in ["databricks-gpt-4-1", "databricks-gpt-5-2-codex"]
            ]
        }
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token: (payload, None))

        models, reason = db_mod.discover_codex_models(WS, "token")

        assert reason is None
        assert models == ["databricks-gpt-5-2-codex", "databricks-gpt-4-1"]


class TestResolvePatToken:
    def test_reads_pat_profile_token_from_cfg(self, monkeypatch, tmp_path):
        cfg = tmp_path / "databrickscfg"
        cfg.write_text(f"[lakebox]\nhost = {WS}\ntoken = dapi-from-cfg\n")
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
        monkeypatch.setattr(
            db_mod,
            "list_profile_entries",
            lambda: [{"name": "lakebox", "host": WS, "auth_type": "pat"}],
        )
        assert db_mod.resolve_pat_token("lakebox") == "dapi-from-cfg"

    def test_default_section_token_does_not_leak_into_named_profiles(self, monkeypatch, tmp_path):
        cfg = tmp_path / "databrickscfg"
        cfg.write_text(
            f"[DEFAULT]\nhost = {WS}\ntoken = dapi-default\n"
            "[other]\nhost = https://other.databricks.com\n"
        )
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
        monkeypatch.setattr(
            db_mod,
            "list_profile_entries",
            lambda: [
                {"name": "DEFAULT", "host": WS, "auth_type": "pat"},
                {"name": "other", "host": "https://other.databricks.com", "auth_type": "pat"},
            ],
        )
        assert db_mod.resolve_pat_token("DEFAULT") == "dapi-default"
        assert db_mod.resolve_pat_token("other") is None

    def test_returns_none_for_oauth_profile(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "list_profile_entries",
            lambda: [{"name": "oauth", "host": WS, "auth_type": "databricks-cli"}],
        )
        assert db_mod.resolve_pat_token("oauth") is None

    def test_returns_none_without_profile(self):
        assert db_mod.resolve_pat_token(None) is None


@pytest.mark.usefixtures("isolated_databricks_bearer")
class TestApplyPatEnvironment:
    def test_exports_bearer_for_use_pat_state(self, monkeypatch):
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: "dapi-pat")

        db_mod.apply_pat_environment({"use_pat": True, "profile": "DEFAULT"})

        assert os.environ["DATABRICKS_BEARER"] == "dapi-pat"

    def test_noop_without_use_pat(self, monkeypatch):
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: "dapi-pat")

        db_mod.apply_pat_environment({"profile": "DEFAULT"})

        assert "DATABRICKS_BEARER" not in os.environ

    def test_existing_bearer_wins(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_BEARER", "explicit-bearer")
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: "dapi-pat")

        db_mod.apply_pat_environment({"use_pat": True, "profile": "DEFAULT"})

        assert os.environ["DATABRICKS_BEARER"] == "explicit-bearer"


class TestUgBinary:
    @pytest.mark.parametrize("resolved", ["/tools with spaces/ug", r"C:\Tools with spaces\ug.exe"])
    def test_resolves_canonical_command_even_when_invoked_as_ucode(self, monkeypatch, resolved):
        requested = []

        def which(command):
            requested.append(command)
            return resolved

        monkeypatch.setattr(db_mod.shutil, "which", which)
        monkeypatch.setattr("sys.argv", ["ucode", "configure"])

        assert db_mod.ug_binary() == resolved
        assert requested == ["ug"]

    def test_falls_back_to_ug_without_path_entry(self, monkeypatch):
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: None)
        assert db_mod.ug_binary() == "ug"

    @pytest.mark.parametrize("name", ["ug", "ucode"])
    def test_without_ug_on_path_uses_the_running_launcher(self, monkeypatch, tmp_path, name):
        launcher = tmp_path / "venv" / "bin" / name
        launcher.parent.mkdir(parents=True)
        launcher.write_text("")
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: None)
        monkeypatch.setattr("sys.argv", [str(launcher), "configure"])

        assert db_mod.ug_binary() == str(launcher.absolute())

    def test_finds_a_windows_launcher_named_without_exe(self, monkeypatch, tmp_path):
        launcher = tmp_path / "Scripts" / "ug.exe"
        launcher.parent.mkdir()
        launcher.write_text("")
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: None)
        monkeypatch.setattr("sys.argv", [str(tmp_path / "Scripts" / "ug")])

        assert db_mod.ug_binary() == str(launcher.absolute())

    def test_another_program_falls_back_to_the_bare_name(self, monkeypatch, tmp_path):
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: None)
        monkeypatch.setattr("sys.argv", [str(tmp_path / "pytest")])

        assert db_mod.ug_binary() == "ug"


class TestBuildAuthTokenArgv:
    def test_basic_argv(self, monkeypatch):
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: f"/tools/{command}")
        argv = build_auth_token_argv(WS)
        # First element resolves to the ug executable; the rest is the
        # cross-platform helper invocation — no `sh`, no `jq`, no shell syntax.
        assert argv[0] == "/tools/ug"
        assert argv[1:] == ["auth-token", "--host", WS]

    def test_strips_trailing_slash_from_host(self):
        argv = build_auth_token_argv(WS + "/")
        assert "--host" in argv
        assert argv[argv.index("--host") + 1] == WS

    def test_embeds_profile_when_provided(self):
        argv = build_auth_token_argv(WS, profile="stablebox")
        assert argv[argv.index("--profile") + 1] == "stablebox"

    def test_profile_passed_as_separate_argv_element(self):
        # Metacharacters need no shell quoting — argv is never parsed by a shell.
        argv = build_auth_token_argv(WS, profile="weird name; rm -rf /")
        assert "weird name; rm -rf /" in argv

    def test_use_pat_flag(self):
        argv = build_auth_token_argv(WS, profile="DEFAULT", use_pat=True)
        assert "--use-pat" in argv
        assert argv[argv.index("--profile") + 1] == "DEFAULT"

    def test_no_use_pat_flag_by_default(self):
        assert "--use-pat" not in build_auth_token_argv(WS)


class TestBuildAuthShellCommand:
    def test_contains_workspace(self):
        cmd = build_auth_shell_command(WS)
        assert WS in cmd

    def test_is_ug_auth_token_invocation(self):
        # The persisted helper points at the `ug auth-token` executable
        # on every platform — not a POSIX `databricks ... | jq` pipeline.
        cmd = build_auth_shell_command(WS)
        assert "auth-token" in cmd
        assert "--host" in cmd
        # POSIX-only constructs that broke Windows (#116) must be gone.
        assert "jq" not in cmd
        assert "if [ -n" not in cmd

    def test_windows_quotes_ug_path_with_spaces(self, monkeypatch):
        executable = r"C:\Program Files\Unity Gateway\ug.exe"
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: executable)
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Windows")

        assert build_auth_shell_command(WS, "my profile") == (
            f'"{executable}" auth-token --host {WS} --profile "my profile"'
        )

    def test_embeds_profile_when_provided(self):
        cmd = build_auth_shell_command(WS, profile="stablebox")
        assert "--profile stablebox" in cmd

    def test_quotes_profile_shell_metacharacters(self):
        cmd = build_auth_shell_command(WS, profile="weird name; rm -rf /")
        # On POSIX shlex.join quotes the value so the string form cannot be
        # interpreted as a shell injection if a tool runs it via a shell.
        if os.name != "nt":
            assert "'weird name; rm -rf /'" in cmd

    def test_use_pat_emits_flag(self):
        cmd = build_auth_shell_command(WS, profile="DEFAULT", use_pat=True)
        assert "--use-pat" in cmd
        assert "--profile DEFAULT" in cmd


class TestBuildOtelHeadersArgv:
    def test_basic_argv(self, monkeypatch):
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: f"/tools/{command}")
        assert build_otel_headers_argv(WS) == [
            "/tools/ug",
            "otel-headers",
            "--host",
            WS,
        ]

    def test_embeds_profile_and_use_pat(self):
        argv = build_otel_headers_argv(WS + "/", profile="stablebox", use_pat=True)
        assert argv[argv.index("--host") + 1] == WS
        assert argv[argv.index("--profile") + 1] == "stablebox"
        assert "--use-pat" in argv


class TestBuildOtelHeadersShellCommand:
    def test_is_ug_otel_headers_invocation(self):
        cmd = build_otel_headers_shell_command(WS)
        assert "otel-headers" in cmd
        assert "--host" in cmd
        assert WS in cmd
        assert "jq" not in cmd

    def test_quotes_profile_shell_metacharacters(self):
        cmd = build_otel_headers_shell_command(WS, profile="weird name; rm -rf /")
        if os.name != "nt":
            assert "'weird name; rm -rf /'" in cmd


@pytest.mark.usefixtures("isolated_databricks_bearer")
class TestEnsurePatBearer:
    """ensure_pat_bearer is the empty-aware DATABRICKS_BEARER export used by the
    --use-pat path on configure, launch, and the auth-token helper."""

    def test_exports_pat_when_env_absent(self, monkeypatch):
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: "dapi-pat")
        assert ensure_pat_bearer("p") is True
        assert os.environ["DATABRICKS_BEARER"] == "dapi-pat"

    def test_overwrites_empty_env(self, monkeypatch):
        # The regression: an empty DATABRICKS_BEARER must be treated as absent
        # so the PAT is still exported (old `if [ -n ... ]` parity).
        monkeypatch.setenv("DATABRICKS_BEARER", "")
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: "dapi-pat")
        assert ensure_pat_bearer("p") is True
        assert os.environ["DATABRICKS_BEARER"] == "dapi-pat"

    def test_non_empty_env_wins_without_resolving(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_BEARER", "ci-bearer")
        called = []
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: called.append(p) or "dapi-pat")
        assert ensure_pat_bearer("p") is True
        # Pre-set bearer is honored; we don't even read the PAT.
        assert os.environ["DATABRICKS_BEARER"] == "ci-bearer"
        assert called == []

    def test_returns_false_when_no_pat(self, monkeypatch):
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: None)
        assert ensure_pat_bearer("p") is False
        assert "DATABRICKS_BEARER" not in os.environ

    def test_whitespace_only_env_treated_as_empty(self, monkeypatch):
        monkeypatch.setenv("DATABRICKS_BEARER", "   ")
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: "dapi-pat")
        assert ensure_pat_bearer("p") is True
        assert os.environ["DATABRICKS_BEARER"] == "dapi-pat"

    def test_explicit_pat_arg_skips_cfg_read(self, monkeypatch):
        # Callers that already resolved the PAT (configure_shared_state) pass it
        # in; ensure_pat_bearer must use it without re-reading ~/.databrickscfg.
        called = []
        monkeypatch.setattr(db_mod, "resolve_pat_token", lambda p: called.append(p) or "from-cfg")
        assert ensure_pat_bearer("p", "explicit-pat") is True
        assert os.environ["DATABRICKS_BEARER"] == "explicit-pat"
        assert called == []


class TestFormatSubprocessResult:
    def test_suppresses_stdout_on_success(self):
        result = subprocess.CompletedProcess(
            args=["databricks", "auth", "token"],
            returncode=0,
            stdout='{"access_token": "dapi-secret-do-not-leak", "token_type": "Bearer"}',
            stderr="",
        )
        formatted = _format_subprocess_result(result)
        assert "dapi-secret-do-not-leak" not in formatted
        assert "rc=0" in formatted

    def test_includes_stdout_on_failure(self):
        result = subprocess.CompletedProcess(
            args=["databricks", "auth", "token"],
            returncode=1,
            stdout="useful diagnostic output",
            stderr="error: no matching profile",
        )
        formatted = _format_subprocess_result(result)
        assert "rc=1" in formatted
        assert "useful diagnostic output" in formatted
        assert "no matching profile" in formatted


class TestScrubDatabrickscfg:
    def test_redacts_token_value(self):
        text = "[DEFAULT]\nhost = https://example.databricks.com\ntoken = dapi-secret\n"
        scrubbed = _scrub_databrickscfg(text)
        assert "dapi-secret" not in scrubbed
        assert "token = <redacted>" in scrubbed
        assert "host = https://example.databricks.com" in scrubbed

    def test_redacts_various_secret_keys(self):
        text = (
            "[p]\n"
            "client_secret = secret-val-1\n"
            "bearer_token = secret-val-2\n"
            "api_key = secret-val-3\n"
            "password = secret-val-4\n"
            "auth_type = oauth-u2m\n"
        )
        scrubbed = _scrub_databrickscfg(text)
        for secret in ("secret-val-1", "secret-val-2", "secret-val-3", "secret-val-4"):
            assert secret not in scrubbed
        assert "auth_type = oauth-u2m" in scrubbed

    def test_preserves_comments_and_sections(self):
        text = "# comment\n[DEFAULT]\nhost = https://x\n; another comment with token = leak\n"
        scrubbed = _scrub_databrickscfg(text)
        assert "# comment" in scrubbed
        assert "[DEFAULT]" in scrubbed
        assert "; another comment with token = leak" in scrubbed

    def test_key_matching_is_case_insensitive(self):
        text = "[p]\nTOKEN = upper\nAccess_Token = mixed\n"
        scrubbed = _scrub_databrickscfg(text)
        assert "upper" not in scrubbed
        assert "mixed" not in scrubbed


class TestScrubJson:
    def test_redacts_secret_keys(self):
        payload = {
            "access_token": "dapi-secret",
            "host": "https://example.databricks.com",
        }
        scrubbed = _scrub_json(payload)
        assert isinstance(scrubbed, dict)
        assert scrubbed["access_token"] == "<redacted>"
        assert scrubbed["host"] == "https://example.databricks.com"

    def test_recurses_into_nested_structures(self):
        payload = {
            "profiles": [
                {"name": "DEFAULT", "client_secret": "abc"},
                {"name": "other", "password": "pw"},
            ]
        }
        scrubbed = _scrub_json(payload)
        assert scrubbed == {
            "profiles": [
                {"name": "DEFAULT", "client_secret": "<redacted>"},
                {"name": "other", "password": "<redacted>"},
            ]
        }

    def test_passes_through_scalars_and_non_secret_keys(self):
        assert _scrub_json("plain") == "plain"
        assert _scrub_json(42) == 42
        assert _scrub_json({"host": "x", "auth_type": "pat"}) == {
            "host": "x",
            "auth_type": "pat",
        }


class TestGetDatabricksToken:
    @pytest.fixture(autouse=True)
    def _fresh_databricks_cli_cache(self, tmp_path, monkeypatch):
        isolate_auth_paths(monkeypatch, tmp_path)
        # Real-subprocess tests below give each fake `databricks` script sole
        # ownership of PATH (see `_fake_databricks`); a resolution cached from
        # an earlier test (or a different PATH) must not leak in.
        clear_databricks_cli_cache()
        yield
        clear_databricks_cli_cache()

    def _fake_databricks(self, tmp_path, script: str, *, argv_log: Path | None = None) -> dict:
        # PATH holds only the fake script, not the developer's real PATH: with
        # both on PATH, discovery would find the real `databricks` too and may
        # prefer whichever is newer, defeating the fake.
        write_fake_databricks_cli(tmp_path, f"{script}\n", argv_log=argv_log)
        env = {**os.environ, "PATH": str(tmp_path)}
        # Inert on POSIX; guarantees the `.cmd` shim is discoverable on win32.
        env.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        return env

    def _logging_fake(self, tmp_path, script: str) -> tuple[dict, Path]:
        """Fake CLI that appends each invocation's argv (one line) to a log."""
        log = tmp_path / "argv.log"
        return self._fake_databricks(tmp_path, script, argv_log=log), log

    # `auth login --help` of CLI v1.17-v1.19: no --no-browser.
    _HELP_WITHOUT_NO_BROWSER = (
        "if sys.argv[1:] == ['auth', 'login', '--help']:\n"
        "    print('      --timeout duration   Timeout')\n"
        "    sys.exit(0)\n"
    )
    _HELP_WITH_NO_BROWSER = (
        "if sys.argv[1:] == ['auth', 'login', '--help']:\n"
        "    print('      --no-browser   Do not open a browser')\n"
        "    sys.exit(0)\n"
    )
    _STALE_TOKEN = (
        "if sys.argv[1:3] == ['auth', 'token']:\n"
        "    print(json.dumps({'error_code': 'UNAUTHENTICATED', "
        "'message': 'the refresh token is invalid'}))\n"
        "    sys.exit(1)\n"
    )

    def test_returns_token_on_success(self, tmp_path, monkeypatch):
        env = self._fake_databricks(
            tmp_path,
            'print(json.dumps({"access_token": "good-token", "token_type": "Bearer"}))',
        )
        monkeypatch.setattr("os.environ", env)
        token = get_databricks_token(WS)
        assert token == "good-token"

    def test_strips_ambient_profile_when_profile_not_provided(self, tmp_path, monkeypatch):
        profile_log = tmp_path / "profile"
        env = self._fake_databricks(
            tmp_path,
            f"Path({str(profile_log)!r}).write_text(\n"
            "    os.environ.get('DATABRICKS_CONFIG_PROFILE', '')\n"
            ")\n"
            'print(json.dumps({"access_token": "good-token", "token_type": "Bearer"}))',
        )
        env["DATABRICKS_CONFIG_PROFILE"] = "other-workspace"
        monkeypatch.setattr("os.environ", env)

        token = get_databricks_token(WS)

        assert token == "good-token"
        assert profile_log.read_text() == ""

    def test_has_valid_auth_strips_ambient_profile_without_explicit_profile(
        self, tmp_path, monkeypatch
    ):
        profile_log = tmp_path / "profile"
        env = self._fake_databricks(
            tmp_path,
            f"Path({str(profile_log)!r}).write_text(\n"
            "    os.environ.get('DATABRICKS_CONFIG_PROFILE', '')\n"
            ")\n"
            'print(json.dumps({"access_token": "good-token", "token_type": "Bearer"}))',
        )
        env["DATABRICKS_CONFIG_PROFILE"] = "other-workspace"
        monkeypatch.setattr("os.environ", env)

        assert db_mod.has_valid_databricks_auth(WS)
        assert profile_log.read_text() == ""

    def test_check_auth_returns_none_when_cli_cannot_run(self, tmp_path, monkeypatch):
        env = self._fake_databricks(tmp_path, "sys.exit(0)")
        monkeypatch.setattr("os.environ", env)

        def denied(*args, **kwargs):
            raise PermissionError(13, "Access is denied")

        monkeypatch.setattr(db_mod, "run", denied)

        assert db_mod.check_databricks_auth(WS) is None
        assert db_mod.has_valid_databricks_auth(WS) is False

    def test_check_auth_returns_false_when_cli_rejects_credentials(self, tmp_path, monkeypatch):
        env = self._fake_databricks(
            tmp_path, 'print("token expired", file=sys.stderr); sys.exit(1)'
        )
        monkeypatch.setattr("os.environ", env)

        assert db_mod.check_databricks_auth(WS) is False

    def test_timeout_does_not_suggest_logging_out(self, tmp_path, monkeypatch):
        env = self._fake_databricks(tmp_path, "sys.exit(0)")
        monkeypatch.setattr("os.environ", env)

        def hung(args, **kwargs):
            if "token" in args:
                raise subprocess.TimeoutExpired(args, kwargs.get("timeout"))
            return subprocess.CompletedProcess(args, 1, "", "")

        monkeypatch.setattr(db_mod, "run", hung)

        with pytest.raises(RuntimeError, match="no access token") as exc_info:
            get_databricks_token(WS, "my-profile")
        assert "logout" not in str(exc_info.value)

    def test_reauths_and_retries_when_token_empty(self, tmp_path, monkeypatch):
        call_count = tmp_path / "calls"
        call_count.write_text("0")
        env = self._fake_databricks(
            tmp_path,
            "joined = ' '.join(sys.argv[1:])\n"
            "if joined == 'auth login --help':\n"
            "    print('      --no-browser   Do not open a browser')\n"
            "    sys.exit(0)\n"
            f"calls = Path({str(call_count)!r})\n"
            "count = int(calls.read_text())\n"
            "calls.write_text(str(count + 1))\n"
            "if 'auth login' in joined:\n"
            "    sys.exit(0)\n"
            "token = '' if count == 0 else 'refreshed-token'\n"
            'print(json.dumps({"access_token": token, "token_type": "Bearer"}))',
        )
        monkeypatch.setattr("os.environ", env)
        token = get_databricks_token(WS)
        assert token == "refreshed-token"

    @pytest.mark.parametrize(
        "auth_error",
        [
            'print(json.dumps({"message": "refresh token is invalid"}))',
            "print('Error: cache: no cached credentials', file=sys.stderr)",
        ],
    )
    def test_browser_login_signs_in_when_login_is_required(
        self, tmp_path, monkeypatch, capfd, auth_error
    ):
        # A desktop app's helper has no terminal, so missing or expired credentials
        # open a browser login, not `--no-browser`.
        signed_in = tmp_path / "signed-in"
        login_argv = tmp_path / "login-argv"
        env = self._fake_databricks(
            tmp_path,
            "if sys.argv[1:3] == ['auth', 'login'] and '--help' not in sys.argv:\n"
            f"    Path({str(login_argv)!r}).write_text('\\n'.join(sys.argv[1:]))\n"
            "    print('opening browser', file=sys.stderr)\n"
            f"    Path({str(signed_in)!r}).touch()\n"
            "    sys.exit(0)\n"
            f"if Path({str(signed_in)!r}).exists():\n"
            '    print(json.dumps({"access_token": "signed-in-token"}))\n'
            "    sys.exit(0)\n"
            f"{auth_error}\n"
            "sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)
        monkeypatch.setattr(db_mod, "_BROWSER_LOGIN_LOCK_PATH", tmp_path / "auth-login.lock")
        token = get_databricks_token(WS, browser_login=True)
        assert token == "signed-in-token"
        assert "--no-browser" not in login_argv.read_text().splitlines()
        # The login's output must not reach stdout, which carries the token.
        out, err = capfd.readouterr()
        assert "opening browser" not in out
        assert "opening browser" in err

    def test_browser_login_skips_browser_when_workspace_unreachable(self, tmp_path, monkeypatch):
        # The CLI appends its generic `auth login` trailer to network failures
        # too; those must fail fast instead of opening a browser.
        login_called = tmp_path / "login-called"
        env = self._fake_databricks(
            tmp_path,
            "if sys.argv[1:3] == ['auth', 'login'] and '--help' not in sys.argv:\n"
            f"    Path({str(login_called)!r}).touch()\n"
            "    sys.exit(0)\n"
            "print('Error: token refresh: dial tcp: lookup example.com: no such host. "
            "Try logging in again with `databricks auth login --profile p` before "
            "retrying.', file=sys.stderr)\n"
            "sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)
        monkeypatch.setattr(db_mod, "_BROWSER_LOGIN_LOCK_PATH", tmp_path / "auth-login.lock")
        with pytest.raises(RuntimeError, match="no access token"):
            get_databricks_token(WS, browser_login=True)
        assert not login_called.exists()

    def test_browser_login_reuses_token_from_concurrent_sign_in(self, tmp_path, monkeypatch):
        # A helper that waited on the lock fetches first: the holder may have signed in.
        monkeypatch.setattr(db_mod, "_BROWSER_LOGIN_LOCK_PATH", tmp_path / "auth-login.lock")
        monkeypatch.setattr(
            db_mod.subprocess_cross_os, "run", lambda *_a, **_k: pytest.fail("login ran")
        )
        assert db_mod._browser_login(WS, None, {}, lambda: ("fresh-token", None)) == (
            "fresh-token",
            None,
        )

    def test_browser_login_skips_login_once_lock_wait_spends_the_budget(
        self, tmp_path, monkeypatch
    ):
        # A login started this late would outlive the agent's helper timeout and
        # be orphaned holding the callback port.
        monkeypatch.setattr(db_mod, "_BROWSER_LOGIN_LOCK_PATH", tmp_path / "auth-login.lock")
        monkeypatch.setattr(db_mod, "_BROWSER_LOGIN_TIMEOUT_SECONDS", 0)
        monkeypatch.setattr(
            db_mod.subprocess_cross_os, "run", lambda *_a, **_k: pytest.fail("login ran")
        )
        assert db_mod._browser_login(WS, None, {}, lambda: ("", None)) == ("", None)

    def test_browser_login_failure_records_exit_without_skipping_refetch(
        self, tmp_path, monkeypatch, metrics_recorder, capfd
    ):
        env = self._fake_databricks(tmp_path, "sys.exit(7)")
        monkeypatch.setattr("os.environ", env)
        monkeypatch.setattr(db_mod, "_BROWSER_LOGIN_LOCK_PATH", tmp_path / "auth-login.lock")
        fetches = iter([("", None), ("recovered-token", 3600)])

        assert db_mod._browser_login(WS, None, env, lambda: next(fetches)) == (
            "recovered-token",
            3600,
        )
        [(_, login_labels)] = metric_observations(
            metrics_recorder, metrics.DATABRICKS_LOGIN_DURATION_MS
        )
        assert login_labels["process_exit_code"] == 7
        [(count, error_labels)] = metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
        assert count == 1
        assert error_labels["operation"] == metrics.DATABRICKS_LOGIN_OPERATION
        assert error_labels["process_exit_code"] == 7
        assert capfd.readouterr() == ("", "")

    def test_retries_on_cache_lock_contention(self, tmp_path, monkeypatch):
        # Concurrent `databricks auth token` calls racing on the shared token
        # cache fail with "cache update: exit status 45". That's transient (the
        # credential is fine), so we must retry — not treat it as a dead session.
        call_count = tmp_path / "calls"
        call_count.write_text("0")
        env = self._fake_databricks(
            tmp_path,
            f"calls = Path({str(call_count)!r})\n"
            "count = int(calls.read_text())\n"
            "calls.write_text(str(count + 1))\n"
            "if count < 2:\n"
            '    print("Error: forced token refresh: cache update: exit status 45",\n'
            "          file=sys.stderr)\n"
            "    sys.exit(1)\n"
            'print(json.dumps({"access_token": "won-the-lock", "token_type": "Bearer"}))',
        )
        monkeypatch.setattr("os.environ", env)
        token = get_databricks_token(WS)
        assert token == "won-the-lock"

    def test_raises_when_reauth_also_fails(self, tmp_path, monkeypatch):
        env = self._fake_databricks(
            tmp_path,
            'print(json.dumps({"access_token": "", "token_type": "Bearer"}))',
        )
        monkeypatch.setattr("os.environ", env)
        with pytest.raises(RuntimeError, match="no access token"):
            get_databricks_token(WS)

    def test_passes_profile_flag_when_provided(self, tmp_path, monkeypatch):
        # Fake CLI that records its argv to a file so we can assert the
        # --profile flag is forwarded to `databricks auth token`.
        argv_log = tmp_path / "argv"
        env = self._fake_databricks(
            tmp_path,
            f"with Path({str(argv_log)!r}).open('a') as fh:\n"
            "    for arg in sys.argv[1:]:\n"
            "        fh.write(arg + '\\n')\n"
            'print(json.dumps({"access_token": "good-token", "token_type": "Bearer"}))',
        )
        monkeypatch.setattr("os.environ", env)
        token = get_databricks_token(WS, profile="stablebox")
        assert token == "good-token"
        argv = argv_log.read_text().splitlines()
        assert "--profile" in argv
        assert argv[argv.index("--profile") + 1] == "stablebox"

    def test_error_suggests_login_when_matching_profile_exists(self, tmp_path, monkeypatch):
        profiles_json = json.dumps(
            {"profiles": [{"host": WS, "name": "example-profile", "auth_type": "databricks-cli"}]}
        )
        env = self._fake_databricks(
            tmp_path,
            "joined = ' '.join(sys.argv[1:])\n"
            "if 'auth profiles' in joined:\n"
            f"    print({profiles_json!r})\n"
            "    sys.exit(0)\n"
            "if joined == 'auth login --help':\n"
            "    print('      --timeout duration   Timeout')\n"
            "    sys.exit(0)\n"
            "print('invalid refresh token', file=sys.stderr)\n"
            "sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError) as exc_info:
            get_databricks_token(WS)

        message = str(exc_info.value)
        assert "Databricks login expired or invalid" in message
        assert "databricks auth logout" not in message
        assert f"databricks auth login --host {WS} --profile example-profile" in message

    def test_stale_profile_is_tried_once_and_hint_survives_memoized_failure(
        self, tmp_path, monkeypatch
    ):
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER + self._STALE_TOKEN + "sys.exit(2)",
        )
        monkeypatch.setattr("os.environ", env)

        messages = []
        for _ in range(3):
            with pytest.raises(RuntimeError) as exc_info:
                get_databricks_token(WS, "stale-profile")
            messages.append(str(exc_info.value))

        calls = log.read_text().splitlines()
        assert sum("auth token" in call for call in calls) == 1
        assert calls.count("auth login --help") == 1
        assert not any("--no-browser" in call for call in calls)
        for message in messages:
            assert "Databricks login expired or invalid" in message
            assert "databricks auth logout" not in message
            assert f"databricks auth login --host {WS} --profile stale-profile" in message

    @pytest.mark.parametrize("stream", ["stdout", "stderr"])
    @pytest.mark.parametrize(
        "diagnostic",
        [
            "Error: INVALID_GRANT",
            "invalid refresh token",
            '{"error_code": "UNAUTHENTICATED", "message": "the refresh token is invalid"}',
            "no cached token for this host",
            "no cached credentials for this host",
        ],
    )
    def test_only_confirmed_credential_errors_are_memoized(self, monkeypatch, stream, diagnostic):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[-1] == "--help":
                return subprocess.CompletedProcess(command, 0, "--timeout duration", "")
            output = {"stdout": "", "stderr": "", stream: diagnostic}
            return subprocess.CompletedProcess(command, 1, **output)

        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fake_run)

        for _ in range(3):
            with pytest.raises(RuntimeError, match="Databricks login"):
                get_databricks_token(WS, "p")

        assert sum(command[1:3] == ["auth", "token"] for command in calls) == 1
        assert sum(command[-1] == "--help" for command in calls) == 1

    @pytest.mark.parametrize(
        ("returncode", "stdout", "stderr"),
        [
            (1, "", "dial tcp: connection refused"),
            (1, "", "lookup host: no such host"),
            (1, "temporary VPN failure", ""),
            (1, "", ""),
            (1, "", '{"error_code": "UNAUTHENTICATED"}'),
            (0, "not JSON", ""),
            (0, "", ""),
            (0, '{"access_token": ""}', ""),
            (0, "[]", ""),
            (0, "null", ""),
        ],
        ids=[
            "network",
            "dns",
            "vpn-stdout",
            "unknown",
            "unclassified-auth-error",
            "malformed-json",
            "empty-output",
            "empty-token",
            "non-object-json",
            "null-json",
        ],
    )
    def test_transient_token_failure_recovers_on_the_next_call(
        self, monkeypatch, returncode, stdout, stderr
    ):
        token_calls = []

        def fake_run(command, **kwargs):
            if command[-1] == "--help":
                return subprocess.CompletedProcess(command, 0, "--timeout duration", "")
            token_calls.append(command)
            if len(token_calls) == 1:
                return subprocess.CompletedProcess(command, returncode, stdout, stderr)
            return subprocess.CompletedProcess(
                command, 0, '{"access_token": "recovered", "expires_in": 3600}', ""
            )

        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fake_run)

        with pytest.raises(RuntimeError, match="no access token") as exc_info:
            get_databricks_token(WS, "p")
        assert "Databricks login expired or invalid" not in str(exc_info.value)
        assert "auth logout" not in str(exc_info.value)
        assert "auth login" not in str(exc_info.value)
        assert get_databricks_token(WS, "p") == "recovered"
        assert get_databricks_token(WS, "p") == "recovered"
        assert len(token_calls) == 2

    def test_failed_help_does_not_advertise_no_browser(self, tmp_path, monkeypatch):
        env, log = self._logging_fake(
            tmp_path,
            "if sys.argv[1:] == ['auth', 'login', '--help']:\n"
            "    print('error: --no-browser is unavailable', file=sys.stderr)\n"
            "    sys.exit(1)\n"
            + self._STALE_TOKEN
            + "if '--no-browser' in sys.argv:\n"
            + "    print('unexpected reauth', file=sys.stderr)\n"
            + "    sys.exit(1)\n"
            + "sys.exit(2)",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError, match="Databricks login expired or invalid"):
            get_databricks_token(WS, "failed-help")

        calls = log.read_text().splitlines()
        assert calls.count("auth login --help") == 1
        assert not any("--no-browser" in call for call in calls)

    def test_failed_supported_reauth_does_not_refetch(self, tmp_path, monkeypatch):
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITH_NO_BROWSER
            + self._STALE_TOKEN
            + "if '--no-browser' in sys.argv:\n"
            + "    print('reauth rejected', file=sys.stderr)\n"
            + "    sys.exit(1)\n"
            + "sys.exit(2)",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError, match="Databricks login expired or invalid"):
            get_databricks_token(WS, "failed-reauth")

        calls = log.read_text().splitlines()
        assert sum("auth token" in call for call in calls) == 1
        assert calls.count("auth login --help") == 1
        assert sum("--no-browser" in call for call in calls) == 1

    def test_skips_no_browser_reauth_when_cli_lacks_the_flag(self, tmp_path, monkeypatch):
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER
            + "if '--no-browser' in sys.argv:\n"
            + "    print('Error: unknown flag: --no-browser', file=sys.stderr)\n"
            + "    sys.exit(1)\n"
            + "print(json.dumps({'access_token': ''}))\n",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError, match="no access token"):
            get_databricks_token(WS, "p1")
        with pytest.raises(RuntimeError, match="no access token"):
            get_databricks_token(WS, "p2")

        calls = log.read_text().splitlines()
        # One fetch per profile; the help probe runs once per process, not per profile.
        assert sum("auth token" in call for call in calls) == 2
        assert calls.count("auth login --help") == 1
        assert not any("--no-browser" in call for call in calls)

    def test_successful_token_is_memoized_and_force_refresh_bypasses_it(
        self, tmp_path, monkeypatch, metrics_recorder
    ):
        counter = tmp_path / "count"
        counter.write_text("0")
        env, log = self._logging_fake(
            tmp_path,
            f"counter = Path({str(counter)!r})\n"
            "n = int(counter.read_text()) + 1\n"
            "counter.write_text(str(n))\n"
            "print(json.dumps({'access_token': f'token-{n}', 'expires_in': 3600}))",
        )
        monkeypatch.setattr("os.environ", env)

        assert get_databricks_token(WS, "p") == "token-1"
        assert get_databricks_token(WS, "p") == "token-1"
        assert get_databricks_token(WS, "p", force_refresh=True) == "token-2"
        # The forced mint replaces the memo for later non-forced callers.
        assert get_databricks_token(WS, "p") == "token-2"
        # Profiles are memoized independently.
        assert get_databricks_token(WS, "other") == "token-3"

        calls = log.read_text().splitlines()
        assert len(calls) == 3
        assert "--force-refresh" in calls[1]

        labels = [
            attrs
            for _, attrs in metric_observations(
                metrics_recorder, metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS
            )
        ]
        assert [attrs["in_process_cache_hit"] for attrs in labels] == [
            False,
            True,
            False,
            True,
            False,
        ]
        assert {attrs["token_source"] for attrs in labels} == {"cli"}

    def test_untimed_fetch_duration_is_reported_once_by_timed_reuse(
        self, monkeypatch, metrics_recorder
    ):
        """An untimed caller's real fetch is reported by the first timed reuse as the cache
        miss with that fetch's duration; later reuses are plain cache hits."""
        db_mod.clear_databricks_token_cache()

        def fake_cli_run(cmd, **_kwargs):
            time.sleep(0.1)
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"access_token": "token", "expires_in": 3600}), ""
            )

        monkeypatch.setattr(db_mod, "run", fake_cli_run)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        try:
            assert fetch_databricks_token_untimed(WS, "spec") == "token"
            memoized = db_mod._memoized_token(db_mod._token_memo_key(WS, "spec"))
            assert memoized is not None and memoized.unreported_fetch_ms >= 100

            assert get_databricks_token(WS, "spec") == "token"
            assert get_databricks_token(WS, "spec") == "token"
        finally:
            db_mod.clear_databricks_token_cache()

        observations = metric_observations(
            metrics_recorder, metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS
        )
        assert len(observations) == 2
        [(miss_ms, miss_labels), (hit_ms, hit_labels)] = observations
        assert miss_labels["in_process_cache_hit"] is False
        assert miss_labels["token_source"] == "cli"
        assert miss_ms >= 100
        assert hit_labels["in_process_cache_hit"] is True
        assert "awaited_duration_ms" not in miss_labels
        assert "awaited_duration_ms" not in hit_labels

    def test_credential_failure_raises_login_required_and_transient_does_not(self, monkeypatch):
        """A CLI-identified credential failure raises the login-required error best-effort
        callers treat as an expected miss; unrecognized failures stay plain RuntimeErrors."""

        def cli_run(stderr):
            return lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 1, "", stderr)

        monkeypatch.setattr(db_mod, "run", cli_run("no cached credentials"))
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        with pytest.raises(db_mod.DatabricksLoginRequiredError, match="auth login"):
            fetch_databricks_token_untimed(WS, "spec")

        monkeypatch.setattr(db_mod, "run", cli_run("connection reset by peer"))
        with pytest.raises(RuntimeError, match="network connectivity") as excinfo:
            fetch_databricks_token_untimed(WS, "spec")
        assert not isinstance(excinfo.value, db_mod.DatabricksLoginRequiredError)

    def test_memoized_failure_raises_login_required_for_the_speculation(self, monkeypatch):
        """An untimed fetch reuse of an earlier fetch's memoized credential failure raises
        the login-required error, so the speculation's join treats it as an expected miss
        instead of reporting a hard token-fetch failure."""

        def failing_cli_run(cmd, **_kwargs):
            return subprocess.CompletedProcess(cmd, 1, "", "no cached credentials")

        monkeypatch.setattr(db_mod, "run", failing_cli_run)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        with pytest.raises(db_mod.DatabricksLoginRequiredError, match="auth login"):
            get_databricks_token(WS, "spec")

        with pytest.raises(db_mod.DatabricksLoginRequiredError, match="auth login"):
            fetch_databricks_token_untimed(WS, "spec")

    @pytest.mark.parametrize(
        ("diagnostic", "reason", "prefix"),
        [
            ("invalid_grant", "expired", "Databricks login expired or invalid"),
            ("Refresh token is invalid", "expired", "Databricks login expired or invalid"),
            ("no cached credentials", "missing", "No cached Databricks login"),
            ("cached token has no refresh token", "missing", "No cached Databricks login"),
            ("not configured for this host", "missing", "No cached Databricks login"),
            (
                "no cached credentials; invalid_grant",
                "expired",
                "Databricks login expired or invalid",
            ),
        ],
    )
    def test_login_failure_reason_survives_memo(self, monkeypatch, diagnostic, reason, prefix):
        calls = []

        def fake_run(command, **kwargs):
            calls.append(command)
            if command[-1] == "--help":
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 1, "", diagnostic)

        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fake_run)
        messages = []
        for _ in range(2):
            with pytest.raises(db_mod.DatabricksLoginRequiredError) as error:
                get_databricks_token(WS, "p")
            exc = error.value
            messages.append(str(exc))
            assert exc.reason == reason
            assert str(exc).startswith(f"{prefix} for {WS}.")
            assert str(exc).count("databricks auth login") == 1
            assert f"databricks auth login --host {WS} --profile p" in str(exc)
            assert "databricks auth logout" not in str(exc)
            assert metrics.error_code(exc) == "authentication_failed"
        assert messages[0] == messages[1]
        assert sum(c[1:3] == ["auth", "token"] for c in calls) == 1

    def test_concurrent_same_key_misses_are_single_flight(self, monkeypatch):
        fetch_started = threading.Event()
        release_fetch = threading.Event()
        barrier = threading.Barrier(2)
        calls = []
        results = {}
        errors = []
        calls_lock = threading.Lock()
        results_lock = threading.Lock()
        lock_requests_lock = threading.Lock()
        second_lock_requested = threading.Event()
        lock_requests = 0
        target_key = db_mod._token_memo_key(WS, "same-profile")
        original_inflight_lock = db_mod._token_inflight_lock

        def fake_run(command, **kwargs):
            with calls_lock:
                calls.append(command)
            fetch_started.set()
            release_fetch.wait(timeout=2)
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"access_token": "shared", "expires_in": 3600}), ""
            )

        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fake_run)

        def observe_inflight_lock(key):
            nonlocal lock_requests
            lock = original_inflight_lock(key)
            if key == target_key:
                with lock_requests_lock:
                    lock_requests += 1
                    if lock_requests == 2:
                        second_lock_requested.set()
            return lock

        monkeypatch.setattr(db_mod, "_token_inflight_lock", observe_inflight_lock)

        def worker(name, operation):
            try:
                barrier.wait(timeout=2)
                value = operation()
                with results_lock:
                    results[name] = value
            except BaseException as exc:  # pragma: no cover - surfaced below
                with results_lock:
                    errors.append(exc)

        threads = [
            threading.Thread(
                target=worker,
                args=("get", lambda: get_databricks_token(WS, "same-profile")),
            ),
            threading.Thread(
                target=worker,
                args=("has_valid", lambda: db_mod.has_valid_databricks_auth(WS, "same-profile")),
            ),
        ]
        started_threads = []
        fetch_seen = False
        second_lock_seen = False
        try:
            for thread in threads:
                thread.start()
                started_threads.append(thread)
            fetch_seen = fetch_started.wait(timeout=2)
            second_lock_seen = second_lock_requested.wait(timeout=2)
        finally:
            release_fetch.set()
            for thread in started_threads:
                thread.join(timeout=2)

        assert fetch_seen
        assert second_lock_seen
        assert all(not thread.is_alive() for thread in threads)
        assert errors == []
        assert results == {"get": "shared", "has_valid": True}
        with calls_lock:
            assert len(calls) == 1

    def test_waiting_failed_caller_cannot_shadow_successful_memo(self, monkeypatch):
        fetch_started = threading.Event()
        release_first_fetch = threading.Event()
        success_stored = threading.Event()
        calls = []
        results = []
        errors = []
        calls_lock = threading.Lock()
        results_lock = threading.Lock()
        original_remember = db_mod._remember_token
        lock_requests_lock = threading.Lock()
        second_lock_requested = threading.Event()
        lock_requests = 0
        target_key = db_mod._token_memo_key(WS, "race-profile")
        original_inflight_lock = db_mod._token_inflight_lock

        def fake_run(command, **kwargs):
            with calls_lock:
                call_number = len(calls) + 1
                calls.append(command)
            if call_number == 1:
                fetch_started.set()
                release_first_fetch.wait(timeout=2)
                return subprocess.CompletedProcess(
                    command, 0, json.dumps({"access_token": "winner", "expires_in": 3600}), ""
                )
            success_stored.wait(timeout=2)
            return subprocess.CompletedProcess(command, 1, "invalid refresh token", "")

        def remember_token(*args, **kwargs):
            result = original_remember(*args, **kwargs)
            if args[1] == "winner":
                success_stored.set()
            return result

        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fake_run)
        monkeypatch.setattr(db_mod, "_remember_token", remember_token)

        def observe_inflight_lock(key):
            nonlocal lock_requests
            lock = original_inflight_lock(key)
            if key == target_key:
                with lock_requests_lock:
                    lock_requests += 1
                    if lock_requests == 2:
                        second_lock_requested.set()
            return lock

        monkeypatch.setattr(db_mod, "_token_inflight_lock", observe_inflight_lock)

        def first_worker():
            try:
                assert get_databricks_token(WS, "race-profile") == "winner"
                with results_lock:
                    results.append("first")
            except BaseException as exc:  # pragma: no cover - surfaced below
                with results_lock:
                    errors.append(exc)

        def second_worker():
            try:
                assert get_databricks_token(WS, "race-profile") == "winner"
                with results_lock:
                    results.append("second")
            except BaseException as exc:  # pragma: no cover - surfaced below
                with results_lock:
                    errors.append(exc)

        first = threading.Thread(target=first_worker)
        second = threading.Thread(target=second_worker)
        started_threads = []
        fetch_seen = False
        second_lock_seen = False
        try:
            first.start()
            started_threads.append(first)
            fetch_seen = fetch_started.wait(timeout=2)
            second.start()
            started_threads.append(second)
            second_lock_seen = second_lock_requested.wait(timeout=2)
        finally:
            release_first_fetch.set()
            for thread in started_threads:
                thread.join(timeout=2)

        assert fetch_seen
        assert second_lock_seen
        assert all(not thread.is_alive() for thread in (first, second))
        assert errors == []
        assert sorted(results) == ["first", "second"]
        with calls_lock:
            assert len(calls) == 1

    def test_inflight_fetch_cannot_restore_cache_after_login_clear(self, monkeypatch):
        fetch_started = threading.Event()
        release_fetch = threading.Event()
        calls = []
        calls_lock = threading.Lock()
        result = []
        errors = []

        def fake_run(command, **kwargs):
            with calls_lock:
                calls.append(command)
                call_number = len(calls)
            if call_number == 1:
                fetch_started.set()
                release_fetch.wait(timeout=2)
                token = "old-inflight"
            else:
                token = "fresh-after-login"
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"access_token": token, "expires_in": 3600}), ""
            )

        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fake_run)

        def worker():
            try:
                result.append(get_databricks_token(WS, "login-profile"))
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        assert fetch_started.wait(timeout=2)
        db_mod.clear_databricks_token_cache()
        release_fetch.set()
        thread.join(timeout=2)

        assert not thread.is_alive()
        assert errors == []
        assert result == ["old-inflight"]
        assert get_databricks_token(WS, "login-profile") == "fresh-after-login"
        assert len(calls) == 2

    def test_supported_reauth_timeout_is_transient_across_retries(self, monkeypatch):
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs.get("timeout")))
            if command[-1] == "--help":
                return subprocess.CompletedProcess(command, 0, "--no-browser", "")
            if "--no-browser" in command:
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            return subprocess.CompletedProcess(command, 0, '{"access_token": ""}', "")

        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fake_run)

        for _ in range(2):
            with pytest.raises(RuntimeError, match="no access token"):
                get_databricks_token(WS, "timeout-profile")

        assert [timeout for _, timeout in calls] == [15, 10, 30, 15, 30]
        assert sum("auth token" in " ".join(command) for command, _ in calls) == 2
        assert sum("--no-browser" in command for command, _ in calls) == 2

    def test_failed_force_refresh_retains_a_still_valid_success(self, tmp_path, monkeypatch):
        counter = tmp_path / "count"
        counter.write_text("0")
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER
            + f"counter = Path({str(counter)!r})\n"
            + "n = int(counter.read_text()) + 1\n"
            + "counter.write_text(str(n))\n"
            + "if n == 1:\n"
            + "    print(json.dumps({'access_token': 'old', 'expires_in': 3600}))\n"
            + "else:\n"
            + "    print('refresh failed', file=sys.stderr)\n"
            + "    sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)

        assert get_databricks_token(WS, "p") == "old"
        with pytest.raises(RuntimeError, match="no access token"):
            get_databricks_token(WS, "p", force_refresh=True)
        assert get_databricks_token(WS, "p") == "old"

        calls = log.read_text().splitlines()
        assert sum("auth token" in call for call in calls) == 2
        assert calls.count("auth login --help") == 1

    def test_skipped_reauth_failure_is_not_memoized(self, tmp_path, monkeypatch):
        """The speculative non-reauth fetch must not poison configure's own fetch: a
        non-transient failure it memoizes would skip configure's auth login --no-browser."""
        flag = tmp_path / "reauthed"
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITH_NO_BROWSER
            + "if '--no-browser' in sys.argv[1:]:\n"
            + f"    Path({str(flag)!r}).write_text('')\n"
            + f"if Path({str(flag)!r}).exists():\n"
            + "    print(json.dumps({'access_token': 'after-reauth'}))\n"
            + "else:\n"
            + "    print('no cached credentials', file=sys.stderr)\n"
            + "    sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError, match="No cached Databricks login"):
            fetch_databricks_token_untimed(WS)

        # The skipped re-auth made no `auth login` call at all — not even the --help probe.
        calls_after_first_fetch = log.read_text().splitlines()
        assert calls_after_first_fetch
        assert not any("auth login" in call for call in calls_after_first_fetch)

        # The default fetch still attempts the non-interactive re-auth (`auth login
        # --no-browser`) instead of raising the memoized failure, and it repairs the cache.
        assert get_databricks_token(WS) == "after-reauth"
        assert (
            sum(
                "auth login" in call and "--no-browser" in call
                for call in log.read_text().splitlines()
            )
            >= 1
        )

    def test_force_refresh_retries_a_memoized_failure(self, tmp_path, monkeypatch):
        flag = tmp_path / "logged-in"
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER
            + f"if Path({str(flag)!r}).exists():\n"
            + "    print(json.dumps({'access_token': 'fresh'}))\n"
            + "else:\n"
            + "    print('invalid refresh token', file=sys.stderr)\n"
            + "    sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError):
            get_databricks_token(WS, "p")
        flag.write_text("")
        with pytest.raises(RuntimeError):
            get_databricks_token(WS, "p")
        assert get_databricks_token(WS, "p", force_refresh=True) == "fresh"
        assert sum("auth token" in call for call in log.read_text().splitlines()) == 2

    def test_forced_near_expiry_token_evicts_an_older_memo(self, tmp_path, monkeypatch):
        counter = tmp_path / "count"
        counter.write_text("0")
        env, log = self._logging_fake(
            tmp_path,
            f"counter = Path({str(counter)!r})\n"
            "n = int(counter.read_text()) + 1\n"
            "counter.write_text(str(n))\n"
            "payload = {\n"
            "    1: {'access_token': 'old', 'expires_in': 3600},\n"
            "    2: {'access_token': 'near', 'expires_in': 120},\n"
            "}.get(n, {'access_token': 'next', 'expires_in': 3600})\n"
            "print(json.dumps(payload))",
        )
        monkeypatch.setattr("os.environ", env)

        assert get_databricks_token(WS, "p") == "old"
        assert get_databricks_token(WS, "p", force_refresh=True) == "near"
        assert get_databricks_token(WS, "p") == "next"
        assert sum("auth token" in call for call in log.read_text().splitlines()) == 3

    @pytest.mark.parametrize(
        "payload",
        [
            {"access_token": "t", "expires_in": 120},
            {"access_token": "t", "expiry": "2000-01-01T00:00:00.123456789Z"},
        ],
        ids=["expires_in-within-margin", "expiry-in-the-past"],
    )
    def test_token_near_expiry_is_not_memoized(self, tmp_path, monkeypatch, payload):
        env, log = self._logging_fake(tmp_path, f"print({json.dumps(payload)!r})")
        monkeypatch.setattr("os.environ", env)

        assert get_databricks_token(WS, "p") == "t"
        assert get_databricks_token(WS, "p") == "t"
        assert len(log.read_text().splitlines()) == 2

    @pytest.mark.parametrize("expired_clock", ["monotonic", "wall"])
    def test_token_without_expiry_memo_expires_after_default_ttl(
        self, tmp_path, monkeypatch, expired_clock
    ):
        now = {"monotonic": 1000.0, "wall": 1_000_000_000.0}
        monkeypatch.setattr(db_mod.time, "monotonic", lambda: now["monotonic"])
        monkeypatch.setattr(db_mod.time, "time", lambda: now["wall"])
        counter = tmp_path / "count"
        counter.write_text("0")
        env, log = self._logging_fake(
            tmp_path,
            f"counter = Path({str(counter)!r})\n"
            "n = int(counter.read_text()) + 1\n"
            "counter.write_text(str(n))\n"
            "print(json.dumps({'access_token': f'token-{n}'}))",
        )
        monkeypatch.setattr("os.environ", env)

        assert get_databricks_token(WS, "p") == "token-1"
        assert get_databricks_token(WS, "p") == "token-1"
        now[expired_clock] += db_mod._TOKEN_MEMO_DEFAULT_TTL_S
        assert get_databricks_token(WS, "p") == "token-2"
        assert sum("auth token" in call for call in log.read_text().splitlines()) == 2

    @pytest.mark.parametrize("expired_clock", ["monotonic", "wall"])
    @pytest.mark.parametrize(
        "expiry_fields",
        [
            {"expires_in": 3600},
            {"expiry": "2001-09-09T02:46:40Z"},
            {"expires_in": 86400, "expiry": "2001-09-09T02:46:40Z"},
        ],
        ids=["relative-expiry", "absolute-expiry", "earliest-expiry"],
    )
    def test_token_memo_expires_when_either_clock_reaches_the_deadline(
        self, tmp_path, monkeypatch, expired_clock, expiry_fields
    ):
        now = {"monotonic": 1000.0, "wall": 1_000_000_000.0}
        monkeypatch.setattr(db_mod.time, "monotonic", lambda: now["monotonic"])
        monkeypatch.setattr(db_mod.time, "time", lambda: now["wall"])
        payload = {"access_token": "t", **expiry_fields}
        env, log = self._logging_fake(tmp_path, f"print({json.dumps(payload)!r})")
        monkeypatch.setattr("os.environ", env)

        assert get_databricks_token(WS, "p") == "t"
        now[expired_clock] += 3600 - db_mod._TOKEN_MEMO_EXPIRY_MARGIN_S - 1
        assert get_databricks_token(WS, "p") == "t"
        assert len(log.read_text().splitlines()) == 1
        # Simulate suspend with a frozen monotonic clock, or a wall clock moved
        # backwards while monotonic time still bounds the memo's lifetime.
        if expired_clock == "monotonic":
            now["wall"] -= 3600
        now[expired_clock] += 1
        assert get_databricks_token(WS, "p") == "t"
        assert len(log.read_text().splitlines()) == 2

    def test_parses_cli_expiry_timestamp(self, monkeypatch):
        monkeypatch.setattr(db_mod.time, "time", lambda: 1_000_000_000.0)
        # 2001-09-09T01:46:40Z is epoch 1_000_000_000; the CLI emits nanoseconds.
        assert db_mod._token_lifetime_s({"expiry": "2001-09-09T02:46:40.925704274Z"}) == (
            pytest.approx(3600.925704)
        )
        assert db_mod._token_lifetime_s({"expires_in": 86400, "expiry": "bogus"}) == 86400
        assert db_mod._token_lifetime_s(
            {"expires_in": 86400, "expiry": "2001-09-09T01:56:40Z"}
        ) == pytest.approx(600)
        assert db_mod._token_lifetime_s({"expiry": "bogus"}) is None
        assert db_mod._token_lifetime_s({}) is None

    def test_lock_contention_failure_is_not_memoized(self, tmp_path, monkeypatch):
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER
            + "print('Error: cache update: exit status 45', file=sys.stderr)\n"
            + "sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)
        monkeypatch.setattr(db_mod.time, "sleep", lambda _s: None)

        for _ in range(2):
            with pytest.raises(RuntimeError):
                get_databricks_token(WS, "p")
        calls = log.read_text().splitlines()
        assert sum("auth token" in call for call in calls) == 2 * db_mod._TOKEN_FETCH_MAX_ATTEMPTS

    @pytest.mark.parametrize("expired_clock", ["monotonic", "wall"])
    def test_memoized_failure_expires(self, tmp_path, monkeypatch, expired_clock):
        now = {"monotonic": 1000.0, "wall": 1_000_000_000.0}
        monkeypatch.setattr(db_mod.time, "monotonic", lambda: now["monotonic"])
        monkeypatch.setattr(db_mod.time, "time", lambda: now["wall"])
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER + self._STALE_TOKEN + "sys.exit(2)",
        )
        monkeypatch.setattr("os.environ", env)

        for _ in range(2):
            with pytest.raises(RuntimeError):
                get_databricks_token(WS, "p")
        assert sum("auth token" in call for call in log.read_text().splitlines()) == 1
        now[expired_clock] += db_mod._TOKEN_MEMO_FAILURE_TTL_S
        with pytest.raises(RuntimeError):
            get_databricks_token(WS, "p")
        assert sum("auth token" in call for call in log.read_text().splitlines()) == 2

    def test_has_valid_auth_shares_the_memo_but_not_its_failures(self, tmp_path, monkeypatch):
        flag = tmp_path / "logged-in"
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER
            + f"if Path({str(flag)!r}).exists():\n"
            + "    print(json.dumps({'access_token': 'ok', 'expires_in': 3600}))\n"
            + "else:\n"
            + "    print('invalid refresh token', file=sys.stderr)\n"
            + "    sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError):
            get_databricks_token(WS, "p")
        assert db_mod._memoized_token(db_mod._token_memo_key(WS, "p")) is not None
        flag.write_text("")
        # A memoized failure must not suppress the real check that decides on login.
        assert db_mod.has_valid_databricks_auth(WS, "p")
        assert get_databricks_token(WS, "p") == "ok"
        assert db_mod.has_valid_databricks_auth(WS, "p")
        assert sum("auth token" in call for call in log.read_text().splitlines()) == 2

    def test_interactive_login_clears_memoized_failure(self, tmp_path, monkeypatch):
        flag = tmp_path / "logged-in"
        env, log = self._logging_fake(
            tmp_path,
            self._HELP_WITHOUT_NO_BROWSER
            + "if sys.argv[1:3] == ['auth', 'login'] and '--host' in sys.argv:\n"
            + f"    Path({str(flag)!r}).write_text('')\n"
            + "    sys.exit(0)\n"
            + f"if Path({str(flag)!r}).exists():\n"
            + "    print(json.dumps({'access_token': 'after-login'}))\n"
            + "else:\n"
            + "    print('invalid refresh token', file=sys.stderr)\n"
            + "    sys.exit(1)",
        )
        monkeypatch.setattr("os.environ", env)

        with pytest.raises(RuntimeError):
            get_databricks_token(WS, "p")
        db_mod.run_databricks_login(WS, "p")
        assert get_databricks_token(WS, "p") == "after-login"

    def test_custom_oauth_cli_login_clears_shared_token_memo(self, monkeypatch, metrics_recorder):
        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        config = {
            "client_id": "custom-client",
            "redirect_url": "http://localhost:8020/callback",
            "scopes": ["offline_access", "all-apis"],
            "profile": "custom-profile",
        }
        db_mod._remember_token((WS, "custom-profile"), "stale", 3600)
        login_calls = []
        token_calls = []

        monkeypatch.setattr(custom_oauth_mod, "ensure_databricks_cli_version", lambda *_: None)
        monkeypatch.setattr(custom_oauth_mod, "has_valid_databricks_auth", lambda *_: False)
        monkeypatch.setattr(custom_oauth_mod, "databricks_cli_path", lambda: "databricks")

        def login_run(command, **kwargs):
            login_calls.append(command)
            return subprocess.CompletedProcess(command, 0, "", "")

        monkeypatch.setattr(custom_oauth_mod, "run", login_run)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")

        def token_run(command, **kwargs):
            token_calls.append(command)
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"access_token": "fresh", "expires_in": 3600}), ""
            )

        monkeypatch.setattr(db_mod, "run", token_run)

        assert custom_oauth_mod.ensure_custom_oauth_cli_token(WS, config) == "fresh"
        assert len(login_calls) == 1
        assert len(token_calls) == 1

        [(_, login_labels)] = metric_observations(
            metrics_recorder, metrics.DATABRICKS_LOGIN_DURATION_MS
        )
        assert login_labels["login_method"] == "cli"
        [(_, token_labels)] = metric_observations(
            metrics_recorder, metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS
        )
        assert token_labels["token_source"] == "cli"
        assert token_labels["in_process_cache_hit"] is False

    @pytest.mark.parametrize(("workspace_id", "login_host"), [("111", f"{WS}?w=111"), (None, WS)])
    def test_custom_oauth_cli_login_selects_the_workspace(
        self, monkeypatch, workspace_id, login_host
    ):
        config = {
            "client_id": "custom-client",
            "redirect_url": "http://localhost:8020/callback",
            "scopes": ["all-apis"],
        }
        login_calls = []
        monkeypatch.setattr(custom_oauth_mod, "ensure_databricks_cli_version", lambda *_: None)
        monkeypatch.setattr(custom_oauth_mod, "external_bearer_configured", lambda: False)
        monkeypatch.setattr(custom_oauth_mod, "has_valid_databricks_auth", lambda *_: False)
        monkeypatch.setattr(custom_oauth_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(
            custom_oauth_mod, "run", lambda command, **kwargs: login_calls.append(command)
        )
        monkeypatch.setattr(custom_oauth_mod, "get_databricks_token", lambda *_: "token")

        custom_oauth_mod.ensure_custom_oauth_cli_token(WS, config, workspace_id)

        command = login_calls[0]
        assert command[command.index("--host") + 1] == login_host

    def test_saved_custom_oauth_profile_records_the_workspace(self, tmp_path, monkeypatch):
        cfg = tmp_path / "databrickscfg"
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
        db_mod.save_databricks_cli_oauth_profile(WS, "ug-oauth", "client", workspace_id="111")
        db_mod.save_databricks_cli_oauth_profile(WS, "plain", "client")
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(cfg)
        assert parser["ug-oauth"]["workspace_id"] == "111"
        assert "workspace_id" not in parser["plain"]


class TestGetDatabricksProfiles:
    def _patched_run(self, monkeypatch, payload: dict, returncode: int = 0) -> None:
        def fake_run(args, **kwargs):
            return subprocess.CompletedProcess(args, returncode, stdout=json.dumps(payload))

        monkeypatch.setattr(db_mod, "run", fake_run)

    def test_keeps_duplicate_hosts_as_separate_entries(self, monkeypatch):
        self._patched_run(
            monkeypatch,
            {
                "profiles": [
                    {"host": WS, "name": "first", "auth_type": "databricks-cli"},
                    {"host": WS, "name": "second", "auth_type": "databricks-cli"},
                    {
                        "host": "https://other.databricks.com",
                        "name": "third",
                        "auth_type": "databricks-cli",
                    },
                ]
            },
        )
        profiles = get_databricks_profiles()
        assert profiles == [
            (WS, "first"),
            (WS, "second"),
            ("https://other.databricks.com", "third"),
        ]

    def test_skips_pat_profiles(self, monkeypatch):
        self._patched_run(
            monkeypatch,
            {
                "profiles": [
                    {"host": WS, "name": "oauth", "auth_type": "databricks-cli"},
                    {"host": WS, "name": "tokenized", "auth_type": "pat"},
                ]
            },
        )
        assert get_databricks_profiles() == [(WS, "oauth")]

    def test_strips_trailing_slash_on_host(self, monkeypatch):
        self._patched_run(
            monkeypatch,
            {
                "profiles": [
                    {"host": f"{WS}/", "name": "p", "auth_type": "databricks-cli"},
                ]
            },
        )
        assert get_databricks_profiles() == [(WS, "p")]

    def test_returns_empty_on_non_zero_exit(self, monkeypatch):
        self._patched_run(monkeypatch, {"profiles": []}, returncode=1)
        assert get_databricks_profiles() == []

    @pytest.mark.parametrize("failure", ["exit", "timeout", "json", "shape"])
    def test_strict_lookup_does_not_treat_failure_as_a_new_profile(self, monkeypatch, failure):
        def fail(args, **kwargs):
            if failure == "timeout":
                raise subprocess.TimeoutExpired(args, 20)
            return subprocess.CompletedProcess(
                args,
                1 if failure == "exit" else 0,
                stdout="invalid" if failure == "json" else "{}",
            )

        monkeypatch.setattr(db_mod, "run", fail)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        with pytest.raises(RuntimeError, match="Could not read Databricks profiles"):
            db_mod.list_profile_entries(strict=True)

    @pytest.mark.parametrize("profiles", [[], None])
    def test_strict_lookup_accepts_an_empty_profile_list(self, monkeypatch, profiles):
        self._patched_run(monkeypatch, {"profiles": profiles})
        assert db_mod.list_profile_entries(strict=True) == []

    def test_lists_metadata_without_validating_other_workspaces(self, monkeypatch):
        entries = [
            {"name": "mine", "host": WS, "auth_type": "databricks-cli", "valid": False},
            {
                "name": "unreachable",
                "host": "https://unreachable.example.com",
                "auth_type": "databricks-cli",
                "valid": False,
            },
            {"name": "pat", "host": WS, "auth_type": "pat", "valid": False},
        ]
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            # Without this flag the CLI authenticates against every profile's host,
            # even though ug only needs local metadata for selection and PAT filtering.
            assert "--skip-validate" in args
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"profiles": entries}))

        monkeypatch.setattr(db_mod, "run", fake_run)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")

        assert get_databricks_profiles() == [
            (WS, "mine"),
            ("https://unreachable.example.com", "unreachable"),
        ]
        assert db_mod.profile_auth_type("pat") == "pat"
        assert all(args[:3] == ["databricks", "auth", "profiles"] for args in calls)

    @pytest.mark.parametrize("missing_auth_type", [None, ""])
    def test_infers_implicit_pat_locally_without_default_inheritance(
        self, monkeypatch, tmp_path, missing_auth_type
    ):
        config = tmp_path / "databrickscfg"
        config.write_text(
            f"[DEFAULT]\nhost = {WS}\ntoken = default-pat\n"
            f"[implicit-pat]\nhost = {WS}\ntoken = named-pat\n"
            f"[implicit-oauth]\nhost = {WS}\n"
            f"[explicit-oauth]\nhost = {WS}\nauth_type = databricks-cli\ntoken = stale-pat\n"
        )
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(config))
        entries = [
            {"name": name, "host": WS, "auth_type": missing_auth_type, "valid": False}
            for name in ("DEFAULT", "implicit-pat", "implicit-oauth")
        ]
        entries.append({"name": "explicit-oauth", "host": WS, "auth_type": "databricks-cli"})
        self._patched_run(monkeypatch, {"profiles": entries})

        assert get_databricks_profiles() == [(WS, "implicit-oauth"), (WS, "explicit-oauth")]
        assert db_mod.resolve_pat_token("implicit-pat") == "named-pat"
        assert db_mod.resolve_pat_token("DEFAULT") == "default-pat"
        assert db_mod.resolve_pat_token("explicit-oauth") is None

    @pytest.mark.parametrize("contents", [b"[malformed", b"# invalid comment: \xff\n"])
    def test_optional_local_inference_failure_keeps_cli_metadata(
        self, monkeypatch, tmp_path, contents
    ):
        config = tmp_path / "databrickscfg"
        config.write_bytes(contents)
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(config))
        self._patched_run(monkeypatch, {"profiles": [{"name": "mine", "host": WS}]})

        assert get_databricks_profiles() == [(WS, "mine")]

    @pytest.mark.parametrize("authenticated", [True, False])
    def test_unvalidated_metadata_still_checks_selected_profile(self, monkeypatch, authenticated):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if args[1:3] == ["auth", "profiles"]:
                payload = {
                    "profiles": [
                        {"name": "mine", "host": WS, "auth_type": "databricks-cli", "valid": False},
                        {"name": "other", "host": "https://other.example.com", "valid": False},
                    ]
                }
                return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload))
            assert args[1:3] == ["auth", "token"]
            assert args[args.index("--host") + 1] == WS
            assert args[args.index("--profile") + 1] == "mine"
            payload = {"access_token": "selected-workspace-token"} if authenticated else {}
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload))

        monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
        monkeypatch.delenv("DATABRICKS_BEARER_COMMAND", raising=False)
        monkeypatch.setattr(db_mod, "run", fake_run)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "_log_auth_diagnostics", lambda: None)

        assert db_mod.check_databricks_auth(WS) is authenticated
        assert [args[1:3] for args in calls] == [["auth", "profiles"], ["auth", "token"]]


class TestListDatabricksApps:
    @pytest.fixture(autouse=True)
    def _fixed_databricks_cli_path(self, monkeypatch):
        # These tests assert on argv shape; pin the resolved binary to the bare
        # name so they don't depend on (or trigger) real PATH discovery.
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")

    def test_lists_apps_with_workspace_env(self, monkeypatch):
        calls: list[dict] = []

        def fake_run(args, **kwargs):
            calls.append({"args": args, "kwargs": kwargs})
            payload = [
                {
                    "name": "my-app",
                    "url": "https://my-app.example.databricksapps.com",
                }
            ]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps(payload))

        monkeypatch.setattr(db_mod, "run", fake_run)

        assert list_databricks_apps(WS) == [
            {
                "name": "my-app",
                "url": "https://my-app.example.databricksapps.com",
            }
        ]
        assert calls[0]["args"] == [
            "databricks",
            "apps",
            "list",
            "--limit",
            "1000",
            "--output",
            "json",
        ]
        assert calls[0]["kwargs"]["env"]["DATABRICKS_HOST"] == WS

    def test_passes_profile_when_provided(self, monkeypatch):
        calls: list[list[str]] = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([]))

        monkeypatch.setattr(db_mod, "run", fake_run)

        list_databricks_apps(WS, "my-profile")

        assert "--profile" in calls[0]
        assert calls[0][calls[0].index("--profile") + 1] == "my-profile"

    def test_accepts_object_wrapped_apps(self, monkeypatch):
        def fake_run(args, **kwargs):
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps({"apps": [{"name": "my-app", "url": "https://example.com"}]}),
            )

        monkeypatch.setattr(db_mod, "run", fake_run)

        assert list_databricks_apps(WS) == [{"name": "my-app", "url": "https://example.com"}]

    def test_raises_on_invalid_json(self, monkeypatch):
        def fake_run(args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout="not-json")

        monkeypatch.setattr(db_mod, "run", fake_run)

        with pytest.raises(RuntimeError, match="invalid JSON"):
            list_databricks_apps(WS)

    def test_permission_failure_raises_permission_denied_error(self, monkeypatch):
        def fake_run(args, **kwargs):
            raise subprocess.CalledProcessError(
                1, "databricks", stderr="Error: permission denied on apps"
            )

        monkeypatch.setattr(db_mod, "run", fake_run)

        with pytest.raises(db_mod.PermissionDeniedError):
            list_databricks_apps(WS)

    def test_non_permission_cli_failure_stays_generic_runtime_error(self, monkeypatch):
        def fake_run(args, **kwargs):
            raise subprocess.CalledProcessError(1, "databricks", stderr="Error: connection reset")

        monkeypatch.setattr(db_mod, "run", fake_run)

        with pytest.raises(RuntimeError) as exc:
            list_databricks_apps(WS)
        assert not isinstance(exc.value, db_mod.PermissionDeniedError)


class TestProbeUnityGatewayCapabilities:
    def test_probe_preserves_workspace_scheme_and_port(self, monkeypatch):
        calls = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return {"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        db_mod.probe_unity_gateway_capabilities("http://127.0.0.1:54321", "fake-token")

        assert calls == ["http://127.0.0.1:54321/api/2.1/unity-catalog/model-services?page_size=50"]

    def test_model_service_resource_returns_success(self, monkeypatch):
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return {"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        model_service_probe = db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert model_service_probe == db_mod.GatewayProbe(
            True, "reachable, accessible model service returned", True
        )
        assert calls == [
            f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50",
        ]

    def test_empty_first_page_follows_cursor_to_accessible_model_service(self, monkeypatch):
        calls: list[str] = []
        responses = iter(
            [
                ({"next_page_token": "cursor-1"}, None),
                ({"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None),
            ]
        )

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return next(responses)

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        model_service_probe = db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert model_service_probe == db_mod.GatewayProbe(
            True, "reachable, accessible model service returned", True
        )
        assert calls == [
            f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50",
            f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"
            "&page_token=cursor-1",
        ]

    def test_empty_pages_exhaust_cursor_before_reporting_no_model_service(self, monkeypatch):
        calls: list[str] = []
        responses = iter(
            [
                ({"next_page_token": "cursor-1"}, None),
                ({"model_services": []}, None),
            ]
        )

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return next(responses)

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        model_service_probe = db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert model_service_probe == db_mod.GatewayProbe(
            True,
            "reachable, no accessible model services returned; check USE CATALOG on system, and "
            "USE SCHEMA and EXECUTE on system.ai",
        )
        assert calls == [
            f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50",
            f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"
            "&page_token=cursor-1",
        ]

    def test_empty_model_service_response_includes_permission_hint(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: ({}, None),
        )

        model_service_probe = db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert model_service_probe == db_mod.GatewayProbe(
            True,
            "reachable, no accessible model services returned; check USE CATALOG on system, and "
            "USE SCHEMA and EXECUTE on system.ai",
        )

    def test_model_service_unavailable_raises(self, monkeypatch):
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return None, "HTTP 404: model services unavailable"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError, match="not enabled") as excinfo:
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        message = str(excinfo.value)
        assert "HTTP 404: model services unavailable" in message
        # surfaced errors must stay free of internal version vocabulary
        assert "v2" not in message.lower()
        assert "v3" not in message.lower()
        assert "legacy" not in message.lower()
        assert calls == [f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"]

    def test_non_404_non_transient_failure_does_not_claim_not_enabled(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: (None, "HTTP 400 Bad Request: malformed"),
        )

        with pytest.raises(RuntimeError, match="Could not verify") as excinfo:
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        message = str(excinfo.value)
        assert "HTTP 400 Bad Request: malformed" in message
        assert "not enabled" not in message
        assert "transient" not in message

    def test_successful_probe_is_memoized_per_workspace_and_failures_are_not(self, monkeypatch):
        calls: list[str] = []
        outcomes = iter(
            [
                (None, "HTTP 400 Bad Request: malformed"),
                ({"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None),
            ]
        )

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return next(outcomes)

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")
        first = db_mod.probe_unity_gateway_capabilities(WS, "fake-token")
        second = db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert first.resource_available
        assert second == first
        assert len(calls) == 2

    def test_probe_cache_is_keyed_by_token_and_skips_empty_listings(self, monkeypatch):
        calls: list[str] = []
        outcomes = iter(
            [
                ({"model_services": []}, None),
                ({"model_services": []}, None),
                ({"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None),
                ({"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None),
            ]
        )

        def fake_get(url, token, **kwargs):
            calls.append(token)
            return next(outcomes)

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        assert not db_mod.probe_unity_gateway_capabilities(WS, "token-a").resource_available
        assert not db_mod.probe_unity_gateway_capabilities(WS, "token-a").resource_available
        assert db_mod.probe_unity_gateway_capabilities(WS, "token-a").resource_available
        assert db_mod.probe_unity_gateway_capabilities(WS, "token-a").resource_available
        assert db_mod.probe_unity_gateway_capabilities(WS, "token-b").resource_available

        assert calls == ["token-a", "token-a", "token-a", "token-b"]

    def test_model_service_auth_failure_raises(self, monkeypatch):
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return None, "HTTP 401: Unauthorized"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError, match="rejected"):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert calls == [f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"]

    def test_missing_scope_403_routes_to_reauth_not_grants(self, monkeypatch):
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return None, (
                "HTTP 403 Forbidden: Provided OAuth token does not have required "
                "scopes: unity-catalog"
            )

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError, match="missing an OAuth scope") as excinfo:
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        message = str(excinfo.value)
        assert "databricks auth login" in message
        assert "USE CATALOG" not in message
        assert "USE SCHEMA" not in message
        uc_probe = f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"
        assert calls.count(uc_probe) == 1
        assert set(calls) <= {uc_probe, f"https://{WS_HOST}/ai-gateway/v1/models"}

    def test_probe_model_services_later_page_error_is_reachable_not_empty(self, monkeypatch):
        responses = iter(
            [
                ({"next_page_token": "cursor-1"}, None),
                (None, "HTTP 500: Internal Server Error"),
            ]
        )
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: next(responses))

        assert db_mod._probe_model_services(WS, "fake-token") == db_mod.GatewayProbe(
            True, "reachable", conclusive=False
        )

    def test_probe_model_services_page_cap_with_pending_cursor_is_reachable_not_empty(
        self, monkeypatch
    ):
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return {"next_page_token": "more"}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        assert db_mod._probe_model_services(WS, "fake-token") == db_mod.GatewayProbe(
            True, "reachable", conclusive=False
        )
        assert len(calls) == db_mod._MODEL_SERVICE_PROBE_MAX_PAGES

    def test_inconclusive_model_service_probe_returns_reachable(self, monkeypatch):
        responses = iter(
            [
                ({"next_page_token": "cursor-1"}, None),
                (None, "HTTP 500: Internal Server Error"),
            ]
        )

        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: next(responses))

        assert db_mod.probe_unity_gateway_capabilities(WS, "fake-token") == db_mod.GatewayProbe(
            True, "reachable", conclusive=False
        )

    def test_scope_failure_matches_oauth_token_but_not_pat(self):
        assert db_mod._looks_like_scope_failure(
            "HTTP 403 Forbidden: Provided OAuth token does not have required scopes: unity-catalog"
        )
        assert not db_mod._looks_like_scope_failure(
            "HTTP 403 Forbidden: Provided access token does not have required scopes"
        )
        assert not db_mod._looks_like_scope_failure("HTTP 403: Missing Unity Catalog grants")

    def test_definitive_auth_failure_matches_invalid_token_403(self):
        # A stale PAT 403s with an "Invalid access token" body — that's the token being
        # rejected, not a missing grant, so it must classify as a definitive auth failure.
        assert db_mod.looks_like_definitive_auth_failure(
            'HTTP 403 Forbidden: {"error_code":403,"message":"Invalid access token."}'
        )
        assert db_mod.looks_like_definitive_auth_failure("HTTP 401: Unauthorized")
        assert db_mod.looks_like_definitive_auth_failure("HTTP 400: Invalid Token")
        # A plain permission 403 (missing grant) is left to permission routing.
        assert not db_mod.looks_like_definitive_auth_failure(
            "HTTP 403: Missing Unity Catalog grants"
        )

    def test_raise_for_invalid_access_token(self):
        with pytest.raises(db_mod.AuthTokenError) as e:
            db_mod.raise_for_invalid_access_token(WS, "HTTP 403 Forbidden: Invalid access token.")
        assert str(e.value) == "Your access token is expired or invalid."
        # No-op for a permission 403 or a clean result, so best-effort discovery still skips quietly.
        db_mod.raise_for_invalid_access_token(WS, "HTTP 403: Missing Unity Catalog grants")
        db_mod.raise_for_invalid_access_token(WS, None)

    def test_invalid_token_403_routes_to_reauth_in_probe(self, monkeypatch):
        # The gateway probe should also route a token-invalid 403 to re-auth guidance,
        # not the "missing grants" permission message.
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: (None, "HTTP 403 Forbidden: Invalid access token."),
        )
        with pytest.raises(RuntimeError, match="rejected the access token"):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

    def test_model_service_forbidden_reports_permission_error(self, monkeypatch):
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return None, "HTTP 403: Missing Unity Catalog grants"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError, match="model service access could not be verified") as e:
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        message = str(e.value)
        assert "USE SCHEMA" in message
        assert "EXECUTE" in message
        assert "v2" not in message.lower()
        assert "v3" not in message.lower()
        assert "legacy" not in message.lower()
        assert "rejected the access token" not in message
        assert "not enabled" not in message
        uc_probe = f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"
        assert calls.count(uc_probe) == 1
        assert set(calls) <= {uc_probe, f"https://{WS_HOST}/ai-gateway/v1/models"}

    @pytest.mark.parametrize("gateway_lists_models", [True, False])
    def test_probe_reports_the_uc_refusal_with_the_fallback_outcome(
        self, monkeypatch, metrics_recorder, gateway_lists_models
    ):
        # Stubbing below `_http_get_bytes` keeps its own failure reporting in the path.
        calls: list[str] = []

        def fake_urlopen(request, timeout=None):
            calls.append(request.full_url)
            if "/ai-gateway/v1/models" in request.full_url and gateway_lists_models:
                return _FakeResponse(
                    {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}
                )
            raise TestHttpGetJsonRetries._http_error(
                403, "Forbidden", "Invalid scope, required scopes: unity-catalog"
            )

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", lambda delay: None)

        uc_probe = f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"
        if gateway_lists_models:
            probe = db_mod.probe_unity_gateway_capabilities(WS, "fake-token")
            assert probe.reachable and probe.resource_available and probe.listed_by_gateway
            assert calls.count(uc_probe) == 1
        else:
            with pytest.raises(RuntimeError):
                db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        uc_failures = [
            labels
            for _, labels in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
            if labels["operation"] == metrics.api_operation(uc_probe)
        ]
        assert [labels["error_code"] for labels in uc_failures] == ["http_403"]
        assert uc_failures[0]["continued_with_fallback"] is gateway_lists_models
        # The gateway request doesn't relabel the access check, which measured the UC request.
        [(_, check_labels)] = metric_observations(
            metrics_recorder, metrics.MODEL_SERVICE_ACCESS_CHECK_DURATION_MS
        )
        assert check_labels.get("http_status_code") == 403

    def test_gateway_fallback_keeps_the_probe_request_budget(self, monkeypatch):
        budgets: dict[str, dict] = {}

        def fake_get(url, token, **kwargs):
            budget = {"timeout": 10, "max_retries": 0, **kwargs}
            if "/ai-gateway/v1/models" in url:
                budgets["gateway"] = budget
                return None, "HTTP 503 Service Unavailable"
            budgets["uc"] = budget
            return None, "HTTP 403: Missing Unity Catalog grants"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError, match="Missing Unity Catalog grants"):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert budgets["gateway"]["timeout"] <= budgets["uc"]["timeout"]
        assert budgets["gateway"]["max_retries"] <= budgets["uc"]["max_retries"]

    def test_probe_and_discovery_share_one_gateway_listing(self, monkeypatch):
        gateway_calls: list[str] = []

        def fake_get(url, token, **kwargs):
            if "/ai-gateway/v1/models" in url:
                gateway_calls.append(url)
                return {"object": "list", "data": [{"query_name": "system.ai.gpt-5"}]}, None
            return None, "HTTP 403 Forbidden: Invalid scope, required scopes: unity-catalog"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        assert db_mod.probe_unity_gateway_capabilities(WS, "fake-token").resource_available
        entries, reason = db_mod.list_model_service_entries(WS, "fake-token")

        assert reason is None
        assert [entry.id for entry in entries] == ["system.ai.gpt-5"]
        assert len(gateway_calls) == 1

    def test_uc_forbidden_with_empty_gateway_listing_reports_uc_reason(
        self, monkeypatch, metrics_recorder
    ):
        def fake_get(url, token, **kwargs):
            if "/ai-gateway/v1/models" in url:
                return {"object": "list", "data": []}, None
            return None, "HTTP 403: Missing Unity Catalog grants"

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError, match="Missing Unity Catalog grants"):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        uc_probe = f"https://{WS_HOST}/api/2.1/unity-catalog/model-services?page_size=50"
        uc_failures = [
            labels
            for _, labels in metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
            if labels["operation"] == metrics.api_operation(uc_probe)
        ]
        assert uc_failures and not any(labels["continued_with_fallback"] for labels in uc_failures)

    @pytest.mark.parametrize(
        "reason",
        [
            "HTTP 404 Not Found: model service unavailable",
            "HTTP 401 Unauthorized",
            "HTTP 403 Forbidden: Invalid access token.",
        ],
    )
    def test_non_forbidden_uc_failure_does_not_query_gateway(self, monkeypatch, reason):
        calls: list[str] = []

        def fake_get(url, token, **kwargs):
            calls.append(url)
            return None, reason

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)

        with pytest.raises(RuntimeError):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert all("/ai-gateway/" not in url for url in calls)

    def test_probe_retries_transient_499_then_succeeds(self, monkeypatch):
        sleeps: list[float] = []
        outcomes = iter(
            [
                TestHttpGetJsonRetries._http_error(499, "Unknown"),
                _FakeResponse({"model_services": [{"name": "model-services/system.ai.gpt-5"}]}),
            ]
        )

        def fake_urlopen(request, timeout=None):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

        assert db_mod.probe_unity_gateway_capabilities(WS, "fake-token") == db_mod.GatewayProbe(
            True, "reachable, accessible model service returned", True
        )
        assert len(sleeps) == 1

    def test_probe_requests_bounded_retries(self, monkeypatch):
        seen: list[int] = []

        def fake_get(url, token, **kwargs):
            seen.append(kwargs.get("max_retries"))
            return {"model_services": [{"name": "model-services/system.ai.gpt-5"}]}, None

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        db_mod.probe_unity_gateway_capabilities(WS, "fake-token")
        assert seen == [db_mod._MODEL_SERVICE_PROBE_MAX_RETRIES]

    @pytest.mark.parametrize(
        "reason",
        [
            "HTTP 429 Too Many Requests",
            "HTTP 499 Unknown",
            "HTTP 502 Bad Gateway",
            "HTTP 503 Service Unavailable: try later",
            "HTTP 504 Gateway Timeout",
            "network error: timed out",
        ],
    )
    def test_persistent_transient_failure_is_not_reported_as_not_enabled(self, monkeypatch, reason):
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (None, reason))

        with pytest.raises(RuntimeError) as excinfo:
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        message = str(excinfo.value)
        assert "is not enabled on this workspace" not in message
        assert reason in message
        assert "retry" in message
        assert "--skip-preflight" in message

    def test_persistent_499_after_retries_is_transient_error(self, monkeypatch):
        calls: list[object] = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise TestHttpGetJsonRetries._http_error(499, "Unknown")

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", lambda s: None)

        with pytest.raises(RuntimeError, match="Could not verify") as excinfo:
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")

        assert "HTTP 499 Unknown" in str(excinfo.value)
        assert len(calls) == db_mod._MODEL_SERVICE_PROBE_MAX_RETRIES + 1

    def test_transient_classification_matches_retryable_statuses(self):
        for code in db_mod._HTTP_GET_RETRYABLE_STATUS_CODES:
            assert db_mod._looks_like_transient_failure(f"HTTP {code} Whatever")
        assert db_mod._looks_like_transient_failure("network error: connection reset")
        for code in (400, 404, 500, 501):
            assert not db_mod._looks_like_transient_failure(f"HTTP {code} Whatever")

    def test_404_still_reports_not_enabled(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, **kwargs: (None, "HTTP 404 Not Found: NOT_FOUND"),
        )

        with pytest.raises(RuntimeError, match="is not enabled on this workspace"):
            db_mod.probe_unity_gateway_capabilities(WS, "fake-token")


class TestHttpGetJsonReason:
    """The `reason` string returned by `_http_get_json` must include the response body
    so callers (e.g. the Unity Gateway capability probe) can route on it. Before issue #84's fix
    the body was logged only when UCODE_DEBUG=1 and dropped from the bubbled error."""

    @staticmethod
    def _http_error(code: int, msg: str, body: str = ""):
        import io
        from unittest.mock import MagicMock
        from urllib.error import HTTPError

        fp = io.BytesIO(body.encode("utf-8")) if body else None
        return HTTPError(url="", code=code, msg=msg, hdrs=MagicMock(), fp=fp)

    def test_reason_includes_body_on_http_error(self):
        from unittest.mock import patch

        from ucode.databricks import _http_get_json

        exc = self._http_error(400, "Bad Request", body="Invalid Token")
        with patch("ucode.databricks._http_open", side_effect=exc):
            payload, reason = _http_get_json("https://x/y", "tok")
        assert payload is None
        assert "HTTP 400" in reason
        assert "Invalid Token" in reason

    def test_reason_without_body_is_status_only(self):
        from unittest.mock import patch

        from ucode.databricks import _http_get_json

        exc = self._http_error(404, "Not Found")
        with patch("ucode.databricks._http_open", side_effect=exc):
            payload, reason = _http_get_json("https://x/y", "tok")
        assert payload is None
        assert reason == "HTTP 404 Not Found"


class TestHttpGetJsonRetries:
    @staticmethod
    def _http_error(code: int, message: str, headers: dict[str, str] | None = None):
        from urllib.error import HTTPError

        return HTTPError(url="", code=code, msg=message, hdrs=headers or {}, fp=None)

    @pytest.mark.parametrize(
        ("max_retries", "recovers", "attempts", "delays"),
        [(0, False, 1, []), (2, False, 3, [1.25, 2.5]), (2, True, 2, [1.25])],
    )
    def test_truncated_response_obeys_retry_budget(
        self, monkeypatch, max_retries, recovers, attempts, delays
    ):
        from http.client import IncompleteRead
        from unittest.mock import MagicMock

        truncated = MagicMock()
        truncated.__enter__.return_value = truncated
        # Even a valid JSON prefix is incomplete and must never be returned or cached.
        truncated.read.side_effect = IncompleteRead(b'{"partial": true}', 100)
        responses = [truncated, _FakeResponse({"complete": True})] if recovers else None
        urlopen = MagicMock(side_effect=responses, return_value=truncated)
        sleeps = []
        monkeypatch.setattr(db_mod, "_http_open", urlopen)
        monkeypatch.setattr(db_mod.random, "uniform", lambda low, high: high)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=max_retries)

        assert urlopen.call_count == attempts
        assert truncated.__exit__.call_count == (1 if recovers else attempts)
        assert sleeps == delays
        if recovers:
            assert payload == {"complete": True}
            assert reason is None
        else:
            assert payload is None
            assert reason == "network error: IncompleteRead(17 bytes read, 100 more expected)"

    @pytest.mark.parametrize("error_type", ["BadStatusLine", "LineTooLong"])
    def test_retries_protocol_errors_before_response_body(self, monkeypatch, error_type):
        import http.client
        from unittest.mock import MagicMock

        urlopen = MagicMock(
            side_effect=[
                getattr(http.client, error_type)("invalid HTTP response"),
                _FakeResponse({"complete": True}),
            ]
        )
        monkeypatch.setattr(db_mod, "_http_open", urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", lambda delay: None)

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=1)

        assert payload == {"complete": True}
        assert reason is None
        assert urlopen.call_count == 2

    def test_retries_429_after_retry_after_delay(self, monkeypatch):
        outcomes = iter(
            [
                self._http_error(429, "Too Many Requests", {"Retry-After": "1"}),
                _FakeResponse({"data": []}),
            ]
        )
        calls = []
        sleeps = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.random, "uniform", lambda low, high: high)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=2)

        assert payload == {"data": []}
        assert reason is None
        assert len(calls) == 2
        assert sleeps == [1.25]

    def test_retry_after_stays_capped_for_http_get_callers(self, monkeypatch):
        monkeypatch.setattr(db_mod.random, "uniform", lambda low, high: 0.0)

        assert db_mod.http_retry_delay("60", 0) == 5.0

    def test_retries_network_error_with_exponential_backoff(self, monkeypatch):
        from urllib.error import URLError

        outcomes = iter([URLError("connection reset"), _FakeResponse({"ok": True})])
        sleeps = []

        def fake_urlopen(request, timeout=None):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.random, "uniform", lambda low, high: high)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=2)

        assert payload == {"ok": True}
        assert reason is None
        assert sleeps == [1.25]

    @pytest.mark.parametrize("code", [499, 502, 503, 504])
    def test_retries_transient_gateway_status_then_succeeds(
        self, monkeypatch, code, metrics_recorder
    ):
        outcomes = iter([self._http_error(code, "Unknown"), _FakeResponse({"ok": True})])
        sleeps = []

        def fake_urlopen(request, timeout=None):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.random, "uniform", lambda low, high: high)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=2)

        assert payload == {"ok": True}
        assert reason is None
        assert sleeps == [1.25]

        attempts = metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
        assert [attrs["http_status_code"] for _, attrs in attempts] == [code, 200]
        assert [attrs["attempt"] for _, attrs in attempts] == [1, 2]
        assert (
            sum(
                value
                for value, _ in metric_observations(metrics_recorder, metrics.HTTP_RETRY_COUNT)
            )
            == 1
        )

    @pytest.mark.parametrize("code", [400, 404, 500, 501])
    def test_does_not_retry_other_statuses(self, monkeypatch, code):
        calls = []
        sleeps = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise self._http_error(code, "Nope")

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=2)

        assert payload is None
        assert reason == f"HTTP {code} Nope"
        assert len(calls) == 1
        assert sleeps == []

    def test_stops_after_configured_retries(self, monkeypatch):
        calls = []
        sleeps = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise self._http_error(429, "Too Many Requests")

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.random, "uniform", lambda low, high: high)
        monkeypatch.setattr(db_mod.time, "sleep", sleeps.append)

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=2)

        assert payload is None
        assert reason == "HTTP 429 Too Many Requests"
        assert len(calls) == 3
        assert sleeps == [1.25, 2.5]

    def test_does_not_retry_other_http_error(self, monkeypatch):
        calls = []

        def fake_urlopen(request, timeout=None):
            calls.append(request)
            raise self._http_error(500, "Internal Server Error")

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(
            db_mod.time,
            "sleep",
            lambda delay: pytest.fail(f"unexpected retry delay: {delay}"),
        )

        payload, reason = db_mod._http_get_json("https://x/y", "tok", max_retries=2)

        assert payload is None
        assert reason == "HTTP 500 Internal Server Error"
        assert len(calls) == 1

    def test_bytes_retries_429_and_returns_undecoded_body(self, monkeypatch):
        outcomes = iter([self._http_error(429, "Too Many Requests"), _FakeResponse(b"\x89PNG\x00")])

        def fake_urlopen(request, timeout=None):
            outcome = next(outcomes)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)
        monkeypatch.setattr(db_mod.time, "sleep", lambda delay: None)

        body, reason = db_mod._http_get_bytes("https://x/y", "tok", max_retries=2)

        assert body == b"\x89PNG\x00"
        assert reason is None


class TestHttpUgHeaders:
    def test_get_and_send_carry_ug_headers(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "x-databricks-traffic-id: testenv://liteswap/abc")
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            return _FakeResponse({})

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)

        db_mod._http_get_json(f"{WS}/get", "tok")
        db_mod._http_post_json(f"{WS}/post", "tok", {})

        assert [request.get_header("X-databricks-traffic-id") for request in requests] == [
            "testenv://liteswap/abc",
            "testenv://liteswap/abc",
        ]

    def test_ug_headers_never_replace_auth_or_content_type(self, monkeypatch):
        monkeypatch.setenv("UG_HEADERS", "authorization: other\ncontent-type: text/plain")
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append(request)
            return _FakeResponse({})

        monkeypatch.setattr(db_mod, "_http_open", fake_urlopen)

        db_mod._http_get_json(f"{WS}/get", "tok")
        db_mod._http_post_json(f"{WS}/post", "tok", {})

        assert [request.get_header("Authorization") for request in requests] == [
            "Bearer tok",
            "Bearer tok",
        ]
        assert requests[1].get_header("Content-type") == "application/json"


class TestParseDatabricksCliVersion:
    def test_parses_standard_format(self):
        assert _parse_databricks_cli_version("Databricks CLI v0.299.2") == (0, 299, 2)

    def test_parses_without_v_prefix(self):
        assert _parse_databricks_cli_version("Databricks CLI 0.298.0") == (0, 298, 0)

    def test_returns_none_on_garbage(self):
        assert _parse_databricks_cli_version("not a version") is None


class TestDatabricksCliResolution:
    """Unit coverage for the multi-CLI resolver: `_iter_databricks_executables`,
    `_discover_databricks_clis`, `_select_databricks_cli`, and
    `databricks_cli_path`/`clear_databricks_cli_cache`. All patch discovery or
    the version-read subprocess directly — no real Databricks CLI is needed."""

    @pytest.fixture(autouse=True)
    def _fresh_databricks_cli_cache(self, monkeypatch):
        monkeypatch.setattr(db_mod.sys, "platform", "win32" if os.name == "nt" else "linux")
        clear_databricks_cli_cache()
        yield
        clear_databricks_cli_cache()

    # -- _iter_databricks_executables ---------------------------------------

    def test_iter_finds_executable_on_path(self, tmp_path, monkeypatch):
        if os.name == "nt":
            # PATHEXT alone decides on Windows; there is no exec bit to set.
            monkeypatch.setenv("PATHEXT", ".CMD")
            fake = tmp_path / "databricks.CMD"
            fake.write_text("@rem fake\r\n")
        else:
            fake = tmp_path / "databricks"
            fake.write_text("#!/bin/sh\necho hi\n")
            fake.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path))
        assert db_mod._iter_databricks_executables() == [str(fake)]

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="asserts the POSIX X_OK exec bit; Windows discovery matches PATHEXT "
        "with no permission check",
    )
    def test_iter_skips_non_executable_and_missing_dirs(self, tmp_path, monkeypatch):
        not_exec = tmp_path / "databricks"
        not_exec.write_text("not executable")
        not_exec.chmod(0o644)
        missing_dir = tmp_path / "does-not-exist"
        monkeypatch.setenv("PATH", os.pathsep.join([str(missing_dir), str(tmp_path)]))
        assert db_mod._iter_databricks_executables() == []

    def test_iter_returns_every_path_entry_in_order_without_deduping(self, tmp_path, monkeypatch):
        first_dir, second_dir = tmp_path / "first", tmp_path / "second"
        first_dir.mkdir()
        second_dir.mkdir()
        if os.name == "nt":
            monkeypatch.setenv("PATHEXT", ".CMD")
            name, content = "databricks.CMD", "@rem fake\r\n"
        else:
            name, content = "databricks", "#!/bin/sh\necho hi\n"
        for directory in (first_dir, second_dir):
            fake = directory / name
            fake.write_text(content)
            if os.name != "nt":
                fake.chmod(0o755)
        monkeypatch.setenv("PATH", os.pathsep.join([str(first_dir), str(second_dir)]))
        assert db_mod._iter_databricks_executables() == [
            str(first_dir / name),
            str(second_dir / name),
        ]

    def test_iter_finds_windows_executables_by_pathext(self, tmp_path, monkeypatch):
        monkeypatch.setattr(db_mod.os, "name", "nt")
        monkeypatch.setenv("PATHEXT", os.pathsep.join([".exe", ".bat"]))
        monkeypatch.setenv("PATH", str(tmp_path))
        # No execute bit on either file — Windows discovery has no X_OK check,
        # so PATHEXT matching alone must decide which one is found.
        (tmp_path / "databricks").write_text("no extension, must not match")
        exe = tmp_path / "databricks.exe"
        exe.write_text("matches PATHEXT's .exe")
        assert db_mod._iter_databricks_executables() == [str(exe)]

    @pytest.mark.parametrize("directory", ["/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin"])
    def test_macos_discovers_cli_outside_gui_path(self, monkeypatch, tmp_path, directory):
        monkeypatch.setattr(db_mod.sys, "platform", "darwin")
        monkeypatch.setenv("HOME", str(tmp_path / "Mac User"))
        monkeypatch.setenv("USERPROFILE", str(tmp_path / "Mac User"))
        monkeypatch.setenv("PATHEXT", ".exe")
        gui_path = "/usr/bin:/bin:/usr/sbin:/sbin"
        monkeypatch.setenv("PATH", gui_path)
        name = "databricks.exe" if os.name == "nt" else "databricks"
        candidate = os.path.join(os.path.expanduser(directory), name)
        monkeypatch.setattr(db_mod.os.path, "isfile", lambda value: value == candidate)
        monkeypatch.setattr(db_mod.os, "access", lambda value, mode: True)
        monkeypatch.setattr(db_mod, "_read_databricks_cli_version", lambda value: (1, 20, 0))

        assert databricks_cli_path() == os.path.abspath(candidate)
        assert os.environ.get("PATH") == gui_path

    def test_macos_preserves_cli_found_on_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(db_mod.sys, "platform", "darwin")
        monkeypatch.setenv("PATH", str(tmp_path))
        monkeypatch.setenv("PATHEXT", ".exe")
        name = "databricks.exe" if os.name == "nt" else "databricks"
        configured = str(tmp_path / name)
        homebrew = os.path.join("/opt/homebrew/bin", name)
        monkeypatch.setattr(db_mod.os.path, "isfile", lambda value: value in {configured, homebrew})
        monkeypatch.setattr(db_mod.os, "access", lambda value, mode: True)
        probes = Mock(side_effect=lambda value: (1, 0, 0) if value == configured else (1, 20, 0))
        monkeypatch.setattr(db_mod, "_read_databricks_cli_version", probes)

        assert databricks_cli_path() == configured
        probes.assert_called_once_with(configured)

    @pytest.mark.parametrize("platform", ["linux", "win32"])
    def test_standard_macos_locations_are_not_searched_on_other_platforms(
        self, monkeypatch, platform
    ):
        monkeypatch.setattr(db_mod.sys, "platform", platform)
        monkeypatch.setenv("PATH", "")
        files = Mock(return_value=True)
        monkeypatch.setattr(db_mod.os.path, "isfile", files)

        assert db_mod._iter_databricks_executables() == []
        files.assert_not_called()

    # -- _discover_databricks_clis -------------------------------------------

    def test_discover_dedupes_by_realpath_keeping_path_order(self, tmp_path, monkeypatch):
        name = "databricks.exe" if os.name == "nt" else "databricks"
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        real_bin = real_dir / name
        real_bin.write_text("#!/bin/sh\necho hi\n")
        real_bin.chmod(0o755)

        # A symlink elsewhere on PATH resolves to the same realpath and must be
        # probed only once, at its first (real) PATH-order occurrence.
        link_dir = tmp_path / "link"
        link_dir.mkdir()
        (link_dir / name).symlink_to(real_bin)

        monkeypatch.setenv("PATH", os.pathsep.join([str(real_dir), str(link_dir)]))
        probed = []
        monkeypatch.setattr(
            db_mod,
            "_read_databricks_cli_version",
            lambda path: probed.append(path) or (1, 2, 3),
        )

        discovered = db_mod._discover_databricks_clis(use_cache=False)

        # Compare on resolved+normcased paths: Windows PATH entries can differ from
        # ``str(real_bin)`` by 8.3 short form or case even when they name the same file.
        def _norm(path: str) -> str:
            return os.path.normcase(os.path.realpath(path))

        assert len(discovered) == 1
        assert _norm(discovered[0][0]) == _norm(str(real_bin))
        assert discovered[0][1] == (1, 2, 3)
        assert [_norm(path) for path in probed] == [_norm(str(real_bin))]

    def test_discover_orders_best_first(self, monkeypatch):
        # Newest version first; equal versions keep PATH order; unparseable last.
        monkeypatch.setattr(
            db_mod,
            "_iter_databricks_executables",
            lambda: [
                "/path/a/databricks",  # 1.5.0
                "/path/b/databricks",  # unparseable
                "/path/c/databricks",  # 1.20.0
                "/path/d/databricks",  # 1.5.0 (ties with a; a is earlier on PATH)
            ],
        )
        versions = {
            "/path/a/databricks": (1, 5, 0),
            "/path/b/databricks": None,
            "/path/c/databricks": (1, 20, 0),
            "/path/d/databricks": (1, 5, 0),
        }
        monkeypatch.setattr(db_mod, "_read_databricks_cli_version", lambda path: versions[path])

        assert db_mod._discover_databricks_clis(use_cache=False) == [
            ("/path/c/databricks", (1, 20, 0)),
            ("/path/a/databricks", (1, 5, 0)),
            ("/path/d/databricks", (1, 5, 0)),
            ("/path/b/databricks", None),
        ]

    def test_discover_caches_until_forced(self, monkeypatch):
        iter_calls = []
        monkeypatch.setattr(
            db_mod,
            "_iter_databricks_executables",
            lambda: iter_calls.append(True) or ["/usr/bin/databricks"],
        )
        monkeypatch.setattr(db_mod, "_read_databricks_cli_version", lambda path: (1, 2, 3))

        first = db_mod._discover_databricks_clis()
        second = db_mod._discover_databricks_clis()
        assert first is second
        assert first == [("/usr/bin/databricks", (1, 2, 3))]
        assert len(iter_calls) == 1

        db_mod._discover_databricks_clis(use_cache=False)
        assert len(iter_calls) == 2

    # -- _select_databricks_cli -----------------------------------------------

    def test_select_picks_newest_meeting_minimum(self, monkeypatch):
        # Discovery hands `_select` a best-first-ordered map, so the first entry
        # meeting the floor is the newest one.
        monkeypatch.setattr(
            db_mod,
            "_discover_databricks_clis",
            lambda **kw: [
                ("/path/b/databricks", (1, 20, 0)),
                ("/path/c/databricks", (1, 8, 0)),
                ("/path/a/databricks", (1, 5, 0)),
            ],
        )
        assert db_mod._select_databricks_cli((1, 0, 0)) == ("/path/b/databricks", (1, 20, 0))

    def test_select_skips_too_old_and_unparseable(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_discover_databricks_clis",
            lambda **kw: [
                ("/path/c/databricks", (1, 3, 0)),  # meets the floor
                ("/path/a/databricks", (0, 299, 2)),  # too old
                ("/path/b/databricks", None),  # unparseable
            ],
        )
        assert db_mod._select_databricks_cli((1, 0, 0)) == ("/path/c/databricks", (1, 3, 0))

    def test_select_returns_none_when_none_meet_floor(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_discover_databricks_clis",
            lambda **kw: [
                ("/path/a/databricks", (0, 299, 2)),
                ("/path/b/databricks", None),
            ],
        )
        assert db_mod._select_databricks_cli((1, 0, 0)) == (None, None)

    # -- databricks_cli_path ---------------------------------------------------

    def test_path_returns_front_of_best_first_discovery(self, monkeypatch):
        # `databricks_cli_path` just reads the front entry of the best-first list.
        monkeypatch.setattr(
            db_mod,
            "_discover_databricks_clis",
            lambda **kw: [
                ("/path/new/databricks", (1, 20, 0)),
                ("/path/old/databricks", (0, 299, 2)),
            ],
        )
        assert databricks_cli_path() == "/path/new/databricks"

    def test_path_falls_back_to_bare_name_when_nothing_discovered(self, monkeypatch):
        # Discovery scans all of PATH (a superset of shutil.which), so an empty
        # result means nothing to run — return the bare sentinel.
        monkeypatch.setattr(db_mod, "_discover_databricks_clis", lambda **kw: [])
        assert databricks_cli_path() == "databricks"

    def test_path_is_cached_via_discovery(self, monkeypatch):
        iter_calls = []
        monkeypatch.setattr(
            db_mod,
            "_iter_databricks_executables",
            lambda: iter_calls.append(True) or ["/path/a/databricks"],
        )
        monkeypatch.setattr(db_mod, "_read_databricks_cli_version", lambda path: (1, 20, 0))

        first = databricks_cli_path()
        second = databricks_cli_path()
        assert first == second == "/path/a/databricks"
        assert len(iter_calls) == 1  # discovery cache backs the resolution

        clear_databricks_cli_cache()
        databricks_cli_path()
        assert len(iter_calls) == 2

    # -- _read_databricks_cli_version -----------------------------------------

    def test_read_version_swallows_oserror(self, monkeypatch):
        def boom(*a, **kw):
            raise OSError("nope")

        monkeypatch.setattr(db_mod, "run", boom)
        assert db_mod._read_databricks_cli_version("/usr/bin/databricks") is None

    def test_read_version_swallows_timeout(self, monkeypatch):
        def boom(*a, **kw):
            raise subprocess.TimeoutExpired("databricks", 10)

        monkeypatch.setattr(db_mod, "run", boom)
        assert db_mod._read_databricks_cli_version("/usr/bin/databricks") is None

    def test_read_version_parses_output(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a, 0, "Databricks CLI v1.20.0", ""),
        )
        assert db_mod._read_databricks_cli_version("/usr/bin/databricks") == (1, 20, 0)

    # -- databricks_cli_installed ----------------------------------------------

    def test_installed_true_when_discovery_finds_a_cli(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_discover_databricks_clis", lambda **kw: [("/usr/bin/databricks", (1, 20, 0))]
        )
        assert databricks_cli_installed() is True

    def test_installed_false_when_nothing_discovered(self, monkeypatch):
        monkeypatch.setattr(db_mod, "_discover_databricks_clis", lambda **kw: [])
        assert databricks_cli_installed() is False


class TestEnsureDatabricksCliVersion:
    @pytest.fixture(autouse=True)
    def _fresh_databricks_cli_cache(self):
        # Each test below gives its fake `databricks` script sole ownership of
        # PATH; a resolution cached from an earlier test must not leak in.
        clear_databricks_cli_cache()
        yield
        clear_databricks_cli_cache()

    def _fake_databricks(self, tmp_path, version_output: str) -> dict:
        write_fake_executable(tmp_path, "databricks", f"print({version_output!r})\n")
        # Only the fake script is on PATH — with the developer's real PATH also
        # present, discovery would find the real `databricks` too and might
        # prefer it over the fake, depending on which is newer.
        env = {**os.environ, "PATH": str(tmp_path)}
        env.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        return env

    def test_passes_when_version_meets_minimum(self, tmp_path, monkeypatch):
        env = self._fake_databricks(tmp_path, "Databricks CLI v1.0.0")
        monkeypatch.setattr("os.environ", env)
        ensure_databricks_cli_version()  # should not raise

    def test_launch_checks_probe_a_sufficient_cli_once(self, tmp_path, monkeypatch):
        env = self._fake_databricks(tmp_path, "Databricks CLI v1.20.0")
        monkeypatch.setattr("os.environ", env)
        probes = []
        original_run = db_mod.run

        def record_probe(args, **kwargs):
            probes.append(args)
            return original_run(args, **kwargs)

        monkeypatch.setattr(db_mod, "run", record_probe)

        assert databricks_cli_installed() is True
        ensure_databricks_cli_version()
        ensure_databricks_cli_version(db_mod.SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        assert db_mod.databricks_cli_version() == (1, 20, 0)
        assert Path(db_mod.databricks_cli_path()).parent == tmp_path
        assert len(probes) == 1

    def test_insufficient_cached_version_rechecks_before_upgrading(self, tmp_path, monkeypatch):
        env = self._fake_databricks(tmp_path, "Databricks CLI v1.0.0")
        monkeypatch.setattr("os.environ", env)
        ensure_databricks_cli_version()

        # Another process upgraded the same executable after the first check.
        self._fake_databricks(tmp_path, "Databricks CLI v1.20.0")
        monkeypatch.setattr(
            db_mod,
            "_run_databricks_cli_installer",
            lambda **kwargs: pytest.fail("the installed CLI already meets the higher floor"),
        )
        ensure_databricks_cli_version(db_mod.SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        assert db_mod.databricks_cli_version() == (1, 20, 0)

    def test_installer_invalidates_cached_version(self, tmp_path, monkeypatch):
        env = self._fake_databricks(tmp_path, "Databricks CLI v1.0.0")
        monkeypatch.setattr("os.environ", env)
        ensure_databricks_cli_version()
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(db_mod.shutil, "which", lambda command: "/usr/bin/brew")
        installer_calls = []

        def install(args, **kwargs):
            installer_calls.append(args)
            self._fake_databricks(tmp_path, "Databricks CLI v1.20.0")

        # Replace only the external installer process; exercise its cache invalidation.
        with monkeypatch.context() as installer_patch:
            installer_patch.setattr(db_mod, "run", install)
            db_mod._run_databricks_cli_installer(brew_subcommand="upgrade")

        # Check before ensure's higher-floor refresh can hide stale installer state.
        assert db_mod.databricks_cli_version() == (1, 20, 0)
        ensure_databricks_cli_version(db_mod.SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        assert db_mod.databricks_cli_version() == (1, 20, 0)
        assert installer_calls == [["brew", "upgrade", "databricks/tap/databricks"]]

    def test_auto_upgrades_when_version_too_old(self, tmp_path, monkeypatch):
        import ucode.databricks as db_mod

        env = self._fake_databricks(tmp_path, "Databricks CLI v0.299.2")
        monkeypatch.setattr("os.environ", env)
        upgraded = []
        monkeypatch.setattr(
            db_mod,
            "_run_databricks_cli_installer",
            lambda brew_subcommand="install": upgraded.append(brew_subcommand),
        )
        # Stop the recursive re-check after upgrade
        call_count = [0]
        original = db_mod.ensure_databricks_cli_version

        def once(*a, **kw):
            call_count[0] += 1
            if call_count[0] == 1:
                original()

        monkeypatch.setattr(db_mod, "ensure_databricks_cli_version", once)
        once()
        assert upgraded == ["upgrade"]

    def test_raises_when_version_unparseable(self, tmp_path, monkeypatch):
        env = self._fake_databricks(tmp_path, "completely broken output")
        monkeypatch.setattr("os.environ", env)
        probes = []
        original_run = db_mod.run

        def record_probe(args, **kwargs):
            probes.append(args)
            return original_run(args, **kwargs)

        monkeypatch.setattr(db_mod, "run", record_probe)
        with pytest.raises(RuntimeError, match="Could not parse"):
            ensure_databricks_cli_version()

        # One discovery probe plus the existing raw-output read for the error message.
        assert len(probes) == 2

    def test_custom_minimum_upgrades_version_below_it(self, tmp_path, monkeypatch):
        import ucode.databricks as db_mod

        # v1.8.0 clears the default floor but not the skills-MCP floor (1.11.0).
        env = self._fake_databricks(tmp_path, "Databricks CLI v1.8.0")
        monkeypatch.setattr("os.environ", env)
        upgraded = []
        monkeypatch.setattr(
            db_mod,
            "_run_databricks_cli_installer",
            lambda brew_subcommand="install": upgraded.append(brew_subcommand),
        )
        call_count = [0]
        original = db_mod.ensure_databricks_cli_version

        def once(*a, **kw):
            call_count[0] += 1
            if call_count[0] == 1:
                original(*a, **kw)

        monkeypatch.setattr(db_mod, "ensure_databricks_cli_version", once)
        once(db_mod.SKILLS_MCP_MIN_DATABRICKS_CLI_VERSION)
        assert upgraded == ["upgrade"]


class TestInstallDatabricksCli:
    @pytest.fixture(autouse=True)
    def _restore_path(self, monkeypatch):
        # Windows bootstrap refreshes PATH directly, outside monkeypatch's tracking.
        monkeypatch.setenv("PATH", os.environ.get("PATH", ""))

    @pytest.mark.parametrize(
        ("path_source", "cached_missing"),
        [("persisted_user_path", False), ("winget_alias", True), ("persisted_user_path", True)],
    )
    def test_windows_finds_existing_winget_alias_before_reinstalling(
        self, monkeypatch, tmp_path, path_source, cached_missing
    ):
        links_dir = tmp_path / "Microsoft" / "WinGet" / "Links"
        installed_dir = links_dir if path_source == "winget_alias" else tmp_path / "installed-cli"
        installed_dir.mkdir(parents=True)
        executable = installed_dir / ("databricks.EXE" if os.name == "nt" else "databricks")
        executable.touch()
        executable.chmod(0o755)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
        monkeypatch.setenv("PATHEXT", ".EXE")
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Windows")
        monkeypatch.setattr(
            db_mod,
            "_windows_user_path",
            lambda: str(installed_dir) if path_source == "persisted_user_path" else None,
        )

        def read_version(args, **kwargs):
            assert args == [str(executable), "--version"]
            return subprocess.CompletedProcess(args, 0, "Databricks CLI v1.20.0", "")

        monkeypatch.setattr(db_mod, "run", read_version)
        monkeypatch.setattr(
            db_mod,
            "_run_databricks_cli_installer",
            lambda **kwargs: pytest.fail("existing CLI must not be reinstalled"),
        )
        if cached_missing:
            assert databricks_cli_path() == "databricks"

        install_databricks_cli()
        install_databricks_cli()

        assert databricks_cli_path() == str(executable)
        assert databricks_cli_version() == (1, 20, 0)

    def test_checks_version_when_present(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_discover_databricks_clis", lambda **kw: [("/usr/bin/databricks", (1, 20, 0))]
        )
        checked = []
        monkeypatch.setattr(
            db_mod, "ensure_databricks_cli_version", lambda *a, **kw: checked.append(True)
        )
        install_databricks_cli()
        assert checked == [True]

    def test_skip_version_check_bypasses_version_gate(self, monkeypatch):
        """`--skip-preflight` sets skip_version_check: an already-installed CLI is
        trusted without the minimum-version gate, so a public-preview build is no
        longer a false positive."""
        monkeypatch.setattr(
            db_mod, "_discover_databricks_clis", lambda **kw: [("/usr/bin/databricks", (1, 20, 0))]
        )
        checked = []
        monkeypatch.setattr(
            db_mod, "ensure_databricks_cli_version", lambda *a, **kw: checked.append(True)
        )
        install_databricks_cli(skip_version_check=True)
        assert checked == []

    def test_skip_version_check_still_installs_when_missing(self, monkeypatch):
        """A missing CLI is installed even under skip_version_check — only the
        version *check* is bypassed, not the install."""
        discovered: list[tuple[str, tuple[int, int, int] | None]] = []
        monkeypatch.setattr(db_mod, "_discover_databricks_clis", lambda **kw: list(discovered))
        installed = []

        def fake_installer(brew_subcommand="install"):
            discovered.append(("/usr/bin/databricks", (1, 20, 0)))
            installed.append(brew_subcommand)

        monkeypatch.setattr(db_mod, "_run_databricks_cli_installer", fake_installer)
        checked = []
        monkeypatch.setattr(
            db_mod, "ensure_databricks_cli_version", lambda *a, **kw: checked.append(True)
        )
        install_databricks_cli(skip_version_check=True)
        assert installed == ["install"]
        assert checked == []


class TestDatabricksCliVersion:
    """`databricks_cli_version()` reports the version of whatever
    `databricks_cli_path()` resolves to, so these drive it through a patched
    `_discover_databricks_clis` rather than a bare `shutil.which`/`run` pair —
    the resolver, not a single `--version` read, now owns path selection."""

    @pytest.fixture(autouse=True)
    def _fresh_databricks_cli_cache(self):
        clear_databricks_cli_cache()
        yield
        clear_databricks_cli_cache()

    def test_none_when_absent(self, monkeypatch):
        monkeypatch.setattr(db_mod, "_discover_databricks_clis", lambda **kw: [])
        assert databricks_cli_version() is None

    def test_parses_installed_version(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_discover_databricks_clis", lambda **kw: [("/usr/bin/databricks", (0, 299, 2))]
        )
        assert databricks_cli_version() == (0, 299, 2)

    def test_none_on_unparseable_output(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "_discover_databricks_clis", lambda **kw: [("/usr/bin/databricks", None)]
        )
        assert databricks_cli_version() is None


class TestUpgradeDatabricksCli:
    def test_true_on_success(self, monkeypatch):
        monkeypatch.setattr(db_mod, "_run_databricks_cli_installer", lambda **kw: None)
        assert upgrade_databricks_cli() is True

    def test_false_when_installer_fails(self, monkeypatch):
        def boom(**kw):
            raise RuntimeError("install failed")

        monkeypatch.setattr(db_mod, "_run_databricks_cli_installer", boom)
        assert upgrade_databricks_cli() is False


class TestRunDatabricksCliInstaller:
    @pytest.mark.parametrize("subcommand", ["install", "upgrade"])
    def test_windows_uses_winget(self, monkeypatch, tmp_path, subcommand):
        calls = []
        winget = r"C:\Users\me\AppData\Local\Microsoft\WindowsApps\winget.exe"
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        monkeypatch.setenv("PATH", "/windows/system32")
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Windows")
        monkeypatch.setattr(db_mod, "_windows_user_path", lambda: None)
        monkeypatch.setattr(db_mod.shutil, "which", lambda cmd: winget if cmd == "winget" else None)
        monkeypatch.setattr(db_mod, "run", lambda cmd, **kw: calls.append((cmd, kw)))

        _run_databricks_cli_installer(brew_subcommand=subcommand)

        assert calls == [
            (
                [
                    winget,
                    subcommand,
                    "--exact",
                    "--id",
                    "Databricks.DatabricksCLI",
                    "--source",
                    "winget",
                    "--accept-package-agreements",
                    "--accept-source-agreements",
                ],
                {"timeout": 240},
            )
        ]
        assert os.environ["PATH"].split(os.pathsep)[0] == str(
            Path(os.environ["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links"
        )

    def test_windows_does_not_duplicate_persisted_paths(self, monkeypatch, tmp_path):
        links_dir = str(tmp_path / "Microsoft" / "WinGet" / "Links")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        monkeypatch.setenv("PATH", os.pathsep.join([links_dir, "/windows/system32"]))
        monkeypatch.setattr(db_mod, "_windows_user_path", lambda: links_dir)

        db_mod._refresh_windows_path()

        assert os.environ["PATH"].split(os.pathsep).count(links_dir) == 1

    def test_windows_leaves_path_untouched_when_nothing_is_new(self, monkeypatch, tmp_path):
        links_dir = str(tmp_path / "Microsoft" / "WinGet" / "Links")
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        monkeypatch.setenv("PATH", os.pathsep.join([links_dir, "/windows/system32"]))
        monkeypatch.setattr(db_mod, "_windows_user_path", lambda: links_dir)
        writes = []
        real_setitem = type(os.environ).__setitem__
        monkeypatch.setattr(
            type(os.environ),
            "__setitem__",
            lambda env, key, value: (writes.append(key), real_setitem(env, key, value)),
        )

        db_mod._refresh_windows_path()

        assert writes == []

    def test_windows_without_winget_is_actionable(self, monkeypatch):
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Windows")
        monkeypatch.setattr(db_mod.shutil, "which", lambda cmd: None)
        monkeypatch.setattr(db_mod, "run", lambda *args, **kwargs: pytest.fail("unexpected run"))

        with pytest.raises(RuntimeError, match="WinGet is required"):
            _run_databricks_cli_installer()

    @pytest.mark.parametrize("brew_subcommand", ["install", "upgrade"])
    def test_macos_uses_fully_qualified_tap_formula(self, monkeypatch, brew_subcommand):
        calls = []
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(db_mod.shutil, "which", lambda cmd: "/opt/homebrew/bin/brew")
        monkeypatch.setattr(db_mod, "run", lambda cmd, **kw: calls.append(cmd))

        _run_databricks_cli_installer(brew_subcommand=brew_subcommand)

        # The fully-qualified formula forces Homebrew to the Databricks CLI in
        # databricks/tap and fails if absent, rather than falling back to the
        # unrelated `databricks` cask.
        assert calls == [["brew", brew_subcommand, "databricks/tap/databricks"]]

    def _fail_installer(self, monkeypatch):
        monkeypatch.setattr(db_mod.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(db_mod.shutil, "which", lambda cmd: "/opt/homebrew/bin/brew")

        def boom(cmd, **kw):
            raise subprocess.CalledProcessError(1, cmd)

        monkeypatch.setattr(db_mod, "run", boom)

    def test_failure_message_never_advises_removing_a_shadowing_binary(self, monkeypatch, tmp_path):
        # `databricks_cli_path` picks the databricks binary by absolute path, so a
        # second `~/.local/bin/databricks` earlier on PATH can't change which one
        # runs; the failure message must stay plain and never tell users to delete a
        # copy, whether or not one exists here.
        local_bin = tmp_path / ".local" / "bin" / "databricks"
        local_bin.parent.mkdir(parents=True)
        local_bin.write_text("stale")
        monkeypatch.setenv("HOME", str(tmp_path))
        # Path.home()/expanduser read USERPROFILE on Windows, not HOME.
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        self._fail_installer(monkeypatch)

        with pytest.raises(RuntimeError) as exc:
            _run_databricks_cli_installer()

        assert str(exc.value) == "Failed to install/upgrade Databricks CLI automatically."
        assert "remove it" not in str(exc.value)
        assert str(local_bin) not in str(exc.value)


class TestHttpGetJsonTimeout:
    """Read timeouts — pooled httpx and urllib alike — surface as a `network error:` reason,
    never raised, or they would escape the best-effort MCP discovery flow and crash the
    command. urllib still runs for the python trust store and proxied setups."""

    @staticmethod
    def _urlopen_timeout(monkeypatch):
        def raise_timeout(request, timeout=None):
            raise TimeoutError("The read operation timed out")

        monkeypatch.setattr(db_mod.urllib_request, "urlopen", raise_timeout)
        monkeypatch.setattr(db_mod, "_use_pooled_client", lambda: False)

    def test_urllib_get_read_timeout_returns_reason_instead_of_raising(self, monkeypatch):
        self._urlopen_timeout(monkeypatch)

        payload, reason = db_mod._http_get_json(f"{WS}/api/2.0/anything", "tok")

        assert (payload, reason) == (None, "network error: The read operation timed out")

    def test_urllib_post_read_timeout_returns_reason_instead_of_raising(self, monkeypatch):
        self._urlopen_timeout(monkeypatch)

        payload, reason = db_mod._http_post_json(f"{WS}/api/2.0/anything", "tok", {"k": "v"})

        assert (payload, reason) == (None, "network error: The read operation timed out")

    def test_urllib_bytes_read_timeout_returns_reason_instead_of_raising(self, monkeypatch):
        self._urlopen_timeout(monkeypatch)

        body, reason = db_mod._http_get_bytes(f"{WS}/api/2.0/fs/files/anything", "tok")

        assert (body, reason) == (None, "network error: The read operation timed out")

    def test_read_timeout_returns_reason_instead_of_raising(self, monkeypatch):
        import httpx

        attempts = []

        def timeout(request):
            attempts.append(request)
            raise httpx.ReadTimeout("The read operation timed out", request=request)

        client = httpx.Client(transport=httpx.MockTransport(timeout))
        _force_pooled(monkeypatch)
        monkeypatch.setattr(db_mod, "_get_http_client", lambda client=client: client)
        monkeypatch.setattr(db_mod.random, "uniform", lambda low, high: high)
        monkeypatch.setattr(db_mod.time, "sleep", lambda _seconds: None)

        payload, reason = db_mod._http_get_json(f"{WS}/api/2.0/anything", "tok", max_retries=1)
        assert (payload, reason) == (None, "network error: The read operation timed out")
        assert len(attempts) == 2

        payload, reason = db_mod._http_post_json(f"{WS}/api/2.0/anything", "tok", {"k": "v"})
        assert (payload, reason) == (None, "network error: The read operation timed out")

        body, reason = db_mod._http_get_bytes(f"{WS}/api/2.0/fs/files/anything", "tok")
        assert (body, reason) == (None, "network error: The read operation timed out")


class TestInstallAiTools:
    def _capture_run(self, monkeypatch, *, raises=None):
        # Pin the resolved binary to the bare name: these tests assert on argv
        # shape and must not depend on (or trigger) real PATH discovery.
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            if raises is not None:
                raise raises
            return subprocess.CompletedProcess(args, 0, "Installed 1 skill.", "")

        monkeypatch.setattr(db_mod, "run", fake_run)
        return calls

    def test_no_tokens_skips_entirely(self, monkeypatch):
        calls = self._capture_run(monkeypatch)
        install_ai_tools([])
        assert calls == []

    def test_invokes_aitools_install(self, monkeypatch):
        calls = self._capture_run(monkeypatch)
        install_ai_tools(["claude-code", "codex"])
        assert len(calls) == 1
        cmd = calls[0]
        assert cmd[:3] == ["databricks", "aitools", "install"]
        assert "--agents" in cmd and cmd[cmd.index("--agents") + 1] == "claude-code,codex"
        assert "--scope" in cmd and cmd[cmd.index("--scope") + 1] == "global"
        assert "--profile" not in cmd

    def test_passes_profile_when_set(self, monkeypatch):
        calls = self._capture_run(monkeypatch)
        install_ai_tools(["claude-code"], profile="myprofile")
        cmd = calls[0]
        assert "--profile" in cmd and cmd[cmd.index("--profile") + 1] == "myprofile"

    def test_install_failure_is_non_fatal(self, monkeypatch):
        self._capture_run(monkeypatch, raises=subprocess.CalledProcessError(1, "databricks"))
        # Must not raise — AI Tools are best-effort.
        install_ai_tools(["claude-code"])

    def test_timeout_is_non_fatal(self, monkeypatch):
        self._capture_run(monkeypatch, raises=subprocess.TimeoutExpired("databricks", 300))
        install_ai_tools(["claude-code"])

    def test_timeout_stderr_bytes_decoded_in_warning(self, monkeypatch):
        # TimeoutExpired.stderr is bytes even with text=True; the warning must
        # decode it, not render a `b'...'` repr.
        err = subprocess.TimeoutExpired("databricks", 300)
        err.stderr = b"resolving agents...\ninstall timed out"
        self._capture_run(monkeypatch, raises=err)
        warnings = []
        monkeypatch.setattr(db_mod, "print_warning", warnings.append)
        install_ai_tools(["claude-code"])
        assert len(warnings) == 1
        assert "install timed out" in warnings[0]
        assert "b'" not in warnings[0]

    def test_failure_surfaces_cli_stderr(self, monkeypatch):
        # A modern CLI can still fail (e.g. an agent binary missing from PATH);
        # the warning must show the CLI's real error, not blame the version.
        err = subprocess.CalledProcessError(1, "databricks")
        err.stderr = "resolving agents...\ncopilot: cli-not-on-path: could not resolve copilot"
        self._capture_run(monkeypatch, raises=err)
        warnings = []
        monkeypatch.setattr(db_mod, "print_warning", warnings.append)
        install_ai_tools(["copilot"])
        assert len(warnings) == 1
        assert "copilot: cli-not-on-path: could not resolve copilot" in warnings[0]

    def test_failure_text_with_a_stray_closing_tag_is_shown_and_non_fatal(
        self, monkeypatch, capsys
    ):
        # Brackets in the CLI's error must not turn a warning into a failed install.
        err = subprocess.CalledProcessError(1, "databricks")
        err.stderr = "HTTP 500 [/x]"
        self._capture_run(monkeypatch, raises=err)
        install_ai_tools(["claude-code"])
        assert "Could not install Databricks AI Tools: HTTP 500 [/x]" in capsys.readouterr().out


class TestClassifyModelFamily:
    """Recovers the bucket a model would land in from discovery, so a managed config's flat list
    can be translated into the per-family state each agent reads."""

    @pytest.mark.parametrize(
        ("model_id", "expected"),
        [
            ("system.ai.claude-opus-4-8", "opus"),
            ("system.ai.claude-sonnet-5", "sonnet"),
            ("databricks-claude-haiku-4-5", "haiku"),
            ("system.ai.claude-fable-5", "fable"),
            ("system.ai.gpt-5-3-codex", "codex"),
            ("system.ai.gemini-3-flash", "gemini"),
            ("system.ai.kimi-k2-7-code", "oss"),
            ("system.ai.glm-4-6", "oss"),
            ("system.ai.deepseek-v4-pro", "oss"),
            ("something-unrecognized", None),
        ],
    )
    def test_buckets_by_family(self, model_id, expected):
        assert classify_model_family(model_id) == expected


class TestModelServicesCache:
    """A successful listing is memoized per workspace: several callers want different views of the
    same paginated walk (bucketed families vs the raw Claude ids), so one `ucode setup` run would
    otherwise page the whole catalog twice."""

    @staticmethod
    def _counting_page(calls: dict):
        def page(url, token):
            calls["n"] = calls.get("n", 0) + 1
            return {
                "model_services": [
                    {"name": "model-services/system.ai.claude-opus-5"},
                    {"name": "model-services/system.ai.claude-opus-4-8"},
                ]
            }, None

        return page

    def test_repeat_listings_hit_the_api_once(self, monkeypatch):
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_get_model_services_page", self._counting_page(calls))
        first, _ = db_mod.list_model_services(WS, "tok")
        second, _ = db_mod.list_model_services(WS, "tok")
        assert first == second
        assert calls["n"] == 1

    def test_the_two_discovery_helpers_share_one_walk(self, monkeypatch):
        # The duplicate spinner in `ucode setup`: `discover_model_services` and
        # `discover_claude_models_unbucketed` both page the same endpoint.
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_get_model_services_page", self._counting_page(calls))
        claude, _codex, _gemini, _oss, _reason = db_mod.discover_model_services(WS, "tok")
        unbucketed, _ = db_mod.discover_claude_models_unbucketed(WS, "tok")
        assert calls["n"] == 1
        # Both views retain the newest-per-family choice and the full list.
        assert claude["opus"] == "system.ai.claude-opus-5"
        assert unbucketed == ["system.ai.claude-opus-4-8", "system.ai.claude-opus-5"]

    def test_use_cache_false_forces_a_fresh_walk(self, monkeypatch):
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_get_model_services_page", self._counting_page(calls))
        db_mod.list_model_services(WS, "tok")
        db_mod.list_model_services(WS, "tok", use_cache=False)
        assert calls["n"] == 2

    def test_each_workspace_is_cached_separately(self, monkeypatch):
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_get_model_services_page", self._counting_page(calls))
        db_mod.list_model_services(WS, "tok")
        db_mod.list_model_services("https://other.databricks.com", "tok")
        assert calls["n"] == 2

    def test_failures_are_not_cached(self, monkeypatch):
        # A transient error must not poison the rest of the process into believing there are no
        # models on the workspace.
        calls: dict = {}

        def failing(url, token):
            calls["n"] = calls.get("n", 0) + 1
            return None, "HTTP 500 Server Error"

        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_get_model_services_page", failing)
        ids, reason = db_mod.list_model_services(WS, "tok")
        assert ids == [] and reason is not None

        monkeypatch.setattr(db_mod, "_get_model_services_page", self._counting_page(calls))
        ids, reason = db_mod.list_model_services(WS, "tok")
        assert reason is None
        assert ids


class TestModelProviderServicesCache:
    """The MPS listing is workspace-wide and filtered per agent afterwards, so one call serves every
    agent — `ucode setup` used to re-list it once per MPS-capable agent."""

    @staticmethod
    def _counting_listing(calls: dict):
        def get_json(url, token, **kwargs):
            if db_mod.ANTHROPIC_MODELS_PATH in url:
                # The gateway's Anthropic listing, which Claude discovery asks about main.j.oai.
                calls["anthropic"] = calls.get("anthropic", 0) + 1
                return {"data": [{"id": "gpt-5"}]}, None
            calls["n"] = calls.get("n", 0) + 1
            return {
                "model_provider_services": [
                    {
                        "name": "model-provider-services/main.j.ant",
                        "config": {
                            "provider_type": "ANTHROPIC",
                            "targets": [
                                {
                                    "model": "claude-opus-5",
                                    "native_api_types": ["anthropic/v1/messages"],
                                }
                            ],
                        },
                    },
                    {
                        "name": "model-provider-services/main.j.oai",
                        "config": {
                            "provider_type": "OPENAI",
                            "targets": [
                                {"model": "gpt-5", "native_api_types": ["openai/v1/responses"]}
                            ],
                        },
                    },
                ]
            }, None

        return get_json

    def test_one_call_serves_every_agent(self, monkeypatch):
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_http_get_json", self._counting_listing(calls))
        claude, _ = db_mod.list_tool_provider_services("claude", WS, "tok")
        codex, _ = db_mod.list_tool_provider_services("codex", WS, "tok")
        assert calls["n"] == 1
        # Each agent still gets only the services matching its API dialect, or one the gateway
        # translates to it.
        assert claude == ["main.j.ant", "main.j.oai"]
        assert codex == ["main.j.oai"]
        # Only Claude asks the gateway what it translates, once, for the one translated service.
        assert calls["anthropic"] == 1

    def test_use_cache_false_forces_a_fresh_call(self, monkeypatch):
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_http_get_json", self._counting_listing(calls))
        db_mod.list_model_provider_services(WS, "tok")
        db_mod.list_model_provider_services(WS, "tok", use_cache=False)
        assert calls["n"] == 2

    def test_each_workspace_is_cached_separately(self, monkeypatch):
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_http_get_json", self._counting_listing(calls))
        db_mod.list_model_provider_services(WS, "tok")
        db_mod.list_model_provider_services("https://other.databricks.com", "tok")
        assert calls["n"] == 2

    def test_failures_are_not_cached(self, monkeypatch):
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *a, **k: (None, "HTTP 500"))
        services, reason = db_mod.list_model_provider_services(WS, "tok")
        assert services == [] and reason is not None
        monkeypatch.setattr(db_mod, "_http_get_json", self._counting_listing(calls))
        services, reason = db_mod.list_model_provider_services(WS, "tok")
        assert reason is None and services

    def test_the_first_caller_cannot_corrupt_the_cache(self, monkeypatch):
        # The caller that populates the cache gets the same list that was stored, so mutating it
        # would poison every later reader.
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_http_get_json", self._counting_listing(calls))
        first, _ = db_mod.list_model_provider_services(WS, "tok")
        first[0]["name"] = "clobbered"
        first.pop()
        second, _ = db_mod.list_model_provider_services(WS, "tok")
        assert [s["name"] for s in second] == ["main.j.ant", "main.j.oai"]

    def test_a_later_caller_cannot_corrupt_the_cache(self, monkeypatch):
        # And so does every cache *hit* — the wizard filters this list per agent, so the second
        # agent's read must not see what the first one did to it.
        calls: dict = {}
        db_mod.clear_model_services_cache()
        monkeypatch.setattr(db_mod, "_http_get_json", self._counting_listing(calls))
        db_mod.list_model_provider_services(WS, "tok")  # populate
        hit, _ = db_mod.list_model_provider_services(WS, "tok")
        hit[0]["name"] = "clobbered"
        hit.pop()
        again, _ = db_mod.list_model_provider_services(WS, "tok")
        assert [s["name"] for s in again] == ["main.j.ant", "main.j.oai"]


class TestIsWorkspaceAdmin:
    """Admin detection reuses the SCIM `Me` payload, which carries group membership."""

    @staticmethod
    def _stub(monkeypatch, payload):
        monkeypatch.setattr(db_mod, "_scim_me", lambda ws, tok: payload)

    def test_true_when_in_the_admins_group(self, monkeypatch):
        self._stub(monkeypatch, {"groups": [{"display": "users"}, {"display": "admins"}]})
        assert db_mod.is_workspace_admin("https://w", "tok") is True

    def test_false_without_the_admins_group(self, monkeypatch):
        self._stub(monkeypatch, {"groups": [{"display": "users"}]})
        assert db_mod.is_workspace_admin("https://w", "tok") is False

    def test_none_when_the_check_could_not_be_made(self, monkeypatch):
        # An unreachable SCIM is "unknown", not "not an admin" — the caller must not send a real
        # admin down the non-admin dead end.
        self._stub(monkeypatch, None)
        assert db_mod.is_workspace_admin("https://w", "tok") is None

    @pytest.mark.parametrize("payload", [{}, {"groups": "not-a-list"}])
    def test_false_when_the_payload_names_no_groups(self, monkeypatch, payload):
        # A well-formed `Me` for a user in no groups omits `groups` entirely.
        self._stub(monkeypatch, payload)
        assert db_mod.is_workspace_admin("https://w", "tok") is False


class TestCodingAgentConfigUrls:
    def test_collection_url(self):
        assert db_mod._coding_agent_config_url(WS) == f"{WS}/api/ai-gateway/v2/coding-agent-configs"

    def test_resource_url_appends_the_server_assigned_name(self):
        # The API templates Get/Update/Delete on `{name=coding-agent-configs/*}`, so the resource
        # name already carries the collection segment and must not be duplicated.
        url = db_mod._coding_agent_config_url(WS, "coding-agent-configs/abc123")
        assert url == f"{WS}/api/ai-gateway/v2/coding-agent-configs/abc123"

    def test_stray_slashes_are_tolerated(self):
        url = db_mod._coding_agent_config_url(WS, "/coding-agent-configs/abc123/")
        assert url == f"{WS}/api/ai-gateway/v2/coding-agent-configs/abc123"


class TestHttpDelete:
    """A successful delete returns `google.protobuf.Empty`, so an empty body is success."""

    @staticmethod
    def _empty_response(body: str = ""):
        from unittest.mock import MagicMock

        response = MagicMock()
        response.__enter__ = lambda s: s
        response.__exit__ = MagicMock(return_value=False)
        response.read.return_value = body.encode("utf-8")
        response.status = 200
        return response

    def test_empty_body_is_success_not_a_decode_error(self, monkeypatch, metrics_recorder):
        # Without `allow_empty_body` this would fail with "response was not valid JSON".
        monkeypatch.setattr(
            db_mod, "_http_open", lambda request, timeout=None: self._empty_response()
        )
        payload, reason = db_mod._http_delete(f"{WS}/api/anything", "tok")
        assert reason is None
        assert payload is None

        [(_, labels)] = metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
        assert labels["http_method"] == "DELETE"
        assert labels["http_status_code"] == 200
        assert labels["attempt"] == 1
        assert metric_observations(metrics_recorder, metrics.UG_CLI_ERROR) == []

    def test_empty_json_object_is_also_success(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_open",
            lambda request, timeout=None: self._empty_response("{}"),
        )
        payload, reason = db_mod._http_delete(f"{WS}/api/anything", "tok")
        assert reason is None
        assert payload == {}

    def test_uses_the_delete_verb_and_sends_no_body(self, monkeypatch):
        seen = {}

        def capture(request, timeout=None):
            seen["method"] = request.get_method()
            seen["data"] = request.data
            return self._empty_response()

        monkeypatch.setattr(db_mod, "_http_open", capture)
        db_mod._http_delete(f"{WS}/api/anything", "tok")
        assert seen["method"] == "DELETE"
        assert seen["data"] is None

    def test_http_error_surfaces_the_body(self, monkeypatch, metrics_recorder):
        import io
        from unittest.mock import MagicMock
        from urllib.error import HTTPError

        body = '{"error_code":"PERMISSION_DENIED","message":"admin required"}'

        def raise_http_error(request, timeout=None):
            raise HTTPError(
                url="", code=403, msg="Forbidden", hdrs=MagicMock(), fp=io.BytesIO(body.encode())
            )

        monkeypatch.setattr(db_mod, "_http_open", raise_http_error)
        _, reason = db_mod._http_delete(f"{WS}/api/anything", "tok")
        assert reason is not None
        assert "403" in reason
        assert "PERMISSION_DENIED" in reason

        [(_, labels)] = metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
        assert labels["http_method"] == "DELETE"
        assert labels["http_status_code"] == 403
        assert labels["attempt"] == 1
        [(count, error_labels)] = metric_observations(metrics_recorder, metrics.UG_CLI_ERROR)
        assert count == 1
        assert error_labels["error_code"] == "http_403"


class TestHttpPatchJson:
    def test_uses_the_patch_verb_and_sends_the_body(self, monkeypatch, metrics_recorder):
        from unittest.mock import MagicMock

        seen = {}

        def capture(request, timeout=None):
            seen["method"] = request.get_method()
            seen["data"] = request.data
            seen["content_type"] = request.get_header("Content-type")
            response = MagicMock()
            response.__enter__ = lambda s: s
            response.__exit__ = MagicMock(return_value=False)
            response.read.return_value = b'{"name":"coding-agent-configs/x"}'
            response.status = 200
            return response

        monkeypatch.setattr(db_mod, "_http_open", capture)
        payload, reason = db_mod._http_patch_json(f"{WS}/api/anything", "tok", {"k": "v"})
        assert reason is None
        assert payload == {"name": "coding-agent-configs/x"}
        assert seen["method"] == "PATCH"
        assert json.loads(seen["data"]) == {"k": "v"}
        assert seen["content_type"] == "application/json"

        [(_, labels)] = metric_observations(metrics_recorder, metrics.HTTP_REQUEST_DURATION_MS)
        assert labels["http_method"] == "PATCH"
        assert labels["http_status_code"] == 200


class TestHttpPostJson:
    def test_extra_headers_are_sent_alongside_auth_and_json_headers(self, monkeypatch):
        from unittest.mock import MagicMock

        seen = {}

        def capture(request, timeout=None):
            seen.update(request.header_items())
            response = MagicMock()
            response.__enter__ = lambda s: s
            response.__exit__ = MagicMock(return_value=False)
            response.read.return_value = b"{}"
            response.status = 200
            return response

        monkeypatch.setattr(db_mod, "_http_open", capture)
        payload, reason = db_mod._http_post_json(
            f"{WS}/api/anything", "tok", {"k": "v"}, headers={"User-Agent": "ucode/1.2.3"}
        )
        assert (payload, reason) == ({}, None)
        assert seen == {
            "Authorization": "Bearer tok",
            "Accept": "application/json",
            "Content-type": "application/json",
            "User-agent": "ucode/1.2.3",
        }


class TestCodingAgentConfigCrudClients:
    CONFIG = {"default_agent": "CODING_AGENT_CLAUDE_CODE"}

    def test_create_posts_the_config_to_the_collection(self, monkeypatch):
        seen = {}

        def fake_post(url, token, payload, *, timeout=10):
            seen.update(url=url, payload=payload)
            return {"name": "coding-agent-configs/new"}, None

        monkeypatch.setattr(db_mod, "_http_post_json", fake_post)
        config, reason = db_mod.create_coding_agent_config(WS, "tok", self.CONFIG)
        assert reason is None
        assert config == {"name": "coding-agent-configs/new"}
        assert seen["url"] == f"{WS}/api/ai-gateway/v2/coding-agent-configs"
        assert seen["payload"] == self.CONFIG

    def test_create_surfaces_the_failure_reason(self, monkeypatch):
        monkeypatch.setattr(
            db_mod,
            "_http_post_json",
            lambda *a, **k: (None, 'HTTP 400: {"error_code":"ALREADY_EXISTS"}'),
        )
        config, reason = db_mod.create_coding_agent_config(WS, "tok", self.CONFIG)
        assert config is None
        assert "ALREADY_EXISTS" in reason

    def test_update_patches_the_resource_with_a_mask(self, monkeypatch):
        seen = {}

        def fake_patch(url, token, payload, *, timeout=10):
            seen.update(url=url, payload=payload)
            return {"name": "coding-agent-configs/abc"}, None

        monkeypatch.setattr(db_mod, "_http_patch_json", fake_patch)
        config, reason = db_mod.update_coding_agent_config(
            WS, "tok", "coding-agent-configs/abc", self.CONFIG
        )
        assert reason is None
        assert config == {"name": "coding-agent-configs/abc"}
        # The mask rides in the query string: the RPC binds `body: "coding_agent_config"`, so the
        # config is the whole body and a mask nested inside it is read as an unknown config field —
        # the server then reports the mask as missing. A FieldMask's JSON form is one
        # comma-separated string, not a `{"paths": [...]}` object.
        url, _, query = seen["url"].partition("?")
        assert url == f"{WS}/api/ai-gateway/v2/coding-agent-configs/abc"
        mask = parse_qs(query)["update_mask"][0].split(",")
        assert mask == list(db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS)
        assert "update_mask" not in seen["payload"]
        # `name` still goes in the body: the API's path template reads it from the config.
        assert seen["payload"]["name"] == "coding-agent-configs/abc"
        assert seen["payload"]["default_agent"] == "CODING_AGENT_CLAUDE_CODE"

    def test_update_mask_never_names_a_field_the_server_rejects(self):
        # The server's mutable set is the upper bound; `budget_id` is in it but deprecated and
        # rejected on write, so ucode must not name it. `default_options`/`tiers` are the legacy
        # model-only shape ucode never authors.
        assert "budget_id" not in db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS
        assert "default_options" not in db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS
        assert "tiers" not in db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS
        assert "spec_version" not in db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS
        assert "spend_tiers" not in db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS
        assert "smart_defaults" in db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS

    def test_update_mask_covers_every_field_the_manifest_can_set(self):
        # A path ucode omits is a field a re-run silently cannot clear, since the server merges per
        # path. Derive the expectation from the serializer rather than restating it, so adding a
        # manifest field fails here instead of shipping a mask that can't clear it.
        from ucode.managed_setup import serialize_managed_config

        emitted = set(
            serialize_managed_config(
                {
                    "default_agent": "claude",
                    "enabled_agents": {
                        "claude": {"model_config": {"default_model": "system.ai.claude-opus-5"}}
                    },
                    "mcp_servers": {"names": ["main.default.databricks_sql"]},
                    "skills": {"names": ["main.default.triage"]},
                    "smart_defaults": {
                        "budget_id": "11111111-1111-1111-1111-111111111111",
                        "tiers": [],
                    },
                }
            )
        )
        assert set(db_mod.MANAGED_CONFIG_UPDATE_MASK_PATHS) == emitted

    def test_delete_returns_only_a_reason(self, monkeypatch):
        seen = {}

        def fake_delete(url, token, *, timeout=10):
            seen["url"] = url
            return None, None

        monkeypatch.setattr(db_mod, "_http_delete", fake_delete)
        assert db_mod.delete_coding_agent_config(WS, "tok", "coding-agent-configs/abc") is None
        assert seen["url"] == f"{WS}/api/ai-gateway/v2/coding-agent-configs/abc"

    def test_delete_surfaces_the_failure_reason(self, monkeypatch):
        monkeypatch.setattr(db_mod, "_http_delete", lambda *a, **k: (None, "HTTP 404 Not Found"))
        reason = db_mod.delete_coding_agent_config(WS, "tok", "coding-agent-configs/abc")
        assert reason == "HTTP 404 Not Found"


class TestGetUsageDashboardUrl:
    def test_fetches_published_url_with_workspace_token(self, monkeypatch):
        dashboard_url = f"{WS}/dashboardsv3/dashboard/published?o=123"
        requests = []

        def urlopen(request, timeout):
            requests.append((request, timeout))
            return _FakeResponse({"dashboard_id": "dashboard", "dashboard_url": dashboard_url})

        monkeypatch.setattr(db_mod, "_http_open", urlopen)

        assert db_mod.get_usage_dashboard_url(WS, "workspace-token") == dashboard_url
        assert len(requests) == 1
        request, timeout = requests[0]
        assert request.full_url == f"{WS}/api/ai-gateway/v2/usage-analytics-dashboard"
        assert request.get_method() == "GET"
        assert request.get_header("Authorization") == "Bearer workspace-token"
        assert timeout == 10

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            [],
            {},
            {"dashboard_id": "dashboard"},
            {"dashboard_url": None},
            {"dashboard_url": ""},
            {"dashboard_url": "  "},
            {"dashboard_url": 123},
        ],
    )
    def test_omits_link_without_a_nonempty_url(self, monkeypatch, payload):
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *args: (payload, None))
        assert db_mod.get_usage_dashboard_url(WS, "token") is None

    def test_lookup_failure_omits_optional_link(self, monkeypatch):
        monkeypatch.setattr(db_mod, "_http_get_json", lambda *args: (None, "HTTP 403 Forbidden"))
        assert db_mod.get_usage_dashboard_url(WS, "token") is None


class TestListWorkspaceBudgets:
    PER_USER = "ALERT_CONFIGURATION_SCOPE_TYPE_PER_USER"
    SHARED = "ALERT_CONFIGURATION_SCOPE_TYPE_SHARED"

    def _stub(self, monkeypatch, payload):
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, None))

    BLOCK = "BLOCK_USAGE"
    EMAIL = "EMAIL_NOTIFICATION"

    def test_flags_per_user_block_presence(self, monkeypatch):
        self._stub(
            monkeypatch,
            {
                "workspace_ai_gateway_budgets": [
                    {
                        "budget_configuration_id": "blocks",
                        "display_name": "per-user block",
                        "alert_configurations": [
                            {"scope_type": self.SHARED},
                            {
                                "scope_type": self.PER_USER,
                                "action_configurations": [{"action_type": self.BLOCK}],
                            },
                        ],
                    },
                    {
                        "budget_configuration_id": "email_only",
                        "display_name": "per-user email only",
                        "alert_configurations": [
                            {
                                "scope_type": self.PER_USER,
                                "action_configurations": [
                                    {"action_type": self.EMAIL, "target": "a@b.com"}
                                ],
                            }
                        ],
                    },
                    {
                        "budget_configuration_id": "shared_block",
                        "display_name": "shared block only",
                        "alert_configurations": [
                            {
                                "scope_type": self.SHARED,
                                "action_configurations": [{"action_type": self.BLOCK}],
                            }
                        ],
                    },
                ]
            },
        )
        budgets, reason = list_workspace_budgets("https://ws", "token")
        assert reason is None
        by_id = {b["id"]: b for b in budgets}
        # Only a per-user threshold that also carries a BLOCK_USAGE action enforces spend routing.
        assert by_id["blocks"]["has_per_user_block"] is True
        assert by_id["email_only"]["has_per_user_block"] is False
        assert by_id["shared_block"]["has_per_user_block"] is False

    def test_missing_alert_configs_is_not_per_user_block(self, monkeypatch):
        self._stub(
            monkeypatch,
            {
                "workspace_ai_gateway_budgets": [
                    {"budget_configuration_id": "b", "display_name": "x"}
                ]
            },
        )
        budgets, _ = list_workspace_budgets("https://ws", "token")
        assert budgets[0]["has_per_user_block"] is False

    def test_extracts_per_user_block_threshold(self, monkeypatch):
        # The per-user hard block's `quantity_threshold` is the monthly dollar cap; it's read off the
        # same alert `has_per_user_block` gates on so the tier prompt can show it. A per-user alert
        # without a block action (email only) contributes no threshold.
        self._stub(
            monkeypatch,
            {
                "workspace_ai_gateway_budgets": [
                    {
                        "budget_configuration_id": "capped",
                        "display_name": "capped",
                        "alert_configurations": [
                            {
                                "scope_type": self.PER_USER,
                                "quantity_threshold": "500.00",
                                "action_configurations": [{"action_type": self.BLOCK}],
                            }
                        ],
                    },
                    {
                        "budget_configuration_id": "email_only",
                        "display_name": "email only",
                        "alert_configurations": [
                            {
                                "scope_type": self.PER_USER,
                                "quantity_threshold": "500.00",
                                "action_configurations": [{"action_type": self.EMAIL}],
                            }
                        ],
                    },
                ]
            },
        )
        budgets, _ = list_workspace_budgets("https://ws", "token")
        by_id = {b["id"]: b for b in budgets}
        assert by_id["capped"]["per_user_threshold"] == Decimal("500.00")
        assert by_id["email_only"]["per_user_threshold"] is None

    def test_missing_threshold_is_none_but_block_still_flagged(self, monkeypatch):
        # A hard block with no (or unparseable) `quantity_threshold` still enforces routing, so the
        # budget stays offerable — the tier prompt just omits the dollar hint.
        self._stub(
            monkeypatch,
            {
                "workspace_ai_gateway_budgets": [
                    {
                        "budget_configuration_id": "b",
                        "display_name": "x",
                        "alert_configurations": [
                            {
                                "scope_type": self.PER_USER,
                                "action_configurations": [{"action_type": self.BLOCK}],
                            }
                        ],
                    }
                ]
            },
        )
        budgets, _ = list_workspace_budgets("https://ws", "token")
        assert budgets[0]["has_per_user_block"] is True
        assert budgets[0]["per_user_threshold"] is None


class TestAllUsersCanUseSchema:
    def _stub(self, monkeypatch, payload, reason=None):
        monkeypatch.setattr(
            db_mod, "_http_get_json", lambda url, token, **kwargs: (payload, reason)
        )

    def test_true_when_account_users_have_use_schema(self, monkeypatch):
        self._stub(
            monkeypatch,
            {
                "privilege_assignments": [
                    {"principal": "account users", "privileges": [{"privilege": "USE_SCHEMA"}]}
                ]
            },
        )
        assert all_users_can_use_schema("https://ws", "tok", "main.default") is True

    def test_true_when_account_users_have_all_privileges(self, monkeypatch):
        self._stub(
            monkeypatch,
            {
                "privilege_assignments": [
                    {"principal": "account users", "privileges": [{"privilege": "ALL_PRIVILEGES"}]}
                ]
            },
        )
        assert all_users_can_use_schema("https://ws", "tok", "main.default") is True

    def test_false_when_no_use_schema(self, monkeypatch):
        # An empty assignment list is what the API returns when the group has no grant on the schema.
        self._stub(monkeypatch, {})
        assert all_users_can_use_schema("https://ws", "tok", "main.tien_le") is False

    def test_false_when_only_unrelated_privileges(self, monkeypatch):
        self._stub(
            monkeypatch,
            {
                "privilege_assignments": [
                    {"principal": "account users", "privileges": [{"privilege": "MANAGE"}]}
                ]
            },
        )
        assert all_users_can_use_schema("https://ws", "tok", "main.default") is False

    def test_none_when_the_call_fails(self, monkeypatch):
        self._stub(monkeypatch, None, reason="HTTP 403 Forbidden")
        assert all_users_can_use_schema("https://ws", "tok", "main.default") is None

    def test_none_on_unexpected_shape(self, monkeypatch):
        self._stub(monkeypatch, [])
        assert all_users_can_use_schema("https://ws", "tok", "main.default") is None

    def test_requests_the_account_users_principal(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(
            db_mod,
            "_http_get_json",
            lambda url, token, timeout=30: (seen.setdefault("url", url), ({}, None))[1],
        )
        all_users_can_use_schema("https://ws", "tok", "main.tien_le")
        assert "effective-permissions/schema/main.tien_le" in seen["url"]
        assert "principal=account%20users" in seen["url"]


class TestBearerCommand:
    """``DATABRICKS_BEARER_COMMAND`` is the command form of the static
    ``DATABRICKS_BEARER`` hatch, for callers whose bearer expires and has to be
    re-minted mid-session (an external credential broker, a sidecar)."""

    def _env(self, tmp_path, monkeypatch, command: str | None):
        """Patch in an env with a recording fake `databricks` on PATH.

        The fake would happily serve a token, so any test asserting the marker
        is absent is asserting the OAuth path was never reached.
        """
        marker = tmp_path / "cli-calls"
        write_fake_executable(
            tmp_path,
            "databricks",
            f"with Path({str(marker)!r}).open('a') as fh:\n"
            "    fh.write('called\\n')\n"
            'print(json.dumps({"access_token": "oauth-token", "token_type": "Bearer"}))',
        )
        path = os.environ.get("PATH", "")
        env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{path}"}
        env.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        env.pop("DATABRICKS_BEARER", None)
        env.pop("DATABRICKS_BEARER_COMMAND", None)
        if command is not None:
            env["DATABRICKS_BEARER_COMMAND"] = command
        monkeypatch.setattr("os.environ", env)
        return marker

    def _broker(self, tmp_path, body: str) -> str:
        """A bearer-minting command; returns the DATABRICKS_BEARER_COMMAND string."""
        # cmd.exe mangles a quoted program paired with quoted args, so quote only when needed.
        path = write_fake_executable(tmp_path, "broker", body)
        return f'"{path}"' if " " in path else path

    def test_serves_the_command_output_without_touching_the_cli(
        self, tmp_path, monkeypatch, metrics_recorder
    ):
        broker = self._broker(tmp_path, 'print("brokered-token")')
        marker = self._env(tmp_path, monkeypatch, broker)

        assert get_databricks_token(WS) == "brokered-token"
        assert not marker.exists()

        [(_, labels)] = metric_observations(
            metrics_recorder, metrics.DATABRICKS_TOKEN_FETCH_DURATION_MS
        )
        assert labels["token_source"] == "command"
        assert labels["in_process_cache_hit"] is False

    def test_reruns_the_command_on_every_fetch(self, tmp_path, monkeypatch):
        # The whole point: a static env var cannot be rewritten in a running
        # process, so an expiring bearer has to be re-minted per fetch.
        counter = tmp_path / "mints"
        counter.write_text("0")
        broker = self._broker(
            tmp_path,
            f"mints = Path({str(counter)!r})\n"
            "n = int(mints.read_text()) + 1\n"
            "mints.write_text(str(n))\n"
            'print(f"token-{n}")',
        )
        self._env(tmp_path, monkeypatch, broker)

        assert get_databricks_token(WS) == "token-1"
        assert get_databricks_token(WS) == "token-2"

    def test_passes_arguments_without_a_shell(self, tmp_path, monkeypatch):
        # Argv is split without a shell on every platform.
        seen = tmp_path / "args"
        broker = self._broker(
            tmp_path,
            f"Path({str(seen)!r}).write_text(sys.argv[1] + ':' + sys.argv[2])\nprint(\"tok\")",
        )
        self._env(tmp_path, monkeypatch, f'{broker} --coords "a path"')

        assert get_databricks_token(WS) == "tok"
        assert seen.read_text() == "--coords:a path"

    def test_windows_hands_the_command_line_over_verbatim(self, tmp_path, monkeypatch):
        # CreateProcess splits the string itself. shlex's POSIX rules would turn
        # `C:\bin\broker.exe` into `C:binbroker.exe`, and posix=False would keep
        # the quotes around a path containing spaces.
        self._env(tmp_path, monkeypatch, r"C:\bin\broker.exe --arg")
        monkeypatch.setattr(db_mod.os, "name", "nt")
        seen = {}

        def fake_run(args, **kwargs):
            seen["args"] = args
            return subprocess.CompletedProcess(args, 0, stdout="win-token\n", stderr="")

        monkeypatch.setattr(db_mod, "run", fake_run)

        assert get_databricks_token(WS) == "win-token"
        assert seen["args"] == r"C:\bin\broker.exe --arg"

    def test_fails_closed_when_the_command_prints_no_token(self, tmp_path, monkeypatch):
        # Exit 0 with an empty stdout. Falling through to OAuth would report a
        # misleading stale-login error: a broker-backed profile carries no OAuth
        # cache to refresh. Stderr rides along so the error names a cause.
        broker = self._broker(tmp_path, 'print("nothing to vend", file=sys.stderr)')
        marker = self._env(tmp_path, monkeypatch, broker)

        with pytest.raises(RuntimeError, match="printed no token") as excinfo:
            get_databricks_token(WS)
        assert "nothing to vend" in str(excinfo.value)
        assert not marker.exists()

    def test_fails_closed_when_the_command_exits_non_zero(self, tmp_path, monkeypatch):
        # Stdout on a failing command is a diagnostic, not a bearer. Forwarding it
        # would only resurface as a 401 far from the real cause.
        broker = self._broker(tmp_path, 'print("broker unreachable")\nsys.exit(7)')
        marker = self._env(tmp_path, monkeypatch, broker)

        with pytest.raises(RuntimeError, match="exited 7"):
            get_databricks_token(WS)
        assert not marker.exists()

    def test_reports_an_unrunnable_command(self, tmp_path, monkeypatch):
        self._env(tmp_path, monkeypatch, str(tmp_path / "does-not-exist"))

        with pytest.raises(RuntimeError, match="could not be run"):
            get_databricks_token(WS)

    def test_static_bearer_still_wins(self, tmp_path, monkeypatch):
        broker = self._broker(tmp_path, 'print("brokered-token")')
        self._env(tmp_path, monkeypatch, broker)
        os.environ["DATABRICKS_BEARER"] = "ci-bearer"

        assert get_databricks_token(WS) == "ci-bearer"

    def test_has_valid_auth_short_circuits(self, tmp_path, monkeypatch):
        # Otherwise `ensure_databricks_auth` probes the CLI and can open a browser.
        marker = self._env(tmp_path, monkeypatch, self._broker(tmp_path, 'print("tok")'))

        assert db_mod.has_valid_databricks_auth(WS) is True
        assert not marker.exists()


class TestWalkCatalogSchemasCancellation:
    def _fake_paginated(self, n_schemas):
        def impl(url, token, *, items_key, extra_params=None, **kwargs):
            if items_key == "catalogs":
                return [{"name": "main"}], None
            if items_key == "schemas":
                return [{"name": f"s{i}"} for i in range(n_schemas)], None
            return [], None

        return impl

    def test_cancel_event_stops_walk_during_probing(self, monkeypatch):
        N = 50
        monkeypatch.setattr(db_mod, "_paginated_json_items", self._fake_paginated(N))

        cancel_event = threading.Event()
        probe_calls: list[tuple[str, str]] = []

        def slow_probe(cat, schema):
            probe_calls.append((cat, schema))
            cancel_event.set()
            time.sleep(0.2)
            return f"{cat}.{schema}"

        collected = []
        start = time.monotonic()
        db_mod.walk_catalog_schemas(
            WS,
            "tok",
            deadline=start + 60.0,
            probe=slow_probe,
            collect=lambda result, done, total: collected.append(result),
            cancel_event=cancel_event,
        )
        assert probe_calls
        assert len(probe_calls) < N
        assert time.monotonic() - start < 5.0

    def test_deadline_stops_walk_promptly(self, monkeypatch):
        N = 50
        monkeypatch.setattr(db_mod, "_paginated_json_items", self._fake_paginated(N))

        collected = []

        def slow_probe(cat, schema):
            time.sleep(0.5)
            return f"{cat}.{schema}"

        start = time.monotonic()
        reason = db_mod.walk_catalog_schemas(
            WS,
            "tok",
            deadline=start + 0.1,
            probe=slow_probe,
            collect=lambda result, done, total: collected.append(result),
        )
        assert time.monotonic() - start < 1.5
        assert len(collected) < N
        assert reason == "deadline exceeded while listing UC schemas"

    def test_all_probes_collected_on_full_success(self, monkeypatch):
        N = 20
        monkeypatch.setattr(db_mod, "_paginated_json_items", self._fake_paginated(N))

        collected = []
        reason = db_mod.walk_catalog_schemas(
            WS,
            "tok",
            deadline=time.monotonic() + 60.0,
            probe=lambda cat, schema: f"{cat}.{schema}",
            collect=lambda result, done, total: collected.append(result),
        )
        assert reason is None
        assert len(collected) == N

    def test_raising_probes_are_skipped_not_stalled(self, monkeypatch):
        N = 10
        monkeypatch.setattr(db_mod, "_paginated_json_items", self._fake_paginated(N))

        def probe(cat, schema):
            if int(schema[1:]) % 2 == 0:
                raise RuntimeError("probe failure")
            return f"{cat}.{schema}"

        collected = []
        reason = db_mod.walk_catalog_schemas(
            WS,
            "tok",
            deadline=time.monotonic() + 60.0,
            probe=probe,
            collect=lambda result, done, total: collected.append(result),
        )
        assert reason is None
        assert len(collected) == N // 2
        assert all("." in r for r in collected)


class TestMcpServiceNeedsConnectionLogin:
    """`mcp_service_needs_connection_login` classifies whether an mcp-service needs a per-user
    connection sign-in (from its source_connection's securable_kind)."""

    def _mock_http(self, monkeypatch, details=None, err=None):
        monkeypatch.setattr(db_mod, "_http_get_json", lambda url, token, **k: (details, err))

    def test_true_for_oauth_u2m_connection(self, monkeypatch):
        self._mock_http(
            monkeypatch,
            details={
                "config": {
                    "source_connection": {"securable_kind": "CONNECTION_HTTP_OAUTH_U2M_MAPPING"}
                }
            },
        )
        assert db_mod.mcp_service_needs_connection_login(WS, "t", "system.ai.github") is True

    def test_false_when_no_source_connection(self, monkeypatch):
        # e.g. system.ai.web_search: no backing connection, so no per-user login (AIGTWY-4856).
        self._mock_http(monkeypatch, details={"config": {"internal": {}}})
        assert db_mod.mcp_service_needs_connection_login(WS, "t", "system.ai.web_search") is False

    def test_false_for_non_u2m_kind(self, monkeypatch):
        self._mock_http(
            monkeypatch,
            details={"config": {"source_connection": {"securable_kind": "CONNECTION_MYSQL"}}},
        )
        assert db_mod.mcp_service_needs_connection_login(WS, "t", "system.ai.pg") is False

    def test_false_on_lookup_error(self, monkeypatch):
        # Safe default: an unreachable API must not push a service into an OAuth flow.
        self._mock_http(monkeypatch, details=None, err="HTTP 500")
        assert db_mod.mcp_service_needs_connection_login(WS, "t", "system.ai.github") is False


class TestMcpServiceConnectionProblem:
    """`mcp_service_connection_problem` reports a deleted or broken source connection."""

    def _mock_http(self, monkeypatch, details=None, err=None):
        urls: list[str] = []

        def fake_get(url, token, **kwargs):
            urls.append(url)
            return details, err

        monkeypatch.setattr(db_mod, "_http_get_json", fake_get)
        return urls

    def test_deleted_connection(self, monkeypatch):
        urls = self._mock_http(
            monkeypatch,
            details={"config": {"source_connection": {"status": "ACTIVE", "is_deleted": True}}},
        )
        problem, reason = db_mod.mcp_service_connection_problem(WS, "t", "main.tools.linear")
        assert problem is not None and "deleted" in problem
        assert reason is None
        assert urls == [f"{WS}/api/2.1/unity-catalog/mcp-services/main.tools.linear"]

    @pytest.mark.parametrize("status", ["FAILED", "DEGRADED", "DELETING"])
    def test_broken_status(self, monkeypatch, status):
        self._mock_http(monkeypatch, details={"config": {"source_connection": {"status": status}}})
        problem, reason = db_mod.mcp_service_connection_problem(WS, "t", "main.tools.linear")
        assert problem is not None and status in problem
        assert reason is None

    @pytest.mark.parametrize("status", ["ACTIVE", "PROVISIONING", "UPDATING", "STATE_UNSPECIFIED"])
    def test_usable_or_transient_status(self, monkeypatch, status):
        self._mock_http(monkeypatch, details={"config": {"source_connection": {"status": status}}})
        assert db_mod.mcp_service_connection_problem(WS, "t", "main.tools.linear") == (None, None)

    @pytest.mark.parametrize(
        "details",
        [{"config": {"source_connection": {}}}, {"config": {"internal": {}}}, {}],
    )
    def test_missing_status_or_connection(self, monkeypatch, details):
        self._mock_http(monkeypatch, details=details)
        assert db_mod.mcp_service_connection_problem(WS, "t", "system.ai.web_search") == (
            None,
            None,
        )

    def test_lookup_failure_returns_reason(self, monkeypatch):
        self._mock_http(monkeypatch, details=None, err="HTTP 500 Server Error")
        assert db_mod.mcp_service_connection_problem(WS, "t", "main.tools.linear") == (
            None,
            "HTTP 500 Server Error",
        )


class TestRunDecodesUtf8:
    @staticmethod
    def _force_cp1252_default(monkeypatch):
        real_run = db_mod.subprocess.run

        def run_with_cp1252_default(*args, **kwargs):
            if kwargs.get("text") and "encoding" not in kwargs:
                kwargs["encoding"] = "cp1252"
            return real_run(*args, **kwargs)

        monkeypatch.setattr(db_mod.subprocess, "run", run_with_cp1252_default)

    def test_text_mode_decodes_utf8_even_when_locale_defaults_to_cp1252(self, monkeypatch):
        # Force the dependency's omitted encoding to behave like Windows on every host.
        self._force_cp1252_default(monkeypatch)
        script = r"import sys; sys.stdout.buffer.write('“ok”'.encode('utf-8'))"
        result = db_mod.run([sys.executable, "-c", script], capture_output=True, text=True)
        assert result.stdout == "“ok”"

    def test_binary_mode_is_unchanged(self, monkeypatch):
        self._force_cp1252_default(monkeypatch)
        script = r"import sys; sys.stdout.buffer.write(b'\xff')"
        result = db_mod.run([sys.executable, "-c", script], capture_output=True)
        assert result.stdout == b"\xff"


class TestRunStdin:
    def _capture_kwargs(self, monkeypatch) -> dict:
        seen: dict = {}

        def fake_run(args, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(args, 0, "", "")

        monkeypatch.setattr(db_mod.subprocess_cross_os, "run", fake_run)
        return seen

    def test_captured_commands_do_not_inherit_stdin(self, monkeypatch):
        # A child sharing a stdin pipe that another thread is reading hangs on Windows.
        seen = self._capture_kwargs(monkeypatch)
        db_mod.run(["databricks", "auth", "token"], capture_output=True, text=True)
        assert seen["stdin"] is subprocess.DEVNULL

    def test_interactive_commands_keep_stdin(self, monkeypatch):
        seen = self._capture_kwargs(monkeypatch)
        db_mod.run(["databricks", "auth", "login"])
        assert "stdin" not in seen


def test_importing_the_cli_does_not_load_the_databricks_sdk():
    # The SDK costs ~1 s to import, and every `ug` command (including each auth-token refresh)
    # imports the CLI.
    result = subprocess.run(
        [sys.executable, "-c", "import sys, ucode.cli; print('databricks.sdk' in sys.modules)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "False"


class TestSharedHostProfiles:
    SHARED = "https://acme.cloud.databricks.com"
    ENTRIES = [
        {"name": "other", "host": "https://acme.cloud.databricks.com", "workspace_id": "222"},
        {"name": "mine", "host": "https://acme.cloud.databricks.com/", "workspace_id": "111"},
        {"name": "pat", "host": "https://acme.cloud.databricks.com", "auth_type": "pat"},
    ]

    def test_prefers_the_workspace_profile(self, monkeypatch):
        monkeypatch.setattr(db_mod, "list_profile_entries", lambda: self.ENTRIES)
        assert db_mod.find_profile_name_for_workspace(self.SHARED, "111") == "mine"

    def test_falls_back_to_another_profile_on_the_host(self, monkeypatch):
        monkeypatch.setattr(db_mod, "list_profile_entries", lambda: self.ENTRIES)
        assert db_mod.find_profile_name_for_workspace(self.SHARED, "333") == "other"

    def test_without_an_id_matches_by_host(self, monkeypatch):
        monkeypatch.setattr(db_mod, "find_profile_name_for_host", lambda ws: "first")
        assert db_mod.find_profile_name_for_workspace(self.SHARED, None) == "first"

    def _capture_login(self, monkeypatch, entries):
        calls = []
        monkeypatch.setattr(db_mod, "list_profile_entries", lambda **kw: entries)
        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", lambda cmd, **kwargs: calls.append(cmd))
        return calls

    def test_first_login_names_a_profile_and_selects_the_workspace(self, monkeypatch):
        calls = self._capture_login(monkeypatch, [{"name": "ug-acme", "host": "https://x.com"}])
        db_mod.run_databricks_login(self.SHARED, workspace_id="111")
        assert calls == [
            [
                "databricks",
                "auth",
                "login",
                "--host",
                f"{self.SHARED}?w=111",
                "--profile",
                "ug-acme-2",
            ]
        ]

    @pytest.mark.parametrize(
        ("profile", "workspace_id", "login_id", "login_profile"),
        [
            (None, "111", "111", "mine"),
            ("mine", "222", "111", "mine"),
            (None, "333", "222", "other"),
            ("new", "333", "333", "new"),
        ],
    )
    def test_login_preserves_existing_profile_workspace(
        self, monkeypatch, profile, workspace_id, login_id, login_profile
    ):
        calls = self._capture_login(monkeypatch, self.ENTRIES)
        db_mod.run_databricks_login(self.SHARED, profile, workspace_id=workspace_id)
        assert calls == [
            [
                "databricks",
                "auth",
                "login",
                "--host",
                f"{self.SHARED}?w={login_id}",
                "--profile",
                login_profile,
            ]
        ]

    def test_classic_login_argv_is_unchanged(self, monkeypatch):
        calls = self._capture_login(monkeypatch, [])
        monkeypatch.setattr(db_mod, "find_profile_name_for_host", lambda ws: None)
        db_mod.run_databricks_login("https://dbc-1.cloud.databricks.com")
        assert calls == [
            ["databricks", "auth", "login", "--host", "https://dbc-1.cloud.databricks.com"]
        ]

    @pytest.mark.parametrize("saved_id", [None, "222"])
    def test_login_rejects_profile_on_another_host(self, monkeypatch, saved_id):
        calls = self._capture_login(
            monkeypatch,
            [{"name": "mine", "host": "https://other.databricks.com", "workspace_id": saved_id}],
        )
        with pytest.raises(RuntimeError, match="different host"):
            db_mod.run_databricks_login(self.SHARED, "mine", workspace_id="111")
        assert calls == []

    def test_failed_profile_listing_never_starts_login(self, monkeypatch):
        calls = []

        def fail_listing(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unreadable config")

        monkeypatch.setattr(db_mod, "databricks_cli_path", lambda: "databricks")
        monkeypatch.setattr(db_mod, "run", fail_listing)
        with pytest.raises(RuntimeError, match="Could not read Databricks profiles"):
            db_mod.run_databricks_login(self.SHARED, workspace_id="111")
        assert calls and all(cmd[1:3] == ["auth", "profiles"] for cmd in calls)


class TestModelServiceDestinationModels:
    def test_zero_share_fallbacks_are_disabled_for_every_consumer(self):
        """A fallback with an explicit zero traffic share never serves a request.

        Every consumer of the shared fallback helper drops it: provider
        discovery stops listing its provider, the pay-per-token-only
        destination check stops returning None because of it, and the relay
        lookup below never relays through its provider. A fallback without a
        share, or with a non-numeric share, stays as before.
        """

        def external(model, provider="main.team.provider", **kwargs):
            return {
                "external_model_config": {
                    "model_provider_service": f"model-provider-services/{provider}",
                    "target": {"model": model},
                },
                **kwargs,
            }

        service = {
            "config": {
                "routing": {
                    "destinations": [external("gpt-6-luna", traffic_percentage=100)],
                    "fallback": {
                        "destinations": [
                            external("gpt-4o", provider="zero.team.provider", traffic_percentage=0),
                            external(
                                "gpt-6-sol", provider="zero.float.provider", traffic_percentage=0.0
                            ),
                            external("gpt-6-astra", provider="shared.team.provider"),
                            external(
                                "gpt-4o-mini",
                                provider="string.team.provider",
                                traffic_percentage="0",
                            ),
                        ]
                    },
                }
            }
        }

        # The 0 and 0.0 fallbacks are skipped; the share-less and "0"-string
        # fallbacks count, so their providers stay discoverable.
        assert db_mod._model_service_providers(service) == [
            "main.team.provider",
            "shared.team.provider",
            "string.team.provider",
        ]
        assert db_mod.model_service_destination_models(service) == [
            "gpt-6-luna",
            "gpt-6-astra",
            "gpt-4o-mini",
        ]

        pay_per_token = {
            "config": {
                "routing": {
                    "destinations": [{"pay_per_token_config": {"model": "models/gpt-6-luna"}}],
                    "fallback": {
                        "destinations": [
                            external("gpt-4o", provider="zero.team.provider", traffic_percentage=0)
                        ]
                    },
                    "budget_fallbacks": [
                        {
                            "destination": external(
                                "gpt-4o", provider="zero.budget", traffic_percentage=0
                            )
                        }
                    ],
                }
            }
        }
        assert db_mod._model_service_providers(pay_per_token) == []
        # The zeroed external fallback is dropped before the pay-per-token
        # check, so it no longer forces the whole resolution to None.
        assert db_mod.model_service_destination_models(pay_per_token, pay_per_token_only=True) == [
            "gpt-6-luna"
        ]
        # A live external fallback still is not pay-per-token billing.
        live_external = {
            "config": {
                "routing": {
                    "destinations": [{"pay_per_token_config": {"model": "models/gpt-6-luna"}}],
                    "fallback": {
                        "destinations": [external("gpt-4o", provider="live.team.provider")]
                    },
                }
            }
        }
        assert (
            db_mod.model_service_destination_models(live_external, pay_per_token_only=True) is None
        )

    def test_malformed_primary_keeps_known_relay_providers_but_not_catalog_identity(self):
        service = {
            "config": {
                "routing": {
                    "destinations": [
                        None,
                        {
                            "traffic_percentage": 100,
                            "external_model_config": {
                                "model_provider_service": "model-provider-services/main.team.provider",
                                "target": {"model": "gpt-6-luna"},
                            },
                        },
                    ]
                }
            }
        }

        assert db_mod.model_service_primary_providers(service) == ["main.team.provider"]
        assert db_mod.model_service_destination_models(service) is None

    def test_single_primary_without_traffic_is_live_for_both_consumers(self):
        service = {
            "config": {
                "routing": {
                    "destinations": [
                        {
                            "external_model_config": {
                                "model_provider_service": "model-provider-services/main.team.provider",
                                "target": {"model": "gpt-6-luna"},
                            }
                        }
                    ]
                }
            }
        }

        assert db_mod.model_service_primary_providers(service) == ["main.team.provider"]
        assert db_mod.model_service_destination_models(service) == ["gpt-6-luna"]

    @pytest.mark.parametrize(
        "destination,expected",
        [
            ({"external_model_config": {"target": {"model": "gpt-6-luna"}}}, "gpt-6-luna"),
            (
                {"pay_per_token_config": {"model": "models/system.ai.gpt-6-luna"}},
                "system.ai.gpt-6-luna",
            ),
        ],
    )
    def test_reads_model_identity_from_each_destination_type(self, destination, expected):
        service = {"config": {"routing": {"destinations": [destination]}}}
        assert db_mod.model_service_destination_models(service) == [expected]

    def test_includes_error_and_budget_fallbacks_but_ignores_idle_and_deleted(self):
        def external(model, **kwargs):
            return {"external_model_config": {"target": {"model": model}}, **kwargs}

        service = {
            "config": {
                "routing": {
                    "destinations": [
                        external("gpt-6-luna", traffic_percentage=100),
                        external("gpt-4o", traffic_percentage=0),
                        external("gpt-4o", traffic_percentage=100, is_deleted=True),
                    ],
                    "fallback": {
                        "destinations": [
                            external("gpt-6-astra"),
                            external("gpt-4o", is_deleted=True),
                        ]
                    },
                    "budget_fallbacks": [{"destination": external("gpt-6-sol")}],
                }
            }
        }

        assert db_mod.model_service_destination_models(service) == [
            "gpt-6-luna",
            "gpt-6-astra",
            "gpt-6-sol",
        ]

    @pytest.mark.parametrize(
        "service",
        [
            {},
            {"config": None},
            {"config": {"routing": {"destinations": []}}},
            {"config": {"routing": {"destinations": [{"external_model_config": {"target": {}}}]}}},
            {"config": {"routing": {"destinations": [{"pay_per_token_config": {"model": 123}}]}}},
            {"config": {"routing": {"destinations": [{"traffic_percentage": "100"}]}}},
            {
                "config": {
                    "routing": {
                        "destinations": [
                            {
                                "provisioned_throughput_config": {
                                    "model_serving_endpoint": "serving-endpoints/custom"
                                }
                            }
                        ]
                    }
                }
            },
        ],
    )
    def test_incomplete_identity_is_not_inferred(self, service):
        assert db_mod.model_service_destination_models(service) is None


class TestModelServicesNeedSubscriptionRelay:
    """A static model-service list launches relayed when a service routes to a relayed MPS."""

    @pytest.fixture(autouse=True)
    def _fresh_cache(self):
        db_mod.clear_model_services_cache()
        yield
        db_mod.clear_model_services_cache()

    @staticmethod
    def _service(name: str, *destinations: dict) -> dict:
        return {
            "name": f"model-services/{name}",
            "config": {"routing": {"destinations": list(destinations)}},
        }

    @staticmethod
    def _external(mps: str, traffic: int = 100) -> dict:
        return {
            "destination_type": "DESTINATION_TYPE_EXTERNAL_FOUNDATION_MODEL",
            "traffic_percentage": traffic,
            "external_model_config": {"model_provider_service": f"model-provider-services/{mps}"},
        }

    @staticmethod
    def _hosted(model: str) -> dict:
        return {
            "destination_type": "DESTINATION_TYPE_PAY_PER_TOKEN_FOUNDATION_MODEL",
            "traffic_percentage": 100,
            "pay_per_token_config": {"model": f"models/{model}"},
        }

    @staticmethod
    def _mps(name: str, *, relayed: bool, provider_type: str = "anthropic") -> dict:
        return {"name": name, "provider_type": provider_type, "relayed": relayed}

    def _patch(
        self,
        monkeypatch,
        services: dict,
        relayed: set[str],
        *,
        openai: frozenset[str] = frozenset(),
    ) -> list[tuple[str, float]]:
        calls: list[tuple[str, float]] = []

        def get_service(name, _ws, _token, *, timeout):
            calls.append((name, timeout))
            return (services.get(name), None if name in services else "404")

        monkeypatch.setattr(db_mod, "get_model_service", get_service)
        monkeypatch.setattr(
            db_mod,
            "get_model_provider_service",
            lambda name, _ws, _token, *, timeout: (
                self._mps(
                    name,
                    relayed=name in relayed,
                    provider_type="openai" if name in openai else "anthropic",
                ),
                None,
            ),
        )
        return calls

    def test_service_on_a_relayed_provider_needs_the_relay(self, monkeypatch):
        calls = self._patch(
            monkeypatch,
            {
                "main.default.oss": self._service(
                    "main.default.oss", self._hosted("system.ai.kimi")
                ),
                "main.default.sonnet": self._service(
                    "main.default.sonnet", self._external("main.default.anthropic")
                ),
            },
            {"main.default.anthropic"},
        )
        assert db_mod.model_services_need_subscription_relay(
            "https://ws", "tok", ["main.default.oss", "main.default.sonnet[1m]"]
        )
        # Lookups use the short relay timeout, not the 30s default.
        assert {timeout for _name, timeout in calls} == {db_mod._RELAY_LOOKUP_TIMEOUT_S}

    def test_hosted_api_key_and_missing_services_are_not_relayed(self, monkeypatch):
        calls = self._patch(
            monkeypatch,
            {
                "main.default.keyed": self._service(
                    "main.default.keyed",
                    self._external("main.default.keyed-mps"),
                    # Idle or deleted destinations on a relayed provider don't count.
                    self._external("main.default.anthropic", traffic=0),
                    {**self._external("main.default.anthropic"), "is_deleted": True},
                ),
            },
            {"main.default.anthropic"},
        )
        lookup = db_mod.model_service_relay_lookup
        assert (
            lookup("https://ws", "tok", "system.ai.claude-sonnet-5-5")
            is db_mod.RelayLookup.NOT_RELAYED
        )
        assert lookup("https://ws", "tok", "main.default.keyed") is db_mod.RelayLookup.NOT_RELAYED
        assert lookup("https://ws", "tok", "main.default.gone") is db_mod.RelayLookup.UNKNOWN
        # system.* ids are never looked up, and a confirmed answer is cached.
        lookup("https://ws", "tok", "main.default.keyed")
        assert [name for name, _timeout in calls] == ["main.default.keyed", "main.default.gone"]

    def test_a_zero_share_fallback_never_relays_its_provider(self, monkeypatch):
        """A disabled fallback's provider cannot make the launch relayed.

        The Codex relay lookup includes fallbacks, but a fallback with an
        explicit zero traffic share never serves a request, so its relayed
        provider is skipped exactly like a disabled primary's. A fallback with
        traffic still relays.
        """

        def service(traffic: int) -> dict:
            return {
                "name": "model-services/main.default.sonnet",
                "config": {
                    "routing": {
                        "destinations": [self._external("main.default.anthropic")],
                        "fallback": {
                            "destinations": [
                                self._external("main.default.chatgpt", traffic=traffic)
                            ]
                        },
                    }
                },
            }

        self._patch(
            monkeypatch,
            {"main.default.sonnet": service(0)},
            {"main.default.chatgpt"},
            openai=frozenset({"main.default.chatgpt"}),
        )
        lookup = db_mod.codex_model_service_relay_lookup
        assert (
            lookup("https://ws", "tok", "main.default.sonnet", use_cache=False)
            is db_mod.RelayLookup.NOT_RELAYED
        )
        self._patch(
            monkeypatch,
            {"main.default.sonnet": service(100)},
            {"main.default.chatgpt"},
            openai=frozenset({"main.default.chatgpt"}),
        )
        assert (
            lookup("https://ws", "tok", "main.default.sonnet", use_cache=False)
            is db_mod.RelayLookup.RELAYED
        )

    def test_relayed_openai_provider_does_not_need_the_claude_relay(self, monkeypatch):
        self._patch(
            monkeypatch,
            {
                "main.default.gpt": self._service(
                    "main.default.gpt", self._external("main.default.chatgpt")
                )
            },
            {"main.default.chatgpt"},
            openai=frozenset({"main.default.chatgpt"}),
        )
        assert not db_mod.model_services_need_subscription_relay(
            "https://ws", "tok", ["main.default.gpt"]
        )

    def test_failed_lookup_waits_before_retrying_then_recovers(self, monkeypatch):
        service = self._service("main.default.sonnet", self._external("main.default.anthropic"))
        outcomes = iter([(None, "503"), (service, None)])
        calls: list[str] = []

        def get_service(name, *_a, timeout):
            calls.append(name)
            return next(outcomes)

        now = [1000.0]
        monkeypatch.setattr(db_mod.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(db_mod, "get_model_service", get_service)
        monkeypatch.setattr(
            db_mod,
            "get_model_provider_service",
            lambda name, *_a, timeout: (self._mps(name, relayed=True), None),
        )
        lookup = db_mod.model_service_relay_lookup
        assert lookup("https://ws", "tok", "main.default.sonnet") is db_mod.RelayLookup.UNKNOWN
        # Within the retry window the failure is reused, so a per-request caller isn't stalled.
        now[0] += db_mod._RELAY_LOOKUP_RETRY_AFTER_S - 1
        assert lookup("https://ws", "tok", "main.default.sonnet") is db_mod.RelayLookup.UNKNOWN
        assert calls == ["main.default.sonnet"]
        now[0] += 2
        assert lookup("https://ws", "tok", "main.default.sonnet") is db_mod.RelayLookup.RELAYED
        assert calls == ["main.default.sonnet", "main.default.sonnet"]

    def test_failed_provider_lookup_is_unknown(self, monkeypatch):
        service = self._service("main.default.sonnet", self._external("main.default.anthropic"))
        monkeypatch.setattr(db_mod, "get_model_service", lambda *_a, timeout: (service, None))
        monkeypatch.setattr(
            db_mod, "get_model_provider_service", lambda *_a, timeout: (None, "timeout")
        )
        assert (
            db_mod.model_service_relay_lookup("https://ws", "tok", "main.default.sonnet")
            is db_mod.RelayLookup.UNKNOWN
        )

    def test_relay_candidates_are_custom_three_part_names(self):
        models = [
            "system.ai.kimi",
            "main.default.sonnet[1m]",
            "main.default.mps.claude-sonnet-5-5",
            "claude-sonnet-5-5",
            "main.default.oss",
        ]
        assert db_mod.custom_model_services(models) == [
            "main.default.sonnet[1m]",
            "main.default.oss",
        ]
        assert db_mod.subscription_relay_candidates(models) == [
            "main.default.sonnet[1m]",
            "main.default.mps.claude-sonnet-5-5",
            "main.default.oss",
        ]

    @pytest.mark.parametrize(
        "relayed,provider_type,expected",
        [
            (True, "anthropic", db_mod.RelayLookup.RELAYED),
            (False, "anthropic", db_mod.RelayLookup.NOT_RELAYED),
            (True, "openai", db_mod.RelayLookup.NOT_RELAYED),
        ],
    )
    def test_provider_qualified_target_uses_provider_auth(
        self, monkeypatch, relayed, provider_type, expected
    ):
        calls = self._patch(
            monkeypatch,
            {},
            {"main.default.mps"} if relayed else set(),
            openai=frozenset({"main.default.mps"}) if provider_type == "openai" else frozenset(),
        )
        assert (
            db_mod.model_service_relay_lookup(
                "https://ws", "tok", "main.default.mps.claude-sonnet-4.6[1m]"
            )
            is expected
        )
        assert not calls, "Provider-qualified models must not be fetched as model services"

    def test_provider_qualified_target_preserves_failed_lookup(self, monkeypatch):
        monkeypatch.setattr(
            db_mod, "get_model_provider_service", lambda *_a, timeout: (None, "timeout")
        )
        assert (
            db_mod.model_service_relay_lookup(
                "https://ws", "tok", "main.default.mps.claude-haiku-4-5"
            )
            is db_mod.RelayLookup.UNKNOWN
        )

    @pytest.mark.parametrize(
        "relayed,provider_type,expected",
        [
            (True, "anthropic", db_mod.RelayLookup.RELAYED),
            (False, "anthropic", db_mod.RelayLookup.NOT_RELAYED),
            (True, "openai", db_mod.RelayLookup.NOT_RELAYED),
        ],
    )
    def test_provider_targets_share_metadata_within_each_workspace(
        self, monkeypatch, relayed, provider_type, expected
    ):
        provider = "main.default.mps"
        get_provider = Mock(
            return_value=(self._mps(provider, relayed=relayed, provider_type=provider_type), None)
        )
        monkeypatch.setattr(db_mod, "get_model_provider_service", get_provider)
        for workspace in ("https://ws", "https://other-ws"):
            for target in ("claude-haiku-5-5", "claude-sonnet-4.6[1m]"):
                assert (
                    db_mod.model_service_relay_lookup(workspace, "tok", f"{provider}.{target}")
                    is expected
                )
        assert get_provider.call_count == 2
        assert [call.args[:2] for call in get_provider.call_args_list] == [
            (provider, "https://ws"),
            (provider, "https://other-ws"),
        ]

    def test_provider_targets_share_failure_backoff_and_recovery(self, monkeypatch):
        provider = "main.default.mps"
        now = [1000.0]
        monkeypatch.setattr(db_mod.time, "monotonic", lambda: now[0])
        get_provider = Mock(
            side_effect=[(None, "timeout"), (self._mps(provider, relayed=True), None)]
        )
        monkeypatch.setattr(db_mod, "get_model_provider_service", get_provider)
        lookup = db_mod.model_service_relay_lookup
        assert (
            lookup("https://ws", "tok", f"{provider}.claude-haiku-5-5")
            is db_mod.RelayLookup.UNKNOWN
        )
        now[0] += db_mod._RELAY_LOOKUP_RETRY_AFTER_S - 1
        assert (
            lookup("https://ws", "tok", f"{provider}.claude-sonnet-4.6[1m]")
            is db_mod.RelayLookup.UNKNOWN
        )
        assert get_provider.call_count == 1
        now[0] += 2
        assert (
            lookup("https://ws", "tok", f"{provider}.claude-sonnet-4.6[1m]")
            is db_mod.RelayLookup.RELAYED
        )
        assert (
            lookup("https://ws", "tok", f"{provider}.claude-haiku-5-5")
            is db_mod.RelayLookup.RELAYED
        )
        assert get_provider.call_count == 2

    def test_provider_and_model_service_cache_entries_stay_distinct(self, monkeypatch):
        name = "main.default.shared"
        self._patch(
            monkeypatch, {name: self._service(name, self._hosted("system.ai.kimi"))}, {name}
        )
        lookup = db_mod.model_service_relay_lookup
        assert lookup("https://ws", "tok", name) is db_mod.RelayLookup.NOT_RELAYED
        assert lookup("https://ws", "tok", f"{name}.claude-haiku-5-5") is db_mod.RelayLookup.RELAYED
        assert lookup("https://ws", "tok", name) is db_mod.RelayLookup.NOT_RELAYED

    def test_codex_and_claude_relay_caches_are_independent(self, monkeypatch):
        self._patch(
            monkeypatch,
            {
                "main.default.gpt": self._service(
                    "main.default.gpt", self._external("main.default.chatgpt")
                )
            },
            {"main.default.chatgpt"},
            openai=frozenset({"main.default.chatgpt"}),
        )
        assert not db_mod.model_services_need_subscription_relay(
            "https://ws", "tok", ["main.default.gpt"]
        )

        assert (
            db_mod.codex_model_service_relay_lookup(
                "https://ws",
                "tok",
                "main.default.gpt",
                use_cache=True,
            )
            is db_mod.RelayLookup.RELAYED
        )

    @pytest.mark.parametrize("budget", [False, True])
    def test_codex_seat_only_in_fallback(self, monkeypatch, budget):
        service = self._service("main.default.gpt", self._hosted("system.ai.gpt"))
        fallback = self._external("main.default.chatgpt")
        routing = service["config"]["routing"]
        if budget:
            routing["budget_fallbacks"] = [{"destination": fallback}]
        else:
            routing["fallback"] = {"destinations": [fallback]}
        self._patch(
            monkeypatch,
            {"main.default.gpt": service},
            {"main.default.chatgpt"},
            openai=frozenset({"main.default.chatgpt"}),
        )
        assert (
            db_mod.codex_model_service_relay_lookup(
                "https://ws",
                "tok",
                "main.default.gpt",
                use_cache=True,
            )
            is db_mod.RelayLookup.RELAYED
        )

    def test_codex_refreshes_relay_detection_on_expiry_or_configure(self, monkeypatch):
        from ucode.agents import codex

        monkeypatch.setattr(codex, "_launch_token", lambda *_: "tok")
        name = "main.default.gpt"
        provider = "main.default.chatgpt"
        relayed = set()
        services = {name: self._service(name, self._external(provider))}
        calls = self._patch(monkeypatch, services, relayed, openai=frozenset({provider}))
        now = 1000.0
        monkeypatch.setattr(db_mod.time, "time", lambda: now)
        monkeypatch.setattr(db_mod.time, "monotonic", lambda: now)
        state = {"workspace": "https://ws"}

        def discover(configuring):
            return codex.relay_model_services(state, [name], configuring=configuring)

        assert discover(False) == []
        relayed.add(provider)
        now += 24 * 60 * 60 - 1
        assert discover(False) == []
        assert len(calls) == 1
        now += 1
        assert discover(False) == [name]
        assert len(calls) == 2
        relayed.clear()
        assert discover(True) == []
        assert len(calls) == 3


def test_model_service_backing_model_reads_the_first_live_foundation_model():
    from ucode.databricks import model_service_backing_model

    service = {
        "config": {
            "routing": {
                "destinations": [
                    {
                        "is_deleted": True,
                        "traffic_percentage": 100,
                        "pay_per_token_config": {"model": "models/system.ai.old"},
                    },
                    {
                        "traffic_percentage": 0,
                        "pay_per_token_config": {"model": "models/system.ai.idle"},
                    },
                    {
                        "traffic_percentage": 100,
                        "external_model_config": {"model_provider_service": "main.x.mps"},
                    },
                    {
                        "traffic_percentage": 100,
                        "pay_per_token_config": {
                            "model": "models/system.ai.databricks-claude-sonnet-4-6"
                        },
                    },
                ]
            }
        }
    }

    assert model_service_backing_model(service) == "system.ai.databricks-claude-sonnet-4-6"
    assert model_service_backing_model({"config": {}}) is None


def test_http_get_reuses_keep_alive_connection(fresh_pooled_client):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class CountingServer(ThreadingHTTPServer):
        daemon_threads = True

        def __init__(self, address, handler):
            self.connection_count = 0
            self.connection_count_lock = threading.Lock()
            super().__init__(address, handler)

        def get_request(self):
            request, address = super().get_request()
            with self.connection_count_lock:
                self.connection_count += 1
            return request, address

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = CountingServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/api"
        for _ in range(2):
            body, reason = db_mod._http_get_bytes(url, "token")
            assert body == b"{}"
            assert reason is None
        assert server.connection_count == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_http_transport_preserves_status_errors(fresh_pooled_client):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/bad":
                status, body = 400, b"Invalid Token"
            elif self.path == "/redirect":
                status, body = 302, b"redirect"
            else:
                status, body = 503, b"unavailable"
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        _, reason = db_mod._http_get_bytes(f"{url}/bad", "token")
        assert reason == "HTTP 400 Bad Request: Invalid Token"
        _, reason = db_mod._http_get_bytes(f"{url}/redirect", "token")
        assert reason == "HTTP 302 Found: redirect"
        _, reason = db_mod._http_get_bytes(f"{url}/failure", "token")
        assert reason == "HTTP 503 Service Unavailable: unavailable"
        with pytest.raises(db_mod.urllib_error.HTTPError) as raised:
            db_mod._http_open(db_mod.urllib_request.Request(f"{url}/failure"), timeout=5)
        assert raised.value.code == 503
        assert raised.value.read() == b"unavailable"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_http_transport_maps_refused_connections_to_network_errors(fresh_pooled_client):
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    _, reason = db_mod._http_get_bytes(f"http://127.0.0.1:{port}/api", "token")
    assert reason is not None
    assert reason.startswith("network error:")
    # Windows words it "[WinError 10061] ... actively refused it".
    assert "refused" in reason.lower()


def test_http_transport_passes_headers_and_timeout(monkeypatch):
    import httpx

    captured = {}

    class Client:
        def send(self, request, *, follow_redirects):
            captured.update(request=request, follow_redirects=follow_redirects)
            return httpx.Response(200, content=b"{}", request=request)

    monkeypatch.setattr(db_mod, "_get_http_client", lambda: Client())
    _force_pooled(monkeypatch)
    body, reason = db_mod._http_get_bytes(
        "https://example.test/api", "token", timeout=1.75, headers={"X-Transport-Test": "yes"}
    )
    assert body == b"{}"
    assert reason is None
    request = captured["request"]
    assert request.extensions["timeout"] == httpx.Timeout(1.75).as_dict()
    assert request.method == "GET"
    assert str(request.url) == "https://example.test/api"
    assert captured["follow_redirects"] is True
    headers = dict(request.headers)
    assert headers["authorization"] == "Bearer token"
    assert headers["x-transport-test"] == "yes"
    assert headers["accept-encoding"] == "identity"
    assert headers["connection"] == "keep-alive"
    assert headers["user-agent"] == f"Python-urllib/{db_mod.urllib_request.__version__}"
    assert "accept" not in headers


def test_pooled_client_built_on_tls_trust_store(monkeypatch):
    """tls.apply() runs before the client and its transport are built, so httpx's default SSL
    context verifies against the trust store selected for the whole process; no per-client
    ssl context or verify= is passed (AGENTS.md)."""
    import httpx

    order = []

    def spy_apply(*args, **kwargs):
        order.append("apply")
        return "os"

    built = {}
    real_transport = httpx.HTTPTransport
    transports = []

    def spy_transport(**kwargs):
        order.append("transport")
        transports.append(real_transport(**kwargs))
        return transports[-1]

    real_client = httpx.Client

    def spy_client(*args, **kwargs):
        order.append("client")
        built.update(kwargs)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(db_mod.tls, "apply", spy_apply)
    monkeypatch.setattr(httpx, "HTTPTransport", spy_transport)
    monkeypatch.setattr(httpx, "Client", spy_client)
    monkeypatch.setattr(db_mod, "_HTTP_CLIENT", None)
    monkeypatch.setattr(db_mod, "_HTTP_CLIENT_PID", None)

    client = db_mod._get_http_client()
    try:
        assert order[0] == "apply"
        assert "client" in order
        assert "verify" not in built
    finally:
        client.close()


def test_after_fork_hook_replaces_parent_http_client(monkeypatch):
    monkeypatch.setattr(db_mod, "_HTTP_CLIENT", None)
    monkeypatch.setattr(db_mod, "_HTTP_CLIENT_PID", None)
    _stub_tls_apply(monkeypatch)
    parent_client = db_mod._get_http_client()
    parent_pid = os.getpid()
    monkeypatch.setattr(db_mod, "_HTTP_CLIENT", parent_client)
    monkeypatch.setattr(db_mod, "_HTTP_CLIENT_PID", parent_pid)
    monkeypatch.setattr(db_mod, "_HTTP_CLIENT_LOCK", db_mod._HTTP_CLIENT_LOCK)
    monkeypatch.setattr(db_mod.os, "getpid", lambda: parent_pid + 1)

    db_mod._reset_http_client_after_fork()
    child_client = db_mod._get_http_client()
    try:
        assert child_client is not parent_client
        assert db_mod._HTTP_CLIENT_PID == parent_pid + 1
    finally:
        parent_client.close()
        child_client.close()


class TestPooledClientDispatch:
    """The pooled client is only for the default setup: OS trust store, no http/https proxy
    (env or the macOS/Windows system settings). Everything else keeps urllib's own path, byte
    for byte with main."""

    @staticmethod
    def _urlopen_sentinel(monkeypatch):
        """Point urllib's urlopen at a recorder and make any pooled-client build fail loud."""
        opened = []

        class _Response:
            headers = None

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b"{}"

        def urlopen(request, timeout):
            opened.append((request, timeout))
            return _Response()

        monkeypatch.setattr(db_mod.urllib_request, "urlopen", urlopen)
        monkeypatch.setattr(
            db_mod, "_get_http_client", lambda: pytest.fail("pooled client must not be built")
        )
        return opened

    def test_no_pooled_http_env_switch_uses_urlopen(self, monkeypatch):
        """UG_NO_POOLED_HTTP is the revert switch: every call goes back to main's urlopen."""
        _clear_proxy_env(monkeypatch)
        monkeypatch.setattr(db_mod.tls, "effective_trust_store", lambda: "os")
        opened = self._urlopen_sentinel(monkeypatch)
        request = db_mod.urllib_request.Request("https://x/y")

        for value in ("1", "true"):
            monkeypatch.setenv(db_mod.POOLED_HTTP_DISABLE_ENV_VAR, value)
            assert db_mod._use_pooled_client() is False
            db_mod._http_open(request, timeout=5)

        monkeypatch.setattr(db_mod.urllib_request, "getproxies", lambda: {})
        monkeypatch.delenv(db_mod.POOLED_HTTP_DISABLE_ENV_VAR)
        assert db_mod._use_pooled_client() is True
        assert opened == [(request, 5), (request, 5)]

    def test_python_trust_store_uses_urlopen(self, monkeypatch):
        monkeypatch.setattr(db_mod.tls, "effective_trust_store", lambda: "python")
        opened = self._urlopen_sentinel(monkeypatch)

        request = db_mod.urllib_request.Request("https://x/y")
        db_mod._http_open(request, timeout=5)

        assert opened == [(request, 5)]

    def test_https_proxy_env_uses_urlopen(self, monkeypatch):
        _clear_proxy_env(monkeypatch)
        monkeypatch.setattr(db_mod.tls, "effective_trust_store", lambda: "os")
        monkeypatch.setenv("HTTPS_PROXY", "http://env-proxy:3128")
        opened = self._urlopen_sentinel(monkeypatch)

        request = db_mod.urllib_request.Request("https://x/y")
        db_mod._http_open(request, timeout=5)

        assert opened == [(request, 5)]

    def test_system_proxy_uses_urlopen(self, monkeypatch):
        _clear_proxy_env(monkeypatch)
        monkeypatch.setattr(db_mod.tls, "effective_trust_store", lambda: "os")
        monkeypatch.setattr(
            db_mod.urllib_request, "getproxies", lambda: {"https": "http://system-proxy:8080"}
        )
        opened = self._urlopen_sentinel(monkeypatch)

        request = db_mod.urllib_request.Request("https://x/y")
        db_mod._http_open(request, timeout=5)

        assert opened == [(request, 5)]

    def test_all_proxy_alone_still_pools_direct(self, monkeypatch):
        # urllib ignores all_proxy (and no_proxy), so they don't disqualify the pooled client;
        # the client must still be direct with trust_env off, so ALL_PROXY is never mounted.
        # getproxies is stubbed because a macOS runner's system proxy would leak in otherwise.
        _clear_proxy_env(monkeypatch)
        monkeypatch.setattr(
            db_mod.urllib_request,
            "getproxies",
            lambda: {"all": "socks5://socks-proxy:1080", "no": "bypassed.example"},
        )

        import httpx

        assert db_mod._use_pooled_client() is True

        built = {}
        real_client = httpx.Client

        def spy_client(*args, **kwargs):
            built.update(kwargs)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "Client", spy_client)
        _stub_tls_apply(monkeypatch)
        _reset_pooled_client(monkeypatch)
        client = db_mod._get_http_client()
        try:
            assert isinstance(client._transport, httpx.HTTPTransport)
            assert built["trust_env"] is False
        finally:
            client.close()

    def test_default_setup_pools(self, monkeypatch):
        _clear_proxy_env(monkeypatch)
        # Stub getproxies too: a macOS runner's system proxy would leak in otherwise.
        monkeypatch.setattr(db_mod.urllib_request, "getproxies", lambda: {})
        monkeypatch.setattr(db_mod.tls, "effective_trust_store", lambda: "os")

        import httpx

        assert db_mod._use_pooled_client() is True

        client = httpx.Client(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"{}"))
        )
        monkeypatch.setattr(db_mod, "_get_http_client", lambda: client)

        response = db_mod._http_open(db_mod.urllib_request.Request("https://x/y"), timeout=5)

        assert isinstance(response, db_mod._PooledResponse)
        assert response.read() == b"{}"


class TestPooledRedirectErrors:
    """httpx errors urllib's opener would have surfaced as HTTP errors keep their shape, so
    callers see a status-shaped reason instead of a network failure."""

    def test_too_many_redirects_maps_to_http_error_with_the_last_real_status(self, monkeypatch):
        """Exceeding the redirect budget raises the LAST 3xx, like urllib's redirect handler
        does — not a made-up status. The response hook on the pooled client tracks it."""
        from urllib.error import HTTPError

        import httpx

        sent = []

        def always_redirect(request):
            sent.append(request)
            return httpx.Response(302, headers={"Location": "https://x/next"}, content=b"moved")

        client = httpx.Client(
            transport=httpx.MockTransport(always_redirect),
            event_hooks={"response": [db_mod._remember_redirect]},
            max_redirects=db_mod.urllib_request.HTTPRedirectHandler.max_redirections,
        )
        monkeypatch.setattr(db_mod, "_get_http_client", lambda: client)
        _force_pooled(monkeypatch)

        with pytest.raises(HTTPError) as raised:
            db_mod._http_open(db_mod.urllib_request.Request("https://x/y"), timeout=5)

        assert raised.value.code == 302
        assert raised.value.reason == "Found"
        assert raised.value.read() == b"moved"
        # urllib's budget of 10 redirects: the first request plus 10 follow-ups.
        assert len(sent) == 11


def test_latin1_header_values_are_sent_like_urllib(monkeypatch):
    """http.client sends header values as latin-1; the pooled path does the same instead of
    failing on a non-ascii value (e.g. one from UG_HEADERS)."""
    import httpx

    seen = []

    def handler(request):
        seen.append(request.headers.raw)
        return httpx.Response(200, content=b"{}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(db_mod, "_get_http_client", lambda: client)
    _force_pooled(monkeypatch)

    request = db_mod.urllib_request.Request("https://x/y", headers={"X-Team": "Équipe"})
    with db_mod._http_open(request, timeout=5) as response:
        assert response.read() == b"{}"
    assert (b"x-team", "Équipe".encode("latin-1")) in [(n.lower(), v) for n, v in seen[0]]


class TestPooledRedirectPolicies:
    """Redirects are followed exactly where urllib's redirect_request follows them: GET/HEAD
    re-request the target, a POST answered 301/302/303 is re-issued as a bodiless GET, and
    every other method or 307/308 raises the 3xx as an HTTPError instead of having its body
    replayed."""

    @staticmethod
    def _mock_client(monkeypatch, handler):
        import httpx

        client = httpx.Client(transport=httpx.MockTransport(handler))
        _force_pooled(monkeypatch)
        monkeypatch.setattr(db_mod, "_get_http_client", lambda: client)
        return client

    def test_post_redirect_is_raised_not_followed(self, monkeypatch):
        import httpx

        sent = []

        def handler(request):
            sent.append(request)
            return httpx.Response(307, headers={"Location": "https://example.test/moved"})

        self._mock_client(monkeypatch, handler)

        with pytest.raises(db_mod.urllib_error.HTTPError) as raised:
            db_mod._http_open(
                db_mod.urllib_request.Request(
                    "https://example.test/api", data=b"{}", method="POST"
                ),
                timeout=5,
            )

        assert raised.value.code == 307
        assert raised.value.headers.get("Location") == "https://example.test/moved"
        assert len(sent) == 1

    def test_post_302_is_followed_as_a_bodiless_get(self, monkeypatch):
        import httpx

        sent = []

        def handler(request):
            sent.append((request.method, request.content))
            if len(sent) == 1:
                return httpx.Response(302, headers={"Location": "https://example.test/final"})
            return httpx.Response(200, content=b"{}")

        self._mock_client(monkeypatch, handler)

        with db_mod._http_open(
            db_mod.urllib_request.Request("https://example.test/api", data=b"{}", method="POST"),
            timeout=5,
        ) as response:
            assert response.read() == b"{}"

        assert sent == [("POST", b"{}"), ("GET", b"")]

    def test_patch_redirect_is_raised_not_followed(self, monkeypatch):
        import httpx

        sent = []

        def handler(request):
            sent.append(request)
            return httpx.Response(302, headers={"Location": "https://example.test/moved"})

        self._mock_client(monkeypatch, handler)

        with pytest.raises(db_mod.urllib_error.HTTPError) as raised:
            db_mod._http_open(
                db_mod.urllib_request.Request(
                    "https://example.test/api", data=b"{}", method="PATCH"
                ),
                timeout=5,
            )

        assert raised.value.code == 302
        assert len(sent) == 1

    def test_get_redirect_is_followed(self, monkeypatch):
        import httpx

        sent = []

        def handler(request):
            sent.append(str(request.url))
            if len(sent) == 1:
                return httpx.Response(302, headers={"Location": "https://example.test/final"})
            return httpx.Response(200, content=b"{}")

        self._mock_client(monkeypatch, handler)

        with db_mod._http_open(
            db_mod.urllib_request.Request("https://example.test/start"), timeout=5
        ) as response:
            assert response.read() == b"{}"

        assert sent == ["https://example.test/start", "https://example.test/final"]


class TestWindowsUgExe:
    def test_prefers_an_exe_then_the_exe_launcher_and_refuses_shims(self):
        assert db_mod.windows_ug_exe(r"C:\uv\bin\ug.exe", None) == r"C:\uv\bin\ug.exe"
        assert db_mod.windows_ug_exe(r"C:\tools\ug.cmd", r"C:\uv\bin\UG.EXE") == r"C:\uv\bin\UG.EXE"
        assert db_mod.windows_ug_exe("ug", r"C:\tools\ug.cmd") is None
        assert db_mod.windows_ug_exe("ug", None) is None


def test_gateway_catalog_refresh_is_bounded_when_request_stalls(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(db_mod, "_http_get_json", lambda *args, **kwargs: (release.wait(10), None))
    started = time.monotonic()
    try:
        models, reason = db_mod.fetch_anthropic_gateway_models(WS, "token", headers={})
        assert models is None
        assert reason
        assert time.monotonic() - started < 3
    finally:
        release.set()


def test_gateway_catalog_refresh_has_its_own_duration_metric(monkeypatch, metrics_recorder):
    monkeypatch.setattr(
        db_mod, "_http_get_json", lambda *args, **kwargs: ({"data": [{"id": "a"}]}, None)
    )
    db_mod.fetch_anthropic_gateway_models(WS, "token", headers={})
    assert metric_observations(metrics_recorder, "claude_gateway_catalog_refresh_duration_ms")
    assert not metric_observations(metrics_recorder, metrics.MODEL_SERVICE_DISCOVERY_DURATION_MS)


def test_gateway_catalog_invalid_utf8_returns_failure(monkeypatch):
    monkeypatch.setattr(db_mod, "_http_get_bytes", lambda *args, **kwargs: (b"\xff", None))
    models, reason = db_mod.fetch_anthropic_gateway_models(WS, "token", headers={})
    assert models is None
    assert reason and "UTF-8" in reason
