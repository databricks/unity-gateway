from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from collections.abc import Callable, Iterable, Mapping, MutableMapping
from contextlib import ExitStack, closing, contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NamedTuple, NoReturn, TextIO

import ucode.smart_routing.pricing as pricing
import ucode.smart_routing.savings as savings
from ucode import claude_answer_delivery, config_io, metrics
from ucode.codex_config import (
    codex_config_args,
    codex_managed_config_path,
    custom_catalog_models,
    custom_catalog_path,
    is_codex_app_server_launch,
    is_codex_exec_launch,
    managed_catalog_path,
    report_default_model,
    skip_codex_catalog_build,
)
from ucode.config_io import (
    APP_DIR,
    read_json_safe,
    write_json_file,
    write_text_file,
)
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    CLAUDE_SUMMARIES_FLAG,
    CLAUDE_SUMMARIES_ORIGINAL,
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
    ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    ISAAC_DEBUG_CHAT_ENABLED_ENV_VAR,
    LOOPBACK_HOST,
    ROUTER_POLICIES_VERSION_ENV_VAR,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR,
    SMART_ROUTER_USAGE_BASE_URL_ENV_VAR,
    SMART_ROUTING_CONFIG_KEYS,
    SMART_ROUTING_ENV_KEYS,
    UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR,
)
from ucode.custom_oauth import custom_oauth_cli_enabled, launch_token, state_cli_profile
from ucode.databricks import (
    AnthropicModelCatalog,
    build_auth_token_argv,
    custom_model_parts,
    fetch_endpoint_rates,
    list_anthropic_model_catalog,
    list_anthropic_models,
    maybe_add_gpt_1m_suffix,
)
from ucode.launcher import (
    exec_or_spawn,
    restore_inherited_summary_setting,
    spawn_and_wait,
    unwinds_ending_signals,
)
from ucode.managed_files import published_agent_config_used
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)
from ucode.skills import (
    SMART_ROUTER_ORCHESTRATOR_SKILL,
    SMART_ROUTER_SKILL,
    install_skill,
    uninstall_agent_skill,
)
from ucode.smart_routing import (
    claude_routing,
    claude_statusline,
    codex_first_prompt_util,
    codex_routing,
    codex_savings,
    codex_statusline,
    orchestrator,
    prompt_route,
    route_validation,
    routing,
    session_log,
)
from ucode.smart_routing.attachment_context import check_resolver_trust_once, routing_payload_within
from ucode.smart_routing.claude_hooks import (
    FIRST_PROMPT_SOCKET_ENV,
    ROUTE_SUBAGENT_MOD_EVENT,
    ROUTE_VALIDATION_MOD_EVENT,
    routing_hook_argv,
    sync_first_prompt_hook,
    sync_smart_routing_hooks,
)
from ucode.smart_routing.claude_launch_directory import (
    LAUNCH_DIRECTORY_PREFIX,
    persistent_launch_directory,
)
from ucode.smart_routing.codex_hooks import (
    codex_catalog_is_bundled,
    merge_pre_tool_use_hooks,
    routing_models,
)
from ucode.smart_routing.config import (
    CODEX_AUTO_VERSIONS,
    apply_config,
    apply_enabled_version,
    auto_mode_enabled,
    first_prompt_routing_enabled,
    progress_summary_revision_enabled,
    prompt_route_selected,
    resolve_environment,
    routed_effort_accepted,
    selected_version,
    spawn_failure_denial_enabled,
)
from ucode.smart_routing.deadline import commit
from ucode.smart_routing.session_env import (
    SESSION_CONTROLS_DIR_ENV_VAR,
    SESSION_CONTROLS_DIRECTORY,
    SESSION_ENV_VAR,
    SESSION_PYTHON_ENV_VAR,
    SessionFileWrites,
    codex_app_server_session_directory,
    effective_environment,
    mark_codex_app_server_session,
    prune_stale_codex_app_server_sessions,
    readable_environment,
    record_session_revision,
    recorded_session_revision,
    session_env_path,
    session_revision,
    start_session,
    validation_result_path,
)
from ucode.state import get_model_location
from ucode.ug_headers import ug_headers
from ucode.ui import print_note, print_warning, spinner
from ucode.workspace import (
    SELECTOR_HEADER_NAMES,
    split_workspace_key,
    state_workspace_key,
    workspace_headers,
    workspace_key,
)

LEGACY_STATE_KEY = "smart_routing_enabled"

CODEX_INTERPOSER_LOG = APP_DIR / "codex-v2-interposer.log"

# Native v2's default role hints assume direct tools even when code mode exposes them.
CODEX_V2_COLLABORATION_GUIDANCE = """Use collaboration tools through the interface in their tool definitions. When listed in the code executor's `tools` namespace, invoke their exact declared names through `functions.exec`. When exposed as direct tools, call them directly.

Use `spawn_agent` to create an agent, `followup_task` to start another turn on an existing agent, and `send_message` to send a message without starting a turn. The tool descriptions define valid task paths, history inheritance, model overrides, and concurrency limits. Full-history forks inherit the parent's model and effort. Set model or effort overrides only when the user, AGENTS.md, or skill instructions request them, and use `fork_turns="none"` with overrides.

All agents share the current working directory and filesystem; coordinate edits. Messages identify their sender and recipient. Child final answers are delivered to their parent. Use `wait_agent` when a result is needed and no independent work remains; prefer longer waits to repeated polling.
"""

CLAUDE_TARGET_MODEL = "system.ai.claude-sonnet-4-6[1m]"  # TODO(lilly): replace with smart router.
CLAUDE_PTY_LOG = APP_DIR / "claude-v2-pty.log"

APP_SERVER_READY_TIMEOUT_SECONDS = 30
# Bound the rate fetch required before the app-server's first orchestrator hook.
APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS = 8
PROCESS_SHUTDOWN_TIMEOUT_SECONDS = 5
OAUTH_TOKEN_ENV_VAR = "OAUTH_TOKEN"
# The TUI reads the interposer's session token from this variable, keeping it off argv.
CODEX_INTERPOSER_TOKEN_ENV_VAR = "UG_CODEX_INTERPOSER_TOKEN"
HEALTH_REQUEST_TIMEOUT_SECONDS = 1
HEALTH_POLL_INTERVAL_SECONDS = 0.25
CLAUDE_ROUTE_SELECTION_TIMEOUT_S = 20.0
# Time an accepted pick's audit row may take past the spawn budget, so a pick accepted just
# before the cutoff still writes its row; the row stays optional and never takes the pick back.
POST_DEADLINE_AUDIT_S = 0.5
CLAUDE_ROUTED_AGENT_PREFIX = "ucode-route-"
# Omnigent matches the "ug-smart-router" plugin name exactly; update Omnigent if it changes.
CLAUDE_ROUTING_PLUGIN_NAME = "ug-smart-router"
# Native plugin options for the savings mod, at the values Claude fills in for a launch that omits
# them: no pricer (the estimate is off).
CLAUDE_SAVINGS_OPTION_DEFAULTS: dict[str, str | int | list[str]] = {
    "savings_pricer": [],
    "savings_usage_dir": "",
    "savings_statusline_receipt": "",
    "savings_publication_ttl_ms": claude_statusline.PUBLICATION_TTL_MS,
}
CLAUDE_ROUTED_AGENT_PROMPT = (
    "Complete the delegated task exactly as requested. Follow the parent agent's instructions and "
    "return a concise report of your findings or changes."
)


class ClaudeRoutingSetupError(RuntimeError):
    """Routing setup failed before Claude started; the caller can launch Claude normally."""


def _prepare_smart_router_session(agent: str, *, directory: Path | None = None) -> Path:
    skills = [SMART_ROUTER_SKILL]
    if orchestrator.feature_enabled(agent=agent):
        skills.append(SMART_ROUTER_ORCHESTRATOR_SKILL)
    for skill in skills:
        try:
            install_skill(skill, agent, config_io.APP_DIR.parent)
        except (OSError, RuntimeError) as exc:
            print_warning(f"Could not install the {skill} skill: {exc}")
    return start_session(directory=directory)


def remove_smart_router_session_skills(agent: str) -> None:
    """Stop offering the session controls for a launch that has no smart routing."""
    for skill in (SMART_ROUTER_SKILL, SMART_ROUTER_ORCHESTRATOR_SKILL):
        try:
            uninstall_agent_skill(skill, agent, config_io.APP_DIR.parent)
        except (OSError, RuntimeError, ValueError) as exc:
            print_warning(f"Could not remove the {skill} skill: {exc}")


def model_picker_catalog(*, include_user: bool = True) -> AnthropicModelCatalog | None:
    """Read model-picker rows using the managed-settings then ucode-settings waterfall.

    A managed picker is authoritative for smart routing: its rows are the models the
    administrator exposed, so there is no need to query the gateway catalog first.
    """
    from ucode.agents.claude_auto import is_auto_model, model_available

    try:
        from ucode.agents.claude import (
            CLAUDE_SETTINGS_PATH,
            _managed_settings_path,
            claude_user_settings_path,
        )

        # Hierarchy: managed settings, CLI-supplied settings (ucode-settings.json), local user
        # settings, based on the modelPicker scope documented at https://code.claude.com/docs/en/settings-reference#modelpicker.
        paths = [_managed_settings_path(), CLAUDE_SETTINGS_PATH]
        if include_user:
            paths.append(claude_user_settings_path())
    except (ImportError, OSError):
        return None
    policy: dict = {}
    for path in paths:
        if path is None or not path.is_file():
            continue
        settings = read_json_safe(path)
        for key in ("availableModels", "deniedModels"):
            if key in settings:
                policy.setdefault(key, settings[key])
        picker_settings = settings.get("modelPicker")
        picker = picker_settings.get("options") if isinstance(picker_settings, dict) else None
        if not isinstance(picker, list):
            continue
        model_ids: list[str] = []
        labels: dict[str, str] = {}
        seen: set[str] = set()
        policy_filtered = False
        for row in picker:
            if not isinstance(row, dict) or not isinstance(row.get("model"), str):
                continue
            model_id = row["model"].strip()
            if not model_id or is_auto_model(model_id) or model_id in seen:
                continue
            if not model_available(model_id, policy):
                policy_filtered = True
                continue
            seen.add(model_id)
            model_ids.append(model_id)
            if isinstance(row.get("label"), str):
                labels[model_id] = row["label"]
        if not model_ids and not policy_filtered:
            continue
        # An authoritative picker with no permitted targets must fail closed,
        # not fall through to a lower-priority list or gateway discovery.
        return AnthropicModelCatalog(
            model_ids,
            labels,
            error_msg=None
            if model_ids
            else "No permitted models remain in Claude's configured picker",
        )
    return None


def smart_routing_enabled(
    env: MutableMapping[str, str] | None, *, default: bool, agent: str
) -> bool:
    source = resolve_environment(env, agent=agent)
    values = [
        source.get(var) for var in (ENABLE_SMART_ROUTING_ENV_VAR, ENABLE_SUBAGENT_ROUTING_ENV_VAR)
    ]
    if "1" in values:
        return True
    if "0" in values:
        return False
    return default


@dataclass(frozen=True)
class RoutingDescription:
    """The agents a launch would route, as `ug smart-router-describe` prints them."""

    # Bump on any incompatible change: launchers parse the printed JSON.
    schema: int = field(default=1, init=False)
    harnesses: tuple[str, ...]


def describe_routing(env: MutableMapping[str, str] | None = None) -> RoutingDescription:
    """The agents a launch with this environment would route.

    Depends only on the environment, so callers may cache it per ug version and routing env:
    a workspace's managed config and launch flags are not applied.
    """
    source = os.environ if env is None else env
    return RoutingDescription(
        harnesses=tuple(
            agent
            for agent in (AGENT_CLAUDE, AGENT_CODEX)
            if smart_routing_enabled(source, default=False, agent=agent)
        )
    )


def override_smart_routing(
    enabled: bool,
    env: MutableMapping[str, str] | None = None,
    *,
    agent: str,
) -> dict[str, str | None]:
    """Set an explicit launch-scoped routing choice and return the prior values."""
    if enabled:
        return apply_enabled_version(env, agent=agent)
    target = os.environ if env is None else env
    previous = {var: target.get(var) for var in SMART_ROUTING_CONFIG_KEYS}
    previous.update(apply_config(target, agent=agent))
    # The launch environment clears the config-key set, matching the mod's own
    # off write: the revision flag goes to "0" here too, while the session
    # controls' wholesale clear stays the nine session-visible keys.
    target.update(dict.fromkeys(SMART_ROUTING_CONFIG_KEYS, "0"))
    target.pop(ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR, None)
    return previous


def restore_smart_routing_env(
    previous: dict[str, str | None], env: MutableMapping[str, str] | None = None
) -> None:
    """Restore the env state captured when smart routing was enabled or disabled."""
    target = os.environ if env is None else env
    for var, value in previous.items():
        if value is None:
            target.pop(var, None)
        else:
            target[var] = value


