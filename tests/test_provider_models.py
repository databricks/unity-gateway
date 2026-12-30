"""The models of a Model Provider Service that OpenCode, Kilo and Pi offer, by API."""

from __future__ import annotations

import pytest

from ucode import databricks
from ucode.agents import model_sources, provider_models
from ucode.agents.opencode_family import provider_model_selector
from ucode.agents.provider_models import (
    CHAT,
    GEMINI,
    MESSAGES,
    PROVIDER_MODELS_TOOLS,
    RESPONSES,
    TOOL_API_GROUPS,
    model_api,
    resolve_provider_models_by_api,
)
from ucode.managed_resolve import (
    expand_managed_model_sources,
    opencode_family_provider_allow_lists,
    resolve_state,
)

WS = "https://example.databricks.com"
SERVICE = "main.default.models"
CLAUDE = "us.anthropic.claude-sonnet-5-5"
GPT = "us.openai.gpt-5.6-terra"
DEEPSEEK = "deepseek.v3.2"
VERTEX_GEMINI = "gemini-3.8-flash"


@pytest.fixture
def workspace(monkeypatch):
    """A workspace with one provider service; returns a function that sets what it serves."""
    warnings: list[str] = []

    def serve(
        targets=(),
        *,
        provider_type="amazon_bedrock",
        allow_all=False,
        listed=(),
        listing_error=None,
        api_types=None,
        relayed=False,
    ):
        service = {
            "name": SERVICE,
            "provider_type": provider_type,
            "targets": list(targets),
            "target_api_types": api_types or {},
            "allow_all_targets": allow_all,
            "relayed": relayed,
        }
        # The workspace's own answers are faked; ug's checks of them run for real.
        monkeypatch.setattr(
            databricks, "list_model_provider_services", lambda *a, **k: ([service], None)
        )
        monkeypatch.setattr(
            provider_models,
            "list_provider_service_models",
            lambda *a, **k: (list(listed), listing_error),
        )
        return warnings

    monkeypatch.setattr(provider_models, "get_databricks_token", lambda *a, **k: "tok")
    monkeypatch.setattr(provider_models, "print_warning", warnings.append)
    return serve


def resolve(requested=None, *, tool="opencode", state=None, **kwargs):
    return resolve_provider_models_by_api(
        tool, {"workspace": WS, **(state or {})}, SERVICE, requested, **kwargs
    )


@pytest.mark.parametrize(
    ("model", "api"),
    [
        ("claude-haiku-4-5-20251001", MESSAGES),
        ("us.anthropic.claude-sonnet-5-5", MESSAGES),
        ("anthropic.claude-opus-5-5", MESSAGES),
        ("gpt-6-luna", RESPONSES),
        ("us.openai.gpt-5.6-terra", RESPONSES),
        ("openai.gpt-5.6-terra", RESPONSES),
        ("o3", RESPONSES),
        ("openai.gpt-oss-120b-1:0", CHAT),
        ("deepseek.v3.2", CHAT),
        ("moonshotai.kimi-k2.5", CHAT),
        ("zai.glm-5", CHAT),
        ("minimax.minimax-m2.5", CHAT),
        ("mistral.devstral-2-123b", CHAT),
        ("google.gemma-3-27b-it", CHAT),
        ("nvidia.nemotron-super-3-120b", CHAT),
    ],
)
def test_the_name_decides_the_api(model, api):
    # A service can declare an API that its provider rejects for the model.
    every_api = [t for types in provider_models._API_TYPES.values() for t in types]

    assert model_api(model, provider_type="amazon_bedrock") == (api, None)
    if api != CHAT:
        assert model_api(model, every_api, provider_type="amazon_bedrock") == (api, None)


@pytest.mark.parametrize(
    ("model", "declared", "api"),
    [
        ("gpt-6-luna", ("openai/v1/chat/completions",), CHAT),
        ("claude-sonnet-5-5", ("openai/v1/chat/completions",), CHAT),
        ("gpt-6-luna", ("openai/v1/chat/completions", "openai/v1/responses"), RESPONSES),
    ],
)
def test_the_name_picks_only_among_the_declared_apis(model, declared, api):
    assert model_api(model, declared, provider_type="microsoft_foundry") == (api, None)


