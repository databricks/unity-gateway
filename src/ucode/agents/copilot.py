"""GitHub Copilot CLI agent: runs Copilot against a per-session Databricks model registry.

Copilot reads its BYOK models from a providers.json registry (`COPILOT_PROVIDERS_CONFIG`). Each
`ug copilot` launch writes one (~/.copilot/ug-providers-<id>.json) listing every Databricks
model Copilot can use,
so `/model` switches between them mid-session, across wire APIs. Each family keeps its native
wire: Claude on the gateway's Anthropic endpoint (with Copilot's catalog id as `modelId`, so
Copilot sends Claude request settings), GPT 5+ on Responses (Copilot sends `temperature: 0` on Chat
Completions, which those models reject), older GPT on Chat Completions. GLM, Kimi and DeepSeek
models use Chat Completions, the one chat API all of them serve, and so does any other model whose
listing shows Chat Completions and tool calling. Gemini models are excluded: Databricks' Gemini
translation of Chat Completions rejects the `tool_choice` Copilot sends for them.

`ug copilot --provider` registers a Model Provider Service's models instead: its Claude models on
the Anthropic endpoint, its other chat models on the gateway's native OpenAI route, with every
registry provider sending the service's routing header. `ug copilot --model-location` registers
the model services of one Unity Catalog schema: those named like Claude, GPT, GLM, Kimi or
DeepSeek models on their usual wire, the rest on the Anthropic endpoint like Claude Code, which the gateway
translates. A service on the Anthropic endpoint that routes to a Claude model gets that model's catalog id, so
Copilot sends it Claude's request settings.

Copilot holds its provider credential for the whole session, so every provider points at a
per-session loopback proxy (`gateway_proxy.start_gateway_auth_proxy`): Copilot authenticates to
the proxy with a random session secret, written only into the session registry, and the proxy
forwards each request with a fresh Databricks token. ~/.copilot/ucode.env is written for
inspection and `revert`; Copilot never reads it and it never holds a credential.
"""

from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID, uuid4

from ucode import jsonc, metrics
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    backup_existing_file,
    is_dry_run,
    parse_dotenv,
    prepare_own_file_revert,
    read_json_safe,
    write_dotenv,
    write_json_file,
)
from ucode.constants import (
    AI_GATEWAY_REQUEST_TAGS_HEADER,
    API_ANTHROPIC_MESSAGES,
    API_CODEX_RESPONSES,
    API_GEMINI_GENERATE_CONTENT,
    API_MLFLOW_CHAT_COMPLETIONS,
    API_MLFLOW_RESPONSES,
    API_OPENAI_CHAT_COMPLETIONS,
    API_OPENAI_RESPONSES,
    LOOPBACK_HOST,
    MODEL_PROVIDER_SERVICE_HEADER,
)
from ucode.custom_oauth import launch_token
from ucode.databricks import (
    ANTHROPIC_FAMILIES,
    ANTHROPIC_PROVIDER_TYPE,
    BEDROCK_PROVIDER_TYPES,
    EVERY_API_PROVIDER_LISTING_TOOLS,
    GEMINI_ENTERPRISE_PROVIDER_TYPE,
    MICROSOFT_FOUNDRY_PROVIDER_TYPE,
    AnthropicModelCatalog,
    ModelServiceEntry,
    bare_model_name,
    build_copilot_base_url,
    build_tool_base_url,
    cached_model_service_entries,
    get_model_provider_service,
    get_model_service,
    is_agent_model,
    is_copilot_seat_relay,
    list_anthropic_model_catalog,
    list_model_service_entries,
    list_provider_service_models,
    model_service_backing_model,
    model_version_sort_key,
    resolve_provider_service,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)
from ucode.smart_routing.routing import unwrap_anthropic_gateway_model
from ucode.state import load_state, mark_tool_managed, save_state
from ucode.string_utils import model_picker_label
from ucode.telemetry import agent_version, ucode_user_agent, ug_version
from ucode.ug_headers import launch_headers_adder
from ucode.ui import print_err, print_warning
from ucode.workspace import SELECTOR_HEADER_NAMES, state_workspace_key

from .args import LaunchOptions, explicit_model_arg_value
from .request_tags import request_tags_header_value

COPILOT_CONFIG_DIR = Path.home() / ".copilot"
COPILOT_ENV_PATH = COPILOT_CONFIG_DIR / "ucode.env"
COPILOT_MCP_CONFIG_PATH = COPILOT_CONFIG_DIR / "mcp-config.json"
COPILOT_BACKUP_PATH = APP_DIR / "copilot-ucode-env.backup"
# Older ug versions kept their servers in a side file loaded with `--additional-mcp-config`.
LEGACY_MCP_CONFIG_PATH = COPILOT_CONFIG_DIR / "ucode-mcp-config.json"
LEGACY_MCP_BACKUP_PATH = APP_DIR / "copilot-ucode-mcp-config.backup.json"
COPILOT_PROXY_LOG_PATH = APP_DIR / "logs" / "copilot-proxy.log"
_REGISTRY_PREFIX = "ug-providers-"
_REGISTRY_LOCK_NAME = "ug-providers.lock"

# Older versions send `temperature: 0` to models they do not know, which Amazon Ergo rejects.
MINIMUM_COPILOT_VERSION = (1, 0, 106)

SPEC: ToolSpec = {
    "binary": "copilot",
    "package": "@github/copilot",
    "display": "GitHub Copilot CLI",
    "config_path": COPILOT_ENV_PATH,
    "backup_path": COPILOT_BACKUP_PATH,
}

MANAGED_KEYS: list[str] = ["COPILOT_MODEL", "COPILOT_OFFLINE"]
LEGACY_ENV_KEYS = [
    "OPENAI_BASE_URL",
    "OPENAI_API_KEY",
    "COPILOT_PROVIDER_API_KEY",
    # Single-provider settings earlier versions wrote; the session registry replaces them.
    "COPILOT_PROVIDER_TYPE",
    "COPILOT_PROVIDER_BASE_URL",
    "COPILOT_PROVIDER_WIRE_API",
    "COPILOT_PROVIDER_MODEL_ID",
]
# Earlier versions wrote the Databricks token (or PAT) under these keys.
CREDENTIAL_ENV_KEYS = ("COPILOT_PROVIDER_BEARER_TOKEN", "OAUTH_TOKEN")
CATALOG_STATE_KEY = "copilot_catalog"
# The provider type of each Model Provider Service the managed model list names targets of.
PROVIDER_TYPES_STATE_KEY = "copilot_provider_types"
# The Copilot CLI version configure found, for the managed-config read's User-Agent.
VERSION_STATE_KEY = "copilot_cli_version"
# The Model Provider Service this launch routes through; set by the launch command, never saved.
LAUNCH_PROVIDER_SERVICE_KEY = "_copilot_launch_provider_service"
# The Unity Catalog schema whose model services this launch uses; never saved.
LAUNCH_MODEL_LOCATION_KEY = "_copilot_launch_model_location"

# The wire APIs Copilot speaks; `responses` and `completions` are Copilot's `wireApi` values.
WIRE_ANTHROPIC = "anthropic"
WIRE_RESPONSES = "responses"
WIRE_COMPLETIONS = "completions"

PROVIDER_NAMES: dict[str, str] = {
    WIRE_ANTHROPIC: "databricks",
    WIRE_RESPONSES: "databricks-responses",
    WIRE_COMPLETIONS: "databricks-completions",
}
# Earlier registries' provider names, still accepted in `--model`.
LEGACY_PROVIDER_NAMES = ("dbx-anthropic", "dbx-responses", "dbx-completions")
_WIRE_ROUTES: dict[str, tuple[str, ...]] = {
    WIRE_ANTHROPIC: (API_ANTHROPIC_MESSAGES,),
    WIRE_RESPONSES: (API_MLFLOW_RESPONSES, API_OPENAI_RESPONSES, API_CODEX_RESPONSES),
    WIRE_COMPLETIONS: (API_MLFLOW_CHAT_COMPLETIONS, API_OPENAI_CHAT_COMPLETIONS),
}
_UNSUPPORTED_MODELS = {
    "claude-opus-4-1": "the gateway rejects the thinking settings Copilot sends for it",
}
# Models whose listing shows Chat Completions and tool calling, but that fail in Copilot. Unless the
# entry says otherwise, remove it once the model edits a file and runs its test on the first try in two
# model-compatibility runs in a row (factory/model_tests).
_FAILING_MODELS = {
    "gpt-oss-120b": "its tool calls get lost, so it can't finish coding tasks",
    "gpt-oss-20b": "its tool calls get lost, so it can't finish coding tasks",
    "gemma-3-12b": "it often fails coding tasks",
    "llama-4-maverick": "it often writes its tool calls as text, so it can't finish coding tasks",
}
_GATEWAY_ALIAS_PREFIX = "anthropic-aigw-"
SYSTEM_AI_PREFIX = "system.ai."
_GPT_MODEL_MAJOR_PATTERN = re.compile(r"^gpt-(\d+)o?(?=$|[.-])")
_CLAUDE_DASHED_VERSION_PATTERN = re.compile(r"-(\d+)-(\d+)$")
# Anthropic, Bedrock and Vertex Claude ids end in a release date — dashed on Anthropic and
# Bedrock, `@`-dated on Vertex — and, on Bedrock, a version: `-20250929-v1:0`.
_CLAUDE_RELEASE_SUFFIX_PATTERN = re.compile(r"(?:-\d{8}|@\d{8})?(?:-v\d+(?::\d+)?)?$")
_CLAUDE_HAIKU_MAJOR_PATTERN = re.compile(r"^claude-haiku-(\d+)")
# Model Provider Service ids write versions with dots (`gpt-5.6`) or no separator (`o3`); the
# version sort reads dash-separated digits.
_DOTTED_VERSION_PATTERN = re.compile(r"(?<=\d)\.(?=\d)")
_O_SERIES_PATTERN = re.compile(r"^o(?=\d)")
_CLAUDE_CATALOG_VERSION_PATTERN = re.compile(r"^claude-([a-z]+)-(\d+)(?:\.(\d+))?$")
# A Claude model ID as Anthropic catalogs spell it, e.g. `claude-opus-5-5`.
_CLAUDE_VERSIONED_NAME_PATTERN = re.compile(r"claude-[a-z]+-\d+(?:-\d{1,2})?")

# (max_input_tokens, max_tokens) of Claude models the gateway lists no limits for.
_CLAUDE_1M_TOKENS = (1_000_000, 128_000)
_CLAUDE_200K_TOKENS = (200_000, 32_000)

_OPEN_MODEL_PATTERN = re.compile(r"^(?:glm|kimi|deepseek)-")
# (max_input_tokens, max_tokens), so Copilot's prompt is 687K: the GLM, Kimi and DeepSeek models
# served today take 1,048,576 tokens, but Copilot counts tokens like GPT, and how far that
# under-counts their tokenizers is unmeasured.
_OPEN_MODEL_TOKENS = (687_000 + 32_000, 32_000)

