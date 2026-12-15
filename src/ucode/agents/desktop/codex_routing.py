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
from pathlib import Path
from typing import BinaryIO, NamedTuple
from uuid import UUID

import tomlkit

from ucode import config_io, managed_config, workspace
from ucode.codex_config import ModelVisibility, catalog_slugs, codex_managed_config_path
from ucode.constants import SMART_ROUTER_RECIPE_HEADER, SMART_ROUTING_ENV_KEYS
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import build_tool_base_url
from ucode.managed_files import codex_system_config_path, machine_wide_only
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.os_compatibility.system_cross_os import windows_system32_dir
from ucode.skills import SMART_ROUTER_SKILL, install_skill
from ucode.smart_routing.codex_hooks import routing_models
from ucode.smart_routing.codex_metadata import stamp_spawn
from ucode.smart_routing.codex_routing import codex_model_id, route_pre_tool_use
from ucode.smart_routing.routing import (
    configured_router_name,
    explicit_spawn_model,
    spawn_assignment,
)
from ucode.smart_routing.session_env import session_routing_enabled, set_session_environment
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
    for path in (codex_system_config_path(), home / "config.toml", codex_managed_config_path()):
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


def _catalog_candidates(state: dict) -> list[str]:
    from ucode.agents.model_sources import is_model_source_wildcard
    from ucode.managed_resolve import (
        managed_enabled_tools,
        managed_provider_service,
        managed_static_models,
        managed_unity_catalog_location,
    )

    selected = workspace.state_workspace_key(state)
    managed_config.managed_launch_workspace(selected)
    policy = managed_config.load_managed_state(selected)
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
    dynamic_headers = provider.get("env_http_headers", {})
    if not isinstance(dynamic_headers, Mapping) or any(
        isinstance(name, str) and name.casefold() in selector_names for name in dynamic_headers
    ):
        return False
    headers = provider.get("http_headers", {})
    if not isinstance(headers, Mapping):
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


def _configuration(state: dict) -> dict:
    home = hooks_path().parent
    connected = bool(state.get("workspace") and state_cli_profile(state))
    settings = _native_config(home) if connected else {}
    if not _provider_matches(settings, state):
        raise RuntimeError(
            "Run ug configure --agents codex for the selected gateway workspace first."
        )
    provider = settings["model_providers"]["Databricks"]
    for name in ("http_headers", "env_http_headers"):
        headers = provider.get(name, {})
        if isinstance(headers, Mapping) and any(
            str(key).casefold() == SMART_ROUTER_RECIPE_HEADER.casefold() for key in headers
        ):
            raise RuntimeError(
                "Remove the static Smart Router recipe header before enabling Desktop routing."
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
        row.get("multi_agent_version") == "v2"
        and row.get("tool_mode") == "code_mode_only"
        and row.get("multi_agent_tools_in_code_mode") is not True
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
    models = [model for model in _catalog_candidates(state) if codex_model_id(model) in native]
    if not models:
        raise RuntimeError(
            "No configured models match the native catalog. Reconfigure Codex first."
        )
    selected = {
        key: settings.get(key)
        for key in (
            "model_provider",
            "model_providers",
            "model_catalog_json",
            "features",
            "responses_api_metadata",
        )
    }
    policy = managed_config.load_managed_state(workspace.state_workspace_key(state))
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
        "tools": list(_spawn_tool_names(settings)),
        "router_name": configured_router_name(),
        "digest": digest,
    }


def _write_recipe(home: Path, recipe: str) -> None:
    path = home / "config.toml"
    original = _read_bytes(path)
    try:
        doc = tomlkit.parse(original.decode("utf-8-sig") if original else "")
    except (UnicodeError, ValueError) as exc:
        raise RuntimeError("Cannot read native Codex config.") from exc
    metadata = doc.setdefault("responses_api_metadata", tomlkit.table())
    if not isinstance(metadata, dict):
        raise RuntimeError("Invalid Codex response metadata configuration.")
    metadata["smart_router_recipe_name"] = recipe
    if _read_bytes(path) != original:
        raise RuntimeError("Codex config changed during setup; retry.")
    config_io.write_toml_file(path, doc)


def _remove_recipe(home: Path, recipe: str) -> None:
    path = home / "config.toml"
    original = _read_bytes(path)
    if original is None:
        return
    doc = tomlkit.parse(original.decode("utf-8-sig"))
    metadata = doc.get("responses_api_metadata")
    if not isinstance(metadata, dict) or metadata.get("smart_router_recipe_name") != recipe:
        return
    del metadata["smart_router_recipe_name"]
    if not metadata:
        del doc["responses_api_metadata"]
    if _read_bytes(path) != original:
        raise RuntimeError("Codex config changed during cleanup; retry.")
    config_io.write_toml_file(path, doc)


