"""Google Antigravity CLI (`agy`) agent: launches in Enterprise Gateway mode behind a local proxy.

Antigravity CLI 1.2.15+ has an Enterprise Gateway mode, configured purely by environment
variables (`AGY_LLM_GATEWAY_URL`, `AGY_LLM_GATEWAY_API_KEY`, `AGY_LLM_GATEWAY_WIRE_PROTOCOL`,
`AGY_LLM_GATEWAY_MODELS`), that skips Google sign-in and sends standard Gemini API requests
(`POST <url>/v1beta/models/<model>:streamGenerateContent`, `Authorization: Bearer <key>`).

The CLI reads that key once at startup, so `ug antigravity` points it at a loopback
gateway-auth proxy instead: the agent holds a per-session secret, and the proxy forwards to the
workspace's Gemini route with a freshly minted Databricks token. The proxy also maps model names.
Antigravity only runs its agent loop (tools, thinking) for model ids it recognizes, which are
Google's canonical names (`gemini-3.8-flash`), so the CLI is offered those names and the proxy
rewrites each one back to its Databricks endpoint (`system.ai.gemini-3-8-flash`) in the URL.

The gateway's Gemini route serves only Gemini models. The others run on Antigravity's second
documented wire protocol, `openai` (Chat Completions), against the gateway's MLflow Chat
Completions route, under their Databricks names and with request bodies unchanged. A session has
one wire protocol, so the launch model decides which of the two groups the session offers.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from email.message import Message
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote

from ucode import metrics
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    apply_json_mcp_diff,
    read_json_safe,
    write_json_file,
    write_text_file,
)
from ucode.constants import (
    AI_GATEWAY_REQUEST_TAGS_HEADER,
    API_MLFLOW_CHAT_COMPLETIONS,
    LOOPBACK_HOST,
    MODEL_PROVIDER_SERVICE_HEADER,
)
from ucode.custom_oauth import launch_token
from ucode.databricks import (
    GATEWAY_TARGET_API_TYPES,
    GEMINI_ENTERPRISE_PROVIDER_TYPE,
    ModelServiceEntry,
    bare_model_name,
    is_agent_model,
    resolve_provider_service,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.state import get_provider_service, mark_tool_managed, save_state, set_provider_service
from ucode.telemetry import agent_version, ucode_user_agent, ug_version
from ucode.ug_headers import launch_headers_adder

from .args import LaunchOptions, explicit_model_arg_value, has_explicit_model_arg
from .provider_models import CHAT, MESSAGES, RESPONSES, model_api
from .request_tags import request_tags_header_value

AGY_BINARY = "agy"
AGY_INSTALL_SCRIPT_URL = "https://antigravity.google/cli/install.sh"
# Global customization root (`~/.gemini/config/`) shared by the Antigravity app, CLI, and IDE
# extensions; `agy mcp add` writes here too.
AGY_CONFIG_DIR = Path.home() / ".gemini" / "config"
AGY_MCP_CONFIG_PATH = AGY_CONFIG_DIR / "mcp_config.json"
AGY_SKILLS_CONFIG_PATH = AGY_CONFIG_DIR / "skills.json"
# skills.json is shared with the Antigravity app and IDE extensions, so ug never snapshots and
# restores it: revert removes only ug's entry. This marker records that ug created the file.
AGY_SKILLS_CREATED_MARKER = APP_DIR / "antigravity-skills.created"
AGY_MCP_BACKUP_PATH = APP_DIR / "antigravity-mcp-config.backup.json"
AGY_PROXY_LOG_PATH = APP_DIR / "logs" / "antigravity-proxy.log"
# Where ug downloads skills for every non-Claude agent (see skills_download). Antigravity
# discovers `.agents/skills` only inside a project, so the home copy is declared in skills.json.
UG_AGENTS_SKILLS_DIR = Path.home() / ".agents" / "skills"
# Before 1.6.2, Antigravity sent a thinking budget that some Gemini models reject on every request.
# Before 1.6.0, it also resent a Chat Completions request that got no headers within about 60 s,
# which some models take while thinking.
MINIMUM_AGY_VERSION = (1, 6, 2)
# State key for the non-Gemini models discovery listed: ``{model: [api types]}``.
LISTED_MODELS_STATE_KEY = "antigravity_listed_models"
# State key for the provider-service target a provider launch pins (see `persisted_provider_model`).
PROVIDER_MODEL_STATE_KEY = "antigravity_provider_model"
GEMINI_GATEWAY_PATH = "/ai-gateway/gemini/"
# Antigravity appends `/chat/completions` to a gateway URL that ends in `/v1`.
CHAT_GATEWAY_PATH = "/ai-gateway/mlflow/v1/"
# The gateway serves provider services on its `openai` route; its `mlflow` route refuses them.
PROVIDER_CHAT_GATEWAY_PATH = "/ai-gateway/openai/v1/"
WIRE_GENAI = "genai"
WIRE_OPENAI = "openai"
# Antigravity abandons and retries a request that gets no response headers within 60 s, and a
# long-thinking Gemini turn can take longer. If the gateway's headers lag past this many seconds,
# the proxy answers the stream itself (200 + SSE keepalives). 0 turns it off.
EARLY_HEADERS_ENV = "UG_ANTIGRAVITY_EARLY_HEADERS_AFTER_S"
DEFAULT_EARLY_HEADERS_AFTER_S = 30.0
EARLY_KEEPALIVE_S = 15.0


def early_headers_after_s() -> float:
    """Seconds to wait for gateway headers before answering early; 0 disables."""
    raw = os.environ.get(EARLY_HEADERS_ENV, "").strip()
    if not raw:
        return DEFAULT_EARLY_HEADERS_AFTER_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_EARLY_HEADERS_AFTER_S


SPEC: ToolSpec = {
    "binary": AGY_BINARY,
    "package": AGY_INSTALL_SCRIPT_URL,
    "display": "Antigravity CLI",
    "config_path": AGY_SKILLS_CONFIG_PATH,
    # Never written; `ug revert` calls `revert_skills_config` for this agent instead.
    "backup_path": AGY_SKILLS_CREATED_MARKER,
}

INSTALL_HINT = f"Install it with `curl -fsSL {AGY_INSTALL_SCRIPT_URL} | bash`"

MANAGED_KEYS: list[str] = ["entries"]

# `agy` subcommands that take no model; `--model` is only injected for an agent session.
_SUBCOMMANDS = frozenset(
    {
        "agent",
        "agents",
        "changelog",
        "help",
        "install",
        "mcp",
        "models",
        "plugin",
        "plugins",
        "update",
    }
)
# Databricks names some preview models without the `-preview` suffix Antigravity knows them by.
_PREVIEW_NAMES = {
    "gemini-3-flash": "gemini-3-flash-preview",
    "gemini-3.1-flash-lite": "gemini-3.1-flash-lite-preview",
    "gemini-3.1-pro": "gemini-3.1-pro-preview",
}
# Every exception to "a model listed on Chat Completions works". The listing has no field that sets
# these models apart, so versions and names do. Delete a rule once the model's tool calls work.
# Gateway gap: on Chat Completions, GPT 5.6 and later answer 400 to tools with their default
# reasoning. One a provider service declares only on other APIs is trusted where the gateway's
# listing adds Chat Completions, because the gateway adds that only when it translates the calls to
# the Responses API. Chat it serves natively is not trusted yet: there GPT 5.6 tools still fail.
# TODO: trust native Chat too once the gateway sends those tool calls through Responses in
# production (tests/failure_log/2026-12-30-antigravity-gpt-56-native-chat-tools.md).
_GPT_VERSION = re.compile(r"^gpt-(\d+)(?:[.-](\d{1,2})(?!\d))?")
_FIRST_GPT_WITHOUT_CHAT_TOOLS = (5, 6)
_NO_CHAT_TOOLS = {
    # Gateway gap, 400: "array types do not support maxItems", which Antigravity's tool schemas use.
    "gemma-3-": "it rejects the format of Antigravity's tools",
    # These accept the tools, but failed a small file-editing task three times out of three.
    "llama-4-": "it doesn't use Antigravity's tools correctly",
    "meta-llama-3-1-": "it doesn't use Antigravity's tools correctly",
}
_DOTTED_VERSION = re.compile(r"(?<=\d)-(?=\d)")
_MODEL_PATH = re.compile(r"^(?P<prefix>/ai-gateway/gemini/v1beta/models/)(?P<model>[^/:?]+)")


def _parse_version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def _version() -> str:
    # The installer's default directory may not be on PATH yet.
    return agent_version(resolve_binary() or SPEC["binary"])


def minimum_version_error() -> str | None:
    installed = _version()
    parsed = _parse_version(installed)
    if parsed is None or parsed >= MINIMUM_AGY_VERSION:
        return None
    return (
        f"Antigravity CLI {installed} is too old. ug requires Antigravity CLI "
        f"{'.'.join(map(str, MINIMUM_AGY_VERSION))} or newer for Enterprise Gateway mode. "
        "Update it with `agy update`."
    )


def install_binary() -> None:
    """Install the Antigravity CLI with Google's installer script (it isn't on npm)."""
    if sys.platform == "win32":
        raise RuntimeError("Antigravity CLI Enterprise Gateway mode supports macOS and Linux only.")
    bash = shutil.which("bash")
    if bash is None:
        raise RuntimeError(f"`bash` is required to install Antigravity CLI. {INSTALL_HINT}.")
    try:
        with urllib.request.urlopen(AGY_INSTALL_SCRIPT_URL, timeout=60) as response:
            script = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"Could not download the Antigravity CLI installer: {exc}") from exc
    with tempfile.TemporaryDirectory(prefix="ug-agy-install-") as tmp:
        script_path = Path(tmp) / "install.sh"
        script_path.write_bytes(script)
        subprocess_cross_os.run([bash, str(script_path)], check=True, timeout=300)


def resolve_binary() -> str | None:
    """`agy` on PATH, else the installer's default location (not on PATH until a new shell)."""
    found = shutil.which(AGY_BINARY)
    if found:
        return found
    default = Path.home() / ".local" / "bin" / AGY_BINARY
    return str(default) if default.is_file() and os.access(default, os.X_OK) else None


