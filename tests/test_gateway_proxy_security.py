"""Credential confinement with synthetic tokens and mocked outbound HTTP only."""

from __future__ import annotations

import base64
import io
import json
from email.message import Message

import httpx
import pytest

from ucode import gateway_proxy


@pytest.fixture(params=["claude", "codex", "codex-model-service", "otel", "gateway-auth"])
def proxy_handler(request):
    tokens = []
    lookups = []
    outbound = []
    expired_claims = base64.urlsafe_b64encode(json.dumps({"exp": 1}).encode()).rstrip(b"=").decode()
    issued_tokens = iter((f"synthetic.{expired_claims}.signature",))

    def token_provider(force):
        tokens.append(force)
        return next(issued_tokens, "synthetic-workspace-token")

    def lookup(model, token):
        lookups.append((model, token))
        return True

    workspace = "https://selected-workspace.example:8443"
    mode = request.param
    if mode == "otel":
        server, cache, original_client = gateway_proxy.start_otel_proxy(workspace, token_provider)
        path = "/v1/traces"
    elif mode == "gateway-auth":
        server, cache, original_client = gateway_proxy.start_gateway_auth_proxy(
            workspace,
            token_provider,
            session_secret="synthetic-session-secret",
            added_headers={},
            sign_in_hint="Sign in again.",
        )
        path = "/ai-gateway/anthropic/v1/messages"
    else:
        server, cache, original_client = gateway_proxy.start_relay_proxy(
            workspace,
            token_provider,
            0,
            agent="claude" if mode == "claude" else "codex",
            routes_to_subscription_relay=lookup if mode == "codex-model-service" else None,
        )
        path = "/v1/messages" if mode == "claude" else "/v1/responses"
    original_client.close()

    def respond(req):
        outbound.append(req)
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        handler = object.__new__(server.RequestHandlerClass)
        handler.server = server
        handler.client = client
        handler.path = path
        handler.command = "POST"
        handler.requestline = f"POST {path} HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.close_connection = True
        handler.headers = Message()
        handler.headers["Host"] = f"127.0.0.1:{server.server_port}"
        handler.headers["Authorization"] = "Bearer synthetic-session-secret"
        body = json.dumps({"model": "catalog.schema.service"}).encode()
        handler.headers["Content-Length"] = str(len(body))
        handler.rfile = io.BytesIO(body)
        handler.wfile = io.BytesIO()
        handler._headers_buffer = []
        tokens.clear()
        try:
            yield handler, outbound, tokens, lookups
        finally:
            cache.stop()
            server.server_close()


def _status(handler):
    return int(handler.wfile.getvalue().split(b" ", 2)[1])


@pytest.mark.parametrize(
    "path",
    [
        "https://unconfigured.example/v1/messages",
        "//unconfigured.example/v1/messages",
        "/https://unconfigured.example/v1/messages",
        "/v1/../outside",
        "/v1/%252e%252e/outside",
        "/v1/%5coutside",
        "/v1/messages#fragment",
        "/v1/%00messages",
        "/api/2.0/unrelated",
    ],
)
def test_refuses_invalid_targets_before_credentials_or_outbound_http(proxy_handler, path):
    handler, outbound, tokens, lookups = proxy_handler
    if isinstance(handler, gateway_proxy._GatewayAuthProxyHandler) and path.startswith("/v1/"):
        path = "/ai-gateway/anthropic" + path
    handler.path = path
    handler._handle()
    assert _status(handler) == 404
    assert outbound == tokens == lookups == []


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://browser.example"},
        {"Cookie": "session=synthetic"},
        {"sEc-FeTcH-SiTe": "cross-site"},
        {"Host": "unconfigured.example"},
        {"Host": "127.0.0.1:1"},
        {"Host": None},
        {"Sec-Fetch-Mode": "cors", "Origin": "https://browser.example"},
        {"Sec-Fetch-Mode": "cors", "Cookie": "session=synthetic"},
        {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
        {"Sec-Fetch-Mode": "cors", "Sec-Fetch-User": "?1"},
        {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Unknown": "value"},
        {"Sec-Fetch-Mode": "no-cors"},
        {"Sec-Fetch-Mode": "navigate"},
    ],
)
def test_refuses_browser_requests_before_credentials_or_outbound_http(proxy_handler, headers):
    handler, outbound, tokens, lookups = proxy_handler
    for name, value in headers.items():
        del handler.headers[name]
        if value is not None:
            handler.headers[name] = value
    handler._handle()
    assert _status(handler) == 403
    assert outbound == tokens == lookups == []


def test_refuses_duplicate_host_before_credentials_or_outbound_http(proxy_handler):
    handler, outbound, tokens, lookups = proxy_handler
    handler.headers["Host"] = handler.headers["Host"]
    handler._handle()
    assert _status(handler) == 403
    assert outbound == tokens == lookups == []


def test_forwards_only_to_configured_workspace_with_query_and_refreshed_token(proxy_handler):
    handler, outbound, tokens, _lookups = proxy_handler
    handler.path += "?beta=true&value=https%3A%2F%2Fexample.com"
    handler._handle()
    assert _status(handler) == 200
    assert tokens
    assert len(outbound) == 1
    req = outbound[0]
    assert (req.url.scheme, req.url.host, req.url.port) == (
        "https",
        "selected-workspace.example",
        8443,
    )
    assert req.url.params["beta"] == "true"
    assert req.url.params["value"] == "https://example.com"
    assert req.url.path == handler.upstream_base.path.rstrip("/") + handler.path.split("?")[0]
    assert any(value == "Bearer synthetic-workspace-token" for value in req.headers.values())
    assert req.content == handler.rfile.getvalue()


@pytest.mark.parametrize("path", ["/https://unconfigured.example/v1/messages", "/../outside"])
def test_destination_guard_runs_before_credentials_even_without_request_validation(
    proxy_handler, path
):
    handler, outbound, tokens, lookups = proxy_handler
    handler.path = path
    handler._forward()
    assert _status(handler) == 404
    assert outbound == tokens == lookups == []


@pytest.mark.parametrize("value", ["cors", " CoRs "])
def test_accepts_node_fetch_mode_only_for_inference(proxy_handler, value):
    handler, outbound, tokens, lookups = proxy_handler
    handler.headers["sEc-FeTcH-mOdE"] = value
    handler._handle()
    if isinstance(handler, gateway_proxy._OtelProxyHandler):
        assert _status(handler) == 403
        assert outbound == tokens == lookups == []
        return
    assert _status(handler) == 200
    assert tokens
    assert len(outbound) == 1
    assert outbound[0].url.host == "selected-workspace.example"
    assert any(
        value == "Bearer synthetic-workspace-token" for value in outbound[0].headers.values()
    )


def test_refuses_duplicate_fetch_mode_before_credentials_or_outbound_http(proxy_handler):
    handler, outbound, tokens, lookups = proxy_handler
    handler.headers["Sec-Fetch-Mode"] = "cors"
    handler.headers["Sec-Fetch-Mode"] = "navigate"
    handler._handle()
    assert _status(handler) == 403
    assert outbound == tokens == lookups == []
