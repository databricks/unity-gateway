"""Shared UCode constants."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import NamedTuple

TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})

LOCALHOST = "localhost"
LOOPBACK_HOST = "127.0.0.1"
CLAUDE_RELAY_FIXED_PORT = 24863
CLAUDE_RELAY_PATH = "/claude-subscription-relay"

AGENT_CLAUDE = "claude"
AGENT_CODEX = "codex"
AGENT_COPILOT = "copilot"
AGENT_GENIE = "genie"
AGENT_VSCODE = "vscode"
COWORK_HARNESS = "cowork"
# The Gateway reports Claude route options under this harness name.
ROUTER_HARNESS_CLAUDE_CODE = "claude_code"

# `ug configure --mdm` telemetry: the exported variable and its value when the machine is not MDM.
MDM_OS_ENV = "MDM_OS"
MDM_OS_NONE = "None"

ENABLE_SMART_ROUTING_ENV_VAR = "ENABLE_SMART_ROUTING_V2"
ENABLE_SUBAGENT_ROUTING_ENV_VAR = "ENABLE_SMART_ROUTING_SUBAGENT_ONLY"
# Launch-only, not a routing control: every smart-router usage variant reads it.
SMART_ROUTER_USAGE_BASE_URL_ENV_VAR = "SMART_ROUTER_USAGE_BASE_URL"
ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR = "ENABLE_SMART_ROUTER_ORCHESTRATOR"
CLAUDE_ORCHESTRATOR_EPOCH_ENV_VAR = "UCODE_CLAUDE_ORCHESTRATOR_EPOCH"
ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR = "ENABLE_SMART_ROUTER_AUTO_MODE"
ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR = "ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI"
ENABLE_SMART_ROUTING_EFFORT_ENV_VAR = "ENABLE_SMART_ROUTING_EFFORT"
# Legacy privacy opt-out: any set value other than a true one keeps the resolver disabled.
ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR = "ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT"
ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR = "ENABLE_SMART_ROUTER_PROMPT_ROUTE"
# Routed Codex roots keep the model's native code-mode tools instead of UG's forced code mode.
ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR = "ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS"
# Default off: a launcher sets it so a pinned Claude model keeps the recipe and subagent routing
# under a first-prompt preset, instead of turning routing off.
# Kept out of SMART_ROUTING_ENV_KEYS: Isaac sets it at launch, and presets don't own it.
ENABLE_SMART_ROUTING_PINNED_MODEL_ENV_VAR = "ENABLE_SMART_ROUTING_PINNED_MODEL"
# Internal routing policy layer for routes:select, set only by the
# SMART_ROUTER_CONFIG_VERSION preset resolver — never a user-facing knob.
ROUTER_POLICIES_VERSION_ENV_VAR = "ROUTER_POLICIES_VERSION"
# Root model and price cache that the orchestrator compares routed children against.
SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR = "UCODE_ORCHESTRATOR_ROOT_MODEL"
SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR = "UCODE_ORCHESTRATOR_PRICE_CACHE"
SMART_ROUTER_CONFIG_VERSION_ENV_VAR = "SMART_ROUTER_CONFIG_VERSION"
ISAAC_SMART_ROUTER_FEEDBACK_ENV_VAR = "ISAAC_SMART_ROUTER_FEEDBACK"
ISAAC_DEBUG_CHAT_ENABLED_ENV_VAR = "ISAAC_DEBUG_CHAT_ENABLED"
ISAAC_FEEDBACK_SAMPLING_DISABLED_ENV_VAR = "ISAAC_FEEDBACK_SAMPLING_DISABLED"
SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING_ENV_VAR = (
    "SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING"
)
ISAAC_LAUNCH_MODE_ENV_VAR = "ISAAC_LAUNCH_MODE"
ISAAC_OMNI_LAUNCH_MODE = "omni"
SMART_ROUTING_ENV_KEYS = (
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR,
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR,
    ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR,
    ROUTER_POLICIES_VERSION_ENV_VAR,
)
# Every key a smart-routing version may set: the session-visible flags plus the
# revision- and session-scoped per-prompt route flag, which version validation,
# session overrides,
# restoration, and the native mod's setters must all carry while the routing-off
# toggle's wholesale clear keeps writing exactly the nine session-visible keys.
SMART_ROUTING_CONFIG_KEYS = (
    *SMART_ROUTING_ENV_KEYS,
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR,
)
# The orchestrator's root model and price cache stay out of SMART_ROUTING_ENV_KEYS:
# they are launch-scoped values the launcher derives per session (never presets, and
# never inherited by a child agent's launch, which derives its own), so each launch
# captures and restores them itself instead of the preset machinery zeroing them.

MODEL_PROVIDER_SERVICE_HEADER = "Databricks-Model-Provider-Service"


class HostedModelProfile(NamedTuple):
    efforts: tuple[str, ...]
    default_effort: str
    modalities: tuple[str, ...]
    context_window: int = 1_048_576


# Known hosted models, keyed by canonical family prefix (see match_codex_hosted_model),
# following universe#2591694. Routing reads their reasoning efforts; the Codex catalog reads
# the whole profile. Suffixed variants inherit their longest matching family key; models
# outside it keep Codex's native GPT levels.
CODEX_HOSTED_MODELS = {
    "glm-5-2": HostedModelProfile(("high", "max"), "max", ("text",)),
    "glm-5-3": HostedModelProfile(("low", "high", "max"), "max", ("text",)),
    "glm-5-3-flash": HostedModelProfile(("low", "high", "max"), "max", ("text", "image")),
    "kimi-k3": HostedModelProfile(("low", "high", "max"), "max", ("text", "image")),
    "deepseek-v4-1-flash": HostedModelProfile(
        ("low", "high", "xhigh", "max"), "max", ("text", "image")
    ),
    "gemini-3-5-flash": HostedModelProfile(
        ("minimal", "low", "medium", "high"), "low", ("text", "image")
    ),
    "gemini-4-argon": HostedModelProfile(("low", "medium", "high"), "medium", ("text", "image")),
    "gemini-4-carbon": HostedModelProfile(("low", "medium", "high"), "medium", ("text", "image")),
    "gemini-4-hydrogen": HostedModelProfile(
        ("low", "medium", "high", "xhigh"), "high", ("text", "image")
    ),
    "gemini-4-neon": HostedModelProfile(
        ("low", "medium", "high", "xhigh"), "medium", ("text", "image")
    ),
}

# Fallback reasoning efforts for gateway GPT models no catalog lists natively;
# pre-reasoning GPT-3/GPT-4 models accept none (see agents/codex_catalog.py).
GPT_FALLBACK_EFFORTS = ("low", "medium", "high")
PRE_REASONING_GPT_PREFIXES = ("gpt-3", "gpt-4")

_NON_VERSION_DOT_RE = re.compile(r"(?<!\d)\.|\.(?!\d)")


def has_non_version_dot(model: str) -> bool:
    """Whether a dot in ``model`` names a service path rather than a version."""
    return bool(_NON_VERSION_DOT_RE.search(model))


def match_codex_hosted_model[T](model: str, table: Mapping[str, T]) -> T | None:
    """Resolve a hosted Codex model slug by exact key or longest hyphen-bounded prefix."""
    stripped = model.removeprefix("system.ai.").removeprefix("databricks-")
    if "/" in stripped or _NON_VERSION_DOT_RE.search(stripped):
        return None
    key = stripped.replace(".", "-")
    if key in table:
        return table[key]
    best_prefix = ""
    best_value: T | None = None
    for prefix, value in table.items():
        if key.startswith(f"{prefix}-") and len(prefix) > len(best_prefix):
            best_prefix = prefix
            best_value = value
    return best_value


# Unity Gateway API types, as a model service lists them in `supported_api_types` and a Model
# Provider Service target in `native_api_types`.
API_ANTHROPIC_MESSAGES = "anthropic/v1/messages"
API_CODEX_RESPONSES = "codex/v1/responses"
API_GEMINI_GENERATE_CONTENT = "gemini/v1/generateContent"
API_MLFLOW_CHAT_COMPLETIONS = "mlflow/v1/chat/completions"
API_MLFLOW_RESPONSES = "mlflow/v1/responses"
API_OPENAI_CHAT_COMPLETIONS = "openai/v1/chat/completions"
API_OPENAI_RESPONSES = "openai/v1/responses"
MODEL_SERVICE_PARENT_SCHEMA_HEADER = "Databricks-Model-Service-Parent-Schema"
# Names the smart-router alias or recipe (e.g. `stable`); sent only when smart routing is enabled.
SMART_ROUTER_RECIPE_HEADER = "Databricks-Smart-Router-Recipe"

# Attribution tags the gateway records against every inference call. The value is
# opaque to ug and set by the user via ``AI_GATEWAY_REQUEST_TAGS``; it is passed
# through verbatim so the gateway (not ug) validates the tag syntax. The helper that
# reads the env var lives in ``ucode.agents.request_tags`` (it needs ``ui``).
AI_GATEWAY_REQUEST_TAGS_HEADER = "Databricks-Ai-Gateway-Request-Tags"
AI_GATEWAY_REQUEST_TAGS_ENV_VAR = "AI_GATEWAY_REQUEST_TAGS"
# Extra Databricks request headers, one `Name: value` per line; `ug --header` adds to it.
UG_HEADERS_ENV_VAR = "UG_HEADERS"
# Launch-scoped opt-in to the Unity Gateway's server-side Anthropic web search for Claude Code.
UG_CLAUDE_SERVER_SIDE_WEB_SEARCH_ENV_VAR = "UG_CLAUDE_SERVER_SIDE_WEB_SEARCH"
# Inactivity window (ms) the orchestrated headless Claude mod waits per background helper.
# The launcher sets a default for print-mode orchestrated launches; "0" opts out.
UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR = "UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_MS"
# Opt-in to pulling workspace coding agent configs marked opt_in_only=true.
UG_FORCE_AGENT_CONFIG_ENV_VAR = "UG_FORCE_AGENT_CONFIG"
# Interim: skip the Codex catalog build outside `ug configure --global` and model locations.
UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR = "UG_SKIP_CODEX_CATALOG_BUILD"
# Set to "1" by `ug cloud` for a headless Claude run in a Sandbox; the Sandbox's ug reads and
# removes it, so it never reaches the agent.
CLOUD_HEADLESS_AUTO_ENV_VAR = "UCODE_CLOUD_HEADLESS_AUTO"
# Saved by `ug configure --enable-server-side-web-search`; absent means off.
CLAUDE_SERVER_SIDE_WEB_SEARCH_STATE_KEY = "claude_server_side_web_search"
MANAGED_MODEL_SOURCE_EXPANSIONS_STATE_KEY = "managed_model_source_expansions"


# MCP server registration scopes. Claude Code supports local/project/user; the
# other CLIs only take the user-scope name. Kept here (a leaf module) so both
# `ucode.mcp` and `ucode.agents.claude` can import them without an import cycle.
MCP_USER_SCOPE = "user"
MCP_CLEANUP_SCOPES = ("local", "project", MCP_USER_SCOPE)