# Copilot compacts its history and retries only when an error calls the prompt too long in words it
# knows; the gateway's context-overflow errors for open models use others.
_GATEWAY_CONTEXT_OVERFLOW_PATTERN = re.compile(
    r"Input exceeds the model's maximum context length"
    r"|The input \(\d+ tokens\) is longer than the model's context length"
)
_COPILOT_CONTEXT_OVERFLOW_PREFIX = "prompt is too long: "

# Provider types that serve other models besides Claude, but serve Claude only on the Anthropic route.
_CLAUDE_ON_ANTHROPIC_PROVIDER_TYPES = (MICROSOFT_FOUNDRY_PROVIDER_TYPE, *BEDROCK_PROVIDER_TYPES)

# A Model Provider Service target that declares its APIs is usable only if one is a chat API.
_CHAT_API_TYPES = frozenset(route for routes in _WIRE_ROUTES.values() for route in routes)

# The gateway answers Chat Completions for these provider types' targets by translating to the API
# they declare, so Copilot uses Chat Completions for the targets that declare it.
_CHAT_TRANSLATED_API_TYPES = {
    GEMINI_ENTERPRISE_PROVIDER_TYPE: frozenset({API_GEMINI_GENERATE_CONTENT}),
}


def copilot_exclusion_reason(model: str, api_types: Iterable[str] = ()) -> str | None:
    """Why ``model`` can't be offered in Copilot, or None when it can."""
    return classify_model(model, api_types)[1]


def classify_copilot_model(model: str, api_types: Iterable[str] = ()) -> str | None:
    """The wire API (``anthropic``, ``responses`` or ``completions``) Copilot uses for ``model``."""
    return classify_model(model, api_types)[0]


def classify_model(
    model: str,
    api_types: Iterable[str] = (),
    *,
    provider_type: str | None = None,
    listed: bool = False,
    anthropic_route: bool = False,
) -> tuple[str | None, str | None]:
    """The wire API Copilot uses for ``model``, or why it can't use it.

    Names decide the wire, so ``api_types`` only excludes: the gateway serves some models on APIs
    they don't declare. Without ``provider_type``, ``model`` is a Databricks model service and
    ``api_types`` its advertised routes. With it, ``model`` is a Model Provider Service target and
    ``api_types`` its declared APIs: the Anthropic provider type serves only Claude, and other types
    put every model that isn't GPT 5+ or o-series on Chat Completions, except Foundry's and
    Bedrock's Claude models, which use Anthropic. A Gemini Enterprise target uses Chat Completions,
    which the gateway translates to the Gemini API the target declares. ``listed`` is whether a
    listing shows Copilot can use ``model`` on Chat Completions; it decides only for a model whose
    name doesn't. ``anthropic_route`` is whether a listing shows the gateway serves ``model`` on the
    Anthropic route, the only one on which Copilot can use a Databricks model service's Gemini
    models."""
    declared = tuple(api_types)
    tail = bare_model_name(model)
    if provider_type is None:
        if model.lower().startswith(_GATEWAY_ALIAS_PREFIX):
            return None, "it is a gateway alias, not a model"
        if tail in _UNSUPPORTED_MODELS:
            return None, _UNSUPPORTED_MODELS[tail]
    elif (translated := _CHAT_TRANSLATED_API_TYPES.get(provider_type or "")) is not None:
        if declared and translated.isdisjoint(declared):
            return None, f"Copilot can't use it on this service (it serves {', '.join(declared)})"
        # A listing declares no APIs, so only the name rules out image and embedding models.
        if not is_agent_model(model):
            return None, "it isn't a chat model"
        return WIRE_COMPLETIONS, None
    elif declared and _CHAT_API_TYPES.isdisjoint(declared):
        return None, f"it isn't a chat model (it serves {', '.join(declared)})"
    wire = _wire_from_name(tail)
    if provider_type == ANTHROPIC_PROVIDER_TYPE:
        if wire != WIRE_ANTHROPIC:
            return None, "only the Claude models of this service can be used"
        return wire, None
    if provider_type is not None:
        # Foundry and Bedrock serve their Claude targets on the Anthropic route but not on Chat
        # Completions, whatever the targets declare.
        if wire == WIRE_ANTHROPIC and provider_type in _CLAUDE_ON_ANTHROPIC_PROVIDER_TYPES:
            return wire, None
        return (WIRE_RESPONSES if wire == WIRE_RESPONSES else WIRE_COMPLETIONS), None
    if wire is None:
        if "gemini-" in tail:
            if not (anthropic_route or set(declared) & set(_WIRE_ROUTES[WIRE_ANTHROPIC])):
                return None, (
                    "Copilot can use Gemini models only on the gateway's Anthropic route, "
                    "and the gateway doesn't list this one there"
                )
            return WIRE_ANTHROPIC, None
        if tail in _FAILING_MODELS:
            return None, _FAILING_MODELS[tail]
        if not (listed or _OPEN_MODEL_PATTERN.match(tail)):
            return None, (
                "ug copilot supports Claude, GPT, GLM, Kimi and DeepSeek models, and others listed "
                "with Chat Completions and tool calling"
            )
        wire = WIRE_COMPLETIONS
    if declared and not set(declared) & set(_WIRE_ROUTES[wire]):
        return None, f"it isn't served on {_WIRE_ROUTES[wire][0]}"
    return wire, None


def _wire_from_name(name: str) -> str | None:
    if name.startswith("claude-"):
        return WIRE_ANTHROPIC
    gpt = _GPT_MODEL_MAJOR_PATTERN.match(name)
    # Copilot sends `temperature: 0` on Chat Completions, which GPT 5+ and o-series models reject.
    if (gpt and int(gpt.group(1)) >= 5) or _O_SERIES_PATTERN.match(name):
        return WIRE_RESPONSES
    return WIRE_COMPLETIONS if gpt else None


def _tool_calling_chat_models(entries: Iterable[ModelServiceEntry | str]) -> set[str]:
    """The ids whose listing shows Chat Completions and tool calling, which Copilot needs."""
    return {
        entry.id
        for entry in entries
        if not isinstance(entry, str)
        and entry.tool_calling
        and set(entry.api_types) & set(_WIRE_ROUTES[WIRE_COMPLETIONS])
    }


def is_open_model(model: str) -> bool:
    """Whether ``model`` is named like a GLM, Kimi or DeepSeek model."""
    return bool(_OPEN_MODEL_PATTERN.match(bare_model_name(model)))


def is_gemini_model(model: str) -> bool:
    return "gemini-" in bare_model_name(model)


def uses_responses_api(model: str) -> bool:
    """Whether Copilot calls ``model`` through the Responses API: GPT 5+ and o-series models."""
    return _wire_from_name(bare_model_name(model)) == WIRE_RESPONSES


def claude_model_name(model: str) -> str:
    """A Claude model's own name, without its catalog/schema and release suffix:
    ``us.anthropic.claude-sonnet-4-5-20250929-v1:0`` -> ``claude-sonnet-4-5``.

    Other models keep their bare name."""
    name = bare_model_name(model)
    if not name.startswith("claude-"):
        return name
    return _CLAUDE_RELEASE_SUFFIX_PATTERN.sub("", name, count=1)


def _versioned_claude_name(entity: str) -> str | None:
    """The versioned Claude catalog id ``entity`` names, or None when it doesn't name one."""
    name = claude_model_name(entity)
    return name if _CLAUDE_VERSIONED_NAME_PATTERN.fullmatch(name) else None


def system_ai_claude_model(model_id: str) -> str | None:
    """The Claude model ID behind a Databricks-hosted ``system.ai`` discovery ID, or None.

    Claude Desktop resolves effort levels from its own catalog keyed by Anthropic model IDs, and
    it does not recognize routing IDs such as ``system.ai.claude-opus-5-5``. Discovery also lists
    custom model services, which stay without a ``behavesAs`` — anything not hosted under
    ``system.ai`` returns None, as does a ``system.ai`` Claude name that isn't a versioned model
    ID.
    """
    entity = unwrap_anthropic_gateway_model(model_id).lower()
    if not entity.startswith(f"{SYSTEM_AI_PREFIX}claude-"):
        return None
    return _versioned_claude_name(entity)


def external_claude_model(target: str) -> str | None:
    """The Claude catalog ID an External Models target names, or None.

    An External Models (model-provider-service) target names the model it serves, so the target
    ID itself is the evidence: Anthropic, Bedrock and Vertex spell a Claude target as a Claude
    ID with region, date and version decorations, which ``claude_model_name`` strips. A target
    that doesn't name one — a Foundry deployment name, a GPT id — returns None; its backing model
    isn't known without another lookup.
    """
    return _versioned_claude_name(unwrap_anthropic_gateway_model(target))


def copilot_catalog_model_id(model: str) -> str | None:
    """Copilot's catalog id for a Claude model, e.g. ``system.ai.claude-sonnet-5-5`` -> ``claude-sonnet-5.5``.

    Copilot applies Claude request settings to any ``claude-*`` id, so ids missing from its catalog still work.
    Returns None for anything other than Claude.
    """
    tail = claude_model_name(model)
    if not tail.startswith("claude-"):
        return None
    catalog_id = _CLAUDE_DASHED_VERSION_PATTERN.sub(r"-\1.\2", tail)
    # Copilot sends budget thinking for any Haiku it doesn't know, which Haiku 5+ rejects; Sonnet
    # ids get the adaptive thinking those models require.
    haiku = _CLAUDE_HAIKU_MAJOR_PATTERN.match(catalog_id)
    if haiku and int(haiku.group(1)) >= 5:
        catalog_id = catalog_id.replace("claude-haiku-", "claude-sonnet-", 1)
    return catalog_id


def claude_token_limits(model: str) -> tuple[int, int] | None:
    """``(max_input_tokens, max_tokens)`` of a Claude model by its name, or None for other models."""
    catalog_id = copilot_catalog_model_id(model)
    if catalog_id is None:
        return None
    version = _CLAUDE_CATALOG_VERSION_PATTERN.match(catalog_id)
    if version is None:
        return _CLAUDE_200K_TOKENS
    family, major, minor = version.group(1), int(version.group(2)), int(version.group(3) or 0)
    if major >= 5 or (family in ("opus", "sonnet") and (major, minor) >= (4, 6)):
        return _CLAUDE_1M_TOKENS
    return _CLAUDE_200K_TOKENS


REASONING_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_CLAUDE_VERSION_PATTERN = re.compile(r"^claude-[a-z]+-(\d+)(?:-(\d{1,2}))?(?!\d)")
_GPT_VERSION_PATTERN = re.compile(r"^gpt-(\d+)(?:[.-](\d{1,2}))?(?![\d.])")


def _effort_ladder(top: str, bottom: str = "low") -> tuple[str, ...]:
    order = REASONING_EFFORT_ORDER
    return order[order.index(bottom) : order.index(top) + 1]


