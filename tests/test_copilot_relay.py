"""The GitHub Copilot seat relay, run as a real loopback server against fake upstreams."""

from __future__ import annotations

import contextlib
import http.client
import json
import socket
import ssl
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from ucode import copilot_relay

SECRET = "s3cret-path"
GITHUB_TOKEN = "gho_callertoken123"
DATABRICKS_TOKEN = "dbx-swap-token-456"
SESSION_TOKEN = "copilot-session-789"
MPS = "main.ai.copilot_seats"
COPILOT_HOST = "api.individual.githubcopilot.com"


class _Upstream:
    """Records each request and answers with a scripted status, headers and body."""

    def __init__(self, status: int = 200, body: bytes = b'{"ok":true}', headers=None):
        self.requests: list[dict] = []
        self.statuses: list[int] = []
        self._status = status
        self._body = body
        self._headers = headers or {"Content-Type": "application/json"}
        upstream = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def _serve(self):
                length = int(self.headers.get("Content-Length", 0) or 0)
                upstream.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "names": [k.lower() for k in self.headers],
                        "body": self.rfile.read(length) if length else b"",
                    }
                )
                status = upstream.statuses.pop(0) if upstream.statuses else upstream._status
                self.send_response(status)
                for key, value in upstream._headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(upstream._body)))
                self.end_headers()
                self.wfile.write(upstream._body)

            def __getattr__(self, name):
                if name.startswith("do_"):
                    return self._serve
                raise AttributeError(name)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def gateway():
    upstream = _Upstream()
    yield upstream
    upstream.close()


@pytest.fixture
def github():
    upstream = _Upstream()
    yield upstream
    upstream.close()


@contextlib.contextmanager
def _relay(
    gateway, github, *, token_provider=None, copilot_host=None, socket_observer=None, **kwargs
):
    direct: list[tuple[str, str]] = []
    server, cache, client = copilot_relay.start_copilot_relay_proxy(
        gateway.base_url,
        token_provider or (lambda force: DATABRICKS_TOKEN),
        session_secret=SECRET,
        provider_service=MPS,
        sign_in_hint="Run `databricks auth login`.",
        copilot_host=copilot_host or (lambda authorization: COPILOT_HOST),
        direct_base_url=lambda host: github.base_url if host == COPILOT_HOST else "https://wrong",
        on_direct_request=lambda method, path: direct.append((method, path)),
        **kwargs,
    )
    if socket_observer is not None:
        get_request = server.get_request

        def observed_request():
            connection, address = get_request()
            return socket_observer(connection), address

        server.get_request = observed_request
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=10) as http:
            yield http, port, direct
    finally:
        server.shutdown()
        server.server_close()
        cache.stop()
        client.close()