def agy_model_name(model: str) -> str:
    """The name Antigravity knows a Databricks Gemini endpoint by.

    ``system.ai.gemini-3-8-flash`` -> ``gemini-3.8-flash``; versions are dotted and the
    catalog/schema and ``databricks-`` prefixes dropped. Names that already look like
    Google's (a provider service's targets) come back unchanged.
    """
    name = bare_model_name(model) or model
    name = _DOTTED_VERSION.sub(".", name)
    return _PREVIEW_NAMES.get(name, name)


def uses_gemini_route(model: str) -> bool:
    """Whether Antigravity reaches ``model`` on the Gemini route rather than Chat Completions."""
    return "gemini-" in model


def _is_agent_model(model: str) -> bool:
    # Discovery leaves these out too, but state saved by an earlier ug may still list them.
    return uses_gemini_route(model) and is_agent_model(model)


def model_catalog(state: dict, provider: str | None = None) -> dict[str, str]:
    """``{antigravity_name: gateway_model}`` for this launch, in the order to offer them.

    Under a Model Provider Service the gateway model is the service's target, whose name
    Antigravity already knows (the persisted target leads). Otherwise it is each discovered
    Databricks Gemini endpoint; when two endpoints map to one name, the first (newest) wins.
    """
    if provider:
        model = persisted_provider_model(state)
        return {model: model} if model else {}
    catalog: dict[str, str] = {}
    for model in state.get("gemini_models") or []:
        if isinstance(model, str) and _is_agent_model(model):
            catalog.setdefault(agy_model_name(model), model)
    return catalog


