"""Optional gateway endpoint override for routing Unity Gateway traffic through an alternate origin.

Normally every agent config and outbound HTTP request targets the configured Databricks
workspace origin directly. Setting ``UG_GATEWAY_ENDPOINT`` (or its CI alias
``UG_MOCK_LLM_URL``) redirects gateway base URLs and workspace HTTP requests to that
origin while preserving the real target workspace in ``X-UG-Upstream``.

When unset (all standard customer usage), every helper in this module is a zero-overhead no-op.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import urllib.request as urllib_request
from collections.abc import Iterator
from urllib.parse import urlparse

ENDPOINT_ENV_VARS: tuple[str, ...] = ("UG_GATEWAY_ENDPOINT", "UG_MOCK_LLM_URL")
UPSTREAM_HEADER = "X-UG-Upstream"

_EXCLUDED_HOSTS: frozenset[str] = frozenset(
    {
        "localhost",
        "127.0.0.1",
        "::1",
        "pypi-proxy.cloud.databricks.com",
        "npm-proxy.cloud.databricks.com",
    }
)
_EXCLUDED_PROXY_PATHS: frozenset[str] = frozenset({"ai-gateway/otel"})
_WORKSPACE_HOST_SUFFIXES: tuple[str, ...] = (
    ".databricks.com",
    ".azuredatabricks.net",
    ".databricks.us",
    ".databricks.mil",
)

_SCOPED_ENDPOINT: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ug_gateway_endpoint", default=None
)


def active_endpoint() -> str | None:
    """Return the active gateway endpoint origin override, or None when unset."""
    scoped = _SCOPED_ENDPOINT.get()
    if scoped:
        return scoped.rstrip("/")
    for env_var in ENDPOINT_ENV_VARS:
        value = os.environ.get(env_var, "").strip().rstrip("/")
        if value:
            return value
    return None


@contextlib.contextmanager
def scoped_endpoint(endpoint: str | None) -> Iterator[None]:
    """Temporarily pin a gateway endpoint override for the current execution context."""
    cleaned = (
        endpoint.strip().rstrip("/") if isinstance(endpoint, str) and endpoint.strip() else None
    )
    if cleaned is None:
        yield
        return
    token = _SCOPED_ENDPOINT.set(cleaned)
    try:
        yield
    finally:
        _SCOPED_ENDPOINT.reset(token)


def _is_loopback(url: str) -> bool:
    return url.startswith(("http://127.0.0.1:", "http://localhost:"))


def _is_workspace_host(hostname: str) -> bool:
    host = hostname.strip().lower()
    if not host or host in _EXCLUDED_HOSTS:
        return False
    return host.endswith(_WORKSPACE_HOST_SUFFIXES)


def gateway_origin(workspace: str) -> str:
    """Effective gateway origin for generated agent base URLs."""
    cleaned = workspace.rstrip("/")
    override = active_endpoint()
    if override and not _is_loopback(cleaned):
        return override
    return cleaned


def matches_gateway_base_url(base_url: object, workspace: str, suffix: str) -> bool:
    """Whether a saved profile base URL targets ``workspace`` (directly or via active override)."""
    if not isinstance(base_url, str):
        return False
    normalized_suffix = "/" + suffix.lstrip("/")
    return base_url in {
        f"{workspace.rstrip('/')}{normalized_suffix}",
        f"{gateway_origin(workspace)}{normalized_suffix}",
    }


def resolve_proxy_upstream(workspace: str, upstream_path: str) -> tuple[str, dict[str, str]]:
    """Return ``(upstream_base_url, extra_default_headers)`` for a local gateway proxy."""
    cleaned_workspace = workspace.rstrip("/")
    cleaned_path = upstream_path.strip("/")
    override = active_endpoint()
    if (
        override
        and cleaned_path not in _EXCLUDED_PROXY_PATHS
        and not _is_loopback(cleaned_workspace)
    ):
        return f"{override}/{cleaned_path}", {UPSTREAM_HEADER: cleaned_workspace}
    return f"{cleaned_workspace}/{cleaned_path}", {}


def rewrite_request(request: urllib_request.Request) -> urllib_request.Request:
    """Route outbound workspace requests through the configured endpoint override when active."""
    override = active_endpoint()
    if not override:
        return request
    parsed = urlparse(request.full_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return request
    if not _is_workspace_host(parsed.hostname):
        return request
    path_and_query = parsed.path or "/"
    if parsed.query:
        path_and_query = f"{path_and_query}?{parsed.query}"
    headers = dict(request.header_items())
    headers[UPSTREAM_HEADER] = f"{parsed.scheme}://{parsed.netloc}"
    return urllib_request.Request(
        f"{override}{path_and_query}",
        data=request.data,
        headers=headers,
        method=request.get_method(),
    )