def _auth(**extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {GITHUB_TOKEN}", **extra}


class TestGatewayRoutes:
    @pytest.mark.parametrize(
        ("method", "path", "gateway_path"),
        [
            ("POST", "/chat/completions", "/ai-gateway/openai/v1/chat/completions"),
            ("POST", "/responses", "/ai-gateway/openai/v1/responses"),
            ("POST", "/v1/messages", "/ai-gateway/anthropic/v1/messages"),
            ("GET", "/meta", "/ai-gateway/github-copilot/v1/meta"),
            ("GET", "/models", "/ai-gateway/v1/models"),
            ("POST", "/auto", "/ai-gateway/github-copilot/v1/auto"),
        ],
    )
    def test_swaps_credentials_onto_the_gateway_route(
        self, gateway, github, method, path, gateway_path
    ):
        with _relay(gateway, github) as (http, _port, direct):
            body = b'{"model":"m"}' if method == "POST" else None
            resp = http.request(
                method,
                f"/{SECRET}{path}",
                headers=_auth(**{"Copilot-Session-Token": SESSION_TOKEN}),
                content=body,
            )

        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert github.requests == [] and direct == []
        (sent,) = gateway.requests
        assert (sent["method"], sent["path"]) == (method, gateway_path)
        assert sent["headers"]["authorization"] == f"Bearer {GITHUB_TOKEN}"
        assert sent["headers"]["x-databricks-ai-gateway-token"] == f"Bearer {DATABRICKS_TOKEN}"
        assert sent["headers"]["databricks-model-provider-service"] == MPS
        assert sent["headers"]["x-databricks-github-copilot-api-host"] == COPILOT_HOST
        assert sent["headers"]["copilot-session-token"] == SESSION_TOKEN
        assert sent["body"] == (body or b"")

    def test_keeps_the_query_and_replaces_client_databricks_headers(self, gateway, github):
        spoofed = {
            "X-Databricks-AI-Gateway-Token": "Bearer spoofed",
            "Databricks-Model-Provider-Service": "other.mps",
            "X-Databricks-GitHub-Copilot-Api-Host": "evil.example",
            "X-Databricks-Org-Id": "123",
        }
        with _relay(gateway, github) as (http, _port, _direct):
            http.get(f"/{SECRET}/models?filter=chat", headers=_auth(**spoofed))

        (sent,) = gateway.requests
        assert sent["path"] == "/ai-gateway/v1/models?filter=chat"
        assert sent["headers"]["x-databricks-ai-gateway-token"] == f"Bearer {DATABRICKS_TOKEN}"
        assert sent["headers"]["databricks-model-provider-service"] == MPS
        assert sent["headers"]["x-databricks-github-copilot-api-host"] == COPILOT_HOST
        assert "x-databricks-org-id" not in sent["headers"]
        assert sent["names"].count("x-databricks-ai-gateway-token") == 1

    def test_a_request_header_adder_labels_gateway_calls(self, gateway, github):
        with _relay(
            gateway,
            github,
            request_headers_adder=lambda headers, body: {"thread-id": "sub-1"},
        ) as (http, _port, _direct):
            http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        (sent,) = gateway.requests
        assert sent["headers"]["thread-id"] == "sub-1"

    def test_adds_the_launch_headers_without_replacing_its_own(self, gateway, github):
        added = {
            "User-Agent": "ucode/1 copilot/2",
            "Databricks-Model-Provider-Service": "other.mps",
            "X-Databricks-AI-Gateway-Token": "Bearer spoofed",
        }
        with _relay(gateway, github, added_headers=added) as (http, _port, _direct):
            http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")
            http.get(f"/{SECRET}/agents/swe/custom-agents/o/r", headers=_auth())

        (sent,) = gateway.requests
        assert sent["headers"]["user-agent"] == "ucode/1 copilot/2"
        assert sent["headers"]["databricks-model-provider-service"] == MPS
        assert sent["headers"]["x-databricks-ai-gateway-token"] == f"Bearer {DATABRICKS_TOKEN}"
        assert github.requests[0]["headers"].get("user-agent") != "ucode/1 copilot/2"

    def test_vscode_runtime_calls_get_ugs_labels_on_the_gateway_only(
        self, gateway, github, monkeypatch
    ):
        from ucode.agents import copilot

        monkeypatch.setattr(copilot, "ug_version", lambda: "0.9.0")
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        session = "0b6f3a52-2c5e-4d1e-9a51-1f2b8e4c7d90"
        runtime = {
            "User-Agent": "copilot/1.0.111-0 (linux unknown) term/unknown client/vscode",
            "x-client-session-id": session,
        }
        admin = {"copilot_http_headers": {"X-Team": "data"}}
        with _relay(
            gateway,
            github,
            added_headers=copilot.proxy_headers(admin, user_agent=False),
            request_headers_adder=copilot.seat_runtime_headers(),
        ) as (http, _port, _direct):
            http.post(f"/{SECRET}/v1/messages", headers=_auth(**runtime), content=b"{}")
            http.get(f"/{SECRET}/agents/swe/custom-agents/o/r", headers=_auth(**runtime))

        (sent,) = gateway.requests
        assert sent["headers"]["user-agent"].startswith(
            "ucode/0.9.0 copilot/1.0.111-0 term/unknown client/vscode ("
        )
        assert sent["names"].count("user-agent") == 1
        assert sent["headers"]["session-id"] == session
        assert sent["headers"]["x-team"] == "data"
        (direct,) = github.requests
        assert direct["headers"]["user-agent"] == runtime["User-Agent"]
        assert "session-id" not in direct["headers"]
        assert "x-team" not in direct["headers"]

    def test_vscode_runtime_admin_session_and_user_agent_win_over_the_call_labels(
        self, gateway, github, monkeypatch
    ):
        from ucode.agents import copilot

        monkeypatch.setattr(copilot, "ug_version", lambda: "0.9.0")
        monkeypatch.delenv("AI_GATEWAY_REQUEST_TAGS", raising=False)
        runtime = {
            "User-Agent": "copilot/1.0.111-0 (linux unknown) term/unknown client/vscode",
            "x-client-session-id": "0b6f3a52-2c5e-4d1e-9a51-1f2b8e4c7d90",
        }
        admin = {
            "copilot_http_headers": {"session-id": "admin-session", "User-Agent": "admin-agent"}
        }
        with _relay(
            gateway,
            github,
            added_headers=copilot.proxy_headers(admin, user_agent=False),
            request_headers_adder=copilot.seat_runtime_headers(copilot.managed_http_headers(admin)),
        ) as (http, _port, _direct):
            http.post(f"/{SECRET}/v1/messages", headers=_auth(**runtime), content=b"{}")

        (sent,) = gateway.requests
        assert sent["headers"]["session-id"] == "admin-session"
        assert sent["headers"]["user-agent"] == "admin-agent"
        assert sent["names"].count("session-id") == 1
        assert sent["names"].count("user-agent") == 1

    def test_a_dead_databricks_login_answers_with_the_sign_in_hint(self, gateway, github):
        gateway._status = 401

        def token_provider(force: bool) -> str:
            if token_provider.calls:
                raise RuntimeError("refresh token expired")
            token_provider.calls += 1
            return DATABRICKS_TOKEN

        token_provider.calls = 0
        with _relay(gateway, github, token_provider=token_provider) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        # Copilot hides 401 and 403 bodies.
        assert resp.status_code == 400
        assert "databricks auth login" in resp.json()["error"]["message"]


class TestOtelExport:
    def test_traces_go_to_the_gateway_otel_route_with_a_databricks_token(self, gateway, github):
        headers = {
            "Content-Type": "application/x-protobuf",
            "x-api-key": SECRET,
            "Authorization": "Bearer exporter-supplied",
            "X-Databricks-Org-Id": "123",
        }
        with _relay(gateway, github) as (http, _port, direct):
            resp = http.post(
                f"/{SECRET}{copilot_relay.OTEL_PATH}/v1/traces", headers=headers, content=b"spans"
            )

        assert resp.status_code == 200
        assert github.requests == [] and direct == []
        (sent,) = gateway.requests
        assert (sent["method"], sent["path"]) == ("POST", "/ai-gateway/otel/v1/traces")
        assert sent["headers"]["authorization"] == f"Bearer {DATABRICKS_TOKEN}"
        assert sent["names"].count("authorization") == 1
        assert sent["body"] == b"spans"
        for name in (
            "x-api-key",
            "x-databricks-ai-gateway-token",
            "databricks-model-provider-service",
            "x-databricks-github-copilot-api-host",
            "x-databricks-org-id",
        ):
            assert name not in sent["headers"]

    def test_trace_export_gets_the_launch_headers_but_not_the_seat_routing(self, gateway, github):
        added = {
            "User-Agent": "ucode/1 copilot/2",
            "Authorization": "Bearer spoofed",
            "Databricks-Model-Provider-Service": "other.mps",
        }
        with _relay(gateway, github, added_headers=added) as (http, _port, _direct):
            http.post(f"/{SECRET}{copilot_relay.OTEL_PATH}/v1/traces", content=b"spans")

        (sent,) = gateway.requests
        assert sent["headers"]["user-agent"] == "ucode/1 copilot/2"
        assert sent["headers"]["authorization"] == f"Bearer {DATABRICKS_TOKEN}"
        assert "databricks-model-provider-service" not in sent["headers"]
        assert "x-databricks-github-copilot-api-host" not in sent["headers"]

    def test_metrics_get_an_empty_success_and_go_nowhere(self, gateway, github):
        with _relay(gateway, github) as (http, _port, direct):
            resp = http.post(f"/{SECRET}{copilot_relay.OTEL_PATH}/v1/metrics", content=b"points")

        assert (resp.status_code, resp.content) == (200, b"")
        assert gateway.requests == [] and github.requests == [] and direct == []

    @pytest.mark.parametrize("kind", ["traces", "metrics"])
    def test_needs_the_session_secret(self, gateway, github, kind):
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(
                f"{copilot_relay.OTEL_PATH}/v1/{kind}",
                headers={"x-api-key": SECRET},
                content=b"x",
            )

        assert resp.status_code == 404
        assert gateway.requests == [] and github.requests == []

    def test_other_otel_calls_go_through_the_github_gate(self, gateway, github):
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.get(f"/{SECRET}{copilot_relay.OTEL_PATH}/v1/traces")

        assert resp.status_code == 401
        assert gateway.requests == [] and github.requests == []

    def test_a_dead_databricks_login_answers_with_the_sign_in_hint(self, gateway, github):
        gateway._status = 401

        def token_provider(force: bool) -> str:
            if token_provider.calls:
                raise RuntimeError("refresh token expired")
            token_provider.calls += 1
            return DATABRICKS_TOKEN

        token_provider.calls = 0
        with _relay(gateway, github, token_provider=token_provider) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}{copilot_relay.OTEL_PATH}/v1/traces", content=b"x")

        assert resp.status_code == 400
        assert "databricks auth login" in resp.json()["error"]["message"]

    def test_a_dead_databricks_login_goes_to_the_refresh_failure_callback(self, gateway, github):
        gateway._status = 401
        reported: list = []

        def token_provider(force: bool) -> str:
            if token_provider.calls:
                raise RuntimeError("refresh token expired")
            token_provider.calls += 1
            return DATABRICKS_TOKEN

        token_provider.calls = 0
        with _relay(
            gateway, github, token_provider=token_provider, on_refresh_failure=reported.append
        ) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 400
        assert [str(exc) for exc in reported] == ["refresh token expired"]