def listed_models_state(entries: Iterable[ModelServiceEntry]) -> dict[str, list[str]]:
    """What discovery saves for the non-Gemini models: their advertised API types.

    The facts are saved rather than the verdict, so a refused model can be explained."""
    return {
        entry.id: list(entry.api_types)
        for entry in entries
        if not uses_gemini_route(entry.id) and is_agent_model(entry.id)
    }


def _gpt_tools_need_responses(model: str) -> bool:
    name = bare_model_name(model) or model
    gpt = _GPT_VERSION.match(name)
    return bool(gpt) and (int(gpt[1]), int(gpt[2] or 0)) >= _FIRST_GPT_WITHOUT_CHAT_TOOLS


def chat_tools_exclusion(model: str, *, translated_chat: bool = False) -> str | None:
    """Why ``model`` can't use Antigravity's tools over Chat Completions, whoever serves it.

    ``translated_chat`` is the gateway serving a provider's model on Chat Completions by
    translating it to another API, which carries GPT 5.6 and later's tool calls on Responses."""
    if not translated_chat and _gpt_tools_need_responses(model):
        return (
            "GPT 5.6 and later use tools only through the Responses API, "
            "which Antigravity CLI doesn't support"
        )
    name = bare_model_name(model) or model
    for prefix, reason in _NO_CHAT_TOOLS.items():
        if name.startswith(prefix):
            return reason
    return None


def chat_exclusion_reason(model: str, api_types: Iterable[str]) -> str | None:
    """Why Antigravity can't use a non-Gemini ``model``, or None when it can."""
    if reason := chat_tools_exclusion(model):
        return reason
    if API_MLFLOW_CHAT_COMPLETIONS not in api_types:
        return "it isn't served through Chat Completions"
    return None


