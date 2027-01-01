"""Route native Codex Desktop spawns through the Codex CLI's model selector."""

from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import time
import tomllib
from datetime import datetime
from enum import Enum
from pathlib import Path

from ucode import config_io, databricks, managed_config, managed_files, tls, workspace
from ucode.agents import codex, model_sources
from ucode.agents.codex_catalog import enable_desktop_collaboration, validate_codex_catalog
from ucode.agents.model_sources import is_model_source_wildcard
from ucode.codex_config import ModelVisibility, catalog_slugs
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER, MODEL_SERVICE_PARENT_SCHEMA_HEADER
from ucode.custom_oauth import state_cli_profile
from ucode.managed_resolve import (
    managed_provider_service,
    managed_smart_routing_enabled,
    managed_static_models,
    managed_unity_catalog_location,
    native_config_section,
    reject_disabled_agent,
)
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.os_compatibility.system_cross_os import windows_system32_dir
from ucode.smart_routing import codex_admin, codex_hooks, codex_routing, routing
from ucode.smart_routing.session_env import SESSION_ENV_VAR
from ucode.state import (
    get_managed_model_source_expansions,
    load_config_scope,
    load_full_state,
    load_state,
    save_state,
)
from ucode.ui import print_warning_err

ENABLED_STATE_KEY = "codex_desktop_smart_routing_enabled"
_MODULE = "ucode.agents.desktop.codex_routing"
_MAX_INPUT = 1_048_576


def _home() -> Path:
    return (
        Path(os.environ.get("CODEX_HOME") or codex.CODEX_CONFIG_PATH.parent).expanduser().resolve()
    )


def _user_group(
    workspace_id: str | None, *, interpreter: str | None = None, prompt: bool = False
) -> dict:
    argv = [os.path.abspath(interpreter or sys.executable), "-I", "-m", _MODULE]
    if workspace_id:
        argv.extend(["--workspace-id", workspace.validate_workspace_id(workspace_id)])
    if prompt:
        argv.append("--prompt")
    group = codex_hooks.spawn_hook_group(argv)
    if prompt:
        group.pop("matcher")
        group["hooks"][0]["statusMessage"] = "Checking Smart Router usage"
    return group


def _owned_group(group: dict, *, prompt: bool = False) -> bool:
    try:
        hook = group["hooks"][0]
        command_key = "command_windows" if sys.platform == "win32" else "command"
        command = hook[command_key]
        argv = shlex.split(command, posix=sys.platform != "win32")
        interpreter = argv[0]
        if sys.platform == "win32" and interpreter.startswith('"') and interpreter.endswith('"'):
            interpreter = interpreter[1:-1]
        if not os.path.isabs(interpreter):
            return False
        workspace_index = argv.index("--workspace-id") if "--workspace-id" in argv else None
        workspace_id = argv[workspace_index + 1] if workspace_index is not None else None
        return group == _user_group(workspace_id, interpreter=interpreter, prompt=prompt)
    except (AttributeError, IndexError, KeyError, RuntimeError, TypeError, ValueError):
        return False


def _legacy_owned_group(group: dict) -> bool:
    try:
        command = group["hooks"][0]["command"]
        argv = shlex.split(command)
        if (
            len(argv) < 10
            or argv[1:7]
            != [
                "-P",
                "-m",
                "ucode.cli",
                "codex-router-hook",
                "route-subagent",
                "--desktop-routing-v1",
            ]
            or argv[7] != "--desktop-binding"
        ):
            return False
        binding = json.loads(argv[8])
        if (
            binding.get("managed") is True
            or binding["python"] != argv[0]
            or not os.path.isabs(argv[0])
        ):
            return False
        expected_argv = argv[:8] + [
            json.dumps(binding, separators=(",", ":")),
            "--host",
            binding["workspace"],
        ]
        if binding.get("profile"):
            expected_argv += ["--profile", binding["profile"]]
        if binding.get("workspace_id"):
            expected_argv += ["--workspace-id", binding["workspace_id"]]
        tools = binding["tools"]
        if (
            not isinstance(tools, list)
            or not tools
            or not all(isinstance(name, str) for name in tools)
        ):
            return False
        windows_argv = expected_argv.copy()
        windows_argv[8] = "base64:" + base64.b64encode(expected_argv[8].encode()).decode("ascii")
        script = "& " + " ".join("'" + arg.replace("'", "''") + "'" for arg in windows_argv)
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
        return group == {
            "matcher": "|".join(f"^{re.escape(name)}$" for name in tools),
            "hooks": [
                {
                    "type": "command",
                    "command": shlex.join(expected_argv),
                    "command_windows": windows_command,
                    "timeout": 35,
                    "statusMessage": "Routing subagent model",
                }
            ],
        }
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def _read_hooks(path: Path) -> bytes | None:
    if path.is_symlink():
        raise RuntimeError(f"Cannot update linked Codex hooks at {path}.")
    return path.read_bytes() if path.exists() else None