def disable_smart_routing(
    env: MutableMapping[str, str] | None = None,
) -> dict[str, str | None]:
    """Temporarily remove the smart-routing env vars and return their prior values."""
    target = os.environ if env is None else env
    previous = {var: target.pop(var, None) for var in SMART_ROUTING_CONFIG_KEYS}
    if SMART_ROUTER_CONFIG_VERSION_ENV_VAR in target:
        previous[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = target.pop(
            SMART_ROUTER_CONFIG_VERSION_ENV_VAR
        )
    return previous


def _loopback_websocket_url(port: int) -> str:
    return f"ws://{LOOPBACK_HOST}:{port}"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((LOOPBACK_HOST, 0))
        return sock.getsockname()[1]


def _wait_for_app_server(port: int, timeout: float) -> bool:
    url = f"http://{LOOPBACK_HOST}:{port}/healthz"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(  # noqa: S310
                url, timeout=HEALTH_REQUEST_TIMEOUT_SECONDS
            ) as response:
                if response.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(HEALTH_POLL_INTERVAL_SECONDS)
    return False


def _switch_message(model: str, reason: str, effort: str | None = None) -> str:
    return routing.format_switch_message(model, reason, effort)


def format_routing_notice(model: str, reason: str | None, effort: str | None = None) -> str:
    return routing.format_switch_message(model, reason or "", effort)


def _canonical_claude_model_id(model: str) -> str:
    """Use the system.ai id when Anthropic discovery returns a legacy alias."""
    prefix = "databricks-claude-"
    if model.startswith(prefix):
        return f"system.ai.claude-{model[len(prefix) :]}"
    return model


def _canonical_claude_models(model_ids: list[str]) -> list[str]:
    return list(
        dict.fromkeys(
            _canonical_claude_model_id(model)
            for model in model_ids
            if isinstance(model, str) and model
        )
    )


def _unwrapped_claude_model_id(model: str) -> str:
    """Strip the Anthropic gateway wrapper, preserving the embedded model id."""
    return routing.unwrap_anthropic_gateway_model(model)


def _claude_model_overrides(model_ids: list[str]) -> dict[str, str]:
    overrides: dict[str, str] = {}
    prefix = "system.ai."
    for model in _canonical_claude_models(model_ids):
        if model.startswith(f"{prefix}claude-"):
            overrides[model[len(prefix) :]] = model
    return overrides


def _routed_claude_agent_slug(model: str) -> str:
    canonical = _canonical_claude_model_id(model)
    readable = canonical.rsplit("/", 1)[-1]
    for prefix in ("databricks-", "system.ai."):
        if readable.startswith(prefix):
            readable = readable[len(prefix) :]
            break
    safe = "".join(character if character.isalnum() else "-" for character in readable.lower())
    slug = "-".join(part for part in safe.split("-") if part)
    digest = hashlib.sha256(canonical.encode()).hexdigest()[:8]
    return f"{CLAUDE_ROUTED_AGENT_PREFIX}{slug[:36]}-{digest}"


def _routed_claude_agent_name(model: str) -> str:
    return f"{CLAUDE_ROUTING_PLUGIN_NAME}:{_routed_claude_agent_slug(model)}"


def _routed_claude_agent_definitions(model_ids: list[str]) -> dict[str, dict[str, str]]:
    return {
        _routed_claude_agent_name(model): {
            "description": f"Smart-routed coding agent using {model}",
            "prompt": CLAUDE_ROUTED_AGENT_PROMPT,
            "model": maybe_add_gpt_1m_suffix(model),
        }
        for model in _canonical_claude_models(model_ids)
    }


def _claude_mod_launch_options(
    env: Mapping[str, str] | None = None, *, config_version: str | None = None
) -> dict:
    launch_env = env if env is not None else os.environ
    source = resolve_environment(env, agent=AGENT_CLAUDE)
    version = selected_version(env) if config_version is None else config_version
    source[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] = (
        "1" if auto_mode_enabled({SMART_ROUTER_CONFIG_VERSION_ENV_VAR: version}) else "0"
    )
    isaac = shutil.which("isaac")
    return {
        **{key: source.get(key, "") for key in SMART_ROUTING_CONFIG_KEYS},
        SMART_ROUTER_USAGE_BASE_URL_ENV_VAR: source.get(SMART_ROUTER_USAGE_BASE_URL_ENV_VAR, ""),
        **({"routingRevision": version} if spawn_failure_denial_enabled(version) else {}),
        # Native plugin options cannot represent null; preserve absent versus empty values.
        "unset": [key for key in SMART_ROUTING_CONFIG_KEYS if key not in source],
        "routeCommand": [],
        "logsCommand": [],
        "orchestratorInstructions": (
            orchestrator.claude_agent_description(version)
            if orchestrator.enabled(source, agent=AGENT_CLAUDE)
            or (
                # Auto begins with routing off until the native picker resolves.
                source.get(ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR) == "1"
                and source.get(SESSION_ENV_VAR, "").strip()
                and Path(source[SESSION_ENV_VAR]).is_file()
                and orchestrator.feature_enabled(source, agent=AGENT_CLAUDE)
                and smart_routing_enabled(source, default=False, agent=AGENT_CLAUDE)
            )
            else ""
        ),
        # The native mod cannot read the transcript, so it reads this record the hooks keep.
        "installedSkillRecord": (
            str(orchestrator.installed_skill_record_path(session_env_path(source)))
            if source.get(SESSION_ENV_VAR, "").strip()
            else ""
        ),
        "isaacExecutable": str(Path(isaac).absolute()) if isaac else "",
        "isaacFeedbackDirectory": str(Path.home() / ".isaac" / "feedback"),
        "debugChatEnabled": "1" if launch_env.get(ISAAC_DEBUG_CHAT_ENABLED_ENV_VAR) == "1" else "",
        "startupValidation": "1" if route_validation.is_route_validation_enabled(source) else "",
    }


def _claude_savings_launch_options(
    usage_dir: Path, *, price_cache: Path, baseline_session_start: bool
) -> dict[str, str | int | list[str]]:
    """The pricer and durable session directory for the usage report."""
    options = dict(CLAUDE_SAVINGS_OPTION_DEFAULTS)
    options["savings_pricer"] = savings.pricer_argv(
        python=sys.executable,
        price_cache=price_cache,
        baseline_session_start=baseline_session_start,
    )
    options["savings_usage_dir"] = str(usage_dir)
    return options


# Claude settings env keys that name the main model a session may start on.
_MAIN_MODEL_ENV_KEYS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
)


def savings_model_service(model: str) -> str | None:
    """Resolve native model aliases to endpoint-rate service names."""
    name = _unwrapped_claude_model_id(model.strip()).removesuffix("[1m]")
    if re.match(r"(?:databricks-)?gpt-\d", name):
        return "system.ai." + pricing.model_key(name)
    if name.startswith("databricks-"):
        return "system.ai." + name.removeprefix("databricks-")
    if name.startswith("system.ai."):
        return name
    return name if custom_model_parts(name) else None


def _savings_model_services(models: list[str | None], settings: dict) -> list[str]:
    """The model sources a session's responses can be priced against.

    Covers the routable models plus the main model, which the baseline prices every token at and
    which can come from a pinned ``--model`` or Claude's default-model env rather than the
    catalog: hosted ``system.ai`` services, custom UC model services, and MPS sources, like the
    Codex launch path.
    """
    env = settings.get("env")
    env = env if isinstance(env, dict) else {}
    candidates = [*models, *(env.get(key) for key in _MAIN_MODEL_ENV_KEYS)]
    services: set[str] = set()
    for model in candidates:
        if not isinstance(model, str) or not model:
            continue
        if name := savings_model_service(model):
            services.add(name)
    return sorted(services)


class RefreshResult(Enum):
    """What a savings price refresh did."""

    WROTE = "wrote"
    API_FAILED = "api_failed"
    SKIPPED = "skipped"


def _refresh_savings_prices(
    workspace: str,
    token: str,
    model_services: list[str],
    price_cache: Path,
    file_writes: SessionFileWrites | None = None,
    *,
    request_timeout: float | None = None,
    on_answered: Callable[[], None] | None = None,
) -> RefreshResult:
    """Fetch this launch's per-token rates and cache them for the savings pricer.

    On failure unexpired cached rates remain usable; without them the estimate stays hidden.
    Returns API_FAILED when the rates API fails; SKIPPED covers no services,
    an exited launch, and a failed local write. ``on_answered`` runs as soon as
    the API answers, before the local write that may wait on a lock.
    """
    if not model_services:
        return RefreshResult.SKIPPED
    fetched = False
    try:
        rates_timeout = (
            request_timeout if request_timeout is not None else routing.REQUEST_TIMEOUT_S
        )
        rates, reason = (
            fetch_endpoint_rates(
                workspace,
                token,
                sorted(set(model_services)),
                timeout=rates_timeout,
            )
            if rates_timeout > 0
            else ([], "endpoint rates lookup timed out")
        )
        if reason is not None:
            metrics.failure(
                metrics.SAVINGS_PRICE_REFRESH_OPERATION,
                reason,
                continued_with_fallback=True,
                workspace=workspace,
            )
        fetched = reason is None
        if not fetched:
            return RefreshResult.API_FAILED
        if on_answered is not None:
            on_answered()
        sources = set(model_services)
        source_keys = {pricing.model_key(name) for name in sources}
        prices = {
            name: price
            for name, price in pricing.prices_from_endpoint_rates(rates).items()
            if pricing.model_key(name) in source_keys
        }
        # A late background response must not recreate an exited launch's directory.
        with (file_writes or SessionFileWrites()).publish() as active:
            if active:
                pricing.write_price_cache(
                    price_cache,
                    prices,
                    refreshed_models=sources,
                    create_parent=False,
                )
                return RefreshResult.WROTE
            return RefreshResult.SKIPPED
    except Exception as error:  # noqa: BLE001 - background failures must not surface in the TUI
        metrics.failure(
            metrics.SAVINGS_PRICE_REFRESH_OPERATION,
            error,
            continued_with_fallback=True,
            workspace=workspace,
        )
        # Only an API failure should stop later launches from waiting.
        return RefreshResult.SKIPPED if fetched else RefreshResult.API_FAILED


class LaunchPromptRoute(NamedTuple):
    """One launch shape's two prompt-route gates: the hook's route options and the rate wait."""

    route_options: bool
    rate_wait: bool


def _launch_prompt_route(
    agent: str, tool_args: list[str], launch_model: str | None
) -> LaunchPromptRoute:
    """Both prompt-route gates for this launch shape.

    A pinned root model or a headless run drops the revision's per-prompt route.
    A first-prompt hold keeps its hook route options and routes every prompt
    as hold presets always have, so a pin cannot drop that routing without
    changing every hold preset. The rate wait follows what the hook will route
    with: a per-prompt-route revision, or the legacy flag on a launch with no
    selector.
    """
    from ucode.agents.args import has_explicit_model_arg
    from ucode.cloud import codex_command

    if agent == AGENT_CLAUDE:
        # The agent view has no first-prompt hold to route.
        headless = claude_print_mode(tool_args) or claude_agent_view(tool_args)
        profile_pinned = False
        model_arg = has_explicit_model_arg(tool_args)
    else:
        app_server = is_codex_app_server_launch(tool_args)
        # An initial prompt, `resume` and `fork` still open the TUI.
        headless = codex_command(tool_args) in {"exec", "e", "review"}
        # App-server threads own their models, so server defaults and profiles
        # do not pin; a TUI launch's model flag, override or profile does.
        profile_pinned = not app_server and codex_model_pinned_by_args(tool_args)
        model_arg = not app_server and has_explicit_model_arg(tool_args)
    pinned = bool(headless or launch_model or profile_pinned or model_arg)
    # Before start_session, the controls file still belongs to the parent.
    # A pin keeps the launch hold but disables per-prompt routing.
    environment = resolve_environment(agent=agent)
    hook_environment = dict(environment)
    if pinned:
        # The legacy opt-in must not bypass a pinned or headless launch.
        environment[ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR] = "0"
    route_options = orchestrator.prompt_route_active(
        agent,
        environment=environment,
        revision="" if pinned else selected_version(),
    )
    rate_wait = route_options and prompt_route_selected(agent, selected_version(), hook_environment)
    return LaunchPromptRoute(route_options, rate_wait)


def codex_model_pinned_by_args(tool_args: list[str]) -> bool:
    """Whether Codex arguments pin the root model through config or a profile.

    One grammar with `_codex_config_model`: any model override that parser
    reads pins, plus `-p/--profile` and a `profile=` config override, whose
    machine config the launch shape cannot resolve here.
    """
    from ucode.agents.args import has_explicit_model_arg

    if has_explicit_model_arg(tool_args) or _codex_config_model(tool_args) is not None:
        return True
    args = iter(tool_args)
    for arg in args:
        if arg == "--":
            return False
        if arg in {"-c", "--config"}:
            override = next(args, "")
        elif arg.startswith("--config="):
            override = arg[len("--config=") :]
        elif arg.startswith("-c"):
            override = arg[2:].removeprefix("=")
        elif arg in {"-m", "--model"}:
            next(args, None)
            continue
        elif arg in {"-p", "--profile"} or arg.startswith(("--profile=", "-p")):
            return True
        else:
            continue
        if override.partition("=")[0].strip() == "profile":
            return True
    return False


@dataclass(frozen=True)
class LaunchPricePlan:
    """A launch's price-refresh wait and the workspace cache its refresh warms."""

    join_timeout: float | None = None
    persistent_cache: Path | None = None


def _prepare_launch_price_refresh(
    agent: str,
    workspace: str,
    services: Iterable[str],
    price_cache: Path,
    *,
    prompt_route_launch: bool,
) -> LaunchPricePlan:
    """Seed a per-prompt-routed launch's cache and plan its price refresh.

    A launch without the per-prompt route neither waits nor warms the
    workspace cache. With it, the workspace's fresh rates are seeded into the
    launch's cache (each entry keeping its own fetch time), and the launch
    waits, bounded like the app-server launch, only when the seeded cache
    still lacks a rate the session needs and the rates API has not failed
    recently.
    """
    if not prompt_route_launch:
        return LaunchPricePlan()
    persistent = pricing.price_cache_path(APP_DIR / "price-cache", workspace)
    pricing.copy_fresh_price_entries(persistent, price_cache)
    needed = {key for service in services if (key := pricing.model_key(service))}
    # Priced and explicitly unpriced keys both satisfy the wait, as for the
    # app-server launch, so a session with one unpriced model does not wait.
    cached = pricing.read_price_cache_keys(price_cache)
    if (needed and needed <= cached) or _refresh_failed_recently(persistent):
        return LaunchPricePlan(persistent_cache=persistent)
    return LaunchPricePlan(APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS, persistent)