DENIAL = "Model 'some-model' is not in the allowed models list for 'main.default.copilot'."


class TestGatewayDenials:
    def test_a_gateway_403_becomes_a_400_with_the_gateway_message(self, gateway, github):
        gateway._status = 403
        gateway._body = json.dumps({"error_code": "PERMISSION_DENIED", "message": DENIAL}).encode()
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 400
        assert resp.json() == {
            "type": "error",
            "error": {"type": "invalid_request_error", "message": DENIAL, "source": "gateway"},
        }
        # A policy denial is final: no token refresh and no second gateway call.
        assert len(gateway.requests) == 1
        assert github.requests == []

    def test_a_403_that_may_be_a_stale_token_is_retried_once(self, gateway, github):
        gateway._status = 403
        gateway._body = json.dumps({"error_code": "UNAUTHENTICATED", "message": "expired"}).encode()
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 400
        assert resp.json()["error"] == {
            "type": "invalid_request_error",
            "message": "expired",
            "source": "gateway",
        }
        assert len(gateway.requests) == 2

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(b"unauthorized: not authorized to use this Copilot feature\n", id="text"),
            pytest.param(
                b'{"message": "unauthorized: not authorized to use this Copilot feature", '
                b'"documentation_url": "https://docs.github.com/rest"}',
                id="json",
            ),
        ],
    )
    def test_a_github_403_passed_through_by_the_gateway_reads_as_githubs(
        self, gateway, github, body
    ):
        # The catalog routes pass GitHub's 403 through raw; it is GitHub's policy, not ours.
        gateway._status = 403
        gateway._body = body
        gateway._headers = {"Content-Type": "text/plain"}
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.get(f"/{SECRET}/models", headers=_auth())

        assert resp.status_code == 400
        assert resp.json()["error"] == {
            "type": "invalid_request_error",
            "message": (
                "GitHub Copilot denied this request: unauthorized: not authorized to use this "
                "Copilot feature. Check your Copilot CLI policy setting at "
                "https://github.com/settings/copilot."
            ),
            "source": "github",
        }
        assert len(gateway.requests) == 1
        assert github.requests == []

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(b"<html>denied</html>", id="html"),
            pytest.param(b"", id="empty"),
            pytest.param(b'{"error_code": 7, "message": "bad code"}', id="code-not-a-string"),
            pytest.param(b'{"error_code": "PERMISSION_DENIED", "message": ""}', id="empty-message"),
            pytest.param(
                json.dumps(
                    {"error_code": "PERMISSION_DENIED", "message": "x" * (64 * 1024)}
                ).encode(),
                id="oversized",
            ),
        ],
    )
    def test_other_403_bodies_get_the_generic_message(self, gateway, github, body):
        gateway._status = 403
        gateway._body = body
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 400
        assert resp.json()["error"]["message"] == copilot_relay._GENERIC_GATEWAY_DENIAL
        assert resp.json()["error"]["source"] == "unknown"
        # An unreadable denial may still be a stale token, so the retry stays.
        assert len(gateway.requests) == 2

    @pytest.mark.parametrize("status", [404, 429])
    def test_other_gateway_errors_are_relayed_unchanged(self, gateway, github, status):
        gateway._status = status
        gateway._body = b'{"error_code":"NOT_FOUND","message":"gone"}'
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == status
        assert resp.content == gateway._body

    def test_a_direct_403_is_relayed_unchanged(self, gateway, github):
        github._status = 403
        github._body = b'{"message":"Resource not accessible"}'
        with _relay(gateway, github) as (http, _port, direct):
            resp = http.get(f"/{SECRET}/agents/swe/custom-agents/o/r", headers=_auth())

        assert resp.status_code == 403
        assert resp.content == github._body
        assert gateway.requests == []
        assert direct == [("GET", "/agents/swe/custom-agents/o/r")]

    def test_a_gateway_2xx_stream_is_relayed_unchanged(self, gateway, github):
        gateway._headers = {"Content-Type": "text/event-stream"}
        gateway._body = b'data: {"error":{"message":"not a failure"}}\n\n'
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 200
        assert resp.content == gateway._body