def reasoning_efforts(model: CopilotModel) -> tuple[str, ...] | None:
    """The reasoning efforts ``model``'s backend accepts, lowest first, or None when ug doesn't
    know them or keeps Copilot from sending one (Chat Completions)."""
    name = bare_model_name(model.catalog_name).lower()
    if model.wire == WIRE_ANTHROPIC:
        version = _CLAUDE_VERSION_PATTERN.match(
            _DOTTED_VERSION_PATTERN.sub("-", claude_model_name(name))
        )
        if version is None:
            return None
        release = (int(version.group(1)), int(version.group(2) or 0))
        # Older Claude models reject adaptive thinking, which carries the effort.
        if release < (4, 6):
            return None
        return ("low", "medium", "high", "max") if release == (4, 6) else _effort_ladder("max")
    if model.wire != WIRE_RESPONSES:
        return None
    if _O_SERIES_PATTERN.match(name):
        return _effort_ladder("high")
    version = _GPT_VERSION_PATTERN.match(name)
    if version is None or "codex" in name or "-chat" in name:
        return None
    release = (int(version.group(1)), int(version.group(2) or 0))
    if release < (5, 0):
        return None
    if name.endswith("-pro") or "-pro-" in name:
        return ("high",) if release == (5, 0) else _effort_ladder("xhigh", "medium")
    if release == (5, 0):
        return _effort_ladder("high", "minimal")
    if release == (5, 1):
        return ("none", *_effort_ladder("high"))
    # Whether 5.6+ accepts `none` depends on the variant.
    return ("none", *_effort_ladder("xhigh")) if release <= (5, 5) else _effort_ladder("max")


def reasoning_effort_supports(efforts: tuple[str, ...]) -> dict[str, Any]:
    """A provider model's ``capabilities.supports`` that offers ``efforts`` in Copilot's picker."""
    # The typed BYOK schema has only the boolean; the runtime reads the levels from the
    # `reasoning_effort` list Copilot's own catalog uses, and offers none without it.
    return {"reasoningEffort": True, "reasoning_effort": list(efforts)}


def clamp_reasoning_effort(effort: str, efforts: tuple[str, ...]) -> str:
    """The highest of ``efforts`` that isn't above ``effort``, else the lowest."""
    order = REASONING_EFFORT_ORDER
    if effort in efforts or effort not in order:
        return effort
    # `none` turns reasoning off, so a level never moves down to it.
    levels = [level for level in efforts if level != "none"] or list(efforts)
    below = [level for level in levels if order.index(level) < order.index(effort)]
    return below[-1] if below else levels[0]


def reasoning_effort_clamper(catalog: Iterable[CopilotModel]) -> Callable[[str, bytes], bytes]:
    """A proxy body rewriter that moves a reasoning effort the request's model doesn't accept to
    one it does: ``--reasoning-effort`` and Copilot's settings aren't checked against a model's
    levels, and the gateway passes the effort through to a backend that rejects it."""
    efforts = {model.id: levels for model in catalog if (levels := reasoning_efforts(model))}

    def clamp(_path: str, body: bytes) -> bytes:
        if b'"effort"' not in body:
            return body
        try:
            payload = json.loads(body)
        except ValueError:
            return body
        levels = efforts.get(payload.get("model")) if isinstance(payload, dict) else None
        if levels is None:
            return body
        changed = False
        for key in ("reasoning", "output_config"):
            setting = payload.get(key)
            if isinstance(setting, dict) and isinstance(setting.get("effort"), str):
                clamped = clamp_reasoning_effort(setting["effort"], levels)
                changed = changed or clamped != setting["effort"]
                setting["effort"] = clamped
        return json.dumps(payload).encode() if changed else body

    return clamp


def catalog_model_limits(model: CopilotModel) -> tuple[int, int] | None:
    """Copilot's ``(maxPromptTokens, maxOutputTokens)`` for ``model``, or None to keep its defaults.

    The limits are the ones the gateway listed for the model, else Claude's or an open model's by
    name; the prompt leaves room for the output."""
    open_limits = _OPEN_MODEL_TOKENS if is_open_model(model.id) else None
    limits = model.listed_limits or claude_token_limits(model.catalog_name) or open_limits
    if limits is None or limits[0] <= limits[1]:
        return None
    return limits[0] - limits[1], limits[1]


@dataclass(frozen=True)
class CopilotModel:
    """A Databricks model in Copilot's registry and the wire API it is served on."""

    id: str
    wire: str
    # (max_input_tokens, max_tokens) the gateway listed for the model.
    listed_limits: tuple[int, int] | None = field(default=None, compare=False)
    # Set when dropping `system.ai.` would collide with another model in the same catalog.
    full_registry_id: bool = field(default=False, compare=False)
    # The foundation model behind a service whose own name doesn't say which model it is.
    served_model: str | None = field(default=None, compare=False)
    # Offered because of its listing, not its name. Never a session's default over another model.
    from_listing: bool = field(default=False, compare=False)
    # The listing says the model takes images. Copilot drops images, tool results' too, otherwise.
    image_input: bool = field(default=False, compare=False)

    @property
    def catalog_name(self) -> str:
        """The name Copilot's request settings and token limits follow."""
        return self.served_model or self.id

    @property
    def provider(self) -> str:
        return PROVIDER_NAMES[self.wire]

    @property
    def registry_id(self) -> str:
        """The model's id in Copilot's registry, which Copilot prints when the model changes."""
        return self.id if self.full_registry_id else self.id.removeprefix(SYSTEM_AI_PREFIX)

    @property
    def ref(self) -> str:
        """Copilot's selection id; a bare model id isn't matched against the registry."""
        return f"{self.provider}/{self.registry_id}"


def _catalog_sort_key(model: CopilotModel) -> tuple:
    family = next(
        (
            i
            for i, f in enumerate(ANTHROPIC_FAMILIES)
            if bare_model_name(model.id).startswith(f"claude-{f}-")
        ),
        len(ANTHROPIC_FAMILIES),
    )
    sort_name = _O_SERIES_PATTERN.sub("o-", _DOTTED_VERSION_PATTERN.sub("-", model.id))
    version_key = model_version_sort_key(sort_name)
    # Gemini models use the Anthropic route, but come after Claude, GPT and open models.
    return (
        is_gemini_model(model.id),
        tuple(PROVIDER_NAMES).index(model.wire),
        model.from_listing,
        is_open_model(model.id),
        family,
        version_key,
    )


def build_catalog(
    models: Iterable[tuple[str, Iterable[str]]],
    *,
    provider_type: str | None = None,
    provider_types: Mapping[str, str] | None = None,
    fallback_wire: str | None = None,
    listed: Collection[str] = (),
    anthropic_route: Collection[str] = (),
) -> tuple[list[CopilotModel], list[tuple[str, str]]]:
    """The ``(model, api_types)`` pairs Copilot can use, sorted Claude first (by family, newest
    first), then GPT, then open models, then the rest, and the skipped models with the reason (see
    :func:`classify_model`). ``listed`` has the ids a listing shows Copilot can use on Chat
    Completions, for models whose names don't say, and ``anthropic_route`` those it shows on the
    Anthropic route.

    ``provider_types`` maps a Model Provider Service to its type, for qualified targets
    ``<service>.<target>`` of services other than ``provider_type``'s.

    With ``fallback_wire``, a model whose name doesn't decide the wire uses it instead of being
    skipped; unsupported models are still skipped."""
    usable: dict[str, CopilotModel] = {}
    skipped: dict[str, str] = {}
    for model, api_types in models:
        wire, reason = classify_model(
            model,
            api_types,
            provider_type=provider_type or target_provider_type(model, provider_types),
            anthropic_route=model in anthropic_route,
        )
        if wire is None and fallback_wire and bare_model_name(model) not in _UNSUPPORTED_MODELS:
            wire = fallback_wire
        from_listing = wire is None and model in listed
        if from_listing:
            wire, reason = classify_model(model, api_types, listed=True)
        if wire is not None:
            usable.setdefault(model, CopilotModel(model, wire, from_listing=from_listing))
        elif reason is not None:
            skipped.setdefault(model, reason)
    for model, entry in usable.items():
        short = model.removeprefix(SYSTEM_AI_PREFIX)
        if short != model and short in usable:
            usable[model] = replace(entry, full_registry_id=True)
    return sorted(usable.values(), key=_catalog_sort_key), list(skipped.items())


def build_copilot_catalog(
    entries: Iterable[ModelServiceEntry | str],
    *,
    listed: Collection[str] = (),
    anthropic_route: Collection[str] = (),
    provider_types: Mapping[str, str] | None = None,
) -> list[CopilotModel]:
    """The Databricks models Copilot can use (see :func:`build_catalog`)."""
    entries = list(entries)
    pairs = ((e, ()) if isinstance(e, str) else (e.id, e.api_types) for e in entries)
    listed = {*listed, *_tool_calling_chat_models(entries)}
    catalog = build_catalog(
        pairs, listed=listed, anthropic_route=anthropic_route, provider_types=provider_types
    )[0]
    return with_image_input(catalog, _image_input_models(entries))


def _image_input_models(entries: Iterable[ModelServiceEntry | str]) -> set[str]:
    """The ids whose listing says the model takes images."""
    return {entry.id for entry in entries if not isinstance(entry, str) and entry.image_input}


def with_image_input(catalog: list[CopilotModel], models: Collection[str]) -> list[CopilotModel]:
    """``catalog`` with the models in ``models`` marked as taking images."""
    return [replace(model, image_input=True) if model.id in models else model for model in catalog]


def _without_registry_prefix(model: str) -> str:
    """``model`` without a Copilot registry provider prefix, current or legacy:
    ``databricks-responses/gpt-5.5`` -> ``gpt-5.5``."""
    name, separator, rest = model.partition("/")
    providers = (*PROVIDER_NAMES.values(), *LEGACY_PROVIDER_NAMES)
    return rest if separator and name in providers else model


def model_labels(
    catalog: list[CopilotModel], *, provider_service: str | None = None
) -> dict[CopilotModel, str]:
    """The name each model shows in a model picker: ``system.ai.claude-haiku-4-5`` ->
    ``Claude Haiku 4.5``, as in Codex and Claude Code.

    A Model Provider Service's models keep their ids, which is what its users know them by, and
    several of them differ only by a region the label would drop. Two models with the same label
    show their full ids instead."""
    if provider_service:
        return {model: model.id for model in catalog}
    labels = {model: model_picker_label(claude_model_name(model.id)) for model in catalog}
    counts = Counter(labels.values())
    return {model: model.id if counts[label] > 1 else label for model, label in labels.items()}


