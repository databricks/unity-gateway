"""User opt-in to native subagent routing for Codex CLI and Desktop."""

from __future__ import annotations

import hashlib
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
from ucode.smart_routing import (
    codex_direct,
    codex_hooks,
    codex_relay_receipts,
    codex_routing,
    hooks,
    native_sessions,
    session_env,
)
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


def _relay_available(state: dict) -> bool:
    listener = background_service.listener(codex.CODEX_RELAY_LISTENER)
    return bool(
        listener
        and listener.host == state.get("workspace")
        and listener.workspace_id == state.get("workspace_id")
        and _catalog()
    )


def available(state: dict | None = None) -> bool:
    state = load_state() if state is None else state
    return _relay_available(state) or direct_available(state)


def direct_available(state: dict) -> bool:
    return bool(
        state.get("workspace")
        and codex_direct.connection(codex_direct.effective_state(state), _hooks_path().parent)
    )


def _skill_path(hooks_path: Path) -> Path:
    return hooks_path.parent / "skills" / "smart-router" / "SKILL.md"


def _install_skill(hooks_path: Path, previous: str | None) -> str | None:
    """Leave a pre-existing skill in place. Track only our own file."""
    from ucode.skills import bundled_router_skill, previous_router_skill

    path = _skill_path(hooks_path)
    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        return None
    current = None
    owned = not path.exists()
    if not owned:
        current = path.read_bytes()
        owned = previous is not None and hashlib.sha256(current).hexdigest() == previous
        if not owned and not previous_router_skill(
            current.decode("utf-8", errors="replace").replace("\r\n", "\n")
        ):
            return None
    text = bundled_router_skill("codex")
    encoded = text.replace("\n", os.linesep).encode()
    if current != encoded:
        path.parent.mkdir(parents=True, exist_ok=True)
        _record_pending_skill(hashlib.sha256(encoded).hexdigest())
        config_io.atomic_write_text(path, text)
    return hashlib.sha256(encoded).hexdigest()


def _record_pending_skill(digest: str) -> None:
    # Called under the install lock before atomically replacing an owned skill.
    config_io.atomic_write_json(_pref_path(), {**preference(), "pending_skill_digest": digest})


def _remove_skill(pref: dict) -> None:
    digests = (pref.get("skill_digest"), pref.get("pending_skill_digest"))
    if not any(digests):
        return
    path = _skill_path(Path(pref["hooks_path"]))
    if not any(p.is_symlink() for p in (path, path.parent, path.parent.parent)) and path.is_file():
        if hashlib.sha256(path.read_bytes()).hexdigest() in digests:
            path.unlink()
            if not any(path.parent.iterdir()):
                path.parent.rmdir()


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
    for event in ("PreToolUse", "UserPromptSubmit"):
        if event in doc.get("hooks", {}) and not isinstance(doc["hooks"][event], list):
            raise ValueError(f"Invalid {event} hooks in {path}.")
    before = json.dumps(doc)
    hooks.sync_managed_hooks(doc, HOOK, groups)
    if json.dumps(doc) != before:
        config_io.atomic_write_json(path, doc)


