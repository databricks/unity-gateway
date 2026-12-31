"""Pi coding agent: writes a ucode-private models.json with Databricks-backed providers.

Pi (https://pi.dev) is a multi-provider coding agent. We register these
providers in its `models.json`, each speaking the API dialect best suited to
that family's gateway path:

- `databricks-claude`  (api: anthropic-messages)       → /ai-gateway/anthropic
- `databricks-openai`  (api: openai-responses)         → /ai-gateway/codex/v1
- `databricks-gemini`  (api: google-generative-ai)     → /ai-gateway/gemini/v1beta
- `databricks-chat`    (api: openai-completions)       → /ai-gateway/mlflow/v1

Kimi, GLM and DeepSeek models use the openai provider: the gateway serves them
on its Responses route. The chat provider is only for a model named with
`--model` that has no Responses route.

Pi refuses a plain model name that isn't registered, so a live model named with
`--model` is added for that launch (`_named_model_provider`). A `system.ai` model ug
won't serve is refused before Pi starts. The picker otherwise keeps one Claude model
per family.

A Model Provider Service launch (`--provider`) registers only that service's models,
in the same providers but on its own URLs and with its routing header: the gateway
refuses `/ai-gateway/mlflow/v1` for these services.

Per-provider `compat` flags work around fields the gateway translators reject:

- claude: `supportsEagerToolInputStreaming: false` — the Anthropic translator
  rejects `tools[].eager_input_streaming` on the streaming + tools path that
  pi uses for every request. With this flag pi omits the per-tool field and
  sends the legacy `anthropic-beta: fine-grained-tool-streaming-...` header
  instead, which the gateway accepts.
- chat: `supportsStore: false` — the models behind it reject the `store` field.

Each provider's `apiKey` is pi's `!command` config value rather than a baked
bearer, so pi mints one per request via `ug auth-token` and nothing that
expires is written to `models.json` (the on-demand model OpenCode's auth plugin
already uses). A token still reaches the process environment: `launch` exports
`OAUTH_TOKEN` as before.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from ucode import metrics
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    atomic_write_text,
    backup_existing_file,
    deep_merge_dict,
    prepare_revert,
    read_jsonc_safe,
    write_json_file,
)
from ucode.constants import (
    AI_GATEWAY_REQUEST_TAGS_HEADER,
    API_ANTHROPIC_MESSAGES,
    API_CODEX_RESPONSES,
    API_GEMINI_GENERATE_CONTENT,
    API_MLFLOW_CHAT_COMPLETIONS,
    API_MLFLOW_RESPONSES,
    API_OPENAI_RESPONSES,
)
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import (
    ANTHROPIC_FAMILIES,
    build_auth_token_argv,
    build_pi_base_urls,
    cached_model_service_entries,
    classify_model_family,
    get_databricks_token,
    is_agent_model,
    list_model_service_entries,
    model_token_limits,
    older_claude_models,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.state import mark_tool_managed, save_state
from ucode.telemetry import agent_version, ucode_user_agent, ug_version
from ucode.ug_headers import ug_headers
from ucode.ui import print_warning_err, spinner
from ucode.workspace import workspace_headers

from .args import LaunchOptions, explicit_model_arg_value, with_model_arg
from .opencode_family import parse_version
from .provider_models import GEMINI, PI_THINKING_SUFFIX
from .request_tags import request_tags_header_value

if TYPE_CHECKING:
    from .provider_models import ProviderModels

PI_UCODE_HOME = APP_DIR / "pi-home"
PI_CONFIG_DIR = PI_UCODE_HOME / ".pi" / "agent"
PI_CONFIG_PATH = PI_CONFIG_DIR / "models.json"
PI_SETTINGS_PATH = PI_CONFIG_DIR / "settings.json"
PI_BACKUP_PATH = APP_DIR / "pi-models.backup.json"
PI_SETTINGS_BACKUP_PATH = APP_DIR / "pi-settings.backup.json"
PI_LAUNCH_HEADERS_EXTENSION_PATH = PI_UCODE_HOME / "ug-launch-headers.js"

# The first release published as SPEC["package"]. Older ones came from LEGACY_PACKAGE, whose `pi`
# command makes npm refuse to install the new package until it is removed. They still work with ug,
# so an old Pi gets a warning, not the `minimum_version_error` other agents stop on.
RENAMED_PACKAGE_VERSION = (0, 74, 0)
LEGACY_PACKAGE = "@mariozechner/pi-coding-agent"

SPEC: ToolSpec = {
    "binary": "pi",
    "package": "@earendil-works/pi-coding-agent",
    "display": "Pi",
    "config_path": PI_CONFIG_PATH,
    "backup_path": PI_BACKUP_PATH,
}

PROVIDER_NAMES = (
    "databricks-claude",
    "databricks-openai",
    "databricks-gemini",
    "databricks-chat",
)

PROVIDER_KEYS: list[list[str]] = [["providers", name] for name in PROVIDER_NAMES]

_RESPONSES_API_TYPES = frozenset({API_CODEX_RESPONSES, API_MLFLOW_RESPONSES, API_OPENAI_RESPONSES})
# The APIs Pi's providers speak. `openai/v1/chat/completions` isn't one: no provider uses that route.
_CHAT_API_TYPES = _RESPONSES_API_TYPES | {
    API_ANTHROPIC_MESSAGES,
    API_GEMINI_GENERATE_CONTENT,
    API_MLFLOW_CHAT_COMPLETIONS,
}

# A launch's `ug --header` / UG_HEADERS reach Pi through an extension loaded for that launch only,
# which reads them from LAUNCH_HEADERS_ENV. Nothing goes in models.json: every launch rewrites it and
# a running Pi reloads it, so another session would gain or lose them. The extension sets each value
# as is, which Pi would otherwise read as a shell command after a leading `!` or expand at `$`.
LAUNCH_HEADERS_ENV = "UG_PI_LAUNCH_HEADERS"
# Pi's `before_provider_headers` extension event. The model-compat runner reads it too.
UG_HEADERS_VERSION = (0, 80, 4)
# The event sees only the headers. Every ug provider sends ug's `ucode/` User-Agent, so a request
# without it goes to one of your own providers and is left alone.
_LAUNCH_HEADERS_EXTENSION = """\
// Written by ug. Adds a ug launch's `ug --header` / UG_HEADERS headers to ug's own model requests.
const launchHeaders = JSON.parse(process.env.LAUNCH_HEADERS_ENV || "{}");

