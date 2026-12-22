"""Shared Codex configuration helpers."""

from __future__ import annotations

import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path

import tomlkit
from tomlkit.items import Item

from ucode.codex_args import codex_command_index, codex_option_end
from ucode.config_io import read_json_safe, read_toml_safe
from ucode.constants import UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR
from ucode.env import env_bool
from ucode.managed_files import (
    OS,
    codex_system_config_path,
    current_os,
    windows_codex_managed_settings_path,
)
from ucode.ui import print_warning

CODEX_PROFILE_NAME = "ucode"
_SERVER_DEFAULT_OPTIONS = {"-c", "--config", "-m", "--model", "-p", "--profile"}
CODEX_NONINTERACTIVE_VALUE_OPTIONS = {
    "--local-provider",
    "--remote",
    "--env",
    "--remote-auth-token-env",
}
CODEX_MULTI_VALUE_OPTIONS = {"--image", "-i"}
CODEX_VALUE_OPTIONS = {
    *_SERVER_DEFAULT_OPTIONS,
    *CODEX_NONINTERACTIVE_VALUE_OPTIONS,
    *CODEX_MULTI_VALUE_OPTIONS,
    "--sandbox",
    "-s",
    "--ask-for-approval",
    "-a",
    "--cd",
    "-C",
    "--add-dir",
    "--enable",
    "--disable",
}
CODEX_SESSION_COMMANDS = {"resume", "fork"}
DEFAULT_CODEX_CONFIG_PATH = Path.home() / ".codex" / f"{CODEX_PROFILE_NAME}.config.toml"
# Codex keeps its hook-trust bookkeeping (each hook source's approved
# ``trusted_hash``) under ``hooks.state`` in the user's ``config.toml`` and
# rewrites it whenever the user approves a hook. ug's profile layer must
# neither carry nor forward it: a forwarded snapshot outranks ``config.toml``,
# so a stale hash would make Codex re-ask for hook approval on every launch.
HOOK_TRUST_STATE_KEY = "state"
CODEX_MODEL_PROVIDER_NAME = "Databricks"
CODEX_CALLER_OWNS_APP_SERVER_ENV_VAR = "UG_CODEX_CALLER_OWNS_APP_SERVER"


class ModelVisibility(StrEnum):
    """A model's visibility in Codex's picker/APIs (mirrors Codex's ModelVisibility)."""

    LIST = "list"
    HIDE = "hide"
    NONE = "none"


def codex_managed_config_path() -> Path | None:
    """Codex's highest-precedence machine-wide file: ``managed_config.toml`` on Linux/macOS,
    ``requirements.toml`` on Windows."""
    if current_os() in (OS.LINUX, OS.MACOS):
        return Path("/etc/codex/managed_config.toml")
    if current_os() is OS.WINDOWS:
        return windows_codex_managed_settings_path()
    return None


def codex_config_precedence_paths(
    managed_path: Path | None,
    profile_path: Path,
) -> tuple[Path, ...]:
    """Return Codex config paths in managed, profile, user, then system precedence."""
    config_home = os.environ.get("CODEX_HOME")
    if config_home:
        profile_path = Path(config_home).expanduser() / f"{CODEX_PROFILE_NAME}.config.toml"

    # Highest precedence: machine-managed settings, normally /etc/codex/managed_config.toml.
    managed_config = managed_path
    # Middle precedence: Unity Gateway's ucode.config.toml layer passed to Codex via the CLI.
    cli_config = profile_path
    # Lower precedence: $CODEX_HOME/config.toml, or ~/.codex/config.toml by default.
    default_config = profile_path.parent / "config.toml"
    # Lowest precedence: the machine-wide system default, /etc/codex/config.toml (on Windows,
    # %ProgramData%\OpenAI\Codex\config.toml), which every layer above can override.
    system_config = codex_system_config_path()
    return tuple(
        path
        for path in (managed_config, cli_config, default_config, system_config)
        if path is not None
    )


def first_config_value(managed_path: Path | None, profile_path: Path, key: str) -> str | None:
    """The first non-empty string ``key`` across Codex's config precedence paths."""
    try:
        paths = codex_config_precedence_paths(managed_path, profile_path)
    except OSError:
        return None
    for path in paths:
        if not path.is_file():
            continue
        value = read_toml_safe(path).get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def managed_catalog_path(managed_path: Path | None) -> Path | None:
    """The managed config's `model_catalog_json`, a relative reference resolved
    against the managed config's own directory, as the launcher resolves it."""
    if managed_path is None:
        return None
    reference = read_toml_safe(managed_path).get("model_catalog_json")
    if isinstance(reference, str) and reference.strip():
        catalog = Path(reference).expanduser()
        return catalog if catalog.is_absolute() else managed_path.parent / catalog
    return None


