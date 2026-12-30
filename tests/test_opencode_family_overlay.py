"""Tests for the overlay OpenCode and Kilo render into their config file.

They pin render_overlay on both agents: the headers each provider and
model carries, which models get token limits, and the versions the wrappers look up when called."""

from __future__ import annotations

import copy

import pytest

from ucode import databricks
from ucode.agents import kilo, opencode
from ucode.agents.provider_models import ProviderModels
from ucode.workspace import activate

WS = "https://example.databricks.com"
SHARED = "https://acme.cloud.databricks.com"
WSID = "111"
SELECTOR = {"X-Databricks-Org-Id": WSID, "X-Databricks-Workspace-Id": WSID}
TAGS = '{"team":"infra"}'
TAGS_HEADER = "Databricks-Ai-Gateway-Request-Tags"

# (module, product name in the User-Agent)
AGENTS = [
    pytest.param(opencode, "opencode", id="opencode"),
    pytest.param(kilo, "kilo", id="kilo"),
]

BASE_URLS = {
    "anthropic": f"{WS}/ai-gateway/anthropic/v1",
    "gemini": f"{WS}/ai-gateway/gemini/v1beta",
    "oss": f"{WS}/ai-gateway/mlflow/v1",
    "openai": f"{WS}/ai-gateway/codex/v1",
}
ALL_MODELS = {
    "anthropic": ["claude-a", "claude-b"],
    "gemini": ["gemini-a"],
    "oss": ["system.ai.glm-5-2", "system.ai.fake-model"],
    "openai": ["system.ai.gpt-5-6-sol"],
    "grok": ["system.ai.grok-4-7"],
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)


def _pin_versions(monkeypatch, module):
    monkeypatch.setattr(module, "ug_version", lambda: "1.2.3")
    monkeypatch.setattr(module, "agent_version", lambda binary: "4.5.6")


def _ua(product: str) -> str:
    from ucode.telemetry import client_platform

    return f"ucode/1.2.3 {product}/4.5.6 {client_platform()}"


@pytest.mark.parametrize(("agent", "product"), AGENTS)
class TestWholeOverlay:
    def test_every_provider_exactly(self, agent, product, monkeypatch):
        _pin_versions(monkeypatch, agent)
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", TAGS)
        headers = {"User-Agent": _ua(product), TAGS_HEADER: TAGS}
        auth = {"Authorization": "Bearer tok"}

        overlay, keys = agent.render_overlay("claude-b", "tok", BASE_URLS, ALL_MODELS)

        assert overlay == {
            "model": "databricks-anthropic/claude-b",
            "provider": {
                "databricks-anthropic": {
                    "npm": "@ai-sdk/anthropic",
                    "options": {
                        "baseURL": BASE_URLS["anthropic"],
                        "apiKey": "tok",
                        "headers": auth,
                    },
                    "models": {
                        name: {"headers": headers, "options": {"toolStreaming": False}}
                        for name in ("claude-a", "claude-b")
                    },
                },
                "databricks-google": {
                    "npm": "@ai-sdk/google",
                    "options": {"baseURL": BASE_URLS["gemini"], "apiKey": "tok", "headers": auth},
                    "models": {"gemini-a": {"headers": headers}},
                },
                "databricks-oss": {
                    "npm": "@ai-sdk/openai",
                    "options": {"baseURL": BASE_URLS["oss"], "apiKey": "tok", "headers": auth},
                    "models": {
                        "system.ai.glm-5-2": {
                            "headers": headers,
                            "limit": databricks.model_token_limits("system.ai.glm-5-2"),
                        },
                        "system.ai.fake-model": {"headers": headers},
                    },
                },
                "databricks-openai": {
                    "npm": "@ai-sdk/openai",
                    "options": {"baseURL": BASE_URLS["openai"], "apiKey": "tok", "headers": auth},
                    "models": {"system.ai.gpt-5-6-sol": {"headers": headers}},
                },
                # Proprietary, but served on the same gateway route.
                "databricks-grok": {
                    "npm": "@ai-sdk/openai",
                    "options": {"baseURL": BASE_URLS["oss"], "apiKey": "tok", "headers": auth},
                    "models": {"system.ai.grok-4-7": {"headers": headers}},
                },
            },
        }
        assert keys == [
            ["model"],
            ["provider", "databricks-anthropic"],
            ["provider", "databricks-google"],
            ["provider", "databricks-oss"],
            ["provider", "databricks-openai"],
            ["provider", "databricks-grok"],
        ]

    def test_missing_and_empty_buckets_are_skipped(self, agent, product):
        models = {"anthropic": None, "gemini": [], "unknown": ["x"], "oss": ["system.ai.k"]}

        overlay, keys = agent.render_overlay("m", "tok", BASE_URLS, models)

        assert list(overlay["provider"]) == ["databricks-oss"]
        assert keys == [["model"], ["provider", "databricks-oss"]]

    @pytest.mark.parametrize("bucket", ["anthropic", "gemini", "oss"])
    def test_a_provider_with_models_needs_its_base_url(self, agent, product, bucket):
        other_urls = {name: url for name, url in BASE_URLS.items() if name != bucket}

        with pytest.raises(KeyError, match=bucket):
            agent.render_overlay("m", "tok", other_urls, {bucket: ["x"]})

    def test_does_not_change_its_arguments(self, agent, product):
        urls, models = copy.deepcopy(BASE_URLS), copy.deepcopy(ALL_MODELS)

        agent.render_overlay("claude-a", "tok", urls, models)

        assert urls == BASE_URLS
        assert models == ALL_MODELS

    def test_model_selector_follows_the_provider_that_lists_it(self, agent, product):
        pick = {
            "gemini-a": "databricks-google/gemini-a",
            "system.ai.fake-model": "databricks-oss/system.ai.fake-model",
            "databricks-oss/other": "databricks-oss/other",
            "unlisted": "unlisted",
        }
        for model, selector in pick.items():
            overlay, _ = agent.render_overlay(model, "tok", BASE_URLS, ALL_MODELS)
            assert overlay["model"] == selector

    def test_user_agent_uses_the_installed_version_of_its_own_binary(
        self, agent, product, monkeypatch
    ):
        seen = []
        monkeypatch.setattr(agent, "ug_version", lambda: "1.2.3")
        monkeypatch.setattr(agent, "agent_version", lambda binary: seen.append(binary) or "4.5.6")

        overlay, _ = agent.render_overlay("m", "tok", BASE_URLS, {"oss": ["system.ai.k"]})

        entry = overlay["provider"]["databricks-oss"]["models"]["system.ai.k"]
        assert entry["headers"]["User-Agent"] == _ua(product)
        assert seen == [product]

    def test_request_tags_with_a_line_break_are_dropped(self, agent, product, monkeypatch):
        monkeypatch.setenv("AI_GATEWAY_REQUEST_TAGS", 'a\n{"x":"y"}')

        overlay, _ = agent.render_overlay("m", "tok", BASE_URLS, {"oss": ["system.ai.k"]})

        headers = overlay["provider"]["databricks-oss"]["models"]["system.ai.k"]["headers"]
        assert TAGS_HEADER not in headers