def _listed_models(state: dict) -> dict[str, list[str]]:
    saved = state.get(LISTED_MODELS_STATE_KEY)
    if not isinstance(saved, dict):
        return {}
    return {model: types for model, types in saved.items() if isinstance(types, list)}


def chat_models(state: dict) -> list[str]:
    """The discovered non-Gemini models Antigravity can use, through Chat Completions."""
    return [
        model
        for model, api_types in _listed_models(state).items()
        if chat_exclusion_reason(model, api_types) is None
    ]


def _resolve_chat_model(requested: str, state: dict) -> str | None:
    """The non-Gemini model a `--model` value (Databricks id or bare name) selects.

    None when it names no discovered non-Gemini model; RuntimeError when it names one that
    Antigravity can't use. Names match exactly: `gpt-5-4-mini` is a model, not a `gpt-5-4` tier."""
    for model, api_types in _listed_models(state).items():
        if requested not in (model, bare_model_name(model)):
            continue
        reason = chat_exclusion_reason(model, api_types)
        if reason is not None:
            raise RuntimeError(
                f"Antigravity model '{requested}' is not configured: {reason}. "
                "Pick another model with `--model`."
            )
        return model
    return None


def default_model(state: dict) -> str | None:
    """The Databricks model `ug antigravity` starts on: the newest discovered Gemini model."""
    return next(iter(model_catalog(state).values()), None)


_PROVIDER_API_NAMES = {MESSAGES: "Anthropic Messages", RESPONSES: "OpenAI Responses"}


def provider_wire(service: dict, model: str) -> tuple[str | None, str | None]:
    """The wire protocol Antigravity calls ``model`` of provider ``service`` on, or None and why
    it can't use the model.

    The gateway passes provider requests through without translating them, so the model must be
    served on an API Antigravity speaks: Gemini on a Gemini Enterprise service, and otherwise Chat
    Completions, by the same rule the other agents' provider launches follow."""
    provider_type = service.get("provider_type") or ""
    if provider_type == GEMINI_ENTERPRISE_PROVIDER_TYPE:
        return WIRE_GENAI, None
    declared = (service.get("target_api_types") or {}).get(model) or ()
    gateway = (service.get(GATEWAY_TARGET_API_TYPES) or {}).get(model) or ()

    def on_chat(types) -> bool:
        return (
            bool(types) and model_api(model, types, provider_type=provider_type, groups=(CHAT,))[0]
        )

    # The gateway adds Chat Completions to a model the service declares only on other APIs by
    # translating to one of them. Chat on a model the service declares nothing for is the
    # provider's own, as is Chat the service declares.
    translated_chat = bool(declared) and not on_chat(declared) and on_chat(gateway)
    # A model the service, or the gateway's listing of it, puts on Chat Completions is called there
    # even when its name picks another API, as `provider_targets_for_tool` keeps it. One listed on
    # no API is left to its name. A GPT 5.6 or later is taken off the gateway's native Chat, whose
    # tool calls fail, so it is refused as it was before the listing was read.
    trust_gateway = translated_chat or not _gpt_tools_need_responses(model)
    listed_on_chat = on_chat(declared) or (trust_gateway and on_chat(gateway))
    if not listed_on_chat:
        api, reason = model_api(model, declared, provider_type=provider_type)
        if api is None:
            return None, reason
        if api != CHAT:
            return None, (
                f"its provider serves it on {_PROVIDER_API_NAMES[api]}, and Antigravity CLI "
                "speaks only Chat Completions and the Gemini API"
            )
    # The workspace's models follow the same rule: a model's limits with tools hold on any service.
    if reason := chat_tools_exclusion(model, translated_chat=translated_chat):
        return None, reason
    return WIRE_OPENAI, None


def provider_refusal(model: str, reason: str | None) -> str:
    """The error for a provider-service model Antigravity can't use; the one place that words it,
    so the configure and launch paths refuse a model alike."""
    why = reason or "it isn't a chat model"
    return (
        f"Antigravity model '{model}' is not configured: {why}. Pick another model with `--model`."
    )


def provider_launch_choices(
    state: dict, service: dict, provider: str, targets: list[str], explicit_model: str | None
) -> tuple[list[str], str | None, str | None]:
    """What a provider-service launch on ``service`` can pick from: the ``targets`` Antigravity
    can run, the model the last launch pinned if Antigravity can still run it, and the error
    refusing the launch, if any.

    Outside Gemini Enterprise, Antigravity can use only the models served on Chat Completions."""
    usable, error = _usable_provider_targets(service, provider, targets, explicit_model)
    persisted = persisted_provider_model(state)
    if persisted and provider_wire(service, persisted)[0] is None:
        persisted = None
    return usable, persisted, error