def custom_catalog_path() -> Path | None:
    """Resolve the configured model catalog using Codex config precedence."""
    managed = managed_catalog_path(codex_managed_config_path())
    if managed is not None:
        return managed
    catalog_ref = first_config_value(
        codex_managed_config_path(), DEFAULT_CODEX_CONFIG_PATH, "model_catalog_json"
    )
    return Path(catalog_ref).expanduser() if catalog_ref else None


def skip_codex_catalog_build(
    static_models: object, provider: str | None, parent_schema: str | None
) -> bool:
    """Interim opt-out: skip the static-list build, drop ug's own profile reference, and
    leave every other catalog file and reference exactly as it is. Never applies to a run with
    a provider or model location."""
    return bool(
        env_bool(UG_SKIP_CODEX_CATALOG_BUILD_ENV_VAR)
        and isinstance(static_models, list)
        and static_models
        and not provider
        and not parent_schema
    )


def report_default_model(config: dict, model: str | None) -> None:
    """Record the settings default model a launch reports in ``responses_api_metadata``
    for the gateway's spend comparison; nothing when no settings model exists."""
    if model:
        config["responses_api_metadata.default_model"] = model


def provider_http_headers() -> dict[str, str]:
    """The Databricks provider's request headers, merged across Codex's config layers."""
    try:
        paths = codex_config_precedence_paths(
            codex_managed_config_path(), DEFAULT_CODEX_CONFIG_PATH
        )
    except OSError:
        return {}
    headers: dict[str, tuple[str, str]] = {}
    for path in reversed(paths):
        providers = read_toml_safe(path).get("model_providers")
        provider = (
            providers.get(CODEX_MODEL_PROVIDER_NAME) if isinstance(providers, Mapping) else None
        )
        if not isinstance(provider, Mapping):
            continue
        static = provider.get("http_headers")
        from_env = provider.get("env_http_headers")
        pairs = list(static.items()) if isinstance(static, Mapping) else []
        if isinstance(from_env, Mapping):
            pairs += [(name, os.environ.get(str(var), "")) for name, var in from_env.items()]
        for name, value in pairs:
            if isinstance(value, str) and value:
                headers[str(name).casefold()] = (str(name), str(value))
    return dict(headers.values())


def custom_catalog_models() -> list[str] | None:
    """Read model slugs from the configured model_catalog_json, if present."""
    catalog_path = custom_catalog_path()
    if catalog_path is None:
        return None
    slugs = catalog_slugs(read_json_safe(catalog_path), required_visibility=ModelVisibility.LIST)
    if slugs:
        return slugs
    print_warning(
        f"Codex smart routing could not read models from the custom catalog {catalog_path}; "
        "falling back to the cached model services."
    )
    return None


def catalog_slugs(
    catalog: Mapping, *, required_visibility: ModelVisibility | None = None
) -> list[str]:
    """Extract deduplicated model slugs from a Codex custom catalog mapping."""
    models = catalog.get("models")
    if not isinstance(models, list):
        return []
    slugs: list[str] = []
    seen: set[str] = set()
    for row in models:
        if not isinstance(row, dict) or not isinstance(row.get("slug"), str):
            continue
        if required_visibility is not None and row.get("visibility") != required_visibility:
            continue
        slug = row["slug"].strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        slugs.append(slug)
    return slugs


def _toml_item(value: object) -> Item:
    if isinstance(value, Mapping):
        inline = tomlkit.inline_table()
        for key, child in value.items():
            inline[str(key)] = _toml_item(child)
        return inline
    if isinstance(value, list):
        array = tomlkit.array()
        for child in value:
            array.append(_toml_item(child))
        return array
    if isinstance(value, Item):
        return value
    return tomlkit.item(value)


def _toml_value(value: object) -> str:
    return _toml_item(value).as_string()