_PRICE_REFRESH_FAILURE_SKIP_S = 10 * 60


def _refresh_failed_recently(persistent: Path) -> bool:
    """The rates API failed recently, so the bounded wait would just stall.

    A stamp beside the cache records the last failure; a launch within ten
    minutes of it skips the wait, so a failing rates API does not add its
    bound to every launch.
    """
    try:
        # A future stamp (clock skew) must not suppress the wait.
        age = time.time() - _refresh_failed_stamp(persistent).stat().st_mtime
        return 0 <= age < _PRICE_REFRESH_FAILURE_SKIP_S
    except OSError:
        return False


def _refresh_failed_stamp(persistent: Path) -> Path:
    return persistent.with_suffix(".refresh-failed")


def _mark_refresh_failed(persistent: Path) -> None:
    with suppress(OSError):
        persistent.parent.mkdir(parents=True, exist_ok=True)
        _refresh_failed_stamp(persistent).touch()


def _clear_refresh_failed(persistent: Path) -> None:
    with suppress(OSError):
        _refresh_failed_stamp(persistent).unlink(missing_ok=True)


def _start_savings_price_refresh(
    workspace: str,
    token: str,
    model_services: list[str],
    price_cache: Path,
    file_writes: SessionFileWrites | None = None,
    join_timeout: float | None = None,
    persistent_cache: Path | None = None,
) -> None:
    """Refresh prices off the launch path so a slow rates API never delays agent startup.

    A per-prompt-route launch passes ``join_timeout``: its first turn routes
    against the workspace's rates, so that launch waits for them (bounded) the
    way the app-server launch does. Passing ``persistent_cache`` makes the
    refresh warm that cache too, so the next launch of the same workspace seeds
    from it instead of waiting again. The background rates request keeps its own timeout
    and can finish after the join.
    """
    # Serializes the stamp writes of the refresh and of a deadline that expires
    # mid-refresh, so a refresh whose API already answered is never stamped.
    stamp_lock = threading.Lock()
    answered = threading.Event()
    try:

        def mark_answered():
            # The rates API answered, so later launches may wait again.
            with stamp_lock:
                answered.set()
                if persistent_cache is not None:
                    _clear_refresh_failed(persistent_cache)

        def refresh():
            refreshed = _refresh_savings_prices(
                workspace,
                token,
                model_services,
                price_cache,
                file_writes,
                on_answered=mark_answered,
            )
            if persistent_cache is not None and refreshed is RefreshResult.API_FAILED:
                # A recent failure means the next launch skips the wait.
                _mark_refresh_failed(persistent_cache)
            if persistent_cache is not None and refreshed is not RefreshResult.SKIPPED:
                # Later launches of this workspace start warm: copy this
                # session's fresh rates under the cache's own lock, keeping
                # each entry's own fetch time.
                with suppress(OSError, RuntimeError, ValueError):
                    pricing.copy_fresh_price_entries(price_cache, persistent_cache)

        refresh_thread = threading.Thread(
            target=refresh,
            name="ug-savings-prices",
            daemon=True,
        )
        refresh_thread.start()
        if join_timeout is not None:
            # A slow rates API may still be mid-response when this bound expires;
            # that turn answers with the standing context until the next refresh.
            waited = time.monotonic()
            with spinner("Loading model prices for routing"):
                refresh_thread.join(join_timeout)
            if persistent_cache is not None and refresh_thread.is_alive():
                # The launch may exec before the refresh finishes, so stamp now
                # unless the API already answered; a refresh that still
                # completes clears the stamp.
                with stamp_lock:
                    if not answered.is_set():
                        _mark_refresh_failed(persistent_cache)
            metrics.record(
                metrics.SAVINGS_PRICE_REFRESH_DURATION_MS,
                round((time.monotonic() - waited) * 1000, 1),
                workspace=workspace,
                deadline_reached=refresh_thread.is_alive(),
            )
    except Exception as error:  # noqa: BLE001 - optional prices must not block agent launch
        metrics.failure(
            metrics.SAVINGS_PRICE_REFRESH_OPERATION,
            error,
            continued_with_fallback=True,
            workspace=workspace,
        )


@contextmanager
def _codex_session_files(controls: Path, file_writes: SessionFileWrites):
    """Retire session writers before removing launch controls and temporary catalogs.

    Durable usage is stored elsewhere.
    """
    try:
        yield
    finally:
        file_writes.close()
        shutil.rmtree(controls.parent, ignore_errors=True)


@contextmanager
def _codex_savings_launch(
    state: dict,
    controls: Path,
    token: str,
    models: list[str],
    *,
    interactive: bool,
    file_writes: SessionFileWrites,
    prompt_route_launch: bool,
):
    """Prepare rates for orchestration and native savings accounting.

    The caller passes the launch's rate-wait gate verdict.
    """
    orchestration_enabled = orchestrator.feature_enabled(agent=AGENT_CODEX)
    if not interactive and not orchestration_enabled:
        yield
        return
    workspace = state_workspace_key(state) or state["workspace"]
    price_cache = pricing.price_cache_path(
        controls.parent if interactive else APP_DIR / "price-cache", workspace
    )
    prepared: threading.Thread | None = None
    try:
        if not interactive:
            price_cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if interactive:
            (controls.parent / "savings-spawns").mkdir(exist_ok=True)
            config_io.atomic_write_json(
                codex_savings.config_path(controls),
                {
                    "usage_directory": str(
                        savings.usage_directory(APP_DIR, workspace, agent=AGENT_CODEX)
                    ),
                    "price_cache": str(price_cache),
                    "first_prompt": first_prompt_routing_enabled(agent=AGENT_CODEX),
                },
                create_parent=False,
            )
        services = list(
            dict.fromkeys(service for model in models if (service := savings_model_service(model)))
        )
        if interactive:
            # A prompt-route session prices its first turn, so it waits for missing rates.
            codex_plan = _prepare_launch_price_refresh(
                AGENT_CODEX,
                workspace,
                services,
                price_cache,
                prompt_route_launch=prompt_route_launch,
            )
            _start_savings_price_refresh(
                workspace,
                token,
                services,
                price_cache,
                file_writes=file_writes,
                join_timeout=codex_plan.join_timeout,
                persistent_cache=codex_plan.persistent_cache,
            )
        else:
            # The first app-server hook needs prices cached before the client can submit a
            # prompt, and a POSIX launch execs this process away, so the fetch cannot
            # outlive startup: refresh only what the fresh cache lacks, bounded in time.
            cached = pricing.read_price_cache_keys(price_cache)
            missing = [service for service in services if pricing.model_key(service) not in cached]
            if missing:
                prepared = threading.Thread(
                    target=_refresh_savings_prices,
                    args=(workspace, token, missing, price_cache),
                    kwargs={
                        "file_writes": file_writes,
                        "request_timeout": APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS,
                    },
                    name="ug-app-server-prices",
                    daemon=True,
                )
                prepared.start()
                # A slow rates API may still be mid-response when this bound expires; that
                # session routes without those prices until the next launch refreshes them.
                prepared.join(APP_SERVER_PRICE_REFRESH_TIMEOUT_SECONDS)
    except (OSError, RuntimeError, ValueError) as exc:
        metrics.failure(
            metrics.SAVINGS_SETUP_OPERATION,
            exc,
            continued_with_fallback=True,
            workspace=workspace,
        )
    yield prepared


def _claude_mod_launch_args(options: Mapping[str, object]) -> list[str]:
    # Replayed prompt snapshots bypass tool.describe, even after cache invalidation.
    return ["--system-prompt-snapshot", "off"] if options.get("orchestratorInstructions") else []


def _write_routed_claude_plugin(plugin_dir: Path, model_ids: list[str] | None = None) -> None:
    """Write the native routing mod and roles; model IDs support legacy hook agents."""
    mods = Path(__file__).parents[1] / "agents" / "claude_mods"
    write_json_file(
        plugin_dir / ".claude-plugin" / "plugin.json",
        {
            "name": CLAUDE_ROUTING_PLUGIN_NAME,
            "version": "1.0.0",
            "description": "Launch-scoped agents for Unity Gateway smart routing.",
            "author": {"name": "Databricks"},
            "userConfig": {
                "routingRevision": {
                    "type": "string",
                    "default": "",
                    "title": "Routing revision",
                    "description": "Set by ucode at launch; not user configurable.",
                },
                "autoPicker": {
                    "type": "string",
                    "default": "",
                    "title": "Auto model picker",
                    "description": "Launch catalog for the native Auto and main-model controls",
                },
                "orchestratorInstructions": {
                    "type": "string",
                    "default": "",
                    "title": "Orchestrator delegation instructions",
                    "description": "Agent tool guidance for an eligible orchestration launch",
                },
                "installedSkillRecord": {
                    "type": "string",
                    "default": "",
                    "title": "Installed skill record",
                    "description": "Sidecar path where the routing hooks record an installed skill",
                },
                "isaacExecutable": {
                    "type": "string",
                    "default": "",
                    "title": "Isaac executable",
                    "description": "Isaac CLI resolved at launch for feedback submission",
                },
                "isaacFeedbackDirectory": {
                    "type": "string",
                    "default": "",
                    "title": "Isaac feedback directory",
                    "description": "Absolute directory for locally captured feedback",
                },
                "startupValidation": {
                    "type": "string",
                    "default": "",
                    "title": "Startup route validation",
                    "description": "1 when ug runs the startup routes:validate check",
                },
                "debugChatEnabled": {
                    "type": "string",
                    "default": "",
                    "title": "Smart Router diagnostic preview",
                    "description": "1 to enable the independent diagnostic chat with automatic Isaac feedback",
                },
                "debugInstructions": {
                    "type": "string",
                    "default": (mods / "smart-router-debug.md").read_text(encoding="utf-8"),
                    "title": "Smart Router investigation guide",
                    "description": "Local evidence and answer guidance for the diagnostic chat",
                },
                "validateCommand": {
                    "type": "string",
                    "multiple": True,
                    "default": [],
                    "title": "Route validator",
                    "description": "CLI argument list for the routes:validate check on toggle",
                },
                "routeCommand": {
                    "type": "string",
                    "multiple": True,
                    "default": [],
                    "title": "Subagent router",
                    "description": "CLI argument list for a subagent routing decision",
                },
                "logsCommand": {
                    "type": "string",
                    "multiple": True,
                    "default": [],
                    "title": "Smart Router logs reader",
                    "description": "CLI argument list for reading session routing logs",
                },
                SMART_ROUTER_USAGE_BASE_URL_ENV_VAR: {
                    "type": "string",
                    "default": "",
                    "title": "Smart Router usage URL",
                    "description": "Optional application base URL returned by /smart-router usage",
                },
                **{
                    key: {"type": "string", "title": key, "description": "Original routing flag"}
                    for key in SMART_ROUTING_CONFIG_KEYS
                },
                "unset": {
                    "type": "string",
                    "multiple": True,
                    "default": [],
                    "title": "Absent flags",
                    "description": "Flags absent at launch",
                },
                "savings_pricer": {
                    "type": "string",
                    "multiple": True,
                    "default": CLAUDE_SAVINGS_OPTION_DEFAULTS["savings_pricer"],
                    "title": "Savings pricer",
                    "description": "Command that prices the session's token sums",
                },
                "savings_usage_dir": {
                    "type": "string",
                    "default": CLAUDE_SAVINGS_OPTION_DEFAULTS["savings_usage_dir"],
                    "title": "Savings usage directory",
                    "description": "Workspace directory for durable native-session token sums",
                },
                "savings_statusline_receipt": {
                    "type": "string",
                    "default": CLAUDE_SAVINGS_OPTION_DEFAULTS["savings_statusline_receipt"],
                    "title": "Savings status-line receipt",
                    "description": "Launch-local acknowledgement from a compatible status line",
                },
                "savings_publication_ttl_ms": {
                    "type": "number",
                    "default": CLAUDE_SAVINGS_OPTION_DEFAULTS["savings_publication_ttl_ms"],
                    "title": "Savings publication lifetime",
                    "description": "Maximum estimate age accepted by the status-line reader, in milliseconds",
                },
            },
        },
    )
    for name, definition in _routed_claude_agent_definitions(model_ids or []).items():
        slug = name.partition(":")[2]
        write_text_file(
            plugin_dir / "agents" / f"{slug}.md",
            "\n".join(
                [
                    "---",
                    f"name: {json.dumps(slug)}",
                    f"description: {json.dumps(definition['description'])}",
                    f"model: {json.dumps(definition['model'])}",
                    "---",
                    "",
                    definition["prompt"],
                    "",
                ]
            ),
        )
    orchestrator.add_claude_agents(plugin_dir)
    # These are imported by the entry point, so they ship beside it rather than as modules.
    for name in (
        "register.ts",
        "usage.ts",
        "background-wait.ts",
        "auto-model.ts",
        "constants.ts",
        "extra-body.ts",
        "isaac-cli-errors.ts",
        "isaac-feedback.ts",
        "smart-router-debug.ts",
        "routing-state.ts",
        "routing-logs.ts",
        "smart-routing-status.ts",
        "subagent-routing.ts",
        "subagent-statusline.py",
    ):
        write_text_file(plugin_dir / "hooks" / name, (mods / name).read_text(encoding="utf-8"))
    write_json_file(plugin_dir / "hooks" / "hooks.json", {"modules": ["./register.ts"]})
    write_json_file(
        plugin_dir / "settings.json",
        {
            "subagentStatusLine": {
                "type": "command",
                "command": subprocess_cross_os.shell_command(
                    [sys.executable, str(plugin_dir / "hooks" / "subagent-statusline.py")]
                ),
            }
        },
    )