@pytest.mark.parametrize(
    ("declared", "provider_type", "api"),
    [
        ((), "microsoft_foundry", CHAT),
        (("openai/v1/responses",), "microsoft_foundry", RESPONSES),
        (("openai/v1/responses", "openai/v1/chat/completions"), "microsoft_foundry", CHAT),
        (("anthropic/v1/messages",), "microsoft_foundry", MESSAGES),
        ((), "anthropic", MESSAGES),
    ],
)
def test_a_name_that_says_nothing_uses_what_the_service_declares(declared, provider_type, api):
    assert model_api("my-deployment", declared, provider_type=provider_type) == (api, None)


def test_groups_models_and_keeps_the_provider_ids(workspace):
    workspace([DEEPSEEK, GPT, CLAUDE])

    models = resolve()

    assert (models.messages, models.responses, models.chat) == ((CLAUDE,), (GPT,), (DEEPSEEK,))
    assert models.base_urls == {
        MESSAGES: f"{WS}/ai-gateway/anthropic",
        RESPONSES: f"{WS}/ai-gateway/openai/v1",
        CHAT: f"{WS}/ai-gateway/openai/v1",
        GEMINI: f"{WS}/ai-gateway/gemini/v1beta",
    }
    assert models.headers == {"Databricks-Model-Provider-Service": SERVICE}


class TestStartModel:
    def test_prefers_sonnet_then_gpt_then_chat(self, workspace):
        workspace([DEEPSEEK, GPT, "us.anthropic.claude-opus-5-5", CLAUDE])
        assert resolve().start == CLAUDE
        workspace([DEEPSEEK, GPT])
        assert resolve().start == GPT
        workspace([DEEPSEEK])
        assert resolve().start == DEEPSEEK

    @pytest.mark.parametrize("requested", [GPT, f"databricks-openai/{GPT}"])
    def test_uses_the_requested_model(self, workspace, requested):
        workspace([CLAUDE, GPT])
        assert resolve(requested).start == GPT

    def test_a_claude_family_name_picks_that_family(self, workspace):
        workspace([CLAUDE, "us.anthropic.claude-opus-5-5"])
        assert resolve("opus").start == "us.anthropic.claude-opus-5-5"

    def test_fable_picks_the_fable_model(self, workspace):
        fable = "us.anthropic.claude-fable-5"
        workspace([CLAUDE, fable])
        assert resolve("fable").start == fable
        assert resolve(state={"opencode_default_model": "fable"}).start == fable

    def test_pi_can_add_a_thinking_level(self, workspace):
        workspace([CLAUDE, GPT])
        assert resolve(f"{GPT}:high", tool="pi").start == GPT

    def test_a_bedrock_version_is_part_of_the_id(self, workspace):
        workspace([CLAUDE, "openai.gpt-oss-120b-1:0"])
        assert resolve("openai.gpt-oss-120b-1:0", tool="pi").start == "openai.gpt-oss-120b-1:0"

    def test_only_pis_thinking_levels_come_off_an_id(self, workspace):
        workspace(allow_all=True, listed=[CLAUDE])
        assert resolve("my-model:latest", tool="pi").start == "my-model:latest"

    def test_refuses_a_model_the_service_does_not_offer(self, workspace):
        workspace([CLAUDE])
        with pytest.raises(RuntimeError, match=f"doesn't offer '{GPT}'.*{CLAUDE}"):
            resolve(GPT)

    def test_managed_default_leads_unless_a_model_is_requested(self, workspace):
        workspace([CLAUDE, GPT, DEEPSEEK])
        state = {"opencode_default_model": GPT}
        assert resolve(state=state).start == GPT
        assert resolve(state=state, managed_default=DEEPSEEK).start == DEEPSEEK
        assert resolve(CLAUDE, state=state).start == CLAUDE

    def test_a_model_named_with_its_service_is_the_providers_model(self, workspace):
        warnings = workspace([CLAUDE, GPT])
        # Without the service stripped, GPT would be unknown and the launch would pick Sonnet.
        assert resolve(state={"opencode_default_model": f"{SERVICE}.{GPT}"}).start == GPT
        assert resolve(f"{SERVICE}.{GPT}").start == GPT
        assert warnings == []

    def test_a_managed_default_the_service_lacks_is_reported_and_skipped(self, workspace):
        warnings = workspace([CLAUDE])
        assert resolve(state={"opencode_default_model": GPT}).start == CLAUDE
        assert GPT in warnings[0]

    def test_a_managed_default_that_does_not_chat_is_reported_and_skipped(self, workspace):
        embedding = "cohere.embed-v3"
        warnings = workspace([CLAUDE, embedding])
        assert resolve(state={"opencode_default_model": embedding}).start == CLAUDE
        assert any("default model" in w and embedding in w for w in warnings)

    @pytest.mark.parametrize("allow_all", [False, True])
    def test_a_managed_default_family_name_picks_that_family(self, workspace, allow_all):
        opus = "us.anthropic.claude-opus-5-5"
        served = [CLAUDE, opus, GPT]
        warnings = workspace(*([] if allow_all else [served]), allow_all=allow_all, listed=served)
        assert resolve(state={"opencode_default_model": "opus"}).start == opus
        assert warnings == []

    @pytest.mark.parametrize("allow_all", [False, True])
    def test_a_managed_default_family_the_service_lacks_is_skipped(self, workspace, allow_all):
        warnings = workspace(*([] if allow_all else [[GPT]]), allow_all=allow_all, listed=[GPT])
        # On a service that allows every model, the family name would go out as a model id.
        assert resolve(state={"opencode_default_model": "opus"}).start == GPT
        assert "'opus'" in warnings[0]