def strip_hook_trust_state(config: dict) -> bool:
    """Drop Codex's ``hooks.state`` trust bookkeeping from a parsed document.

    Returns True when an entry was removed; an emptied ``hooks`` table is
    removed with it.
    """
    hooks = config.get("hooks")
    if not isinstance(hooks, dict) or HOOK_TRUST_STATE_KEY not in hooks:
        return False
    hooks.pop(HOOK_TRUST_STATE_KEY, None)
    if not hooks:
        config.pop("hooks", None)
    return True


def codex_config_args(config: dict) -> list[str]:
    """Render a Codex config layer as repeatable ``--config`` overrides."""
    args: list[str] = []
    for key, value in config.items():
        # These maps contain named entries. Override each entry individually so
        # the rest of the user's base map remains intact.
        if key in {"hooks", "model_providers", "mcp_servers"} and isinstance(value, dict):
            for entry_name, entry_config in value.items():
                if key == "hooks" and entry_name == HOOK_TRUST_STATE_KEY:
                    # Codex owns hook trust in the user's config.toml; forwarding
                    # a snapshot would override its saved approvals.
                    continue
                args.extend(
                    [
                        "--config",
                        f"{key}.{entry_name}={_toml_value(entry_config)}",
                    ]
                )
        else:
            args.extend(["--config", f"{key}={_toml_value(value)}"])
    return args


def is_codex_interactive_launch(tool_args: list[str]) -> bool:
    """Recognize option-only TUI launches and native session commands."""
    session = False
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        index += 1
        if arg == "--":
            return session or index == len(tool_args)
        flag, separator, _ = arg.partition("=")
        if flag in {
            "-h",
            "--help",
            "-V",
            "--version",
            *CODEX_NONINTERACTIVE_VALUE_OPTIONS,
            "--cloud",
        }:
            return False
        if flag in CODEX_VALUE_OPTIONS:
            if not separator:
                if index == len(tool_args) or tool_args[index].startswith("-"):
                    return False
                index += 1
            if flag in CODEX_MULTI_VALUE_OPTIONS and not separator:
                while index < len(tool_args) and not tool_args[index].startswith("-"):
                    index += 1
        elif not session and (not arg.startswith("-") or arg == "-"):
            if arg not in CODEX_SESSION_COMMANDS:
                return False
            session = True
    return True


def is_codex_app_server_launch(tool_args: list[str]) -> bool:
    """Whether the arguments run Codex's app-server after leading config, model or profile defaults.

    A caller that runs the app-server for its own clients can set
    ``UG_CODEX_CALLER_OWNS_APP_SERVER=1``, so the options before ``app-server`` don't matter.
    """
    # Codex's own child processes inherit the variable, so it counts only next to `app-server`.
    if env_bool(CODEX_CALLER_OWNS_APP_SERVER_ENV_VAR) and "app-server" in tool_args:
        return True
    index = 0
    while index < len(tool_args):
        arg = tool_args[index]
        flag, separator, _ = arg.partition("=")
        if flag in _SERVER_DEFAULT_OPTIONS:
            index += 1 if separator else 2
        elif len(arg) > 2 and arg[:2] in _SERVER_DEFAULT_OPTIONS:
            index += 1
        else:
            break
    command = tool_args[index:]
    # `app-server` followed by a word is one of its subcommands, such as `generate-ts`.
    return command[:1] == ["app-server"] and (len(command) == 1 or command[1].startswith("-"))


def is_codex_exec_launch(tool_args: list[str]) -> bool:
    """Recognize local exec tasks without interpreting their prompt or consuming stdin."""
    index = codex_command_index(tool_args)
    if index is None or tool_args[index] not in {"exec", "e"}:
        return False
    # These modes own their model/server, or only print native command information.
    unsupported = {
        "--remote",
        "--cloud",
        "--oss",
        "--local-provider",
        "--no-subagents",
        "--help",
        "-h",
        "--version",
        "-V",
    }
    position = 0
    while position < len(tool_args):
        arg = tool_args[position]
        if arg == "--":
            break
        if arg.partition("=")[0] in unsupported:
            return False
        end = codex_option_end(tool_args, position, exec_options=True)
        position = end if end is not None else position + 1
    position = index + 1
    while position < len(tool_args):
        arg = tool_args[position]
        if arg == "--":
            return True
        end = codex_option_end(tool_args, position, exec_options=True)
        if end is not None:
            position = end
        elif not arg.startswith("-"):
            return arg not in {"help", "review"}
        else:
            position += 1
    return True