def claude_route_options(model_ids: list[str]) -> list[tuple[str, str]]:
    return routing.route_options_for(
        routing.capped_route_models(_canonical_claude_models(model_ids)), "claude"
    )


def request_claude_routing_decision(
    workspace: str,
    token: str,
    prompt: str,
    model_ids: list[str],
    provider: str | None = None,
    attribution_headers: Mapping[str, str] | None = None,
    policy_version: str | None = None,
    latest_user_instruction: str | None = None,
    attachment_context: dict | None = None,
    accept_subagent_effort: bool = False,
    timeout: float = CLAUDE_ROUTE_SELECTION_TIMEOUT_S,
) -> tuple[routing.RoutingDecision | None, str | None]:
    route_options = claude_route_options(model_ids)
    if not route_options:
        return None, "Anthropic models endpoint returned no Claude models"
    if attribution_headers is None:
        attribution_headers = routing.attribution_headers("claude")
    # Routed effort is revision-scoped: a spawn whose agent accepts an effort
    # level carries it on a revision that enables it (a routed session only).
    # The launch writes the revision record before its first prompt routes,
    # and a session's explicit effort off beats the revision either way.
    accept_effort = accept_subagent_effort and routed_effort_accepted(
        session_revision(), effective_environment(agent=AGENT_CLAUDE)
    )
    return routing.select_route(
        workspace,
        token,
        prompt,
        route_options,
        **({"accept_reasoning_effort": True} if accept_effort else {}),
        router_name=routing.configured_router_name(),
        provider=provider,
        timeout=timeout,
        attribution_headers=attribution_headers,
        policy_version=policy_version,
        latest_user_instruction=latest_user_instruction,
        attachment_context=attachment_context,
    )


def _route_claude_prompt(
    state: dict,
    token: str,
    prompt: str,
    model_ids: list[str] | None = None,
    *,
    session_id: str | None = None,
    deadline: float | None = None,
) -> routing.RoutingDecision:
    workspace = state.get("workspace")
    if not isinstance(workspace, str):
        raise RuntimeError("workspace metadata is unavailable")

    if model_ids is None:
        model_ids, discovery_error = list_anthropic_models(workspace, token)
        if not model_ids:
            raise RuntimeError(
                discovery_error or "Anthropic models endpoint returned no Claude models"
            )
    # The PTY launch passes the held prompt's session id; a headless first prompt
    # runs before a Claude session exists and passes None.
    selection_timeout = CLAUDE_ROUTE_SELECTION_TIMEOUT_S
    if deadline is not None:
        selection_timeout = min(selection_timeout, deadline - time.monotonic())
    if selection_timeout <= 0:
        raise RuntimeError("first-prompt routing deadline expired")
    attachments, selection_timeout = routing_payload_within(
        selection_timeout,
        prompt,
        session_id,
        agent=AGENT_CLAUDE,
    )
    if deadline is not None:
        selection_timeout = min(selection_timeout, deadline - time.monotonic())
    if selection_timeout <= 0:
        raise RuntimeError("first-prompt routing deadline expired")
    decision, error = request_claude_routing_decision(
        workspace,
        token,
        prompt,
        model_ids,
        state.get("_claude_launch_provider"),
        # The first prompt is the human's latest message; subagent spawns read the transcript.
        policy_version=routing.configured_policy_version(),
        latest_user_instruction=prompt,
        attachment_context=attachments,
        timeout=selection_timeout,
    )
    if decision is None:
        raise RuntimeError(error or "router returned no Claude model selection")
    return decision


def _route_print_mode_prompt(
    state: dict,
    token: str,
    prompt: str,
    catalog: AnthropicModelCatalog,
    model_name: Callable[[str], str],
) -> str | None:
    """Pick a model for a headless prompt; None keeps Claude's default if the router fails."""
    deadline = time.monotonic() + prompt_route.CLAUDE_PROMPT_ROUTE_BUDGET_S
    try:
        decision = prompt_route.run_with_deadline(
            lambda: _route_claude_prompt(
                state, token, prompt, catalog.model_ids, deadline=deadline
            ),
            deadline,
            message="Claude prompt routing timed out at its deadline",
        )
    except RuntimeError as exc:
        logging.getLogger(__name__).debug(
            "Smart routing couldn't pick a model (%s); using Claude's default", exc
        )
        return None
    if decision is None:
        return None
    display = decision.canonical_model or catalog.model_id_to_display_name.get(
        decision.model, decision.model
    )
    print_note(format_routing_notice(display, decision.rationale))
    return model_name(_unwrapped_claude_model_id(decision.model))


def validate_claude_model_list(
    *,
    workspace: str,
    token: str,
    available_models: list[str],
    provider: str | None = None,
) -> dict:
    """Return the toggle's route validation verdict, which keeps routing off when disabled."""
    return route_validation.validate(
        workspace,
        token,
        claude_route_options(available_models),
        router_name=routing.configured_router_name(),
        provider=provider,
    )


EMPTY_CATALOG_SKIP = "empty_catalog"


_DISCARDED_MARKER = "(discarded: past spawn budget)"
_UNRECORDABLE_MARKER = "(denied: pick could not be recorded without a tool_use_id)"
_NO_ANSWER_MARKER = "(discarded: no router answer within the spawn budget)"
_NO_PICK_MARKER = "(denied: router returned no usable pick)"
HOOK_NO_HOST_MARKER = "(denied: routing hook had no workspace host)"
HOOK_ROUTING_OFF_MARKER = "(denied: routing hook found routing off)"
HOOK_NO_TOKEN_MARKER = "(denied: routing hook had no router token)"


def audit_guarded_hook_skip(event: str, payload: dict, marker: str) -> None:
    """Record why the hook printed nothing for a guarded mod spawn, which the mod then denies.

    Best effort: the hook's output and the mod's deny never depend on this write.
    """
    if event != ROUTE_SUBAGENT_MOD_EVENT or payload.get("_guarded") is not True:
        return
    try:
        # A skipped call has no routed task. Keep unvalidated tool input out of the log.
        ids = {
            k: payload[k] for k in ("session_id", "tool_use_id") if isinstance(payload.get(k), str)
        }
        session_log.append_decision(
            AGENT_CLAUDE,
            ids,
            "",
            routing.UnselectedRoutingDecision(rationale=marker),
            None,
            routing_ms=0,
        )
    except Exception:
        logging.getLogger(__name__).debug("Could not record a guarded spawn denial", exc_info=True)


def _marked(marker: str, rationale: str) -> str:
    return f"{marker} {rationale}" if rationale else marker


def _refusal(reason: str, hook_output: bool, *, gated: bool = False) -> dict:
    """A deny for the hook or mod. ``gated`` marks a fail-closed denial the mod must verify."""
    if hook_output:
        return orchestrator.deny_output(reason)
    return {"deny": reason, "fail_closed": True} if gated else {"deny": reason}


def _nested_spawn_refusal(payload: dict, *, hook_output: bool) -> dict | None:
    if (
        payload.get("agent_id")
        and claude_routing.is_spawn_agent_tool(payload.get("tool_name"))
        and orchestrator.orchestrating(AGENT_CLAUDE)
        and not orchestrator.caller_agents_active(payload)
    ):
        return _refusal(orchestrator.NESTED_SPAWN_DENIAL, hook_output)
    return None


def _nested_fork_or_resume(payload: dict) -> bool:
    return bool(payload.get("agent_id")) and _fork_or_resume(payload)


def _fork_or_resume(payload: dict) -> bool:
    tool_input = payload.get("tool_input")
    return bool(
        claude_routing.is_spawn_agent_tool(payload.get("tool_name"))
        and isinstance(tool_input, dict)
        and (
            tool_input.get("fork") is True
            or tool_input.get("subagentType") == "fork"
            or tool_input.get("subagent_type") == "fork"
            or (isinstance(resume := tool_input.get("resume"), str) and bool(resume))
        )
    )


def installed_skill_refusal(payload: dict, *, hook_output: bool) -> dict | None:
    """Return a refusal or {} for a child fork/resume pass-through before token lookup."""
    refusal = _nested_spawn_refusal(payload, hook_output=hook_output)
    if refusal is not None:
        if not hook_output:
            note_mod_attempt(payload)
        return refusal
    if _denied_by_installed_skill(payload):
        return _refusal(orchestrator.INSTALLED_SKILL_SPAWN_DENIAL, hook_output)
    if _nested_fork_or_resume(payload):
        if not hook_output:
            note_mod_attempt(payload)
        return {}
    return None


def _denied_by_installed_skill(payload: dict) -> bool:
    """Whether a spawn names a UG routed agent while an installed skill directs the session."""
    if not claude_routing.is_spawn_agent_tool(payload.get("tool_name")):
        return False
    # With the orchestrator on, each spawn refreshes the record, so the native description
    # follows a skill invoked earlier; only the UG-role check below decides the refusal.
    # Only an orchestrated session has its delegation superseded; routing alone keeps its spawns.
    installed = orchestrator.enabled(agent=AGENT_CLAUDE) and orchestrator.installed_skill_active(
        payload
    )
    tool_input = payload.get("tool_input")
    subagent = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
    routed = isinstance(subagent, str) and subagent.startswith(f"{CLAUDE_ROUTING_PLUGIN_NAME}:")
    return installed and routed


def note_mod_attempt(payload: dict) -> None:
    """Mark that the native mod handled this call, so a retained legacy hook skips it.

    Only an explicit False (the mod verified no legacy hook) skips the dedupe marker; a
    missing flag cannot vouch, so the marker is written. The marker must not depend on the
    orchestrator feature: routing stays on with the orchestrator off, and a legacy hook would
    then route the spawn twice.
    """
    if payload.get("_legacy_hook_registered") is not False:
        orchestrator.note_mod_route(payload)


def route_claude_subagent(
    payload: dict,
    *,
    workspace: str,
    token: str,
    available_models: list[str],
    provider: str | None = None,
    audit_decision: bool = False,
    hook_output: bool = False,
    deadline: float | None = None,
) -> dict | None:
    """Route one spawn through the shared client. ``deadline`` is the spawn's absolute
    routing deadline; the hook passes the one it started before fetching ``token``."""
    if deadline is None:
        deadline = time.monotonic() + routing.SPAWN_ROUTE_BUDGET_S
    with orchestrator.spawn_state_cache():
        return _route_claude_subagent(
            payload,
            workspace=workspace,
            token=token,
            available_models=available_models,
            provider=provider,
            audit_decision=audit_decision,
            hook_output=hook_output,
            deadline=deadline,
        )


def _gate_still_on(deadline: float) -> bool:
    """One strict controls read within the spawn budget; a read that misses it leaves the gate off."""
    controls = routing.run_within(deadline, lambda: readable_environment(agent=AGENT_CLAUDE))
    return controls is not None and smart_routing_enabled(
        controls, default=False, agent=AGENT_CLAUDE
    )


def _gate_exempt(payload: dict, *, hook_output: bool) -> bool:
    """Spawns the fail-closed gate never covers: forks and resumes, a mod spawn without its start
    clock, and a spawn the mod opted out of. These never read the revision or the controls."""
    return (
        _fork_or_resume(payload)
        or (not hook_output and payload.get("_routing_cutoff_epoch_ms") is None)
        or payload.get("_guarded") is False
    )


class _SpawnGate(Enum):
    OFF = 0
    CONTROLS_ON = 1
    MOD_VERIFIED = 2

    @property
    def active(self) -> bool:
        return self is not _SpawnGate.OFF


