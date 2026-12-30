"""The models of a Model Provider Service, grouped by the API each one is called on.

OpenCode, Kilo and Pi speak several APIs, so `--provider` can offer them every chat model of a
service. The gateway passes a provider request through without translating it, so each model must
go to an API its provider serves: Claude on Anthropic Messages, GPT and o-series on OpenAI
Responses, the rest (DeepSeek, Kimi, GLM and other open models) on Chat Completions, and a Vertex
service's Gemini models on Gemini generateContent.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from ucode.agents.copilot import SYSTEM_AI_PREFIX
from ucode.constants import (
    API_ANTHROPIC_MESSAGES,
    API_CODEX_RESPONSES,
    API_GEMINI_GENERATE_CONTENT,
    API_MLFLOW_CHAT_COMPLETIONS,
    API_MLFLOW_RESPONSES,
    API_OPENAI_CHAT_COMPLETIONS,
    API_OPENAI_RESPONSES,
    MODEL_PROVIDER_SERVICE_HEADER,
)
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import (
    ANTHROPIC_FAMILIES,
    ANTHROPIC_PROVIDER_TYPE,
    EVERY_API_PROVIDER_LISTING_TOOLS,
    GEMINI_ENTERPRISE_PROVIDER_TYPE,
    bare_model_name,
    build_pi_base_urls,
    build_tool_base_url,
    get_databricks_token,
    is_agent_model,
    list_provider_service_models,
    map_claude_family_models,
    resolve_provider_launch_model,
    resolve_provider_service,
)
from ucode.string_utils import is_valid_catalog_schema_name
from ucode.ui import print_warning

MESSAGES = "messages"
RESPONSES = "responses"
CHAT = "chat"
GEMINI = "gemini"

# Agents that take their provider models from this module.
PROVIDER_MODELS_TOOLS = ("opencode", "kilo", "pi")

_API_TYPES = {
    MESSAGES: (API_ANTHROPIC_MESSAGES,),
    RESPONSES: (API_OPENAI_RESPONSES, API_CODEX_RESPONSES, API_MLFLOW_RESPONSES),
    CHAT: (API_OPENAI_CHAT_COMPLETIONS, API_MLFLOW_CHAT_COMPLETIONS),
    GEMINI: (API_GEMINI_GENERATE_CONTENT,),
}
_CHAT_GROUPS = (MESSAGES, RESPONSES, CHAT)
# The API groups each agent can call. Only Pi calls Gemini generateContent: OpenCode and Kilo keep
# the groups they always had, so a generateContent model is still skipped for them.
TOOL_API_GROUPS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(("opencode", "kilo"), _CHAT_GROUPS),
    "pi": (*_CHAT_GROUPS, GEMINI),
}
_O_SERIES_PATTERN = re.compile(r"^o\d")
# The selector prefix of the providers ug writes, as in `databricks-openai/gpt-5.5`.
_UG_PROVIDER_PREFIX = re.compile(r"^databricks-[a-z]+/")
# Pi takes a thinking level after the model, as in `gpt-5.5:high`. Ids can end in a tag of their
# own, as in `:0` or `:latest`, so only Pi's levels match.
PI_THINKING_SUFFIX = re.compile(r":(off|minimal|low|medium|high|xhigh)$")


@dataclass(frozen=True)
class ProviderModels:
    """What one launch or configure offers from a Model Provider Service. The model ids are the
    provider's own, which is what the gateway expects in the request."""

    service: str
    messages: tuple[str, ...]
    responses: tuple[str, ...]
    chat: tuple[str, ...]
    # The model to start on; always one of the above.
    start: str
    # Keyed by `messages`, `responses`, `chat` and `gemini`. `messages` has no `/v1`.
    base_urls: dict[str, str]
    # Every request needs these, or the gateway looks for a Databricks model instead.
    headers: dict[str, str]
    # Pi's Gemini models on generateContent; empty for every other agent.
    gemini: tuple[str, ...] = ()