export default function (pi) {
  pi.on("before_provider_headers", (event) => {
    const names = Object.keys(event.headers);
    const userAgent = names.find((name) => name.toLowerCase() === "user-agent");
    if (!String(event.headers[userAgent] ?? "").startsWith("ucode/")) return;
    const present = new Set(names.map((name) => name.toLowerCase()));
    for (const [name, value] of Object.entries(launchHeaders)) {
      if (!present.has(name.toLowerCase())) event.headers[name] = value;
    }
  });
}
""".replace("LAUNCH_HEADERS_ENV", LAUNCH_HEADERS_ENV)
# Pi takes these as its first argument and sends no model request for them.
_PI_SUBCOMMANDS = frozenset(
    {"auth", "config", "install", "list", "mcp", "remove", "uninstall", "update"}
)

# The oldest Claude version Pi's model picker lists. `--model` accepts older ones by name.
_OLDEST_LISTED_CLAUDE_VERSION = (4, 5)

# Old provider names earlier ucode versions wrote; cleaned up on each write so
# users don't end up with stale entries pointing at routes that 400.
LEGACY_PROVIDER_NAMES = ("databricks-anthropic", "databricks-codex", "databricks-oss")


def outdated_version_warning() -> str | None:
    """How to upgrade a Pi installed from the old package, or None."""
    installed = agent_version(SPEC["binary"])
    parsed = parse_version(installed)
    if parsed is None or parsed >= RENAMED_PACKAGE_VERSION:
        return None
    return (
        f"Pi {installed} is outdated, and its npm package has been renamed. Upgrade with "
        f"`npm uninstall -g {LEGACY_PACKAGE}`, then `npm install -g {SPEC['package']}`."
    )


def _resolve_model_selector(
    model: str,
    claude_models: dict[str, str],
    codex_models: list[str],
    gemini_models: list[str],
    chat_models: list[str] | None = None,
) -> str:
    """Return a Pi model selector in `<provider>/<model>` form when possible."""
    for name in PROVIDER_NAMES:
        if model.startswith(f"{name}/"):
            return model
    if model in claude_models.values():
        return f"databricks-claude/{model}"
    if model in codex_models:
        return f"databricks-openai/{model}"
    if model in gemini_models:
        return f"databricks-gemini/{model}"
    if model in (chat_models or []):
        return f"databricks-chat/{model}"
    return model


def model_selector(model: str) -> str:
    """The ``<provider>/<model>`` name Pi uses for one model, or the plain name if no family fits."""
    families = _managed_model_families({"pi_models": [model]})
    return _resolve_model_selector(model, *families) if families else model


# Pi asks for 16,384 output tokens when an entry sets no `maxTokens`. The gateway rejects that for
# these open models on either route (it offers some on Responses too), and its listing gives no
# cap, so these come from its refusals.
_SYSTEM_AI_OPEN_MODEL_OUTPUT_TOKENS = {
    "gemma-3": 8192,
    "llama-3": 8192,
    "llama-4": 8192,
    "qwen3-next": 10_000,
}
# Any other chat-only model ug has no limits for asks for the smallest of them.
_SYSTEM_AI_CHAT_OUTPUT_TOKENS = 8192


def _system_ai_output_tokens(model: str, *, chat: bool) -> int | None:
    """How many output tokens a workspace model ug has no limits for asks for, or None for Pi's."""
    for family, tokens in _SYSTEM_AI_OPEN_MODEL_OUTPUT_TOKENS.items():
        if family in model:
            return tokens
    return _SYSTEM_AI_CHAT_OUTPUT_TOKENS if chat else None


