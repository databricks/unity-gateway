"""When the Databricks CLI says each access token it minted expires, keyed by the token value."""

from __future__ import annotations

import threading
import time

_MAX_TOKENS = 32
_LOCK = threading.Lock()
_EXPIRES_AT: dict[str, float] = {}


def record(token: str, lifetime_s: float | None) -> None:
    if not token or lifetime_s is None:
        return
    with _LOCK:
        if token not in _EXPIRES_AT and len(_EXPIRES_AT) >= _MAX_TOKENS:
            _EXPIRES_AT.pop(next(iter(_EXPIRES_AT)))
        _EXPIRES_AT[token] = time.time() + lifetime_s


def expires_at(token: str) -> float | None:
    with _LOCK:
        return _EXPIRES_AT.get(token)


def remaining_s(token: str) -> float | None:
    expiry = expires_at(token)
    return None if expiry is None else expiry - time.time()