class HookRemoval(Enum):
    """Why UG removes its hook; decides what happens when Codex cannot re-key later hooks."""

    OFF = "off"
    # Revert usually precedes uninstall: a leftover hook pointing at a removed command is worse
    # than later hooks needing re-approval.
    REVERT = "revert"
    MANAGED_SWITCH = "managed-switch"


def _sync_user_hook(
    group: dict | None, *, removal: HookRemoval = HookRemoval.OFF, prompt: bool = False
) -> bool:
    event = "UserPromptSubmit" if prompt else "PreToolUse"
    path = _home() / "hooks.json"
    if group is None and not path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".ug.lock").open("a+") as lock:
        acquire_exclusive_file_lock(lock, timeout=5)
        try:
            before = _read_hooks(path)
            doc = json.loads(before) if before is not None else {}
            hooks = doc.get("hooks", {}) if isinstance(doc, dict) else None
            if not isinstance(hooks, dict) or not isinstance(hooks.get(event, []), list):
                raise RuntimeError(f"Cannot safely update malformed hooks at {path}.")
            groups = hooks.get(event, [])
            owned_indices = [
                index
                for index, item in enumerate(groups)
                if _owned_group(item, prompt=prompt) or (not prompt and _legacy_owned_group(item))
            ]
            owned_set = set(owned_indices)
            kept_indexed = [
                (index, item) for index, item in enumerate(groups) if index not in owned_set
            ]
            kept = [item for _, item in kept_indexed]
            if group is not None:
                if _MODULE in json.dumps(kept):
                    raise RuntimeError(f"Review the modified Desktop routing hook at {path}.")
                if len(owned_indices) == 1 and groups[owned_indices[0]] == group:
                    return False
                kept.append(group)
            if groups == kept:
                return False

            if kept:
                doc.setdefault("hooks", {})[event] = kept
            else:
                hooks.pop(event, None)
                if not hooks:
                    doc.pop("hooks", None)

            def write_hooks() -> None:
                if _read_hooks(path) != before:
                    raise RuntimeError("Codex hooks changed during setup. Retry configure.")
                config_io.atomic_write_json(path, doc)

            new_ug_index = len(kept_indexed) if group is not None else None
            keep_owned_index = (
                new_ug_index
                if new_ug_index is not None
                and new_ug_index in owned_set
                and groups[new_ug_index] == group
                else None
            )
            command_key = "command_windows" if sys.platform == "win32" else "command"
            obsolete = [
                (index, groups[index].get("matcher"), groups[index]["hooks"][0][command_key])
                for index in owned_indices
                if index != keep_owned_index
            ]
            shifted_groups = {
                old_index: new_index
                for new_index, (old_index, _) in enumerate(kept_indexed)
                if old_index != new_index
            }
            if not obsolete:
                write_hooks()
                return True

            if _read_hooks(path) != before:
                raise RuntimeError("Codex hooks changed during setup. Retry configure.")

            from ucode.agents.desktop import codex_hook_approval

            write_attempted = False
            try:
                event_args = ("userPromptSubmit",) if prompt else ()
                with codex_hook_approval.reconcile_pre_tool_use(
                    path, obsolete, shifted_groups, *event_args
                ):
                    write_attempted = True
                    write_hooks()
            except (OSError, RuntimeError, ValueError) as exc:
                if write_attempted:
                    raise
                if group is None and removal is HookRemoval.REVERT:
                    write_hooks()
                    if shifted_groups:
                        print_warning_err(
                            "Removed the Unity Gateway hook from hooks.json, but Codex could not "
                            f"update trust for later hooks ({exc}). Those hooks may show as "
                            "untrusted, and their disabled flags may now apply to a different hook; "
                            "recheck them in Desktop Settings > Hooks."
                        )
                    else:
                        print_warning_err(
                            "Removed the Unity Gateway hook from hooks.json, but could not clear "
                            f"its Codex Desktop hook approval state ({exc})."
                        )
                    return True
                if isinstance(exc, codex_hook_approval.HookTrustStateUnknownError):
                    raise
                if not shifted_groups:
                    # No user group shifts position, so removing UG's group preserves user trust.
                    write_hooks()
                    raise RuntimeError(
                        "Could not clear Codex Desktop hook approval state."
                    ) from exc
                if group is None and removal is HookRemoval.MANAGED_SWITCH:
                    raise RuntimeError(
                        "Unity Gateway left its personal routing hook in hooks.json next to the "
                        "managed routing hooks because Codex could not update trust for later "
                        "hooks. Make sure `codex` works and rerun `ug configure --agents codex`."
                    ) from exc
                if group is None:
                    raise RuntimeError(
                        "Smart Routing is off, but Unity Gateway left its hook in hooks.json "
                        "because Codex could not update trust for later hooks. Make sure `codex` "
                        "works and rerun `ug chatgpt-desktop-smart-routing off` (or `ug revert`)."
                    ) from exc
                raise RuntimeError(
                    "Unity Gateway left hooks.json unchanged because Codex could not update "
                    "trust for later hooks. Make sure `codex` works and rerun "
                    "`ug chatgpt-desktop-smart-routing on`."
                ) from exc
            return True
        finally:
            release_file_lock(lock)