def _hook_group(binding: dict) -> dict:
    argv = [
        binding["python"],
        "-m",
        "ucode.cli",
        "codex-router-hook",
        "route-subagent",
        HOOK_MARKER,
        "--desktop-binding",
        json.dumps(binding, separators=(",", ":")),
        "--host",
        binding["workspace"],
        "--profile",
        binding["profile"],
    ]
    if binding.get("workspace_id"):
        argv += ["--workspace-id", binding["workspace_id"]]
    script = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in argv)
    script += "; exit $LASTEXITCODE"
    powershell = windows_system32_dir() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    windows_command = subprocess.list2cmdline(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            base64.b64encode(script.encode("utf-16-le")).decode("ascii"),
        ]
    )
    return {
        "matcher": "|".join(f"^{re.escape(name)}$" for name in binding["tools"]),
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
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _installed_binding() -> dict | None:
    document, _ = _read_hooks()
    groups = [group for group in _groups(document) if _mentions_routing(group)]
    return _owned_binding(groups[0]) if len(groups) == 1 else None


def installed_group() -> dict | None:
    binding = _installed_binding()
    return _hook_group(binding) if binding is not None else None


def hook_command(group: dict) -> str:
    return group["hooks"][0]["command_windows" if os.name == "nt" else "command"]


def status(state: dict | None = None) -> RoutingStatus:
    installed = _installed_binding()
    if installed is None:
        return RoutingStatus(False, False)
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


def configure(state: dict) -> None:
    if config_io.is_dry_run() or machine_wide_only():
        return
    _configuration(state)
    with _locked():
        document, before = _read_hooks()
        groups = _groups(document)
        marked = [group for group in groups if _mentions_routing(group)]
        previous = _owned_binding(marked[0]) if len(marked) == 1 else None
        if marked and previous is None:
            raise RuntimeError(
                "An edited or older UG hook was preserved. Remove it manually before enabling routing."
            )
        home = hooks_path().parent
        existing_skill = home / "skills" / SMART_ROUTER_SKILL / "SKILL.md"
        if (
            existing_skill.exists()
            and "Unity Gateway subagent model routing"
            not in existing_skill.read_text(encoding="utf-8")
        ):
            raise RuntimeError("An existing smart-router skill is not owned by Unity Gateway.")
        python_path = home / "ug-smart-router-python"
        if python_path.is_symlink():
            raise RuntimeError("Desktop Smart Router interpreter path cannot be a symlink.")
        recipe = configured_router_name()
        metadata = _native_config(home).get("responses_api_metadata", {})
        if not isinstance(metadata, dict) or "smart_router_state" in metadata:
            raise RuntimeError("Remove the static Smart Router state from Codex configuration.")
        existing_recipe = metadata.get("smart_router_recipe_name")
        if existing_recipe is not None and existing_recipe != recipe:
            raise RuntimeError("Codex already has a different Smart Router recipe configured.")
        owned_recipe = bool(previous and previous.get("owned_recipe") == recipe)
        added_recipe = existing_recipe is None
        if added_recipe:
            _write_recipe(home, recipe)
            owned_recipe = True
        try:
            configuration = _binding_configuration(_configuration(state))
            install_skill(SMART_ROUTER_SKILL, "codex", destination_root=home / "skills")
            python_path.write_text(os.path.abspath(sys.executable), encoding="utf-8")
            if (
                previous
                and previous.get("python") == os.path.abspath(sys.executable)
                and all(previous.get(key) == value for key, value in configuration.items())
            ):
                return
            binding = {
                **configuration,
                "python": os.path.abspath(sys.executable),
                "enabled_since": time.time(),
                "owned_recipe": recipe if owned_recipe else None,
            }
            document.setdefault("hooks", {})["PreToolUse"] = [
                *[group for group in groups if group not in marked],
                _hook_group(binding),
            ]
            _write_hooks(document, before)
        except Exception:
            if added_recipe:
                _remove_recipe(home, recipe)
            raise


def _session_controls(session_id: str) -> Path:
    try:
        session_id = str(UUID(session_id))
    except (ValueError, AttributeError):
        raise ValueError("Codex session ID is unavailable or invalid.") from None
    return hooks_path().parent / "ug-smart-router-sessions" / f"{session_id}.json"


def session_enabled(session_id: str) -> bool:
    path = _session_controls(session_id)
    if path.is_symlink() or path.parent.is_symlink():
        raise RuntimeError("Desktop session controls cannot be symlinks.")
    if not path.exists():
        return True
    return session_routing_enabled(path)


def toggle_session(session_id: str, action: str, state: dict) -> bool:
    if action not in {"on", "off", "status"}:
        raise ValueError("Use on, off, or status.")
    if not all(status(state)):
        raise RuntimeError(
            "Desktop routing hook is absent or stale; enable it before using session controls."
        )
    if action == "off":
        from ucode.smart_routing.feedback import smart_router_feedback_required

        if smart_router_feedback_required() and session_enabled(session_id):
            raise RuntimeError(
                "Turning Smart Router off requires feedback, which Desktop does not support yet."
            )
    path = _session_controls(session_id)
    if action != "status":
        with _locked():
            if path.is_symlink() or path.parent.is_symlink():
                raise RuntimeError("Desktop session controls cannot be symlinks.")
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                config_io.atomic_write_json(path, {})
            env = {"UCODE_SESSION_ENV_FILE": str(path)}
            set_session_environment(
                {} if action == "on" else dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"), env=env
            )
    return session_enabled(session_id)


def remove() -> bool:
    if config_io.is_dry_run() or machine_wide_only() or not hooks_path().exists():
        return False
    with _locked():
        try:
            document, before = _read_hooks()
        except (RuntimeError, ValueError) as exc:
            print_warning(f"Codex hooks were preserved: {exc} Remove any UG handler manually.")
            return False
        groups = _groups(document)
        owned = [_owned_binding(group) for group in groups if isinstance(group, dict)]
        kept = [
            group
            for group in groups
            if not isinstance(group, dict) or _owned_binding(group) is None
        ]
        if any(_mentions_routing(group) for group in kept):
            print_warning(
                "Edited UG hooks were preserved and cannot route. Remove them manually if no longer needed."
            )
        if kept == groups:
            return False
        document["hooks"]["PreToolUse"] = kept
        _write_hooks(document, before)
        for binding in owned:
            if binding and binding.get("owned_recipe"):
                try:
                    _remove_recipe(hooks_path().parent, binding["owned_recipe"])
                except (OSError, RuntimeError, UnicodeError, ValueError) as exc:
                    print_warning(
                        f"Codex recipe was preserved: {exc} Remove it manually if needed."
                    )
        return True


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
        if metadata.get("originator") != "Codex Desktop":
            return metadata, {}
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
    metadata, context = _session_context(payload, hooks_path().parent)
    if metadata.get("originator") != "Codex Desktop":
        return None
    configuration = _configuration(state)
    if any(
        binding.get(key) != value for key, value in _binding_configuration(configuration).items()
    ):
        return None
    if payload.get("tool_name") not in binding["tools"]:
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
        configuration = json.loads(binding) if binding else None
        if not isinstance(payload, dict) or not isinstance(configuration, dict):
            return None
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            return None

        def current_configuration() -> dict | None:
            return runtime_configuration(payload, state_loader(), configuration)

        current = current_configuration()
        if current is None:
            return None
        enabled = session_enabled(payload.get("session_id"))
        if not enabled:
            return stamp_spawn(payload, enabled=False)
        if (
            not isinstance(tool_input.get("message"), str)
            or spawn_assignment(tool_input) is None
            or explicit_spawn_model(tool_input.get("model")) is not None
        ):
            return stamp_spawn(payload, enabled=True)
        native = current["native_models"]
        host = configuration["workspace"]
        if configuration.get("workspace_id"):
            workspace.pin(host, configuration["workspace_id"])
        token = token_loader(host, configuration["profile"], configuration["use_pat"])
        if not token:
            return stamp_spawn(payload, enabled=True)
        output = route_pre_tool_use(
            payload,
            workspace=host,
            token=token,
            available_models=current["models"],
            native_models=native,
            audit_decision=True,
            show_notice=False,
            skip_orchestrator=True,
            route_is_current=lambda: (
                current_configuration() == current and session_enabled(payload.get("session_id"))
            ),
        )
        if current_configuration() != current:
            return None
        enabled = session_enabled(payload.get("session_id"))
        return stamp_spawn(payload, enabled=enabled, output=output if enabled else None)
    except Exception as exc:
        logging.getLogger(__name__).debug(
            "Codex Desktop routing failed (%s); preserving native delegation", type(exc).__name__
        )
        return None