@pytest.mark.parametrize(("agent", "product"), AGENTS)
class TestWorkspaceSelector:
    def test_selector_rides_on_provider_and_model_headers_of_every_provider(self, agent, product):
        activate(SHARED, WSID)
        urls = {name: url.replace(WS, SHARED) for name, url in BASE_URLS.items()}

        overlay, _ = agent.render_overlay("m", "tok", urls, ALL_MODELS)

        for provider in overlay["provider"].values():
            assert provider["options"]["headers"] == {"Authorization": "Bearer tok", **SELECTOR}
            for entry in provider["models"].values():
                assert {k: entry["headers"][k] for k in SELECTOR} == SELECTOR

    def test_selector_is_read_from_the_first_base_url(self, agent, product):
        activate(SHARED, WSID)
        urls = {"oss": f"{SHARED}/ai-gateway/mlflow/v1", "anthropic": BASE_URLS["anthropic"]}

        overlay, _ = agent.render_overlay("m", "tok", urls, {"oss": ["system.ai.k"]})

        headers = overlay["provider"]["databricks-oss"]["options"]["headers"]
        assert headers["X-Databricks-Org-Id"] == WSID

    def test_no_selector_on_another_host_or_without_base_urls(self, agent, product):
        activate(SHARED, WSID)

        overlay, _ = agent.render_overlay("m", "tok", BASE_URLS, {"oss": ["system.ai.k"]})
        other = overlay["provider"]["databricks-oss"]["options"]["headers"]
        overlay, _ = agent.render_overlay("m", "tok", {}, {})

        assert other == {"Authorization": "Bearer tok"}
        assert overlay == {"model": "m"}


@pytest.mark.parametrize(("agent", "product"), AGENTS)
class TestTokenLimits:
    def test_only_oss_models_get_limits_whatever_their_id(self, agent, product):
        models = {
            "anthropic": ["glm-in-anthropic"],
            "gemini": ["glm-in-gemini"],
            "oss": ["system.ai.glm-4-6-flash"],
        }

        overlay, _ = agent.render_overlay("m", "tok", BASE_URLS, models)

        providers = overlay["provider"]
        assert "limit" not in providers["databricks-anthropic"]["models"]["glm-in-anthropic"]
        assert "limit" not in providers["databricks-google"]["models"]["glm-in-gemini"]
        oss = providers["databricks-oss"]["models"]["system.ai.glm-4-6-flash"]
        assert oss["limit"] == databricks.model_token_limits("system.ai.glm-4-6-flash")


