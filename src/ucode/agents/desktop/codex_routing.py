"""Native Desktop child routing using the existing Codex configuration."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, NamedTuple

import tomlkit
from tomlkit.items import InlineTable

from ucode import config_io, managed_config, managed_files, workspace
from ucode.agents import codex as codex_agent
from ucode.agents.codex_catalog import uses_native_v2_code_mode
from ucode.codex_config import ModelVisibility, catalog_slugs, codex_managed_config_path
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER, MODEL_SERVICE_PARENT_SCHEMA_HEADER
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import build_tool_base_url
from ucode.managed_files import codex_system_config_path, machine_wide_only
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.os_compatibility.system_cross_os import windows_system32_dir
from ucode.smart_routing.codex_hooks import routing_models
from ucode.smart_routing.codex_routing import codex_model_id, route_pre_tool_use
from ucode.smart_routing.routing import explicit_spawn_model, spawn_assignment
from ucode.ui import print_warning

HOOK_MARKER = "--desktop-routing-v1"
HOOK_INPUT_LIMIT = 1_048_576
TRANSCRIPT_HEAD_LIMIT = 1_048_576
TRANSCRIPT_TAIL_LIMIT = 4_194_304


class RoutingStatus(NamedTuple):
    enabled: bool
    current: bool


def hooks_path() -> Path:
    return (
        Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
        / "hooks.json"
    )


def _read_bytes(path: Path) -> bytes | None:
    if path.is_symlink():
        raise RuntimeError(f"Refusing to replace symlink {path}.")
    return path.read_bytes() if path.exists() else None


def _read_hooks() -> tuple[dict, bytes | None]:
    data = _read_bytes(hooks_path())
    document = json.loads(data) if data is not None else {}
    hooks = document.get("hooks", {}) if isinstance(document, dict) else None
    if not isinstance(hooks, dict) or not isinstance(hooks.get("PreToolUse", []), list):
        raise RuntimeError("Cannot safely update malformed Codex hooks.")
    return document, data


def _groups(document: dict) -> list:
    return document.get("hooks", {}).get("PreToolUse", [])


@contextmanager
def _locked():
    path = hooks_path().with_suffix(".ug.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        acquire_exclusive_file_lock(handle, timeout=5)
        try:
            yield
        finally:
            release_file_lock(handle)


def _write_hooks(document: dict, before: bytes | None) -> None:
    if _read_bytes(hooks_path()) != before:
        raise RuntimeError("Codex hooks changed during setup; retry.")
    config_io.atomic_write_json(hooks_path(), document)


def _native_config(home: Path) -> dict:
    effective: dict = {}
    requirements = (
        managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH
        if managed_files.current_os() in (managed_files.OS.LINUX, managed_files.OS.MACOS)
        else None
    )
    for path in (
        codex_system_config_path(),
        home / "config.toml",
        codex_managed_config_path(),
        requirements,
    ):
        if path is None or not path.is_file():
            continue
        try:
            layer = tomlkit.parse(path.read_text(encoding="utf-8-sig")).unwrap()
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot read native Codex config {path}.") from exc
        if layer.get("profile"):
            raise RuntimeError("Desktop routing does not support a selected native config profile.")
        reference = layer.get("model_catalog_json")
        if reference is not None:
            if not isinstance(reference, str) or not reference.strip():
                raise RuntimeError(f"Invalid native model catalog in {path}.")
            catalog = Path(reference).expanduser()
            layer["model_catalog_json"] = str(
                catalog if catalog.is_absolute() else path.parent / catalog
            )
        effective = config_io.deep_merge_dict(effective, layer)
    return effective


def _catalog_candidates(state: dict, policy: dict | None) -> list[str]:
    from ucode.agents.model_sources import is_model_source_wildcard
    from ucode.managed_resolve import (
        managed_enabled_tools,
        managed_provider_service,
        managed_static_models,
        managed_unity_catalog_location,
    )

    selected = workspace.state_workspace_key(state)
    managed_config.managed_launch_workspace(selected)
    if managed_config.MANAGED_CONFIG_PATH.exists() and not policy:
        raise RuntimeError("Cannot read the installed workspace policy; configure Codex first.")
    if policy:
        if "codex" not in managed_enabled_tools(policy):
            raise RuntimeError("Codex is not enabled by the installed workspace policy.")
        if managed_provider_service(policy, "codex") or managed_unity_catalog_location(
            policy, "codex"
        ):
            raise RuntimeError(
                "Desktop routing does not support this managed provider or model-location source."
            )
        names = managed_static_models(policy, "codex")
        if names:
            if any(is_model_source_wildcard(name) or "*" in name for name in names):
                raise RuntimeError(
                    "Desktop routing needs an explicit managed model list; wildcard sources are unsupported."
                )
            return names
    static = state.get("codex_static_models")
    if isinstance(static, list) and static:
        return [name for name in static if isinstance(name, str)]
    return routing_models(state)


def _provider_matches(settings: dict, state: dict) -> bool:
    providers = settings.get("model_providers")
    if settings.get("model_provider") != "Databricks" or not isinstance(providers, dict):
        return False
    provider = providers.get("Databricks")
    if not isinstance(provider, dict) or provider.get("requires_openai_auth"):
        return False
    if provider.get("base_url") != build_tool_base_url("codex", state["workspace"]):
        return False
    selector_names = {name.casefold() for name in workspace.SELECTOR_HEADER_NAMES}
    source_names = {
        MODEL_PROVIDER_SERVICE_HEADER.casefold(),
        MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold(),
    }
    dynamic_headers = provider.get("env_http_headers", {})
    if not isinstance(dynamic_headers, Mapping):
        return False
    if dynamic_headers and (
        dynamic_headers != codex_agent._LAUNCH_ROUTING_HEADER_ENV_VARS
        or any(
            os.environ.get(name, "").strip()
            for name in codex_agent._LAUNCH_ROUTING_HEADER_ENV_VARS.values()
        )
    ):
        return False
    headers = provider.get("http_headers", {})
    if not isinstance(headers, Mapping) or any(
        isinstance(name, str) and name.casefold() in source_names for name in headers
    ):
        return False
    selectors: dict[str, str] = {}
    for name, value in headers.items():
        if isinstance(name, str) and name.casefold() in selector_names:
            normalized_name = name.casefold()
            if normalized_name in selectors or not isinstance(value, str) or not value:
                return False
            selectors[normalized_name] = value
    workspace_id = state.get("workspace_id")
    if not workspace_id:
        return not selectors
    workspace_header = workspace.SELECTOR_HEADER_NAMES[1].casefold()
    if selectors.get(workspace_header) != workspace_id:
        return False
    if any(value != workspace_id for value in selectors.values()):
        return False
    return True


def _spawn_tool_names(settings: dict) -> tuple[str, ...]:
    features = settings.get("features")
    v2 = features.get("multi_agent_v2") if isinstance(features, dict) else None
    namespace = (
        v2.get("tool_namespace", "collaboration") if isinstance(v2, dict) else "collaboration"
    )
    if not isinstance(namespace, str) or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", namespace) is None:
        raise RuntimeError("Invalid native v2 tool namespace.")
    legacy = ("spawn_agent", "multi_agent_v1.spawn_agent")
    return legacy if namespace == "multi_agent_v1" else (*legacy, namespace + "spawn_agent")


_CODE_MODE_KEY = "non_code_mode_only"
_CODE_MODE_PATH = ("features", "multi_agent_v2", _CODE_MODE_KEY)
_CODE_MODE_MARKER = "# Unity Gateway Desktop Smart Routing added "


def _sync_user_code_mode(home: Path, *, enable: bool) -> bool:
    path = home / "config.toml"
    before = _read_bytes(path) or b""
    bom = "\ufeff" if before.startswith(b"\xef\xbb\xbf") else ""
    content = before.decode("utf-8-sig")
    marker, _, remainder = content.partition("\n")
    if not enable and not marker.startswith(_CODE_MODE_MARKER):
        return False
    doc = tomlkit.parse(content if enable else remainder)
    parent = doc
    if enable:
        # Older Desktop engines read the native feature setting instead of the catalog field.
        added = list(_CODE_MODE_PATH)
        while added[0] in parent:
            parent = parent[added.pop(0)]
            if not added or not isinstance(parent, dict):
                return False
        if isinstance(parent, InlineTable):
            for key in added[:-1]:
                parent[key] = tomlkit.inline_table()
                parent = parent[key]
            parent[_CODE_MODE_KEY] = False
        else:
            parent[tomlkit.key(added)] = False
        content = _CODE_MODE_MARKER + ".".join(added) + "\n" + tomlkit.dumps(doc)
    else:
        added = marker.removeprefix(_CODE_MODE_MARKER).strip().split(".")
        if tuple(added) != _CODE_MODE_PATH[-len(added) :]:
            return False
        for key in _CODE_MODE_PATH[: -len(added)]:
            parent = parent.get(key, {}) if isinstance(parent, dict) else {}
        features = doc.get("features")
        v2 = features.get("multi_agent_v2") if isinstance(features, dict) else None
        if isinstance(v2, dict) and v2.get(_CODE_MODE_KEY) is False:
            config_io.prune_key_paths(parent, [added])
        content = tomlkit.dumps(doc)
    if (_read_bytes(path) or b"") != before:
        raise RuntimeError("Codex settings changed during setup; retry.")
    config_io.atomic_write_text(path, bom + content, newline="")
    return True


def _configuration(
    state: dict,
    *,
    managed: bool = False,
    policy: dict | None = None,
    policy_loaded: bool = False,
    prepare_user_code_mode: bool = False,
) -> dict:
    home = hooks_path().parent
    connected = bool(state.get("workspace") and (managed or state_cli_profile(state)))
    settings = _native_config(home) if connected else {}
    if not _provider_matches(settings, state):
        raise RuntimeError(
            "Run ug configure --agents codex for the selected gateway workspace first."
        )
    features = settings.get("features", {})
    if not isinstance(features, dict) or features.get("hooks") is False:
        raise RuntimeError("Native hooks are disabled. Enable hooks in Codex before routing.")
    reference = settings.get("model_catalog_json")
    if not isinstance(reference, str):
        raise RuntimeError(
            "No native catalog. Run ug configure --agents codex, then enable routing."
        )
    data = _read_bytes(Path(reference))
    catalog = json.loads(data) if data is not None else {}
    rows = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(rows, list) or not rows or not all(isinstance(row, dict) for row in rows):
        raise RuntimeError("Invalid native catalog. Run ug configure --agents codex first.")
    if any(
        uses_native_v2_code_mode(row) and row.get("multi_agent_tools_in_code_mode") is not True
        for row in rows
    ):
        raise RuntimeError(
            "Native code-mode collaboration is unavailable. Reconfigure Codex; custom catalogs need their owner's update."
        )
    native = catalog_slugs(
        {
            "models": [
                row
                for row in rows
                if row.get("visibility") in {ModelVisibility.LIST, ModelVisibility.HIDE}
            ]
        }
    )
    if not policy_loaded:
        policy = managed_config.load_managed_state(workspace.state_workspace_key(state))
    # MDM's `ug configure --global` and a user's `ug configure` both configure CLI and
    # Desktop. A launch-time override (`ug codex --provider ...`) is not a supported
    # configuration path for Desktop routing.
    visible = set(catalog_slugs(catalog, required_visibility=ModelVisibility.LIST))
    models = [
        model
        for model in _catalog_candidates(state, policy)
        if model in visible and codex_model_id(model) in native
    ]
    if not models:
        raise RuntimeError(
            "No configured models match the native catalog. Reconfigure Codex first."
        )
    tools = list(_spawn_tool_names(settings))
    if prepare_user_code_mode and any(uses_native_v2_code_mode(row) for row in rows):
        v2 = features.get("multi_agent_v2", {})
        if (
            isinstance(v2, dict)
            and _CODE_MODE_KEY not in v2
            and _sync_user_code_mode(home, enable=True)
        ):
            settings.setdefault("features", features).setdefault("multi_agent_v2", v2)
            v2[_CODE_MODE_KEY] = False
    selected = {
        key: settings.get(key)
        for key in ("model_provider", "model_providers", "model_catalog_json", "features")
    }
    digest = hashlib.sha256(
        json.dumps([selected, policy, models], sort_keys=True).encode() + (data or b"")
    ).hexdigest()
    return {
        "home": str(home),
        "workspace": state["workspace"],
        "workspace_id": state.get("workspace_id") or None,
        "profile": state_cli_profile(state),
        "use_pat": bool(state.get("use_pat")),
        "models": models,
        "native_models": native,
        "tools": tools,
        "digest": digest,
    }


def _hook_argv(binding: dict) -> list[str]:
    argv = [
        binding["python"],
        *(["-I"] if binding.get("managed") is True else ["-P"]),
        "-m",
        "ucode.cli",
        "codex-router-hook",
        "route-subagent",
        HOOK_MARKER,
        "--desktop-binding",
        json.dumps(binding, separators=(",", ":")),
        "--host",
        binding["workspace"],
    ]
    if binding.get("profile"):
        argv += ["--profile", binding["profile"]]
    if binding.get("workspace_id"):
        argv += ["--workspace-id", binding["workspace_id"]]
    return argv


def _hook_group(binding: dict) -> dict:
    argv = _hook_argv(binding)
    return _command_group(argv, binding["tools"], _windows_binding_command(argv))


def _windows_binding_command(argv: list[str]) -> str:
    windows_argv = argv.copy()
    index = windows_argv.index("--desktop-binding") + 1
    windows_argv[index] = "base64:" + base64.b64encode(argv[index].encode()).decode("ascii")
    return _powershell_command(windows_argv)


def _powershell_command(argv: list[str]) -> str:
    script = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
    script += "; exit $LASTEXITCODE"
    powershell = windows_system32_dir() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return subprocess.list2cmdline(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(script.encode("utf-16-le")).decode("ascii"),
        ]
    )


def _command_group(argv: list[str], tools: list[str], windows_command: str) -> dict:
    return {
        "matcher": "|".join(f"^{re.escape(name)}$" for name in tools),
        "hooks": [
            {
                "type": "command",
                "command": shlex.join(argv),
                "command_windows": windows_command,
                "timeout": 35,
                "statusMessage": "Routing subagent model",
            }
        ],
    }


def _mentions_routing(group: object) -> bool:
    return HOOK_MARKER in json.dumps(group)


def _owned_binding(group: dict) -> dict | None:
    try:
        argv = shlex.split(group["hooks"][0]["command"])
        if len(argv) > 1 and argv[1] in {"-I", "-P"}:
            argv = [argv[0], *argv[2:]]
        if len(argv) < 8 or argv[1:7] != [
            "-m",
            "ucode.cli",
            "codex-router-hook",
            "route-subagent",
            HOOK_MARKER,
            "--desktop-binding",
        ]:
            return None
        binding = json.loads(argv[7])
        return binding if binding["python"] == argv[0] and group == _hook_group(binding) else None
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return None


def _legacy_user_group(group: dict) -> bool:
    try:
        handler = group["hooks"][0]
        argv = shlex.split(handler["command"])
        if not (Path(argv[0]).is_absolute() or PureWindowsPath(argv[0]).is_absolute()):
            return False
        if argv[1:6] != ["-m", "ucode.cli", "codex-router-hook", "route-subagent", HOOK_MARKER]:
            return False
        if argv[6] == "--desktop-binding":
            binding = json.loads(argv[7])
            if not isinstance(binding, dict) or binding.get("managed"):
                return False
            if _hook_argv(binding) != [argv[0], "-P", *argv[1:]]:
                return False
            tools = binding["tools"]
            # Historical Windows launchers passed raw, argv-escaped, then base64 binding JSON.
            escaped = [subprocess.list2cmdline([arg]) for arg in argv[1:]]
            escaped = [arg[1:-1] if arg.startswith('"') else arg for arg in escaped]
            windows_commands = (
                subprocess.list2cmdline(argv),
                _powershell_command(argv),
                _powershell_command([argv[0], *escaped]),
                _windows_binding_command(argv),
            )
        else:
            match argv[6:]:
                case ["--host", _, "--profile", _, *models]:
                    if models[:1] == ["--workspace-id"]:
                        models = models[2:]
                    if models[:1] == ["--use-pat"]:
                        models = models[1:]
                    if (
                        not models
                        or len(models) % 2
                        or any(flag != "--model" for flag in models[::2])
                    ):
                        return False
                case _:
                    return False
            tools = ["spawn_agent", "multi_agent_v1.spawn_agent"]
            matchers = group["matcher"].split("|")
            if len(matchers) == 3:
                name = matchers[2].removeprefix("^").removesuffix("$").replace("\\-", "-")
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}spawn_agent", name):
                    return False
                tools.append(name)
            windows_commands = (subprocess.list2cmdline(argv),)
        return handler["command_windows"] in windows_commands and group == _command_group(
            argv, tools, handler["command_windows"]
        )
    except (AttributeError, KeyError, IndexError, TypeError, ValueError):
        return False


def _installed_binding() -> dict | None:
    managed = managed_binding()
    if managed is not None:
        return managed
    document, _ = _read_hooks()
    groups = [group for group in _groups(document) if _mentions_routing(group)]
    binding = _owned_binding(groups[0]) if len(groups) == 1 else None
    return binding if binding is not None and binding.get("managed") is not True else None


def managed_group(host: str, settings: dict | None = None) -> dict:
    selectors = workspace.workspace_id_args(host)
    return _hook_group(
        {
            "managed": True,
            "python": os.path.abspath(sys.executable),
            "workspace": workspace.split_workspace_key(host)[0],
            "workspace_id": selectors[1] if selectors else None,
            "tools": list(_spawn_tool_names(settings or {})),
            "enabled_since": 0,
        }
    )


def managed_binding() -> dict | None:
    paths = {codex_system_config_path(), codex_managed_config_path()}
    if managed_files.current_os() in (managed_files.OS.LINUX, managed_files.OS.MACOS):
        paths.add(managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH)
    bindings = []
    for path in paths:
        if path is None or not path.is_file():
            continue
        document = tomlkit.parse(path.read_text(encoding="utf-8-sig")).unwrap()
        for group in _groups(document):
            binding = _owned_binding(group) if isinstance(group, dict) else None
            if binding is not None and binding.get("managed") is True:
                bindings.append(binding)
    if len(bindings) > 1:
        raise RuntimeError(
            "Multiple managed UG routing hooks are installed; ask your administrator to reconcile them."
        )
    return bindings[0] if bindings else None


def _managed_state(state: dict, binding: dict) -> dict:
    if state.get("workspace") and workspace.state_workspace_key(state) == workspace.workspace_key(
        binding["workspace"], binding.get("workspace_id")
    ):
        return state
    return {
        "workspace": binding["workspace"],
        "workspace_id": binding.get("workspace_id"),
    }


def _read_preferences() -> dict | None:
    path = config_io.APP_DIR / "codex-desktop-routing.json"
    raw = _read_bytes(path)
    preference = json.loads(raw) if raw is not None else {}
    return preference if isinstance(preference, dict) else None


def _managed_enabled(binding: dict) -> bool:
    preference = _read_preferences()
    if preference is None:
        return False
    return preference.get(
        workspace.workspace_key(binding["workspace"], binding.get("workspace_id")), True
    ) in (True, "policy")


def _set_managed_enabled(binding: dict, enabled: bool | str) -> None:
    path = config_io.APP_DIR / "codex-desktop-routing.json"
    preference = _read_preferences()
    if preference is None:
        raise RuntimeError("Cannot update malformed Codex Desktop routing preferences.")
    preference[workspace.workspace_key(binding["workspace"], binding.get("workspace_id"))] = enabled
    config_io.atomic_write_json(path, preference)


def installed_group() -> dict | None:
    binding = _installed_binding()
    return _hook_group(binding) if binding is not None else None


def hook_command(group: dict) -> str:
    return group["hooks"][0]["command_windows" if os.name == "nt" else "command"]


def status(state: dict | None = None) -> RoutingStatus:
    installed = _installed_binding()
    if installed is None:
        return RoutingStatus(False, False)
    if installed.get("managed") is True:
        try:
            enabled = _managed_enabled(installed)
        except (OSError, RuntimeError, ValueError):
            return RoutingStatus(False, False)
        try:
            _configuration(_managed_state(state or {}, installed), managed=True)
            return RoutingStatus(enabled, True)
        except (OSError, RuntimeError, ValueError):
            return RoutingStatus(enabled, False)
    try:
        current = state is None or all(
            installed.get(key) == value
            for key, value in _binding_configuration(_configuration(state)).items()
        )
    except (OSError, RuntimeError, ValueError):
        current = False
    return RoutingStatus(True, current)


def _binding_configuration(configuration: dict) -> dict:
    return {
        key: value for key, value in configuration.items() if key not in {"models", "native_models"}
    }


def _install_binding_locked(
    state: dict, preference: bool | str, *, policy: dict | None = None, policy_loaded: bool = False
) -> None:
    document, before = _read_hooks()
    groups = _groups(document)
    marked = [group for group in groups if _mentions_routing(group)]
    previous = _owned_binding(marked[0]) if len(marked) == 1 else None
    if marked and previous is None:
        raise RuntimeError(
            "An edited or older UG hook was preserved. For an older hook, run ug revert, "
            "then reconfigure Codex. Remove edited hooks manually."
        )
    configuration = _binding_configuration(
        _configuration(
            state, prepare_user_code_mode=True, policy=policy, policy_loaded=policy_loaded
        )
    )
    if (
        previous
        and previous.get("python") == os.path.abspath(sys.executable)
        and all(previous.get(key) == value for key, value in configuration.items())
        and marked[0] == _hook_group(previous)
    ):
        _set_managed_enabled(configuration, preference)
        return
    binding = {
        **configuration,
        "python": os.path.abspath(sys.executable),
        "enabled_since": time.time(),
    }
    document.setdefault("hooks", {})["PreToolUse"] = [
        *[group for group in groups if group not in marked],
        _hook_group(binding),
    ]
    _write_hooks(document, before)
    _set_managed_enabled(configuration, preference)


def configure(state: dict, *, preference: bool | str = True) -> None:
    if config_io.is_dry_run() or machine_wide_only():
        return
    managed = managed_binding()
    if managed is not None:
        with _locked():
            _configuration(_managed_state(state, managed), managed=True)
            _migrate_user_hook_locked()
            _set_managed_enabled(managed, True)
        return
    with _locked():
        _install_binding_locked(state, preference)


def configure_from_policy(state: dict, *, explicit: bool = False) -> None:
    if config_io.is_dry_run() or machine_wide_only():
        return
    managed = managed_binding()
    if managed is not None:
        with _locked():
            _migrate_user_hook_locked()
        return
    key = workspace.state_workspace_key(state)
    if not key:
        return
    policy = managed_config.load_managed_state(key)
    codex = ((policy or {}).get("enabled_agents") or {}).get("codex") or {}
    policy_enabled = codex.get("smart_routing_enabled") is True
    with _locked():
        preferences = _read_preferences()
        if preferences is None:
            raise RuntimeError("Cannot read Codex Desktop routing preferences.")
        installed = _installed_binding()
        previous = bool(
            installed
            and workspace.workspace_key(installed["workspace"], installed.get("workspace_id"))
            == key
        )
        choice = preferences.get(key)
        if choice == "policy" and not policy_enabled:
            if previous:
                _migrate_user_hook_locked()
            return
        if choice is False or (choice is None and not (previous or policy_enabled)):
            return
        if choice not in (None, True, "policy"):
            return
        preference = True if choice is True or (choice is None and previous) else "policy"
        installed_before = installed
        _install_binding_locked(
            state,
            preference,
            policy=policy,
            policy_loaded=True,
        )
    from ucode.agents.desktop.codex_hook_approval import approve_hook

    if installed_before is not None and _installed_binding() == installed_before and not explicit:
        return  # an unchanged binding keeps its native approval
    if not approve_hook():
        print_warning("Codex Desktop routing hook needs approval in Codex Settings > Hooks.")


def remove(state: dict | None = None, *, include_legacy: bool = False) -> bool:
    if config_io.is_dry_run() or machine_wide_only():
        return False
    with _locked():
        managed = managed_binding()
        if managed is not None:
            try:
                enabled = _managed_enabled(managed)
                preference_error = None
            except (OSError, RuntimeError, ValueError) as exc:
                enabled = False
                preference_error = exc
            removed = _migrate_user_hook_locked(include_legacy=include_legacy)
            if preference_error is None:
                try:
                    _set_managed_enabled(managed, False)
                except (OSError, RuntimeError, ValueError) as exc:
                    preference_error = exc
            if preference_error is not None:
                consequence = (
                    "Routing may still be enabled; fix the preference file and retry."
                    if enabled
                    else "Routing stays off until the preference file is fixed."
                )
                raise RuntimeError(
                    f"Could not save the managed off preference: {preference_error}. {consequence}"
                ) from preference_error
            return enabled or removed
        try:
            installed = _installed_binding()
        except (OSError, RuntimeError, ValueError):
            installed = None
        removed = _migrate_user_hook_locked(include_legacy=include_legacy)
        targets = {
            workspace.workspace_key(target["workspace"], target.get("workspace_id")): target
            for target in (state, installed)
            if target and target.get("workspace")
        }
        try:
            for target in targets.values():
                _set_managed_enabled(target, False)
        except (OSError, RuntimeError, ValueError) as exc:
            result = "UG user hook removed, but" if removed else "No owned user hook was removed;"
            raise RuntimeError(
                f"{result} could not save the off preference: {exc}. "
                "Routing stays off until the preference file is fixed."
            ) from exc
        return removed


def _migrate_user_hook_locked(*, include_legacy: bool = False) -> bool:
    try:
        document, before = _read_hooks()
    except (RuntimeError, ValueError) as exc:
        print_warning(f"Codex hooks were preserved: {exc} Remove any UG handler manually.")
        return False
    groups = _groups(document)
    kept = []
    for group in groups:
        if not isinstance(group, dict) or not _mentions_routing(group):
            kept.append(group)
            continue
        if _owned_binding(group) is not None:
            continue
        if include_legacy and isinstance(handlers := group.get("hooks"), list):
            remaining = [
                handler
                for handler in handlers
                if not _legacy_user_group({**group, "hooks": [handler]})
            ]
            if handlers and not remaining:
                continue
            group = {**group, "hooks": remaining}
        kept.append(group)
    if any(_mentions_routing(group) for group in kept):
        print_warning(
            "Edited UG hooks were preserved and cannot route. Remove them manually if no longer needed."
        )
    if kept != groups:
        document["hooks"]["PreToolUse"] = kept
        _write_hooks(document, before)
    try:
        _sync_user_code_mode(hooks_path().parent, enable=False)
    except (OSError, RuntimeError, ValueError) as exc:
        print_warning(f"Could not remove the UG code-mode setting: {exc}")
    return kept != groups


def migrate_user_hook() -> bool:
    if config_io.is_dry_run() or machine_wide_only() or not hooks_path().exists():
        return False
    with _locked():
        return _migrate_user_hook_locked()


def _session_context(payload: dict, home: Path) -> tuple[dict, dict]:
    reference = payload.get("transcript_path")
    if not isinstance(reference, str):
        return {}, {}
    path = Path(reference).resolve()
    if not path.is_relative_to((home / "sessions").resolve()):
        return {}, {}
    with path.open("rb") as source:
        first = source.readline(TRANSCRIPT_HEAD_LIMIT + 1)
        if len(first) > TRANSCRIPT_HEAD_LIMIT:
            return {}, {}
        record = json.loads(first)
        if not isinstance(record, dict) or record.get("type") != "session_meta":
            return {}, {}
        metadata = record.get("payload")
        if not isinstance(metadata, dict) or metadata.get("id") != payload.get("session_id"):
            return {}, {}
        if metadata.get("originator") not in ("Codex Desktop", "codex_work_desktop"):
            return {}, {}
        end = source.seek(0, os.SEEK_END)
        start = max(0, end - TRANSCRIPT_TAIL_LIMIT)
        source.seek(start)
        if start:
            source.readline(TRANSCRIPT_TAIL_LIMIT)
        tail = source.read(TRANSCRIPT_TAIL_LIMIT)
    for line in reversed(tail.splitlines()):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("type") == "turn_context":
            context = record.get("payload")
            return metadata, context if isinstance(context, dict) else {}
    return metadata, {}


def runtime_configuration(payload: dict, state: dict, binding: dict | None = None) -> dict | None:
    installed = _installed_binding()
    binding = binding or installed
    if binding is None or installed != binding:
        return None
    managed = binding.get("managed") is True
    if managed:
        if not _managed_enabled(binding):
            return None
        state = _managed_state(state, binding)
    metadata, context = _session_context(payload, hooks_path().parent)
    if not context:
        return None
    configuration = _configuration(state, managed=managed)
    if not managed and any(
        binding.get(key) != value for key, value in _binding_configuration(configuration).items()
    ):
        return None
    if payload.get("tool_name") not in configuration["tools"]:
        return None
    if (
        metadata.get("model_provider") != "Databricks"
        or context.get("multi_agent_version") not in {"v1", "v2"}
        or context.get("model") != payload.get("model")
        or payload.get("model") not in configuration["native_models"]
    ):
        return None
    created = datetime.fromisoformat(metadata["timestamp"].replace("Z", "+00:00"))
    if created.tzinfo is None or created.timestamp() < binding["enabled_since"]:
        return None
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return None
    directory = Path(cwd).resolve()
    if any(
        (ancestor / ".codex" / "config.toml").exists()
        for ancestor in (directory, *directory.parents)
        if ancestor / ".codex" != hooks_path().parent
    ):
        return None
    return configuration


def route_hook(
    source: BinaryIO,
    *,
    binding: str | None,
    state_loader: Callable[[], dict],
    token_loader: Callable[[str, str | None, bool], str | None],
) -> dict | None:
    try:
        data = source.read(HOOK_INPUT_LIMIT + 1)
        if len(data) > HOOK_INPUT_LIMIT:
            return None
        payload = json.loads(data)
        if binding and binding.startswith("base64:"):
            binding = base64.b64decode(binding.removeprefix("base64:"), validate=True).decode()
        configuration = json.loads(binding) if binding else None
        if not isinstance(payload, dict) or not isinstance(configuration, dict):
            return None
        tool_input = payload.get("tool_input")
        if (
            not isinstance(tool_input, dict)
            or not isinstance(tool_input.get("message"), str)
            or spawn_assignment(tool_input) is None
            or explicit_spawn_model(tool_input.get("model")) is not None
        ):
            return None

        def current_configuration() -> dict | None:
            return runtime_configuration(payload, state_loader(), configuration)

        current = current_configuration()
        if current is None:
            return None
        native = current["native_models"]
        host = current["workspace"]
        if current.get("workspace_id"):
            workspace.pin(host, current["workspace_id"])
        token = token_loader(host, current["profile"], current["use_pat"])
        if not token:
            return None
        return route_pre_tool_use(
            payload,
            workspace=host,
            token=token,
            available_models=current["models"],
            native_models=native,
            audit_decision=True,
            show_notice=False,
            skip_orchestrator=True,
            route_is_current=lambda: current_configuration() == current,
        )
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Codex Desktop routing failed (%s); preserving native delegation", type(exc).__name__
        )
        return None