def _usable_provider_targets(
    service: dict, provider: str, targets: list[str], explicit_model: str | None
) -> tuple[list[str], str | None]:
    # An allow-all service serves models beyond its targets, so none of them being usable is no
    # error there.
    allow_all = bool(service.get("allow_all_targets"))
    refusals = {target: provider_wire(service, target)[1] for target in targets}
    usable = [target for target in targets if refusals[target] is None]
    if explicit_model:
        wire, reason = provider_wire(service, explicit_model)
        if wire is None and (explicit_model in targets or allow_all):
            return [], provider_refusal(explicit_model, reason)
    if targets and not usable and not allow_all:
        shown = [f"{target} ({why})" for target, why in list(refusals.items())[:3]]
        if len(refusals) > len(shown):
            shown.append(f"{len(refusals) - len(shown)} more")
        return [], (
            f"Model provider service '{provider}' has no models Antigravity CLI can use: "
            f"{'; '.join(shown)}."
        )
    return usable, None


def _provider_launch_wire(state: dict, provider: str, model: str | None) -> str:
    """The wire protocol for a provider-service launch on ``model``; RuntimeError if unusable.

    The launch looks the service up itself, with the agent's own token."""
    workspace = state["workspace"]
    service, error = resolve_provider_service(
        "antigravity", provider, workspace, launch_token(state, workspace)
    )
    if error or service is None:
        raise RuntimeError(error or f"Model provider service '{provider}' was not found.")
    if not model:
        # Only a Gemini Enterprise service serves the Gemini route, which needs no model here.
        if service.get("provider_type") == GEMINI_ENTERPRISE_PROVIDER_TYPE:
            return WIRE_GENAI
        raise RuntimeError(
            f"Model provider service '{provider}' needs a model for Antigravity CLI. "
            "Pick one with `--model`."
        )
    wire, reason = provider_wire(service, model)
    if wire is None:
        raise RuntimeError(provider_refusal(model, reason))
    return wire


def persisted_provider_model(state: dict) -> str | None:
    """The provider-service target the last provider configure or launch pinned, if any.

    Reusing it lets a bare ``ug antigravity`` relaunch run without re-passing ``--model``."""
    model = state.get(PROVIDER_MODEL_STATE_KEY)
    return model if isinstance(model, str) and model else None


def _resolve_launch_model(
    model: str, catalog: dict[str, str], other_models: Iterable[str] = ()
) -> str:
    """Map a `--model` value (Databricks id, Antigravity name, or a variant such as
    ``gemini-3.8-flash-high``) to the name Antigravity is launched with.

    ``other_models`` are listed as available too when ``model`` matches nothing."""
    if model in catalog:
        return model
    for agy_name, gateway_model in catalog.items():
        if model == gateway_model:
            return agy_name
    if _catalog_name(model, catalog) is not None:
        return model
    available = ", ".join([*catalog, *other_models]) or "none"
    raise RuntimeError(
        f"Antigravity model '{model}' is not configured. Available: {available}. "
        "Run `ug configure --agent antigravity` to rediscover models."
    )


def skills_config(existing: dict) -> dict:
    """``existing`` skills.json with ug's downloaded-skills directory declared once.

    Antigravity expands no ``~`` in these paths, so the entry is absolute."""
    config = dict(existing)
    entries = config.get("entries")
    entries = list(entries) if isinstance(entries, list) else []
    if not any(_is_ug_skills_entry(entry) for entry in entries):
        entries.append({"path": str(UG_AGENTS_SKILLS_DIR)})
    config["entries"] = entries
    return config


def _is_ug_skills_entry(entry: object) -> bool:
    return isinstance(entry, dict) and entry.get("path") == str(UG_AGENTS_SKILLS_DIR)


def revert_skills_config() -> bool:
    """Remove ug's entry from skills.json, keeping everything else the user has there.

    The file is deleted only when ug created it and nothing else was added since. Returns
    whether anything changed."""
    created = AGY_SKILLS_CREATED_MARKER.exists()
    AGY_SKILLS_CREATED_MARKER.unlink(missing_ok=True)
    existing = read_json_safe(AGY_SKILLS_CONFIG_PATH)
    entries = existing.get("entries")
    if not isinstance(entries, list) or not any(_is_ug_skills_entry(e) for e in entries):
        return False
    remaining = {
        **existing,
        "entries": [entry for entry in entries if not _is_ug_skills_entry(entry)],
    }
    if created and remaining == {"entries": []}:
        AGY_SKILLS_CONFIG_PATH.unlink(missing_ok=True)
    else:
        write_json_file(AGY_SKILLS_CONFIG_PATH, remaining)
    return True