def model_api(
    model: str,
    declared: Iterable[str] = (),
    *,
    provider_type: str = "",
    groups: Iterable[str] = _CHAT_GROUPS,
) -> tuple[str | None, str | None]:
    """The API to call ``model`` on, or None and why it can't be used. ``groups`` are the API
    groups the agent can call.

    ``declared`` is the APIs the service lists for the model. Among those, the name decides, because
    a service can list an API its provider rejects for the model. When the service lists APIs that
    leave out the name's, or the name says nothing, one of the listed APIs is used."""
    groups = tuple(groups)
    # Only a Vertex service serves generateContent through the gateway's provider route.
    if provider_type != GEMINI_ENTERPRISE_PROVIDER_TYPE:
        groups = tuple(group for group in groups if group != GEMINI)
    declared = tuple(declared)
    usable = [
        api for api, types in _API_TYPES.items() if api in groups and set(types) & set(declared)
    ]
    name = bare_model_name(model)
    # A listing declares no APIs, and Bedrock names embedding models `embed`, as in
    # `cohere.embed-english-v3`.
    if not is_agent_model(model) or "embed" in name:
        return None, "it isn't a chat model"
    if declared and not usable:
        return None, f"it isn't a chat model (it serves {', '.join(declared)})"
    # A Vertex service serves its models only on generateContent, whatever their names say.
    if (
        provider_type == GEMINI_ENTERPRISE_PROVIDER_TYPE
        and GEMINI in groups
        and (not usable or GEMINI in usable)
    ):
        return GEMINI, None
    by_name = _api_by_name(name, provider_type)
    if by_name is not None and by_name in groups and (not usable or by_name in usable):
        return by_name, None
    for api in (CHAT, RESPONSES, MESSAGES):
        if api in usable:
            return api, None
    return CHAT, None


def _api_by_name(name: str, provider_type: str) -> str | None:
    if "claude" in name:
        return MESSAGES
    if (name.startswith("gpt-") and "gpt-oss" not in name) or _O_SERIES_PATTERN.match(name):
        return RESPONSES
    if provider_type == ANTHROPIC_PROVIDER_TYPE:
        return MESSAGES
    return None


def provider_model_ids(listed: Iterable[str], service_name: str) -> list[str]:
    """The provider's own ids in an admin's model list, which can name a model as
    `<service>.<model>`. `*` stands for the whole service. Entries that can only name another
    source are left out: Databricks models and other wildcards."""
    ids = dict.fromkeys(model.removeprefix(f"{service_name}.") for model in listed)
    return [i for i in ids if not i.startswith(SYSTEM_AI_PREFIX) and not i.endswith(".*")]


def _requested_id(
    tool: str, requested: str | None, offered: Iterable[str], service_name: str
) -> str | None:
    """The provider's model id in a `--model` or managed default, without the parts the agent
    adds to it. An admin can name a model as `<service>.<model>`, as in a managed model list."""
    model = _UG_PROVIDER_PREFIX.sub("", (requested or "").strip())
    model = model.removeprefix(f"{service_name}.")
    if tool == "pi" and model not in offered:
        model = PI_THINKING_SUFFIX.sub("", model)
    return model or None