def remove_user_hook(*, removal: HookRemoval = HookRemoval.OFF) -> bool:
    """Remove UG's hook group from the user's hooks.json."""
    if config_io.is_dry_run() or managed_files.machine_wide_only():
        return False
    spawn = _sync_user_hook(None, removal=removal)
    prompt = _sync_user_hook(None, removal=removal, prompt=True)
    return spawn or prompt


def _desktop_state() -> dict:
    state = load_state()
    installed = managed_config.managed_state_workspace()
    if installed and workspace.state_workspace_key(state) != installed:
        # MDM installs the policy before the employee has any per-user UG state.
        host, workspace_id = workspace.split_workspace_key(installed)
        saved = load_full_state().get("workspaces", {}).get(installed, {})
        return {**saved, "workspace": host, "workspace_id": workspace_id}
    return state


def enabled(state: dict, policy: dict | None) -> bool:
    return managed_smart_routing_enabled(policy, "codex") or state.get(ENABLED_STATE_KEY) is True


def _native_config(*, skip_user_catalog: bool = False) -> tuple[dict, bool]:
    settings: dict = {}
    managed = False
    # Desktop has no -c or ucode.config.toml launch overlay.
    paths = (
        codex.codex_system_config_path(),
        _home() / "config.toml",
        codex.codex_managed_config_path(),
        codex_admin.policy_path(),
    )
    for path in dict.fromkeys(paths):
        if path is None or not path.exists():
            continue
        layer = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        if path == codex_admin.policy_path():
            managed = codex_admin.MODULE in str(layer.get("hooks", {}))
        if skip_user_catalog and path == _home() / "config.toml":
            layer.pop("model_catalog_json", None)
        if reference := layer.get("model_catalog_json"):
            layer["model_catalog_json"] = str(path.parent / Path(reference).expanduser())
        config_io.deep_merge_dict(settings, layer)
    return settings, managed