def _model_entry(model: str, *, output_fallback: int | None = None) -> dict:
    """A `models.json` entry with the limits ug knows, else ``output_fallback`` output tokens."""
    limits = model_token_limits(model)
    if limits is not None:
        return {"id": model, "contextWindow": limits["context"], "maxTokens": limits["output"]}
    if output_fallback is not None:
        return {"id": model, "maxTokens": output_fallback}
    return {"id": model}


def render_overlay(
    model: str,
    api_key: str,
    pi_base_urls: dict[str, str],
    claude_models: dict[str, str],
    codex_models: list[str],
    gemini_models: list[str],
    chat_models: list[str] | None = None,
    extra_headers: dict[str, str] | None = None,
    system_ai_output_caps: bool = False,
) -> tuple[dict, list[list[str]]]:
    """Return (overlay, managed_key_paths) for Pi's private agent config.

    ``api_key`` is a pi config value, not necessarily a literal bearer: see
    ``build_pi_api_key`` for the `!command` form every provider gets.
    ``extra_headers`` go on every provider. ``system_ai_output_caps`` bounds the output of the
    workspace's open models to what the gateway accepts."""
    providers: dict = {}
    keys: list[list[str]] = [["model"]]

    def output_cap(model: str, *, chat: bool) -> int | None:
        return _system_ai_output_tokens(model, chat=chat) if system_ai_output_caps else None

    # Pi expands header values that match an env var name. Our UA contains
    # `/` and a space so it can never collide — safe to pass as a literal.
    ua_headers = {"User-Agent": ucode_user_agent(ug_version(), f"pi/{agent_version('pi')}")}
    request_tags = request_tags_header_value()
    if request_tags:
        # Similarly to UA, request_tags is a JSON object (validated in `request_tags_header_value()`)
        # so it can never collide with an env var name
        ua_headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = request_tags
    gateway_url = next(iter(pi_base_urls.values()), None)
    if gateway_url:
        ua_headers.update(workspace_headers(gateway_url))
    ua_headers.update(extra_headers or {})

    claude_ids = list(dict.fromkeys(claude_models.values()))
    if claude_ids:
        providers["databricks-claude"] = {
            "baseUrl": pi_base_urls["claude"],
            "api": "anthropic-messages",
            "apiKey": api_key,
            "authHeader": True,
            # Gateway's Anthropic translator rejects per-tool
            # `eager_input_streaming` on the streaming + tools path. Pi sends
            # the legacy beta header instead when this is false.
            "compat": {"supportsEagerToolInputStreaming": False},
            "headers": ua_headers,
            "models": [_model_entry(m) for m in claude_ids],
        }
        keys.append(["providers", "databricks-claude"])
    if codex_models:
        providers["databricks-openai"] = {
            "baseUrl": pi_base_urls["openai"],
            "api": "openai-responses",
            "apiKey": api_key,
            "authHeader": True,
            "headers": ua_headers,
            "models": [
                _model_entry(m, output_fallback=output_cap(m, chat=False)) for m in codex_models
            ],
        }
        keys.append(["providers", "databricks-openai"])
    if gemini_models:
        providers["databricks-gemini"] = {
            "baseUrl": pi_base_urls["gemini"],
            "api": "google-generative-ai",
            "apiKey": api_key,
            "authHeader": True,
            "headers": ua_headers,
            "models": [_model_entry(m) for m in gemini_models],
        }
        keys.append(["providers", "databricks-gemini"])
    if chat_models:
        providers["databricks-chat"] = {
            "baseUrl": pi_base_urls["chat"],
            "api": "openai-completions",
            "apiKey": api_key,
            "authHeader": True,
            "compat": {"supportsStore": False},
            "headers": ua_headers,
            "models": [
                _model_entry(m, output_fallback=output_cap(m, chat=True)) for m in chat_models
            ],
        }
        keys.append(["providers", "databricks-chat"])
    overlay: dict = {
        "model": _resolve_model_selector(model, claude_models, codex_models, gemini_models),
    }
    if providers:
        overlay["providers"] = providers
    return overlay, keys


