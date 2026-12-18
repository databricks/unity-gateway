"""The attachment-context payload one ``routes:select`` request carries.

The user's machine may run an attachment resolver hook that fetches and
caches link and file metadata. This module loads that resolver and asks it for
the payload the Smart Router reads as routing features; ucode treats the
payload as an opaque JSON object. The resolver runs, and sees the
prompt, only when the user has installed one — and only on routed
``routes:select`` calls, so turning routing off is the hard limit on the
prompt's exposure. The resolver is user-owned code that routing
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

from ucode import metrics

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
_load_lock = threading.Lock()
# The resolver thread of the latest call. While it is still running (an import
# or ``routing_context`` that never returns), later calls skip the resolver
# instead of waiting on it or leaking another stuck thread each.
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


def resolver_path() -> Path:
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
    if module is not None and not callable(getattr(module, "routing_context", None)):
        module = None
    if module is None:
        sys.modules.pop(RESOLVER_MODULE, None)
    with _load_lock:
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


def _resolver_ready(path: Path, agent: str, revision: str | None = None) -> bool:
    return _is_file(path) and _resolver_enabled(agent, revision)


# The least time the routing request keeps when the resolver runs first.
ROUTE_REQUEST_RESERVE_S = 5.0


def _resolver_enabled(agent: str, revision: str | None = None) -> bool:
    """Whether this session's revision sends attachment context at all.

    The retired flag's off value still opts the process out — exported or
    stored in the session controls — before the revision gate.
    """
    from ucode.smart_routing.config import (
        attachment_context_accepted,
        attachment_context_opted_out,
    )
    from ucode.smart_routing.session_env import effective_environment, session_revision

    # The process opt-out is checked on its own: a session control set to a true
    # value overlays the environment and must not hide an exported off value.
    if attachment_context_opted_out():
        return False
    # Strict: controls that cannot be read may hold the opt-out, so send nothing.
    try:
        environment = effective_environment(agent=agent, strict=True)
    except (OSError, UnicodeError, ValueError):
        return False
    if attachment_context_opted_out(environment):
        return False
    selected = revision if revision is not None else session_revision()
    return attachment_context_accepted(selected, environment)


def _routing_payload(
    prompt: str,
    session_id: Any,
    parent_session_id: Any,
    budget: float | None,
    path: Path,
) -> dict[str, Any] | None:
    """The readiness-checked resolver run; the caller has already gated it."""
    if budget is not None and budget <= 0:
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
        busy = _active is not None and _active.is_alive()
        if not busy:
            _silence_resolver_output()
            thread = threading.Thread(target=resolve, daemon=True, name=_RESOLVER_THREAD)
            _active = thread
            thread.start()
    if busy:
        _record_fallback("an earlier resolver call is still running")
        return None
    thread.join(wait)
    if thread.is_alive():
        _record_fallback("the resolver timed out within its budget")
        return None
    return result.get("payload")


def routing_payload(
    prompt: str,
    session_id: Any = None,
    parent_session_id: Any = None,
    *,
    agent: str,
    budget: float | None = None,
    revision: str | None = None,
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
    started = time.monotonic()
    path = resolver_path()
    if not _resolver_ready(path, agent, revision):
        return None
    # The gate's retrying reads come out of the join budget.
    if budget is not None:
        budget -= time.monotonic() - started
    return _routing_payload(prompt, session_id, parent_session_id, budget, path)


def _record_fallback(reason: str) -> None:
    # The reason is fixed text: the prompt and payload never reach metrics.
    metrics.failure(
        metrics.ATTACHMENT_CONTEXT_RESOLVE_OPERATION, reason, continued_with_fallback=True
    )


def routing_payload_within(
    timeout: float,
    prompt: str,
    session_id: Any = None,
    parent_session_id: Any = None,
    *,
    agent: str,
    revision: str | None = None,
) -> tuple[dict[str, Any] | None, float]:
    """The payload and the request timeout left once resolving it took its share.

    Routing hooks run under a fixed hook timeout, so the resolver's time comes out
    of the routing request's own timeout instead of adding to it. Without a
    resolver no payload is sent; file and revision checks still consume budget.
    A caller still inside its launch
    passes its own revision selection (the session record is not written yet);
    the hooks pass none and read their session's record.
    """
    started = time.monotonic()
    path = resolver_path()
    if not _resolver_ready(path, agent, revision):
        return None, max(1.0, timeout - (time.monotonic() - started))
    # The resolver may use only what the routing request does not need for itself.
    payload = routing_payload(
        prompt,
        session_id,
        parent_session_id,
        agent=agent,
        budget=timeout - ROUTE_REQUEST_RESERVE_S,
        revision=revision,
    )
    return payload, max(1.0, timeout - (time.monotonic() - started))