class TestServiceThatAllowsEveryModel:
    def test_offers_the_listing_and_the_requested_model(self, workspace):
        workspace(allow_all=True, listed=[CLAUDE])

        models = resolve(DEEPSEEK)

        assert (models.messages, models.chat, models.start) == ((CLAUDE,), (DEEPSEEK,), DEEPSEEK)

    def test_a_failed_listing_needs_a_requested_model(self, workspace):
        warnings = workspace(allow_all=True, listing_error="HTTP 500")
        with pytest.raises(
            RuntimeError, match=f"HTTP 500.*ug opencode --provider {SERVICE} --model"
        ):
            resolve()
        with pytest.raises(RuntimeError, match="HTTP 500"):
            resolve("opus")

        assert resolve(DEEPSEEK).chat == (DEEPSEEK,)
        assert "HTTP 500" in warnings[0]

    def test_leaves_out_listed_models_that_do_not_chat(self, workspace):
        embedding = ["cohere.embedding-v4", "amazon.titan-embed-text-v2:0", "cohere.embed-v3"]
        warnings = workspace(allow_all=True, listed=[CLAUDE, *embedding])
        models = resolve()
        assert (models.messages, models.responses, models.chat) == ((CLAUDE,), (), ())
        assert warnings == []


@pytest.mark.parametrize("tool", ["opencode", "kilo"])
class TestManagedWholeService:
    """An admin's `<service>.*` for OpenCode or Kilo, expanded when configuring, still allows every
    model of the service at launch."""

    @pytest.fixture
    def configure(self, monkeypatch):
        def configure(tool, *, listed=(), listing_error=None, strict=False):
            managed = {
                "enabled_agents": {
                    tool: {
                        "model_config": {
                            "model_provider_service": SERVICE,
                            "sources": [f"{SERVICE}.*"],
                        }
                    }
                }
            }
            monkeypatch.setattr(
                model_sources,
                "get_model_provider_service",
                lambda *a: ({"provider_type": "amazon_bedrock"}, None),
            )
            monkeypatch.setattr(
                model_sources,
                "list_provider_service_models",
                lambda *a, **k: (list(listed), listing_error),
            )
            monkeypatch.setattr(model_sources, "print_warning", lambda *a: None)
            expanded, _ = expand_managed_model_sources(
                managed, tool, WS, lambda: "tok", strict=strict
            )
            return expanded, resolve_state(expanded, {"workspace": WS}, tool)

        return configure

    def test_a_model_the_listing_leaves_out_can_be_named(self, tool, workspace, configure):
        workspace(allow_all=True, listed=[CLAUDE])
        managed, state = configure(tool, listed=[CLAUDE])

        models = resolve(DEEPSEEK, tool=tool, state=state)

        assert (models.messages, models.chat, models.start) == ((CLAUDE,), (DEEPSEEK,), DEEPSEEK)
        # Nor does the machine-wide allow-list hide it.
        provider_id = provider_model_selector(models).partition("/")[0]
        assert provider_id not in opencode_family_provider_allow_lists(managed, tool)

    def test_a_failed_listing_still_takes_a_named_model(self, tool, workspace, configure):
        workspace(allow_all=True, listing_error="HTTP 500")
        managed, state = configure(tool, listing_error="HTTP 500")

        models = resolve(DEEPSEEK, tool=tool, state=state)
        assert models.start == DEEPSEEK
        provider_id = provider_model_selector(models).partition("/")[0]
        assert provider_id not in opencode_family_provider_allow_lists(managed, tool)
        with pytest.raises(RuntimeError, match=f"ug {tool} --provider {SERVICE} --model"):
            resolve(tool=tool, state=state)

    def test_a_failed_listing_fails_a_strict_configure(self, tool, configure):
        with pytest.raises(RuntimeError, match="HTTP 500"):
            configure(tool, listing_error="HTTP 500", strict=True)


