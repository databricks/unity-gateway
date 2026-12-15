"""The attachment-context payload one ``routes:select`` request carries.

The user's machine may run an attachment resolver hook that fetches and
caches link and file metadata. This module loads that resolver and asks it for
the payload the Smart Router reads as routing features; ucode treats the
payload as an opaque JSON object. The resolver is user-owned code that
routing must never depend on: a missing file, an exception, or a resolver that
outlives its budget each yield ``None``, and the request goes out without the
payload. Nothing here ever logs the payload or the prompt handed to the
resolver.
"""

from __future__ import annotations

import importlib.util
import os
import threading
from pathlib import Path
from typing import Any

# The routing budget the resolver contract gives itself; the join never waits
# longer, so a stuck resolver delays one routing call by at most this much and
# its daemon thread dies with the process.
RESOLVER_JOIN_S = 2.5
DEFAULT_RESOLVER_DIR = Path.home() / ".local" / "share" / "attachment-context"
RESOLVER_ENV_VAR = "ATTACHMENT_CONTEXT_DIR"

_resolver: Any = None


def _load_resolver() -> Any:
    """Import the hook's resolver once per process; a failure loads nothing.

    Only a successful import is cached, so a resolver installed while this
    process runs is picked up by the next routing call.
    """
    global _resolver
    if _resolver is not None:
        return _resolver
    directory = os.environ.get(RESOLVER_ENV_VAR)
    path = (Path(directory) if directory else DEFAULT_RESOLVER_DIR) / "resolver.py"
    try:
        spec = importlib.util.spec_from_file_location("attachment_context_resolver", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        return None
    if not callable(getattr(module, "routing_context", None)):
        return None
    _resolver = module
    return module


def routing_payload(
    prompt: str, session_id: Any = None, parent_session_id: Any = None
) -> dict[str, Any] | None:
    """The attachment payload for one routing call, or ``None``.

    ``routing_context(prompt, session_id, parent_session_id)`` runs on a daemon
    thread joined for at most ``RESOLVER_JOIN_S`` seconds. A resolver that
    hangs past the join is abandoned and routing continues without the payload;
    a non-dict result is dropped just like a failure.
    """
    resolver = _load_resolver()
    if resolver is None:
        return None
    result: dict[str, Any] = {}

    def resolve() -> None:
        try:
            result["payload"] = resolver.routing_context(prompt, session_id, parent_session_id)
        except Exception:
            # Any resolver failure just leaves the payload out; exceptions must
            # also stay off the thread's default stderr traceback, which could
            # echo prompt text.
            pass

    thread = threading.Thread(target=resolve, daemon=True, name="attachment-context-resolver")
    thread.start()
    thread.join(RESOLVER_JOIN_S)
    payload = result.get("payload")
    return payload if isinstance(payload, dict) else None
