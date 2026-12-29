"""OpenCode agent: writes opencode.json with Databricks-backed providers."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from contextlib import suppress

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
from ucode.ui import spinner

from . import opencode_family
from .args import LaunchOptions, explicit_model_arg_value, has_explicit_model_arg
from .provider_models import ProviderModels

OPENCODE_XDG_CONFIG_HOME = APP_DIR / "opencode-xdg"
OPENCODE_CONFIG_DIR = OPENCODE_XDG_CONFIG_HOME / "opencode"
OPENCODE_CONFIG_PATH = OPENCODE_CONFIG_DIR / "opencode.json"
OPENCODE_BACKUP_PATH = APP_DIR / "opencode-config.backup.json"
OPENCODE_AUTH_PLUGIN_PATH = OPENCODE_CONFIG_DIR / "plugin" / "ucode-auth.js"
OPENCODE_NPM_PACKAGE = "opencode-ai"
MINIMUM_OPENCODE_VERSION = (1, 0, 220)
MINIMUM_OPENCODE_VERSION_TEXT = "1.0.220"
# The first version whose config can turn off `thinking.block_binding`.
BLOCK_BINDING_OPT_OUT_VERSION = (1, 18, 27)

# Left for a day after an install that failed or timed out, so an unreachable npm registry doesn't
# cost the extra wait on every launch.
_INSTALL_FAILED_PATH = APP_DIR / "opencode-plugin-install-failed"
_INSTALL_RETRY_SECONDS = 24 * 60 * 60
_PLUGIN_INSTALL_TIMEOUT_SECONDS = 180

SPEC: ToolSpec = {
    "binary": "opencode",
    # npm's `latest` tag currently points at an old 0.0.0 beta. Stay on the
    # stable v1 line for both fresh installs and updates.
    "package": f"{OPENCODE_NPM_PACKAGE}@1",
    "display": "OpenCode",
    "config_path": OPENCODE_CONFIG_PATH,
    "backup_path": OPENCODE_BACKUP_PATH,
}

PROVIDER_KEYS: list[list[str]] = opencode_family.provider_keys()


_SETTINGS = opencode_family.FamilySettings(
    display="OpenCode",
    default_model_state_key="opencode_default_model",
    empty_models_hint=None,
    tool="opencode",
)

_parse_version = opencode_family.parse_version


def _minimum_version_message() -> str | None:
    return opencode_family.minimum_version_message(
        _SETTINGS,
        agent_version(SPEC["binary"]),
        MINIMUM_OPENCODE_VERSION,
        MINIMUM_OPENCODE_VERSION_TEXT,
    )


def minimum_version_error() -> str | None:
    return opencode_family.minimum_version_error(_minimum_version_message(), SPEC["package"])


def _uses_v2_plugin_api() -> bool:
    parsed = _parse_version(agent_version(SPEC["binary"]))
    return parsed is not None and parsed[0] >= 2


def render_auth_plugin(state: dict, *, v2: bool = False) -> str:
    """Render the local OpenCode plugin that refreshes Databricks auth on demand."""
    return opencode_family.render_auth_plugin(state, v2=v2)


def write_auth_plugin(state: dict) -> None:
    """Install the auto-discovered hook in ucode's isolated OpenCode config."""
    # Derive the path so tests that redirect OPENCODE_CONFIG_PATH stay isolated.
    # OpenCode 2 still discovers the singular `plugin/` directory.
    path = OPENCODE_CONFIG_PATH.parent / "plugin" / OPENCODE_AUTH_PLUGIN_PATH.name
    write_text_file(path, render_auth_plugin(state, v2=_uses_v2_plugin_api()))


_resolve_model_selector = opencode_family.resolve_model_selector


def resolve_explicit_model(model: str, state: dict) -> str:
    """Resolve and validate a model explicitly selected for an OpenCode launch."""
    return opencode_family.resolve_explicit_model(_SETTINGS, model, state)


def _claude_options(provider_models: ProviderModels | None) -> dict[str, object]:
    """Options for the Claude models of a provider that refuses a field OpenCode sends.

    From Claude 5.1 on, OpenCode adds `thinking.block_binding`, and Bedrock answers it with HTTP 400
    "Extra inputs are not permitted". Older versions of OpenCode would fail on the opt-out."""
    if provider_models is None or provider_models.provider_type != "amazon_bedrock":
        return {}
    version = _parse_version(agent_version(SPEC["binary"]))
    if version is None or not BLOCK_BINDING_OPT_OUT_VERSION <= version < (2, 0, 0):
        return {}
    return {"thinking": {"blockBinding": False}}


def render_overlay(
    model: str,
    token: str,
    opencode_base_urls: dict[str, str],
    opencode_models: dict[str, list[str]],
    *,
    provider_models: ProviderModels | None = None,
) -> tuple[dict, list[list[str]]]:
    """Return (overlay, managed_key_paths) for opencode.json."""
    return opencode_family.render_overlay(
        model,
        token,
        opencode_base_urls,
        opencode_models,
        user_agent=ucode_user_agent(ug_version(), f"opencode/{agent_version('opencode')}"),
        limits={"oss": model_token_limits},
        provider_models=provider_models,
        claude_options=_claude_options(provider_models),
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
        config_path=OPENCODE_CONFIG_PATH,
        backup_path=OPENCODE_BACKUP_PATH,
        get_token=get_databricks_token,
        render_overlay=render_overlay,
        write_auth_plugin=write_auth_plugin,
        save_state=save_state,
        build_base_urls=build_opencode_base_urls,
        provider_models=provider_models,
    )
    if explicit_managed_writes():
        # Local import: published_agent_config imports the agents package while it loads.
        from ucode.published_agent_config import reconcile_opencode_native_config

        reconcile_opencode_native_config(state)
    return result


