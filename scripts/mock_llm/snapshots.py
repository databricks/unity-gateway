"""Read-only snapshot cache for Unity Gateway control-plane catalog endpoints.

Caches whitelisted read-only GET responses in memory per `(upstream_host, method,
path_and_query, selector_headers, auth_fingerprint)` so each unique catalog query hits
upstream at most once per job.
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any

from scripts.mock_llm.engine import MockResponse
from scripts.mock_llm.redaction import redact_json, redact_text

SNAPSHOT_WHITELIST_GROUPS: frozenset[str] = frozenset(
    {
        "uc_model_services",
        "anthropic_models",
        "coding_agent_configs",
        "uc_model_provider_services",
        "codex_models",
        "uc_mcp_services",
        "uc_skills",
    }
)

_KEY_HEADERS: tuple[str, ...] = (
    "databricks-model-provider-service",
    "databricks-model-service-parent-schema",
    "x-databricks-org-id",
    "x-databricks-workspace-id",
)


def _auth_fingerprint(lower_headers: dict[str, str]) -> str:
    cred = (
        lower_headers.get("authorization")
        or lower_headers.get("x-databricks-ai-gateway-token")
        or lower_headers.get("x-api-key")
        or ""
    ).strip()
    if not cred:
        return ""
    return hashlib.sha256(cred.encode("utf-8")).hexdigest()[:16]


def make_snapshot_key(
    upstream_host: str,
    method: str,
    path_and_query: str,
    headers: dict[str, str],
) -> str:
    lower_headers = {k.lower(): v.strip() for k, v in headers.items()}
    selector = {k: lower_headers[k] for k in _KEY_HEADERS if lower_headers.get(k)}
    raw = json.dumps(
        {
            "host": upstream_host.lower(),
            "method": method.upper(),
            "path": path_and_query,
            "headers": selector,
            "auth": _auth_fingerprint(lower_headers),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class SnapshotStore:
    """Thread-safe snapshot lookup + record-once cache for whitelisted GET endpoints."""

    def __init__(self, *, capture_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._capture_path = capture_path

    def get(
        self,
        upstream_host: str,
        method: str,
        path_and_query: str,
        headers: dict[str, str],
    ) -> MockResponse | None:
        if method.upper() != "GET":
            return None
        # Never serve cached responses to unauthenticated requests (preserves 401 auth tests).
        lower_headers = {k.lower(): v for k, v in headers.items()}
        if not (
            lower_headers.get("authorization")
            or lower_headers.get("x-databricks-ai-gateway-token")
            or lower_headers.get("x-api-key")
        ):
            return None
        key = make_snapshot_key(upstream_host, method, path_and_query, headers)
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return None
        body_raw = entry["body"]
        body_bytes = (
            json.dumps(body_raw).encode("utf-8")
            if isinstance(body_raw, (dict, list))
            else str(body_raw).encode("utf-8")
        )
        content_type = str(entry.get("content_type") or "application/json")
        return MockResponse(
            status_code=int(entry.get("status_code", 200)),
            headers=[("Content-Type", content_type)],
            body=body_bytes,
            summary={"rule": "snapshot_cache_hit", "snapshot_key": key},
        )

    def invalidate_host(self, upstream_host: str) -> int:
        """Drop every cached response for a host after a write so later reads see it."""
        host = upstream_host.lower()
        with self._lock:
            stale = [k for k, e in self._entries.items() if e.get("host") == host]
            for key in stale:
                del self._entries[key]
        return len(stale)

    def put(
        self,
        *,
        upstream_host: str,
        method: str,
        path_and_query: str,
        headers: dict[str, str],
        status_code: int,
        content_type: str,
        body: bytes,
    ) -> None:
        if method.upper() != "GET" or status_code != 200:
            return
        lower_headers = {k.lower(): v for k, v in headers.items()}
        if not (
            lower_headers.get("authorization")
            or lower_headers.get("x-databricks-ai-gateway-token")
            or lower_headers.get("x-api-key")
        ):
            return
        key = make_snapshot_key(upstream_host, method, path_and_query, headers)
        is_json = "json" in (content_type or "application/json").lower()
        # Serve the exact upstream body; redact only the copy written to the evidence file
        # (redaction would otherwise rewrite real values such as principal emails).
        try:
            parsed: Any = json.loads(body.decode("utf-8"))
            redacted: Any = redact_json(parsed)
        except (UnicodeDecodeError, json.JSONDecodeError):
            if is_json:
                # Never cache undecoded/compressed binary bytes as JSON.
                return
            parsed = body.decode("utf-8", errors="replace")
            redacted = redact_text(parsed)

        entry = {
            "host": upstream_host.lower(),
            "method": method.upper(),
            "path": path_and_query,
            "status_code": status_code,
            "content_type": content_type or "application/json",
            "body": parsed,
            "redacted_body": redacted,
        }
        with self._lock:
            if key in self._entries:
                return
            self._entries[key] = entry
            if self._capture_path is not None:
                try:
                    self._capture_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self._capture_path.with_suffix(".json.tmp")
                    evidence = {
                        k: {**e, "body": e.get("redacted_body", e["body"])}
                        for k, e in self._entries.items()
                    }
                    for e in evidence.values():
                        e.pop("redacted_body", None)
                    tmp.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
                    tmp.replace(self._capture_path)
                except OSError:
                    pass