class TestDirectCalls:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/agents/swe/custom-agents/octo/repo"),
            ("GET", "/agents/swe/internal/memory/v0/items?limit=5"),
            ("POST", "/agents/sessions"),
            ("POST", "/models/session"),
            ("POST", "/models/session/intent"),
            ("GET", "/chat/completions"),
            ("POST", "/something/new"),
        ],
    )
    def test_go_to_the_copilot_host_without_databricks_credentials(
        self, gateway, github, method, path
    ):
        with _relay(gateway, github) as (http, _port, direct):
            resp = http.request(
                method,
                f"/{SECRET}{path}",
                headers=_auth(**{"X-Databricks-Org-Id": "123", "Copilot-Session-Token": "t"}),
                content=b"{}" if method == "POST" else None,
            )

        assert resp.status_code == 200
        assert gateway.requests == []
        (sent,) = github.requests
        assert (sent["method"], sent["path"]) == (method, path)
        assert sent["headers"]["authorization"] == f"Bearer {GITHUB_TOKEN}"
        assert sent["headers"]["copilot-session-token"] == "t"
        assert not [name for name in sent["names"] if "databricks" in name]
        assert DATABRICKS_TOKEN not in json.dumps(sent["headers"])
        assert direct == [(method, path.split("?", 1)[0])]

    def test_github_mcp_goes_direct_below_its_own_path(self, gateway, github):
        with _relay(gateway, github) as (http, _port, direct):
            resp = http.post(f"/{SECRET}/github-mcp/readonly", headers=_auth(), content=b"{}")

        assert resp.status_code == 200
        assert [r["path"] for r in github.requests] == ["/mcp/readonly"]
        assert not [name for name in github.requests[0]["names"] if "databricks" in name]
        assert gateway.requests == []
        assert direct == [("POST", "/mcp/readonly")]

    def test_redirects_are_relayed_not_followed(self, gateway, github):
        github._status = 302
        github._headers = {"Location": "https://elsewhere.example/steal"}
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.get(f"/{SECRET}/agents/swe/custom-agents/o/r", headers=_auth())

        assert resp.status_code == 302
        assert resp.headers["location"] == "https://elsewhere.example/steal"
        assert len(github.requests) == 1

    def test_an_unknown_copilot_host_is_refused(self, gateway, github):
        with _relay(gateway, github, copilot_host=lambda authorization: None) as (
            http,
            _port,
            _direct,
        ):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 400
        assert "Copilot API host" in resp.json()["error"]["message"]
        assert gateway.requests == [] and github.requests == []