build_mcp_server_entry = opencode_family.build_mcp_server_entry


def prepare_config_revert() -> None:
    """Leave only the user's own settings for revert to restore; ug's config holds a token."""
    opencode_family.prepare_config_revert(
        OPENCODE_CONFIG_PATH,
        OPENCODE_BACKUP_PATH,
        OPENCODE_CONFIG_PATH.parent / "plugin" / OPENCODE_AUTH_PLUGIN_PATH.name,
    )


def write_mcp_server_config(name: str, argv: list[str]) -> bool:
    return opencode_family.write_mcp_server_config(
        name, argv, config_path=OPENCODE_CONFIG_PATH, backup_path=OPENCODE_BACKUP_PATH
    )


def remove_mcp_server_config(name: str) -> bool:
    return opencode_family.remove_mcp_server_config(name, config_path=OPENCODE_CONFIG_PATH)


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to OpenCode's `mcp` table in a single read-modify-write. Returns the names actually removed."""
    return opencode_family.write_user_mcp_servers(
        add, remove, config_path=OPENCODE_CONFIG_PATH, backup_path=OPENCODE_BACKUP_PATH
    )


def default_model(state: dict) -> str | None:
    return opencode_family.default_model(_SETTINGS, state)


def _configure_launch(
    state: dict, model: str | None = None, provider_models: ProviderModels | None = None
) -> str:
    model = provider_models.start if provider_models else model or default_model(state)
    if not model:
        raise RuntimeError("No OpenCode model is configured.")
    _, token = write_tool_config(state, model, provider_models=provider_models)
    return token


def build_runtime_env(token: str, state: dict | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["OAUTH_TOKEN"] = token
    env["XDG_CONFIG_HOME"] = str(OPENCODE_XDG_CONFIG_HOME)
    return env


def _in_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _plugin_package_installed() -> bool:
    """Whether the two things OpenCode itself checks are there; a finished install leaves both."""
    folder = OPENCODE_CONFIG_PATH.parent
    return (folder / "node_modules").exists() and (folder / "package-lock.json").exists()


def _install_failed_recently() -> bool:
    try:
        age = time.time() - _INSTALL_FAILED_PATH.stat().st_mtime
    except OSError:
        return False
    return age < _INSTALL_RETRY_SECONDS


def _load_config_in_opencode(env: dict[str, str]) -> None:
    """Run `opencode debug config`, but wait only so long for it.

    After a timeout it is left to finish. OpenCode takes a lock per folder to install, so the
    launch waits for that install instead of starting a second one. Killing it would leave the lock
    behind, and the launch would then wait about a minute for the lock to expire.
    """
    # The output holds the resolved config, including the token, so it is discarded.
    process = subprocess_cross_os.popen(
        [SPEC["binary"], "debug", "config"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    returncode = process.wait(timeout=_PLUGIN_INSTALL_TIMEOUT_SECONDS)
    if returncode:
        raise subprocess.CalledProcessError(returncode, process.args)


def install_plugin_package(env: dict[str, str], tool_args: list[str]) -> None:
    """Show progress while OpenCode installs its plugin package, before its screen opens.

    OpenCode installs `@opencode-ai/plugin` into a new config folder and, because ug adds a plugin,
    holds the first message until that finishes. Its full-screen view would hide anything ug prints
    about the wait. `debug config` loads the config, which does the same install, and exits. Any
    failure leaves the install to the launch itself.
    """
    if _plugin_package_installed() or _install_failed_recently() or not _in_terminal():
        return
    if {"-h", "--help", "-v", "--version"}.intersection(tool_args):
        return
    try:
        with (
            metrics.measure(
                metrics.DEPENDENCY_INSTALL_DURATION_MS,
                operation=metrics.DEPENDENCY_INSTALL_OPERATION,
                dependency="opencode_plugin",
                action="install",
                continued_with_fallback=True,
            ),
            spinner("First launch: OpenCode is installing a package. This can take a minute..."),
        ):
            _load_config_in_opencode(env)
            # OpenCode exits normally even when npm failed.
            if not _plugin_package_installed():
                raise OSError("OpenCode did not install its plugin package.")
        _INSTALL_FAILED_PATH.unlink(missing_ok=True)
    except (OSError, subprocess.SubprocessError):
        with suppress(OSError):
            _INSTALL_FAILED_PATH.touch()


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    """Launch OpenCode with the selected model and on-demand token refresh."""
    model = explicit_model_arg_value(tool_args) or options.user_pinned_model
    provider_models = options.provider_models
    if model is not None:
        # `start` is the requested model, already checked against the provider service.
        model = (
            opencode_family.provider_model_selector(provider_models)
            if provider_models
            else resolve_explicit_model(model, state)
        )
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

    install_plugin_package(env, tool_args)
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