def _validate_provider(settings: dict, state: dict) -> None:
    provider = settings.get("model_providers", {}).get("Databricks", {})
    headers = {k.casefold(): v for k, v in provider.get("http_headers", {}).items()}
    dynamic = provider.get("env_http_headers", {})
    selectors = {
        k.casefold(): headers.get(k.casefold())
        for k in workspace.SELECTOR_HEADER_NAMES
        if k.casefold() in headers
    }
    expected = workspace.selector_headers(state.get("workspace_id"))
    if (
        settings.get("profile")
        or settings.get("model_provider") != "Databricks"
        or provider.get("requires_openai_auth")
        or provider.get("base_url") != databricks.build_tool_base_url("codex", state["workspace"])
        or selectors != {k.casefold(): v for k, v in expected.items()}
        or MODEL_PROVIDER_SERVICE_HEADER.casefold() in headers
        or MODEL_SERVICE_PARENT_SCHEMA_HEADER.casefold() in headers
        or (
            dynamic
            and (
                dynamic != codex._LAUNCH_ROUTING_HEADER_ENV_VARS
                or any(os.environ.get(name) for name in dynamic.values())
            )
        )
    ):
        raise RuntimeError(
            "Run ug configure --agents codex for the Desktop gateway workspace first."
        )


def _matches_source(source: str, model: str) -> bool:
    if not is_model_source_wildcard(source):
        return source == model
    prefix = source[:-1]
    return (
        model.startswith(prefix)
        and bool(model[len(prefix) :])
        and "*" not in model
        and (source.count(".") != 2 or "." not in model[len(prefix) :])
    )


def _uncatalogued_wildcard_models(sources: list[str], state: dict, deadline: float) -> list[str]:
    from ucode.smart_routing.prompt_route import router_hook_token_with_deadline

    host = state["workspace"]
    if workspace_id := state.get("workspace_id"):
        workspace.pin(host, workspace_id)
    cache = get_managed_model_source_expansions(state, "codex")
    token = None
    candidates: list[str] = []
    for source in sources:
        if not is_model_source_wildcard(source):
            matches = [source]
        else:
            matches = cache.get(source, [])
            if not matches:
                if token is None:
                    token = routing.run_within(
                        deadline,
                        lambda: router_hook_token_with_deadline(
                            host, state_cli_profile(state), bool(state.get("use_pat")), deadline
                        ),
                    )
                result = (
                    routing.run_within(
                        deadline,
                        lambda source=source, token=token: model_sources._expand_wildcard_source(
                            source, "codex", host, token
                        ),
                    )
                    if token
                    else None
                )
                matches = result[0] if result else []
            matches = [
                name for name in matches if isinstance(name, str) and _matches_source(source, name)
            ]
        candidates.extend(name for name in matches if name not in candidates)
    if not candidates:
        raise RuntimeError("Could not resolve the workspace model source for Desktop routing.")
    return candidates


def _models(
    settings: dict, state: dict, policy: dict, *, deadline: float | None = None
) -> list[str]:
    configured = managed_static_models(policy, "codex") or state.get("codex_static_models")
    reference = settings.get("model_catalog_json")
    if not reference:
        if configured:
            if any(is_model_source_wildcard(source) for source in configured):
                return _uncatalogued_wildcard_models(
                    configured,
                    state,
                    deadline
                    if deadline is not None
                    else time.monotonic() + routing.SPAWN_ROUTE_BUDGET_S,
                )
            raise RuntimeError("Reconfigure Codex to install the workspace model catalog.")
        return codex_hooks.routing_models(state)
    catalog = json.loads(Path(reference).read_bytes())
    visible = catalog_slugs(catalog, required_visibility=ModelVisibility.LIST)
    candidates = []
    for source in configured or codex_hooks.routing_models(state):
        if not is_model_source_wildcard(source):
            matches = [source] if source in visible else []
        else:
            matches = [name for name in visible if _matches_source(source, name)]
        candidates.extend(name for name in matches if name not in candidates)
    return candidates


def _configuration(
    state: dict,
    policy: dict,
    native: tuple[dict, bool] | None = None,
    *,
    deadline: float | None = None,
    resolved_models: list[str] | None = None,
) -> tuple[dict, list[str], bool]:
    if not state.get("workspace"):
        raise RuntimeError("Run ug configure --agents codex first.")
    reject_disabled_agent(policy, "codex")
    if managed_provider_service(policy, "codex") or managed_unity_catalog_location(policy, "codex"):
        raise RuntimeError("Desktop routing requires the direct gateway provider.")
    settings, managed = native if native is not None else _native_config()
    entry = (policy.get("enabled_agents") or {}).get("codex", {})
    requirements = native_config_section(entry, "codex", "requirements") or {}
    if any(doc.get("features", {}).get("hooks") is False for doc in (settings, requirements)):
        raise RuntimeError("Codex hooks are disabled.")
    if not managed and any(doc.get("allow_managed_hooks_only") for doc in (settings, requirements)):
        raise RuntimeError("Codex requires administrator-managed hooks.")
    _validate_provider(settings, state)
    models = (
        resolved_models
        if resolved_models is not None
        else _models(settings, state, policy, deadline=deadline)
    )
    if not models and settings.get("model_catalog_json"):
        raise RuntimeError("No eligible Desktop routing models. Run ug configure --agents codex.")
    return settings, models, managed