def provider_service_catalog(
    state: dict,
    service_name: str,
    requested: str | None,
    *,
    tool: str = "copilot",
    agent: str | None = None,
) -> list[CopilotModel]:
    """The models of Model Provider Service ``service_name`` that this launch registers.

    A service that allows every model registers what the gateway lists for it, plus ``requested``
    (the launch's ``--model``) or the managed default, so a model the listing omits can be named.
    ``tool`` is ``vscode`` for Copilot Chat in VS Code, which has no ``--model``."""
    workspace = state["workspace"]
    token = launch_token(state, workspace)
    service, error = resolve_provider_service(tool, service_name, workspace, token)
    if error or service is None:
        raise RuntimeError(error or f"Model provider service '{service_name}' was not found.")
    agent = agent or ("Copilot" if tool == "copilot" else "VS Code")
    provider_type = service["provider_type"]
    named = list(service.get("targets") or [])
    listed: list[str] = []
    allow_all = bool(service.get("allow_all_targets"))
    if allow_all:
        start = _without_registry_prefix(requested) if requested else None
        managed_default = state.get("copilot_default_model")
        start = start or (managed_default if isinstance(managed_default, str) else None)
        listed, reason = list_provider_service_models(
            workspace,
            token,
            service_name,
            provider_type,
            every_api=tool in EVERY_API_PROVIDER_LISTING_TOOLS,
        )
        if reason and not start and not listed:
            raise RuntimeError(
                f"Could not list the models of '{service_name}': {reason}."
                + (
                    " Name the one to start on with `ug copilot --model <id>`."
                    if tool == "copilot"
                    else ""
                )
            )
        if reason:
            print_warning(
                f"Some models of {service_name} may be missing: {reason}."
                if listed
                else f"Could not list the models of {service_name}: {reason}."
            )
        if start:
            named.append(start)
    api_types = service.get("target_api_types") or {}
    catalog, skipped = build_catalog(
        ((model, api_types.get(model, ())) for model in [*named, *listed]),
        provider_type=provider_type,
    )
    # An allow-all listing includes models Copilot can't use; report only declared or named ones.
    skipped = [(model, reason) for model, reason in skipped if model in named]
    # Say why here: past this point, a missing model is explained by the Databricks model rules.
    wanted = _without_registry_prefix(requested) if requested else None
    for model, reason in skipped:
        if model == wanted:
            raise RuntimeError(
                f"Model '{model}' of {service_name} can't be used in {agent}: {reason}."
            )
    if not catalog:
        detail = "".join(f" {model} ({reason})." for model, reason in skipped)
        raise RuntimeError(
            f"Model provider service '{service_name}' has no models {agent} can use.{detail}"
            + (
                " Name one it serves with `ug copilot --model <id>`."
                if allow_all and tool == "copilot"
                else ""
            )
        )
    if skipped:
        print_warning(
            f"Skipping models of {service_name} that {agent} can't use: "
            + "; ".join(f"{model} ({reason})" for model, reason in skipped)
            + "."
        )
    return catalog


def gateway_catalog(
    listing: AnthropicModelCatalog, *, fallback_wire: str | None = None
) -> list[CopilotModel]:
    """The models of a Unity Gateway Anthropic-route listing Copilot can use, with their limits.

    The listing names some services by gateway alias (``anthropic-aigw-<hash>-<name>``); Copilot
    sends the full name, which the gateway routes directly."""
    limits = {
        unwrap_anthropic_gateway_model(model): limit
        for model, limit in listing.model_id_to_limits.items()
    }
    models = [unwrap_anthropic_gateway_model(model) for model in listing.model_ids]
    catalog, _ = build_catalog(
        ((model, ()) for model in models), fallback_wire=fallback_wire, anthropic_route=models
    )
    return [replace(model, listed_limits=limits.get(model.id)) for model in catalog]


# How long a launch waits for the UC listing after the gateway's own listing is back.
LOCATION_LISTING_SECONDS = 20


def location_catalog(state: dict, schema: str, *, with_images: bool = False) -> list[CopilotModel]:
    """The model services of Unity Catalog schema ``schema`` that this launch registers; with
    ``with_images``, marked as taking images where the schema's UC listing says so.

    Only a Copilot launch reads the marks, so other callers don't pay for the listing."""
    workspace = state["workspace"]
    token = launch_token(state, workspace)
    cached = (
        cached_model_service_entries(workspace, token)
        if with_images and schema == "system.ai"
        else None
    )
    marks = (
        _start_image_listing(workspace, token, schema) if with_images and cached is None else None
    )
    listing = list_anthropic_model_catalog(workspace, token, parent_schema=schema)
    catalog = gateway_catalog(listing, fallback_wire=WIRE_ANTHROPIC)
    if not catalog:
        reason = f": {listing.error_msg}" if listing.error_msg else ""
        raise RuntimeError(f"Found no model services to use in {schema}{reason}.")
    served = with_served_models(catalog, workspace, token)
    if marks is not None:
        return with_image_input(served, _awaited_image_input_models(marks))
    return with_image_input(served, _image_input_models(cached or []))


@dataclass
class _ImageListing:
    done: threading.Event = field(default_factory=threading.Event)
    entries: list[ModelServiceEntry] = field(default_factory=list)
    failure: BaseException | str | None = None


def _start_image_listing(workspace: str, token: str, schema: str) -> _ImageListing:
    """Start listing ``schema``'s UC model services beside the gateway's listing, which it would
    otherwise double, since the UC listing fans out per row on the server.

    A daemon thread, because a pool's worker would hold the process open until a slow one ends.
    It only records the outcome: the waiter reports it, so a listing that ends after the waiter
    gave up isn't reported a second time."""
    listing = _ImageListing()
    # system.ai's default view carries the marks and fills discovery's cache; elsewhere only the
    # FULL view reports a custom service's capabilities.
    view = None if schema == "system.ai" else "FULL"

    def run() -> None:
        try:
            # Detached too, so the listing's statuses don't relabel the launch's measurement.
            with metrics.without_measurement(), metrics.http_failure_reported_by_caller():
                listing.entries, listing.failure = list_model_service_entries(
                    workspace, token, parent_schema=schema, view=view, gateway_fallback=False
                )
        except Exception as exc:  # noqa: BLE001 - any failure here only loses the image marks.
            listing.failure = exc
        listing.done.set()

    threading.Thread(
        target=contextvars.copy_context().run, args=(run,), name="uc-image-listing", daemon=True
    ).start()
    return listing


def _awaited_image_input_models(listing: _ImageListing) -> set[str]:
    """The image marks ``listing`` found within ``LOCATION_LISTING_SECONDS``.

    A failed or slow listing costs only the marks, so Copilot keeps its text-only default
    rather than the launch failing."""
    if listing.done.wait(LOCATION_LISTING_SECONDS):
        failure = listing.failure
    else:
        failure = "location_image_listing_timeout"
    if failure is not None:
        metrics.failure(
            metrics.MODEL_SERVICE_DISCOVERY_OPERATION, failure, continued_with_fallback=True
        )
        print_warning(
            "Couldn't read which model services take images, so Copilot gets them as text-only."
        )
        return set()
    return _image_input_models(listing.entries)


def with_served_models(
    catalog: list[CopilotModel], workspace: str, token: str
) -> list[CopilotModel]:
    """``catalog`` with the foundation model behind each Anthropic-route service whose name isn't
    a Claude model's.

    Copilot applies Claude request settings only to an id it recognizes as Claude, and sends
    `temperature` to any other model, which newer Claude models reject."""
    unnamed = [
        model
        for model in catalog
        if model.wire == WIRE_ANTHROPIC and copilot_catalog_model_id(model.id) is None
    ]
    if not unnamed:
        return catalog

    def served(model: CopilotModel) -> str | None:
        service, _ = get_model_service(model.id, workspace, token, timeout=10)
        return model_service_backing_model(service) if service else None

    with ThreadPoolExecutor(max_workers=min(8, len(unnamed))) as pool:
        claude = {
            model: served_model
            for model, served_model in zip(unnamed, pool.map(served, unnamed), strict=True)
            if served_model and copilot_catalog_model_id(served_model)
        }
    return [
        replace(model, served_model=claude[model]) if model in claude else model
        for model in catalog
    ]


def catalog_from_listings(
    entries: Iterable[ModelServiceEntry] | None,
    fallback: Iterable[str],
    gateway: AnthropicModelCatalog | None = None,
) -> list[CopilotModel] | None:
    """The Copilot catalog from this run's model listings.

    ``gateway`` is Unity Gateway's Anthropic-route listing, which also reports the models' limits; it
    wins whenever it lists a Claude or GPT model Copilot can use, and adds its Gemini models to those
    the UC listing puts on the Anthropic route.
    It leaves out GPT models that don't serve the Anthropic API (before 5.6), so those come from
    ``entries`` without limits and keep Copilot's default budget. ``entries`` is the UC
    model-services listing, or the caller's gateway model listing if UC refused it; ``fallback``
    holds ids found by the per-family listings. Open models, and those offered because of their
    listing, come only from ``entries`` because the Anthropic route doesn't list them all.
    None when none answered, so the caller keeps the saved catalog; an empty catalog when they
    answered with nothing Copilot can use."""
    listed = list(entries or ())
    # The Anthropic-route listing doesn't say which models take images; the UC listing does.
    gateway_models = with_image_input(
        [m for m in (gateway_catalog(gateway) if gateway else []) if not is_open_model(m.id)],
        _image_input_models(listed),
    )
    # A Gemini model the gateway lists on the Anthropic route is servable there, whatever its UC
    # entry declares.
    catalog = build_copilot_catalog(listed, anthropic_route={m.id for m in gateway_models})
    open_models = [model for model in catalog if is_open_model(model.id) or model.from_listing]
    if any(not is_gemini_model(model.id) for model in gateway_models):
        known = {model.id for model in gateway_models}
        other_gpt = [m for m in catalog if m.wire == WIRE_RESPONSES and m.id not in known]
        # A Gemini model the UC listing puts on the Anthropic route is servable even if the
        # gateway's listing lacks it.
        uc_gemini = [
            m
            for m in catalog
            if is_gemini_model(m.id) and m.id not in known and m not in open_models
        ]
        return sorted(
            [*gateway_models, *other_gpt, *uc_gemini, *open_models], key=_catalog_sort_key
        )
    # Here the gateway lists only Gemini models. They are servable on the Anthropic route, with its
    # limits, even where the UC listing lacks them.
    gateway_gemini = {model.id: model for model in gateway_models}
    catalog = [model for model in catalog if model.id not in gateway_gemini]
    catalog.extend(gateway_gemini.values())
    fallback_catalog = [
        model for model in build_copilot_catalog(list(fallback)) if not is_open_model(model.id)
    ]
    if not listed:
        return sorted([*fallback_catalog, *gateway_gemini.values()], key=_catalog_sort_key) or None
    # A family the UC listing lacks keeps the models its gateway listing found.
    families = {
        model.wire == WIRE_ANTHROPIC
        for model in catalog
        if model not in open_models and not is_gemini_model(model.id)
    }
    missing = [
        model for model in fallback_catalog if (model.wire == WIRE_ANTHROPIC) not in families
    ]
    return sorted([*catalog, *missing], key=_catalog_sort_key)


