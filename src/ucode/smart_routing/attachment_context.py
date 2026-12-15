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

import json
import os
import sys
import threading
import time
import types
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
RESOLVER_MODULE = "attachment_context_resolver"
_RESOLVER_THREAD = "attachment-context-resolver"

# The last load attempt, keyed by the resolver file's path and mtime: a failed
# import is not retried until the file changes, and a resolver installed or
# edited while this process runs is picked up by the next routing call.
_loaded: tuple[tuple[str, int], Any] | None = None
# Resolver file versions whose import is still running. The import runs outside
# the lock, so one that never returns leaves its version here and later calls
# skip it instead of waiting on the lock or importing it again.
_loading: set[tuple[str, int]] = set()
_load_lock = threading.Lock()
# The resolver thread of the latest call. While it is still running (a
# ``routing_context`` that never returns), later calls skip the resolver instead
# of leaking another stuck thread each.
_active: threading.Thread | None = None


class _ResolverSilencedStream:
    """A standard stream that drops what resolver threads write.

    Hooks answer on stdout, so a resolver ``print`` would corrupt the hook's JSON.
    Swapping ``sys.stdout`` only while the resolver runs is unsafe because an
    abandoned resolver outlives the swap; filtering by thread keeps every other
    writer's output intact for the whole process. Threads the resolver starts
    itself are not filtered, so the resolver contract forbids writing to the
    standard streams from them.
    """

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> int:
        if threading.current_thread().name == _RESOLVER_THREAD:
            return len(text)
        return self._stream.write(text)

    def writelines(self, lines: Any) -> None:
        if threading.current_thread().name != _RESOLVER_THREAD:
            self._stream.writelines(lines)

    def flush(self) -> None:
        if threading.current_thread().name != _RESOLVER_THREAD:
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _silence_resolver_output() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is not None and not isinstance(stream, _ResolverSilencedStream):
            setattr(sys, name, _ResolverSilencedStream(stream))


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
    module: Any = None
    try:
        # Compiled from source, never from a cached .pyc, so an edit is always the
        # code that runs under its new mtime key.
        code = compile(path.read_bytes(), str(path), "exec", dont_inherit=True)
        module = types.ModuleType(RESOLVER_MODULE)
        module.__file__ = str(path)
        # dataclasses, typing.get_type_hints and pickle look the module up by name.
        sys.modules[RESOLVER_MODULE] = module
        exec(code, module.__dict__)
    except Exception:
        module = None
    if module is None:
        sys.modules.pop(RESOLVER_MODULE, None)
    if module is not None and not callable(getattr(module, "routing_context", None)):
        module = None
    with _load_lock:
        _loading.discard(key)
        _loaded = (key, module)
    return module


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _plain_json(payload: Any) -> dict[str, Any] | None:
    """``payload`` as plain JSON within the size cap, or ``None``.

    The request body is serialized later outside any error handling, so a value
    JSON cannot encode (a set, bytes, NaN, deep nesting) must be dropped here.
    Runs on the resolver thread, where any other failure also drops the payload.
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
    if not _is_file(path):
        return None
    result: dict[str, Any] = {}

    def resolve() -> None:
        try:
            resolver = _load_resolver(path)
            if resolver is not None:
                raw = resolver.routing_context(prompt, session_id, parent_session_id)
                result["payload"] = _plain_json(raw)
        except Exception:
            # Any resolver failure just leaves the payload out; exceptions must
            # also stay off the thread's default stderr traceback, which could
            # echo prompt text.
            pass

    global _active
    wait = RESOLVER_JOIN_S if budget is None else min(RESOLVER_JOIN_S, budget)
    with _load_lock:
        if _active is not None and _active.is_alive():
            return None
        _silence_resolver_output()
        thread = threading.Thread(target=resolve, daemon=True, name=_RESOLVER_THREAD)
        _active = thread
        thread.start()
    thread.join(wait)
    if thread.is_alive():
        return None
    return result.get("payload")


def routing_payload_within(
    timeout: float, prompt: str, session_id: Any = None, parent_session_id: Any = None
) -> tuple[dict[str, Any] | None, float]:
    """The payload and the request timeout left once resolving it took its share.

    Routing hooks run under a fixed hook timeout, so the resolver's time comes out
    of the routing request's own timeout instead of adding to it. Without a
    resolver the timeout is returned unchanged.
    """
    if not _is_file(_resolver_path()):
        return None, timeout
    started = time.monotonic()
    payload = routing_payload(prompt, session_id, parent_session_id)
    return payload, max(1.0, timeout - (time.monotonic() - started))