def _route_claude_subagent(
    payload: dict,
    *,
    workspace: str,
    token: str,
    available_models: list[str],
    provider: str | None = None,
    audit_decision: bool = False,
    hook_output: bool = False,
    deadline: float,
) -> dict | None:
    """Return the spawn-ready model and UI details using the shared Python client.

    ``hook_output`` returns the legacy PreToolUse hook response instead, with its plain-text
    notice, for hooks that earlier UG versions persisted in settings files.
    """
    started = time.monotonic()
    brief_input = payload.get("tool_input")
    cache_host, cache_workspace_id = split_workspace_key(workspace)
    cache_workspace_id = cache_workspace_id or workspace_headers(cache_host).get(
        SELECTOR_HEADER_NAMES[1]
    )
    payload = {**payload, "_orchestrator_workspace": workspace_key(cache_host, cache_workspace_id)}
    if hook_output and orchestrator.consume_mod_route(payload):
        # A matching native mod attempt already handled this tool call.
        return None
    orchestrator.note_spawn(payload, agent=AGENT_CLAUDE)

    accepted = False
    # Exempt spawns never read the revision; a read that misses the budget leaves the gate off.
    recorded = (
        None
        if _gate_exempt(payload, hook_output=hook_output)
        else routing.run_within(deadline, recorded_session_revision)
    )
    gate = _SpawnGate.OFF
    if recorded is not None and spawn_failure_denial_enabled(recorded):
        if payload.get("_guarded") is True and not hook_output:
            gate = _SpawnGate.MOD_VERIFIED
        elif _gate_still_on(deadline):
            gate = _SpawnGate.CONTROLS_ON
    settled: list[str | None] = []

    def router_missed() -> bool:
        return gate.active and bool(settled) and settled[-1] is not None

    def failure_reason() -> str:
        return (
            orchestrator.REVIEW_ROUTER_FAILURE_REASON
            if "reviewer" in orchestrator.spawn_roles(payload)
            else orchestrator.ROUTER_SPAWN_FAILURE_REASON
        )

    def complete(output: dict | None, *, refusal: bool = False) -> dict | None:
        if not hook_output:
            note_mod_attempt(payload)
        # A refusal and an accepted pick are never dropped late; other outcomes need the budget.
        return output if refusal or accepted else commit(deadline, lambda: output)

    def audit_unselected(routing_ms: int) -> None:
        if audit_decision:
            timed_out = not settled or settled[-1] == routing.SPAWN_ROUTE_TIMED_OUT_REASON
            logged = routing.UnselectedRoutingDecision(
                rationale=_NO_ANSWER_MARKER if timed_out else _NO_PICK_MARKER
            )
            task = routing.spawn_assignment(brief_input) if isinstance(brief_input, dict) else None
            session_log.append_decision(
                AGENT_CLAUDE, payload, task or "", logged, None, routing_ms=routing_ms
            )

    request_cache: dict[str, str | None] = {}
    payload = orchestrator.with_verbatim_brief(
        payload, agent=AGENT_CLAUDE, request_cache=request_cache
    )
    owner_task_sha256 = orchestrator.owner_task_digest(payload)
    available_models = orchestrator.explorer_route_models(
        payload, available_models, agent=AGENT_CLAUDE
    )
    attribution = routing.attribution_headers(
        "claude",
        session_id=payload.get("session_id"),
        agent_id=payload.get("agent_id"),
        harness_headers=ug_headers(os.environ.get("ANTHROPIC_CUSTOM_HEADERS", "")),
    )
    # The router's policy layer needs the human's latest message, never the spawn's
    # task text; any transcript failure just leaves the field out. The transcript is
    # only read when the policy layer is opted into.
    policy_version = routing.configured_policy_version()
    latest_request = (
        orchestrator._latest_full_claude_request(payload, request_cache) if policy_version else None
    )
    user_instruction = routing.capped_user_instruction(latest_request) if latest_request else None
    routing_attempted = False
    # Filled once the router answers, so a timed-out check is told apart from a router failure.
    answered: list[bool] = []
    routing_failure: str | None = None
    selected_decision: routing.RoutingDecision | None = None
    explorer_root_fallback = False
    preselected: routing.RoutingDecision | None = None
    if (
        gate.active
        and not claude_route_options(available_models)
        and routing.spawn_skip_reason(payload, claude_routing.is_spawn_agent_tool) is None
    ):

        def existing_pick():
            pinned = orchestrator.pinned_pick(
                payload, agent=AGENT_CLAUDE, request_cache=request_cache
            )
            if pinned is not None:
                return pinned, False
            return orchestrator.explorer_root_pick(
                payload, available_models, agent=AGENT_CLAUDE
            ), True

        # A lookup that misses the budget finds no pick, and an empty catalog keeps the spawn.
        preselected, explorer_root_fallback = routing.run_within(deadline, existing_pick) or (
            None,
            False,
        )
        if preselected is None:
            if hook_output:
                return None
            note_mod_attempt(payload)
            return {"routing_skip": EMPTY_CATALOG_SKIP}

    def select_spawn(task: str) -> tuple[routing.RoutingDecision | None, str | None]:
        nonlocal routing_attempted, routing_failure, selected_decision, explorer_root_fallback
        if preselected is not None:
            selected_decision = preselected
            return preselected, None
        pinned = orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE, request_cache=request_cache)
        if pinned is None:
            pinned = orchestrator.explorer_root_pick(payload, available_models, agent=AGENT_CLAUDE)
            explorer_root_fallback = pinned is not None
        if pinned is not None:
            selected_decision = pinned
            # A transcript scan that finishes after the budget is no answer, so it cannot
            # take the reviewer-refusal branch on a timed-out spawn.
            commit(deadline, lambda: answered.append(True))
            return pinned, None
        routing_attempted = True
        # The spawn's own task text drives the attachment payload; the child's
        # session id does not exist yet, so the parent's session supplies the
        # inherited items. The resolver and the selection share what the deadline has left.
        attachments, _ = routing_payload_within(
            max(0.0, deadline - time.monotonic()),
            task,
            None,
            payload.get("session_id"),
            agent=AGENT_CLAUDE,
        )
        selection_timeout = deadline - time.monotonic()
        if selection_timeout <= 0:
            return routing.BUDGET_SPENT
        decision, routing_failure = request_claude_routing_decision(
            workspace,
            token,
            task,
            available_models,
            provider,
            attribution_headers=attribution,
            policy_version=policy_version,
            latest_user_instruction=user_instruction,
            attachment_context=attachments,
            accept_subagent_effort=True,
            timeout=selection_timeout,
        )
        selected_decision = decision
        # A selector that finishes after the budget is not an answer, so it cannot
        # turn a timed-out spawn into a reviewer refusal.
        commit(deadline, lambda: answered.append(True))
        return decision, routing_failure

    route = routing.resolve_spawn_route(
        payload,
        is_spawn_agent=claude_routing.is_spawn_agent_tool,
        decision_fn=select_spawn,
        model_id_mapper=lambda model: model,
        deadline=deadline,
        **({"settled": settled.append} if gate.active else {}),
    )
    routing_ms = round((time.monotonic() - started) * 1000)
    if gate is _SpawnGate.CONTROLS_ON and route is None and answered:
        # An on-time router failure is refused only if the controls still read ON; a reread that
        # stalls past the budget falls back, as main does. A router that never answered in time
        # is a timeout and keeps its refusal.
        if not _gate_still_on(deadline):
            gate = _SpawnGate.OFF

    fail_closed_miss = (
        route is None and gate.active and (router_missed() or (routing_attempted and not answered))
    )
    if fail_closed_miss:
        audit_unselected(routing_ms)
        return complete(_refusal(failure_reason(), hook_output, gated=True), refusal=True)
    if route is None and routing_attempted and not answered:
        # Routing that ran out of time keeps the original spawn; no fallback denial follows it.
        return complete(None)
    if route is None:
        if claude_routing.is_spawn_agent_tool(payload.get("tool_name")):
            if (
                answered
                and "reviewer" in orchestrator.spawn_roles(payload)
                and orchestrator.selective_decline(
                    payload,
                    orchestrator._session_root_model(payload, AGENT_CLAUDE),
                    agent=AGENT_CLAUDE,
                )
            ):
                # The router is down, so a reviewer falls back to the session's root; deny only
                # when the price gates would decline that fallback anyway. Every other role keeps
                # its spawn: a failed optional router call never blocks the delegation.
                decline = orchestrator.REVIEW_ROUTER_FAILURE_REASON
            else:
                decline = None
            if decline:
                return complete(
                    _refusal(decline, hook_output),
                    refusal=True,
                )
            tool_input = payload.get("tool_input")
            if (
                not hook_output
                and isinstance(brief_input, dict)
                and (selected := routing.explicit_spawn_model(brief_input.get("model")))
                and isinstance(tool_input, dict)
                and tool_input is not brief_input
                and isinstance(tool_input.get("prompt"), str)
            ):
                return complete(
                    {"model": selected, "rationale": "", "prompt": tool_input["prompt"]}
                )
        if gate.active:
            reason = routing.spawn_skip_reason(payload, claude_routing.is_spawn_agent_tool)
            if reason is None:
                audit_unselected(routing_ms)
                return complete(_refusal(failure_reason(), hook_output, gated=True), refusal=True)
            if not hook_output:
                note_mod_attempt(payload)
                return {"routing_skip": reason}
        return complete(
            {"routing_skip": "router_miss"} if gate is _SpawnGate.MOD_VERIFIED else None
        )
    decline = (
        None
        if explorer_root_fallback
        else orchestrator.selective_decline(payload, route.routed_model, agent=AGENT_CLAUDE)
    )
    if not decline:
        candidate = replace(
            route.decision,
            reasoning_effort=routing.routed_effort_level(
                selected_decision.reasoning_effort
                if selected_decision is not None
                else route.decision.reasoning_effort,
                route.routed_model,
                read_catalog=False,
                claude_route=True,
            ),
        )
        # A composed brief guards only what the pick file persists.
        pinned = orchestrator.record_owner_pick(
            payload,
            candidate,
            agent=AGENT_CLAUDE,
            task_sha256=owner_task_sha256,
            request_cache=request_cache,
            persist_guarded=payload.get("tool_input") is not brief_input,
            deadline=deadline,
        )
        if pinned is not None and (not gate.active or time.monotonic() < deadline):
            explicit_effort = any(
                isinstance(route.tool_input.get(field), str) and route.tool_input[field]
                for field in ("effort", "reasoning_effort")
            )
            pinned = replace(
                pinned,
                reasoning_effort=None if explicit_effort else pinned.reasoning_effort,
            )
            route = replace(route, decision=pinned, routed_model=pinned.model)
    if route.decision.reasoning_effort is not None:
        # The record the mod reads, the decision record and the session log all carry
        # the gated level, so every surface names the effort the child actually gets.
        # The Claude route reads no Codex catalog: that catalog describes what Codex
        # validates, and it lists claude models with none.
        route = replace(
            route,
            decision=replace(
                route.decision,
                reasoning_effort=routing.routed_effort_level(
                    route.decision.reasoning_effort,
                    route.routed_model,
                    read_catalog=False,
                    claude_route=True,
                ),
            ),
        )
    unrecordable = not hook_output and not payload.get("tool_use_id")
    discarded = gate.active and not decline and (unrecordable or time.monotonic() >= deadline)
    decision_id = None
    explanation = None
    if gate.active and not audit_decision and not decline and not discarded:
        # Accept now: a deadline passing before complete() must deny, not run unrouted.
        accepted = commit(deadline, lambda: True) is not None
        discarded = not accepted
    if audit_decision:
        audit_task = (
            routing.spawn_assignment(brief_input) if isinstance(brief_input, dict) else None
        )
        # A declined pick is still audited, marked, so the router call it cost is visible.
        denial = _UNRECORDABLE_MARKER if unrecordable else _DISCARDED_MARKER
        marker = denial if discarded else "(declined)" if decline else ""
        logged = (
            replace(route.decision, rationale=_marked(marker, route.decision.rationale))
            if marker
            else route.decision
        )
        if payload.get("tool_input") is not brief_input:
            logged = replace(logged, rationale=marker, raw_rationale=None, explanation=None)

        def audit(deadline_s: float | None) -> tuple[dict[str, Any] | None, str | None]:
            # A discarded pick starts no subagent, so SubagentStart must never reconcile against it.
            discarded or routing.write_decision_record(
                claude_routing.DECISIONS_PATH,
                payload,
                audit_task or "",
                logged,
                route.routed_model,
            )
            return logged.explanation, session_log.append_decision(
                AGENT_CLAUDE,
                payload,
                audit_task or "",
                logged,
                route.routed_model,
                routing_ms=routing_ms,
                deadline=deadline_s,
            )

        if discarded or decline:
            explanation, decision_id = audit(None)
        else:
            # Accept inside the budget first; the audit row then waits no longer than the budget left.
            audited: list[tuple[dict[str, Any] | None, str | None]] = []

            def audit_window(budget_end: float | None) -> float | None:
                # The pick is already accepted, so its row may run past the cutoff by the allowance.
                return (
                    None
                    if budget_end is None
                    else max(budget_end, time.monotonic()) + POST_DEADLINE_AUDIT_S
                )

            if (
                commit(
                    deadline,
                    lambda: True,
                    record=lambda _, t: audited.append(audit(audit_window(t))),
                )
                is None
            ):
                if not gate.active:
                    return complete(None)
                discarded = True
                logged = replace(logged, rationale=_marked(_DISCARDED_MARKER, logged.rationale))
                explanation, decision_id = audit(None)
            else:
                accepted = True
                explanation, decision_id = audited[0]
    if discarded:
        return complete(_refusal(failure_reason(), hook_output, gated=True), refusal=True)
    if decline:
        return complete(
            _refusal(decline, hook_output),
            refusal=True,
        )
    if hook_output:
        updated_input = {
            **{key: value for key, value in route.tool_input.items() if key != "model"},
            "subagent_type": _routed_claude_agent_name(route.routed_model),
        }
        agent_name = updated_input["subagent_type"]
        if orchestrator.enabled(agent=AGENT_CLAUDE):
            agent_name += " [orchestrator on]"
        # The routed effort is recorded but not applied to Claude spawns.
        routing_message = claude_routing.SUBAGENT_NOTICE_CONFIG.message(
            replace(route.decision, reasoning_effort=None),
            route.routed_model,
            {**updated_input, "subagent_type": agent_name},
        )
        return complete(
            {
                "systemMessage": routing_message,
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow",
                    "updatedInput": updated_input,
                    "permissionDecisionReason": routing_message,
                },
            }
        )
    output = {
        "model": maybe_add_gpt_1m_suffix(route.routed_model),
        "rationale": route.decision.rationale,
        **({"gate_verified": True} if gate is _SpawnGate.MOD_VERIFIED else {}),
        # The decision id is emitted whenever the session-log write succeeds,
        # even if the brief guard dropped the explanation.
        **session_log.receipt_fields(explanation, decision_id),
        **({"effort": route.decision.reasoning_effort} if route.decision.reasoning_effort else {}),
        **(
            {"canonical_model": route.decision.canonical_model}
            if route.decision.canonical_model
            else {}
        ),
    }
    # The mod then reports the bare launch as differing from the selection.
    offered = [model for model, _ in route.decision.route_options]
    if routing.launches_as_bare_twin(route.routed_model, offered):
        output["requires_exact_launch"] = True
    if payload.get("tool_input") is not brief_input and isinstance(
        route.tool_input.get("prompt"), str
    ):
        # The spawn carries the brief with the user's task attached.
        output["prompt"] = route.tool_input["prompt"]
    return complete(output)