def _repair_missing_desktop_catalog(state: dict, policy: dict) -> None:
    path = _home() / "config.toml"
    if not path.exists() or path.is_symlink():
        return
    doc = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    reference = doc.get("model_catalog_json")
    legacy = codex.CODEX_MODEL_CATALOG_PATH.with_name("codex-model-catalog-desktop.json")
    if not isinstance(reference, str) or Path(reference).expanduser() != legacy or legacy.exists():
        return
    settings, managed = _native_config()
    if settings.get("model_catalog_json") != str(legacy):
        return
    settings, managed = _native_config(skip_user_catalog=True)
    fallback = codex.CODEX_MODEL_CATALOG_PATH
    if not settings.get("model_catalog_json") and fallback.is_file():
        settings["model_catalog_json"] = str(fallback)
    _configuration(state, policy, (settings, managed))
    if candidate := settings.get("model_catalog_json"):
        validate_codex_catalog(codex.SPEC["binary"], json.loads(Path(candidate).read_bytes()))
    import tomlkit

    original = path.read_text(encoding="utf-8")
    editable = tomlkit.parse(original)
    if editable.get("model_catalog_json") != reference:
        raise RuntimeError("Codex settings changed during setup. Retry the command.")
    if settings.get("model_catalog_json") == str(fallback):
        editable["model_catalog_json"] = str(fallback)
    else:
        editable.pop("model_catalog_json", None)
    config_io.write_toml_file(path, editable)


def configure(*, opt_in: bool = False) -> None:
    if config_io.is_dry_run() or managed_files.machine_wide_only():
        return
    state = _desktop_state()
    policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
    if not opt_in and not enabled(state, policy):
        remove_user_hook()
        return
    try:
        _repair_missing_desktop_catalog(state, policy)
        settings, _, managed = _configuration(state, policy)
    except (AttributeError, TypeError, KeyError) as exc:
        raise RuntimeError(
            "Invalid Codex Desktop configuration. Check the provider and catalog."
        ) from exc
    if managed:
        if not codex_admin.available():
            raise RuntimeError("Cannot verify managed Codex routing hooks.")
        remove_user_hook(removal=HookRemoval.MANAGED_SWITCH)
    else:
        from ucode.agents.desktop import codex_hook_approval

        group = _user_group(state.get("workspace_id"))
        _sync_user_hook(group)
        command = group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
        codex_hook_approval.approve(_home() / "hooks.json", group["matcher"], command)
        group = _user_group(state.get("workspace_id"), prompt=True)
        _sync_user_hook(group, prompt=True)
        command = group["hooks"][0]["command_windows" if sys.platform == "win32" else "command"]
        codex_hook_approval.approve(_home() / "hooks.json", None, command, "userPromptSubmit")
    if opt_in and not enabled(state, policy):
        reference = settings.get("model_catalog_json")
        if (
            reference
            and Path(reference) in (codex.CODEX_MODEL_CATALOG_PATH, codex._managed_catalog_path())
            and _home() == codex.CODEX_CONFIG_PATH.parent.resolve()
        ):
            catalog = json.loads(Path(reference).read_bytes())
            if enable_desktop_collaboration(catalog):
                # Personal opt-in can override the machine default only in this user's catalog.
                codex.sync_app_model_catalog(catalog)
        save_state({**state, ENABLED_STATE_KEY: True})