def catalog_state(models: list[CopilotModel]) -> dict:
    return {
        "models": [model.id for model in models],
        "limits": {model.id: list(model.listed_limits) for model in models if model.listed_limits},
        "image_input": [model.id for model in models if model.image_input],
        "discovered_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }


def _saved_limits(value: object) -> dict[str, tuple[int, int]]:
    if not isinstance(value, dict):
        return {}
    return {
        model: (limit[0], limit[1])
        for model, limit in value.items()
        if isinstance(limit, list) and len(limit) == 2 and all(isinstance(n, int) for n in limit)
    }


def _string_list(value: object) -> list[str]:
    return (
        [item for item in value if isinstance(item, str) and item]
        if isinstance(value, list)
        else []
    )


def _qualified_target_service(model: str) -> str | None:
    """The Model Provider Service ``<catalog>.<schema>.<service>`` whose target ``model`` names,
    lowercased, when ``model`` is written ``<service>.<target>``."""
    if model.lower().startswith(SYSTEM_AI_PREFIX):
        return None
    parts = model.split(".", 3)
    return ".".join(parts[:3]).lower() if len(parts) == 4 and all(parts) else None


def target_provider_type(model: str, provider_types: Mapping[str, str] | None) -> str | None:
    """The type of the Model Provider Service whose qualified target ``model`` is, from
    ``provider_types`` (see :func:`saved_provider_types`)."""
    service = _qualified_target_service(model)
    return (provider_types or {}).get(service) if service else None


def saved_provider_types(state: dict) -> dict[str, str]:
    """The type of each Model Provider Service the managed list names targets of, as configure
    last fetched it, so every reader of the list classifies them as ``--provider`` does.

    Types saved for another workspace, or another workspace on the same host, are ignored: a
    switch keeps this state, and a same-named service there can be of another type."""
    saved = state.get(PROVIDER_TYPES_STATE_KEY)
    key = state_workspace_key(state)
    if not isinstance(saved, dict) or key is None or saved.get("workspace") != key:
        return {}
    types = saved.get("types")
    if not isinstance(types, dict):
        return {}
    return {k: v for k, v in types.items() if isinstance(k, str) and isinstance(v, str) and v}


def _fetch_provider_types(state: dict, services: list[str]) -> dict[str, str]:
    """The provider type of each of ``services`` that can be fetched now. The fetches run
    together, so an unreachable workspace costs one timeout rather than one per service."""
    workspace = state.get("workspace")
    if not services or not isinstance(workspace, str) or not workspace:
        return {}
    try:
        token = launch_token(state, workspace)
    except (RuntimeError, OSError):
        return {}

    def fetch(service: str) -> str | None:
        try:
            entry, _ = get_model_provider_service(service, workspace, token, timeout=10)
        except (RuntimeError, OSError):
            return None
        provider_type = (entry or {}).get("provider_type")
        return provider_type if isinstance(provider_type, str) and provider_type else None

    with ThreadPoolExecutor(max_workers=min(len(services), 8)) as pool:
        fetched = dict(zip(services, pool.map(fetch, services), strict=True))
    return {service: kind for service, kind in fetched.items() if kind}


def remember_provider_types(state: dict) -> dict:
    """``state`` with :func:`saved_provider_types` set for the services the managed list names
    targets of, such as the ids a ``<service>.*`` source expands to. Every launch writes the
    config, so only services without a saved type are fetched; services the list no longer names
    are dropped."""
    services = list(
        dict.fromkeys(
            service
            for model in _string_list(state.get("copilot_static_models"))
            if (service := _qualified_target_service(model))
        )
    )
    saved = saved_provider_types(state)
    types = {service: saved[service] for service in services if service in saved}
    types |= _fetch_provider_types(state, [s for s in services if s not in saved])
    state = dict(state)
    if types:
        state[PROVIDER_TYPES_STATE_KEY] = {"workspace": state_workspace_key(state), "types": types}
    else:
        state.pop(PROVIDER_TYPES_STATE_KEY, None)
    return state


def discovered_models(state: dict) -> list[str]:
    """The ids discovery saved. Each was usable in its listing, so a list that only names models,
    such as a managed one, can rely on it."""
    saved = state.get(CATALOG_STATE_KEY)
    return _string_list(saved.get("models")) if isinstance(saved, dict) else []


def catalog_from_discovery(
    models: Iterable[ModelServiceEntry | str], state: dict
) -> list[CopilotModel]:
    """``models`` as Copilot can use them, given what discovery saved in ``state``.

    Discovery saved only models it found usable, so its Gemini models were on the Anthropic
    route."""
    discovered = discovered_models(state)
    return build_copilot_catalog(
        models,
        listed=discovered,
        anthropic_route=discovered,
        provider_types=saved_provider_types(state),
    )


def copilot_catalog(state: dict) -> list[CopilotModel]:
    """The models this launch registers: the managed list, else the discovered catalog.

    The managed list takes the limits discovery saved for the same models, since nothing else
    gives GPT models a limit. State saved before the catalog existed falls back to the Claude and
    GPT discovery lists."""
    saved = state.get(CATALOG_STATE_KEY)
    limits = _saved_limits(saved.get("limits")) if isinstance(saved, dict) else {}
    images = set(_string_list(saved.get("image_input"))) if isinstance(saved, dict) else set()
    static = catalog_from_discovery(_string_list(state.get("copilot_static_models")), state)
    if static:
        return with_image_input(
            [replace(model, listed_limits=limits.get(model.id)) for model in static], images
        )
    if isinstance(saved, dict):
        return with_image_input(
            [
                replace(model, listed_limits=limits.get(model.id))
                for model in catalog_from_discovery(discovered_models(state), state)
            ],
            images,
        )
    claude_models = state.get("claude_models")
    legacy = list(claude_models.values()) if isinstance(claude_models, dict) else []
    return build_copilot_catalog([*_string_list(legacy), *_string_list(state.get("codex_models"))])


def unservable_static_models(state: dict) -> list[tuple[str, str]]:
    """Managed models Copilot can't use, with the reason, so the launch can say why they're missing.

    Empty when none of the list is usable: the launch then reports that the whole list was
    ignored instead."""
    static = _string_list(state.get("copilot_static_models"))
    discovered = discovered_models(state)
    usable, skipped = build_catalog(
        ((model, ()) for model in static),
        listed=discovered,
        anthropic_route=discovered,
        provider_types=saved_provider_types(state),
    )
    return skipped if usable else []


def _normalized(model: str) -> str:
    return model.split("[", 1)[0].lower()


def resolve_copilot_model(requested: str, catalog: list[CopilotModel]) -> CopilotModel:
    """Match ``requested`` (an id, a short name or ``provider/id``) to a catalog model.

    Raises RuntimeError listing the available models when nothing matches."""
    bare = _without_registry_prefix(requested)
    for matches in (
        lambda m: m.ref == requested,
        lambda m: m.id == bare,
        lambda m: _normalized(m.id) == _normalized(bare),
        lambda m: _normalized(m.id) == f"{SYSTEM_AI_PREFIX}{_normalized(bare)}",
        lambda m: _normalized(m.id) == f"databricks-{_normalized(bare)}",
    ):
        found = [model for model in catalog if matches(model)]
        if found:
            return next((m for m in found if m.id.startswith(SYSTEM_AI_PREFIX)), found[0])
    reason = copilot_exclusion_reason(bare)
    detail = f" ({reason})" if reason else ""
    available = "\n".join(
        f"  {provider}: {', '.join(m.id for m in catalog if m.provider == provider)}"
        for provider in PROVIDER_NAMES.values()
        if any(m.provider == provider for m in catalog)
    )
    raise RuntimeError(
        f"Model '{requested}' isn't available in ug copilot{detail}. Available models:\n{available}"
    )


def _first_available(
    candidates: Iterable[str | None], catalog: list[CopilotModel], *, warn: bool
) -> CopilotModel | None:
    for candidate in candidates:
        if not candidate:
            continue
        try:
            return resolve_copilot_model(candidate, catalog)
        except RuntimeError:
            if warn:
                print_warning(
                    f"{candidate} isn't available in ug copilot; starting on another model."
                )
    return None


def launch_model(
    state: dict,
    catalog: list[CopilotModel],
    *,
    requested: str | None = None,
    warn: bool = True,
    managed_list: bool = True,
) -> CopilotModel:
    """The model a session starts on: ``requested`` (budget recommendation or managed default),
    then the managed default and list, then the newest Sonnet, Opus or Haiku, then GPT, then any
    other Claude model before an open one.

    ``managed_list=False`` ignores the managed model lists, which name Databricks models."""
    static = _string_list(state.get("copilot_static_models")) if managed_list else []
    managed_models = _string_list(state.get("copilot_models")) if managed_list else []
    provider_types = saved_provider_types(state)
    candidates = [
        requested,
        state.get("copilot_default_model"),
        next(
            (
                m
                for m in static
                if classify_model(m, provider_type=target_provider_type(m, provider_types))[0]
            ),
            None,
        ),
        managed_models[0] if managed_models else None,
    ]
    chosen = _first_available(dict.fromkeys(c for c in candidates if c), catalog, warn=warn)
    if chosen is not None:
        return chosen
    for prefix in ("claude-sonnet-", "claude-opus-", "claude-haiku-"):
        family = next((m for m in catalog if bare_model_name(m.id).startswith(prefix)), None)
        if family is not None:
            return family
    return next(
        (
            m
            for m in catalog
            if m.wire != WIRE_ANTHROPIC and not (is_open_model(m.id) or m.from_listing)
        ),
        catalog[0],
    )


def default_model(state: dict) -> str | None:
    catalog = copilot_catalog(state)
    return launch_model(state, catalog, warn=False).id if catalog else None


def rewrite_model_args(
    tool_args: list[str], catalog: list[CopilotModel]
) -> tuple[list[str], CopilotModel | None]:
    """Resolve every ``--model``/``-m`` before ``--`` to Copilot's ``provider/id`` form.

    Copilot has no ``-m`` alias, so it becomes ``--model``. Returns the rewritten args and the
    last model selected, which is the one Copilot uses."""
    rewritten: list[str] = []
    selected: CopilotModel | None = None
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        if arg == "--":
            rewritten.extend(tool_args[index:])
            break
        value: str | None = None
        if (
            arg in {"--model", "-m"}
            and index + 1 < len(tool_args)
            and not tool_args[index + 1].startswith("-")
        ):
            value = tool_args[index + 1]
            index += 1
        elif arg.startswith("--model=") and arg.partition("=")[2]:
            value = arg.partition("=")[2]
        if value is None:
            rewritten.append(arg)
        else:
            selected = resolve_copilot_model(value, catalog)
            rewritten.extend(["--model", selected.ref])
        index += 1
    return rewritten, selected


def render_providers_config(
    catalog: list[CopilotModel],
    proxy_base_url: str,
    session_secret: str,
    *,
    provider_service: str | None = None,
) -> dict:
    """Copilot's providers.json for ``catalog``: one provider per wire, all on the session proxy.

    A provider with no models makes Copilot probe ``GET <baseUrl>/models``, so only used wires are
    listed. With ``provider_service`` (a Model Provider Service), every registry provider carries its
    routing header and OpenAI wires use the gateway's native OpenAI route, which serves Model
    Provider Services untranslated."""
    providers = []
    for wire, name in PROVIDER_NAMES.items():
        if not any(model.wire == wire for model in catalog):
            continue
        provider: dict[str, Any]
        if wire == WIRE_ANTHROPIC:
            provider = {
                "name": name,
                "type": "anthropic",
                "baseUrl": build_tool_base_url("claude", proxy_base_url),
            }
        else:
            provider = {
                "name": name,
                "type": "openai",
                "wireApi": wire,
                "baseUrl": (
                    f"{proxy_base_url}/ai-gateway/openai/v1"
                    if provider_service
                    else build_copilot_base_url(proxy_base_url)
                ),
            }
        # `bearerToken` reaches the proxy as `Authorization` on every provider type.
        provider["bearerToken"] = session_secret
        if provider_service:
            provider["headers"] = {MODEL_PROVIDER_SERVICE_HEADER: provider_service}
        providers.append(provider)
    models = []
    labels = model_labels(catalog, provider_service=provider_service)
    for model in catalog:
        entry: dict[str, Any] = {
            "id": model.registry_id,
            "provider": model.provider,
            "wireModel": model.id,
            "name": labels[model],
        }
        catalog_id = (
            copilot_catalog_model_id(model.catalog_name) if model.wire == WIRE_ANTHROPIC else None
        )
        if catalog_id is not None:
            entry["modelId"] = catalog_id
        if limits := catalog_model_limits(model):
            entry["maxPromptTokens"], entry["maxOutputTokens"] = limits
        supports: dict[str, Any] = {}
        if efforts := reasoning_efforts(model):
            supports |= reasoning_effort_supports(efforts)
        if model.image_input:
            supports["vision"] = True
        if supports:
            entry["capabilities"] = {"supports": supports}
        models.append(entry)
    return {"providers": providers, "models": models}


# Where Copilot's OTLP exporter posts on the session proxy, which forwards only traces.
OTEL_PATH = "/ai-gateway/otel"
OTEL_TRACES_PATH = f"{OTEL_PATH}/v1/traces"
# Copilot always exports metrics, which the gateway doesn't take; the proxy drops them.
OTEL_METRICS_PATH = f"{OTEL_PATH}/v1/metrics"
_INHERITED_OTEL_PREFIXES = ("OTEL_EXPORTER_OTLP_", "COPILOT_OTEL_")


def otel_env(proxy_base_url: str, session_secret: str | None = None) -> dict[str, str]:
    """Copilot's OTLP export to the session proxy, as protobuf, which the gateway requires; a
    ``proxy_base_url`` that already carries the session secret needs no ``session_secret``."""
    env = {
        "COPILOT_OTEL_ENABLED": "true",
        "COPILOT_OTEL_EXPORTER_TYPE": "otlp-http",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"{proxy_base_url}{OTEL_PATH}",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL": "http/protobuf",
    }
    if session_secret:
        # The proxy takes the session secret as an API key, which needs no encoding here.
        env["OTEL_EXPORTER_OTLP_HEADERS"] = f"x-api-key={session_secret}"
    return env


def build_runtime_env(
    registry_path: Path, model: CopilotModel, *, otel: dict[str, str] | None = None
) -> dict[str, str]:
    """Copilot's launch environment: the session registry, the model to start on and, when the
    workspace traces Copilot, its OTLP export.

    Inherited ``COPILOT_PROVIDER*`` settings are dropped so a user's own BYOK setup can't take
    over a ug session. Inherited exporter settings are always dropped, so traces go only where ug
    configures them."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("COPILOT_PROVIDER") and not key.startswith(_INHERITED_OTEL_PREFIXES)
    }
    env["COPILOT_PROVIDERS_CONFIG"] = str(registry_path)
    env["COPILOT_MODEL"] = model.ref
    # Fail closed without the registry instead of falling back to GitHub sign-in.
    env["COPILOT_OFFLINE"] = "true"
    env.update(otel or {})
    return env


@contextmanager
def _registries_lock() -> Iterator[None]:
    COPILOT_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with (COPILOT_CONFIG_DIR / _REGISTRY_LOCK_NAME).open("a+b") as lock_file:
        acquire_exclusive_file_lock(lock_file)
        try:
            yield
        finally:
            release_file_lock(lock_file)


def _sweep_dead_registries() -> None:
    for registry in COPILOT_CONFIG_DIR.glob(f"{_REGISTRY_PREFIX}*.json"):
        lock_path = registry.with_suffix(".lock")
        if lock_path.exists():
            with lock_path.open("a+b") as lock_file:
                try:
                    acquire_exclusive_file_lock(lock_file, timeout=0)
                except (TimeoutError, OSError):
                    continue
                release_file_lock(lock_file)
        registry.unlink(missing_ok=True)
        lock_path.unlink(missing_ok=True)


def sweep_session_registries() -> None:
    """Delete registries left by sessions that ended without cleaning up (e.g. a killed terminal)."""
    if not COPILOT_CONFIG_DIR.exists():
        return
    with _registries_lock():
        _sweep_dead_registries()


@contextmanager
def session_registry(config: dict) -> Iterator[Path]:
    """Write ``config`` to a private per-session providers.json, removed when the session ends.

    The session holds a lock on a sibling ``.lock`` file so a concurrent sweep leaves it alone;
    locking the registry itself would block Copilot from reading it on Windows."""
    with _registries_lock():
        _sweep_dead_registries()
        path = COPILOT_CONFIG_DIR / f"{_REGISTRY_PREFIX}{secrets.token_hex(8)}.json"
        lock_path = path.with_suffix(".lock")
        lock_file = lock_path.open("a+b")
        try:
            acquire_exclusive_file_lock(lock_file, timeout=0)
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as registry:
                json.dump(config, registry, indent=2)
        except BaseException:
            lock_file.close()
            path.unlink(missing_ok=True)
            lock_path.unlink(missing_ok=True)
            raise
    try:
        yield path
    finally:
        # Under the mutex, so a concurrent sweep can't reopen the lock file before it's deleted
        # (Windows refuses to delete an open file).
        with _registries_lock():
            release_file_lock(lock_file)
            lock_file.close()
            path.unlink(missing_ok=True)
            lock_path.unlink(missing_ok=True)


def _parse_version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def minimum_version_error(installed: str | None = None) -> str | None:
    """Why Copilot ``installed`` (default: the version on PATH) is too old for ug, or None.

    An unreadable version passes, so a failed probe never blocks a launch."""
    if installed is None:
        installed = agent_version(SPEC["binary"])
    parsed = _parse_version(installed)
    if parsed is None or parsed >= MINIMUM_COPILOT_VERSION:
        return None
    found, required = (".".join(map(str, v)) for v in (parsed, MINIMUM_COPILOT_VERSION))
    return (
        f"GitHub Copilot CLI {found} is too old. ug requires {required} or newer for "
        f"Databricks models. Update it with `npm install -g {SPEC['package']}`."
    )


def build_mcp_server_entry(argv: list[str]) -> dict:
    # A `local` MCP server runs a stdio command; `command`/`args` split the
    # argv. ug registers the `ug mcp-proxy ...` bridge here so Copilot
    # never speaks HTTP+bearer directly — the proxy handles token refresh.
    return {
        "type": "local",
        "command": argv[0],
        "args": list(argv[1:]),
        "tools": ["*"],
    }


def copilot_mcp_config_path() -> Path:
    """The user config Copilot reads ``mcpServers`` from (and ``copilot mcp add`` writes)."""
    copilot_home = os.environ.get("COPILOT_HOME")
    return Path(copilot_home) / "mcp-config.json" if copilot_home else COPILOT_MCP_CONFIG_PATH


def _read_mcp_config_for_rewrite(path: Path) -> dict | None:
    """``path`` parsed for a rewrite: ``{}`` when absent, ``None`` when it isn't a JSON object, so
    a caller never overwrites it. Copilot also accepts JSON with comments, which lands here."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def remove_legacy_mcp_config() -> bool:
    """Delete the legacy side file and its backup (everything in them is ug's)."""
    existed = LEGACY_MCP_CONFIG_PATH.exists() or LEGACY_MCP_BACKUP_PATH.exists()
    if is_dry_run():
        return existed
    for path in (LEGACY_MCP_CONFIG_PATH, LEGACY_MCP_BACKUP_PATH):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            raise RuntimeError(f"Failed to remove {path}") from exc
    return existed


def _read_legacy_mcp_servers() -> dict[str, dict]:
    """The servers in the legacy side file. Every entry there was written by ug, so it moves into
    the user config as-is."""
    servers = read_json_safe(LEGACY_MCP_CONFIG_PATH).get("mcpServers")
    if not isinstance(servers, dict):
        return {}
    return {name: entry for name, entry in servers.items() if isinstance(entry, dict)}


def _apply_mcp_diff(add: dict[str, dict], remove: set[str]) -> set[str]:
    path = copilot_mcp_config_path()
    config = _read_mcp_config_for_rewrite(path)
    if config is None:
        raise RuntimeError(
            f"{path} isn't plain JSON (it may have comments). Remove the comments, then try "
            "again; VS Code's local agent also skips the file while it has them."
        )
    legacy = _read_legacy_mcp_servers()
    upserts = {name: entry for name, entry in legacy.items() if name not in remove} | add
    servers = config.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    removed = {name for name in remove if name in servers or name in legacy}
    if upserts or removed:
        for name in remove:
            servers.pop(name, None)
        servers.update(upserts)
        config["mcpServers"] = servers
        write_json_file(path, config)
    remove_legacy_mcp_config()
    return removed


def migrate_legacy_mcp_config() -> None:
    """Move the servers in the legacy side file into the user config, once."""
    if LEGACY_MCP_CONFIG_PATH.exists() or LEGACY_MCP_BACKUP_PATH.exists():
        _apply_mcp_diff({}, set())


def write_mcp_server_config(name: str, argv: list[str]) -> bool:
    """Add (or replace) a stdio (`ug mcp-proxy`) MCP server in Copilot's user config. Returns
    True when an entry of that name was replaced."""
    return bool(_apply_mcp_diff({name: build_mcp_server_entry(argv)}, {name}))


def remove_mcp_server_config(name: str) -> bool:
    return bool(_apply_mcp_diff({}, {name}))


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to Copilot's user-config ``mcpServers`` in a single
    read-modify-write. Returns the names actually removed."""
    return _apply_mcp_diff(add, remove)


def scrub_stored_credentials() -> None:
    """Remove tokens earlier versions persisted, so neither the env file nor `ug revert` keeps one.

    A backup holding a credential key was produced by ug itself (users don't own
    ucode.env), so it is dropped rather than restored."""
    if COPILOT_BACKUP_PATH.exists() and any(
        key in parse_dotenv(COPILOT_BACKUP_PATH) for key in CREDENTIAL_ENV_KEYS
    ):
        COPILOT_BACKUP_PATH.unlink()
    existing = parse_dotenv(COPILOT_ENV_PATH)
    if any(key in existing for key in CREDENTIAL_ENV_KEYS):
        for key in CREDENTIAL_ENV_KEYS:
            existing.pop(key, None)
        write_dotenv(COPILOT_ENV_PATH, existing)


def _is_ugs_file(path: Path) -> bool:
    return parse_dotenv(path).get("COPILOT_OFFLINE") == "true"


def prepare_config_revert() -> None:
    prepare_own_file_revert(COPILOT_ENV_PATH, COPILOT_BACKUP_PATH, _is_ugs_file)


def write_tool_config(state: dict, model: str | None) -> dict:
    scrub_stored_credentials()
    backup_existing_file(COPILOT_ENV_PATH, COPILOT_BACKUP_PATH, has_ug_entries=_is_ugs_file)
    existing = parse_dotenv(COPILOT_ENV_PATH)
    for key in LEGACY_ENV_KEYS:
        existing.pop(key, None)
    # Before the model is resolved: the catalog classifies provider targets by these types.
    state = remember_provider_types(state)
    if model is None:
        existing.pop("COPILOT_MODEL", None)
    else:
        try:
            existing["COPILOT_MODEL"] = resolve_copilot_model(model, copilot_catalog(state)).ref
        except RuntimeError:
            existing["COPILOT_MODEL"] = model
    existing["COPILOT_OFFLINE"] = "true"
    write_dotenv(COPILOT_ENV_PATH, existing)
    state = mark_tool_managed(state, "copilot", MANAGED_KEYS)
    version = agent_version(SPEC["binary"])
    if version != "unknown":
        state[VERSION_STATE_KEY] = version
    save_state(state)
    return state


def managed_user_agent() -> str | None:
    """The User-Agent for the Copilot CLI version configure recorded, when Copilot is configured.

    Claude Code and Codex read theirs back from their OS-managed files; Copilot has none."""
    state = load_state()
    version = state.get(VERSION_STATE_KEY)
    if "copilot" not in (state.get("available_tools") or []) or not isinstance(version, str):
        return None
    return ucode_user_agent(ug_version(), f"copilot/{version}")


def recognizable_context_overflow(body: bytes) -> bytes | None:
    """A gateway 400 ``body`` reporting a context overflow, reworded so Copilot compacts and
    retries, or None to relay ``body`` as it is.

    No token counts are added: Copilot trims its history to the limit an error states."""
    try:
        text = body.decode()
    except UnicodeDecodeError:
        return None
    match = _GATEWAY_CONTEXT_OVERFLOW_PATTERN.search(text)
    if match is None:
        return None
    start = match.start()
    return f"{text[:start]}{_COPILOT_CONTEXT_OVERFLOW_PREFIX}{text[start:]}".encode()


def _token_provider(state: dict) -> Callable[[bool], str]:
    workspace = state["workspace"]
    return lambda force_refresh: launch_token(state, workspace, force_refresh=force_refresh)


# Headers ug sets on Copilot's gateway requests itself, which an admin header must not replace:
# the credential, the body type, the Model Provider Service and the workspace selection.
_RESERVED_HEADERS = frozenset(
    name.casefold()
    for name in (
        "Authorization",
        "Content-Type",
        MODEL_PROVIDER_SERVICE_HEADER,
        *SELECTOR_HEADER_NAMES,
    )
)


def managed_http_headers(state: dict) -> dict[str, str]:
    """The admin's headers for Copilot's gateway requests, without the ones ug sets itself."""
    managed = state.get("copilot_http_headers")
    return {
        name.strip(): value
        for name, value in (managed if isinstance(managed, dict) else {}).items()
        if isinstance(name, str)
        and isinstance(value, str)
        and name.strip()
        and name.strip().casefold() not in _RESERVED_HEADERS
    }


def proxy_headers(state: dict, *, user_agent: bool = True) -> dict[str, str]:
    """Headers the proxy adds to every gateway request; admin-managed headers win by name.

    Without ``user_agent``, ug's own User-Agent is left for the caller to set per request."""
    headers: dict[str, str] = {}
    if user_agent:
        headers["User-Agent"] = ucode_user_agent(
            ug_version(), f"copilot/{agent_version(SPEC['binary'])}"
        )
    # Makes the gateway map or drop the Anthropic betas its serving backend lacks. Without it,
    # Copilot's tool search beta (`advanced-tool-use-2025-11-20`, sent once it has enough MCP
    # tools) gets a 400 from Claude served through Bedrock.
    headers["x-databricks-use-coding-agent-mode"] = "true"
    request_tags = request_tags_header_value()
    if request_tags:
        headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = request_tags
    for name, value in managed_http_headers(state).items():
        for existing in [key for key in headers if key.casefold() == name.casefold()]:
            headers.pop(existing)
        headers[name] = value
    return headers


# The gateway logs these as the usage table's client session and subagent ids, as it does for
# Codex's own headers. Copilot sends no such ids to a provider of its own.
SESSION_ID_HEADER = "session-id"
SUBAGENT_ID_HEADER = "thread-id"
# A Copilot runtime signed in to GitHub names its session in this header.
CLIENT_SESSION_ID_HEADER = "x-client-session-id"
_SESSION_FLAGS = ("--session-id", "-r", "--resume", "--continue", "--connect")


def _uuid(value: str) -> str | None:
    try:
        return str(UUID(value))
    except ValueError:
        return None


def session_args(tool_args: list[str]) -> tuple[list[str], str]:
    """``tool_args`` with a new session's id, and the id the gateway logs for this launch: the
    session the user names by UUID, else a new one. A session the user picks otherwise (by name,
    the latest, a subcommand) gets an id of this launch only."""
    for index, arg in enumerate(tool_args):
        name, equals, value = arg.partition("=")
        if name not in _SESSION_FLAGS:
            continue
        if not equals and index + 1 < len(tool_args):
            value = tool_args[index + 1]
        return tool_args, _uuid(value) or str(uuid4())
    session_id = str(uuid4())
    if tool_args and not tool_args[0].startswith("-"):
        return tool_args, session_id
    return ["--session-id", session_id, *tool_args], session_id


def with_session_id(headers: dict[str, str], session_id: str) -> dict[str, str]:
    """``headers`` and the session id, unless an admin's header of that name already sets it."""
    if any(name.casefold() == SESSION_ID_HEADER for name in headers):
        return headers
    return {SESSION_ID_HEADER: session_id, **headers}


def with_launch_headers(
    added: Collection[str],
    request_headers_adder: Callable[[Any, bytes | None], dict[str, str]],
) -> Callable[[Any, bytes | None], Mapping[str, str]]:
    """``request_headers_adder`` plus this launch's ``ug --header`` / ``UG_HEADERS``, per request,
    never over ``added`` (the names of ug's and the admin's headers) or a header ug reserves, such
    as the credential or the Model Provider Service."""
    taken = _RESERVED_HEADERS | set(added)
    return launch_headers_adder(taken, request_headers_adder) or request_headers_adder


def _text(content: object) -> str | None:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    texts = [
        part["text"]
        for part in content
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    return "\n".join(texts) if texts else None


def first_user_text(body: bytes | None) -> str | None:
    """The text of the first user message of an Anthropic Messages, Chat Completions or
    Responses request."""
    try:
        payload = json.loads(body or b"")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    turns = payload.get("messages", payload.get("input"))
    if isinstance(turns, str):
        return turns
    if not isinstance(turns, list):
        return None
    for turn in turns:
        if isinstance(turn, dict) and turn.get("role") == "user":
            return _text(turn.get("content"))
    return None


def client_session_id(request_headers: Any) -> str | None:
    """The id of the Copilot session a request belongs to, when it names one by UUID."""
    return _uuid(request_headers.get(CLIENT_SESSION_ID_HEADER) or "")


def subagent_headers(
    session_id: str | None = None,
) -> Callable[[Any, bytes | None], dict[str, str]]:
    """Gives a subagent's requests an id of that subagent, under ``session_id`` or else the
    request's own session: Copilot marks them only by type, and its delegated prompt, the first
    user message, stays the same over the subagent's turns. The hash is keyed for this launch, so
    the id can't confirm a guess at the prompt."""
    key = secrets.token_bytes(32)

    def headers(request_headers: Any, body: bytes | None) -> dict[str, str]:
        if request_headers.get("x-interaction-type") != "conversation-subagent":
            return {}
        session = session_id or client_session_id(request_headers)
        prompt = first_user_text(body)
        if session is None or prompt is None:
            return {}
        # JSON can carry a lone surrogate, which strict UTF-8 can't encode.
        digest = hmac.new(key, prompt.encode("utf-8", "surrogatepass"), hashlib.sha256)
        return {SUBAGENT_ID_HEADER: f"{session}-{digest.hexdigest()[:16]}"}

    return headers


_PRODUCT_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[^\s(),;/]+")
_USER_AGENT_COMMENT = re.compile(r"\([^()]*\)")


def seat_runtime_user_agent(runtime_user_agent: str | None) -> str:
    """ug's User-Agent for a call of VS Code's Copilot runtime: the runtime's own products (e.g.
    ``copilot/1.0.111-0 term/unknown client/vscode``) after ``ucode/<v>``, so the gateway
    attributes the call to Copilot at the runtime's version and the usage log still names VS
    Code."""
    tokens = [
        token
        for token in _USER_AGENT_COMMENT.sub(" ", runtime_user_agent or "").split()
        if _PRODUCT_TOKEN.fullmatch(token)
    ]
    if not tokens or not tokens[0].casefold().startswith("copilot/"):
        tokens.insert(0, "copilot/unknown")
    return ucode_user_agent(ug_version(), *tokens)


def seat_runtime_headers(
    admin_headers: Collection[str] = (),
) -> Callable[[Any, bytes | None], dict[str, str]]:
    """Headers for each call of VS Code's Copilot runtime on the seat relay. One runtime serves
    every chat of a VS Code window, so the session id is each call's own chat session. Names in
    ``admin_headers`` are left to the admin's headers, which win by name as in ``proxy_headers``."""
    subagents = subagent_headers()
    admin = {name.casefold() for name in admin_headers}

    def headers(request_headers: Any, body: bytes | None) -> dict[str, str]:
        added = {"User-Agent": seat_runtime_user_agent(request_headers.get("User-Agent"))}
        session_id = client_session_id(request_headers)
        if session_id:
            added[SESSION_ID_HEADER] = session_id
        per_call = {**added, **subagents(request_headers, body)}
        return {name: value for name, value in per_call.items() if name.casefold() not in admin}

    return headers


def _log_proxy_failure(exc: BaseException) -> None:
    # Copilot owns the terminal, so failures go to a file instead of stderr.
    try:
        COPILOT_PROXY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with COPILOT_PROXY_LOG_PATH.open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} token refresh failed: {exc}\n")
    except OSError:
        pass


class _ChildProcess(Protocol):
    def wait(self) -> int: ...


def _wait_for_exit(proc: _ChildProcess) -> int:
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            # The terminal delivers Ctrl-C to Copilot too; keep the proxy up until it exits.
            continue


def _session_catalog(
    state: dict, tool_args: list[str], provider_service: str | None, model_location: str | None
) -> list[CopilotModel]:
    """The models this launch registers: the Model Provider Service's, the model location's,
    else the Databricks catalog."""
    if provider_service:
        return provider_service_catalog(
            state, provider_service, explicit_model_arg_value(tool_args)
        )
    if model_location:
        return location_catalog(state, model_location, with_images=True)
    catalog = copilot_catalog(state)
    if not catalog:
        raise RuntimeError(
            "No Copilot model is available on this workspace: ug copilot supports its Claude, "
            "GPT, GLM, Kimi and DeepSeek models. Run `ug configure --agents copilot` to "
            "rediscover them."
        )
    for model, reason in unservable_static_models(state):
        print_warning(f"Skipping {model} from your workspace's managed config: {reason}.")
    return catalog


# A seat-relayed session is signed in to GitHub, so none of the offline BYOK setup applies.
_SEAT_RELAY_DROPPED_ENV = frozenset(
    {"COPILOT_OFFLINE", "COPILOT_API_URL", "GITHUB_MCP_URL_OVERRIDE", "COPILOT_MODEL"}
)


_LOOPBACK_PROXY_EXCEPTIONS = ("127.0.0.1", "localhost")


def _with_loopback_exceptions(*values: str | None) -> str:
    """``NO_PROXY`` with the loopback hosts added to whatever the user already lists."""
    entries: list[str] = []
    for value in values:
        for entry in (value or "").split(","):
            if entry.strip() and entry.strip() not in entries:
                entries.append(entry.strip())
    return ",".join(
        [*entries, *(host for host in _LOOPBACK_PROXY_EXCEPTIONS if host not in entries)]
    )


def seat_relay_env(
    api_url: str,
    *,
    tracing: bool = False,
    keep_inherited_otel: bool = False,
) -> dict[str, str]:
    """Copilot's environment for a session on a GitHub Copilot seat relay: signed in to GitHub,
    with every Copilot API call, GitHub MCP included, sent to the relay at ``api_url``. With
    ``tracing``, Copilot exports
    OTLP to the same relay. Inherited exporter settings are dropped, so traces go only where ug
    configures them, unless ``keep_inherited_otel`` keeps them: VS Code's runtime gets its
    exporter settings from VS Code's own configuration, not the user's shell, and VS Code exports
    Copilot's spans itself."""
    if tracing and keep_inherited_otel:
        raise ValueError("tracing and keep_inherited_otel can't both be set")
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("COPILOT_PROVIDER")
        and key not in _SEAT_RELAY_DROPPED_ENV
        and (keep_inherited_otel or not key.startswith(_INHERITED_OTEL_PREFIXES))
    }
    env["COPILOT_API_URL"] = api_url
    # A proxy the runtime routes loopback through would receive the relay's requests, GitHub
    # token included.
    exceptions = _with_loopback_exceptions(env.get("NO_PROXY"), env.get("no_proxy"))
    env["NO_PROXY"] = env["no_proxy"] = exceptions
    # Copilot opens /responses as a WebSocket first, which the relay refuses; only `true` (not
    # `1`) turns that off.
    env["COPILOT_CLI_DISABLE_WEBSOCKET_RESPONSES"] = "true"
    from ucode.copilot_relay import GITHUB_MCP_PATH

    # Copilot appends `readonly`; without the override it would send GitHub MCP to the bare host.
    env["GITHUB_MCP_URL_OVERRIDE"] = f"{api_url}{GITHUB_MCP_PATH}"
    if tracing:
        env.update(otel_env(api_url))
    return env