def _is_claude_target_model(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return value.removesuffix("[1m]") == CLAUDE_TARGET_MODEL.removesuffix("[1m]")


def claude_print_mode(tool_args: list[str]) -> bool:
    """Whether Claude runs headless with ``-p``/``--print``, judged before Claude's ``--``."""
    if "--" in tool_args:
        tool_args = tool_args[: tool_args.index("--")]
    return any(arg in {"-p", "--print"} for arg in tool_args)


def claude_agent_view(tool_args: list[str]) -> bool:
    """Whether Claude opens its interactive agent view (``claude agents``).

    Its dispatched sessions are separate Claude processes, so they carry the launch's
    ``--settings`` and ``--plugin-dir`` only when ``agents`` receives them.
    """
    return (
        bool(tool_args)
        and tool_args[0] == "agents"
        and not {"--json", "-h", "--help"}.intersection(tool_args)
    )


def _claude_print_prompt(tool_args: list[str]) -> tuple[str | None, bytes | None]:
    """Find a print-mode prompt: after ``--``, right after ``-p``, or on piped stdin.

    Returns the prompt text and, when it came from stdin, the bytes to hand to Claude.
    """
    if "--" in tool_args:
        after = tool_args[tool_args.index("--") + 1 :]
        if after:
            return " ".join(after), None
    flag = next(i for i, arg in enumerate(tool_args) if arg in {"-p", "--print"})
    if flag + 1 < len(tool_args) and not tool_args[flag + 1].startswith("-"):
        return tool_args[flag + 1], None
    if sys.stdin.isatty():
        return None, None
    data = sys.stdin.buffer.read()
    prompt = data.decode("utf-8", errors="replace").strip()
    return prompt or None, data


class _ClaudeModelSettingGuard:
    def __init__(self, settings_path: Path) -> None:
        self.settings_path = settings_path
        self._before: dict | None = None
        self._routed_model: str | None = None
        self._lock: TextIO | None = None

    def begin(self, routed_model: str) -> None:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        self._lock = open(APP_DIR / "claude-v2-model.lock", "a+", encoding="utf-8")
        acquire_exclusive_file_lock(self._lock)
        self._before = read_json_safe(self.settings_path)
        self._routed_model = routed_model

    def is_routed(self) -> bool:
        value = read_json_safe(self.settings_path).get("model")
        return isinstance(value, str) and value == self._routed_model

    def restore(self) -> None:
        if self._before is None:
            return
        try:
            current = read_json_safe(self.settings_path)
            if "model" in self._before:
                current["model"] = self._before["model"]
            else:
                current.pop("model", None)
            write_json_file(self.settings_path, current)
            self._before = None
            self._routed_model = None
        finally:
            if self._lock is not None:
                release_file_lock(self._lock)
                self._lock.close()
                self._lock = None


# Outermost, so every other cleanup runs before ug dies of the signal.
@unwinds_ending_signals
@restore_inherited_summary_setting(
    retain=lambda: progress_summary_revision_enabled(selected_version())
)
def launch_claude(
    state: dict,
    tool_args: list[str],
    *,
    binary: str,
    user_settings_path: Path,
    launch_model: str | None,
    compose_settings: Callable[[list[str]], tuple[dict, list[str]]],
    launch_model_args: Callable[[list[str], str | None], list[str]],
    model_name: Callable[[str], str],
    default_model: str | None = None,
    orchestrator_root_model: str | None = None,
    relayed: bool = False,
    private_settings: bool = False,
    scrub_settings: Callable[[dict], dict] | None = None,
    discovery_catalog: AnthropicModelCatalog | None = None,
) -> NoReturn:
    """Launch Claude in the first-prompt routing PTY wrapper.

    ``private_settings``: the composed settings hold secrets besides a relayed launch's OAuth.
    ``scrub_settings`` returns such settings without them; given it, the launch's files stay for
    the agent view as a non-private launch's do, with the settings scrubbed when ug exits."""
    from ucode.agents.args import explicit_model_arg_value, has_explicit_model_arg
    from ucode.agents.claude import (
        GATEWAY_MODEL_DISCOVERY_ENV_VAR,
        apply_relayed_overrides,
        resolve_picker_model_id,
        setting_sources_include_user,
    )
    from ucode.agents.claude_auto import AUTO_CUSTOM_MODEL_ENV_KEYS, AUTO_MODEL, picker_config

    if os.name != "nt":
        from ucode.smart_routing import claude_pty

    workspace = state.get("workspace")
    if not workspace:
        raise RuntimeError(
            "Smart routing needs a configured workspace; run `ucode configure claude` first."
        )
    token = launch_token(state, workspace)
    os.environ[OAUTH_TOKEN_ENV_VAR] = token
    # if modelPicker is defined, then skip model discovery.
    picker_catalog = model_picker_catalog(include_user=setting_sources_include_user(tool_args))
    if picker_catalog is None:
        os.environ[GATEWAY_MODEL_DISCOVERY_ENV_VAR] = "1"
        os.environ["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"
        catalog = discovery_catalog or list_anthropic_model_catalog(
            workspace, token, provider=state.get("_claude_launch_provider")
        )
    else:
        catalog = picker_catalog
    if not catalog.model_ids:
        raise ClaudeRoutingSetupError(
            catalog.error_msg or "Anthropic models endpoint returned no Claude models"
        )
    model_ids = catalog.model_ids

    agent_view = claude_agent_view(tool_args)
    # The agent view is not a conversation for the PTY wrapper to hold a first prompt in.
    route_first_prompt = first_prompt_routing_enabled(agent=AGENT_CLAUDE) and not agent_view
    settings, remaining = compose_settings(tool_args)
    if relayed:
        apply_relayed_overrides(settings)
    # Auto's native model selection collects Isaac feedback before disabling routing.
    # Explicit first-prompt presets retain their own launch behavior.
    auto_picker = (
        auto_mode_enabled()
        and not route_first_prompt
        and not claude_print_mode(remaining)
        and not agent_view
    )
    from ucode.agents.claude import _managed_settings_path
    from ucode.agents.claude_auto import (
        add_picker_entry,
        is_auto_model,
        picker_is_configured,
        static_auto_model,
    )

    managed_path = _managed_settings_path()
    managed_auto = read_json_safe(managed_path) if managed_path is not None else {}
    if auto_picker:
        denied_models = [
            entry
            for source in (settings, managed_auto)
            if isinstance(source.get("deniedModels"), list)
            for entry in source["deniedModels"]
        ]
        managed_picker = managed_auto.get("modelPicker")
        managed_env = managed_auto.get("env", {})
        custom = (
            managed_env.get("ANTHROPIC_CUSTOM_MODEL_OPTION")
            if isinstance(managed_env, dict)
            else None
        )
        auto_settings = None
        if picker_is_configured(managed_auto):
            auto_settings = {**managed_auto, "deniedModels": denied_models}
        elif (
            (
                "modelPicker" not in managed_auto
                or isinstance(managed_picker, dict)
                and managed_picker.get("replaceBuiltInOptions", False) is False
            )
            # Native managed sources outrank launch settings even when empty.
            and "modelOverrides" not in managed_auto
            and "availableModels" not in managed_auto
            and isinstance(managed_env, dict)
            and (not custom or isinstance(custom, str) and is_auto_model(custom))
        ):
            if isinstance(managed_picker, dict):
                settings = {**settings, "modelPicker": managed_picker}
            settings.setdefault(
                "modelPicker",
                {
                    "replaceBuiltInOptions": True,
                    "options": [
                        {
                            "model": model,
                            "label": catalog.model_id_to_display_name.get(model, model),
                        }
                        for model in model_ids
                    ],
                },
            )
            generated = add_picker_entry({**settings, "deniedModels": denied_models})
            auto_settings = generated if picker_is_configured(generated) else None
            if "deniedModels" in settings:
                generated["deniedModels"] = settings["deniedModels"]
            else:
                generated.pop("deniedModels", None)
            settings = generated
        if auto_settings is None:
            print_warning(
                "Auto is unavailable under Claude's current managed picker or custom-model policy. "
                "`ug configure --agent claude` can repair only a UG-owned picker. "
                "Other pickers require Auto support from their own manager; this setup is currently unsupported."
            )
            auto_picker = False
    if auto_picker:
        try:
            auto_config = picker_config(
                catalog,
                workspace,
                auto_settings,
                launch_settings=settings,
                managed_settings=managed_auto,
                default_model=launch_model
                or default_model
                or (managed_auto.get("env") or {}).get("ANTHROPIC_MODEL")
                or (settings.get("env") or {}).get("ANTHROPIC_MODEL")
                or os.environ.get("ANTHROPIC_MODEL")
                or state.get("claude_models", {}).get("opus"),
            )
        except ValueError as exc:
            print_warning(f"Skipped Claude Auto: {exc}")
            auto_picker = False
        else:
            static_model = static_auto_model(auto_settings or {})
            if static_model and any(
                row["autoModel"] == static_model for row in auto_config["models"]
            ):
                # The static catalog's Auto row is immutable: native stays on it so /model
                # checks Auto, and the mod holds the main model. Without a launch-only
                # model, the session starts on the user's saved main model.
                auto_config["model"] = static_model
                auto_config["staticModel"] = static_model
                auto_config["preferSaved"] = not (launch_model or default_model)
    routed_model: str | None = None
    stdin_prompt: bytes | None = None
    if route_first_prompt and claude_print_mode(remaining):
        # Print mode has no TUI for the PTY router to drive, so route the prompt before launch.
        route_first_prompt = False
        if (
            not claude_answer_delivery.has_streaming_input(remaining)
            and not launch_model
            and not has_explicit_model_arg(remaining)
        ):
            prompt, stdin_prompt = _claude_print_prompt(remaining)
            if prompt:
                routed_model = _route_print_mode_prompt(state, token, prompt, catalog, model_name)
    # TODO: Restore first-prompt routing on Windows after replacing the Unix-only PTY wrapper:
    # https://databricks.atlassian.net/browse/AIGTWY-4385
    elif route_first_prompt and os.name == "nt":
        print_warning(
            "Claude first-prompt smart routing is unavailable on Windows; using subagent-only "
            "routing."
        )
        route_first_prompt = False
    hook_executable = build_auth_token_argv(
        workspace, state.get("profile"), use_pat=bool(state.get("use_pat"))
    )[0]
    env = settings.setdefault("env", {})
    if not isinstance(env, dict):
        raise RuntimeError("Claude settings 'env' must be an object for smart routing.")
    if (
        progress_summary_revision_enabled(selected_version())
        and CLAUDE_SUMMARIES_FLAG in os.environ
    ):
        env[CLAUDE_SUMMARIES_FLAG] = os.environ[CLAUDE_SUMMARIES_FLAG]
        if CLAUDE_SUMMARIES_ORIGINAL in os.environ:
            env[CLAUDE_SUMMARIES_ORIGINAL] = os.environ[CLAUDE_SUMMARIES_ORIGINAL]
        else:
            env.pop(CLAUDE_SUMMARIES_ORIGINAL, None)
    env.pop("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY", None)
    env[ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR] = "1" if auto_mode_enabled() else "0"
    env[ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR] = (
        "1" if orchestrator.feature_enabled(agent=AGENT_CLAUDE) else "0"
    )
    # The mod's routing command inherits Claude's settings env, not ug's process
    # env, so the preset's policy version must ride along for the hook to see it.
    env[ROUTER_POLICIES_VERSION_ENV_VAR] = routing.configured_policy_version()
    managed_model_env = managed_auto.get("env")
    managed_model_env = managed_model_env if isinstance(managed_model_env, dict) else {}
    effective_model_env = {
        key: value
        for source in (os.environ, env, managed_model_env)
        for key in _MAIN_MODEL_ENV_KEYS
        if isinstance(value := source.get(key), str) and value
    }
    if route_first_prompt:
        env[ENABLE_SMART_ROUTING_ENV_VAR] = "1"
    else:
        env[ENABLE_SUBAGENT_ROUTING_ENV_VAR] = "1"
    model_overrides = settings.setdefault("modelOverrides", {})
    if not isinstance(model_overrides, dict):
        raise RuntimeError("Claude settings 'modelOverrides' must be an object for smart routing.")
    model_overrides.update(_claude_model_overrides(model_ids))
    routing_state = {
        **state,
        "claude_models": {str(index): model for index, model in enumerate(model_ids)},
    }
    sync_smart_routing_hooks(settings, routing_state, enabled=True)
    if route_first_prompt:
        sync_first_prompt_hook(settings, hook_executable)
    # One launch read feeds both prompt-route gates.
    prompt_route = _launch_prompt_route(AGENT_CLAUDE, remaining, launch_model)
    check_resolver_trust_once(AGENT_CLAUDE, selected_version())
    orchestrator.sync_hooks(
        settings,
        agent="claude",
        launch=(
            {
                "host": workspace,
                # The CLI profile the saved state authenticates with, so the hook's
                # token path resolves the machine's credentials, not the default profile.
                "profile": state_cli_profile(state),
                "use_pat": bool(state.get("use_pat")),
                "provider": state.get("_claude_launch_provider"),
                "models": model_ids,
            }
            if prompt_route.route_options
            else None
        ),
    )
    model_setting = _ClaudeModelSettingGuard(user_settings_path)

    def route_prompt(
        prompt: str, session_id: str | None = None, deadline: float | None = None
    ) -> claude_pty.FirstPromptRoute:
        decision = _route_claude_prompt(
            state, token, prompt, model_ids, session_id=session_id, deadline=deadline
        )
        return claude_pty.FirstPromptRoute(
            model=model_name(_unwrapped_claude_model_id(decision.model)),
            display_model=decision.canonical_model
            or catalog.model_id_to_display_name.get(decision.model, decision.model),
            rationale=decision.rationale,
        )

    launch_env_before = {
        key: os.environ.get(key)
        for key in (
            *AUTO_CUSTOM_MODEL_ENV_KEYS,
            claude_statusline.ESTIMATE_ENV_VAR,
            UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR,
        )
    }
    try:
        # A settings env value would clear the mod's live estimate on each native /model save.
        os.environ.pop(claude_statusline.ESTIMATE_ENV_VAR, None)
        APP_DIR.mkdir(parents=True, exist_ok=True)
        # Any interactive session can be moved into the agent view and respawned from this
        # launch's files after ug exits. A relayed launch's settings hold OAuth, and private ones
        # other secrets, so they never outlive it unless the secrets can be scrubbed out.
        scrubbed_on_exit = private_settings and scrub_settings is not None
        launch_directory = (
            TemporaryDirectory(prefix=LAUNCH_DIRECTORY_PREFIX, dir=APP_DIR)
            if relayed
            or (private_settings and not scrubbed_on_exit)
            or claude_print_mode(remaining)
            else persistent_launch_directory(APP_DIR)
        )
        with (
            launch_directory as directory,
            closing(SessionFileWrites()) as file_writes,
            ExitStack() as before_directory_exits,
        ):
            launch_dir = Path(directory)
            settings_path = launch_dir / "settings.json"
            socket_path = launch_dir / "first.sock"
            plugin_dir = launch_dir / "plugin"
            if route_first_prompt:
                env[FIRST_PROMPT_SOCKET_ENV] = str(socket_path)
            session_path = _prepare_smart_router_session("claude", directory=launch_dir)
            # The routing hooks read the recorded revision.
            record_session_revision(selected_version())
            # Claude Code loads --plugin-dir plugins outside its cache; the hook reads the
            # recorded roots to recognize their agents as caller-defined.
            orchestrator.record_caller_plugin_roots(session_path, remaining)
            if auto_picker:
                # Initialization is not a user-requested disable. Start OFF until
                # the native session resolves its model (including resume).
                write_json_file(session_path, dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"))
            if route_validation.is_route_validation_enabled(os.environ):
                route_validation.start(
                    workspace,
                    token,
                    claude_route_options(model_ids),
                    router_name=routing.configured_router_name(),
                    session_controls=session_path,
                    file_writes=file_writes,
                    provider=state.get("_claude_launch_provider"),
                )
            env[SESSION_ENV_VAR] = str(session_path)
            controls_directory = launch_dir / SESSION_CONTROLS_DIRECTORY
            if agent_view:
                # Dispatched sessions share this launch; each keeps its own on/off switch.
                controls_directory.mkdir()
            # An outer agent-view launch's directory must not reach a nested launch.
            env[SESSION_CONTROLS_DIR_ENV_VAR] = str(controls_directory) if agent_view else ""
            env.pop(claude_statusline.ESTIMATE_ENV_VAR, None)
            env["UCODE_AGENT_LABELS_DIR"] = str(APP_DIR / "claude-agent-labels")
            env[SESSION_PYTHON_ENV_VAR] = os.environ[SESSION_PYTHON_ENV_VAR]
            # Prices belong to this launch; native-session usage survives exit and resume.
            price_cache = pricing.price_cache_path(
                launch_dir, state_workspace_key(state) or workspace
            )
            route_command = routing_hook_argv(routing_state, ROUTE_SUBAGENT_MOD_EVENT)
            launch_source = {**resolve_environment(agent=AGENT_CLAUDE), **env}
            mod_options = {
                **_claude_mod_launch_options(launch_source, config_version=selected_version()),
                "routeCommand": route_command,
                "logsCommand": [route_command[0], "smart-router-logs"],
                **_claude_savings_launch_options(
                    savings.usage_directory(APP_DIR, state_workspace_key(state) or workspace),
                    price_cache=price_cache,
                    baseline_session_start=route_first_prompt,
                ),
            }
            # The managed recipe mod, which alone writes the extra body, reads its recipe here:
            # pluginConfigs are the user tier's options and need not reach a policy-tier mod.
            env[routing.ROUTER_NAME_ENV_VAR] = (
                launch_source.get(routing.ROUTER_NAME_ENV_VAR, "").strip() or routing.ROUTER_NAME
            )
            if route_validation.is_route_validation_enabled(os.environ):
                mod_options["validateCommand"] = routing_hook_argv(
                    routing_state, ROUTE_VALIDATION_MOD_EVENT
                )
            if auto_picker:
                mod_options["autoPicker"] = json.dumps(auto_config)
                # Settings env is reapplied when /model saves a native selection.
                # Keep this pointer process-local, so it cannot revert to a shared default.
                os.environ["ANTHROPIC_CUSTOM_MODEL_OPTION"] = auto_config["model"]
                os.environ["ANTHROPIC_CUSTOM_MODEL_OPTION_NAME"] = "Auto"
                os.environ["ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION"] = auto_config["description"]
            settings.setdefault("pluginConfigs", {}).setdefault(CLAUDE_ROUTING_PLUGIN_NAME, {})[
                "options"
            ] = mod_options
            start_model = routed_model or launch_model
            native_args = remaining[: remaining.index("--")] if "--" in remaining else remaining
            resuming = any(
                arg.partition("=")[0] in {"--resume", "-r", "--continue", "-c", "--from-pr"}
                for arg in native_args
            )
            if (
                auto_picker
                and not start_model
                and not has_explicit_model_arg(remaining)
                and not resuming
            ):
                start_model = auto_config["model"]
            if auto_picker and start_model == AUTO_MODEL:
                start_model = auto_config["model"]
            if orchestrator.feature_enabled(agent=AGENT_CLAUDE):
                # The price rules use this launch's live rates and starting model.
                # Unknown values stay unset rather than inheriting a parent session's state.
                env[SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR] = str(price_cache)
                # A caller-pinned --model takes precedence over the launch default. Clear
                # the value when no root is known rather than inherit a stale parent value.
                root_model = (
                    explicit_model_arg_value(remaining)
                    or start_model
                    or default_model
                    or orchestrator_root_model
                )
                if auto_picker:
                    root_model = next(
                        (
                            row["model"]
                            for row in auto_config["models"]
                            if row["autoModel"] == root_model
                        ),
                        root_model,
                    )
                env[SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR] = (
                    # A family alias prices as the model its default-model env names.
                    resolve_picker_model_id(root_model, effective_model_env)
                    if root_model
                    and root_model != AUTO_MODEL
                    and not root_model.startswith("ug-auto-")
                    else ""
                )
            else:
                env[SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR] = ""
                env[SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR] = ""
            mod_options["savings_statusline_receipt"] = str(
                claude_statusline.receipt_path(session_path)
            )
            model_services = _savings_model_services(
                [
                    *model_ids,
                    launch_model,
                    start_model,
                    explicit_model_arg_value(remaining),
                    default_model,
                    orchestrator_root_model,
                ],
                {**settings, "env": effective_model_env},
            )
            # A per-prompt-routed launch prices its first turn, so it waits
            # for missing rates.
            claude_workspace = state_workspace_key(state) or workspace
            claude_plan = _prepare_launch_price_refresh(
                AGENT_CLAUDE,
                claude_workspace,
                model_services,
                price_cache,
                prompt_route_launch=prompt_route.rate_wait,
            )
            _start_savings_price_refresh(
                claude_workspace,
                token,
                model_services,
                price_cache,
                file_writes=file_writes,
                join_timeout=claude_plan.join_timeout,
                persistent_cache=claude_plan.persistent_cache,
            )
            try:
                if relayed or private_settings:
                    if scrubbed_on_exit and scrub_settings is not None:
                        before_directory_exits.callback(
                            _scrub_private_settings, settings_path, scrub_settings
                        )
                    # The normal dry-run writer prints settings, which may contain OAuth.
                    settings_path.touch(mode=0o600)
                    settings_path.write_text(
                        json.dumps(settings, indent=2) + "\n", encoding="utf-8"
                    )
                else:
                    write_json_file(settings_path, settings)
                _write_routed_claude_plugin(plugin_dir)
            except Exception as exc:  # noqa: BLE001 - optional setup must not block normal launch
                raise ClaudeRoutingSetupError("Failed to write Claude smart-routing files") from exc
            model_args = launch_model_args(remaining, start_model)
            mod_args = _claude_mod_launch_args(mod_options)
            settings_args = ["--settings", str(settings_path)]
            # Only options given to `agents` itself reach the sessions it dispatches.
            prefix = (
                [*mod_args, "agents", *settings_args] if agent_view else [*settings_args, *mod_args]
            )
            argv = [
                binary,
                *prefix,
                *model_args,
                "--plugin-dir",
                str(plugin_dir),
                *(remaining[1:] if agent_view else remaining),
            ]
            if claude_print_mode(remaining) and orchestrator.enabled(agent=AGENT_CLAUDE):
                # Orchestrated headless runs wait for background helpers by default;
                # a caller-set value, including "0", keeps precedence.
                os.environ.setdefault(UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_ENV_VAR, "300000")
                returncode = claude_answer_delivery.run(
                    argv, session_path=session_path, stdin_prompt=stdin_prompt
                )
            elif route_first_prompt:
                returncode = claude_pty.run_claude_pty(
                    argv,
                    route_prompt=route_prompt,
                    socket_path=socket_path,
                    prepare_model_switch=model_setting.begin,
                    model_switch_persisted=model_setting.is_routed,
                    restore_model_setting=model_setting.restore,
                    log_path=CLAUDE_PTY_LOG,
                )
            else:
                # ug consumed stdin to route the prompt, so it hands Claude the same bytes.
                returncode = spawn_and_wait(argv, stdin=stdin_prompt)
    finally:
        try:
            model_setting.restore()
        finally:
            restore_smart_routing_env(launch_env_before)
    sys.exit(returncode)


def _scrub_private_settings(path: Path, scrub_settings: Callable[[dict], dict]) -> None:
    """Rewrite a launch's private settings without their secrets, or delete them when that
    fails, before the launch directory decides whether to stay.

    The scrubbed copy replaces the file whole, so a signal mid-write never leaves part of it."""
    scrubbed_path = path.with_name(f".{path.name}.scrubbed")
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise ValueError("settings are not an object")
        scrubbed_path.touch(mode=0o600)
        scrubbed_path.write_text(
            json.dumps(scrub_settings(settings), indent=2) + "\n", encoding="utf-8"
        )
        os.replace(scrubbed_path, path)
    except FileNotFoundError:
        return
    except BaseException as exc:
        # Secrets must not outlive ug, whatever went wrong, including an ending signal.
        for leftover in (path, scrubbed_path):
            with suppress(OSError):
                leftover.unlink()
        if not isinstance(exc, Exception):
            raise


# TODO: Replace with /codex/v1/models once /codex/v1/models can send GPT models as well.
def _cached_routing_models(state: dict) -> list[str]:
    """Return the persisted UC model-service ids usable by Codex routing."""
    return routing_models(state)


def _v2_hooks(state: dict, available_models: list[str], *, prompt_route_launch: bool) -> dict:
    # Codex combines hook sources itself; copying user hooks here would register them twice.
    doc = {
        "hooks": {
            "PreToolUse": merge_pre_tool_use_hooks([], state, available_models=available_models),
        }
    }
    orchestrator.sync_hooks(
        doc,
        agent="codex",
        launch=(
            {
                "host": str(state.get("workspace") or ""),
                "profile": state_cli_profile(state),
                "use_pat": bool(state.get("use_pat")),
                "provider": state.get("_codex_launch_provider"),
                "models": available_models,
            }
            if prompt_route_launch
            else None
        ),
    )
    return doc["hooks"]


def _codex_root_native_tools() -> bool:
    key = ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR
    return resolve_environment(agent=AGENT_CODEX).get(key) == "1"


def _codex_routing_catalog(
    binary: str,
    catalog_path: str | Path | None,
    models: list[str],
    output: Path,
    *,
    workspace: str,
    get_token: Callable[[], str],
) -> str:
    from ucode.agents.codex_catalog import prepare_codex_catalog

    managed_catalog = managed_catalog_path(codex_managed_config_path())
    if managed_catalog is not None:
        catalog_path = managed_catalog
    catalog = (
        read_json_safe(Path(catalog_path))
        if catalog_path
        else prepare_codex_catalog(
            binary, models, workspace=workspace, get_token=get_token, include_bundled=True
        )
    )
    entries = catalog.get("models") if isinstance(catalog, dict) else None
    if (
        not isinstance(entries, list)
        or not entries
        or not all(isinstance(m, dict) for m in entries)
    ):
        raise RuntimeError("Cannot load the Codex model catalog for plaintext task routing.")
    native_tools = _codex_root_native_tools()
    if managed_catalog:
        if not native_tools and any(
            model.get("multi_agent_tools_in_code_mode") is False for model in entries
        ):
            refresh = (
                "Ask your administrator to run `sudo ug configure --global` "
                "to refresh the published agent configuration."
                if published_agent_config_used()
                else "Run `ug configure --agents codex` to refresh a UG-managed catalog; "
                "an administrator must update a separately managed catalog."
            )
            raise RuntimeError(
                f"The managed catalog at {catalog_path} disables code-mode collaboration. {refresh} "
                "If the bundled metadata still disables code mode, use a Codex version with "
                "code-mode support and refresh again; configure preserves native capabilities. "
                "Launch will preserve the managed catalog and skip routing encrypted assignments."
            )
        return str(catalog_path)
    if not native_tools:
        # Native model metadata otherwise overrides the launch's code-mode setting.
        for model in entries:
            model["multi_agent_tools_in_code_mode"] = True
    write_json_file(output, catalog)
    return str(output)


def _codex_config_model(tool_args: list[str]) -> str | None:
    """Read the last Codex model override, with its TOML-or-literal value semantics."""
    model = None
    args = iter(tool_args)
    for arg in args:
        if arg == "--":
            break
        if arg in {"-c", "--config"}:
            value = next(args, "")
        elif arg.startswith("--config="):
            value = arg[len("--config=") :]
        elif arg.startswith("-c"):
            value = arg[2:].removeprefix("=")
        else:
            continue
        key, separator, value = value.partition("=")
        if not separator or key.strip() != "model":
            continue
        value = value.strip()
        try:
            parsed = tomllib.loads(f"value = {value}")["value"]
        except tomllib.TOMLDecodeError:
            parsed = value
        if isinstance(parsed, str):
            model = parsed
    return model


@contextmanager
def managed_codex_launch_env(value: str | None):
    from ucode.smart_routing import codex_admin

    previous = os.environ.pop(codex_admin.LAUNCH_ENV, None)
    if value is not None:
        os.environ[codex_admin.LAUNCH_ENV] = value
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(codex_admin.LAUNCH_ENV, None)
        else:
            os.environ[codex_admin.LAUNCH_ENV] = previous


def can_route_codex_tui(tool_args: list[str]) -> bool:
    """Native worktree preparation cannot run through a remote TUI."""
    return (
        "--worktree"
        not in tool_args[: tool_args.index("--") if "--" in tool_args else len(tool_args)]
    )


def _run_codex_tui(argv: list[str], *, env: dict[str, str] | None = None) -> int:
    tui = subprocess_cross_os.popen(argv, env=env)
    try:
        return tui.wait()
    except KeyboardInterrupt:
        tui.send_signal(signal.SIGINT)
        return tui.wait()


@restore_inherited_summary_setting()
def launch_codex(
    state: dict,
    tool_args: list[str],
    *,
    binary: str,
    start_model: str | None,
    render_overlay: Callable[..., dict],
    launch_config: dict | None = None,
    available_models: list[str] | None = None,
    configured_model: str | None = None,
    configured_catalog_path: Path | None = None,
    managed_hooks: bool = False,
) -> NoReturn:
    from ucode.agents.args import explicit_model_arg_value
    from ucode.cloud import native_session_requested

    exec_launch = is_codex_exec_launch(tool_args)
    workspace = state.get("workspace")
    if not workspace:
        raise RuntimeError(
            "Smart routing needs a configured workspace; run `ucode configure codex` first."
        )
    if not start_model:
        raise RuntimeError(
            "Smart routing could not determine a starting Codex model for this workspace."
        )

    token = launch_token(state, workspace)
    os.environ[OAUTH_TOKEN_ENV_VAR] = token
    if available_models is None:
        available_models = custom_catalog_models() or _cached_routing_models(state)
    if not available_models:
        print_warning(
            "Smart routing model metadata is unavailable; automatic model switching is unavailable. "
            "Run `ucode configure codex` to enable routing."
        )
    app_server_launch = is_codex_app_server_launch(tool_args)
    native_launch = app_server_launch or exec_launch
    # The same launch read as Claude's.
    prompt_route = _launch_prompt_route(AGENT_CODEX, tool_args, None)
    if launch_config is None:
        custom_oauth = state.get("custom_oauth")
        overlay = render_overlay(
            workspace,
            state.get("codex_default_model") if native_launch else start_model,
            state.get("profile"),
            use_pat=bool(state.get("use_pat")),
            custom_oauth=(custom_oauth if custom_oauth_cli_enabled(custom_oauth) else None),
            managed_http_headers=state.get("codex_http_headers"),
        )
    else:
        overlay = dict(launch_config)
        if not native_launch:
            overlay["model"] = start_model
    from ucode.smart_routing import codex_admin

    overlay["hooks"] = (
        {}
        if managed_hooks
        else _v2_hooks(state, available_models, prompt_route_launch=prompt_route.route_options)
    )
    overlay["responses_api_metadata.smart_router_recipe_name"] = routing.configured_router_name()
    # The settings default, resolved by the caller; never the start model or a caller pick.
    report_default_model(overlay, configured_model)
    overlay["features.hooks"] = True
    if not _codex_root_native_tools():
        overlay["features.multi_agent_v2.non_code_mode_only"] = False
    overlay["features.multi_agent_v2.root_agent_usage_hint_text"] = (
        "You are /root, the primary agent coordinating the user's task.\n\n"
        + CODEX_V2_COLLABORATION_GUIDANCE
    )
    overlay["features.multi_agent_v2.subagent_usage_hint_text"] = (
        "You are a child agent completing the task assigned by your parent. "
        "Your assigned task path identifies you.\n\n" + CODEX_V2_COLLABORATION_GUIDANCE
    )
    app_server_directory = None
    if native_launch and os.name != "nt":
        try:
            app_server_directory = codex_app_server_session_directory()
        except (OSError, RuntimeError) as exc:
            # atomic_write_json reports marker-write failures as RuntimeError, so a broken
            # private root must degrade to the default session directory, not crash the launch.
            metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
            print_warning(
                "Could not use the native Codex session directory; automatic cleanup is unavailable "
                "for this launch."
            )
    if app_server_directory is None:
        session_env_path = _prepare_smart_router_session("codex")
    else:
        session_env_path = _prepare_smart_router_session("codex", directory=app_server_directory)
    # The routing hooks read the recorded revision.
    record_session_revision(selected_version())
    check_resolver_trust_once(AGENT_CODEX, selected_version())
    config_model = _codex_config_model(tool_args)
    # Codex applies --model as a ConfigOverride on top of -c values, so the
    # flag model wins the exported root before the config and overlay defaults.
    root_model = (
        explicit_model_arg_value(tool_args) or config_model or overlay.get("model") or start_model
    )
    if orchestrator.feature_enabled(agent=AGENT_CODEX):
        overlay[f"shell_environment_policy.set.{SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR}"] = (
            str(
                pricing.price_cache_path(
                    APP_DIR / "price-cache" if native_launch else session_env_path.parent,
                    state_workspace_key(state) or workspace,
                )
            )
        )
        if isinstance(root_model, str) and root_model:
            overlay[
                f"shell_environment_policy.set.{SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR}"
            ] = root_model
    # A pinned or resumed model has no Auto row to pick, so skip the picker; subagent routing
    # and orchestration stay on as the version set them.
    use_start_model = not codex_model_pinned_by_args(tool_args) and not native_session_requested(
        AGENT_CODEX, tool_args
    )
    auto_picker = (
        selected_version() in CODEX_AUTO_VERSIONS and not native_launch and use_start_model
    )
    try:
        catalog_path = (
            configured_catalog_path or overlay.get("model_catalog_json") or custom_catalog_path()
        )
        if catalog_path is not None:
            overlay["model_catalog_json"] = str(catalog_path)
        # With no catalog configured and the same skip rule write_tool_config applied,
        # subagent assignments stay encrypted.
        if catalog_path is not None or not skip_codex_catalog_build(
            state.get("codex_static_models"),
            state.get("_codex_launch_provider"),
            state.get("_codex_launch_parent_schema") or get_model_location(state, "codex"),
        ):
            overlay["model_catalog_json"] = _codex_routing_catalog(
                binary,
                catalog_path,
                list(dict.fromkeys([*available_models, start_model])),
                routing.session_catalog_path(session_env_path),
                workspace=workspace,
                get_token=lambda: token,
            )
    except (OSError, RuntimeError) as exc:
        print_warning(
            f"Could not enable plaintext Codex task routing: {exc} "
            "Encrypted subagent assignments will keep their requested model."
        )
    session_file_writes = SessionFileWrites()
    startup_verdict = None
    # On POSIX an app-server launch execs Codex in place of ug, which ends the background check.
    if route_validation.is_route_validation_enabled(os.environ) and not (
        app_server_launch and os.name != "nt"
    ):
        # The footer shows a pending state until the check publishes its result.
        with suppress(OSError):
            config_io.atomic_write_json(validation_result_path(session_env_path), {"pending": True})
        startup_verdict = route_validation.start(
            workspace,
            os.environ[OAUTH_TOKEN_ENV_VAR],
            codex_routing.codex_route_options(available_models),
            router_name=routing.configured_router_name(),
            session_controls=session_env_path,
            file_writes=session_file_writes,
            provider=state.get("_codex_launch_provider"),
            available_harness=AGENT_CODEX,
        )
        if exec_launch and os.name != "nt":
            # exec replaces ug on POSIX, so validation must publish before handoff.
            startup_verdict.result()
    # Codex constructs tool subprocess environments through its shell policy.
    # Pass both the session marker and its launching interpreter through that policy.
    managed_launch = (
        codex_admin.launch_data(
            state, available_models, prompt_route_launch=prompt_route.route_options
        )
        if managed_hooks
        else None
    )
    if managed_launch is not None:
        overlay[f"shell_environment_policy.set.{codex_admin.LAUNCH_ENV}"] = managed_launch
    overlay[f"shell_environment_policy.set.{SESSION_ENV_VAR}"] = str(session_env_path)
    overlay[f"shell_environment_policy.set.{SESSION_PYTHON_ENV_VAR}"] = os.environ[
        SESSION_PYTHON_ENV_VAR
    ]
    if not exec_launch:
        statusline_config = codex_statusline.launch_config(session_env_path)
        config_io.deep_merge_dict(overlay, statusline_config)
    with (
        managed_codex_launch_env(managed_launch),
        _codex_session_files(session_env_path, session_file_writes),
        _codex_savings_launch(
            state,
            session_env_path,
            token,
            [
                *([root_model] if isinstance(root_model, str) else []),
                *available_models,
                start_model,
            ],
            interactive=not native_launch,
            file_writes=session_file_writes,
            prompt_route_launch=prompt_route.rate_wait,
        ),
    ):
        config_args = codex_config_args(overlay)
        if native_launch:
            if app_server_launch:
                codex_first_prompt_util.write_routing_file(state, available_models)
            if app_server_directory is not None:
                try:
                    prune_stale_codex_app_server_sessions()
                except (OSError, RuntimeError) as exc:
                    metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
                    print_warning("Native Codex session cleanup could not remove stale sessions.")
                try:
                    mark_codex_app_server_session(session_env_path)
                except (OSError, RuntimeError) as exc:
                    metrics.failure(metrics.COMMAND_OPERATION, exc, continued_with_fallback=True)
                    print_warning(
                        "Could not record native Codex cleanup ownership for this launch."
                    )
            exec_or_spawn([binary, *config_args, *tool_args])
        from ucode.smart_routing.codex_launch import CodexLaunch

        tui_launch = CodexLaunch.parse(tool_args)
        first_prompt = first_prompt_routing_enabled(
            agent=AGENT_CODEX
        ) and not codex_model_pinned_by_args(tool_args)
        app_port = _free_port()
        app_server_url = _loopback_websocket_url(app_port)
        # The app-server verifies only the digest; the interposer holds the token.
        interposer_token = secrets.token_urlsafe(32)

        # Codex-only, and pulls in `websockets`; keep it off the Claude launch path.
        from ucode.smart_routing import codex_interposer

        # Preserve the user's normal CODEX_HOME (including MCP servers, skills, and
        # preferences) and layer only ucode's gateway settings at CLI precedence.
        metrics.agent_handoff()
        app_server = subprocess_cross_os.popen(
            [
                binary,
                *tui_launch.server_switches,
                "app-server",
                *config_args,
                *tui_launch.server_args,
                "--ws-auth",
                "capability-token",
                "--ws-token-sha256",
                hashlib.sha256(interposer_token.encode()).hexdigest(),
                "--listen",
                app_server_url,
            ],
            env=os.environ.copy(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        stop_interposer = None
        try:
            if not _wait_for_app_server(app_port, timeout=APP_SERVER_READY_TIMEOUT_SECONDS):
                raise RuntimeError(
                    "Codex app-server did not become ready for smart routing; check workspace auth."
                )
            tui_port, stop_interposer = codex_interposer.start_interposer_thread(
                LOOPBACK_HOST,
                app_server_url,
                available_models=available_models,
                workspace=workspace if first_prompt else None,
                token_provider=(lambda: launch_token(state, workspace)) if first_prompt else None,
                switch_message_fn=format_routing_notice,
                log_path=CODEX_INTERPOSER_LOG,
                session_controls=session_env_path,
                **({"auto_picker": True} if auto_picker else {}),
                startup_verdict=startup_verdict,
                validate_model_list=(
                    (
                        lambda: codex_routing.validate_codex_model_list(
                            workspace,
                            launch_token(state, workspace),
                            available_models,
                            provider=state.get("_codex_launch_provider"),
                        )
                    )
                    if route_validation.is_route_validation_enabled(os.environ)
                    else None
                ),
                **(
                    {"provider": state["_codex_launch_provider"]}
                    if state.get("_codex_launch_provider")
                    else {}
                ),
                ws_token=interposer_token,
                bundled_catalog=codex_catalog_is_bundled(state),
                launch=tui_launch,
            )
            tui_url = _loopback_websocket_url(tui_port)
            provider_args = []
            if os.name == "nt":
                # Windows has no machine-wide Codex config for the remote TUI to inherit.
                provider_args = codex_config_args(
                    {
                        key: overlay[key]
                        for key in ("model_provider", "model_providers")
                        if key in overlay
                    }
                )
            model_args = ["--model", start_model] if use_start_model else []
            returncode = _run_codex_tui(
                [
                    binary,
                    *provider_args,
                    *codex_config_args(codex_statusline.tui_config(overlay)),
                    "--remote",
                    tui_url,
                    "--remote-auth-token-env",
                    CODEX_INTERPOSER_TOKEN_ENV_VAR,
                    *model_args,
                    *tui_launch.tui_args,
                ],
                env={**os.environ, CODEX_INTERPOSER_TOKEN_ENV_VAR: interposer_token},
            )
        finally:
            if stop_interposer is not None:
                stop_interposer()
            app_server.terminate()
            try:
                app_server.wait(timeout=PROCESS_SHUTDOWN_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001
                app_server.kill()
        sys.exit(returncode)
