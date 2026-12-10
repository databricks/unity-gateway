"""Redaction helpers so captured wire snapshots never leak credentials or tokens."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

SECRET_HEADER_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "x-databricks-ai-gateway-token",
        "x-databricks-session-token",
        "x-goog-api-key",
        "api-key",
        "cookie",
        "set-cookie",
    }
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]{8,}=*"), r"\1<redacted>"),
    (re.compile(r"\bdapi[A-Za-z0-9_-]{16,}\b"), "<redacted-pat>"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b"), "<redacted-anthropic-key>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "<redacted-api-key>"),
    (
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
        "<redacted-jwt>",
    ),
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "<redacted-email>",
    ),
)

_SECRET_KEY_SUBSTRINGS = ("token", "secret", "password", "api_key", "apikey", "authorization")


def redact_text(text: str) -> str:
    """Scrub bearer tokens, PATs, API keys, and JWTs from free text."""
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_headers(headers: Mapping[str, str] | list[tuple[str, str]]) -> dict[str, str]:
    """Return lower-cased header dict with secret headers redacted."""
    items = headers.items() if isinstance(headers, Mapping) else headers
    out: dict[str, str] = {}
    for key, value in items:
        lower = key.lower()
        if lower in SECRET_HEADER_NAMES or "token" in lower or "secret" in lower:
            out[lower] = "<redacted>"
        else:
            out[lower] = redact_text(value)
    return out


def redact_json(value: Any) -> Any:
    """Recursively redact sensitive strings and dictionary keys."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            lower = str(key).lower()
            if any(sub in lower for sub in _SECRET_KEY_SUBSTRINGS) and isinstance(item, str):
                result[key] = "<redacted>"
            else:
                result[key] = redact_json(item)
        return result
    return value