SERVICE_HEADER = {"Databricks-Model-Provider-Service": "main.default.models"}


def _provider_models(**models) -> ProviderModels:
    return ProviderModels(
        **{
            "service": "main.default.models",
            "messages": ("us.anthropic.claude-sonnet-5-5",),
            "responses": ("us.openai.gpt-5.6-terra",),
            "chat": ("deepseek.v3.2",),
            "start": "deepseek.v3.2",
            "base_urls": {
                "messages": f"{WS}/ai-gateway/anthropic",
                "responses": f"{WS}/ai-gateway/openai/v1",
                "chat": f"{WS}/ai-gateway/openai/v1",
                "gemini": f"{WS}/ai-gateway/gemini/v1beta",
            },
            "headers": SERVICE_HEADER,
            **models,
        }
    )


@pytest.mark.parametrize(("agent", "product"), AGENTS)
class TestProviderServiceOverlay:
    def test_each_model_goes_to_the_api_its_provider_serves(self, agent, product, monkeypatch):
        _pin_versions(monkeypatch, agent)

        overlay, _ = agent.render_overlay(
            "deepseek.v3.2", "tok", BASE_URLS, ALL_MODELS, provider_models=_provider_models()
        )

        assert overlay["model"] == "databricks-oss/deepseek.v3.2"
        # Only the service's models are offered, none of the workspace's own.
        assert {
            pid: (entry["npm"], entry["options"]["baseURL"], list(entry["models"]))
            for pid, entry in overlay["provider"].items()
        } == {
            "databricks-anthropic": (
                "@ai-sdk/anthropic",
                f"{WS}/ai-gateway/anthropic/v1",
                ["us.anthropic.claude-sonnet-5-5"],
            ),
            "databricks-openai": (
                "@ai-sdk/openai",
                f"{WS}/ai-gateway/openai/v1",
                ["us.openai.gpt-5.6-terra"],
            ),
            "databricks-oss": (
                "@ai-sdk/openai-compatible",
                f"{WS}/ai-gateway/openai/v1",
                ["deepseek.v3.2"],
            ),
        }

    def test_a_vertex_services_models_use_the_gemini_api(self, agent, product, monkeypatch):
        _pin_versions(monkeypatch, agent)
        models = _provider_models(
            messages=(),
            responses=(),
            chat=(),
            gemini=("gemini-3.8-flash",),
            start="gemini-3.8-flash",
        )

        overlay, _ = agent.render_overlay("gemini-3.8-flash", "tok", {}, {}, provider_models=models)

        assert overlay["model"] == "databricks-google/gemini-3.8-flash"
        assert list(overlay["provider"]) == ["databricks-google"]
        entry = overlay["provider"]["databricks-google"]
        assert (entry["npm"], entry["options"]["baseURL"]) == (
            "@ai-sdk/google",
            f"{WS}/ai-gateway/gemini/v1beta",
        )
        assert SERVICE_HEADER.items() <= entry["options"]["headers"].items()
        assert SERVICE_HEADER.items() <= entry["models"]["gemini-3.8-flash"]["headers"].items()

    def test_a_services_models_get_no_databricks_token_limits(self, agent, product, monkeypatch):
        _pin_versions(monkeypatch, agent)
        # Databricks caps GLM's output on its own route; a provider's GLM isn't served there.
        assert databricks.model_token_limits("zai.glm-5") is not None

        overlay, _ = agent.render_overlay(
            "zai.glm-5", "tok", {}, {}, provider_models=_provider_models(chat=("zai.glm-5",))
        )

        assert "limit" not in overlay["provider"]["databricks-oss"]["models"]["zai.glm-5"]

    def test_every_request_names_the_service(self, agent, product, monkeypatch):
        _pin_versions(monkeypatch, agent)

        overlay, _ = agent.render_overlay(
            "deepseek.v3.2", "tok", {}, {}, provider_models=_provider_models()
        )

        for entry in overlay["provider"].values():
            assert SERVICE_HEADER.items() <= entry["options"]["headers"].items()
            for model in entry["models"].values():
                assert SERVICE_HEADER.items() <= model["headers"].items()
                assert model["headers"]["User-Agent"] == _ua(product)

    def test_shared_host_requests_carry_the_workspace_and_the_service(
        self, agent, product, monkeypatch
    ):
        _pin_versions(monkeypatch, agent)
        activate(SHARED, WSID)
        models = _provider_models(
            base_urls=dict.fromkeys(
                ("messages", "responses", "chat", "gemini"), f"{SHARED}/ai-gateway/x"
            )
        )

        overlay, _ = agent.render_overlay("deepseek.v3.2", "tok", {}, {}, provider_models=models)

        for entry in overlay["provider"].values():
            assert {**SELECTOR, **SERVICE_HEADER}.items() <= entry["options"]["headers"].items()
