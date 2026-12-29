"""Kilo agent: writes kilo.json with Databricks-backed providers.

Kilo CLI (@kilocode/cli) is a fork of OpenCode; it shares OpenCode's config
schema, provider model, and plugin system. This module mirrors opencode.py,
reading the same discovered `opencode_models` view from state, and isolating
Kilo via XDG_CONFIG_HOME (verified on kilo 7.3.1/7.4.1: Kilo reads only
$XDG_CONFIG_HOME/kilo/ and ignores the user's real ~/.config/kilo)."""

from __future__ import annotations

import os
import signal

from ucode import metrics
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    write_text_file,
)
from ucode.databricks import (
    build_opencode_base_urls,
    get_databricks_token,
    model_token_limits,
)
from ucode.managed_files import explicit_managed_writes
from ucode.os_compatibility import subprocess_cross_os
from ucode.state import save_state
from ucode.telemetry import agent_version, ucode_user_agent, ug_version

from . import opencode_family
from .args import LaunchOptions, explicit_model_arg_value, has_explicit_model_arg
from .provider_models import ProviderModels

KILO_XDG_CONFIG_HOME = APP_DIR / "kilo-xdg"
KILO_CONFIG_DIR = KILO_XDG_CONFIG_HOME / "kilo"
KILO_CONFIG_PATH = KILO_CONFIG_DIR / "kilo.json"
KILO_BACKUP_PATH = APP_DIR / "kilo-config.backup.json"
KILO_AUTH_PLUGIN_PATH = KILO_CONFIG_DIR / "plugin" / "ucode-auth.js"
KILO_NPM_PACKAGE = "@kilocode/cli"
# Minimum Kilo version based on tests is 7.3.1
MINIMUM_KILO_VERSION = (7, 3, 1)
MINIMUM_KILO_VERSION_TEXT = "7.3.1"

SPEC: ToolSpec = {
    "binary": "kilo",
    "package": f"{KILO_NPM_PACKAGE}@7",
    "display": "Kilo",
    "config_path": KILO_CONFIG_PATH,
    "backup_path": KILO_BACKUP_PATH,
}

PROVIDER_KEYS: list[list[str]] = opencode_family.provider_keys()


_SETTINGS = opencode_family.FamilySettings(
    display="Kilo",
    default_model_state_key="kilo_default_model",
    empty_models_hint=(
        "Run `ug configure --agent kilo` to discover models, then choose a "
        "discovered model id or pass a provider/model selector."
    ),
    tool="kilo",
)

_parse_version = opencode_family.parse_version


def _minimum_version_message() -> str | None:
    return opencode_family.minimum_version_message(
        _SETTINGS,
        agent_version(SPEC["binary"]),
        MINIMUM_KILO_VERSION,
        MINIMUM_KILO_VERSION_TEXT,
    )


def minimum_version_error() -> str | None:
    return opencode_family.minimum_version_error(_minimum_version_message(), SPEC["package"])


def render_auth_plugin(state: dict) -> str:
    """Render the local Kilo plugin that refreshes Databricks auth on demand."""
    # Kilo stays on the V1 entrypoint.
    return opencode_family.render_auth_plugin(state, v2=False)


def write_auth_plugin(state: dict) -> None:
    """Install the auto-discovered hook in ucode's isolated Kilo config."""
    # Derive the path so tests that redirect KILO_CONFIG_PATH stay isolated.
    path = KILO_CONFIG_PATH.parent / "plugin" / KILO_AUTH_PLUGIN_PATH.name
    write_text_file(path, render_auth_plugin(state))


_resolve_model_selector = opencode_family.resolve_model_selector


def resolve_explicit_model(model: str, state: dict) -> str:
    """Resolve and validate a model explicitly selected for a Kilo launch."""
    return opencode_family.resolve_explicit_model(_SETTINGS, model, state)


def render_overlay(
    model: str,
    token: str,
    opencode_base_urls: dict[str, str],
    opencode_models: dict[str, list[str]],
    *,
    provider_models: ProviderModels | None = None,
) -> tuple[dict, list[list[str]]]:
    """Return (overlay, managed_key_paths) for kilo.json."""
    return opencode_family.render_overlay(
        model,
        token,
        opencode_base_urls,
        opencode_models,
        user_agent=ucode_user_agent(ug_version(), f"kilo/{agent_version('kilo')}"),
        limits={"oss": model_token_limits},
        provider_models=provider_models,
    )


def write_tool_config(
    state: dict,
    model: str,
    token: str | None = None,
    *,
    provider_models: ProviderModels | None = None,
) -> tuple[dict, str]:
    result = opencode_family.write_tool_config(
        _SETTINGS,
        state,
        model,
        token,
        config_path=KILO_CONFIG_PATH,
        backup_path=KILO_BACKUP_PATH,
        get_token=get_databricks_token,
        render_overlay=render_overlay,
        write_auth_plugin=write_auth_plugin,
        save_state=save_state,
        build_base_urls=build_opencode_base_urls,
        provider_models=provider_models,
    )
    if explicit_managed_writes():
        # Local import: published_agent_config imports the agents package while it loads.
        from ucode.published_agent_config import reconcile_kilo_native_config

        reconcile_kilo_native_config(state)
    return result