def _desktop_spawn(payload: dict) -> bool:
    tool_input = payload.get("tool_input")
    if (
        payload.get("hook_event_name") != "PreToolUse"
        or not codex_routing.is_spawn_agent_tool(payload.get("tool_name"))
        or not isinstance(tool_input, dict)
        or routing.explicit_spawn_model(tool_input.get("model"))
        or not isinstance(tool_input.get("message"), str)
        or not routing.spawn_assignment(tool_input)
        or not payload.get("session_id")
    ):
        return False
    return _desktop_session(payload)


def _desktop_session(payload: dict, diagnostic: dict | None = None) -> bool:
    diagnostic = diagnostic if diagnostic is not None else {}
    diagnostic["stage"] = "usage_session_path"
    home = _home()
    path = Path(payload["transcript_path"]).resolve()
    if not path.is_relative_to((home / "sessions").resolve()):
        return False
    diagnostic["stage"] = "usage_session_metadata"
    with path.open("rb") as stream:
        record = json.loads(stream.readline(_MAX_INPUT))
    meta = record["payload"]
    if (
        record.get("type") != "session_meta"
        or meta.get("id") != payload["session_id"]
        or meta.get("originator") not in ("Codex Desktop", "codex_work_desktop")
        or meta.get("model_provider") != "Databricks"
    ):
        return False
    # A running Desktop app may still be connected to the previous workspace.
    diagnostic["stage"] = "usage_session_freshness"
    started = datetime.fromisoformat(meta["timestamp"])
    if started.tzinfo is None:
        return False
    for name, path in (
        ("policy", codex_admin.policy_path()),
        ("managed", codex.codex_managed_config_path()),
        ("hooks", home / "hooks.json"),
        ("system", codex.codex_system_config_path()),
        ("user", home / "config.toml"),
    ):
        if path and path.exists() and (modified := path.stat().st_mtime) > started.timestamp():
            diagnostic["stage"] = f"usage_session_freshness_{name}"
            diagnostic["config_changed_after_ms"] = round((modified - started.timestamp()) * 1000)
            return False
    diagnostic["stage"] = "usage_session_project"
    cwd = Path(payload["cwd"])
    return cwd.is_absolute() and not any(
        (parent / ".codex" / "config.toml").exists()
        for parent in (cwd.resolve(), *cwd.resolve().parents)
        if parent / ".codex" != home
    )


def _discover_models(host: str, token: str) -> list[str]:
    _, models, _, oss, _ = databricks.discover_model_services(host, token)
    if not models:
        models, _ = databricks.discover_codex_models(host, token)
    return codex_hooks.routing_models({"codex_models": models, "oss_models": oss})


def _route(
    payload: dict,
    managed_cli: Path | None,
    workspace_id: str | None,
    deadline: float,
    diagnostic: dict,
) -> dict | None:
    diagnostic["stage"] = "checking_spawn"
    if not _desktop_spawn(payload):
        diagnostic["stage"] = "not_desktop_spawn"
        return None
    managed_files.set_config_scope(load_config_scope())
    state = _desktop_state()
    if managed_cli is None and workspace_id != state.get("workspace_id"):
        diagnostic["stage"] = "workspace_mismatch"
        return None
    policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
    if not enabled(state, policy):
        diagnostic["stage"] = "routing_disabled"
        return None
    if managed_cli is not None:
        codex_admin.pin_cli(managed_cli)
    settings, models, managed = _configuration(state, policy, deadline=deadline)
    if managed != (managed_cli is not None):
        diagnostic["stage"] = "scope_mismatch"
        return None
    v2 = settings.get("features", {}).get("multi_agent_v2")
    namespace = (
        v2.get("tool_namespace", "collaboration") if isinstance(v2, dict) else "collaboration"
    )
    if payload["tool_name"] not in (
        "spawn_agent",
        "multi_agent_v1.spawn_agent",
        f"{namespace}spawn_agent",
    ):
        diagnostic["stage"] = "tool_mismatch"
        return None
    from ucode.smart_routing.prompt_route import router_hook_token_with_deadline

    host = state["workspace"]
    if workspace_id := state.get("workspace_id"):
        workspace.pin(host, workspace_id)
    token = routing.run_within(
        deadline,
        lambda: router_hook_token_with_deadline(
            host, state_cli_profile(state), bool(state.get("use_pat")), deadline
        ),
    )
    if not token:
        diagnostic["stage"] = "token_unavailable"
        return None
    # Fresh MDM users may have neither a published list nor a local discovery cache.
    candidates = models or routing.run_within(deadline, lambda: _discover_models(host, token))
    if not candidates:
        diagnostic["stage"] = "models_unavailable"
        return None
    diagnostic["stage"] = "selecting"
    result = codex_routing.route_pre_tool_use(
        payload,
        workspace=host,
        token=token,
        available_models=candidates,
        audit_decision=True,
        show_notice=False,
        bundled_catalog=False,
        allowed_models=frozenset(candidates),
        deadline=deadline,
    )
    diagnostic["selection_returned_at"] = time.time()
    if not result:
        diagnostic["stage"] = "no_selection"
        return None
    if time.monotonic() >= deadline:
        diagnostic["stage"] = "deadline_expired"
        return None
    diagnostic["stage"] = "checking_state"
    if state != _desktop_state():
        diagnostic["stage"] = "state_changed"
        return None
    diagnostic["stage"] = "checking_policy"
    current = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
    if current != policy:
        diagnostic["stage"] = "policy_changed"
        return None
    diagnostic["stage"] = "checking_configuration"
    if _configuration(
        state,
        current,
        deadline=deadline,
        resolved_models=models if not settings.get("model_catalog_json") else None,
    ) != (settings, models, managed):
        diagnostic["stage"] = "configuration_changed"
        return None
    diagnostic["stage"] = "accepted"
    return result


