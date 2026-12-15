"""The attachment-context payload one ``routes:select`` request carries.

The user's machine may run an attachment resolver hook that fetches and
caches link and file metadata. This module loads that resolver and asks it for
the payload the Smart Router reads as routing features; ucode treats the
payload as an opaque JSON object. The resolver is user-owned code that routing
must never depend on: a missing file, an exception, a resolver that outlives
its budget, or a payload that is not plain JSON within the size cap each yield
``None``, and the request goes out without the payload. Nothing here ever logs
the payload or the prompt handed to the resolver.
"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
from pathlib import Path
from typing import Any

# The routing budget the resolver contract gives itself. Loading and calling the
# resolver both run inside it, so a stuck import or call delays one routing call
# by at most this much and its daemon thread dies with the process.
RESOLVER_JOIN_S = 2.5
# The Smart Router caps a whole request at 262,144 bytes; the payload keeps the
# rest of that budget for the prompt, the instruction, and the route options.
MAX_PAYLOAD_BYTES = 131_072
DEFAULT_RESOLVER_DIR = Path.home() / ".local" / "share" / "attachment-context"
RESOLVER_ENV_VAR = "ATTACHMENT_CONTEXT_DIR"

# The last load attempt, keyed by the resolver file's path and mtime: a failed
# import is not retried until the file changes, and a resolver installed or
# edited while this process runs is picked up by the next routing call.
_loaded: tuple[tuple[str, int], Any] | None = None
# Resolver file versions whose import is still running. The import runs outside
# the lock, so one that never returns leaves its version here and later calls
# skip it instead of waiting on the lock or importing it again.
_loading: set[tuple[str, int]] = set()
_load_lock = threading.Lock()


def _resolver_path() -> Path:
    directory = os.environ.get(RESOLVER_ENV_VAR)
    return (Path(directory) if directory else DEFAULT_RESOLVER_DIR) / "resolver.py"


def _load_resolver(path: Path) -> Any:
    """The resolver module at ``path``, or ``None`` when it cannot be used."""
    global _loaded
    try:
        key = (str(path), path.stat().st_mtime_ns)
    except OSError:
        return None
    with _load_lock:
        if _loaded is not None and _loaded[0] == key:
            return _loaded[1]
        if key in _loading:
            return None
        _loading.add(key)
    module = None
    try:
        spec = importlib.util.spec_from_file_location("attachment_context_resolver", path)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
    except Exception:
        module = None
    if module is not None and not callable(getattr(module, "routing_context", None)):
        module = None
    with _load_lock:
        _loading.discard(key)
        _loaded = (key, module)
    return module


def _plain_json(payload: Any) -> dict[str, Any] | None:
    """``payload`` as plain JSON within the size cap, or ``None``.

    The request body is serialized later outside any error handling, so a value
    JSON cannot encode (a set, bytes, NaN) must be dropped here.
    """
    if not isinstance(payload, dict):
        return None
    try:
        encoded = json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return None
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return None
    return json.loads(encoded)


def routing_payload(
    prompt: str,
    session_id: Any = None,
    parent_session_id: Any = None,
    *,
    budget: float | None = None,
) -> dict[str, Any] | None:
    """The attachment payload for one routing call, or ``None``.

    Loading the resolver and calling ``routing_context(prompt, session_id,
    parent_session_id)`` run on a daemon thread joined for at most
    ``RESOLVER_JOIN_S`` seconds, or ``budget`` when the caller has less left.
    A resolver that hangs past the join is abandoned and routing continues
    without the payload.
    """
    if budget is not None and budget <= 0:
        return None
    path = _resolver_path()
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    result: dict[str, Any] = {}

    def resolve() -> None:
        try:
            resolver = _load_resolver(path)
            if resolver is not None:
                result["payload"] = resolver.routing_context(prompt, session_id, parent_session_id)
        except Exception:
            # Any resolver failure just leaves the payload out; exceptions must
            # also stay off the thread's default stderr traceback, which could
            # echo prompt text.
            pass

    wait = RESOLVER_JOIN_S if budget is None else min(RESOLVER_JOIN_S, budget)
    thread = threading.Thread(target=resolve, daemon=True, name="attachment-context-resolver")
    thread.start()
    thread.join(wait)
    if thread.is_alive():
        return None
    return _plain_json(result.get("payload"))