def write_tool_config(
    state: dict,
    model: str | None,
    *,
    provider: str | None = None,
) -> dict:
    """Record the launch model and provider, and declare ug's skills directory to Antigravity.

    The gateway itself is configured per launch through environment variables, so no
    Antigravity settings file holds a URL or credential."""
    if not AGY_SKILLS_CONFIG_PATH.exists():
        write_text_file(AGY_SKILLS_CREATED_MARKER, "")
    write_json_file(AGY_SKILLS_CONFIG_PATH, skills_config(read_json_safe(AGY_SKILLS_CONFIG_PATH)))
    if provider:
        # Persist so a later bare `ug antigravity` keeps the routing header and target;
        # `--provider` on a launch overrides this saved choice.
        state = set_provider_service(state, "antigravity", provider)
        if model:
            state[PROVIDER_MODEL_STATE_KEY] = model
    state = mark_tool_managed(state, "antigravity", MANAGED_KEYS)
    save_state(state)
    return state


def configured_paths(state: dict) -> list[str]:
    return [str(AGY_SKILLS_CONFIG_PATH)]


def build_mcp_server_entry(argv: list[str]) -> dict:
    # The shape `agy mcp add <name> <command> <args...>` writes for a stdio server. ug registers
    # the `ug mcp-proxy ...` bridge here so the token is refreshed by the proxy.
    return {"command": argv[0], "args": list(argv[1:]), "disabled": False}


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to Antigravity's `mcpServers` in a single read-modify-write.
    Returns the names actually removed."""
    return apply_json_mcp_diff(
        AGY_MCP_CONFIG_PATH, "mcpServers", add, remove, backup_path=AGY_MCP_BACKUP_PATH
    )


def write_mcp_server_config(name: str, argv: list[str]) -> bool:
    """Register one stdio MCP server; True when an entry of that name was replaced."""
    servers = read_json_safe(AGY_MCP_CONFIG_PATH).get("mcpServers")
    replaced = isinstance(servers, dict) and name in servers
    write_user_mcp_servers({name: build_mcp_server_entry(argv)}, set())
    return replaced


def remove_mcp_server_config(name: str) -> bool:
    servers = read_json_safe(AGY_MCP_CONFIG_PATH).get("mcpServers")
    if not isinstance(servers, dict) or name not in servers:
        return False
    return bool(write_user_mcp_servers({}, {name}))


def rewrite_model_path(path: str, catalog: dict[str, str]) -> str:
    """Swap the Antigravity model name in a Gemini API path for its gateway model."""
    match = _MODEL_PATH.match(path)
    if match is None:
        return path
    model = catalog.get(unquote(match["model"]))
    if model is None:
        return path
    return f"{match['prefix']}{model}{path[match.end() :]}"


def _rejects_thinking_budget(path: str) -> bool:
    """Gemini 4 and later accept only ``thinkingLevel``: any ``thinkingBudget`` is a 400."""
    match = _MODEL_PATH.match(path)
    major = re.search(r"gemini-(\d+)", unquote(match["model"])) if match else None
    return major is not None and int(major[1]) >= 4


def rewrite_request_body(path: str, body: bytes) -> bytes:
    """Fix the thinking config Antigravity sends where the model rejects it.

    For Gemini 4 and later, drop ``thinkingBudget`` so the model uses its default thinking
    level. Otherwise drop ``includeThoughts`` when the thinking budget is zero: Antigravity
    sends ``{"includeThoughts": true, "thinkingBudget": 0}`` for models it treats as
    non-thinking, which Vertex rejects with a 400."""
    if not path.startswith(GEMINI_GATEWAY_PATH):
        return body
    try:
        payload = json.loads(body)
    except ValueError:
        return body
    config = payload.get("generationConfig") if isinstance(payload, dict) else None
    thinking = config.get("thinkingConfig") if isinstance(config, dict) else None
    if not isinstance(thinking, dict) or "thinkingBudget" not in thinking:
        return body
    if _rejects_thinking_budget(path):
        thinking.pop("thinkingBudget")
    elif thinking["thinkingBudget"] == 0 and "includeThoughts" in thinking:
        thinking.pop("includeThoughts")
    else:
        return body
    return json.dumps(payload).encode()


# `UG_HEADERS` can't set these: they carry the credential or the request's framing, and the proxy
# relays the response body undecoded.
_UNSENDABLE_UG_HEADERS = frozenset(
    {
        "authorization",
        "x-api-key",
        "proxy-authorization",
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "accept-encoding",
    }
)


def proxy_headers(provider: str | None) -> dict[str, str]:
    """Headers the proxy adds to every gateway request."""
    headers = {"User-Agent": ucode_user_agent(ug_version(), f"antigravity/{_version()}")}
    request_tags = request_tags_header_value()
    if request_tags:
        headers[AI_GATEWAY_REQUEST_TAGS_HEADER] = request_tags
    if provider:
        # A Model Provider Service routes by this header; the URL still names its target model.
        headers[MODEL_PROVIDER_SERVICE_HEADER] = provider
    return headers


def ug_headers_adder(
    added_headers: Mapping[str, str],
) -> Callable[[Message, bytes | None], Mapping[str, str]] | None:
    """The proxy's per-request hook for this launch's ``ug --header`` / ``UG_HEADERS``, never over
    Antigravity's request, ``added_headers`` or the credential; None without them."""
    return launch_headers_adder(_UNSENDABLE_UG_HEADERS | set(added_headers))