def _usage(
    payload: dict,
    managed_cli: Path | None,
    workspace_id: str | None,
    deadline: float,
    diagnostic: dict | None = None,
) -> dict:
    from ucode.agents.desktop import codex_usage
    from ucode.smart_routing import codex_savings, pricing, savings, v2
    from ucode.smart_routing.prompt_route import router_hook_token_with_deadline

    report = codex_savings.USAGE_UNAVAILABLE
    diagnostic = diagnostic if diagnostic is not None else {}
    diagnostic["stage"] = "usage_session"
    try:
        if not _desktop_session(payload, diagnostic):
            raise ValueError("Invalid Desktop session")
        diagnostic["stage"] = "usage_turn"
        if not isinstance(payload.get("turn_id"), str) or not payload["turn_id"]:
            raise ValueError("Invalid Desktop turn")
        diagnostic["stage"] = "usage_state"
        managed_files.set_config_scope(load_config_scope())
        state = _desktop_state()
        if managed_cli is None and workspace_id != state.get("workspace_id"):
            raise ValueError("Workspace mismatch")
        policy = managed_config.load_managed_state(workspace.state_workspace_key(state)) or {}
        if not enabled(state, policy):
            raise ValueError("Desktop routing is disabled")
        if managed_cli is not None:
            codex_admin.pin_cli(managed_cli)
        diagnostic["stage"] = "usage_configuration"
        _, models, managed = _configuration(state, policy, deadline=deadline)
        diagnostic["stage"] = "usage_scope"
        if managed != (managed_cli is not None):
            raise ValueError("Hook scope mismatch")
        diagnostic["stage"] = "usage_snapshot"
        document = codex_usage.snapshot(
            Path(payload["transcript_path"]),
            _home() / "sessions",
            codex_routing.DECISIONS_PATH,
            payload["turn_id"],
            models,
        )
        if not document["entries"]:
            report = (
                "Smart Routing usage\nCompleted turns; current command excluded.\n"
                "No completed requests yet. Run a task to see costs and savings."
            )
        else:
            diagnostic["stage"] = "usage_pricing"
            host = state["workspace"]
            workspace_key = workspace.state_workspace_key(state) or host
            if selector := state.get("workspace_id"):
                workspace.pin(host, selector)
            cache = pricing.price_cache_path(config_io.APP_DIR / "price-cache", workspace_key)
            sources = {
                entry[key] for entry in document["entries"] for key in ("served", "baseline")
            }
            cached = pricing.read_price_cache_keys(cache)
            missing = sorted(
                source for source in sources if pricing.model_key(source) not in cached
            )
            if missing:
                token = routing.run_within(
                    deadline,
                    lambda: router_hook_token_with_deadline(
                        host, state_cli_profile(state), bool(state.get("use_pat")), deadline
                    ),
                )
                if not token:
                    raise ValueError("Authentication unavailable")
                cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                v2._refresh_savings_prices(
                    workspace_key,
                    token,
                    missing,
                    cache,
                    request_timeout=max(0, deadline - time.monotonic()),
                )
            report = codex_savings.render_usage_report(
                savings.usage_summary(document, price_cache=cache)
            )
    except Exception as exc:  # noqa: BLE001 -- Usage must not interrupt the Desktop session.
        diagnostic["exception_type"] = type(exc).__name__
        logging.getLogger(__name__).debug("Desktop usage unavailable (%s)", type(exc).__name__)
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": (
                "The user requested Smart Router usage. Reply with only this report, verbatim, "
                "in a fenced text code block; do not run any tools or make changes:\n\n" + report
            ),
        }
    }