def build_pi_api_key(state: dict) -> str:
    """Return the `!command` apiKey value pi resolves before every request.

    Pi runs a leading-`!` config value as a command and uses its stdout, and it
    resolves the provider apiKey per provider request rather than once per
    process, so the token is minted on demand and never lands in the config.

    No `--force-refresh`: pi has no token cache of its own on this path, so
    forcing a mint would round-trip to the workspace every turn. Plain
    `auth-token` serves the CLI's cached token until it nears expiry.

    Always POSIX-quoted: pi runs `!command` values through bash on every OS
    (Git Bash on Windows), which strips the backslashes from a cmd.exe-style
    ``C:\\...\\ug.exe`` path."""
    argv = build_auth_token_argv(
        state["workspace"],
        state_cli_profile(state),
        use_pat=bool(state.get("use_pat")),
    )
    return "!" + shlex.join(argv)


def _not_configured(model: str, reason: str) -> RuntimeError:
    # The model-compat runner matches these first words to report the model as not supported.
    return RuntimeError(
        f"Pi model '{model}' is not configured: {reason}. "
        "Run `ug pi --list-models` to see the models ug configures."
    )


def _named_model_provider(model: str, workspace: str, token: str) -> str | None:
    """The provider for a live model Pi doesn't list, or None if ug didn't find it.

    Raises when ug knows it doesn't serve the model: Pi would only fail to find it. A model missing
    from the listing isn't refused, because a listing can end early on a failed page."""
    entries = cached_model_service_entries(workspace, token)
    if entries is None:
        if not is_agent_model(model):
            # Refused below anyway, so the listing isn't fetched just for that.
            raise _not_configured(model, "it isn't a chat model")
        # A launch that skipped discovery, as `--skip-preflight` does, has no listing yet.
        with spinner(f"Looking up {model}..."):
            entries, reason = list_model_service_entries(workspace, token)
        if reason:
            print_warning_err(f"Couldn't check whether {model} is available: {reason}")
    entry = next((entry for entry in entries if entry.id == model), None)
    # Every Pi request offers tools, so the gateway's own report decides first.
    if entry is not None and entry.tool_calling is False:
        raise _not_configured(model, "the gateway says it can't call tools, which Pi needs")
    if not is_agent_model(model):
        raise _not_configured(model, "it isn't a chat model")
    if entry is None:
        return None
    # A model that lists only other APIs, such as embeddings, can't chat. One that lists none might.
    if entry.api_types and _CHAT_API_TYPES.isdisjoint(entry.api_types):
        raise _not_configured(model, "it offers no chat API")
    family = classify_model_family(model)
    if family in ANTHROPIC_FAMILIES:
        return "claude"
    if family == "gemini":
        return "gemini"
    # The API types are only advisory, so they pick the route just for models of no known family.
    chat_only = API_MLFLOW_CHAT_COMPLETIONS in entry.api_types and _RESPONSES_API_TYPES.isdisjoint(
        entry.api_types
    )
    return "chat" if family is None and chat_only else "openai"