class TestUnusable:
    def test_skips_a_declared_model_that_does_not_chat(self, workspace):
        warnings = workspace(
            [CLAUDE, "titan-v2"], api_types={"titan-v2": ("openai/v1/embeddings",)}
        )
        assert resolve().chat == ()
        assert "titan-v2 (it isn't a chat model" in warnings[0]
        with pytest.raises(RuntimeError, match="can't use 'titan-v2'"):
            resolve("titan-v2")

    def test_a_service_without_chat_models(self, workspace):
        workspace(["text-embedding-4"], provider_type="openai")
        with pytest.raises(RuntimeError, match="has no models OpenCode can use"):
            resolve()

    @pytest.mark.parametrize("tool", ["opencode", "kilo"])
    def test_a_vertex_service_is_refused_except_by_pi(self, workspace, tool):
        workspace([VERTEX_GEMINI], provider_type="gemini_enterprise")
        with pytest.raises(RuntimeError, match=f"which {tool} can't route to"):
            resolve(tool=tool)

    @pytest.mark.parametrize("tool", PROVIDER_MODELS_TOOLS)
    def test_subscriptions_are_refused(self, workspace, tool):
        workspace(["claude-sonnet-5-5"], provider_type="anthropic", relayed=True)
        with pytest.raises(RuntimeError, match="relays a Claude subscription"):
            resolve(tool=tool)


class TestGeminiGenerateContent:
    """Gemini models are called on generateContent. Only Pi calls them, and only on a Vertex
    service or a service that declares that API for the model."""

    def test_pi_starts_on_a_vertex_services_gemini_models(self, workspace):
        workspace(["gemini-4-neon", VERTEX_GEMINI], provider_type="gemini_enterprise")

        models = resolve(tool="pi")

        assert (models.messages, models.responses, models.chat) == ((), (), ())
        assert models.gemini == ("gemini-4-neon", VERTEX_GEMINI)
        assert models.start == "gemini-4-neon"
        assert models.base_urls[GEMINI] == f"{WS}/ai-gateway/gemini/v1beta"
        assert models.headers == {"Databricks-Model-Provider-Service": SERVICE}

    def test_a_vertex_model_is_generate_content_whatever_its_name(self):
        pi = TOOL_API_GROUPS["pi"]

        assert model_api(VERTEX_GEMINI, provider_type="gemini_enterprise", groups=pi) == (
            GEMINI,
            None,
        )
        assert model_api("gemini-4-embedding", provider_type="gemini_enterprise", groups=pi) == (
            None,
            "it isn't a chat model",
        )

    @pytest.mark.parametrize(
        ("tool", "provider_type", "api"),
        [
            ("pi", "gemini_enterprise", GEMINI),
            ("pi", "custom", None),
            ("pi", "amazon_bedrock", None),
            ("opencode", "gemini_enterprise", None),
            ("kilo", "gemini_enterprise", None),
        ],
    )
    def test_a_declared_generate_content_api_is_only_for_pi_on_vertex(
        self, tool, provider_type, api
    ):
        declared = ("gemini/v1/generateContent",)

        got, reason = model_api(
            "my-model", declared, provider_type=provider_type, groups=TOOL_API_GROUPS[tool]
        )

        assert got == api
        if api is None:
            assert reason == "it isn't a chat model (it serves gemini/v1/generateContent)"

    def test_generate_content_on_another_provider_is_skipped(self, workspace):
        warnings = workspace(
            [VERTEX_GEMINI, DEEPSEEK],
            provider_type="amazon_bedrock",
            api_types={VERTEX_GEMINI: ("gemini/v1/generateContent",)},
        )

        pi_models = resolve(tool="pi")
        opencode_models = resolve(tool="opencode")

        # The gateway serves generateContent on its provider route only for a Vertex service.
        assert pi_models.gemini == opencode_models.gemini == ()
        assert pi_models.start == DEEPSEEK == opencode_models.start
        assert any(VERTEX_GEMINI in warning for warning in warnings)


def test_managed_list_limits_the_services_models(workspace):
    workspace(allow_all=True, listed=[CLAUDE, GPT])
    state = {"opencode_static_models": [f"{SERVICE}.{DEEPSEEK}", GPT]}

    models = resolve(state=state)

    assert (models.messages, models.responses, models.chat) == ((), (GPT,), (DEEPSEEK,))
    with pytest.raises(RuntimeError, match="managed configuration doesn't allow"):
        resolve(CLAUDE, state=state)


