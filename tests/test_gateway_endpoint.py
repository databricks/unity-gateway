"""Unit tests for the gateway endpoint override module (`ucode.gateway_endpoint`)."""

from __future__ import annotations

import urllib.request

from ucode.gateway_endpoint import (
    UPSTREAM_HEADER,
    active_endpoint,
    gateway_origin,
    matches_gateway_base_url,
    resolve_proxy_upstream,
    rewrite_request,
    scoped_endpoint,
)


def test_noop_when_unset(monkeypatch):
    monkeypatch.delenv("UG_GATEWAY_ENDPOINT", raising=False)
    monkeypatch.delenv("UG_MOCK_LLM_URL", raising=False)
    ws = "https://demo.cloud.databricks.com"

    assert active_endpoint() is None
    assert gateway_origin(ws) == ws
    assert matches_gateway_base_url(f"{ws}/ai-gateway/anthropic", ws, "/ai-gateway/anthropic")
    assert not matches_gateway_base_url(
        "http://127.0.0.1:41234/ai-gateway/anthropic", ws, "/ai-gateway/anthropic"
    )
    base, hdrs = resolve_proxy_upstream(ws, "ai-gateway/anthropic")
    assert base == f"{ws}/ai-gateway/anthropic"
    assert hdrs == {}

    req = urllib.request.Request(f"{ws}/api/2.1/unity-catalog/model-services")
    assert rewrite_request(req) is req


def test_override_and_scoped_context(monkeypatch):
    monkeypatch.delenv("UG_GATEWAY_ENDPOINT", raising=False)
    monkeypatch.delenv("UG_MOCK_LLM_URL", raising=False)
    ws = "https://demo.cloud.databricks.com"

    with scoped_endpoint("http://127.0.0.1:45678/"):
        assert active_endpoint() == "http://127.0.0.1:45678"
        assert gateway_origin(ws) == "http://127.0.0.1:45678"
        # Existing loopback recorder URLs are preserved untouched.
        assert gateway_origin("http://127.0.0.1:55555") == "http://127.0.0.1:55555"
        assert matches_gateway_base_url(
            "http://127.0.0.1:45678/ai-gateway/anthropic", ws, "/ai-gateway/anthropic"
        )
        base, hdrs = resolve_proxy_upstream(ws, "ai-gateway/anthropic")
        assert base == "http://127.0.0.1:45678/ai-gateway/anthropic"
        assert hdrs == {UPSTREAM_HEADER: ws}

        otel_base, otel_hdrs = resolve_proxy_upstream(ws, "ai-gateway/otel")
        assert otel_base == f"{ws}/ai-gateway/otel"
        assert otel_hdrs == {}

        req = urllib.request.Request(f"{ws}/api/2.1/unity-catalog/model-services?page_size=50")
        rewritten = rewrite_request(req)
        assert (
            rewritten.full_url
            == "http://127.0.0.1:45678/api/2.1/unity-catalog/model-services?page_size=50"
        )
        assert dict(rewritten.header_items())["X-ug-upstream"] == ws

        # Package proxies are never rewritten.
        pypi = urllib.request.Request("https://pypi-proxy.cloud.databricks.com/simple/httpx/")
        assert rewrite_request(pypi) is pypi

    assert active_endpoint() is None
