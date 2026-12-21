"""User opt-in to native subagent routing for requests already using the Codex app relay."""

from __future__ import annotations

import json
import os
import time
import tomllib
import uuid
from pathlib import Path

import httpx

from ucode import background_service, config_io, metrics
from ucode.agents import codex
from ucode.custom_oauth import launch_token
from ucode.databricks import ug_binary
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.smart_routing import codex_hooks, codex_relay_receipts, codex_routing, hooks
from ucode.state import get_model_location, get_provider_service, load_state
from ucode.workspace import pin, workspace_id_args

HOOK = "codex-native-router-hook"


def _pref_path() -> Path:
    return config_io.APP_DIR / "native-codex-routing.json"


def preference() -> dict:
    pref = config_io.read_json_safe(_pref_path())
    path = pref.get("hooks_path")
    if not isinstance(path, str) or not Path(path).is_absolute() or Path(path).name != "hooks.json":
        return {}
    return pref


def _hooks_path() -> Path:
    override = os.environ.get("CODEX_HOME")
    home = Path(override).expanduser() if override else codex.CODEX_CONFIG_PATH.parent
    return home / "hooks.json"


def _catalog() -> list[str]:
    # Restrict to models in the exact UG catalog configured for this relay.
    try:
        with _hooks_path().with_name("config.toml").open("rb") as stream:
            doc = tomllib.load(stream)
    except (OSError, ValueError):
        return []
    if doc.get("model_provider") != codex.CODEX_APP_RELAY_PROVIDER_NAME:
        return []
    catalog = doc.get("model_catalog_json")
    if not isinstance(catalog, str) or Path(catalog) not in (
        codex.CODEX_MODEL_CATALOG_PATH,
        codex.desktop_relay_catalog_path(),
    ):
        return []
    return codex.external_catalog_models(Path(catalog)) or []


def available(state: dict | None = None) -> bool:
    state = load_state() if state is None else state
    listener = background_service.listener(codex.CODEX_RELAY_LISTENER)
    return bool(
        listener
        and listener.host == state.get("workspace")
        and listener.workspace_id == state.get("workspace_id")
        and _catalog()
    )


def _write_hooks(path: Path, groups: dict) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to change symlinked Codex hooks: {path}")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not groups:
            return
        doc = {}
    if not isinstance(doc, dict) or not isinstance(doc.get("hooks", {}), dict):
        raise ValueError(f"Invalid native hooks file: {path}")
    if "PreToolUse" in doc.get("hooks", {}) and not isinstance(doc["hooks"]["PreToolUse"], list):
        raise ValueError(f"Invalid PreToolUse hooks in {path}.")
    before = json.dumps(doc)
    hooks.sync_managed_hooks(doc, HOOK, groups)
    if json.dumps(doc) != before:
        config_io.atomic_write_json(path, doc)


def set_enabled(enabled: bool) -> None:
    path = _pref_path()
    if not enabled and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        acquire_exclusive_file_lock(lock, timeout=5)
        try:
            old = preference()
            if not enabled:
                # Revoke existing receipts before uninstalling a hook. Retain the path for retries.
                if old:
                    config_io.atomic_write_json(path, {**old, "generation": None})
                    _write_hooks(Path(old["hooks_path"]), {})
                path.unlink(missing_ok=True)
                return
            state = load_state()
            if not available(state):
                raise ValueError(
                    "Native Codex needs an existing Codex app relay and a UG model catalog for this workspace."
                )
            host = state["workspace"]
            selected = _hooks_path()
            if old and old["hooks_path"] != str(selected):
                _write_hooks(Path(old["hooks_path"]), {})
            if background_service.ensure_running(codex.CODEX_RELAY_LISTENER) != "ours":
                raise ValueError("The configured Codex app relay is unavailable.")
            argv = [ug_binary(), HOOK, "--host", host, *workspace_id_args(host)]
            group = {
                "matcher": "^(spawn_agent|collaborationspawn_agent)$",
                "hooks": [codex_hooks.routing_command_hook(argv)],
            }
            new = {
                "generation": uuid.uuid4().hex,
                "host": host,
                "workspace_id": state.get("workspace_id"),
                "provider": get_provider_service(state, "codex"),
                "schema": get_model_location(state, "codex"),
                "hooks_path": str(selected),
            }
            # Retain an inert cleanup record if either subsequent write is interrupted.
            config_io.atomic_write_json(path, {**new, "generation": None})
            _write_hooks(selected, {"PreToolUse": [group]})
            config_io.atomic_write_json(path, new)
        finally:
            release_file_lock(lock)


def response_observer(resp: httpx.Response):
    pref = preference()
    if pref.get("generation"):
        return codex_relay_receipts.observer(resp, pref)
    return None


def route(payload: dict, host: str, workspace_id: str | None) -> dict | None:
    pref = preference()
    if not pref.get("generation") or (pref.get("host"), pref.get("workspace_id")) != (
        host,
        workspace_id,
    ):
        return None
    if not codex_relay_receipts.consume(pref, payload):
        return None
    state = load_state()
    if (
        state.get("workspace"),
        state.get("workspace_id"),
        get_provider_service(state, "codex"),
        get_model_location(state, "codex"),
    ) != (host, workspace_id, pref.get("provider"), pref.get("schema")):
        return None
    if workspace_id:
        pin(host, workspace_id)
    models = _catalog()
    if not models:
        return None
    from ucode.smart_routing import routing

    deadline = time.monotonic() + routing.SPAWN_ROUTE_BUDGET_S
    provider = pref.get("provider")
    source = background_service.listener_token(
        state, lambda _: launch_token(state, host, allow_login=False)
    )
    token = routing.run_within(deadline, lambda: source(False))
    if not token:
        return None
    verdict = routing.run_within(
        deadline,
        lambda: codex_routing.validate_codex_model_list(host, token, models, provider=provider),
    )
    if not verdict or verdict.get("routing_disabled") is not False:
        return None
    args = payload["tool_input"]
    with metrics.subagent_routing():
        result = routing.run_within(
            deadline,
            lambda: codex_routing.request_routing_decision(
                host,
                token,
                args["message"],
                models,
                timeout=max(0.001, deadline - time.monotonic()),
                provider=provider,
                attribution_headers={
                    "session-id": payload["session_id"],
                    "thread-id": payload["session_id"],
                },
            ),
        )
    if not result:
        return None
    decision, _ = result
    if not decision or decision.model not in models or preference() != pref:
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {**args, "model": decision.model},
        }
    }