def _without_ug_entries(config: dict) -> dict:
    """Pi's models.json or settings.json without what ug writes: its providers and default model."""
    ug_providers = (*PROVIDER_NAMES, *LEGACY_PROVIDER_NAMES)
    providers = config.get("providers")
    if isinstance(providers, dict):
        for name in ug_providers:
            providers.pop(name, None)
        if not providers:
            del config["providers"]
    model = config.get("model")
    if isinstance(model, str) and model.startswith(
        (*(f"{p}/" for p in ug_providers), "system.ai.")
    ):
        del config["model"]
    if config.get("defaultProvider") in ug_providers:
        config.pop("defaultProvider")
        config.pop("defaultModel", None)
    return config


def _has_ug_entries(path: Path) -> bool:
    config = read_jsonc_safe(path)
    return _without_ug_entries(copy.deepcopy(config)) != config


def prepare_config_revert() -> None:
    """Leave only the user's own settings for revert to restore."""
    for config_path, backup_path in (
        (PI_CONFIG_PATH, PI_BACKUP_PATH),
        (PI_SETTINGS_PATH, PI_SETTINGS_BACKUP_PATH),
    ):
        prepare_revert(
            config_path,
            backup_path,
            read=read_jsonc_safe,
            write=write_json_file,
            without_ug_entries=_without_ug_entries,
        )


def _provider_service_selector(provider_models: ProviderModels) -> str:
    """The ``<provider>/<model>`` name of the service's start model.

    Pi has built-in providers that list some of the same ids, so a plain id could pick theirs."""
    return _resolve_model_selector(
        provider_models.start,
        {model: model for model in provider_models.messages},
        list(provider_models.responses),
        list(provider_models.gemini),
        list(provider_models.chat),
    )


def _provider_service_overlay(
    state: dict, provider_models: ProviderModels
) -> tuple[dict, list[list[str]]]:
    """Pi's config for a Model Provider Service: its models only, none of the workspace's."""
    urls = provider_models.base_urls
    return render_overlay(
        _provider_service_selector(provider_models),
        build_pi_api_key(state),
        {
            "claude": urls["messages"],
            "openai": urls["responses"],
            "gemini": urls[GEMINI],
            "chat": urls["chat"],
        },
        {model: model for model in provider_models.messages},
        list(provider_models.responses),
        list(provider_models.gemini),
        list(provider_models.chat),
        extra_headers=provider_models.headers,
    )


def _workspace_overlay(
    state: dict, model: str, token: str, named_model: str | None
) -> tuple[dict, list[list[str]]]:
    """Pi's config for the workspace's own models, or its admin's list."""
    pi_base_urls = state.get("base_urls", {}).get("pi") or build_pi_base_urls(state["workspace"])
    managed_families = _managed_model_families(state)
    claude_models, codex_models, gemini_models = managed_families or (
        state.get("claude_models") or {},
        [*(state.get("codex_models") or []), *(state.get("oss_models") or [])],
        state.get("gemini_models") or [],
    )
    if claude_models and managed_families is None:
        # `--skip-preflight` fetches no listing, so it adds none rather than slow the launch down.
        live = cached_model_service_entries(state["workspace"], token) or []
        older = older_claude_models(
            claude_models.values(),
            [entry.id for entry in live],
            oldest=_OLDEST_LISTED_CLAUDE_VERSION,
        )
        claude_models = {**claude_models, **dict(zip(older, older, strict=True))}
    chat_models: list[str] = []
    # Pi accepts a thinking level after the model, as in `model:high`.
    named = re.sub(r":[a-z]+$", "", named_model or "")
    listed = {*claude_models.values(), *codex_models, *gemini_models}
    # An admin's list is the whole choice, so naming another model doesn't add it. A list Pi can't
    # serve doesn't apply: Pi offers the discovered models, and any other live one by name.
    if named.startswith("system.ai.") and named not in listed:
        if managed_families is not None:
            on_list = named in (state.get("pi_models") or [])
            raise _not_configured(
                named,
                "ug can't give Pi that model from your admin's Pi model list"
                if on_list
                else "your admin's Pi model list doesn't include it",
            )
        provider = _named_model_provider(named, state["workspace"], token)
        if provider == "claude":
            claude_models = {**claude_models, named: named}
        elif provider == "openai":
            codex_models = [*codex_models, named]
        elif provider == "gemini":
            gemini_models = [*gemini_models, named]
        elif provider == "chat":
            chat_models = [named]
    return render_overlay(
        model,
        build_pi_api_key(state),
        pi_base_urls,
        claude_models,
        codex_models,
        gemini_models,
        chat_models,
        system_ai_output_caps=True,
    )