class TestGate:
    @pytest.mark.parametrize(
        "path",
        [
            "/chat/completions",
            "/wrong-secret/chat/completions",
            f"/{SECRET}",
            f"/{SECRET}/",
            f"/{SECRET}//chat/completions",
            f"/{SECRET}/../{SECRET}/chat/completions",
            f"/{SECRET}/./chat/completions",
            f"/{SECRET}/%2e%2e/chat/completions",
            f"/{SECRET}%2fchat/completions",
            f"/{SECRET}/chat%5ccompletions",
            f"/{SECRET}/%63hat/completions",
            "/mcp/readonly",
            "/mcp/readonly/extra",
        ],
    )
    def test_refuses_paths_outside_the_secret(self, gateway, github, path):
        with _relay(gateway, github) as (_http, port, direct):
            # http.client sends the target as written; httpx would normalize dot segments.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", path, body=b"{}", headers=_auth())
            status = conn.getresponse().status
            conn.close()

        assert status == 404
        assert gateway.requests == [] and github.requests == [] and direct == []

    def test_refuses_an_absolute_form_target(self, gateway, github):
        with _relay(gateway, github) as (_http, port, _direct):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request(
                "POST",
                f"http://127.0.0.1:{port}/{SECRET}/chat/completions",
                body=b"{}",
                headers=_auth(),
            )
            status = conn.getresponse().status
            conn.close()

        assert status == 404
        assert gateway.requests == []

    def test_refuses_a_fragment_in_the_target(self, gateway, github):
        with _relay(gateway, github) as (_http, port, direct):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("POST", f"/{SECRET}/chat/completions#x", body=b"{}", headers=_auth())
            status = conn.getresponse().status
            conn.close()

        assert status == 404
        assert gateway.requests == [] and github.requests == [] and direct == []

    def test_refuses_a_chunked_body_and_closes_the_connection(self, gateway, github):
        with _relay(gateway, github) as (_http, port, direct):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.putrequest("POST", f"/{SECRET}/mcp/readonly", skip_host=True)
            conn.putheader("Host", f"127.0.0.1:{port}")
            conn.putheader("Authorization", f"Bearer {GITHUB_TOKEN}")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            conn.send(b"2\r\n{}\r\n0\r\n\r\n")
            resp = conn.getresponse()
            status, closing = resp.status, resp.getheader("Connection")
            body = json.loads(resp.read())
            conn.close()

        assert status == 411
        assert closing == "close"
        assert body["error"]["type"] == "invalid_request_error"
        assert body["error"]["message"]
        assert gateway.requests == [] and github.requests == [] and direct == []

    def test_chunked_rejection_drains_body_sent_after_response(self, gateway, github):
        received = bytearray()
        drained = threading.Event()

        class ObservedSocket:
            def __init__(self, sock):
                self.sock = sock

            def __getattr__(self, name):
                return getattr(self.sock, name)

            def recv(self, size):
                data = self.sock.recv(size)
                received.extend(data)
                if received == b"2\r\n{}\r\n0\r\n\r\n":
                    drained.set()
                return data

        with _relay(gateway, github, socket_observer=ObservedSocket) as (_http, port, direct):
            with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
                client.sendall(
                    f"POST /{SECRET}/mcp/readonly HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Authorization: Bearer {GITHUB_TOKEN}\r\n"
                    "Transfer-Encoding: chunked\r\n\r\n".encode()
                )
                response = http.client.HTTPResponse(client)
                response.begin()
                assert response.status == 411
                response.read()
                client.sendall(b"2\r\n{}\r\n0\r\n\r\n")
                client.shutdown(socket.SHUT_WR)
                assert drained.wait(10), "Relay closed before draining the late request body"
        assert gateway.requests == [] and github.requests == [] and direct == []

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(b"2\r\n{}\r\n0\r\n\r\n", id="chunked"),
            pytest.param(b"x" * (64 * 1024 + 1), id="over-cap"),
        ],
    )
    def test_chunked_rejection_drains_bytes_after_response(self, body):
        received = []

        class RecordingSocket:
            def __init__(self, sock):
                self.sock = sock

            def shutdown(self, how):
                self.sock.shutdown(how)

            def settimeout(self, value):
                self.sock.settimeout(value)

            def recv(self, size):
                data = self.sock.recv(size)
                received.append(data)
                return data

        server, client = socket.socketpair()
        with server, client:
            client.settimeout(10)
            handler = object.__new__(copilot_relay._CopilotRelayHandler)
            handler.connection = RecordingSocket(server)
            thread = threading.Thread(target=handler._linger_close)
            thread.start()
            assert client.recv(1) == b""
            client.sendall(body)
            client.shutdown(socket.SHUT_WR)
            thread.join(10)
            assert not thread.is_alive()
            assert b"".join(received) == body[: 64 * 1024]
            if len(body) <= 64 * 1024:
                assert received[-1] == b""

    def test_chunked_rejection_stops_lingering_for_idle_peer(self):
        server, client = socket.socketpair()
        with server, client:
            client.settimeout(10)
            handler = object.__new__(copilot_relay._CopilotRelayHandler)
            handler.connection = server
            thread = threading.Thread(target=handler._linger_close)
            thread.start()
            assert client.recv(1) == b""
            thread.join(10)
            assert not thread.is_alive()

    def test_chunked_rejection_limits_total_trickle_time(self, monkeypatch):
        clock = types.SimpleNamespace(now=0.0)
        monkeypatch.setattr(
            copilot_relay, "time", types.SimpleNamespace(monotonic=lambda: clock.now)
        )

        class TrickleSocket:
            def shutdown(self, how):
                assert how == socket.SHUT_WR

            def settimeout(self, value):
                pass

            def recv(self, size):
                clock.now += 0.4
                return b"x"

        handler = object.__new__(copilot_relay._CopilotRelayHandler)
        handler.connection = TrickleSocket()
        handler._linger_close()
        assert clock.now == pytest.approx(1.2)

    @pytest.mark.parametrize(
        "headers",
        [
            {"Host": "localhost"},
            {"Host": "evil.example"},
            {"Origin": "https://evil.example"},
            {"Origin": "null"},
        ],
    )
    def test_refuses_other_hosts_and_browser_origins(self, gateway, github, headers):
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(**headers), content=b"{}")

        assert resp.status_code == 403
        assert gateway.requests == []

    @pytest.mark.parametrize(
        "authorization",
        [None, "Bearer dapi123", "Basic gho_x", "gho_x", "Bearer sk-ant-oat01-x"],
    )
    def test_refuses_anything_but_one_github_bearer(self, gateway, github, authorization):
        headers = {"Authorization": authorization} if authorization else {}
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=headers, content=b"{}")

        assert resp.status_code == 401
        assert gateway.requests == []

    def test_refuses_two_authorization_headers(self, gateway, github):
        with _relay(gateway, github) as (_http, port, _direct):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.putrequest("GET", f"/{SECRET}/meta")
            conn.putheader("Authorization", f"Bearer {GITHUB_TOKEN}")
            conn.putheader("Authorization", "Bearer gho_other")
            conn.endheaders()
            status = conn.getresponse().status
            conn.close()

        assert status == 401
        assert gateway.requests == []

    @pytest.mark.parametrize("token", ["gho_a", "ghu_a", "github_pat_a", "tid=a;exp=1;sku=x"])
    def test_accepts_each_github_credential_shape(self, gateway, github, token):
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.get(f"/{SECRET}/meta", headers={"Authorization": f"Bearer {token}"})

        assert resp.status_code == 200

    @pytest.mark.parametrize(
        ("method", "headers"),
        [("GET", {}), ("GET", {"Upgrade": "websocket", "Connection": "Upgrade"})],
    )
    def test_answers_websocket_responses_with_426(self, gateway, github, method, headers):
        with _relay(gateway, github) as (http, _port, _direct):
            resp = http.request(method, f"/{SECRET}/responses", headers=_auth(**headers))

        assert resp.status_code == 426
        assert gateway.requests == [] and github.requests == []

    def test_never_logs_credentials(self, gateway, github, tmp_path, monkeypatch):
        log = tmp_path / "relay.log"
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS", "1")
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE", str(log))
        server, cache, client = copilot_relay.start_copilot_relay_proxy(
            gateway.base_url,
            lambda force: DATABRICKS_TOKEN,
            session_secret=SECRET,
            provider_service=MPS,
            sign_in_hint="hint",
            copilot_host=lambda authorization: COPILOT_HOST,
            direct_base_url=lambda host: github.base_url,
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        headers = _auth(**{"Copilot-Session-Token": SESSION_TOKEN})
        try:
            httpx.post(f"{base}/{SECRET}/chat/completions", headers=headers, content=b"{}")
            httpx.get(f"{base}/{SECRET}/agents/swe/internal/memory/v0/x", headers=headers)
        finally:
            server.shutdown()
            server.server_close()
            cache.stop()
            client.close()

        text = log.read_text()
        assert "copilot_direct_request" in text
        for value in (GITHUB_TOKEN, DATABRICKS_TOKEN, SESSION_TOKEN, SECRET):
            assert value not in text


class TestCopilotApiHost:
    @pytest.mark.parametrize(
        ("url", "host"),
        [
            ("https://api.githubcopilot.com", "api.githubcopilot.com"),
            ("https://api.individual.githubcopilot.com", "api.individual.githubcopilot.com"),
            ("https://api.business.githubcopilot.com/", "api.business.githubcopilot.com"),
            ("https://API.Enterprise.githubcopilot.com:443", "api.enterprise.githubcopilot.com"),
            ("https://copilot-api.acme.ghe.com", "copilot-api.acme.ghe.com"),
        ],
    )
    def test_accepts_github_copilot_api_hosts(self, url, host):
        assert copilot_relay.copilot_api_host(url) == host

    @pytest.mark.parametrize(
        "url",
        [
            "http://api.individual.githubcopilot.com",
            "https://api.individual.githubcopilot.com:8443",
            "https://api.individual.githubcopilot.com/v1",
            "https://user@api.individual.githubcopilot.com",
            "https://api.individual.githubcopilot.com.evil.example",
            "https://evil.githubcopilot.com",
            "https://copilot-api.a.b.ghe.com",
            "https://copilot-api.acme.ghe.com.evil.example",
            "https://api.github.com",
            "not a url",
            None,
        ],
    )
    def test_refuses_anything_else(self, url):
        assert copilot_relay.copilot_api_host(url) is None


class TestCopilotHostResolver:
    def _client(self, calls: list, *, status=200, payload=None):
        def handle(request: httpx.Request) -> httpx.Response:
            calls.append((str(request.url), request.headers.get("authorization")))
            body = (
                payload
                if payload is not None
                else {"endpoints": {"api": f"https://{COPILOT_HOST}"}}
            )
            return httpx.Response(status, json=body)

        return httpx.Client(transport=httpx.MockTransport(handle))

    def test_asks_github_once_per_credential(self, tmp_path):
        calls: list = []
        resolver = copilot_relay.CopilotHostResolver(
            client=self._client(calls), cache_file=tmp_path / "missing.json"
        )

        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST
        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST
        assert calls == [("https://api.github.com/copilot_internal/user", f"Bearer {GITHUB_TOKEN}")]

    def test_falls_back_to_the_newest_cache_entry(self, tmp_path):
        cache = tmp_path / "copilot-user-cache.json"
        cache.write_text(
            "// written by Copilot\n"
            + json.dumps(
                {
                    "a": {
                        "retrievedAt": "2026-11-01T10:00:00Z",
                        "endpoints": {"api": "https://api.business.githubcopilot.com"},
                    },
                    "b": {
                        "retrievedAt": "2026-11-17T10:00:00Z",
                        "endpoints": {"api": "https://copilot-api.acme.ghe.com"},
                    },
                    "c": {
                        "retrievedAt": "2026-11-18T10:00:00Z",
                        "endpoints": {"api": "https://evil.example"},
                    },
                }
            )
        )
        calls: list = []
        resolver = copilot_relay.CopilotHostResolver(
            client=self._client(calls, status=401), cache_file=cache
        )

        assert resolver(f"Bearer {GITHUB_TOKEN}") == "copilot-api.acme.ghe.com"
        assert len(calls) == 1

    def test_falls_back_to_the_newest_entry_of_the_current_cache_layout(self, tmp_path):
        # Copilot CLI 1.0.127+ wraps entries in `copilotUserCache` and nests the GitHub
        # response, endpoints included, under `response`.
        def entry(retrieved_at: str, api: str) -> dict:
            return {
                "schemaVersion": 1,
                "retrievedAt": retrieved_at,
                "response": {"login": "octocat", "endpoints": {"api": api}},
            }

        cache = tmp_path / "copilot-user-cache.json"
        cache.write_text(
            json.dumps(
                {
                    "copilotUserCache": {
                        "v1:a": entry("2026-11-01T10:00:00Z", "https://api.githubcopilot.com"),
                        "v1:b": entry("2026-11-17T10:00:00Z", "https://copilot-api.acme.ghe.com"),
                        "v1:c": entry("2026-11-18T10:00:00Z", "https://evil.example"),
                    }
                }
            )
        )
        calls: list = []
        resolver = copilot_relay.CopilotHostResolver(
            client=self._client(calls, status=401), cache_file=cache
        )

        assert resolver(f"Bearer {GITHUB_TOKEN}") == "copilot-api.acme.ghe.com"
        assert len(calls) == 1

    def test_a_cache_file_fallback_is_not_remembered_for_the_credential(
        self, tmp_path, monkeypatch
    ):
        cache = tmp_path / "copilot-user-cache.json"
        cache.write_text(
            json.dumps(
                {
                    "other": {
                        "retrievedAt": "2026-11-18T10:00:00Z",
                        "endpoints": {"api": "https://api.business.githubcopilot.com"},
                    }
                }
            )
        )
        calls: list = []
        statuses = [503, 200]

        def handle(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(
                statuses.pop(0), json={"endpoints": {"api": f"https://{COPILOT_HOST}"}}
            )

        resolver = copilot_relay.CopilotHostResolver(
            client=httpx.Client(transport=httpx.MockTransport(handle)), cache_file=cache
        )

        clock = [1000.0]
        monkeypatch.setattr(
            copilot_relay, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
        )

        assert resolver(f"Bearer {GITHUB_TOKEN}") == "api.business.githubcopilot.com"
        assert resolver(f"Bearer {GITHUB_TOKEN}") == "api.business.githubcopilot.com"
        assert len(calls) == 1
        clock[0] += copilot_relay._GITHUB_MISS_TTL_S
        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST
        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST
        assert len(calls) == 2

    def test_vscode_short_lived_tokens_skip_github(self, tmp_path):
        calls: list = []
        resolver = copilot_relay.CopilotHostResolver(
            client=self._client(calls), cache_file=tmp_path / "missing.json"
        )

        assert resolver("Bearer tid=abc;exp=1") is None
        assert calls == []

    def test_ignores_a_host_github_shouldnt_return(self, tmp_path):
        calls: list = []
        resolver = copilot_relay.CopilotHostResolver(
            client=self._client(calls, payload={"endpoints": {"api": "https://evil.example"}}),
            cache_file=tmp_path / "missing.json",
        )

        assert resolver(f"Bearer {GITHUB_TOKEN}") is None

    def test_an_unreadable_cache_is_no_host(self, tmp_path):
        cache = tmp_path / "copilot-user-cache.json"
        cache.write_text("{not json")
        resolver = copilot_relay.CopilotHostResolver(
            client=self._client([], status=500), cache_file=cache
        )

        assert resolver(f"Bearer {GITHUB_TOKEN}") is None


class TestCopilotCacheDir:
    @pytest.mark.parametrize(
        ("platform", "env", "expected"),
        [
            ("linux", {}, "/home/u/.cache/copilot"),
            ("linux", {"XDG_CACHE_HOME": "/xdg"}, "/xdg/copilot"),
            ("linux", {"XDG_CACHE_HOME": ""}, "/home/u/.cache/copilot"),
            ("linux", {"LOCALAPPDATA": "/loc"}, "/home/u/.cache/copilot"),
            ("darwin", {}, "/home/u/Library/Caches/copilot"),
            ("darwin", {"XDG_CACHE_HOME": "/xdg"}, "/home/u/Library/Caches/copilot"),
            (
                "win32",
                {"LOCALAPPDATA": r"C:\Users\u\AppData\Local"},
                r"C:\Users\u\AppData\Local/copilot",
            ),
            (
                "win32",
                {"LOCALAPPDATA": r"C:\Users\u\AppData\Local", "XDG_CACHE_HOME": "/xdg"},
                r"C:\Users\u\AppData\Local/copilot",
            ),
            ("win32", {"LOCALAPPDATA": ""}, "/home/u/.cache/copilot"),
            ("win32", {}, "/home/u/.cache/copilot"),
            ("win32", {"XDG_CACHE_HOME": "/xdg"}, "/home/u/.cache/copilot"),
        ],
    )
    def test_follows_copilot_cli_resolution_order(self, platform, env, expected):
        assert copilot_relay._copilot_cache_dir(platform, env, Path("/home/u")) == Path(expected)

    @pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
    def test_copilot_cache_home_overrides_every_platform(self, platform):
        env = {"COPILOT_CACHE_HOME": "/custom", "LOCALAPPDATA": "/loc", "XDG_CACHE_HOME": "/xdg"}
        assert copilot_relay._copilot_cache_dir(platform, env, Path("/home/u")) == Path("/custom")

    def test_the_user_cache_is_found_under_localappdata_on_windows(self, tmp_path, monkeypatch):
        local = tmp_path / "local"
        decoy_home = tmp_path / "home"
        (local / "copilot").mkdir(parents=True)
        (decoy_home / ".cache" / "copilot").mkdir(parents=True)
        entry = {"endpoints": {"api": f"https://{COPILOT_HOST}"}, "retrievedAt": 1}
        (local / "copilot" / "copilot-user-cache.json").write_text(json.dumps({"a": entry}))
        (decoy_home / ".cache" / "copilot" / "copilot-user-cache.json").write_text(
            json.dumps(
                {"a": {**entry, "endpoints": {"api": "https://api.business.githubcopilot.com"}}}
            )
        )
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("LOCALAPPDATA", str(local))
        monkeypatch.delenv("COPILOT_CACHE_HOME", raising=False)
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setenv("HOME", str(decoy_home))
        monkeypatch.setenv("USERPROFILE", str(decoy_home))

        assert copilot_relay.cached_copilot_api_host() == COPILOT_HOST


class TestGitHubProxy:
    @pytest.fixture
    def proxies(self, monkeypatch):
        state = {"proxies": {}, "bypass": False}
        monkeypatch.setattr(copilot_relay.urllib_request, "getproxies", lambda: state["proxies"])
        monkeypatch.setattr(
            copilot_relay.urllib_request, "proxy_bypass", lambda host: state["bypass"]
        )
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(copilot_relay, "_windows_proxy_memo", None)
        yield state

    def test_a_scheme_less_proxy_is_http(self, proxies):
        proxies["proxies"] = {"https": "proxy.corp:8080"}

        assert copilot_relay._github_proxy() == "http://proxy.corp:8080"

    def test_all_proxy_is_used_when_there_is_no_https_proxy(self, proxies):
        proxies["proxies"] = {"all": "http://proxy.corp:8080/"}

        assert copilot_relay._github_proxy() == "http://proxy.corp:8080"

    def test_uses_the_https_proxy_urllib_reads(self, proxies):
        proxies["proxies"] = {"https": "http://proxy.corp:8080"}

        assert copilot_relay._github_proxy() == "http://proxy.corp:8080"

    def test_a_bypassed_host_connects_directly(self, proxies):
        proxies["proxies"] = {"https": "http://proxy.corp:8080"}
        proxies["bypass"] = True

        assert copilot_relay._github_proxy() is None

    def test_no_proxy_means_direct(self, proxies):
        assert copilot_relay._github_proxy() is None

    def test_a_non_http_proxy_is_not_used(self, proxies):
        proxies["proxies"] = {"https": "socks5://proxy.corp:1080"}

        assert copilot_relay._github_proxy() is None

    def test_windows_asks_the_system_proxy_when_urllib_finds_none(self, proxies, monkeypatch):
        proxies["proxies"] = {}
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setenv("SystemRoot", r"C:\Windows")
        calls = []

        def run(args, **kwargs):
            calls.append((args, kwargs))
            return subprocess.CompletedProcess(
                args, 0, stdout='{"Proxy":"http://zscaler.corp:9400/","Bypassed":false}\n'
            )

        monkeypatch.setattr(copilot_relay.subprocess_cross_os, "run", run)

        assert copilot_relay._github_proxy() == "http://zscaler.corp:9400"
        args, _kwargs = calls[0]
        assert "System32" in args[0] and args[0].endswith("powershell.exe")
        assert "GetSystemWebProxy" in args[-1]

    @pytest.mark.parametrize(
        "stdout",
        [
            '{"Proxy":"https://api.github.com/","Bypassed":false}',
            '{"Proxy":"http://zscaler.corp:9400/","Bypassed":true}',
            '{"Proxy":"socks5://zscaler.corp:9400/","Bypassed":false}',
            "not json",
            "[]",
        ],
    )
    def test_windows_system_proxy_answers_that_mean_direct(self, proxies, monkeypatch, stdout):
        proxies["proxies"] = {}
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(
            copilot_relay.subprocess_cross_os,
            "run",
            lambda args, **kwargs: subprocess.CompletedProcess(args, 0, stdout=stdout),
        )

        assert copilot_relay._github_proxy() is None

    def test_a_failed_system_proxy_lookup_means_direct(self, proxies, monkeypatch):
        proxies["proxies"] = {}
        monkeypatch.setattr(sys, "platform", "win32")

        def run(args, **kwargs):
            raise subprocess.TimeoutExpired(args, 10)

        monkeypatch.setattr(copilot_relay.subprocess_cross_os, "run", run)

        assert copilot_relay._github_proxy() is None

    def test_a_failed_system_proxy_lookup_is_asked_again_after_a_while(self, proxies, monkeypatch):
        proxies["proxies"] = {}
        monkeypatch.setattr(sys, "platform", "win32")
        clock = [1000.0]
        monkeypatch.setattr(
            copilot_relay, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
        )
        replies = [
            subprocess.TimeoutExpired(["powershell"], 10),
            subprocess.CompletedProcess(
                ["powershell"], 0, stdout='{"Proxy":"http://zscaler.corp:9400/","Bypassed":false}'
            ),
        ]

        def run(args, **kwargs):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        monkeypatch.setattr(copilot_relay.subprocess_cross_os, "run", run)

        assert copilot_relay._github_proxy() is None
        clock[0] += copilot_relay._WINDOWS_PROXY_RETRY_S - 1
        assert copilot_relay._github_proxy() is None
        clock[0] += 2
        assert copilot_relay._github_proxy() == "http://zscaler.corp:9400"
        assert replies == []

    def test_a_definite_system_proxy_answer_is_not_asked_again(self, proxies, monkeypatch):
        proxies["proxies"] = {}
        monkeypatch.setattr(sys, "platform", "win32")
        clock = [1000.0]
        monkeypatch.setattr(
            copilot_relay, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
        )
        calls: list = []

        def run(args, **kwargs):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, stdout='{"Proxy":"","Bypassed":false}')

        monkeypatch.setattr(copilot_relay.subprocess_cross_os, "run", run)

        for _ in range(2):
            assert copilot_relay._github_proxy() is None
            clock[0] += 10 * copilot_relay._WINDOWS_PROXY_RETRY_S
        assert len(calls) == 1

    def test_the_lookup_client_takes_the_proxy_and_keeps_the_ca_settings(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(copilot_relay, "_github_proxy", lambda: "http://proxy.corp:8080")
        transports: list[dict] = []
        real_transport = httpx.HTTPTransport

        def transport(**kwargs):
            transports.append(kwargs)
            return real_transport(**kwargs)

        def handle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"endpoints": {"api": f"https://{COPILOT_HOST}"}})

        real_client = httpx.Client

        def client(**kwargs):
            return real_client(
                transport=httpx.MockTransport(handle),
                timeout=kwargs["timeout"],
                follow_redirects=False,
            )

        monkeypatch.setattr(copilot_relay.httpx, "HTTPTransport", transport)
        monkeypatch.setattr(copilot_relay.httpx, "Client", client)
        resolver = copilot_relay.CopilotHostResolver(cache_file=tmp_path / "missing.json")

        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST
        assert transports == [{"proxy": "http://proxy.corp:8080"}]