def set_enabled(enabled: bool, *, default_enabled: bool = True, refresh: bool = False) -> None:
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
                    _remove_skill(old)
                native_sessions.cleanup("codex")
                path.unlink(missing_ok=True)
                return
            state = load_state()
            direct = not _relay_available(state)
            if direct:
                state = codex_direct.effective_state(state)
            if direct and not codex_direct.connection(state, _hooks_path().parent):
                raise ValueError(
                    "Native Codex needs a matching Databricks provider and models in plain Codex settings, "
                    "or an existing Codex app relay and UG model catalog. Run ug configure --agents codex first."
                )
            host = state["workspace"]
            selected = _hooks_path()
            if old and old["hooks_path"] != str(selected):
                _write_hooks(Path(old["hooks_path"]), {})
                _remove_skill(old)
            if (
                not direct
                and background_service.ensure_running(codex.CODEX_RELAY_LISTENER) != "ours"
            ):
                raise ValueError("The configured Codex app relay is unavailable.")
            argv = [ug_binary(), HOOK, "--host", host, *workspace_id_args(host)]
            group = {
                "matcher": "^(spawn_agent|collaborationspawn_agent)$",
                "hooks": [codex_hooks.routing_command_hook(argv)],
            }
            new = {
                "mode": "direct" if direct else "relay",
                "host": host,
                "workspace_id": state.get("workspace_id"),
                "provider": get_provider_service(state, "codex"),
                "schema": get_model_location(state, "codex"),
                "hooks_path": str(selected),
            }
            # Re-running install for the same connection keeps open chats and receipts valid.
            same = (
                refresh and old.get("generation") and all(old.get(k) == v for k, v in new.items())
            )
            new.update(
                generation=old["generation"] if same else uuid.uuid4().hex,
                enabled_at=old["enabled_at"] if same else time.time(),
                default_enabled=default_enabled,
            )
            # Retain an inert cleanup record if either subsequent write is interrupted.
            previous = old.get("skill_digest") if old.get("hooks_path") == str(selected) else None
            if not same:
                config_io.atomic_write_json(
                    path, {**new, "generation": None, "skill_digest": previous}
                )
            prompt = {
                "hooks": [
                    codex_hooks.routing_command_hook(
                        [argv[0], HOOK, "--prompt-only", "--host", host, *workspace_id_args(host)]
                    )
                ]
            }
            _write_hooks(selected, {"PreToolUse": [group], "UserPromptSubmit": [prompt]})
            new["skill_digest"] = _install_skill(selected, previous)
            if new != old:
                config_io.atomic_write_json(path, new)
        finally:
            release_file_lock(lock)


def _session_enabled(pref: dict, payload: dict) -> bool:
    return native_sessions.enabled(
        "codex",
        pref["generation"],
        payload.get("session_id"),
        pref.get("default_enabled", True) is True,
    )


def _prompt_control(pref: dict, payload: dict) -> dict | None:
    """Only a standalone user command may change the current root thread."""
    prompt = payload.get("prompt")
    if payload.get("agent_id") or payload.get("agent_type") or not isinstance(prompt, str):
        return None
    parts = prompt.strip().rsplit(maxsplit=1)
    if len(parts) != 2 or parts[1] not in {"on", "off", "status"}:
        return None
    skill = _skill_path(_hooks_path())
    if parts[0] not in {
        "$smart-router",
        f"[$smart-router]({skill})",
        f"[$smart-router]({skill.as_posix()})",
    }:
        return None
    status = native_sessions.control(
        "codex",
        pref["generation"],
        payload.get("session_id"),
        pref.get("default_enabled", True) is True,
        parts[1],
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": f"Smart Router is {status} for this Codex session. Report this result and stop. No commands are needed.",
        }
    }


def response_observer(resp: httpx.Response):
    pref = preference()
    if pref.get("generation") and pref.get("mode") != "direct":
        return codex_relay_receipts.observer(resp, pref)
    return None


def route(payload: dict, host: str, workspace_id: str | None) -> dict | None:
    pref = preference()
    if not pref.get("generation") or (pref.get("host"), pref.get("workspace_id")) != (
        host,
        workspace_id,
    ):
        return None
    if os.environ.get(session_env.SESSION_ENV_VAR) or pref.get("hooks_path") != str(_hooks_path()):
        return None
    if payload.get("hook_event_name") == "UserPromptSubmit":
        return _prompt_control(pref, payload)
    if not codex_relay_receipts.eligible_hook(payload) or not _session_enabled(pref, payload):
        return None
    direct = pref.get("mode") == "direct"
    if not direct and not codex_relay_receipts.consume(pref, payload):
        return None
    state = load_state()
    if direct:
        state = codex_direct.effective_state(state)
    if (
        state.get("workspace"),
        state.get("workspace_id"),
        get_provider_service(state, "codex"),
        get_model_location(state, "codex"),
    ) != (host, workspace_id, pref.get("provider"), pref.get("schema")):
        return None
    if workspace_id:
        pin(host, workspace_id)
    bundled = False
    if direct:
        selected = _hooks_path()
        connection = codex_direct.connection(state, selected.parent)
        if not connection or not codex_direct.claim(pref, payload, selected.parent):
            return None
        models, bundled = connection.models, connection.bundled
    else:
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
    if preference() != pref or not _session_enabled(pref, payload):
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
    if (
        not decision
        or decision.model not in models
        or preference() != pref
        or not _session_enabled(pref, payload)
    ):
        return None
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": {
                **args,
                "model": codex_routing.codex_model_id(decision.model, bundled_catalog=bundled),
            },
        }
    }