def build_runtime_env(
    proxy_url: str, session_secret: str, models: list[str], wire_protocol: str = WIRE_GENAI
) -> dict[str, str]:
    env = os.environ.copy()
    # The CA/header overrides target an organization's own gateway, not ug's loopback proxy.
    for key in ("AGY_LLM_GATEWAY_CA_CERT", "AGY_LLM_GATEWAY_HEADERS"):
        env.pop(key, None)
    env["AGY_LLM_GATEWAY_URL"] = proxy_url
    env["AGY_LLM_GATEWAY_API_KEY"] = session_secret
    env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] = wire_protocol
    env["AGY_LLM_GATEWAY_MODELS"] = ",".join(models)
    return env


def _token_provider(state: dict) -> Callable[[bool], str]:
    workspace = state["workspace"]
    return lambda force_refresh: launch_token(state, workspace, force_refresh=force_refresh)


def _log_proxy_failure(exc: BaseException) -> None:
    # Antigravity owns the terminal, so failures go to a file instead of stderr.
    try:
        AGY_PROXY_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with AGY_PROXY_LOG_PATH.open("a", encoding="utf-8") as log:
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
            # The terminal delivers Ctrl-C to Antigravity too; keep the proxy up until it exits.
            continue


def _is_subcommand(tool_args: list[str]) -> bool:
    return bool(tool_args) and tool_args[0] in _SUBCOMMANDS


def _catalog_name(model: str, catalog: Iterable[str]) -> str | None:
    """The catalog name ``model`` (a name or one of its tier variants) belongs to.

    Tiers are named after the model without its `-preview` suffix
    (`gemini-3.1-pro-low-thinking` is a tier of `gemini-3.1-pro-preview`)."""
    names = list(catalog)
    if model in names:
        return model
    # `gemini-3.5-flash-lite-high` belongs to `gemini-3.5-flash-lite`, not `gemini-3.5-flash`.
    matches = [
        (len(base), name)
        for name in names
        if model.startswith(f"{(base := name.removesuffix('-preview'))}-")
    ]
    return max(matches, default=(0, None))[1]