def write_tool_config(
    state: dict,
    model: str,
    token: str | None = None,
    *,
    named_model: str | None = None,
    provider_models: ProviderModels | None = None,
) -> tuple[dict, str]:
    """Write Pi's config for a launch on ``model``. ``named_model`` is the user's own ``--model``.

    With ``provider_models``, the config holds only that Model Provider Service's models and starts
    on its ``start`` model instead."""
    backup_existing_file(PI_CONFIG_PATH, PI_BACKUP_PATH, has_ug_entries=_has_ug_entries)
    if token is None:
        token = get_databricks_token(state["workspace"], state_cli_profile(state))
    if provider_models is not None:
        overlay, managed_keys = _provider_service_overlay(state, provider_models)
    else:
        overlay, managed_keys = _workspace_overlay(state, model, token, named_model)
    existing = read_jsonc_safe(PI_CONFIG_PATH)
    providers = existing.get("providers")
    if isinstance(providers, dict):
        for stale in (*PROVIDER_NAMES, *LEGACY_PROVIDER_NAMES):
            providers.pop(stale, None)
    merged = deep_merge_dict(existing, overlay)
    write_json_file(PI_CONFIG_PATH, merged)
    _write_settings(overlay["model"])
    state = mark_tool_managed(state, "pi", managed_keys)
    save_state(state)
    return state, token


def _write_settings(model_selector: str) -> None:
    # Pin defaultProvider/defaultModel in settings.json so Pi doesn't fall
    # through to an env-key-backed provider (e.g. HF_TOKEN exposing
    # huggingface) in `findInitialModel` when no --model is passed.
    provider, _, model_id = model_selector.partition("/")
    if not model_id:
        return
    backup_existing_file(PI_SETTINGS_PATH, PI_SETTINGS_BACKUP_PATH, has_ug_entries=_has_ug_entries)
    existing = read_jsonc_safe(PI_SETTINGS_PATH)
    merged = deep_merge_dict(existing, {"defaultProvider": provider, "defaultModel": model_id})
    write_json_file(PI_SETTINGS_PATH, merged)


def _managed_model_families(state: dict) -> tuple[dict[str, str], list[str], list[str]] | None:
    """Split a managed config's ``pi_models`` into the per-family inputs Pi's providers need.

    Pi builds one provider block per family, so a flat list has to be classified back out. Returns
    None when the managed models yield no family Pi can serve, leaving the workspace-wide discovery
    lists in play rather than writing a config with no usable provider.
    """
    managed = state.get("pi_models")
    if not isinstance(managed, list) or not managed:
        return None
    claude: dict[str, str] = {}
    codex: list[str] = []
    gemini: list[str] = []
    for model in managed:
        if not isinstance(model, str) or not model.strip():
            continue
        family = classify_model_family(model)
        if family in ANTHROPIC_FAMILIES:
            # A family's second model is keyed by name: Pi offers every model the admin listed.
            claude[model if family in claude else family] = model
        elif family in ("codex", "oss"):
            codex.append(model)
        elif family == "gemini":
            gemini.append(model)
    if not (claude or codex or gemini):
        return None
    return claude, codex, gemini


