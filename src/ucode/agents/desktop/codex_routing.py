"""User opt-in for native Codex Desktop subagent routing."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, NamedTuple

import tomlkit

from ucode import config_io, managed_config, workspace
from ucode.codex_config import ModelVisibility, catalog_slugs, codex_managed_config_path
from ucode.custom_oauth import launch_token, state_cli_profile
from ucode.databricks import build_tool_base_url
from ucode.managed_files import codex_system_config_path, machine_wide_only
from ucode.os_compatibility.file_io_cross_os import replace_file
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.smart_routing.codex_hooks import routing_models
from ucode.smart_routing.codex_routing import (
    codex_model_id,
    is_spawn_agent_tool,
    route_pre_tool_use,
)
from ucode.smart_routing.routing import spawn_assignment
from ucode.ui import print_note, print_warning

HOOK_MARKER = "--desktop-routing-v1"
RECORD_PATH = config_io.APP_DIR / "codex-desktop-routing.json"
HOOK_INPUT_LIMIT = 1_048_576
TRANSCRIPT_HEAD_LIMIT = 1_048_576
TRANSCRIPT_TAIL_LIMIT = 4_194_304
HOOK_DIAGNOSTIC_LIMIT = 12
HOOK_DIAGNOSTIC_MAX_BYTES = 16_384
HOOK_DIAGNOSTIC_STAGES = {"input", "payload", "runtime_guard", "authentication", "router"}
HOOK_DIAGNOSTIC_OUTCOMES = {"fallback", "routed", "error"}
HOOK_DIAGNOSTIC_REASONS = {
    "unclassified",
    "hook_input_too_large",
    "payload_not_object",
    "tool_name_not_spawn_agent",
    "spawn_assignment_unreadable",
    "native_tool_name_not_current",
    "routing_binding_or_ownership_mismatch",
    "configured_candidates_changed",
    "unsupported_session_or_parent_context",
    "provider_changed",
    "session_or_enable_time_missing",
    "session_started_before_enable",
    "working_directory_invalid",
    "project_configuration_override",
    "native_catalog_or_parent_changed",
    "no_compatible_native_models",
    "workspace_missing",
    "token_unavailable",
    "explicit_child_model",
    "decision_applied",
    "router_returned_no_selection",
    "exception",
}


def hooks_path() -> Path:
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return root.expanduser().resolve() / "hooks.json"


def _hook_diagnostics_path() -> Path:
    return hooks_path().parent / "ug-desktop-routing-diagnostics.jsonl"


def _append_hook_diagnostic(
    payload: dict,
    *,
    stage: str,
    outcome: str,
    reason: str,
    exception_type: str | None = None,
) -> None:
    row = {
        "time": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "stage": stage,
        "outcome": outcome,
        "reason": reason,
    }
    session_id = payload.get("session_id")
    if isinstance(session_id, str) and session_id:
        row["session"] = hashlib.sha256(session_id.encode("utf-8", errors="replace")).hexdigest()[
            :12
        ]
    if exception_type is not None:
        row["exception"] = "".join(char for char in exception_type if char.isalnum())[:64]
    try:
        path = _hook_diagnostics_path()
        tool_name = payload.get("tool_name")
        if isinstance(tool_name, str) and (
            tool_name in {"spawn_agent", "multi_agent_v1.spawn_agent"}
            or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}spawn_agent", tool_name)
        ):
            row["tool"] = tool_name
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            return
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(descriptor, 0o600)
            os.write(descriptor, (json.dumps(row, separators=(",", ":")) + "\n").encode())
            size = os.fstat(descriptor).st_size
        finally:
            os.close(descriptor)
        if size > HOOK_DIAGNOSTIC_MAX_BYTES:
            with path.open("rb") as source:
                source.seek(max(0, source.seek(0, os.SEEK_END) - HOOK_DIAGNOSTIC_MAX_BYTES))
                retained = source.read().splitlines()[-HOOK_DIAGNOSTIC_LIMIT:]
            _atomic_bytes(path, b"\n".join(retained) + (b"\n" if retained else b""))
    except Exception:
        logging.getLogger(__name__).debug("Unable to retain Desktop routing diagnostic")


def hook_diagnostics() -> dict:
    path = _hook_diagnostics_path()
    try:
        if path.is_symlink():
            return {"events": []}
        with path.open("rb") as source:
            source.seek(0, os.SEEK_END)
            size = source.tell()
            source.seek(max(0, size - HOOK_DIAGNOSTIC_MAX_BYTES))
            lines = source.read().splitlines()[-HOOK_DIAGNOSTIC_LIMIT:]
    except FileNotFoundError:
        return {"events": []}
    except OSError:
        return {"events": [], "read_error": True}
    events = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(row, dict) or not set(row) <= {
            "time",
            "stage",
            "outcome",
            "reason",
            "session",
            "tool",
            "exception",
        }:
            continue
        if (
            isinstance(row.get("time"), str)
            and len(row["time"]) <= 40
            and isinstance(row.get("stage"), str)
            and row["stage"] in HOOK_DIAGNOSTIC_STAGES
            and isinstance(row.get("outcome"), str)
            and row["outcome"] in HOOK_DIAGNOSTIC_OUTCOMES
            and isinstance(row.get("reason"), str)
            and row["reason"] in HOOK_DIAGNOSTIC_REASONS
            and (
                "session" not in row
                or isinstance(row["session"], str)
                and re.fullmatch(r"[a-f0-9]{12}", row["session"]) is not None
            )
            and (
                "tool" not in row
                or isinstance(row["tool"], str)
                and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", row["tool"]) is not None
            )
            and (
                "exception" not in row
                or isinstance(row["exception"], str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,63}", row["exception"]) is not None
            )
        ):
            events.append(row)
    return {"events": events}


def _read_bytes(path: Path) -> bytes | None:
    if path.is_symlink():
        raise RuntimeError(f"Refusing to replace symlink {path}.")
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _document(data: bytes | None, path: Path) -> dict:
    if data is None:
        return {}
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise RuntimeError(f"Cannot read JSON object at {path}.") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"Expected a JSON object at {path}.")
    return value


def _record() -> dict:
    record = _document(_read_bytes(RECORD_PATH), RECORD_PATH)
    if record and (
        record.get("version") != 1
        or not isinstance(record.get("home"), str)
        or not Path(record["home"]).is_absolute()
        or not isinstance(record.get("group"), dict)
    ):
        raise RuntimeError(f"Unsupported Desktop routing record at {RECORD_PATH}.")
    restoration = record.get("catalog_restore")
    if restoration is not None and (
        not isinstance(restoration, dict)
        or "before" not in restoration
        or not isinstance(restoration.get("before"), (str, type(None)))
        or not isinstance(restoration.get("installed_sha256"), str)
        or not isinstance(restoration.get("policy_digest"), str)
        or not isinstance(restoration.get("reference_added"), bool)
        or not isinstance(restoration.get("config_created"), bool)
    ):
        raise RuntimeError(f"Unsupported Desktop catalog restoration record at {RECORD_PATH}.")
    if restoration is not None and not isinstance(
        restoration.get("reference_before"), (str, type(None))
    ):
        raise RuntimeError(f"Unsupported Desktop catalog reference backup at {RECORD_PATH}.")
    return record


def _identity(state: dict) -> dict:
    return {
        "workspace": state.get("workspace"),
        "workspace_id": state.get("workspace_id") or None,
        "profile": state_cli_profile(state),
    }


def _same_workspace(record: dict, state: dict) -> bool:
    return all(record.get(key) == value for key, value in _identity(state).items())


class RoutingStatus(NamedTuple):
    enabled: bool
    hook_installed: bool


def status() -> RoutingStatus:
    record = _record()
    if not record:
        return RoutingStatus(False, False)
    return RoutingStatus(record.get("enabled") is True, _owned_hook_present(record))


def _owned_hook_present(record: dict) -> bool:
    path = Path(record["home"]) / "hooks.json"
    document = _document(_read_bytes(path), path)
    return record["group"] in _groups(document)


class NativeConfigError(RuntimeError):
    pass


def _native_config(home: Path) -> dict:
    effective: dict = {}
    for path in (codex_system_config_path(), home / "config.toml", codex_managed_config_path()):
        if path is None or not path.is_file():
            continue
        try:
            layer = tomlkit.parse(path.read_text(encoding="utf-8-sig")).unwrap()
        except (OSError, ValueError) as exc:
            raise NativeConfigError(f"Cannot read native Codex config {path}.") from exc
        if layer.get("profile"):
            raise NativeConfigError(
                "Desktop routing does not support a selected native config profile."
            )
        reference = layer.get("model_catalog_json")
        if reference is not None:
            if not isinstance(reference, str) or not reference.strip():
                raise NativeConfigError(f"Invalid native model catalog in {path}.")
            catalog = Path(reference).expanduser()
            layer["model_catalog_json"] = str(
                catalog if catalog.is_absolute() else path.parent / catalog
            )
        effective = config_io.deep_merge_dict(effective, layer)
    return effective


def configured_native_models(home: Path | None = None) -> list[str]:
    settings = _native_config(home or hooks_path().parent)
    reference = settings.get("model_catalog_json")
    if not isinstance(reference, str):
        return []
    try:
        catalog = _document(_read_bytes(Path(reference)), Path(reference))
    except (OSError, RuntimeError) as exc:
        raise NativeConfigError(f"Cannot read native model catalog {reference}.") from exc
    return _catalog_native_models(catalog)


def _catalog_native_models(catalog: dict) -> list[str]:
    rows = catalog.get("models")
    if not isinstance(rows, list):
        return []
    return catalog_slugs(
        {
            "models": [
                row
                for row in rows
                if isinstance(row, dict)
                and row.get("visibility") in {ModelVisibility.LIST, ModelVisibility.HIDE}
            ]
        }
    )


def _catalog_matches_candidates(catalog: dict, names: list[str]) -> bool:
    rows = catalog.get("models")
    if not isinstance(rows, list):
        return False
    requested = list(dict.fromkeys(names))
    requested_set = set(requested)
    aliases = list(
        dict.fromkeys(
            canonical
            for name in requested
            if (canonical := codex_model_id(name)) != name and canonical not in requested_set
        )
    )
    expected = [
        *((name, ModelVisibility.LIST) for name in requested),
        *((alias, ModelVisibility.HIDE) for alias in aliases),
    ]
    actual = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("slug"), str):
            return False
        visibility = row.get("visibility")
        if visibility not in {ModelVisibility.LIST, ModelVisibility.HIDE}:
            return False
        actual.append((row["slug"], visibility))
    return actual == expected


class CatalogPolicyError(RuntimeError):
    pass


def _catalog_candidates(state: dict) -> list[str]:
    from ucode.agents.model_sources import is_model_source_wildcard
    from ucode.managed_resolve import (
        managed_enabled_tools,
        managed_provider_service,
        managed_static_models,
        managed_unity_catalog_location,
    )

    selected = workspace.state_workspace_key(state)
    try:
        managed_config.managed_launch_workspace(selected)
    except RuntimeError as exc:
        raise CatalogPolicyError(str(exc)) from exc
    policy = managed_config.load_managed_state(selected)
    if managed_config.MANAGED_CONFIG_PATH.exists() and not policy:
        raise CatalogPolicyError(
            "Cannot read the installed workspace policy; configure Codex first."
        )
    if policy:
        if "codex" not in managed_enabled_tools(policy):
            raise CatalogPolicyError("Codex is not enabled by the installed workspace policy.")
        if managed_provider_service(policy, "codex") or managed_unity_catalog_location(
            policy, "codex"
        ):
            raise CatalogPolicyError(
                "Desktop routing does not support this managed provider or model-location source."
            )
        names = managed_static_models(policy, "codex")
        if names:
            if any(is_model_source_wildcard(name) or "*" in name for name in names):
                raise CatalogPolicyError(
                    "Desktop routing needs an explicit managed model list; wildcard sources are unsupported."
                )
            return names
    return routing_models(state)


def _catalog_policy_digest(state: dict) -> str:
    selected = workspace.state_workspace_key(state)
    managed_config.managed_launch_workspace(selected)
    policy = {
        "installed": base64.b64encode(
            _read_bytes(managed_config.MANAGED_CONFIG_PATH) or b""
        ).decode(),
        "effective": managed_config.load_managed_state(selected),
    }
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def _catalog_restore_record(
    state: dict, previous: dict, changes: Sequence[tuple[Path, bytes | None, bytes | None]]
) -> dict | None:
    from ucode.agents import codex

    saved = previous.get("catalog_restore")
    if saved is None and not any(path == codex.CODEX_MODEL_CATALOG_PATH for path, _, _ in changes):
        return None
    current = _read_bytes(codex.CODEX_MODEL_CATALOG_PATH)
    policy_digest = _catalog_policy_digest(state)
    reference_added = any(path == hooks_path().parent / "config.toml" for path, _, _ in changes)
    carries_backup = (
        isinstance(saved, dict)
        and not reference_added
        and saved.get("policy_digest") == policy_digest
        and hashlib.sha256(current or b"").hexdigest() == saved.get("installed_sha256")
    )
    for path, before, after in changes:
        if path == codex.CODEX_MODEL_CATALOG_PATH and after is not None:
            baseline = {
                "before": base64.b64encode(before).decode() if before is not None else None,
                "reference_added": reference_added,
                "config_created": any(
                    path == hooks_path().parent / "config.toml" and before is None
                    for path, before, _ in changes
                ),
                "reference_before": next(
                    (
                        tomlkit.parse(before.decode("utf-8-sig")).get("model_catalog_json")
                        for path, before, _ in changes
                        if path == hooks_path().parent / "config.toml" and before is not None
                    ),
                    None,
                ),
            }
            if carries_backup and isinstance(saved, dict):
                baseline = saved
            return {
                **baseline,
                "installed_sha256": hashlib.sha256(after).hexdigest(),
                "policy_digest": policy_digest,
            }
    return saved if carries_backup else None


def _restore_catalog_changes(
    record: dict,
) -> tuple[list[tuple[Path, bytes | None, bytes | None]], list[tuple[Path, bytes | None]], bool]:
    from ucode.agents import codex

    saved = record.get("catalog_restore")
    if not isinstance(saved, dict):
        return [], [], True
    home = Path(record["home"])
    fences = [
        (path, _read_bytes(path))
        for path in (managed_config.MANAGED_CONFIG_PATH, managed_config.USER_MANAGED_CONFIG_PATH)
    ]
    for path in (codex_system_config_path(), codex_managed_config_path()):
        if path is not None:
            fences.append((path, _read_bytes(path)))
    try:
        same_binding = _provider_matches(home, record) and (
            saved.get("policy_digest") == _catalog_policy_digest(record)
        )
    except (RuntimeError, OSError, ValueError):
        same_binding = False
    catalog = codex.CODEX_MODEL_CATALOG_PATH
    current = _read_bytes(catalog)
    path = home / "config.toml"
    config_before = _read_bytes(path)
    try:
        document = (
            tomlkit.parse(config_before.decode("utf-8-sig"))
            if config_before
            else tomlkit.document()
        )
    except (ValueError, UnicodeError):
        print_warning("Codex configuration is unreadable; preserving the catalog backup.")
        return [], [], False
    reference_owned = not saved.get("reference_added") or codex._is_ucode_catalog_reference(
        document.get("model_catalog_json")
    )
    catalog_owned = hashlib.sha256(current or b"").hexdigest() == saved.get("installed_sha256")
    if not same_binding or not reference_owned or not catalog_owned:
        print_warning(
            "Desktop routing catalog was edited or reconfigured; preserving current settings. "
            "Run ug configure --agents codex --user to refresh the model picker if needed."
        )
        release_backup = same_binding or not reference_owned or not catalog_owned
        return [], [], release_backup
    before = saved.get("before")
    original = base64.b64decode(before, validate=True) if isinstance(before, str) else None
    changes = [(catalog, current, original)]
    if saved.get("reference_added"):
        if saved.get("reference_before") is not None:
            document["model_catalog_json"] = saved["reference_before"]
        else:
            document.pop("model_catalog_json", None)
        encoded = tomlkit.dumps(document).encode("utf-8")
        config_after = None if saved.get("config_created") and not encoded.strip() else encoded
        changes.append((path, config_before, config_after))
    else:
        fences.append((path, config_before))
    return changes, fences, True


def _prepare_native_catalog(
    state: dict, home: Path, names: list[str]
) -> tuple[
    list[str],
    list[tuple[Path, bytes | None, bytes | None]],
    list[tuple[Path, bytes | None]],
]:
    from ucode.agents import codex
    from ucode.agents.codex_catalog import enable_code_mode_collaboration, prepare_codex_catalog

    settings = _native_config(home)
    reference = settings.get("model_catalog_json")
    managed_path = codex_managed_config_path()
    if managed_path is not None and managed_path.is_file():
        managed = tomlkit.parse(managed_path.read_text(encoding="utf-8-sig"))
        if managed.get("model_catalog_json") is not None:
            return configured_native_models(home), [], []
    path = home / "config.toml"
    before = _read_bytes(path)
    document = tomlkit.parse(before.decode("utf-8-sig")) if before else tomlkit.document()
    replacing_user_reference = False
    if reference is not None and not codex._is_ucode_catalog_reference(reference):
        user_reference = document.get("model_catalog_json")
        if not isinstance(user_reference, str):
            return configured_native_models(home), [], []
        user_path = Path(user_reference).expanduser()
        user_path = user_path if user_path.is_absolute() else home / user_path
        if str(user_path) != reference:
            return configured_native_models(home), [], []
        replacing_user_reference = True
    catalog = None
    catalog_before = _read_bytes(codex.CODEX_MODEL_CATALOG_PATH)
    if reference is not None and not replacing_user_reference:
        existing_catalog = (
            _document(catalog_before, codex.CODEX_MODEL_CATALOG_PATH)
            if catalog_before is not None
            else {}
        )
        if _catalog_matches_candidates(existing_catalog, names):
            if all(
                model.get("multi_agent_tools_in_code_mode") is True
                for model in existing_catalog["models"]
            ):
                return _catalog_native_models(existing_catalog), [], []
            catalog = existing_catalog
    if not names:
        raise RuntimeError("No configured routing models are available; configure Codex first.")
    fences = [
        (layer, _read_bytes(layer))
        for layer in (codex_system_config_path(), managed_path)
        if layer is not None
    ]
    if reference is not None and not replacing_user_reference:
        fences.append((path, before))
    host = state["workspace"]
    if state.get("workspace_id"):
        workspace.pin(host, state["workspace_id"])
    if catalog is None:
        binary = shutil.which(codex.SPEC["binary"])
        if binary is None:
            raise RuntimeError("Codex is not installed; run ug configure --agents codex first.")
        catalog = prepare_codex_catalog(
            os.path.abspath(binary),
            names,
            workspace=workspace.state_workspace_key(state),
            get_token=lambda: launch_token(state, host),
            include_bundled=False,
        )
    enable_code_mode_collaboration(catalog)
    if _native_config(home) != settings:
        raise RuntimeError("Codex configuration changed while preparing the catalog; retry.")
    changes = [
        (
            codex.CODEX_MODEL_CATALOG_PATH,
            catalog_before,
            _encode(catalog),
        )
    ]
    if reference is None or replacing_user_reference:
        document["model_catalog_json"] = str(codex.CODEX_MODEL_CATALOG_PATH)
        changes.append((path, before, tomlkit.dumps(document).encode("utf-8")))
    return _catalog_native_models(catalog), changes, fences


def native_compatible_models(configured: list[str], native: list[str]) -> list[str]:
    return [model for model in dict.fromkeys(configured) if codex_model_id(model) in native]


def _provider_matches(home: Path, state: dict) -> bool:
    settings = _native_config(home)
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


def _groups(document: dict) -> list:
    hooks = document.get("hooks", {})
    if not isinstance(hooks, dict) or not isinstance(hooks.get("PreToolUse", []), list):
        raise RuntimeError("Cannot safely update malformed Codex PreToolUse hooks.")
    return hooks.get("PreToolUse", [])


def _mentions_routing(group: object) -> bool:
    if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
        return False
    return any(
        isinstance(hook, dict)
        and any(HOOK_MARKER in str(hook.get(key, "")) for key in ("command", "command_windows"))
        for hook in group["hooks"]
    )


def hook_argv(state: dict, models: list[str]) -> list[str]:
    profile = state_cli_profile(state)
    if not profile:
        raise RuntimeError("Select a Databricks CLI profile before enabling Desktop routing.")
    argv = [
        os.path.abspath(sys.executable),
        "-m",
        "ucode.cli",
        "codex-router-hook",
        "route-subagent",
        HOOK_MARKER,
        "--host",
        state["workspace"],
        "--profile",
        profile,
    ]
    if state.get("workspace_id"):
        argv += ["--workspace-id", state["workspace_id"]]
    if state.get("use_pat"):
        argv.append("--use-pat")
    return argv + [arg for model in models for arg in ("--model", model)]


def _spawn_tool_names(home: Path) -> tuple[str, ...]:
    settings = _native_config(home)
    features = settings.get("features")
    v2 = features.get("multi_agent_v2") if isinstance(features, dict) else None
    namespace = (
        v2.get("tool_namespace", "collaboration") if isinstance(v2, dict) else "collaboration"
    )
    if not isinstance(namespace, str) or re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", namespace) is None:
        raise NativeConfigError("Invalid native v2 tool namespace.")
    legacy = ("spawn_agent", "multi_agent_v1.spawn_agent")
    # Native canonicalizes v1; other hook names concatenate namespace and name.
    return legacy if namespace == "multi_agent_v1" else (*legacy, namespace + "spawn_agent")


def _hook_group(state: dict, models: list[str]) -> dict:
    argv = hook_argv(state, models)
    return {
        "matcher": "|".join(
            f"^{re.escape(name)}$" for name in _spawn_tool_names(hooks_path().parent)
        ),
        "hooks": [
            {
                "type": "command",
                "command": shlex.join(argv),
                "command_windows": subprocess.list2cmdline(argv),
                "timeout": 35,
                "statusMessage": "Routing subagent model",
            }
        ],
    }


def _encode(document: dict) -> bytes:
    return (json.dumps(document, indent=2) + "\n").encode()


def _atomic_bytes(path: Path, data: bytes | None, mode: int = 0o600) -> None:
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        Path(name).chmod(mode)
        replace_file(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _locked():
    RECORD_PATH.parent.mkdir(parents=True, exist_ok=True)
    with RECORD_PATH.with_suffix(".lock").open("a+") as handle:
        acquire_exclusive_file_lock(handle, timeout=5)
        try:
            yield
        finally:
            release_file_lock(handle)


def _commit(
    changes: Sequence[tuple[Path, bytes | None, bytes | None]],
    *,
    fences: Sequence[tuple[Path, bytes | None]] = (),
) -> None:
    applied: list[tuple[Path, bytes | None, bytes | None, int]] = []
    try:
        for path, before, after in changes:
            if _read_bytes(path) != before:
                raise RuntimeError(f"{path} changed during Desktop routing setup; retry.")
            mode = stat.S_IMODE(path.stat().st_mode) if before is not None else 0o600
            _atomic_bytes(path, after, mode)
            applied.append((path, before, after, mode))
        for path, expected in fences:
            if _read_bytes(path) != expected:
                raise RuntimeError(f"{path} changed during Desktop routing setup; retry.")
    except (OSError, RuntimeError):
        for path, before, after, mode in reversed(applied):
            # Another writer's change must survive even if our transaction failed.
            if _read_bytes(path) == after:
                _atomic_bytes(path, before, mode)
        raise


def configure(state: dict) -> None:
    if config_io.is_dry_run() or machine_wide_only():
        return
    with _locked():
        _configure_locked(state)


def _configure_locked(state: dict, *, prepare_catalog: bool = True) -> bool:
    if not state.get("workspace") or not state_cli_profile(state):
        raise RuntimeError("Run ug configure --agents codex with an explicit profile first.")
    home = hooks_path().parent
    record_bytes = _read_bytes(RECORD_PATH)
    previous = _record()
    if previous.get("catalog_restore") and (
        previous.get("home") != str(home) or not _same_workspace(previous, state)
    ):
        raise RuntimeError("Turn Desktop routing off before changing its home or workspace.")
    policy_fences = [
        (path, _read_bytes(path))
        for path in (managed_config.MANAGED_CONFIG_PATH, managed_config.USER_MANAGED_CONFIG_PATH)
    ]
    policy_digest = _catalog_policy_digest(state)
    names = _catalog_candidates(state)
    saved_catalog = previous.get("catalog_restore")
    if isinstance(saved_catalog, dict) and saved_catalog.get("policy_digest") != policy_digest:
        from ucode.agents import codex

        current = _read_bytes(codex.CODEX_MODEL_CATALOG_PATH)
        still_owned = hashlib.sha256(current or b"").hexdigest() == saved_catalog.get(
            "installed_sha256"
        )
        if still_owned and not _catalog_matches_candidates(
            _document(current, codex.CODEX_MODEL_CATALOG_PATH), names
        ):
            raise RuntimeError(
                "Workspace policy changed. Turn Desktop routing off and run "
                "ug configure --agents codex --user before enabling it again."
            )
    if not _provider_matches(home, state):
        raise RuntimeError(
            "Desktop must use the configured Databricks gateway provider before enabling routing."
        )
    if prepare_catalog:
        native_models, changes, fences = _prepare_native_catalog(state, home, names)
    else:
        native_models, changes, fences = configured_native_models(home), [], []
    models = native_compatible_models(names, native_models)
    if not models:
        raise RuntimeError(
            "No configured models match Desktop's native catalog; reconfigure Codex first."
        )
    group = _hook_group(state, models)
    paths = [hooks_path()]
    if previous:
        paths.insert(0, Path(previous["home"]) / "hooks.json")
    for path in dict.fromkeys(paths):
        before = _read_bytes(path)
        document = _document(before, path)
        groups = _groups(document)
        if previous and path.parent == Path(previous["home"]):
            groups = [item for item in groups if item != previous["group"]]
        if any(_mentions_routing(item) for item in groups):
            raise RuntimeError(
                "An unowned or edited Desktop routing hook exists; preserve or remove it manually before enabling."
            )
        if path == hooks_path():
            groups = [*groups, group]
        if groups != _groups(document):
            document.setdefault("hooks", {})["PreToolUse"] = groups
            changes.append((path, before, _encode(document)))
    record = {
        "version": 1,
        "enabled": True,
        "home": str(home),
        "group": group,
        "models": models,
        "native_models": native_models,
        **_identity(state),
    }
    unchanged = not changes and all(previous.get(key) == value for key, value in record.items())
    record["enabled_since"] = (
        previous.get("enabled_since", time.time()) if unchanged else time.time()
    )
    if prepare_catalog:
        restoration = _catalog_restore_record(state, previous, changes)
        if restoration is not None:
            record["catalog_restore"] = restoration
    if _catalog_policy_digest(state) != policy_digest:
        raise RuntimeError("Workspace policy changed during Desktop routing setup; retry.")
    fences.extend(policy_fences)
    changes.append((RECORD_PATH, record_bytes, _encode(record)))
    parent = _native_config(home).get("model") if prepare_catalog else None
    _commit(changes, fences=fences)
    if isinstance(parent, str) and parent not in native_models:
        print_warning(
            f"The saved parent model {parent} is not in the UG-configured catalog. "
            "After restarting Desktop, select an available UG model before starting "
            "a fresh conversation. The saved parent was not changed."
        )
    return not unchanged


def remove(*, forget: bool = False) -> bool:
    if config_io.is_dry_run() or machine_wide_only():
        return False
    with _locked():
        return _remove_locked(_record(), forget=forget)


def _remove_locked(record: dict, *, forget: bool = False) -> bool:
    if not record:
        return False
    was_enabled = record.get("enabled") is True
    record["enabled"] = False
    config_io.atomic_write_json(RECORD_PATH, record)
    path = Path(record["home"]) / "hooks.json"
    before = _read_bytes(path)
    document = _document(before, path)
    groups = _groups(document)
    kept = [group for group in groups if group != record["group"]]
    removed = kept != groups
    changes, fences, release_backup = _restore_catalog_changes(record)
    if removed:
        document["hooks"]["PreToolUse"] = kept
        changes.append((path, before, _encode(document)))
    retained = any(_mentions_routing(group) for group in kept)
    if retained:
        print_warning(
            "Routing is disabled. An edited hook was preserved; remove it manually if no longer needed."
        )
    if release_backup:
        record.pop("catalog_restore", None)
    forget_record = forget and not retained and "catalog_restore" not in record
    changes.append(
        (RECORD_PATH, _read_bytes(RECORD_PATH), None if forget_record else _encode(record))
    )
    _commit(changes, fences=fences)
    return was_enabled or removed or forget_record


def refresh(state: dict) -> None:
    if config_io.is_dry_run() or machine_wide_only():
        return
    with _locked():
        record = _record()
        if "catalog_restore" in record:
            before = _read_bytes(RECORD_PATH)
            record.pop("catalog_restore")
            _commit([(RECORD_PATH, before, _encode(record))])
        if record.get("enabled") is not True:
            return
        reason = None
        try:
            names = _catalog_candidates(state)
            if not _owned_hook_present(record):
                reason = "the owned hook was removed or edited"
            elif not _same_workspace(record, state) or not _provider_matches(
                hooks_path().parent, state
            ):
                reason = "the workspace or provider changed"
            elif not native_compatible_models(names, configured_native_models()):
                reason = "no configured models match Desktop's native catalog"
        except (NativeConfigError, CatalogPolicyError) as exc:
            reason = str(exc)
        if reason is not None:
            _remove_locked(record)
            print_warning(
                f"Codex Desktop routing disabled: {reason}. "
                "Run ug codex-desktop-smart-routing on to re-enable after correcting the configuration."
            )
            return
        if _configure_locked(state, prepare_catalog=False):
            print_note(
                "Codex Desktop routing configuration changed. Quit and reopen Desktop, "
                "approve the UG hook if requested, and start a fresh conversation."
            )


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


def runtime_models(
    payload: dict,
    state: dict,
    *,
    host: str | None,
    profile: str | None,
    workspace_id: str | None,
    models: list[str],
    on_reject: Callable[[str], None] | None = None,
) -> list[str]:
    def reject(reason: str) -> list[str]:
        if on_reject is not None:
            on_reject(reason)
        return []

    record = _record()
    home = hooks_path().parent
    if (
        record.get("enabled") is not True
        or record.get("home") != str(home)
        or not _same_workspace(record, state)
        or record.get("workspace") != host
        or record.get("profile") != profile
        or record.get("workspace_id") != workspace_id
        or record.get("models") != models
        or not _owned_hook_present(record)
    ):
        return reject("routing_binding_or_ownership_mismatch")
    names = _catalog_candidates(state)
    if any(model not in names for model in models):
        return reject("configured_candidates_changed")
    metadata, context = _session_context(payload, home)
    if (
        metadata.get("originator") != "Codex Desktop"
        or metadata.get("model_provider") != "Databricks"
        or context.get("multi_agent_version") not in {"v1", "v2"}
        or context.get("model") != payload.get("model")
    ):
        return reject("unsupported_session_or_parent_context")
    if not _provider_matches(home, state):
        return reject("provider_changed")
    created = metadata.get("timestamp")
    enabled_since = record.get("enabled_since")
    if not isinstance(created, str) or not isinstance(enabled_since, (int, float)):
        return reject("session_or_enable_time_missing")
    created_at = datetime.fromisoformat(created.replace("Z", "+00:00"))
    if created_at.tzinfo is None or created_at.timestamp() < enabled_since:
        return reject("session_started_before_enable")
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return reject("working_directory_invalid")
    directory = Path(cwd).resolve()
    if any(
        (ancestor / ".codex" / "config.toml").exists()
        for ancestor in (directory, *directory.parents)
        if ancestor / ".codex" != home
    ):
        return reject("project_configuration_override")
    native = configured_native_models(home)
    if payload.get("model") not in native or native != record.get("native_models"):
        return reject("native_catalog_or_parent_changed")
    return native


def route_hook(
    source: BinaryIO,
    *,
    host: str | None,
    profile: str | None,
    workspace_id: str | None,
    models: list[str],
    use_pat: bool,
    state_loader: Callable[[], dict],
    token_loader: Callable[[str, str | None, bool], str | None],
) -> dict | None:
    """Handle a native Desktop spawn, preserving input when routing is unavailable."""
    payload: dict = {}
    diagnostic = {
        "stage": "input",
        "outcome": "fallback",
        "reason": "unclassified",
    }
    try:
        data = source.read(HOOK_INPUT_LIMIT + 1)
        if len(data) > HOOK_INPUT_LIMIT:
            diagnostic["reason"] = "hook_input_too_large"
            return None
        diagnostic["stage"] = "payload"
        decoded = json.loads(data)
        if not isinstance(decoded, dict):
            diagnostic["reason"] = "payload_not_object"
            return None
        payload = decoded
        if not is_spawn_agent_tool(payload.get("tool_name")):
            diagnostic["reason"] = "tool_name_not_spawn_agent"
            return None
        tool_input = payload.get("tool_input")
        if (
            not isinstance(tool_input, dict)
            or not isinstance(tool_input.get("message"), str)
            or spawn_assignment(tool_input) is None
        ):
            diagnostic["reason"] = "spawn_assignment_unreadable"
            return None

        diagnostic["stage"] = "runtime_guard"
        guard_rejection: str | None = None

        def record_guard_rejection(reason: str) -> None:
            nonlocal guard_rejection
            guard_rejection = reason

        def current_native_models() -> list[str]:
            if payload["tool_name"] not in _spawn_tool_names(hooks_path().parent):
                record_guard_rejection("native_tool_name_not_current")
                return []
            return runtime_models(
                payload,
                state_loader(),
                host=host,
                profile=profile,
                workspace_id=workspace_id,
                models=models,
                on_reject=record_guard_rejection,
            )

        native_models = current_native_models()
        available = native_compatible_models(models, native_models)
        if not native_models or not available:
            diagnostic["reason"] = guard_rejection or "no_compatible_native_models"
            return None
        if not host:
            diagnostic["reason"] = "workspace_missing"
            return None
        diagnostic["stage"] = "authentication"
        token = token_loader(host, profile, use_pat)
        if not token:
            diagnostic["reason"] = "token_unavailable"
            return None
        diagnostic["stage"] = "router"
        output = route_pre_tool_use(
            payload,
            workspace=host,
            token=token,
            available_models=available,
            audit_decision=True,
            show_notice=False,
            native_models=native_models,
            subagent_only=True,
            route_is_current=lambda: current_native_models() == native_models,
        )
        if output is not None:
            # Native task paths and nicknames must remain valid and user-controlled.
            updated = output["hookSpecificOutput"]["updatedInput"]
            notice = f"Smart Router · Selected: {updated['model']}"
            output["systemMessage"] = notice
            output["hookSpecificOutput"]["permissionDecisionReason"] = notice
            updated["message"] = f"{notice}\n\n{tool_input['message']}"
            diagnostic["outcome"] = "routed"
            diagnostic["reason"] = "decision_applied"
        else:
            diagnostic["reason"] = guard_rejection or (
                "explicit_child_model"
                if isinstance(tool_input.get("model"), str)
                and tool_input["model"].strip()
                and tool_input["model"].strip().lower() != "inherit"
                else "router_returned_no_selection"
            )
        return output
    except Exception as exc:
        diagnostic["outcome"] = "error"
        diagnostic["reason"] = "exception"
        diagnostic["exception_type"] = type(exc).__name__
        logging.getLogger(__name__).debug("Desktop routing unavailable; preserving native input")
        return None
    finally:
        _append_hook_diagnostic(payload, **diagnostic)
