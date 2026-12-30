"""Per-agent modules + dispatch helpers.

Each `agents.<tool>` module owns its own config layout, overlay rendering,
config-file writer, default-model selection, and launch logic. This `__init__`
aggregates the registry and exposes uniform dispatchers for the rest of the codebase.

Adding a new agent: create `agents/<name>.py` exposing `SPEC`, `write_tool_config`,
`default_model`, `launch`, `validate_cmd`. Then add an entry to `_MODULES`
below and to `TOOL_ALIASES` if needed.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

from ucode import metrics
from ucode.config_io import ToolSpec, is_dry_run
from ucode.constants import AGENT_CLAUDE, AGENT_CODEX, AGENT_COPILOT
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import (
    MESSAGES_TRANSLATED_LISTING_TIMEOUT,
    MESSAGES_TRANSLATED_PROVIDER_TYPES,
    AnthropicModelCatalog,
    claude_translated_targets,
    get_databricks_token,
    install_ai_tools,
    install_databricks_cli,
    map_claude_family_models,
    provider_targets_for_tool,
    resolve_provider_service,
)
from ucode.env import env_bool
from ucode.launcher import restore_inherited_summary_setting
from ucode.managed_config import refresh_managed_config
from ucode.managed_files import (
    config_scope,
    machine_wide_only,
    managed_write_batch,
    preserve_sessions,
    published_agent_config_used,
    record_preserve_sessions_skip,
)
from ucode.os_compatibility import subprocess_cross_os
from ucode.state import get_model_location, get_provider_service, load_state, save_state
from ucode.telemetry import agent_version
from ucode.ui import (
    print_err,
    print_note,
    print_section,
    print_success,
    print_warning,
    prompt_yes_no,
    prompt_yes_no_default,
    spinner,
    status_subprocess_stdout,
)

from . import antigravity, claude, codex, copilot, gemini, kilo, opencode, pi
from .args import LaunchOptions as LaunchOptions
from .args import explicit_model_arg_value as explicit_model_arg_value
from .provider_models import PROVIDER_MODELS_TOOLS as PROVIDER_MODELS_TOOLS
from .provider_models import ProviderModels
from .provider_models import resolve_provider_models_by_api as resolve_provider_models_by_api

_MODULES = {
    "codex": codex,
    "claude": claude,
    "gemini": gemini,
    "opencode": opencode,
    "kilo": kilo,
    "copilot": copilot,
    "pi": pi,
    "antigravity": antigravity,
}

TOOL_SPECS: dict[str, ToolSpec] = {name: module.SPEC for name, module in _MODULES.items()}


# Model-routing agents ucode configures end to end. Cursor is deliberately NOT
# here: it runs models on the user's own Cursor account, so `normalize_tool`
# rejects it and the model-config paths never see it. The `configure`/MCP flows
# handle "cursor" separately as an MCP-only client (see MCP_ONLY_CLIENTS).
TOOL_ALIASES = {
    "codex": "codex",
    "claude": "claude",
    "claude-code": "claude",
    "gemini": "gemini",
    "gemini-cli": "gemini",
    "opencode": "opencode",
    "kilo": "kilo",
    "kilocode": "kilo",
    "copilot": "copilot",
    "pi": "pi",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "antigravity-cli": "antigravity",
}

DEFAULT_TOOL = "codex"
BUNDLE_VERSION = 1
_MANAGED_SETTINGS_TOOLS = {"claude", "codex"}
# Agents that can take their models from a Unity Catalog schema (`--model-location`).
MODEL_LOCATION_TOOLS = (AGENT_CLAUDE, AGENT_CODEX, AGENT_COPILOT)
_NATIVE_UPGRADE_COMMANDS = {
    "claude": ["claude", "upgrade"],
    "codex": ["codex", "update"],
    "antigravity": ["agy", "update"],
}
# Agents that speak Google's Gemini API, so a Gemini Enterprise provider service backs them and
# a provider launch pins one of its target models.
GEMINI_API_TOOLS = ("gemini", "antigravity")
# Lets launchers that already own the agent install (e.g. Isaac) skip the
# required-upgrade confirmation; declining it would only fail the launch.
AUTO_UPGRADE_AGENT_ENV = "UG_AUTO_UPGRADE_AGENT"

# ucode tool -> `databricks aitools` agent id. gemini/pi aren't supported.
AITOOLS_AGENT_TOKENS = {
    "claude": "claude-code",
    "codex": "codex",
    "opencode": "opencode",
    "copilot": "copilot",
}


def install_databricks_ai_tools_for_agents(
    tools: list[str], state: dict, *, force_refresh: bool = False
) -> None:
    """Install Databricks AI Tools for supported agents.

    Gemini and Pi have no ``aitools`` support and are dropped.

    This runs only during ``ug configure``. ``force_refresh`` reads the managed config fresh; a
    caller that already refreshed this launch (the main configure path) leaves it False so the gate
    reuses that read instead of adding another control-plane round trip.
    """
    if not state.get("databricks_ai_tools_enabled"):
        return
    if machine_wide_only():
        # AI Tools install into per-user agent settings.
        print_note(
            "Skipped Databricks AI Tools: `ug configure --global` writes only machine-wide settings."
        )
        return
    # An admin's managed config governs the workspace, so ucode does not
    # self-install AI Tools under one (may become a managed-config option later).
    if refresh_managed_config(state, force_refresh=force_refresh).manifest is not None:
        return
    agents = [AITOOLS_AGENT_TOKENS[tool] for tool in tools if tool in AITOOLS_AGENT_TOKENS]
    if not agents:
        return
    install_ai_tools(agents, state.get("profile"))


def normalize_tool(tool: str) -> str:
    normalized = TOOL_ALIASES.get(tool.strip().lower())
    if not normalized:
        raise RuntimeError(
            f"Unsupported tool '{tool}'. Use one of: codex, claude, gemini, opencode, kilo, copilot, "
            "pi, antigravity."
        )
    return normalized


def _update_installed_tool_binary(
    tool: str, version: str | None = None, *, continued_with_fallback: bool = True
) -> bool:
    spec = TOOL_SPECS[tool]
    binary = spec["binary"]
    package = spec["package"]
    target = f"{package}@{version}" if version else package

    off_path = _off_path_binary(tool)
    if tool in _NATIVE_UPGRADE_COMMANDS and version is None and shutil.which(binary):
        command = _NATIVE_UPGRADE_COMMANDS[tool]
    elif tool in _NATIVE_UPGRADE_COMMANDS and version is None and off_path:
        # Installed by its own installer into a directory PATH doesn't reach yet.
        command = [off_path, *_NATIVE_UPGRADE_COMMANDS[tool][1:]]
    elif callable(getattr(_MODULES[tool], "install_binary", None)):
        # Not published on npm: only its own updater can upgrade it, and only to its latest.
        if version is not None:
            print_warning(
                f"{spec['display']} can't be installed at a specific version ({version}); "
                "continuing."
            )
        else:
            print_warning(f"`{binary}` is not available to update {spec['display']}; continuing.")
        return False
    else:
        if not shutil.which("npm"):
            print_warning(f"`npm` is not available to update {spec['display']}; continuing.")
            return False
        command = ["npm", "install", "-g", target]

    print_note(f"Upgrading {spec['display']}...")
    if tool == "codex":
        # Detach potentially incompatible metadata until the next validated refresh.
        codex.detach_app_model_catalog()
    try:
        with metrics.measure(
            metrics.DEPENDENCY_INSTALL_DURATION_MS,
            operation=metrics.DEPENDENCY_INSTALL_OPERATION,
            dependency=tool,
            action="downgrade" if version else "update",
            continued_with_fallback=continued_with_fallback,
        ):
            subprocess_cross_os.run(
                command, check=True, timeout=300, stdout=status_subprocess_stdout()
            )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print_warning(f"Could not update {spec['display']}; continuing.")
        return False

    print_success(f"{spec['display']} is up to date")
    agent_version.cache_clear()
    return bool(shutil.which(binary)) or _installed_off_path(tool)


def _auto_upgrade_agent_enabled() -> bool:
    return env_bool(AUTO_UPGRADE_AGENT_ENV)


def _minimum_version_error(tool: str) -> str | None:
    checker = getattr(_MODULES[tool], "minimum_version_error", None)
    if not callable(checker):
        return None
    return checker()


def ensure_minimum_version(
    tool: str, version_check: Callable[[], str | None], *, allow_upgrade: bool = True
) -> None:
    version_error = version_check()
    if version_error and allow_upgrade:
        if tool in (AGENT_CLAUDE, AGENT_CODEX) and preserve_sessions():
            print_warning(version_error)
            record_preserve_sessions_skip(tool, f"{TOOL_SPECS[tool]['display']} binary upgrade")
            return
        print_warning(version_error)
        # Native upgraders run in place; EOF/piped runs take the existing default.
        if (
            tool in _NATIVE_UPGRADE_COMMANDS
            and not _auto_upgrade_agent_enabled()
            and not prompt_yes_no_default(
                f"Upgrade {TOOL_SPECS[tool]['display']} if available?", default=True
            )
        ):
            raise RuntimeError(version_error)
        if not _update_installed_tool_binary(tool, continued_with_fallback=False):
            raise RuntimeError(version_error)
        version_error = version_check()
    if version_error:
        raise RuntimeError(version_error)


def _too_new_downgrade(tool: str) -> tuple[str, str] | None:
    """Return (installed_version, downgrade_target) when the installed tool is
    too new to work, or None. Agents opt in by defining `too_new_downgrade`."""
    checker = getattr(_MODULES[tool], "too_new_downgrade", None)
    if not callable(checker):
        return None
    return checker()


def _too_new_installed_version(tool: str) -> str | None:
    """The installed version when it exceeds its agent's safe ceiling, without any npm lookup.

    Under --skip-installs the run must not need npm, so the too-new warning reads the installed
    version alone instead of resolving a downgrade target. Agents opt in by defining
    `too_new_version`."""
    checker = getattr(_MODULES[tool], "too_new_version", None)
    if not callable(checker):
        return None
    return checker()


def _maybe_downgrade_too_new_tool(tool: str) -> bool:
    """Warn when the installed tool exceeds its supported version and offer to
    downgrade to the latest working release. Returns True when the tool was too
    new (regardless of whether the client accepted the downgrade).

    Unlike a required *upgrade*, a too-new build may still launch (it just
    misbehaves), so we never force the change — we warn and let the client
    press `y` to downgrade.
    """
    downgrade = _too_new_downgrade(tool)
    if not downgrade:
        return False
    spec = TOOL_SPECS[tool]
    installed, target = downgrade
    if tool in (AGENT_CLAUDE, AGENT_CODEX) and preserve_sessions():
        record_preserve_sessions_skip(tool, f"{spec['display']} binary downgrade")
        return True
    print_warning(
        f"{spec['display']} {installed} is newer than the latest version known to work "
        f"with the Databricks Unity Gateway ({target})."
    )
    if prompt_yes_no(f"Downgrade {spec['display']} from {installed} to {target}?"):
        _update_installed_tool_binary(tool, version=target)
    return True


_skip_agent_installs = False


def request_skip_agent_installs(requested: bool = True) -> None:
    """Whether this run never installs, updates, or downgrades an agent CLI
    (``ug configure --skip-installs``).

    Configuration still writes every settings file it can, so machine provisioning can land
    the configs before the agents are installed; each agent that is missing warns.
    """
    global _skip_agent_installs
    _skip_agent_installs = requested


def skip_agent_installs() -> bool:
    return _skip_agent_installs


def install_tool_binary(
    tool: str,
    *,
    strict: bool = True,
) -> bool:
    spec = TOOL_SPECS[tool]
    binary = spec["binary"]
    package = spec["package"]

    if skip_agent_installs():
        # --skip-installs: an installed agent is used as it is (no upgrade or downgrade either),
        # and a missing one is left missing; configure continues with the settings files only.
        if shutil.which(binary) or _installed_off_path(tool):
            # The version gates stay read-only under the flag: the agent is never modified here,
            # so an out-of-range version warns for an administrator to fix instead.
            too_new = _too_new_installed_version(tool)
            if too_new is not None:
                print_warning(
                    f"{spec['display']} {too_new} is newer than the latest version known to "
                    f"work with the Databricks Unity Gateway. --skip-installs leaves it "
                    "unchanged; an administrator must update it."
                )
            version_error = _minimum_version_error(tool)
            if version_error:
                print_warning(
                    f"{version_error} --skip-installs leaves {spec['display']} unchanged; "
                    "an administrator must update it."
                )
            return True
        print_warning(
            f"`{binary}` was not found and --skip-installs skips installing {spec['display']}; "
            f"writing its settings files only. Steps that need the {spec['display']} CLI (such as "
            "plugin setup) are skipped until it is installed; run `ug configure` again afterwards."
        )
        return False

    if shutil.which(binary) or _installed_off_path(tool):
        # A too-new build is a correctness blocker (the tool runs but misbehaves
        # against the gateway), so check it on every launch — not just when
        # auto-configuring — mirroring the minimum-version gate below.
        too_new = _maybe_downgrade_too_new_tool(tool)
        ensure_minimum_version(
            tool, lambda: _minimum_version_error(tool), allow_upgrade=not too_new
        )
        return True

    installer = getattr(_MODULES[tool], "install_binary", None)
    if callable(installer):
        return _run_native_installer(tool, installer, strict=strict)

    if not shutil.which("npm"):
        message = f"`{binary}` is not installed and npm is not available to install it."
        if strict:
            raise RuntimeError(message)
        print_warning(message)
        return False

    print_section("Bootstrap")
    print_warning(f"`{binary}` was not found. Installing {spec['display']}...")
    if tool == "codex":
        codex.detach_app_model_catalog()
    try:
        with metrics.measure(
            metrics.DEPENDENCY_INSTALL_DURATION_MS,
            operation=metrics.DEPENDENCY_INSTALL_OPERATION,
            dependency=tool,
            action="install",
            continued_with_fallback=not strict,
        ):
            subprocess_cross_os.run(
                ["npm", "install", "-g", package],
                check=True,
                timeout=300,
                stdout=status_subprocess_stdout(),
            )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        message = f"Failed to install {spec['display']} automatically."
        if strict:
            raise RuntimeError(message) from exc
        print_warning(f"{message} Continuing without it.")
        return False

    if not shutil.which(binary):
        message = f"{spec['display']} install completed, but `{binary}` is still not on PATH."
        if strict:
            raise RuntimeError(message)
        print_warning(f"{message} Continuing without it.")
        return False

    return True


def _off_path_binary(tool: str) -> str | None:
    """The binary an agent with its own installer put where PATH may not reach yet."""
    resolver = getattr(_MODULES[tool], "resolve_binary", None)
    return resolver() if callable(resolver) else None


def _installed_off_path(tool: str) -> bool:
    return _off_path_binary(tool) is not None


def _run_native_installer(tool: str, installer: Callable[[], None], *, strict: bool) -> bool:
    """Install ``tool`` with its module's own installer, for agents not published on npm."""
    spec = TOOL_SPECS[tool]
    print_section("Bootstrap")
    print_warning(f"`{spec['binary']}` was not found. Installing {spec['display']}...")
    try:
        with metrics.measure(
            metrics.DEPENDENCY_INSTALL_DURATION_MS,
            operation=metrics.DEPENDENCY_INSTALL_OPERATION,
            dependency=tool,
            action="install",
            continued_with_fallback=not strict,
        ):
            installer()
    except (RuntimeError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        message = f"Failed to install {spec['display']} automatically: {exc}"
        if strict:
            raise RuntimeError(message) from exc
        print_warning(f"{message} Continuing without it.")
        return False
    agent_version.cache_clear()
    if not (shutil.which(spec["binary"]) or _installed_off_path(tool)):
        message = f"{spec['display']} install completed, but `{spec['binary']}` was not found."
        if strict:
            raise RuntimeError(message)
        print_warning(f"{message} Continuing without it.")
        return False
    return True


def _install_hint(tool: str) -> str:
    hint = getattr(_MODULES[tool], "INSTALL_HINT", None)
    if isinstance(hint, str):
        return hint
    return f"Install it with `npm install -g {TOOL_SPECS[tool]['package']}`"


def ensure_tool_binary_available(tool: str) -> None:
    spec = TOOL_SPECS[tool]
    binary = spec["binary"]
    if shutil.which(binary) or _installed_off_path(tool):
        return
    raise RuntimeError(
        f"{spec['display']} is not installed (`{binary}` was not found on PATH). "
        f"{_install_hint(tool)} or run `ug configure` to try automatic installation."
    )


def tool_binary_installed(tool: str) -> bool:
    """True when the agent's CLI binary is on PATH. Read-only — for ``ucode doctor``."""
    return bool(shutil.which(TOOL_SPECS[tool]["binary"])) or _installed_off_path(tool)


def update_tool_binary(tool: str) -> bool:
    """Install the latest agent CLI, returning True on success. Public entry
    point over the internal updater so ``ucode doctor`` can apply the fix."""
    return _update_installed_tool_binary(tool)


def tool_version_error(tool: str) -> str | None:
    """Return an active minimum-version blocker for a configured agent."""
    return _minimum_version_error(tool)


@metrics.timed(
    metrics.DEPENDENCY_SETUP_DURATION_MS,
    label_args={"tool": "agent", "skip_cli_version_check": "cli_version_check_skipped"},
    interactive_wait=False,
)
def ensure_bootstrap_dependencies(
    tool: str,
    *,
    skip_cli_version_check: bool = False,
) -> None:
    install_databricks_cli(skip_version_check=skip_cli_version_check)
    install_tool_binary(
        tool,
        strict=True,
    )


def default_model_for_tool(tool: str, state: dict) -> str | None:
    return _MODULES[tool].default_model(state)


def resolve_launch_model(
    tool: str,
    state: dict,
    explicit_model: str | None,
) -> tuple[dict, str | None]:
    model = explicit_model or default_model_for_tool(tool, state)
    # if model is not specified for codex, then launch with harness's default model.
    if not model and tool != "codex":
        raise RuntimeError(
            f"No models available for {tool}. Run `ug configure` to set up your workspace."
        )
    return state, model


def resolve_provider_models(
    tool: str, state: dict, provider: str | None
) -> tuple[dict | None, str | None, bool]:
    """Validate ``provider`` for ``tool`` and return the model ids to pin.

    Returns ``(provider_models, error, relayed)``. ``provider_models`` is a ``{family: model_id}``
    dict re-derived from the service's declared targets — Bedrock (provider-side slugs), Foundry
    (deployment names), API-key Anthropic, and relayed Anthropic that declares a curated allowlist
    alike — so the client uses the ids the MPS allows rather than Claude Code's defaults.
    When no family can be inferred, ``default`` pins the first compatible target instead.
    It is None when ``provider`` is None, when
    the service declares no Claude targets (e.g. an ``allow_all`` relay), or for a non-Claude (e.g.
    codex) service. ``relayed`` is True for a credential-less Anthropic subscription relay, which the
    launch path wires with the relayed overlay + refresh proxy. A non-None ``error`` means the
    provider is invalid for the tool and the caller should not launch.

    This is the *developer-configured* path (``ucode configure`` then ``ucode claude``). The *managed*
    path pins from the admin's authored manifest slots instead — see
    ``managed_resolve.managed_provider_family_models`` and its launch call site — so an admin's chosen
    versions win rather than being re-derived here.
    """
    if not provider:
        return None, None, False
    token = get_databricks_token(state["workspace"], state_cli_profile(state))
    service, error = resolve_provider_service(tool, provider, state["workspace"], token)
    if error or service is None:
        return None, error, False
    relayed = bool(service.get("relayed"))
    # Relayed services enforce their declared targets too, so map them like any Anthropic service
    # (allow_all declares none). relayed gates auth, not model reconciliation.
    # Only Claude pins per-family model ids. Codex ignores this map, and gemini resolves
    # its target through resolve_gemini_provider_model instead — so mapping their targets
    # through Claude-family logic would be meaningless (see docstring).
    if tool != "claude":
        return None, None, relayed
    targets = provider_targets_for_tool(tool, service)
    if service.get("provider_type") in MESSAGES_TRANSLATED_PROVIDER_TYPES:
        # Pin only a model the gateway serves on Messages, so the default isn't one it refuses.
        served, reason = claude_translated_targets(
            state["workspace"],
            token,
            provider,
            service,
            timeout=MESSAGES_TRANSLATED_LISTING_TIMEOUT,
            max_retries=0,
        )
        if reason:
            # A failed listing says nothing about the service's models, so don't block the launch.
            fallback = "its declared targets" if targets else "no pinned model"
            print_warning(
                f"Couldn't check which models of '{provider}' the gateway serves Claude Code "
                f"({reason}). Continuing with {fallback}; the gateway may refuse them."
            )
        elif not served:
            return (
                None,
                reason
                or (
                    f"The gateway doesn't serve Claude Code any model of '{provider}' yet. Pick "
                    "another provider, or ask an admin to approve one of its models in the "
                    "gateway's model catalog."
                ),
                relayed,
            )
        else:
            targets = served
    models = map_claude_family_models(targets)
    if not models and targets:
        models = {"default": targets[0]}
    return models or None, None, relayed


def _newest_first(model: str) -> list[int]:
    """Sort key putting the highest version first, whether dotted (`gemini-3.8-flash`, as
    provider services name targets) or dashed (`gemini-3-8-flash`); ties keep their order."""
    return [-int(part) for part in re.findall(r"\d+", model)]


def resolve_gemini_provider_model(
    state: dict,
    provider: str,
    explicit_model: str | None,
    *,
    service: dict | None = None,
    tool: str = "gemini",
    pick_newest: bool = False,
) -> tuple[str | None, str | None]:
    """Pick the Gemini model to pin for a provider-service launch of ``tool`` (a Gemini API agent).

    A Gemini Enterprise service routes by header but the request still names a
    concrete model in the URL, so one of the service's declared targets must be
    pinned. In precedence order: ``explicit_model`` (from ``--model``) when it
    names a target; the model already pinned in the env file when it is still a
    target (so a bare relaunch or reconfigure needn't re-pass ``--model``); the
    sole target when the service declares exactly one; otherwise the newest target when
    ``pick_newest`` (`ug configure`, which has no ``--model``), else ask the user to choose.
    Returns ``(model, error)``.

    Pass ``service`` to reuse an already-fetched service dict and skip the
    control-plane lookup (the launch/configure paths hold one).
    """
    if service is None:
        token = get_databricks_token(state["workspace"], state_cli_profile(state))
        service, error = resolve_provider_service(tool, provider, state["workspace"], token)
        if error or service is None:
            return None, error or f"Model provider service '{provider}' was not found."
    targets = [t for t in (service.get("targets") or []) if isinstance(t, str) and t]
    # An allow-all service serves any of its provider's models, beyond those it declares.
    allow_all = bool(service.get("allow_all_targets"))
    if tool == "antigravity":
        targets, persisted, error = antigravity.provider_launch_choices(
            state, service, provider, targets, explicit_model
        )
        if error:
            return None, error
    else:
        persisted = gemini.persisted_provider_model()
    if explicit_model:
        if explicit_model in targets or allow_all:
            return explicit_model, None
        available = ", ".join(targets) or "none"
        return None, (
            f"Model '{explicit_model}' is not a target of provider service '{provider}'. "
            f"Available: {available}."
        )
    if allow_all and persisted and not targets:
        return persisted, None
    if not targets:
        if allow_all:
            return None, (
                f"Provider service '{provider}' serves any of its provider's models; "
                "pass --model to choose one."
            )
        return None, f"Provider service '{provider}' exposes no models to launch."
    # Reuse a previously pinned target so a bare relaunch/reconfigure keeps working without
    # --model — when it is still one of the service's targets (any model, for allow-all).
    if persisted in targets or (allow_all and persisted):
        return persisted, None
    if len(targets) == 1:
        return targets[0], None
    if pick_newest:
        return min(targets, key=_newest_first), None
    return None, (
        f"Provider service '{provider}' exposes several models "
        f"({', '.join(targets)}); pass --model to choose one."
    )


def refuse_user_scope_over_managed_files(tools: list[str]) -> None:
    """Run by ``ug configure`` before any agent is configured; launches use the files present.

    When the files come from a published agent configuration, the managed run owns them, so the
    refusal doesn't apply."""
    if config_scope() != "user" or published_agent_config_used():
        return
    for tool in tools:
        if tool == AGENT_CLAUDE:
            display = "Claude Code"
            managed_paths = [claude.managed_settings_path()]
        elif tool == AGENT_CODEX:
            display = "Codex"
            primary = codex.codex_managed_config_path()
            managed_paths = [primary]
            if primary is not None:
                from ucode import managed_files as _managed_files

                if (
                    _managed_files.current_os()
                    in (_managed_files.OS.LINUX, _managed_files.OS.MACOS)
                    and _managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH != primary
                    and codex._requirements_locks_provider()
                ):
                    managed_paths.append(_managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH)
        elif tool in ("kilo", "opencode"):
            from ucode.published_agent_config import (
                _AGENT_DISPLAY,
                opencode_family_system_config_overrides_gateway,
                opencode_family_system_config_path,
            )

            # Only keys ug's own Kilo/OpenCode config owns outrank it; the admin's other keys don't.
            display = _AGENT_DISPLAY[tool]
            managed_paths = (
                [opencode_family_system_config_path(tool)]
                if opencode_family_system_config_overrides_gateway(tool)
                else []
            )
        else:
            continue
        for path in managed_paths:
            if path is not None and path.exists():
                raise RuntimeError(
                    f"`ug configure --user` can't be used while {display} managed settings exist "
                    f"at {path}; they take precedence over user settings. Run `ug configure` "
                    "without --user, run `ug revert` if ug wrote them, or ask your administrator "
                    "to remove them."
                )


def _carries_admin_native_settings(managed: dict, tool: str) -> bool:
    """Whether ``tool``'s published config carries admin native settings, machine-wide only.

    Matches the writers' readers: Claude's managed settings (``agent_native_settings`` or the
    ``claude_code`` variant), Codex's ``codex`` variant, Kilo's ``kilo`` variant and OpenCode's
    ``opencode`` variant; no other agent has any.
    """
    entry = ((managed.get("enabled_agents") or {}).get(tool)) or {}
    if tool == AGENT_CLAUDE:
        from ucode.managed_resolve import claude_native_settings

        settings = claude_native_settings(entry)
        return isinstance(settings, dict) and bool(settings)
    if tool == AGENT_CODEX:
        codex = entry.get("codex")
        return isinstance(codex, dict) and bool(codex)
    if tool in ("kilo", "opencode"):
        native = entry.get(tool)
        return isinstance(native, dict) and bool(native)
    return False


def note_user_scope_over_managed_config(
    workspace: str | None, managed: dict | None, tools: list[str]
) -> None:
    """Run by ``ug configure`` after every check that can still refuse the run, before user settings are written.

    A workspace that publishes a managed config is still applied by ``--user``, best effort: the
    enabled agents' model choices, MCP servers and skills land in this user's settings, and every
    machine-wide-only key is skipped. ``managed`` is the manifest from that read; None means no
    managed config is present. ``tools`` are the agents this run configures, so the
    skipped-native-settings list names only them.
    """
    if config_scope() != "user" or managed is None or published_agent_config_used():
        return
    native = [
        TOOL_SPECS[tool]["display"]
        for tool in tools
        if _carries_admin_native_settings(managed, tool)
    ]
    skipped = (
        f" Skipped its admin native settings for {', '.join(native)} (machine-wide only)."
        if native
        else ""
    )
    print_warning(
        f"`ug configure --user` is applying the managed config published by {workspace} to this "
        f"user's settings only.{skipped} Machine-wide settings need `ug configure --global` from "
        "an administrator."
    )


def prepare_config_reverts() -> set[str]:
    """Leave only the user's own settings in each agent's config backup, before revert restores it.

    ug's own config must not come back: for some agents it holds a token. Returns the agents
    that failed: their backups may still hold ug's config, so don't restore them."""
    failed = set()
    for tool, module in _MODULES.items():
        prepare = getattr(module, "prepare_config_revert", None)
        if not callable(prepare):
            continue
        try:
            prepare()
        except (OSError, RuntimeError) as exc:
            print_warning(f"Could not clean up {TOOL_SPECS[tool]['display']} configuration: {exc}")
            failed.add(tool)
    return failed


@metrics.timed(
    metrics.AGENT_CONFIGURATION_DURATION_MS, label_args={"tool": "agent"}, interactive_wait=False
)
def configure_tool(
    tool: str,
    state: dict,
    model: str | None = None,
    provider: str | None = None,
    provider_models: dict[str, str] | None = None,
    relayed: bool = False,
    route_root_model: str | None = None,
    custom_model: str | None = None,
    coding_agent_config_defaults: dict[str, str] | None = None,
    parent_schema: str | None = None,
    picker_catalog: AnthropicModelCatalog | None = None,
    derive_managed_model_inputs: bool = False,
    models_by_api: ProviderModels | None = None,
) -> dict:
    metrics.annotate(config_scope=config_scope())
    result: dict | tuple[dict, str]
    if tool == AGENT_CODEX:
        result = codex.write_tool_config(
            state, model, provider=provider, parent_schema=parent_schema, relayed=relayed
        )
    elif tool == AGENT_CLAUDE:
        # A Model Provider Service or parent schema routes by header and discovers models natively,
        # so the usual "model required" guard doesn't apply to either Claude source.
        if not model and not provider and not parent_schema:
            raise RuntimeError(f"A {tool} model must be selected before configuration.")
        result = claude.write_tool_config(
            state,
            model,
            provider=provider,
            provider_models=provider_models,
            relayed=relayed,
            route_root_model=route_root_model,
            custom_model=custom_model,
            coding_agent_config_defaults=coding_agent_config_defaults,
            parent_schema=parent_schema,
            picker_catalog=picker_catalog,
            derive_managed_model_inputs=derive_managed_model_inputs,
        )
    elif tool == "copilot":
        # Under a model provider service or a model location, Copilot starts on one of its models,
        # chosen at launch.
        if not model and not provider and not parent_schema:
            raise RuntimeError(f"A {tool} model must be selected before configuration.")
        result = copilot.write_tool_config(state, model)
    else:
        if models_by_api is not None:
            if tool not in PROVIDER_MODELS_TOOLS:
                raise RuntimeError(
                    f"{TOOL_SPECS[tool]['display']} can't use a provider service's models."
                )
            model = models_by_api.start
        # Every tool in this branch needs a model — including gemini under a provider,
        # which still pins the service's target model in the URL.
        if not model:
            raise RuntimeError(f"A {tool} model must be selected before configuration.")
        if tool == "gemini":
            result = gemini.write_tool_config(state, model, provider=provider)
        elif tool == "antigravity":
            result = antigravity.write_tool_config(state, model, provider=provider)
        elif tool == "pi":
            result = pi.write_tool_config(state, model, provider_models=models_by_api)
        elif tool == "kilo":
            result = kilo.write_tool_config(state, model, provider_models=models_by_api)
        else:
            result = opencode.write_tool_config(state, model, provider_models=models_by_api)
    # gemini/opencode/kilo/pi return (state, token); codex/claude/copilot/antigravity return state
    if isinstance(result, tuple):
        return result[0]
    return result


def configured_paths(tool: str, state: dict) -> list[str]:
    """The config files ug wrote for ``tool``, home-abbreviated, for the post-configure summary.

    Each agent module reports its own settings files; the OS-managed file, when one was written, is
    recorded per tool in ``state`` and appended here so every agent surfaces it uniformly."""
    module = _MODULES.get(tool)
    paths = list(module.configured_paths(state)) if hasattr(module, "configured_paths") else []
    record = (state.get("managed_file_fingerprints") or {}).get(tool)
    if isinstance(record, dict) and record.get("path"):
        paths.append(str(record["path"]))
    home = str(Path.home())
    shown: list[str] = []
    for path in paths:
        label = f"~{path[len(home) :]}" if path.startswith(home) else path
        if label not in shown:
            shown.append(label)
    return shown


def launch(
    tool: str,
    state: dict,
    tool_args: list[str],
    *,
    options: LaunchOptions,
) -> None:
    with restore_inherited_summary_setting(retain=tool == AGENT_CLAUDE):
        _MODULES[tool].launch(state, tool_args, options=options)


def check_gateway_endpoint(state: dict, tool: str) -> bool:
    """V2-only: a tool is available iff we discovered models for it."""
    if tool == "claude":
        return bool(state.get("claude_models"))
    if tool in ("opencode", "kilo"):
        return bool(state.get("opencode_models"))
    if tool == "codex":
        return bool(state.get("codex_models"))
    if tool == "gemini":
        return bool(state.get("gemini_models"))
    if tool == "antigravity":
        return bool(antigravity.model_catalog(state))
    if tool == "copilot":
        return bool(copilot.copilot_catalog(state))
    if tool == "pi":
        return (
            bool(state.get("claude_models"))
            or bool(state.get("codex_models"))
            or bool(state.get("gemini_models"))
            or bool(state.get("oss_models"))
        )
    return False


_TOOL_DISCOVERY_SOURCES: dict[str, tuple[str, ...]] = {
    "claude": ("claude",),
    "opencode": ("claude", "gemini", "oss", "codex"),
    "kilo": ("claude", "gemini", "oss", "codex"),
    "codex": ("codex",),
    "gemini": ("gemini",),
    "copilot": ("copilot",),
    "pi": ("claude", "codex", "gemini", "oss"),
    "antigravity": ("gemini",),
}


def _availability_failure_detail(tool: str, state: dict) -> str:
    reasons = state.get("_discovery_reasons") or {}
    if not reasons:
        return ""
    sources = _TOOL_DISCOVERY_SOURCES.get(tool, ())
    parts = [f"{source} discovery: {reasons[source]}" for source in sources if reasons.get(source)]
    if not parts:
        return ""
    return " (" + "; ".join(parts) + ")"


_vscode_with_copilot = True


def request_vscode_with_copilot(requested: bool = True) -> None:
    """Whether configuring Copilot in this run also sets up VS Code (``ug configure --no-vscode``
    passes ``False``)."""
    global _vscode_with_copilot
    _vscode_with_copilot = requested


def request_vscode_code(path: str | None) -> None:
    """The `code` command ``ug configure --vscode-code`` names for this run, instead of the one ug
    finds."""
    from . import vscode

    vscode.request_code(path)


def configure_vscode(state: dict, *, provider: str | None, parent_schema: str | None) -> None:
    """Set up Copilot Chat in VS Code with the models the Copilot CLI was configured with, or remove
    an earlier setup when the workspace's managed config turns VS Code off."""
    if state.get("copilot_vscode_integration") is False:
        _remove_vscode_for_managed_config(state)
        return
    if not _vscode_with_copilot:
        return
    if is_dry_run():
        print_note("Dry run: VS Code isn't changed.")
        return
    from . import vscode

    vscode.configure(state, provider=provider, location=parent_schema)


def _remove_vscode_for_managed_config(state: dict) -> None:
    if is_dry_run():
        print_note("Dry run: VS Code isn't changed.")
        return
    from . import vscode

    removed = vscode.revert(state) == "removed"
    print_note(
        "This workspace's managed configuration turns off GitHub Copilot in VS Code, so "
        + ("the VS Code extension was removed." if removed else "VS Code was skipped.")
    )


def configure_copilot_seat_relay(state: dict, *, provider: str | None) -> None:
    """Set up ug's GitHub Copilot seat relay in its background service when ``provider`` relays a
    GitHub Copilot seat: the Copilot CLI, VS Code and the app all send their calls there. Any other
    provider takes it out, after the app's managed ``copilotInferenceUrl``."""
    from ucode import copilot_seat_relay

    if is_dry_run():
        return
    try:
        seat = provider is not None and copilot.uses_seat_relay(state, provider)
    except (OSError, RuntimeError) as exc:
        print_warning(f"Skipped ug's GitHub Copilot seat relay: {exc}")
        return
    if provider is not None and seat:
        if problem := copilot_seat_relay.configure(state, provider):
            print_warning(
                f"ug's GitHub Copilot seat relay isn't serving {provider}: {problem}. GitHub "
                "Copilot sessions through it won't start until `ug configure --agents copilot` "
                "succeeds."
            )
        return
    if copilot_seat_relay.load_config() is None:
        return
    from ucode.agents.desktop import copilot_inference_url

    if copilot_inference_url.remove().startswith("failed"):
        return
    copilot_seat_relay.remove()


def configure_copilot_app(state: dict, *, provider: str | None, parent_schema: str | None) -> None:
    """Install ug's plugin in the GitHub Copilot desktop app when it is installed."""
    from ucode.agents.desktop import setup as desktop_setup

    if not desktop_setup.copilot_app_installed():
        print_note("GitHub Copilot app: not found, skipped.")
        return
    desktop_setup.configure_copilot_app(state, provider=provider, location=parent_schema)


def configure_single_tool(
    tool: str,
    state: dict,
    *,
    parent_schema: str | None = None,
    provider: str | None = None,
    with_vscode: bool = False,
    requested_model: str | None = None,
) -> dict:
    """Check availability, configure, and persist state for one tool only. ``with_vscode`` also
    sets up VS Code after Copilot. ``requested_model`` is as in :func:`_configure_one`."""
    parent_schema = parent_schema or _persisted_model_location(tool, state, provider)
    provider = None if parent_schema else provider or get_provider_service(state, tool)
    # A Model Provider Service or parent schema routes through the same gateway and pins no
    # globally discovered Databricks model, so the availability check doesn't apply.
    if not provider and not parent_schema:
        with spinner(f"Checking {TOOL_SPECS[tool]['display']} availability..."):
            ok = check_gateway_endpoint(state, tool)
        if not ok:
            detail = _availability_failure_detail(tool, state)
            raise RuntimeError(
                f"{TOOL_SPECS[tool]['display']} is not available on this workspace.{detail}"
            )
    with managed_write_batch(_managed_settings_displays([tool])):
        state = _configure_one(
            tool, state, provider, parent_schema=parent_schema, requested_model=requested_model
        )
    if tool == AGENT_COPILOT:
        # Every Copilot launch through a seat relay needs it, the first-run auto-configure too.
        configure_copilot_seat_relay(state, provider=provider)
    if with_vscode and tool == AGENT_COPILOT:
        configure_vscode(state, provider=provider, parent_schema=parent_schema)
        configure_copilot_app(state, provider=provider, parent_schema=parent_schema)
    available_tools = list(set((state.get("available_tools") or []) + [tool]))
    state["available_tools"] = available_tools
    save_state(state)
    return state


def _persisted_model_location(tool: str, state: dict, provider: str | None) -> str | None:
    """The model location ``ug configure`` saved for ``tool``, unless a provider is in play.

    Only ``MODEL_LOCATION_TOOLS`` discover models by parent schema; an explicit or persisted
    provider keeps the source it names.
    """
    if tool not in MODEL_LOCATION_TOOLS or provider or get_provider_service(state, tool):
        return None
    return get_model_location(state, tool)


def _configure_one(
    tool: str,
    state: dict,
    provider: str | None,
    *,
    parent_schema: str | None = None,
    requested_model: str | None = None,
) -> dict:
    """Write one tool's config, routing through ``provider`` when set.

    ``requested_model`` is the ``--model`` of the launch that configures ``tool`` for the first
    time; only the ``PROVIDER_MODELS_TOOLS`` use it."""
    if parent_schema:
        return configure_tool(tool, state, parent_schema=parent_schema)
    if provider:
        if tool in GEMINI_API_TOOLS:
            # Gemini pins a concrete target in the URL, so configure must resolve one now —
            # unlike claude/codex, its config writer requires a model. This also validates the
            # service in a single lookup (no resolve_provider_models family map for gemini).
            # Configure has no --model, so a multi-target service starts on its newest model;
            # `--model` at launch still picks any other target.
            model, error = resolve_gemini_provider_model(
                state, provider, None, tool=tool, pick_newest=True
            )
            if error:
                raise RuntimeError(error)
            return configure_tool(tool, state, model, provider=provider)
        if tool in PROVIDER_MODELS_TOOLS:
            models_by_api = resolve_provider_models_by_api(tool, state, provider, requested_model)
            return configure_tool(tool, state, provider=provider, models_by_api=models_by_api)
        provider_models, error, relayed = resolve_provider_models(tool, state, provider)
        if error:
            raise RuntimeError(error)
        return configure_tool(
            tool, state, None, provider=provider, provider_models=provider_models, relayed=relayed
        )
    if tool == "codex":
        return configure_tool(
            "codex",
            state,
            relayed=codex.use_model_service_relay(
                state, configuring=True, selected_model=None, selected_only=False
            ).relayed,
        )
    state, model = resolve_launch_model(tool, state, None)
    if tool == AGENT_CLAUDE:
        # `ug configure` writes the managed model keys a plain launch would. A static list that
        # names a subscription-relayed model service needs the relayed launch (credential swap).
        return configure_tool(
            tool,
            state,
            model,
            relayed=claude.static_models_need_subscription_relay(state, configuring=True),
            derive_managed_model_inputs=True,
        )
    return configure_tool(tool, state, model)


def configure_selected_tools(
    state: dict,
    tools: list[str],
    *,
    install_ai_tools: bool = True,
    parent_schemas: dict[str, str] | None = None,
    providers: dict[str, str] | None = None,
) -> dict:
    """Configure the given tools. Caller is responsible for ensuring each tool
    is available on the workspace.

    Merges newly-configured tools into state['available_tools'] rather than
    replacing it, so a previously-configured tool the user didn't pick this
    run is preserved.

    One agent failing to configure warns and is skipped rather than aborting
    the rest, so a single broken harness can't block configuring the others.
    Only tools that configured cleanly are recorded as available.
    """
    configured: list[str] = []
    with managed_write_batch(_managed_settings_displays(tools)):
        for tool in tools:
            # An explicit provider displaces a saved model location, as on the picker.
            explicit_provider = (providers or {}).get(tool)
            parent_schema = (parent_schemas or {}).get(tool) or _persisted_model_location(
                tool, state, explicit_provider
            )
            provider = (
                None if parent_schema else explicit_provider or get_provider_service(state, tool)
            )
            try:
                state = _configure_one(tool, state, provider, parent_schema=parent_schema)
            except Exception as exc:  # noqa: BLE001 -- surface any harness failure as a warning
                print_warning(
                    f"Could not configure {TOOL_SPECS[tool]['display']}: {exc}. Continuing."
                )
                continue
            configured.append(tool)
            # `ug configure` sets up Copilot Chat in VS Code along with the Copilot CLI.
            if tool == AGENT_COPILOT:
                configure_copilot_seat_relay(state, provider=provider)
                configure_vscode(state, provider=provider, parent_schema=parent_schema)
                configure_copilot_app(state, provider=provider, parent_schema=parent_schema)

    existing = state.get("available_tools") or []
    state["available_tools"] = sorted(set(existing) | set(configured))
    save_state(state)
    state["last_configured_tools"] = configured
    if install_ai_tools:
        install_databricks_ai_tools_for_agents(configured, state)
    return state


def _managed_settings_displays(tools: list[str]) -> list[str]:
    return [TOOL_SPECS[tool]["display"] for tool in tools if tool in _MANAGED_SETTINGS_TOOLS]


def configure_all_tools(state: dict) -> dict:
    """Discover available tools on the workspace and configure all of them.

    Thin wrapper retained for callers that want the legacy "configure
    everything that works" behavior.
    """
    available_tools: list[str] = []
    unavailable_tools: list[str] = []

    for tool in TOOL_SPECS:
        with spinner(f"Checking {TOOL_SPECS[tool]['display']} availability..."):
            ok = check_gateway_endpoint(state, tool)
        if ok:
            available_tools.append(tool)
        else:
            unavailable_tools.append(tool)

    for tool in unavailable_tools:
        print_err(f"{TOOL_SPECS[tool]['display']} is not available on this workspace")

    return configure_selected_tools(state, available_tools)


def ensure_provider_state(tool: str) -> dict:
    """Validate that workspace + tool are configured. Caller is expected to
    handle auth (typically via `configure_shared_state` immediately after)."""
    state = load_state()
    workspace = state.get("workspace")
    if not workspace:
        raise RuntimeError("No workspace configured. Run `ug configure` first.")
    available_tools = state.get("available_tools") or []
    if tool not in available_tools:
        raise RuntimeError(
            f"{TOOL_SPECS[tool]['display']} is not available on this workspace. "
            f"Run `ug configure` to set up your agents."
        )
    return state