def default_model(state: dict) -> str | None:
    """Prefer Claude opus → sonnet → haiku; fall back to codex, gemini.

    A managed config's ``pi_default_model`` and ``pi_models`` both win outright: the former is
    the admin's chosen session start, the latter their allowlist. Workspace-wide discovery falls back.
    """
    if isinstance(state.get("pi_default_model"), str):
        return state.get("pi_default_model")
    managed = state.get("pi_models")
    if isinstance(managed, list) and managed:
        return managed[0]
    claude_models = state.get("claude_models") or {}
    for family in ("opus", "sonnet", "haiku"):
        if claude_models.get(family):
            return claude_models[family]
    codex_models = state.get("codex_models") or []
    if codex_models:
        return codex_models[0]
    gemini_models = state.get("gemini_models") or []
    if gemini_models:
        return gemini_models[0]
    return next(iter([*claude_models.values(), *(state.get("oss_models") or [])]), None)


def _configure_launch(
    state: dict,
    named_model: str | None = None,
    provider_models: ProviderModels | None = None,
) -> str:
    model = provider_models.start if provider_models else default_model(state)
    if not model:
        raise RuntimeError("No Pi model is available on this workspace.")
    _, token = write_tool_config(
        state, model, named_model=named_model, provider_models=provider_models
    )
    return token


def _select_provider_service_model(
    tool_args: list[str], provider_models: ProviderModels
) -> list[str]:
    """``tool_args`` with ``--model`` naming the service's model by its full selector."""
    selector = _provider_service_selector(provider_models)

    def full_name(value: str) -> str:
        # Pi takes a thinking level after the model, as in `opus:high`; ids can end in one too.
        if value.endswith(provider_models.start):
            return selector
        level = PI_THINKING_SUFFIX.search(value)
        return selector + level.group() if level else selector

    model = explicit_model_arg_value(tool_args)
    return tool_args if model is None else with_model_arg(tool_args, full_name(model))


@dataclass(frozen=True)
class LaunchHeaders:
    """What loads this launch's headers into Pi: its extension's arguments and their values."""

    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)


def _launch_headers(tool_args: list[str]) -> LaunchHeaders:
    headers = ug_headers()
    if not headers or (tool_args and tool_args[0] in _PI_SUBCOMMANDS):
        return LaunchHeaders()
    installed = agent_version(SPEC["binary"])
    parsed = parse_version(installed)
    if parsed is None or parsed < UG_HEADERS_VERSION:
        which = f"Pi {installed}" if parsed else "Pi, whose version ug couldn't read,"
        print_warning_err(
            f"{which} won't send your `ug --header` / UG_HEADERS headers: "
            "that needs Pi 0.80.4 or later."
        )
        return LaunchHeaders()
    write_launch_headers_extension()
    return LaunchHeaders(
        args=("--extension", str(PI_LAUNCH_HEADERS_EXTENSION_PATH)),
        env={LAUNCH_HEADERS_ENV: json.dumps(headers)},
    )


def write_launch_headers_extension() -> None:
    path = PI_LAUNCH_HEADERS_EXTENSION_PATH
    try:
        if path.read_text(encoding="utf-8") == _LAUNCH_HEADERS_EXTENSION:
            return
    except OSError:
        path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic: a concurrent launch may be loading it.
    atomic_write_text(path, _LAUNCH_HEADERS_EXTENSION)


def build_runtime_env(token: str) -> dict[str, str]:
    env = os.environ.copy()
    env["OAUTH_TOKEN"] = token
    env["PI_CODING_AGENT_DIR"] = str(PI_CONFIG_DIR)
    return env


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    """Launch Pi; it re-resolves its apiKey command per request, so no refresher."""
    if warning := outdated_version_warning():
        print_warning_err(warning)  # Pi's own output owns stdout in print and JSON modes.
    provider_models = options.provider_models
    launch_headers = _launch_headers(tool_args)
    token = _configure_launch(state, explicit_model_arg_value(tool_args), provider_models)
    if provider_models:
        tool_args = _select_provider_service_model(tool_args, provider_models)
    env = {**build_runtime_env(token), **launch_headers.env}

    metrics.agent_handoff()
    proc = subprocess_cross_os.popen([SPEC["binary"], *launch_headers.args, *tool_args], env=env)
    try:
        returncode = proc.wait()
    except KeyboardInterrupt:
        proc.send_signal(signal.SIGINT)
        returncode = proc.wait()

    raise SystemExit(returncode)


def validate_cmd(binary: str) -> list[str]:
    return [binary, "--print", "say hi in 5 words or less"]
