"""OpenCode agent: writes opencode.json with Databricks-backed providers."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

from ucode import metrics
from ucode.config_io import (
    APP_DIR,
    ToolSpec,
    read_json_safe,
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

OPENCODE_XDG_CONFIG_HOME = APP_DIR / "opencode-xdg"
OPENCODE_CONFIG_DIR = OPENCODE_XDG_CONFIG_HOME / "opencode"
OPENCODE_CONFIG_PATH = OPENCODE_CONFIG_DIR / "opencode.json"
OPENCODE_BACKUP_PATH = APP_DIR / "opencode-config.backup.json"
OPENCODE_AUTH_PLUGIN_PATH = OPENCODE_CONFIG_DIR / "plugin" / "ucode-auth.js"
OPENCODE_NPM_PACKAGE = "opencode-ai"
MINIMUM_OPENCODE_VERSION = (1, 0, 220)
MINIMUM_OPENCODE_VERSION_TEXT = "1.0.220"

# OpenCode installs `@opencode-ai/plugin` (about 100 MB) into every config folder, and waits for it
# before the first message whenever a local plugin exists. ug's auth plugin is one but doesn't use
# the package. OpenCode skips the install when `node_modules` exists and `package-lock.json` lists
# the package. That is undocumented, so ug relies on it only for the versions it was tested with.
PLUGIN_INSTALL_SKIP_VERSIONS = frozenset({(1, 19, 6)})
_PLUGIN_PACKAGE = "@opencode-ai/plugin"
_SKIP_LOCK_TEXT = (
    json.dumps(
        {"name": "ug-skip-install", "packages": {"": {"dependencies": {_PLUGIN_PACKAGE: "*"}}}}
    )
    + "\n"
)
_SKIP_MARKER_NAME = ".ug-skip-install"

# Left after an install that failed or timed out, so an unreachable npm registry costs the extra
# wait once, not on every launch.
_INSTALL_FAILED_PATH = APP_DIR / "opencode-plugin-install-failed"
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


def _only_ug_files(folder: Path) -> bool:
    """Whether nothing in OpenCode's private config folder could need the plugin package."""
    allowed = {OPENCODE_CONFIG_PATH.name, "plugin", ".gitignore"}
    # The skip's own files, which the caller recognizes by content.
    allowed |= {"node_modules", "package-lock.json"}
    if any(path.name not in allowed for path in folder.iterdir()):
        return False
    plugins = {path.name for path in (folder / "plugin").iterdir()}
    return plugins == {OPENCODE_AUTH_PLUGIN_PATH.name} and not read_json_safe(
        OPENCODE_CONFIG_PATH
    ).get("plugin")


def update_plugin_install_skip() -> None:
    """Let OpenCode skip its plugin package install while only ug's files need loading.

    A user's own plugin or tool may import the package, so any other file, an untested OpenCode
    version or an error leaves the normal install in place. ug removes only a lock file it wrote:
    without it, OpenCode installs the package on this launch.
    """
    folder = OPENCODE_CONFIG_PATH.parent
    lock = folder / "package-lock.json"
    modules = folder / "node_modules"
    try:
        ours = lock.is_file() and lock.read_text(encoding="utf-8") == _SKIP_LOCK_TEXT
        tested = _parse_version(agent_version(SPEC["binary"])) in PLUGIN_INSTALL_SKIP_VERSIONS
        if tested and _only_ug_files(folder):
            if not modules.exists() and (ours or not lock.exists()):
                # The lock goes first: a lock without `node_modules` still installs normally.
                lock.write_text(_SKIP_LOCK_TEXT, encoding="utf-8")
                modules.mkdir()
                (modules / _SKIP_MARKER_NAME).touch()
        elif ours:
            lock.unlink()
    except (OSError, ValueError):
        return


_resolve_model_selector = opencode_family.resolve_model_selector


def resolve_explicit_model(model: str, state: dict) -> str:
    """Resolve and validate a model explicitly selected for an OpenCode launch."""
    return opencode_family.resolve_explicit_model(_SETTINGS, model, state)


def render_overlay(
    model: str,
    token: str,
    opencode_base_urls: dict[str, str],
    opencode_models: dict[str, list[str]],
) -> tuple[dict, list[list[str]]]:
    """Return (overlay, managed_key_paths) for opencode.json."""
    return opencode_family.render_overlay(
        model,
        token,
        opencode_base_urls,
        opencode_models,
        user_agent=ucode_user_agent(ug_version(), f"opencode/{agent_version('opencode')}"),
        limits={"oss": model_token_limits},
    )


def write_tool_config(
    state: dict,
    model: str,
    token: str | None = None,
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
    )
    if explicit_managed_writes():
        # Local import: published_agent_config imports the agents package while it loads.
        from ucode.published_agent_config import reconcile_opencode_native_config

        reconcile_opencode_native_config(state)
    return result


build_mcp_server_entry = opencode_family.build_mcp_server_entry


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


def _configure_launch(state: dict, model: str | None = None) -> str:
    model = model or default_model(state)
    if not model:
        raise RuntimeError("No OpenCode model is configured.")
    _, token = write_tool_config(state, model)
    return token


def build_runtime_env(token: str, state: dict | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["OAUTH_TOKEN"] = token
    env["XDG_CONFIG_HOME"] = str(OPENCODE_XDG_CONFIG_HOME)
    return env


def _in_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def install_plugin_package(env: dict[str, str], tool_args: list[str]) -> None:
    """Show progress while OpenCode installs its plugin package, before its screen opens.

    OpenCode installs `@opencode-ai/plugin` into a new config folder and, because ug adds a plugin,
    holds the first message until that finishes. Its full-screen view would hide anything ug prints
    about the wait. `debug config` loads the config, which does the same install, and exits. Any
    failure leaves the install to the launch itself.
    """
    folder = OPENCODE_CONFIG_PATH.parent
    # The files OpenCode itself checks. Both exist after a finished install, or when ug skips it.
    if (folder / "node_modules").exists() and (folder / "package-lock.json").exists():
        return
    if _INSTALL_FAILED_PATH.exists() or not _in_terminal():
        return
    if {"-h", "--help", "-v", "--version"}.intersection(tool_args):
        return
    try:
        with spinner("First launch: OpenCode is installing a package. This can take a minute..."):
            # The output holds the resolved config, including the token, so it is discarded.
            subprocess_cross_os.run(
                [SPEC["binary"], "debug", "config"],
                env=env,
                check=True,
                timeout=_PLUGIN_INSTALL_TIMEOUT_SECONDS,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        installed = (folder / "package-lock.json").exists()
    except (OSError, subprocess.SubprocessError):
        installed = False
    if not installed:
        try:
            _INSTALL_FAILED_PATH.touch()
        except OSError:
            pass


def launch(state: dict, tool_args: list[str], *, options: LaunchOptions) -> None:
    """Launch OpenCode with the selected model and on-demand token refresh."""
    model = explicit_model_arg_value(tool_args) or options.user_pinned_model
    if model is not None:
        model = resolve_explicit_model(model, state)
    token = _configure_launch(state, model)
    update_plugin_install_skip()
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