def _copilot_settings_path() -> Path:
    copilot_home = os.environ.get("COPILOT_HOME")
    return (Path(copilot_home) if copilot_home else COPILOT_CONFIG_DIR) / "settings.json"


def copilot_url_setting() -> str | None:
    """The ``copilotUrl`` in Copilot's user settings, which an interactive session may use
    instead of ``COPILOT_API_URL``."""
    try:
        value = jsonc.get_member(_copilot_settings_path().read_text(encoding="utf-8"), "copilotUrl")
    except (OSError, ValueError):
        return None
    return value if isinstance(value, str) and value else None


def uses_seat_relay(state: dict, provider_service: str, *, tool: str = "copilot") -> bool:
    """True when ``provider_service`` relays each developer's own GitHub Copilot seat.

    Raises RuntimeError with the service's own error when it can't be looked up or ``tool`` can't
    use it, so a failed lookup is never taken for a service that isn't a seat relay."""
    workspace = state["workspace"]
    service, error = resolve_provider_service(
        tool, provider_service, workspace, launch_token(state, workspace)
    )
    if error or service is None:
        raise RuntimeError(error or f"Model provider service '{provider_service}' was not found.")
    return is_copilot_seat_relay(service)


def _launch_seat_relay(
    state: dict, tool_args: list[str], provider_service: str, *, launch_model: str | None
) -> None:
    """Run Copilot signed in to GitHub, with its Copilot API calls through the seat relay."""
    scrub_stored_credentials()
    try:
        migrate_legacy_mcp_config()
    except RuntimeError as exc:
        print_warning(f"ug's MCP servers aren't available in this session: {exc}")
    if url := copilot_url_setting():
        print_warning(
            f"Copilot's `copilotUrl` setting ({url}) in {_copilot_settings_path()} may send its "
            f"calls past Unity Gateway, around {provider_service}. Remove it to use the relay."
        )
    from ucode import copilot_seat_relay

    relay, refusal = copilot_seat_relay.launch_url(state, provider_service)
    if refusal or relay is None:
        print_err(refusal or "ug's GitHub Copilot seat relay isn't set up.")
        raise SystemExit(1)
    tool_args, _session_id = session_args(tool_args)
    if launch_model and not explicit_model_arg_value(tool_args):
        tool_args = ["--model", launch_model, *tool_args]
    env = seat_relay_env(
        relay,
        tracing=bool(state.get("copilot_otel_tracing")),
    )
    metrics.agent_handoff()
    proc = subprocess_cross_os.popen([SPEC["binary"], *MCP_LAUNCH_ARGS, *tool_args], env=env)
    raise SystemExit(_wait_for_exit(proc))