def resolve_provider_models_by_api(
    tool: str,
    state: dict,
    service_name: str,
    requested: str | None = None,
    *,
    managed_default: str | None = None,
) -> ProviderModels:
    """The models ``tool`` can use from Model Provider Service ``service_name``.

    ``requested`` is the launch's ``--model``. Without one, ``tool`` starts on ``managed_default``
    or the managed configuration's default in ``state``, or else on a model picked here. Raises
    RuntimeError when the service or the requested model can't be used."""
    # Local import: the agents package imports this module while it loads.
    from ucode.agents import TOOL_SPECS

    agent = TOOL_SPECS[tool]["display"]
    if not is_valid_catalog_schema_name(service_name):
        # Pi has a `--provider` of its own, which takes names like `databricks-openai`.
        raise RuntimeError(
            f"`ug {tool} --provider` takes a Model Provider Service "
            f"(<catalog>.<schema>.<name>), not '{service_name}'."
        )
    workspace = state["workspace"]
    token = get_databricks_token(workspace, state_cli_profile(state))
    service, error = resolve_provider_service(tool, service_name, workspace, token)
    if error or service is None:
        raise RuntimeError(error or f"Model provider service '{service_name}' was not found.")
    provider_type = service["provider_type"]
    targets = list(service.get("targets") or [])
    allow_all = bool(service.get("allow_all_targets"))
    listed: list[str] = []
    failure: str | None = None
    # The managed configuration's model list, when there is one, is all that may be offered.
    managed_list = state.get(f"{tool}_static_models") or []
    allowed = provider_model_ids(managed_list, service_name)
    limited = bool(managed_list) and "*" not in allowed
    if allow_all and not limited:
        listed, failure = list_provider_service_models(
            workspace,
            token,
            service_name,
            provider_type,
            every_api=tool in EVERY_API_PROVIDER_LISTING_TOOLS,
        )
    offered = list(dict.fromkeys([*targets, *listed]))
    if limited:
        offered = [model for model in allowed if allow_all or model in targets]
        allow_all = False
        if not offered:
            raise RuntimeError(
                f"Model provider service '{service_name}' offers none of the models in your "
                f"workspace's managed configuration for {agent}: {', '.join(managed_list)}."
            )

    named = _requested_id(tool, requested, offered, service_name)
    managed_default = managed_default or state.get(f"{tool}_default_model")
    default = _requested_id(
        tool, managed_default if isinstance(managed_default, str) else None, offered, service_name
    )
    families = map_claude_family_models(offered, ANTHROPIC_FAMILIES)
    if failure:
        # Without the listing, a family name such as `opus` may have no model to stand for.
        unknown_family = named in ANTHROPIC_FAMILIES and named not in families
        if unknown_family or not (targets or listed or named or default):
            raise RuntimeError(
                f"Could not list the models of '{service_name}': {failure}. "
                f"Name the one to start on with `ug {tool} --provider {service_name} --model <id>`."
            )
        # A Bedrock service's Claude and other models are listed apart, and one listing can fail.
        print_warning(
            f"Some models of {service_name} may be missing: {failure}."
            if listed
            else f"Could not list the models of {service_name}: {failure}."
        )
    if named in ANTHROPIC_FAMILIES:
        named = resolve_provider_launch_model(named, families)
    if default in ANTHROPIC_FAMILIES:
        if default not in families and not named:
            print_warning(
                f"{service_name} offers no '{default}' model, the default model of your "
                "workspace's managed configuration, so another model was picked."
            )
        default = families.get(default)
    if named and named not in offered and not allow_all:
        raise RuntimeError(
            (
                f"Your workspace's managed configuration doesn't allow '{named}'. "
                if limited
                else f"Model provider service '{service_name}' doesn't offer '{named}'. "
            )
            + f"Available models: {', '.join(offered)}."
        )
    if default and default not in offered and not allow_all:
        if not named:
            print_warning(
                f"{service_name} doesn't offer '{default}', the default model of your workspace's "
                "managed configuration, so another model was picked."
            )
        default = None

    declared = service.get("target_api_types") or {}
    # GEMINI comes last, so the start fallback below picks the same model it did before this group.
    by_api: dict[str, list[str]] = {MESSAGES: [], RESPONSES: [], CHAT: [], GEMINI: []}
    skipped: dict[str, str] = {}
    groups = TOOL_API_GROUPS.get(tool, _CHAT_GROUPS)
    # The listing can leave out models an allow-all service serves, so add the ones named here.
    for model in dict.fromkeys([*offered, *filter(None, (named, default))]):
        api, reason = model_api(
            model,
            declared.get(model) or (),
            provider_type=provider_type,
            groups=groups,
        )
        if api:
            by_api[api].append(model)
        else:
            skipped[model] = reason or ""
    if named and named in skipped:
        raise RuntimeError(f"{agent} can't use '{named}' of '{service_name}': {skipped[named]}.")
    # A listing can include any model of the provider; report only the ones the service declares.
    reported = "; ".join(f"{m} ({why})" for m, why in skipped.items() if m in targets)
    if not any(by_api.values()):
        raise RuntimeError(
            f"Model provider service '{service_name}' has no models {agent} can use."
            + (f" {reported}." if reported else "")
            + (
                f" Name one it serves with `ug {tool} --provider {service_name} --model <id>`."
                if allow_all
                else ""
            )
        )
    if reported:
        print_warning(f"Skipping models of {service_name} that {agent} can't use: {reported}.")
    if default in skipped:
        if not named:
            print_warning(
                f"{agent} can't use '{default}', the default model of your workspace's managed "
                f"configuration ({skipped[default]}), so another model was picked."
            )
        default = None
    start = (
        named
        or default
        or resolve_provider_launch_model(None, map_claude_family_models(by_api[MESSAGES]))
        or next(model for models in by_api.values() for model in models)
    )
    # The gateway serves providers on its `openai` route; its `mlflow` route refuses them.
    openai_url = f"{workspace}/ai-gateway/openai/v1"
    return ProviderModels(
        service=service_name,
        messages=tuple(by_api[MESSAGES]),
        responses=tuple(by_api[RESPONSES]),
        chat=tuple(by_api[CHAT]),
        start=start,
        base_urls={
            MESSAGES: build_tool_base_url("claude", workspace),
            RESPONSES: openai_url,
            CHAT: openai_url,
            # Pi's google-generative-ai provider appends the model's path to this.
            GEMINI: build_pi_base_urls(workspace)["gemini"],
        },
        headers={MODEL_PROVIDER_SERVICE_HEADER: service_name},
        gemini=tuple(by_api[GEMINI]),
    )