def _selection_id(binary: str, env: dict[str, str], model: str, catalog: Iterable[str] = ()) -> str:
    """The id `agy --model` accepts for ``model``, read from `agy models` in gateway mode.

    Antigravity selects models by its own ids, which add a thinking tier to some names
    (``gemini-3.1-pro-preview`` is selected as ``gemini-3.1-pro-low-thinking``). A model
    offered in several tiers is also selectable by its plain name, as is any unknown one.
    ``catalog`` holds the session's other model names, whose own ids are never this model's."""
    try:
        result = subprocess_cross_os.run(
            [binary, "models"], env=env, capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return model
    ids = [line.split("\t", 1)[0].strip() for line in (result.stdout or "").splitlines()]
    if model in ids:
        return model
    # Tiers are named after the model without its `-preview` suffix.
    base = model.removesuffix("-preview")
    # A longer name sharing the prefix (`gemini-3.5-flash-lite`) has its own ids and tiers.
    longer = [
        other_base
        for other in catalog
        if (other_base := other.removesuffix("-preview")).startswith(f"{base}-")
    ]
    tiers = [
        selection
        for selection in ids
        if selection.startswith(f"{base}-")
        and not any(selection == other or selection.startswith(f"{other}-") for other in longer)
    ]
    return tiers[0] if len(tiers) == 1 else model


def _with_model_arg(tool_args: list[str], model: str) -> list[str]:
    """``tool_args`` selecting ``model``: an existing ``--model`` is replaced, else one is added
    (flags precede any `--`)."""
    if has_explicit_model_arg(tool_args):
        return _replace_model_arg(tool_args, model)
    return ["--model", model, *tool_args]


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    provider = get_provider_service(state, "antigravity")
    requested = explicit_model_arg_value(tool_args) or options.user_pinned_model
    chat_model = _resolve_chat_model(requested, state) if requested and not provider else None
    others = [] if provider else chat_models(state)
    if chat_model:
        catalog = {model: model for model in others}
    else:
        catalog = model_catalog(state, provider)
    if not catalog and others:
        raise RuntimeError(
            "No Gemini model is available for Antigravity CLI to start on. "
            f"Pick another model with `--model`: {', '.join(others)}."
        )
    if not catalog:
        raise RuntimeError(
            "No Gemini model is available for Antigravity CLI on this workspace. "
            "Run `ug configure --agent antigravity` to rediscover models."
        )
    selected = chat_model
    if requested and selected is None:
        selected = _resolve_launch_model(requested, catalog, others)
    default = persisted_provider_model(state) if provider else default_model(state)
    start = chat_model or (_catalog_name(selected, catalog) if selected else None)
    if start is None and default:
        start = _catalog_name(_resolve_launch_model(default, catalog), catalog)
    models = list(dict.fromkeys([*([start] if start else []), *catalog]))
    binary = resolve_binary() or SPEC["binary"]
    if provider:
        wire_protocol = _provider_launch_wire(state, provider, start)
        gateway_path = (
            GEMINI_GATEWAY_PATH if wire_protocol == WIRE_GENAI else PROVIDER_CHAT_GATEWAY_PATH
        )
    else:
        wire_protocol = WIRE_OPENAI if chat_model else WIRE_GENAI
        gateway_path = CHAT_GATEWAY_PATH if chat_model else GEMINI_GATEWAY_PATH

    # Only Antigravity launches need the proxy (and its `httpx` import).
    from ucode import gateway_proxy

    workspace = state["workspace"]
    session_secret = secrets.token_urlsafe(32)
    added_headers = proxy_headers(provider)
    server, cache, client = gateway_proxy.start_gateway_auth_proxy(
        workspace,
        _token_provider(state),
        session_secret=session_secret,
        added_headers=added_headers,
        request_headers_adder=ug_headers_adder(added_headers),
        sign_in_hint=f"Run `databricks auth login --host {workspace}`, then restart `ug antigravity`.",
        on_refresh_failure=_log_proxy_failure,
        allowed_path_prefixes=(gateway_path,),
        path_rewriter=lambda path: rewrite_model_path(path, catalog),
        body_rewriter=rewrite_request_body,
        early_headers_after_s=early_headers_after_s(),
        early_keepalive_s=EARLY_KEEPALIVE_S,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        proxy_url = f"http://{LOOPBACK_HOST}:{port}{gateway_path.rstrip('/')}"
        env = build_runtime_env(proxy_url, session_secret, models, wire_protocol)
        launch_model = selected or start
        if launch_model and not _is_subcommand(tool_args):
            tool_args = _with_model_arg(
                tool_args, _selection_id(binary, env, launch_model, catalog)
            )
        metrics.agent_handoff()
        proc = subprocess_cross_os.popen([binary, *tool_args], env=env)
        returncode = _wait_for_exit(proc)
    finally:
        cache.stop()
        server.shutdown()
        server.server_close()
        client.close()
    raise SystemExit(returncode)


def _replace_model_arg(tool_args: list[str], model: str) -> list[str]:
    """``tool_args`` with the last ``--model`` value before ``--`` replaced by ``model``."""
    args = list(tool_args)
    last: int | None = None
    for index, arg in enumerate(args):
        if arg == "--":
            break
        if arg in {"--model", "-m"} and index + 1 < len(args):
            last = index + 1
        elif arg.startswith("--model="):
            last = index
    if last is None:
        return args
    args[last] = f"--model={model}" if args[last].startswith("--model=") else model
    return args


def validate_cmd(binary: str) -> list[str]:
    return [binary, "-p", "say hi in 5 words or less"]