# Set by ug's Windows wrapper for VS Code: the process VS Code started and terminates.
RUNTIME_WRAPPER_PID_ENV = "UCODE_RUNTIME_WRAPPER_PID"


def _stop_with_wrapper(proc: _ChildProcess) -> None:
    """On Windows, stop the runtime once ug's Node wrapper exits. VS Code stops the runtime by
    terminating the wrapper, and Windows doesn't pass that on to the wrapper's children (here the
    `ug.exe` launcher and this Python), so without this the runtime and the relay would outlive
    VS Code. The launcher stays up, so the wrapper's id comes from the wrapper, not the parent."""
    if sys.platform != "win32":
        return
    try:
        wrapper_pid = int(os.environ.get(RUNTIME_WRAPPER_PID_ENV, ""))
    except ValueError:
        return
    import ctypes
    from ctypes import wintypes

    # Its own instance, so these prototypes don't change other callers'.
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    synchronize, infinite = 0x00100000, 0xFFFFFFFF
    wrapper = kernel32.OpenProcess(synchronize, False, wrapper_pid)
    if not wrapper:
        return

    def wait() -> None:
        try:
            kernel32.WaitForSingleObject(wrapper, infinite)
        finally:
            kernel32.CloseHandle(wrapper)
        proc.terminate()

    threading.Thread(target=wait, name="ug-runtime-wrapper", daemon=True).start()