def _write_handoff_diagnostic(payload: object, diagnostic: dict) -> None:
    path = os.environ.get("UG_CODEX_DESKTOP_DIAGNOSTICS_PATH")
    if not path:
        return
    try:
        target = Path(path)
        if target.exists() and target.stat().st_size >= 65536:
            return
        data = payload if isinstance(payload, dict) else {}
        session_id = data.get("session_id")
        call_id = data.get("tool_use_id")
        diagnostic.update(
            session_id=session_id
            if isinstance(session_id, str) and re.fullmatch(r"[0-9a-fA-F-]{36}", session_id)
            else None,
            tool_use_id=call_id
            if isinstance(call_id, str) and re.fullmatch(r"call_[A-Za-z0-9]{1,80}", call_id)
            else None,
        )
        for name, pattern in (
            ("GITHUB_RUN_ID", r"[0-9]{1,20}"),
            ("GITHUB_RUN_ATTEMPT", r"[0-9]{1,10}"),
            ("GITHUB_JOB", r"[A-Za-z0-9_.-]{1,80}"),
            ("GITHUB_SHA", r"[0-9a-fA-F]{40}"),
        ):
            value = os.environ.get(name, "")
            diagnostic[name.lower()] = value if re.fullmatch(pattern, value) else None
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(diagnostic) + "\n")
    except Exception:  # noqa: BLE001 -- Diagnostics must not change native delegation.
        return


def main(
    *, managed_cli: Path | None = None, workspace_id: str | None = None, payload: dict | None = None
) -> None:
    if os.environ.get(SESSION_ENV_VAR) or os.environ.get(codex_admin.LAUNCH_ENV):
        return
    diagnostic = {"stage": "reading_payload", "started_at": time.time(), "stdout_flushed": False}
    capture = bool(os.environ.get("UG_CODEX_DESKTOP_DIAGNOSTICS_PATH"))
    try:
        deadline = time.monotonic() + routing.SPAWN_ROUTE_BUDGET_S
        if payload is None:
            data = sys.stdin.buffer.read(_MAX_INPUT + 1)
            if len(data) > _MAX_INPUT:
                diagnostic["stage"] = "payload_too_large"
                return
            payload = json.loads(data)
        if not isinstance(payload, dict):
            return
        if payload.get("hook_event_name") == "UserPromptSubmit":
            prompt = payload.get("prompt", "")
            if not isinstance(prompt, str) or prompt.strip() != "$smart-router usage":
                return
            tls.apply()
            output = _usage(payload, managed_cli, workspace_id, deadline, diagnostic)
        else:
            tls.apply()
            output = _route(payload, managed_cli, workspace_id, deadline, diagnostic)
        if output is not None:
            print(json.dumps(output), flush=capture)
            diagnostic["stdout_flushed"] = capture
    except Exception as exc:  # noqa: BLE001 -- Native delegation must survive a failed hook.
        diagnostic["exception_type"] = type(exc).__name__
        logging.getLogger(__name__).debug("Desktop routing unavailable (%s)", type(exc).__name__)
    finally:
        diagnostic["finished_at"] = time.time()
        _write_handoff_diagnostic(payload, diagnostic)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workspace-id", help=argparse.SUPPRESS)
    parser.add_argument("--prompt", action="store_true", help=argparse.SUPPRESS)
    main(workspace_id=parser.parse_args().workspace_id)
