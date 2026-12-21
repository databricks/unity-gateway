"""Validate direct spawn calls and deduplicate native Codex hooks for both delivery paths."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from typing import TypeGuard

import httpx

from ucode import config_io
from ucode.constants import MODEL_PROVIDER_SERVICE_HEADER, MODEL_SERVICE_PARENT_SCHEMA_HEADER
from ucode.workspace import SELECTOR_HEADER_NAMES, selector_headers

# Limit parsing and retained state independently of inference response length.
_FRAME_LIMIT = 128 * 1024
_LIFETIME = 60
_MAX_RECEIPTS = 256
_TOOL_NAMES = {"spawn_agent", "collaborationspawn_agent"}


def _key(generation: str, thread: str, turn: str, call: str, name: str, args: dict) -> str:
    fields = [generation, thread, turn, call, name, args]
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _valid_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and 0 < len(value) <= 256


def _eligible(args: object) -> TypeGuard[dict]:
    return (
        isinstance(args, dict)
        and isinstance(args.get("message"), str)
        and bool(args["message"].strip())
        and not any(key in args for key in ("model", "agent_type", "items"))
    )


def _store(key: str, *, consume: bool, used: bool = False) -> bool:
    directory = config_io.APP_DIR / "native-codex-receipts"
    if not consume:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "receipts.sqlite"
    if consume and not path.exists():
        return False
    now = time.time()
    with closing(sqlite3.connect(path, timeout=0.05)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS receipts (key TEXT PRIMARY KEY, expires REAL, used INTEGER)"
        )
        if consume:
            return (
                db.execute(
                    "UPDATE receipts SET used = 1 WHERE key = ? AND expires > ? AND used = 0",
                    (key, now),
                ).rowcount
                == 1
            )
        db.execute("DELETE FROM receipts WHERE expires <= ?", (now,))
        return (
            db.execute(
                "INSERT OR IGNORE INTO receipts SELECT ?, ?, ? WHERE (SELECT count(*) FROM receipts) < ?",
                (key, now + _LIFETIME, used, _MAX_RECEIPTS),
            ).rowcount
            == 1
        )


def eligible_hook(payload: dict) -> bool:
    if (
        payload.get("tool_name") not in _TOOL_NAMES
        or payload.get("hook_event_name") != "PreToolUse"
    ):
        return False
    args = payload.get("tool_input")
    thread, turn, call = (payload.get(k) for k in ("session_id", "turn_id", "tool_use_id"))
    return _eligible(args) and _valid_id(thread) and _valid_id(turn) and _valid_id(call)


def _hook_key(preference: dict, payload: dict) -> str:
    return _key(
        preference["generation"],
        payload["session_id"],
        payload["turn_id"],
        payload["tool_use_id"],
        payload["tool_name"],
        payload["tool_input"],
    )


def consume(preference: dict, payload: dict) -> bool:
    return eligible_hook(payload) and _store(_hook_key(preference, payload), consume=True)


def claim_direct(preference: dict, payload: dict) -> bool:
    """Record a verified local spawn once, even across concurrent hook processes."""
    return _store(_hook_key(preference, payload), consume=False, used=True)


def _direct_spawn(data: bytes) -> tuple[str, str, dict] | None:
    if b'"response.output_item.done"' not in data:
        return None
    try:
        event = json.loads(data)
        if not isinstance(event, dict) or event.get("type") != "response.output_item.done":
            return None
        return direct_spawn(event.get("item"))
    except (ValueError, RecursionError):
        return None


def direct_spawn(item: object) -> tuple[str, str, dict] | None:
    try:
        if not isinstance(item, dict) or (item.get("type"), item.get("name")) != (
            "function_call",
            "spawn_agent",
        ):
            return None
        namespace = item.get("namespace")
        if namespace not in (None, "multi_agent_v1", "collaboration"):
            return None
        # Codex v2 treats an unannotated string assignment as opaque. V1's string
        # message is plaintext by default. Never route opaque assignments.
        if item.get("encrypted_function_args") != [] and not (
            namespace == "multi_agent_v1" and "encrypted_function_args" not in item
        ):
            return None
        args = json.loads(item["arguments"])
        call = item.get("call_id")
        if _valid_id(call) and _eligible(args):
            return (
                call,
                "collaborationspawn_agent" if namespace == "collaboration" else "spawn_agent",
                args,
            )
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def observer(resp: httpx.Response, preference: dict) -> Callable[[bytes], None] | None:
    """Observe complete SSE data lines before their bytes reach the native hook."""
    request = resp.request
    host = preference["host"]
    if (
        request.method != "POST"
        or not host.startswith("https://")
        or str(request.url) != host.rstrip("/") + "/ai-gateway/codex/v1/responses"
        or resp.status_code != 200
        or resp.headers.get("content-type", "").split(";")[0].strip().lower() != "text/event-stream"
        or resp.headers.get("content-encoding", "identity").lower() != "identity"
    ):
        return None
    expected = selector_headers(preference.get("workspace_id"))
    wanted = {
        **dict.fromkeys(SELECTOR_HEADER_NAMES),
        **expected,
        MODEL_PROVIDER_SERVICE_HEADER: preference.get("provider"),
        MODEL_SERVICE_PARENT_SCHEMA_HEADER: preference.get("schema"),
    }
    for name, value in wanted.items():
        if request.headers.get_list(name) != ([value] if value else []):
            return None
    try:
        meta = json.loads(request.headers.get("x-codex-turn-metadata", ""))
    except ValueError:
        return None
    if not isinstance(meta, dict):
        return None
    thread, turn = meta.get("thread_id"), meta.get("turn_id")
    if not _valid_id(thread) or not _valid_id(turn) or thread != meta.get("session_id"):
        return None

    pending = bytearray()
    discard_line = False
    candidate = None
    data_lines = 0

    def feed(chunk: bytes) -> None:
        nonlocal discard_line, candidate, data_lines
        offset = 0
        while offset < len(chunk):
            end = chunk.find(b"\n", offset)
            stop = len(chunk) if end < 0 else end
            if not discard_line and len(pending) + stop - offset <= _FRAME_LIMIT:
                pending.extend(memoryview(chunk)[offset:stop])
            else:
                discard_line = True
            if end < 0:
                break
            if discard_line:
                data_lines += 1
                candidate = None
            elif pending in (b"", b"\r"):
                if candidate is not None and data_lines == 1:
                    call, name, args = candidate
                    _store(
                        _key(preference["generation"], thread, turn, call, name, args),
                        consume=False,
                    )
                candidate = None
                data_lines = 0
            elif pending.startswith(b"data:"):
                data_lines += 1
                candidate = _direct_spawn(bytes(pending[5:])) if data_lines == 1 else None
            pending.clear()
            discard_line = False
            offset = end + 1

    return feed