def run_seat_runtime(
    state: dict, provider_service: str, runtime: str, runtime_args: list[str]
) -> int:
    """Run VS Code's bundled Copilot runtime with its Copilot API calls through the seat relay.

    VS Code starts this in place of the runtime and talks to it over stdio, so nothing may be
    written to stdout. Its OTLP settings are VS Code's, so they're kept."""
    from ucode import copilot_seat_relay

    api_url, refusal = copilot_seat_relay.launch_url(state, provider_service)
    if refusal or api_url is None:
        sys.stderr.write(f"[ucode] {refusal}\n")
        return 1
    try:
        env = seat_relay_env(api_url, keep_inherited_otel=True)
        proc = subprocess_cross_os.popen([runtime, *runtime_args], env=env)
        _stop_with_wrapper(proc)
        if not hasattr(signal, "SIGTERM"):
            return _wait_for_exit(proc)
        # VS Code stops the runtime by terminating this process, which must stop it too.
        previous = signal.signal(signal.SIGTERM, lambda *_args: proc.terminate())
        try:
            return _wait_for_exit(proc)
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)
    except OSError as exc:
        sys.stderr.write(
            f"[ucode] Couldn't start the Copilot runtime {runtime}: {exc}. Rerun "
            "`ug configure --agents copilot`.\n"
        )
        return 1


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    provider_service = state.pop(LAUNCH_PROVIDER_SERVICE_KEY, None)
    model_location = state.pop(LAUNCH_MODEL_LOCATION_KEY, None)
    if provider_service and uses_seat_relay(state, provider_service):
        requested = options.launch_model or state.get("copilot_default_model")
        _launch_seat_relay(
            state,
            tool_args,
            provider_service,
            launch_model=requested if isinstance(requested, str) and requested else None,
        )
    catalog = _session_catalog(state, tool_args, provider_service, model_location)
    # Resolve before the proxy starts so a bad model fails without starting Copilot.
    tool_args, selected = rewrite_model_args(tool_args, catalog)
    start_model = selected or launch_model(
        state,
        catalog,
        requested=options.launch_model,
        managed_list=not (provider_service or model_location),
    )
    scrub_stored_credentials()
    try:
        migrate_legacy_mcp_config()
    except RuntimeError as exc:
        print_warning(f"ug's MCP servers aren't available in this session: {exc}")

    # Only Copilot launches need the proxy (and its `httpx` import).
    from ucode import gateway_proxy

    workspace = state["workspace"]
    tool_args, session_id = session_args(tool_args)
    session_secret = secrets.token_urlsafe(32)
    tracing = bool(state.get("copilot_otel_tracing"))
    otel_paths = (OTEL_TRACES_PATH, OTEL_METRICS_PATH) if tracing else ()
    added_headers = with_session_id(proxy_headers(state), session_id)
    server, cache, client = gateway_proxy.start_gateway_auth_proxy(
        workspace,
        _token_provider(state),
        session_secret=session_secret,
        added_headers=added_headers,
        request_headers_adder=with_launch_headers(added_headers, subagent_headers(session_id)),
        sign_in_hint=f"Run `databricks auth login --host {workspace}`, then restart `ug copilot`.",
        on_refresh_failure=_log_proxy_failure,
        # Every model on Chat Completions mishandles Copilot's `reasoning_effort`: OpenAI and Azure
        # reject it for GPT before 5, GLM 5.3 rejects `none`, and GLM and Kimi think less at `high`
        # than without it.
        dropped_chat_completions_fields=("reasoning_effort",),
        body_rewriter=reasoning_effort_clamper(catalog),
        bad_request_rewriter=recognizable_context_overflow,
        allowed_path_prefixes=(*gateway_proxy.GATEWAY_MODEL_PATH_PREFIXES, *otel_paths),
        discarded_paths=(OTEL_METRICS_PATH,) if tracing else (),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        proxy_base_url = f"http://{LOOPBACK_HOST}:{server.server_address[1]}"
        config = render_providers_config(
            catalog,
            proxy_base_url,
            session_secret,
            provider_service=provider_service,
        )
        wire_override = os.environ.get("COPILOT_PROVIDER_WIRE_MODEL")
        if wire_override:
            for entry in config["models"]:
                if entry["id"] == start_model.registry_id:
                    entry["wireModel"] = wire_override
        with session_registry(config) as registry_path:
            env = build_runtime_env(
                registry_path,
                start_model,
                otel=otel_env(proxy_base_url, session_secret) if tracing else None,
            )
            metrics.agent_handoff()
            proc = subprocess_cross_os.popen(
                [SPEC["binary"], *MCP_LAUNCH_ARGS, *tool_args], env=env
            )
            returncode = _wait_for_exit(proc)
    finally:
        cache.stop()
        server.shutdown()
        server.server_close()
        client.close()
    raise SystemExit(returncode)


def validate_cmd(binary: str) -> list[str]:
    return [
        binary,
        *MCP_LAUNCH_ARGS,
        "--prompt",
        "say hi in 5 words or less",
        "--allow-all-tools",
    ]


# Offline mode empties Copilot's allowlist of servers whose `instructions` reach the model, so
# without this the gateway's servers lose theirs.
MCP_LAUNCH_ARGS = ("--allow-all-mcp-server-instructions",)