build_mcp_server_entry = opencode_family.build_mcp_server_entry


def prepare_config_revert() -> None:
    """Leave only the user's own settings for revert to restore; ug's config holds a token."""
    opencode_family.prepare_config_revert(
        KILO_CONFIG_PATH,
        KILO_BACKUP_PATH,
        KILO_CONFIG_PATH.parent / "plugin" / KILO_AUTH_PLUGIN_PATH.name,
    )


def write_mcp_server_config(name: str, argv: list[str]) -> bool:
    return opencode_family.write_mcp_server_config(
        name, argv, config_path=KILO_CONFIG_PATH, backup_path=KILO_BACKUP_PATH
    )


def remove_mcp_server_config(name: str) -> bool:
    return opencode_family.remove_mcp_server_config(name, config_path=KILO_CONFIG_PATH)


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to Kilo's `mcp` table in a single read-modify-write. Returns the names actually removed."""
    return opencode_family.write_user_mcp_servers(
        add, remove, config_path=KILO_CONFIG_PATH, backup_path=KILO_BACKUP_PATH
    )


def default_model(state: dict) -> str | None:
    return opencode_family.default_model(_SETTINGS, state)


def _configure_launch(
    state: dict, model: str | None = None, provider_models: ProviderModels | None = None
) -> str:
    model = provider_models.start if provider_models else model or default_model(state)
    if not model:
        raise RuntimeError("No Kilo model is configured.")
    _, token = write_tool_config(state, model, provider_models=provider_models)
    return token


def _require_allowed_model(selector: str, provider_models: ProviderModels) -> None:
    """Stop a provider launch whose model Kilo's machine-wide allow-list hides."""
    # Local import: published_agent_config imports the agents package while it loads.
    from ucode.published_agent_config import opencode_family_model_hidden_by

    path = opencode_family_model_hidden_by("kilo", selector)
    if path is not None:
        raise RuntimeError(
            f"Kilo can't use '{provider_models.start}' of '{provider_models.service}': it isn't on "
            f"the list of allowed models in {path}. If that list is from another workspace, run "
            "`ug configure --agent kilo` to update it. Otherwise ask your administrator to add "
            "the model."
        )


def _with_model_arg(tool_args: list[str], selector: str) -> list[str]:
    """``tool_args`` with every ``--model`` before ``--`` replaced by one for ``selector``."""
    end = tool_args.index("--") if "--" in tool_args else len(tool_args)
    kept: list[str] = []
    index = 0
    while index < end:
        arg = tool_args[index]
        if arg in {"--model", "-m"}:
            index += 1 if index + 1 < end and not tool_args[index + 1].startswith("-") else 0
        elif not arg.startswith(("--model=", "-m")):
            kept.append(arg)
        index += 1
    return [*kept, "--model", selector, *tool_args[end:]]


def build_runtime_env(token: str, state: dict | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["OAUTH_TOKEN"] = token
    # Isolation: like OpenCode, Kilo honors XDG_CONFIG_HOME. Pointing it at our
    # private dir makes Kilo read ONLY $XDG_CONFIG_HOME/kilo/ and ignore the user's
    # real ~/.config/kilo. Verified on kilo 7.3.1/7.4.1: config() plugin hook fires
    # (token refresh works) and `kilo mcp list` sees only our managed servers.
    # Note: KILO_CONFIG merely MERGES on top of the real config (not exclusive), so
    # it is not used for isolation.
    env["XDG_CONFIG_HOME"] = str(KILO_XDG_CONFIG_HOME)
    return env


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    """Launch Kilo with the selected model and on-demand token refresh."""
    model = explicit_model_arg_value(tool_args) or options.user_pinned_model
    provider_models = options.provider_models
    if provider_models is not None:
        # `start` is the requested model, already checked against the provider service.
        selector = opencode_family.provider_model_selector(provider_models)
        _require_allowed_model(selector, provider_models)
        if model is not None:
            # A forwarded `--model` holds the provider's own id, which Kilo would misread.
            tool_args = _with_model_arg(tool_args, selector)
    elif model is not None:
        model = resolve_explicit_model(model, state)
    token = _configure_launch(state, model, provider_models)
    env = build_runtime_env(token, state)

    if model is not None and not has_explicit_model_arg(tool_args):
        try:
            separator = tool_args.index("--")
        except ValueError:
            separator = len(tool_args)
        tool_args = [
            *tool_args[:separator],
            "--model",
            model,
            *tool_args[separator:],
        ]

    metrics.agent_handoff()
    proc = subprocess_cross_os.popen([SPEC["binary"], *tool_args], env=env)
    try:
        returncode = proc.wait()
    except KeyboardInterrupt:
        proc.send_signal(signal.SIGINT)
        returncode = proc.wait()

    raise SystemExit(returncode)


def validate_cmd(binary: str) -> list[str]:
    return [binary, "run", "say hi in 5 words or less"]