def test_managed_list_naming_the_whole_service_limits_nothing(workspace):
    workspace([CLAUDE, GPT])

    models = resolve(state={"opencode_static_models": [f"{SERVICE}.*"]})

    assert (models.messages, models.responses) == ((CLAUDE,), (GPT,))


def test_managed_list_the_service_does_not_serve_is_an_error(workspace):
    workspace([CLAUDE])

    with pytest.raises(RuntimeError, match="none of the models in your workspace's managed"):
        resolve(state={"opencode_static_models": [GPT]})


def test_managed_list_entries_from_other_sources_are_left_out(workspace):
    workspace(allow_all=True, listed=[CLAUDE])
    other = ["system.ai.claude-opus-5-5", "main.default.other.*"]

    models = resolve(state={"opencode_static_models": [*other, GPT]})

    assert (models.messages, models.responses, models.chat) == ((), (GPT,), ())
    # A list with nothing from this service still limits it.
    with pytest.raises(RuntimeError, match="none of the models in your workspace's managed"):
        resolve(state={"opencode_static_models": other})


@pytest.fixture
def bedrock_catalogs(monkeypatch):
    """Fakes a Bedrock service's two gateway catalogs: Claude models, and every other model."""

    def serve(claude=(), others=(), *, claude_error=None):
        monkeypatch.setattr(
            provider_models, "list_provider_service_models", databricks.list_provider_service_models
        )
        monkeypatch.setattr(
            databricks,
            "list_anthropic_provider_models",
            lambda *a, **k: (list(claude), claude_error),
        )
        monkeypatch.setattr(
            databricks, "list_codex_provider_models", lambda *a, **k: (list(others), None)
        )

    return serve


@pytest.mark.parametrize("tool", PROVIDER_MODELS_TOOLS)
@pytest.mark.parametrize("provider_type", ["amazon_bedrock", "bedrock_mantle"])
def test_an_allow_all_bedrock_service_offers_its_gpt_and_open_models(
    tool, provider_type, workspace, bedrock_catalogs
):
    workspace(provider_type=provider_type, allow_all=True)
    bedrock_catalogs(claude=[CLAUDE], others=[GPT, DEEPSEEK])

    models = resolve(tool=tool)

    assert (models.messages, models.responses, models.chat) == ((CLAUDE,), (GPT,), (DEEPSEEK,))


@pytest.mark.parametrize("tool", PROVIDER_MODELS_TOOLS)
def test_a_failed_claude_listing_still_offers_the_other_models(tool, workspace, bedrock_catalogs):
    warnings = workspace(allow_all=True)
    bedrock_catalogs(others=[GPT, DEEPSEEK], claude_error="HTTP 403 Forbidden")

    models = resolve(tool=tool)

    assert (models.messages, models.responses, models.chat) == ((), (GPT,), (DEEPSEEK,))
    assert any("may be missing" in warning and "HTTP 403" in warning for warning in warnings)


def test_a_name_that_is_not_a_service_is_explained(workspace):
    workspace([CLAUDE])

    with pytest.raises(RuntimeError, match=r"takes a Model Provider Service .*'databricks-openai'"):
        resolve_provider_models_by_api("pi", {"workspace": WS}, "databricks-openai")


@pytest.mark.parametrize("tool", PROVIDER_MODELS_TOOLS)
def test_configure_writes_the_agents_config_from_the_services_models(monkeypatch, tool):
    from ucode import agents

    models = provider_models.ProviderModels(SERVICE, (CLAUDE,), (), (), CLAUDE, {}, {})
    calls = []
    # The writer's own output is covered by each agent's tests; this checks which one is called.
    monkeypatch.setattr(
        getattr(agents, tool),
        "write_tool_config",
        lambda state, model, **kw: calls.append((model, kw)) or (state, "tok"),
    )

    assert agents.configure_tool(tool, {"workspace": WS}, models_by_api=models) == {"workspace": WS}
    assert calls == [(CLAUDE, {"provider_models": models})]


def test_configure_refuses_a_services_models_for_another_agent():
    from ucode import agents

    models = provider_models.ProviderModels(SERVICE, (CLAUDE,), (), (), CLAUDE, {}, {})
    with pytest.raises(RuntimeError, match="Gemini CLI can't use a provider service's models"):
        agents.configure_tool("gemini", {"workspace": WS}, models_by_api=models)