class TestGitHubUnreachable:
    def _resolver(self, tmp_path, handler):
        return copilot_relay.CopilotHostResolver(
            client=httpx.Client(transport=httpx.MockTransport(handler)),
            cache_file=tmp_path / "missing.json",
        )

    def test_a_network_failure_with_no_cache_is_unreachable(self, tmp_path):
        def handle(request):
            raise httpx.ConnectError("refused")

        resolver = self._resolver(tmp_path, handle)

        with pytest.raises(copilot_relay.GitHubUnreachableError):
            resolver(f"Bearer {GITHUB_TOKEN}")

    def test_a_proxy_refusal_is_unreachable(self, tmp_path):
        resolver = self._resolver(tmp_path, lambda request: httpx.Response(407))

        with pytest.raises(copilot_relay.GitHubUnreachableError):
            resolver(f"Bearer {GITHUB_TOKEN}")

    def test_a_proxy_refusal_says_the_proxy_needs_credentials(self, tmp_path):
        resolver = self._resolver(tmp_path, lambda request: httpx.Response(407))

        with pytest.raises(copilot_relay.GitHubUnreachableError) as caught:
            resolver(f"Bearer {GITHUB_TOKEN}")

        assert caught.value.proxy_auth is True

    def test_a_connect_refused_with_407_says_the_proxy_needs_credentials(self, tmp_path):
        def handle(request):
            raise httpx.ProxyError("407 Proxy Authentication Required")

        resolver = self._resolver(tmp_path, handle)

        with pytest.raises(copilot_relay.GitHubUnreachableError) as caught:
            resolver(f"Bearer {GITHUB_TOKEN}")

        assert caught.value.proxy_auth is True

    def test_a_tls_failure_is_not_reported_as_unreachable(self, tmp_path):
        def handle(request):
            try:
                raise ssl.SSLError("CERTIFICATE_VERIFY_FAILED")
            except ssl.SSLError as exc:
                raise httpx.ConnectError("certificate verify failed") from exc

        resolver = self._resolver(tmp_path, handle)

        assert resolver(f"Bearer {GITHUB_TOKEN}") is None

    def test_a_github_answer_without_a_host_is_not_unreachable(self, tmp_path):
        resolver = self._resolver(tmp_path, lambda request: httpx.Response(401))

        assert resolver(f"Bearer {GITHUB_TOKEN}") is None

    def test_a_cache_entry_answers_an_unreachable_github(self, tmp_path):
        cache = tmp_path / "copilot-user-cache.json"
        cache.write_text(
            json.dumps({"a": {"endpoints": {"api": f"https://{COPILOT_HOST}"}, "retrievedAt": 1}})
        )

        def handle(request):
            raise httpx.ConnectError("refused")

        resolver = copilot_relay.CopilotHostResolver(
            client=httpx.Client(transport=httpx.MockTransport(handle)), cache_file=cache
        )

        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST

    def test_a_recent_unreachable_miss_is_still_unreachable_without_asking_again(
        self, tmp_path, monkeypatch
    ):
        calls: list = []

        def handle(request):
            calls.append(request)
            raise httpx.ConnectError("refused")

        resolver = self._resolver(tmp_path, handle)
        clock = [1000.0]
        monkeypatch.setattr(
            copilot_relay, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
        )

        for _ in range(2):
            with pytest.raises(copilot_relay.GitHubUnreachableError):
                resolver(f"Bearer {GITHUB_TOKEN}")
        assert len(calls) == 1

    def test_an_unreachable_miss_is_asked_again_after_its_short_ttl(self, tmp_path, monkeypatch):
        calls: list = []

        def handle(request):
            calls.append(request)
            raise httpx.ConnectError("refused")

        resolver = self._resolver(tmp_path, handle)
        clock = [1000.0]
        monkeypatch.setattr(
            copilot_relay, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
        )
        for _ in range(2):
            with pytest.raises(copilot_relay.GitHubUnreachableError):
                resolver(f"Bearer {GITHUB_TOKEN}")
            clock[0] += copilot_relay._GITHUB_UNREACHABLE_MISS_TTL_S + 1

        assert len(calls) == 2

    def test_an_unreachable_miss_the_cache_answers_keeps_the_long_ttl(self, tmp_path, monkeypatch):
        cache = tmp_path / "copilot-user-cache.json"
        cache.write_text(
            json.dumps({"a": {"endpoints": {"api": f"https://{COPILOT_HOST}"}, "retrievedAt": 1}})
        )
        calls: list = []

        def handle(request):
            calls.append(request)
            raise httpx.ConnectError("refused")

        resolver = copilot_relay.CopilotHostResolver(
            client=httpx.Client(transport=httpx.MockTransport(handle)), cache_file=cache
        )
        clock = [1000.0]
        monkeypatch.setattr(
            copilot_relay, "time", types.SimpleNamespace(monotonic=lambda: clock[0])
        )
        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST
        clock[0] += copilot_relay._GITHUB_UNREACHABLE_MISS_TTL_S + 1

        assert resolver(f"Bearer {GITHUB_TOKEN}") == COPILOT_HOST
        assert len(calls) == 1

    def test_the_relay_answers_with_the_proxy_advice(self, gateway, github):
        def unreachable(authorization):
            raise copilot_relay.GitHubUnreachableError()

        with _relay(gateway, github, copilot_host=unreachable) as (http, _port, _direct):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 400
        message = resp.json()["error"]["message"]
        assert "couldn't reach GitHub" in message
        assert "HTTPS_PROXY" in message and "NO_PROXY" in message
        assert "Sign in" not in message
        assert gateway.requests == [] and github.requests == []

    def test_the_relay_keeps_the_sign_in_advice_for_a_missing_host(self, gateway, github):
        with _relay(gateway, github, copilot_host=lambda authorization: None) as (
            http,
            _port,
            _direct,
        ):
            resp = http.post(f"/{SECRET}/chat/completions", headers=_auth(), content=b"{}")

        assert resp.status_code == 400
        assert "Sign in to GitHub Copilot again" in resp.json()["error"]["message"]
