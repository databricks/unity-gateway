"""Best-effort binding for plain Codex. A same-name runtime override is invisible to a hook."""

from __future__ import annotations

import json
import os
import time
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ucode import config_io, managed_files
from ucode.agents import codex
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER, MODEL_SERVICE_PARENT_SCHEMA_HEADER
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import build_tool_base_url
from ucode.managed_config import load_managed_state
from ucode.managed_resolve import resolve_state
from ucode.smart_routing import codex_hooks, codex_relay_receipts, session_env
from ucode.state import configured_model_allowlist, get_model_location, get_provider_service
from ucode.workspace import SELECTOR_HEADER_NAMES, selector_headers, state_workspace_key

_PROVIDER = codex.CODEX_MODEL_PROVIDER_NAME
_READ_LIMIT = 2 * 1024 * 1024


@dataclass(frozen=True)
class Connection:
    models: list[str]
    bundled: bool


def effective_state(state: dict) -> dict:
    managed = load_managed_state(state_workspace_key(state))
    return resolve_state(managed, state, "codex") if managed else state


def _read(path: Path | None) -> dict:
    text = managed_files.read_managed_file(path) if path is not None else None
    return tomllib.loads(text) if text else {}


def _settings(home: Path) -> dict:
    # Bare Codex does not load UG's launch-only ucode.config.toml profile.
    system = codex.codex_system_config_path()
    managed = codex.codex_managed_config_path()
    requirements = managed_files.CODEX_SYSTEM_REQUIREMENTS_PATH
    if managed is not None and managed.name == managed_files.CODEX_REQUIREMENTS_FILE:
        requirements, managed = managed, None
    doc: dict = {}
    for path in (system, home / "config.toml", managed):
        layer = _read(path)
        path_ref = layer.get("model_catalog_json")
        if path is not None and isinstance(path_ref, str):
            layer["model_catalog_json"] = str(path.parent / Path(path_ref).expanduser())
        config_io.deep_merge_dict(doc, layer)
    policy = _read(requirements)
    if policy.get("allow_managed_hooks_only") or policy.get("features", {}).get("hooks") is False:
        return {}
    if doc.get("features", {}).get("hooks") is False or doc.get("profile"):
        return {}
    if "model_provider" in policy:
        doc["model_provider"] = policy["model_provider"]
    if "allowed_model_providers" in policy and _PROVIDER not in policy["allowed_model_providers"]:
        return {}
    # Codex replaces an entire required provider definition, including its headers.
    if _PROVIDER in policy.get("model_providers", {}):
        doc["model_providers"] = policy["model_providers"]
    return doc


def _headers_match(block: dict, state: dict) -> bool:
    expected = {
        **dict.fromkeys(SELECTOR_HEADER_NAMES),
        **selector_headers(state.get("workspace_id")),
        MODEL_PROVIDER_SERVICE_HEADER: get_provider_service(state, "codex"),
        MODEL_SERVICE_PARENT_SCHEMA_HEADER: get_model_location(state, "codex"),
    }
    headers = block.get("http_headers", {})
    env = block.get("env_http_headers", {})
    if not isinstance(headers, dict) or not isinstance(env, dict):
        return False
    for name, wanted in expected.items():
        values = [v for k, v in headers.items() if k.casefold() == name.casefold()]
        variables = [v for k, v in env.items() if k.casefold() == name.casefold()]
        if len(variables) > 1 or len(values) > 1:
            return False
        if variables and (value := os.environ.get(variables[0])):
            values = [value]
        if values != ([wanted] if wanted else []):
            return False
    return True


def connection(state: dict, home: Path) -> Connection | None:
    host = state.get("workspace")
    if not isinstance(host, str) or not host.startswith("https://") or not state_cli_profile(state):
        return None
    try:
        doc = _settings(home)
        if doc.get("model_provider") != _PROVIDER:
            return None
        block = doc.get("model_providers", {}).get(_PROVIDER, {})
        if (
            block.get("base_url") != build_tool_base_url("codex", host)
            or block.get("wire_api", "responses") != "responses"
            or not _headers_match(block, state)
        ):
            return None
        catalog = doc.get("model_catalog_json")
        static = configured_model_allowlist(state, "codex")
        if catalog is not None:
            path = Path(catalog)
            if path not in (codex.CODEX_MODEL_CATALOG_PATH, codex._managed_catalog_path()):
                return None
            models = codex.external_catalog_models(path) or []
            if static is not None:
                models = [model for model in models if model in static]
        else:
            if (
                static is not None
                or get_provider_service(state, "codex")
                or get_model_location(state, "codex")
            ):
                return None
            models = codex_hooks.routing_models(state)
        return Connection(models, bundled=catalog is None) if models else None
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        return None


def _matches_transcript(payload: dict, home: Path, enabled_at: float) -> bool:
    # Read only a bounded header and tail of the local root thread's rollout.
    thread = payload["session_id"]
    path = Path(payload["transcript_path"])
    if (
        not path.is_absolute()
        or not path.resolve().is_relative_to((home / "sessions").resolve())
        or not path.name.endswith(f"-{thread}.jsonl")
        or not path.is_file()
    ):
        return False
    with path.open("rb") as stream:
        first = json.loads(stream.readline(_READ_LIMIT))
        meta = first["payload"]
        if (
            first["type"] != "session_meta"
            or meta.get("id") != thread
            or meta.get("session_id", thread) != thread
            or meta.get("model_provider") != _PROVIDER
            or meta.get("parent_thread_id")
            or (codex._parse_version(str(meta.get("cli_version", ""))) or (0,)) < (0, 179, 0)
            or datetime.fromisoformat(meta["timestamp"]).timestamp() < enabled_at
        ):
            return False
        start = stream.tell()
        end = stream.seek(0, os.SEEK_END)
        if end - start > _READ_LIMIT:
            stream.seek(end - _READ_LIMIT)
            stream.readline(_READ_LIMIT)
        else:
            stream.seek(start)
        lines = stream.read(_READ_LIMIT).splitlines()
    matched = False
    turn_found = False
    for line in reversed(lines):
        record = json.loads(line)
        item = record["payload"]
        if record["type"] == "event_msg" and item.get("type") == "thread_settings_applied":
            if item["thread_settings"]["model_provider_id"] != _PROVIDER:
                return False
            if turn_found:
                return True
        if turn_found:
            continue  # Check the last provider change before this turn as well.
        if record["type"] == "event_msg" and item.get("type") in ("task_started", "turn_started"):
            if not matched or item.get("turn_id") != payload["turn_id"]:
                return False
            turn_found = True
        if record["type"] == "response_item" and item.get("call_id") == payload["tool_use_id"]:
            if matched or codex_relay_receipts.direct_spawn(item) != (
                payload["tool_use_id"],
                payload["tool_name"],
                payload["tool_input"],
            ):
                return False
            age = time.time() - datetime.fromisoformat(record["timestamp"]).timestamp()
            if not -1 <= age <= 60:
                return False
            matched = True
    return turn_found


def claim(pref: dict, payload: dict, home: Path) -> bool:
    if (
        os.environ.get(session_env.SESSION_ENV_VAR)
        or payload.get("review_only")
        or payload.get("parent_tool_use_id")
        or payload.get("agent_id")
        or payload.get("tool_target_is_remote")
        or not codex_relay_receipts.eligible_hook(payload)
    ):
        return False
    try:
        if not _matches_transcript(payload, home, pref["enabled_at"]):
            return False
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        RecursionError,
        OverflowError,
    ):
        return False
    return codex_relay_receipts.claim_direct(pref, payload)
