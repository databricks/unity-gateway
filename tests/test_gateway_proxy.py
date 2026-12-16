"""Tests for the relayed refresh proxy header handling."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from ucode import databricks, gateway_proxy


def _make_jwt(exp: float | None) -> str:
    """A minimal JWT-shaped token whose payload carries `exp` (or none)."""
    claims = {"exp": exp} if exp is not None else {"sub": "x"}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"header.{payload}.sig"


class _FakeHandler:
    """Minimal stand-in exposing a `.headers` mapping like BaseHTTPRequestHandler."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


class TestForwardedRequestHeaders:
    def test_injects_swap_header_with_bearer(self):
        handler = _FakeHandler({"Authorization": "Bearer anthropic-oauth"})
        out = gateway_proxy.forwarded_request_headers(handler, "dbx-token")
        assert out["X-Databricks-AI-Gateway-Token"] == "Bearer dbx-token"

    def test_passes_authorization_through_untouched(self):
        # The caller's Anthropic OAuth must survive verbatim — the proxy never
        # reads or rewrites it.
        handler = _FakeHandler({"Authorization": "Bearer anthropic-oauth"})
        out = gateway_proxy.forwarded_request_headers(handler, "dbx-token")
        assert out["Authorization"] == "Bearer anthropic-oauth"

    def test_requests_identity_encoding_unless_client_asks(self):
        # Codex sends no Accept-Encoding and can't decode gzip; httpx would otherwise ask for it.
        out = gateway_proxy.forwarded_request_headers(_FakeHandler({}), "t")
        assert out["Accept-Encoding"] == "identity"
        handler = _FakeHandler({"accept-encoding": "gzip, br"})
        out = gateway_proxy.forwarded_request_headers(handler, "t")
        assert out["accept-encoding"] == "gzip, br"
        assert "Accept-Encoding" not in out

    def test_overwrites_client_supplied_swap_header(self):
        # A stale settings.json value must not survive; the proxy replaces it.
        handler = _FakeHandler({"X-Databricks-AI-Gateway-Token": "Bearer stale"})
        out = gateway_proxy.forwarded_request_headers(handler, "fresh")
        assert out["X-Databricks-AI-Gateway-Token"] == "Bearer fresh"

    def test_overwrites_authorization_header(self):
        handler = _FakeHandler({"Authorization": "Bearer stale"})
        out = gateway_proxy.forwarded_request_headers(
            handler, "fresh", gateway_proxy.AUTHORIZATION_HEADER
        )
        assert out["Authorization"] == "Bearer fresh"

    def test_strips_hop_by_hop_headers(self):
        handler = _FakeHandler(
            {"Host": "localhost:9", "Content-Length": "5", "Connection": "keep-alive"}
        )
        out = gateway_proxy.forwarded_request_headers(handler, "t")
        assert "Host" not in out
        assert "Content-Length" not in out
        assert "Connection" not in out

    def test_extra_strip_removes_named_headers(self):
        handler = _FakeHandler({"Databricks-Model-Provider-Service": "cat.s.mps", "Keep": "me"})
        out = gateway_proxy.forwarded_request_headers(
            handler, "t", extra_strip=frozenset({"databricks-model-provider-service"})
        )
        assert "Databricks-Model-Provider-Service" not in out
        assert out["Keep"] == "me"

    def test_databricks_route_swaps_authorization_and_drops_relay_headers(self):
        # OSS path: the Databricks token replaces the caller's OAuth in Authorization, and
        # the swap + MPS headers are dropped so the gateway serves the model directly.
        handler = _FakeHandler(
            {
                "Authorization": "Bearer anthropic-oauth",
                "X-Databricks-AI-Gateway-Token": "Bearer stale-swap",
                "Databricks-Model-Provider-Service": "cat.s.relayed_mps",
            }
        )
        out = gateway_proxy.forwarded_request_headers(
            handler,
            "dbx-token",
            gateway_proxy.AUTHORIZATION_HEADER,
            extra_strip=gateway_proxy._DATABRICKS_ROUTE_STRIP,
        )
        assert out["Authorization"] == "Bearer dbx-token"
        assert "X-Databricks-AI-Gateway-Token" not in out
        assert "Databricks-Model-Provider-Service" not in out


class TestIsDatabricksRoutedModel:
    def test_namespace_qualified_ids_route_to_databricks(self):
        for model in (
            "system.ai.claude-opus-4-8",
            "system.ai.gpt-oss-120b",
            "my_catalog.my_schema.my_model",
            "databricks-meta-llama-3-3-70b-instruct",
        ):
            assert gateway_proxy.is_databricks_routed_model(model), model

    def test_bare_anthropic_ids_relay(self):
        for model in ("claude-opus-4-1", "claude-sonnet-4-5", "claude-3-7-sonnet-20250219"):
            assert not gateway_proxy.is_databricks_routed_model(model), model

    def test_missing_model_relays(self):
        assert not gateway_proxy.is_databricks_routed_model(None)
        assert not gateway_proxy.is_databricks_routed_model("")


class TestIsUcModelService:
    def test_three_part_names_are_model_services(self):
        for model in ("my_catalog.my_schema.my_model", "main.default.claude_seat_fallback"):
            assert gateway_proxy.is_uc_model_service(model), model

    def test_databricks_hosted_ids_are_not_model_services(self):
        for model in (
            "system.ai.claude-opus-4-8",
            "system.ai.gpt-oss-120b",
            "databricks-meta-llama-3-3-70b-instruct",
        ):
            assert not gateway_proxy.is_uc_model_service(model), model

    def test_bare_and_missing_ids_are_not_model_services(self):
        for model in ("claude-opus-4-1", "claude-3-7-sonnet-20250219", "a.b", "", None):
            assert not gateway_proxy.is_uc_model_service(model), model


class TestRequestModel:
    def test_extracts_model_from_json_body(self):
        assert gateway_proxy._request_model(b'{"model": "system.ai.x", "n": 1}') == "system.ai.x"

    def test_none_for_missing_body(self):
        assert gateway_proxy._request_model(None) is None

    def test_none_for_invalid_json(self):
        assert gateway_proxy._request_model(b"not json") is None

    def test_none_for_non_object_or_non_string_model(self):
        assert gateway_proxy._request_model(b"[1, 2]") is None
        assert gateway_proxy._request_model(b'{"model": 5}') is None


class _FakeResponse:
    """Stand-in for httpx.Response exposing only what `_relay_response` reads."""

    def __init__(self, status_code: int, headers: dict[str, str], chunks):
        self.status_code = status_code
        self.headers = headers
        self._chunks = chunks
        self.chunk_sizes = []

    def iter_raw(self, chunk_size=None):
        self.chunk_sizes.append(chunk_size)
        yield from self._chunks


class _BrokenPipeWriter(io.RawIOBase):
    """A wfile stand-in that raises BrokenPipeError on write, mimicking a client
    (Claude Code) that closed the connection mid-response."""

    def write(self, _data):  # type: ignore[override]
        raise BrokenPipeError(32, "Broken pipe")


def _relay_handler(wfile, handler_class=gateway_proxy._ProxyHandler) -> gateway_proxy._ProxyHandler:
    # Bypass BaseHTTPRequestHandler.__init__ (which would service a socket);
    # we only exercise _relay_response's write path. Set the few attributes the
    # send_response/send_header machinery reads (normally populated by __init__).
    handler = object.__new__(handler_class)
    handler._metric_labels = {}
    handler._metric_bytes = 0
    handler._metric_disconnected = False
    handler._metric_error = None
    handler.wfile = wfile
    handler.request_version = "HTTP/1.1"
    handler.requestline = "POST /v1/messages HTTP/1.1"
    handler.command = "POST"
    handler._headers_buffer = []
    return handler


class TestRelayResponseClientDisconnect:
    def test_relay_swallows_broken_pipe_on_headers(self):
        # Client gone before headers flush: end_headers write raises BrokenPipe.
        handler = _relay_handler(_BrokenPipeWriter())
        resp = _FakeResponse(200, {}, [b'{"ok":true}'])
        # Must not raise — a dead client is a routine teardown, not an error.
        handler._relay_response(resp)

    def test_relay_swallows_connection_reset_mid_stream(self):
        # Headers flush ok, then the client resets while streaming body chunks.
        writes: list[bytes] = []

        class _ResetAfterHeaders(io.RawIOBase):
            def write(self, data):  # type: ignore[override]
                writes.append(bytes(data))
                if b"chunk" in bytes(data):
                    raise ConnectionResetError(54, "Connection reset by peer")
                return len(data)

            def flush(self):
                return None

        handler = _relay_handler(_ResetAfterHeaders())
        resp = _FakeResponse(200, {}, [b"chunk-of-sse-data"])
        handler._relay_response(resp)

    def test_relay_swallows_upstream_error_mid_stream(self):
        # Upstream drops mid-body after headers are already sent — we can't signal
        # a fresh error, so stop quietly rather than corrupt the response framing.
        class _Ok(io.RawIOBase):
            def write(self, data):  # type: ignore[override]
                return len(data)

            def flush(self):
                return None

        def _chunks():
            yield b"partial"
            raise httpx.ReadError("upstream dropped")

        handler = _relay_handler(_Ok())
        resp = _FakeResponse(200, {}, _chunks())
        handler._relay_response(resp)  # must not raise

    def test_relay_forwards_status_and_skips_hop_by_hop_headers(self):
        # A non-200 status (e.g. 429 rate limit) and content headers are relayed;
        # hop-by-hop framing headers are dropped.
        chunks_written: list[bytes] = []

        class _Collect(io.RawIOBase):
            def write(self, data):  # type: ignore[override]
                chunks_written.append(bytes(data))
                return len(data)

            def flush(self):
                return None

        handler = _relay_handler(_Collect())
        resp = _FakeResponse(
            429,
            {"Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            [b'{"type":"error"}'],
        )
        handler._relay_response(resp)
        blob = b"".join(chunks_written)
        assert b"429" in blob
        assert b"Content-Type: application/json" in blob
        assert b"Transfer-Encoding" not in blob  # hop-by-hop, stripped
        assert resp.chunk_sizes == [None]  # relay each upstream SSE/network chunk immediately

    def test_diagnostics_identify_upstream_mid_stream_drop(self, monkeypatch, capsys):
        monkeypatch.setenv(gateway_proxy._DIAGNOSTICS_ENV, "1")

        class _Ok(io.RawIOBase):
            def write(self, data):  # type: ignore[override]
                return len(data)

            def flush(self):
                return None

        def _chunks():
            yield b"partial"
            raise httpx.ReadError("upstream dropped")

        handler = _relay_handler(_Ok())
        handler._relay_response(
            _FakeResponse(200, {}, _chunks()),
            diagnostic_id="local-id",
            started=time.monotonic(),
        )

        line = capsys.readouterr().err.strip()
        assert line.startswith("[ucode-relay] ")
        event = json.loads(line.removeprefix("[ucode-relay] "))
        assert event["event"] == "upstream_stream_error"
        assert event["request_id"] == "local-id"
        assert event["error_type"] == "ReadError"
        assert event["bytes"] == len(b"partial")
        assert "upstream dropped" not in line

    def test_diagnostics_are_silent_by_default(self, monkeypatch, capsys):
        monkeypatch.delenv(gateway_proxy._DIAGNOSTICS_ENV, raising=False)
        handler = _relay_handler(_Collect())
        handler._relay_response(_FakeResponse(200, {}, [b"ok"]))
        assert capsys.readouterr().err == ""


class TestProxyDiagnosticFile:
    def test_appends_concurrent_events_without_terminal_output(self, tmp_path, monkeypatch, capsys):
        path = tmp_path / "proxy.log"
        monkeypatch.setenv(gateway_proxy._DIAGNOSTICS_ENV, "1")
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE", str(path))
        gateway_proxy.log_proxy_diagnostic("request_start", request_id="first")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(
                pool.map(
                    lambda i: gateway_proxy.log_proxy_diagnostic("response_complete", request_id=i),
                    range(20),
                )
            )

        events = [
            json.loads(line.removeprefix("[ucode-relay] "))
            for line in path.read_text().splitlines()
        ]
        assert isinstance(events[0].pop("timestamp_ms"), int)
        assert events[0] == {"event": "request_start", "request_id": "first"}
        assert len(events) == 21
        assert {event["request_id"] for event in events[1:]} == set(range(20))
        assert capsys.readouterr().err == ""

    def test_file_destination_does_not_enable_diagnostics(self, tmp_path, monkeypatch, capsys):
        path = tmp_path / "proxy.log"
        monkeypatch.setenv(gateway_proxy._DIAGNOSTICS_ENV, "0")
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE", str(path))
        gateway_proxy.log_proxy_diagnostic("request_start")
        assert not path.exists()
        assert capsys.readouterr().err == ""

    def test_unwritable_file_preserves_response_and_stderr_evidence(
        self, tmp_path, monkeypatch, capsys
    ):
        monkeypatch.setenv(gateway_proxy._DIAGNOSTICS_ENV, "1")
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE", str(tmp_path))
        output = _Collect()
        _relay_handler(output)._relay_response(_FakeResponse(200, {}, [b"ok"]))
        assert output.data.endswith(b"ok")
        stderr = capsys.readouterr().err
        assert "Could not write proxy diagnostics file; using stderr" in stderr
        event = json.loads(stderr.splitlines()[-1].removeprefix("[ucode-relay] "))
        assert event["event"] == "response_complete"
        assert event["status"] == 200


class TestJwtExp:
    def test_extracts_exp(self):
        assert gateway_proxy._jwt_exp(_make_jwt(1234567890.0)) == 1234567890.0

    def test_none_on_missing_exp(self):
        assert gateway_proxy._jwt_exp(_make_jwt(None)) is None

    def test_none_on_garbage(self):
        assert gateway_proxy._jwt_exp("not-a-jwt") is None


def _fake_token_provider(exp_offsets, delay=0.0):
    """Build a ``token_provider(force)`` that hands out JWTs whose exp is now+offset,
    one per successive mint (last offset repeats), recording each force flag. Set
    ``state['raise'] = True`` to make subsequent mints fail."""
    state = {"i": 0, "forces": [], "raise": False}

    def provider(force_refresh=False):
        if delay:
            time.sleep(delay)
        if state["raise"]:
            raise RuntimeError("mint failed")
        off = exp_offsets[min(state["i"], len(exp_offsets) - 1)]
        state["i"] += 1
        state["forces"].append(force_refresh)
        return _make_jwt(time.time() + off)

    return state, provider


class TestTokenCache:
    def test_initial_mint_preserves_default_nonforce_refresh(self):
        state, provider = _fake_token_provider([5000])
        gateway_proxy.TokenCache(provider)
        assert state["forces"] == [False]

    def test_fresh_token_is_not_refreshed(self):
        state, provider = _fake_token_provider([5000])
        cache = gateway_proxy.TokenCache(provider)
        _ = cache.token
        _ = cache.token
        assert state["forces"] == [False]  # no extra mint while fresh

    def test_near_expiry_preserves_default_nonforce_refresh(self):
        state, provider = _fake_token_provider([100, 5000])
        cache = gateway_proxy.TokenCache(provider)
        _ = cache.token
        assert state["forces"] == [False, False]
        _ = cache.token  # now fresh again
        assert state["forces"] == [False, False]

    def test_near_expiry_can_force_refresh(self):
        state, provider = _fake_token_provider([100, 5000])
        cache = gateway_proxy.TokenCache(provider, force_refresh_near_expiry=True)
        _ = cache.token
        assert state["forces"] == [True, True]

    def test_refresh_is_single_flighted(self):
        # A burst of concurrent requests at the expiry boundary must trigger ONE
        # refresh, not a thundering herd on the shared token cache.
        state, provider = _fake_token_provider([100, 5000], delay=0.05)
        cache = gateway_proxy.TokenCache(provider, force_refresh_near_expiry=True)
        threads = [threading.Thread(target=lambda: cache.token) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 1 forced init + exactly 1 forced refresh shared by all 10 readers.
        assert state["forces"] == [True, True]

    def test_ensure_fresh_keeps_token_when_refresh_fails(self):
        state, provider = _fake_token_provider([5000])
        cache = gateway_proxy.TokenCache(provider)
        good = cache.token

        state["raise"] = True  # subsequent mints fail
        # Force staleness so _ensure_fresh attempts a refresh, which now fails.
        cache._expiry = time.time()
        assert cache.token == good  # last good token retained, no exception

    def test_refresher_loop_survives_unexpected_error(self, monkeypatch):
        _state, provider = _fake_token_provider([5000])
        cache = gateway_proxy.TokenCache(provider)
        monkeypatch.setattr(gateway_proxy, "_REFRESHER_POLL_S", 0.01)
        ticks = []

        def boom():
            ticks.append(1)
            cache.stop()  # let the loop exit after this tick
            raise ValueError("unexpected, non-RuntimeError")

        monkeypatch.setattr(cache, "_ensure_fresh", boom)
        cache.run_refresher()  # must RETURN, not propagate — else the thread dies
        assert ticks == [1]

    def test_failed_rejection_refresh_remains_retryable(self):
        state, provider = _fake_token_provider([5000])
        cache = gateway_proxy.TokenCache(provider)
        original = cache.token_snapshot()
        state["raise"] = True
        with pytest.raises(RuntimeError, match="mint failed"):
            cache.refresh(rejected_generation=original[1])
        assert cache.token_snapshot() == original
        state["raise"] = False
        cache.refresh(rejected_generation=original[1])
        assert cache.token_snapshot()[1] == original[1] + 1
        assert state["forces"] == [False, True]


class _FakeResp:
    def __init__(self, status: int, body: bytes = b"", headers: dict | None = None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.read_called = False

    def read(self):
        self.read_called = True
        return self._body

    def iter_raw(self, _n=None):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


class _FakeClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.sent_tokens: list[str | None] = []
        self.sent_headers: list[dict] = []

    def stream(self, _method, _url, headers, content, extensions=None):
        self.sent_tokens.append(headers.get(gateway_proxy.AI_GATEWAY_TOKEN_HEADER))
        self.sent_headers.append(headers)
        return self._responses.pop(0)


class _FakeCache:
    def __init__(self):
        self._t = "Bearer-tok1"
        self.refreshed = 0

    @property
    def token(self):
        return self._t.replace("Bearer-", "")

    def token_snapshot(self):
        return self.token, self.refreshed

    def refresh(self, *, rejected_generation=None):
        self.refreshed += 1
        self._t = "Bearer-tok2"


class _RefreshFailsCache:
    """A cache whose forced refresh raises, mimicking a dead Databricks OAuth
    session that can't be re-minted non-interactively."""

    def __init__(self):
        self.refreshed = 0

    @property
    def token(self):
        return "tok1"

    def token_snapshot(self):
        return self.token, self.refreshed

    def refresh(self, *, rejected_generation=None):
        self.refreshed += 1
        raise RuntimeError("mint failed")


def _handle_handler(client, cache, wfile) -> gateway_proxy._ProxyHandler:
    h = object.__new__(gateway_proxy._ProxyHandler)
    h.client = client
    h.upstream_base = httpx.URL("https://workspace.example/ai-gateway/anthropic/")
    h.server = SimpleNamespace(server_port=1234)
    h.cache = cache
    h.headers = {"Host": "127.0.0.1:1234"}
    h.rfile = io.BytesIO(b"")
    h.path = "/v1/messages"
    h.command = "POST"
    h.wfile = wfile
    h.request_version = "HTTP/1.1"
    h.requestline = "POST /v1/messages HTTP/1.1"
    h._headers_buffer = []
    return h


class _Collect(io.RawIOBase):
    def __init__(self):
        self.data = bytearray()

    def write(self, b):  # type: ignore[override]
        self.data += bytes(b)
        return len(b)

    def flush(self):
        return None


class TestRetryOn401:
    def test_transport_failure_omits_exception_message_and_returns_502_without_retry(
        self, monkeypatch, capsys
    ):
        monkeypatch.setenv(gateway_proxy._DIAGNOSTICS_ENV, "1")
        monkeypatch.delenv(gateway_proxy._DIAGNOSTICS_FILE_ENV, raising=False)

        class FailingClient:
            calls = 0

            def stream(self, *args, extensions, **kwargs):
                self.calls += 1
                error = httpx.ReadTimeout("private-upstream-error")
                extensions["trace"]("http11.receive_response_headers.failed", {"exception": error})
                raise error

        client = FailingClient()
        cache = _FakeCache()
        output = _Collect()
        _handle_handler(client, cache, output)._handle()

        logged = capsys.readouterr().err
        events = [json.loads(line.removeprefix("[ucode-relay] ")) for line in logged.splitlines()]
        assert [event["event"] for event in events] == [
            "request_start",
            "upstream_request_start",
            "upstream_transport",
            "upstream_request_error",
        ]
        transport = events[2]
        assert transport["phase"] == "http11.receive_response_headers.failed"
        assert transport["attempt"] == 1
        assert transport["elapsed_ms"] >= 0
        assert len({event["request_id"] for event in events}) == 1
        assert events[-1]["error_type"] == "ReadTimeout"
        assert "private-upstream-error" not in logged
        assert bytes(output.data).startswith(b"HTTP/1.0 502 ")
        assert b"gateway proxy upstream error" in output.data
        assert b"private-upstream-error" not in output.data
        assert client.calls == 1
        assert cache.refreshed == 0

    def test_diagnostics_separate_token_preparation_from_upstream_attempts(
        self, monkeypatch, capsys
    ):
        monkeypatch.setenv(gateway_proxy._DIAGNOSTICS_ENV, "1")
        elapsed = [0.0]
        monkeypatch.setattr(gateway_proxy.time, "monotonic", lambda: elapsed[0])

        class TimedCache(_FakeCache):
            def token_snapshot(self):
                elapsed[0] = 1.0
                return super().token_snapshot()

            def refresh(self, **kwargs):
                elapsed[0] = 3.0
                return super().refresh(**kwargs)

        class TimedClient(_FakeClient):
            def stream(self, *args, **kwargs):
                elapsed[0] += 1.0
                return super().stream(*args, **kwargs)

        class TimedHeaders(dict):
            def items(self):
                elapsed[0] += 0.25
                return super().items()

        client = TimedClient([_FakeResp(401), _FakeResp(200, b"private-response")])
        output = _Collect()
        handler = _handle_handler(client, TimedCache(), output)
        handler.headers = TimedHeaders(
            {
                "Host": "127.0.0.1:1234",
                "Authorization": "Bearer private-token",
                "Content-Length": "15",
            }
        )
        handler.rfile = io.BytesIO(b"private-request")
        started_ms = int(time.time() * 1000)
        handler._handle()

        logged = capsys.readouterr().err
        events = [json.loads(line.removeprefix("[ucode-relay] ")) for line in logged.splitlines()]
        assert [event["event"] for event in events] == [
            "request_start",
            "upstream_request_start",
            "upstream_headers",
            "upstream_request_start",
            "upstream_headers",
            "response_complete",
        ]
        assert [(event["attempt"], event["elapsed_ms"]) for event in events[1:-1]] == [
            (1, 1250),
            (1, 2250),
            (2, 3250),
            (2, 4250),
        ]
        assert len({event["request_id"] for event in events}) == 1
        assert all(
            started_ms <= event["timestamp_ms"] <= int(time.time() * 1000) for event in events
        )
        assert "private-" not in logged
        assert bytes(output.data).endswith(b"private-response")

    @pytest.mark.parametrize("status", [401, 403])
    @pytest.mark.parametrize("same_token", [False, True])
    def test_concurrent_rejections_share_one_refresh(self, status, same_token):
        forces = []

        def provider(force):
            forces.append(force)
            return "tok1" if same_token or not force else "tok2"

        cache = gateway_proxy.TokenCache(provider)
        barrier = threading.Barrier(8, timeout=10)

        class RejectedClient(_FakeClient):
            def stream(self, *args, **kwargs):
                response = super().stream(*args, **kwargs)
                if len(self.sent_tokens) == 1:
                    barrier.wait()
                return response

        clients = [RejectedClient([_FakeResp(status), _FakeResp(200, b"ok")]) for _ in range(8)]
        outputs = [_Collect() for _ in clients]
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [
                pool.submit(_handle_handler(client, cache, output)._handle)
                for client, output in zip(clients, outputs, strict=True)
            ]
            for future in futures:
                future.result(timeout=10)
        assert forces == [False, True]
        for client, output in zip(clients, outputs, strict=True):
            assert client.sent_tokens == [
                "Bearer tok1",
                "Bearer tok1" if same_token else "Bearer tok2",
            ]
            assert bytes(output.data).endswith(b"ok")

    def test_delayed_rejection_uses_already_refreshed_token(self):
        forces = []

        def provider(force):
            forces.append(force)
            return "tok2" if force else "tok1"

        cache = gateway_proxy.TokenCache(provider)

        class DelayedRejection(_FakeClient):
            def stream(self, *args, **kwargs):
                response = super().stream(*args, **kwargs)
                if len(self.sent_tokens) == 1:
                    cache.refresh()
                return response

        client = DelayedRejection([_FakeResp(401), _FakeResp(200, b"ok")])
        output = _Collect()
        _handle_handler(client, cache, output)._handle()
        assert forces == [False, True]
        assert client.sent_tokens == ["Bearer tok1", "Bearer tok2"]
        assert bytes(output.data).endswith(b"ok")

    @pytest.mark.parametrize("background_rotates", [False, True])
    def test_nonforced_lookup_only_supersedes_a_rejection_if_token_changes(
        self, background_rotates
    ):
        forces = []

        def provider(force):
            forces.append(force)
            return "tok2" if force or (background_rotates and len(forces) > 1) else "tok1"

        cache = gateway_proxy.TokenCache(provider)

        class BackgroundRefreshClient(_FakeClient):
            def stream(self, *args, **kwargs):
                response = super().stream(*args, **kwargs)
                if len(self.sent_tokens) == 1:
                    cache._expiry = 0
                    assert cache.token == ("tok2" if background_rotates else "tok1")
                return response

        client = BackgroundRefreshClient([_FakeResp(401), _FakeResp(200, b"ok")])
        output = _Collect()
        _handle_handler(client, cache, output)._handle()
        assert forces == ([False, False] if background_rotates else [False, False, True])
        assert client.sent_tokens == ["Bearer tok1", "Bearer tok2"]
        assert bytes(output.data).endswith(b"ok")

    def test_401_forces_refresh_and_retries(self):
        # A stale swap token yields 401; the proxy force-refreshes and retries,
        # this time succeeding, so Claude Code never sees the 401.
        client = _FakeClient([_FakeResp(401, b'{"e":1}'), _FakeResp(200, b"ok")])
        cache = _FakeCache()
        out = _Collect()
        _handle_handler(client, cache, out)._handle()
        assert cache.refreshed == 1
        assert client.sent_tokens == ["Bearer tok1", "Bearer tok2"]  # retried with fresh token
        assert b"200" in bytes(out.data)
        assert b"ok" in bytes(out.data)

    def test_persistent_401_is_relayed(self):
        # If the retry also 401s, it's genuinely the Anthropic layer — relay it so
        # Claude Code re-auths Anthropic (correct), rather than looping forever.
        client = _FakeClient([_FakeResp(401, b"a"), _FakeResp(401, b"b")])
        cache = _FakeCache()
        out = _Collect()
        _handle_handler(client, cache, out)._handle()
        assert cache.refreshed == 1
        assert b"401" in bytes(out.data)

    def test_success_first_try_does_not_refresh(self):
        client = _FakeClient([_FakeResp(200, b"hi")])
        cache = _FakeCache()
        out = _Collect()
        _handle_handler(client, cache, out)._handle()
        assert cache.refreshed == 0
        assert client.sent_tokens == ["Bearer tok1"]
        assert b"hi" in bytes(out.data)

    def test_failed_refresh_surfaces_reauth_hint(self, capsys):
        # When the forced refresh itself fails (the Databricks OAuth session is
        # dead, not just the access token), the user must be told to run
        # `databricks auth login` rather than left with a bare 401 that reads as
        # an Anthropic `/login` prompt. We still retry + relay whatever comes.
        client = _FakeClient([_FakeResp(401, b"a"), _FakeResp(401, b"b")])
        cache = _RefreshFailsCache()
        out = _Collect()
        _handle_handler(client, cache, out)._handle()
        assert cache.refreshed == 1  # a refresh was attempted
        assert "databricks auth login" in capsys.readouterr().err
        assert b"401" in bytes(out.data)  # the response is still relayed


class TestStartProxyPortFallback:
    def test_loopback_server_keeps_reuse_only_on_posix(self):
        assert gateway_proxy._LoopbackHTTPServer.allow_reuse_address is (
            gateway_proxy.ThreadingHTTPServer.allow_reuse_address and os.name != "nt"
        )

    def test_falls_back_to_free_port_when_cached_port_busy(self, monkeypatch):
        # A stale proxy from a killed session can still hold the cached port; the
        # bind must fall back to an OS-assigned free port rather than crash.
        class _StubCache:
            def run_refresher(self):
                return None

            def stop(self):
                return None

        monkeypatch.setattr(
            gateway_proxy,
            "TokenCache",
            lambda token_provider, **_kwargs: _StubCache(),
        )
        # Exercise Windows' no-reuse bind behavior on POSIX test hosts too.
        monkeypatch.setattr(gateway_proxy._LoopbackHTTPServer, "allow_reuse_address", False)
        # Occupy a port to simulate the leftover proxy holding it.
        occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occupied.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = occupied.getsockname()[1]
        try:
            # Desktop's exporter cannot follow a fallback to a different port.
            with pytest.raises(OSError):
                gateway_proxy.start_otel_proxy(
                    "https://workspace.example", lambda _: "token", port=busy_port
                )
            server, _cache, client = gateway_proxy.start_relay_proxy(
                "https://x.staging.cloud.databricks.com",
                lambda _force: "tok",
                busy_port,
            )
            try:
                bound = server.server_address[1]
                assert bound != busy_port  # fell back to a different, free port
                assert bound != 0
            finally:
                server.server_close()
                client.close()
        finally:
            occupied.close()


def _relayed_oss_handler(
    client, cache, wfile, *, headers, body, routes_to_subscription_relay=None
) -> gateway_proxy._ProxyHandler:
    h = object.__new__(gateway_proxy._RelayProxyHandler)
    h.routes_to_subscription_relay = routes_to_subscription_relay
    h.client = client
    h.upstream_base = httpx.URL("https://workspace.example/ai-gateway/anthropic/")
    h.server = SimpleNamespace(server_port=1234)
    h.cache = cache
    h.token_header = gateway_proxy.AI_GATEWAY_TOKEN_HEADER
    hdrs = {"Host": "127.0.0.1:1234", **headers}
    hdrs["Content-Length"] = str(len(body))
    h.headers = hdrs
    h.rfile = io.BytesIO(body)
    h.path = "/v1/messages"
    h.command = "POST"
    h.wfile = wfile
    h.request_version = "HTTP/1.1"
    h.requestline = "POST /v1/messages HTTP/1.1"
    h._headers_buffer = []
    return h


class TestRelayedOssRouting:
    _CLIENT_HEADERS = {
        "Authorization": "Bearer anthropic-oauth",
        "Databricks-Model-Provider-Service": "cat.s.relayed_mps",
    }

    def test_databricks_model_routes_to_gateway_auth(self):
        # A Databricks-hosted model with relayed OSS-routing on: the gateway token
        # replaces the OAuth in Authorization, and the swap + MPS headers are dropped.
        client = _FakeClient([_FakeResp(200, b"ok")])
        _relayed_oss_handler(
            client,
            _FakeCache(),
            _Collect(),
            headers=self._CLIENT_HEADERS,
            body=b'{"model": "system.ai.gpt-oss-120b"}',
        )._handle()
        sent = client.sent_headers[0]
        assert sent["Authorization"] == "Bearer tok1"
        assert gateway_proxy.AI_GATEWAY_TOKEN_HEADER not in sent
        assert "Databricks-Model-Provider-Service" not in sent

    def test_relayed_model_keeps_oauth_passthrough(self):
        # A subscription model still relays: the OAuth is untouched, the swap header
        # carries the Databricks token, and the MPS header is preserved.
        client = _FakeClient([_FakeResp(200, b"ok")])
        _relayed_oss_handler(
            client,
            _FakeCache(),
            _Collect(),
            headers=self._CLIENT_HEADERS,
            body=b'{"model": "claude-opus-4-1"}',
        )._handle()
        sent = client.sent_headers[0]
        assert sent["Authorization"] == "Bearer anthropic-oauth"
        assert sent[gateway_proxy.AI_GATEWAY_TOKEN_HEADER] == "Bearer tok1"
        assert sent["Databricks-Model-Provider-Service"] == "cat.s.relayed_mps"


class TestRelayedModelServiceRouting:
    @pytest.mark.parametrize(
        "model",
        [
            "my_catalog.my_schema.claude_seat_fallback",
            "my_catalog.my_schema.relayed_mps.claude-haiku-4-5",
        ],
    )
    def test_relay_backed_model_service_keeps_oauth_and_swap_without_mps(self, model):
        # A UC model service that routes to a relayed provider: the OAuth stays in
        # Authorization, the swap header carries the Databricks token, and the MPS header
        # is dropped so the service's own routing chooses the destination.
        asked: list[tuple[str, str]] = []
        client = _FakeClient([_FakeResp(200, b"ok")])
        _relayed_oss_handler(
            client,
            _FakeCache(),
            _Collect(),
            headers=TestRelayedOssRouting._CLIENT_HEADERS,
            body=json.dumps({"model": model}).encode(),
            routes_to_subscription_relay=lambda model, token: asked.append((model, token)) or True,
        )._handle()
        sent = client.sent_headers[0]
        assert asked == [(model, "tok1")]
        assert sent["Authorization"] == "Bearer anthropic-oauth"
        assert sent[gateway_proxy.AI_GATEWAY_TOKEN_HEADER] == "Bearer tok1"
        assert "Databricks-Model-Provider-Service" not in sent

    @pytest.mark.parametrize("routes_to_subscription_relay", [None, lambda _m, _t: False])
    def test_model_service_not_backed_by_a_relay_routes_to_gateway_auth(
        self, routes_to_subscription_relay
    ):
        # The gateway rejects a relayed request to a non-relayed MPS, so a service backed by an
        # api-key MPS (or one whose lookup failed) takes the gateway-auth path.
        client = _FakeClient([_FakeResp(200, b"ok")])
        _relayed_oss_handler(
            client,
            _FakeCache(),
            _Collect(),
            headers=TestRelayedOssRouting._CLIENT_HEADERS,
            body=b'{"model": "my_catalog.my_schema.api_key_claude"}',
            routes_to_subscription_relay=routes_to_subscription_relay,
        )._handle()
        sent = client.sent_headers[0]
        assert sent["Authorization"] == "Bearer tok1"
        assert gateway_proxy.AI_GATEWAY_TOKEN_HEADER not in sent
        assert "Databricks-Model-Provider-Service" not in sent

    def test_hosted_and_bare_models_skip_the_relay_lookup(self):
        def no_lookup(_model, _token):
            pytest.fail("only UC model services are looked up")

        for model in (b"system.ai.claude-opus-4-8", b"claude-sonnet-4-5"):
            client = _FakeClient([_FakeResp(200, b"ok")])
            _relayed_oss_handler(
                client,
                _FakeCache(),
                _Collect(),
                headers=TestRelayedOssRouting._CLIENT_HEADERS,
                body=b'{"model": "' + model + b'"}',
                routes_to_subscription_relay=no_lookup,
            )._handle()


class TestClaudeRelayProxyWiring:
    def test_relay_lookup_reaches_the_handler(self, monkeypatch):
        cache = Mock(token="tok1")
        cache.token_snapshot.return_value = ("tok1", 1)
        monkeypatch.setattr(gateway_proxy, "TokenCache", lambda *_a, **_k: cache)

        def lookup(_model, _token):
            return True

        server, _cache, upstream = gateway_proxy.start_relay_proxy(
            "https://w", lambda _f: "t", 0, routes_to_subscription_relay=lookup
        )
        server.server_close()
        upstream.close()
        assert server.RequestHandlerClass.routes_to_subscription_relay is lookup


class TestCodexRelayProxy:
    @pytest.mark.parametrize("source", ["model-service", "saved-provider", "pinned-provider"])
    def test_codex_proxy_credentials(self, monkeypatch, source):
        pinned = source == "pinned-provider"
        saved = source == "saved-provider"
        cache = Mock(token="tok1")
        cache.token_snapshot.return_value = ("tok1", 1)
        monkeypatch.setattr(gateway_proxy, "TokenCache", lambda *_a, **_k: cache)

        def lookup(workspace, token, name, *, use_cache):
            assert use_cache
            assert (workspace, token) == ("https://w", "tok1")
            return (
                databricks.RelayLookup.RELAYED
                if name == "cat.s.seat"
                else databricks.RelayLookup.NOT_RELAYED
            )

        monkeypatch.setattr(databricks, "codex_model_service_relay_lookup", lookup)
        server, _cache, upstream = gateway_proxy.start_relay_proxy(
            "https://w",
            lambda _f: "t",
            0,
            agent="codex",
            routes_to_subscription_relay=(
                None
                if pinned
                else lambda model, token: (
                    lookup("https://w", token, model, use_cache=True)
                    is databricks.RelayLookup.RELAYED
                )
            ),
        )
        server.server_close()
        upstream.close()
        # The handler requests the client's path minus its leading slash.
        url = upstream.build_request("POST", "v1/responses").url
        assert str(url) == "https://w/ai-gateway/codex/v1/responses"

        # Switch models within one running proxy, including returning to the saved native model.
        provider_headers = {"seat", "mps"} if pinned or saved else set()
        stored_headers = {"seat", "mps"} if pinned else set()
        seat_headers = {"seat", "mps"} if pinned else {"seat"}
        requests = [
            ("gpt-5.2", provider_headers),
            ("cat.s.seat", seat_headers),
            ("cat.s.foundry", stored_headers),
            ("system.ai.gpt-5.2", stored_headers),
            ("databricks-gpt", stored_headers),
            (None, provider_headers),
            ("gpt-5.2", provider_headers),
        ]
        client = _FakeClient([_FakeResp(200, b"ok") for _ in requests])
        for model, expected in requests:
            seat = "seat" in expected
            h = object.__new__(server.RequestHandlerClass)
            h.client = client  # the bound class keeps the real cache, token header, and handler
            h.server = server
            h.wfile, h.request_version, h._headers_buffer = _Collect(), "HTTP/1.1", []
            body = json.dumps({"model": model}).encode()
            h.headers = {
                "Host": f"127.0.0.1:{server.server_port}",
                "Authorization": "Bearer chatgpt-token",
                "ChatGPT-Account-ID": "acct",
                **({"Databricks-Model-Provider-Service": "cat.s.mps"} if saved or pinned else {}),
                "Content-Length": str(len(body)),
            }
            h.rfile = io.BytesIO(body)
            h.path, h.command, h.requestline = (
                "/v1/responses",
                "POST",
                "POST /v1/responses HTTP/1.1",
            )
            h._handle()
            sent = client.sent_headers[-1]
            assert sent["Authorization"] == ("Bearer chatgpt-token" if seat else "Bearer tok1")
            assert sent.get("ChatGPT-Account-ID") == ("acct" if seat else None)
            assert sent.get(gateway_proxy.AI_GATEWAY_TOKEN_HEADER) == (
                "Bearer tok1" if seat else None
            )
            assert sent.get("Databricks-Model-Provider-Service") == (
                "cat.s.mps" if "mps" in expected else None
            )


class TestProxyMetrics:
    def test_auth_retry_records_both_headers_and_only_forwarded_body(self, metrics_recorder):
        from ucode import metrics

        metrics.set_context(agent="codex")
        client = _FakeClient([_FakeResp(401, b"rejected"), _FakeResp(200, b"answer")])
        handler = _handle_handler(client, _FakeCache(), _Collect())
        handler.metrics_workspace = "https://example.databricks.com"
        handler.metrics_proxy_mode = "relay"
        handler._handle()
        rows = list(metrics_recorder.pending)
        headers = [a for _, n, _, a in rows if n == "proxy_upstream_headers_duration_ms"]
        assert [(a["attempt"], a["http_status_code"]) for a in headers] == [(1, 401), (2, 200)]
        assert all(a["agent"] == "codex" and a["proxy_mode"] == "relay" for a in headers)
        assert sum(v for _, n, v, _ in rows if n == "proxy_auth_retry_count") == 1
        assert [v for _, n, v, _ in rows if n == "proxy_response_bytes"] == [6]
        assert sum(n == "proxy_first_byte_duration_ms" for _, n, _, _ in rows) == 1
        assert not any(n == "ug_cli_error" for _, n, _, _ in rows)

    def test_terminal_rejection_emits_one_error_after_retry(self, metrics_recorder):
        client = _FakeClient([_FakeResp(401), _FakeResp(403, b"denied")])
        handler = _handle_handler(client, _FakeCache(), _Collect())
        handler._handle()
        errors = [a for _, n, _, a in metrics_recorder.pending if n == "ug_cli_error"]
        assert len(errors) == 1
        assert errors[0]["phase"] == "agent_session"
        assert errors[0]["http_status_code"] == 403
        assert errors[0]["error_code"] == "http_403"

    def test_disconnect_marks_request_and_counts_only_written_body(self, metrics_recorder):
        class Cancelled(_Collect):
            def write(self, data):
                if data == b"answer":
                    raise BrokenPipeError()
                return super().write(data)

        handler = _handle_handler(
            _FakeClient([_FakeResp(200, b"answer")]), _FakeCache(), Cancelled()
        )
        handler._handle()
        rows = list(metrics_recorder.pending)
        labels = next(a for _, n, _, a in rows if n == "proxy_request_duration_ms")
        assert labels["client_disconnected"] is True
        assert [v for _, n, v, _ in rows if n == "proxy_response_bytes"] == [0]
        assert not any(n == "ug_cli_error" for _, n, _, _ in rows)

    @pytest.mark.parametrize("retry", [False, True])
    def test_transport_failure_records_the_502_sent_to_client(self, metrics_recorder, retry):
        from ucode import metrics

        attempts = []

        def upstream(request):
            attempts.append(request)
            if retry and len(attempts) == 1:
                return httpx.Response(401, content=b"rejected")
            # A read failure happens after the request was sent, so it is never retried
            # (connect failures get the bounded retry covered by TestUpstreamConnectRetry).
            raise httpx.ReadError("upstream unavailable", request=request)

        output = _Collect()
        with httpx.Client(
            base_url="https://example.databricks.com", transport=httpx.MockTransport(upstream)
        ) as client:
            handler = _handle_handler(client, _FakeCache(), output)
            handler._handle()
        assert output.data.split(b"\r\n", 1)[0].split()[1] == b"502"
        assert len(attempts) == (2 if retry else 1)
        rows = list(metrics_recorder.pending)
        for name in (
            metrics.PROXY_REQUEST_DURATION_MS,
            metrics.PROXY_RESPONSE_BYTES,
            metrics.UG_CLI_ERROR,
        ):
            labels = [a for _, n, _, a in rows if n == name]
            assert len(labels) == 1
            assert labels[0]["http_status_code"] == 502

    def test_stream_failure_preserves_already_sent_200(self, metrics_recorder):
        from ucode import metrics

        class InterruptedResponse(_FakeResp):
            def iter_raw(self, _n=None):
                yield b"partial"
                raise httpx.ReadError("stream interrupted")

        output = _Collect()
        handler = _handle_handler(_FakeClient([InterruptedResponse(200)]), _FakeCache(), output)
        handler._handle()
        assert b"200 OK" in output.data
        assert output.data.endswith(b"partial")
        assert b"502" not in output.data
        rows = list(metrics_recorder.pending)
        assert [v for _, n, v, _ in rows if n == metrics.PROXY_RESPONSE_BYTES] == [7]
        errors = [a for _, n, _, a in rows if n == metrics.UG_CLI_ERROR]
        assert len(errors) == 1
        assert errors[0]["http_status_code"] == 200

    @pytest.mark.parametrize("disconnect", [False, True])
    def test_rewritten_response_counts_only_delivered_body(self, metrics_recorder, disconnect):
        from ucode import metrics

        class Writer(_Collect):
            def write(self, data):
                if disconnect and data == b"rewritten":
                    raise BrokenPipeError()
                return super().write(data)

        handler = _relay_handler(Writer(), gateway_proxy._GatewayAuthProxyHandler)
        handler.bad_request_rewriter = lambda body: b"rewritten"
        handler._relay_response(httpx.Response(400, content=b"original"))
        assert handler._metric_bytes == (0 if disconnect else len(b"rewritten"))
        assert handler._metric_disconnected is disconnect
        assert handler._metric_error == "HTTP 400"
        assert (
            sum(
                n == metrics.PROXY_FIRST_BYTE_DURATION_MS for _, n, _, _ in metrics_recorder.pending
            )
            == 1
        )


class _SlowUpstream:
    """A loopback gateway that waits `delay_s` before answering with `status`/`body`."""

    def __init__(
        self,
        delay_s: float,
        status: int = 200,
        body: bytes = b'data: {"ok": 1}\n\n',
        later_delay_s: float | None = None,
        later_status: int | None = None,
        later_body: bytes | None = None,
        later_drop: bool = False,
    ):
        """``later_*`` (when set) replace ``delay_s``/``status``/``body`` after the first request.

        ``later_drop`` closes later connections without a response, a transport error.
        ``disconnects`` counts
        requests whose client hung up while the upstream was still waiting to answer.
        """
        import select
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        outer = self
        self.requests = 0
        self.disconnects = 0

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                return

            def do_POST(self):
                outer.requests += 1
                later = outer.requests > 1 and later_delay_s is not None
                self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                deadline = time.monotonic() + (later_delay_s if later else delay_s)
                while (left := deadline - time.monotonic()) > 0:
                    if select.select([self.connection], [], [], left)[0]:
                        if not self.connection.recv(1, socket.MSG_PEEK):
                            outer.disconnects += 1
                            return
                        break
                if later and later_drop:
                    self.close_connection = True
                    return
                code = later_status if later and later_status is not None else status
                payload = later_body if later and later_body is not None else body
                self.send_response(code)
                self.send_header(
                    "Content-Type", "text/event-stream" if code == 200 else "application/json"
                )
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _proxy_to(upstream: _SlowUpstream, **kwargs):
    server, cache, client = gateway_proxy.start_gateway_auth_proxy(
        upstream.url,
        lambda _force: "tok",
        session_secret="secret",
        added_headers={},
        sign_in_hint="sign in",
        allowed_path_prefixes=("/ai-gateway/gemini/",),
        **kwargs,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, cache, client


_STREAM_PATH = "/ai-gateway/gemini/v1beta/models/m:streamGenerateContent?alt=sse"


def _post(server, path=_STREAM_PATH):
    conn = socket.create_connection(("127.0.0.1", server.server_address[1]), timeout=10)
    body = b"{}"
    conn.sendall(
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:{server.server_port}\r\n"
        "Authorization: Bearer secret\r\n"
        f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    started = time.monotonic()
    first = conn.recv(65536)
    headers_after = time.monotonic() - started
    rest = bytearray(first)
    while chunk := conn.recv(65536):
        rest += chunk
    conn.close()
    return headers_after, bytes(rest)


class TestEarlyStreamHeaders:
    def _run(self, upstream, **kwargs):
        server, cache, client = _proxy_to(upstream, **kwargs)
        try:
            return _post(server)
        finally:
            server.shutdown()
            server.server_close()
            cache.stop()
            client.close()
            upstream.close()

    def test_slow_upstream_gets_early_200_and_keepalives_then_the_stream(self):
        upstream = _SlowUpstream(delay_s=1.2)
        headers_after, raw = self._run(upstream, early_headers_after_s=0.3, early_keepalive_s=0.2)
        assert headers_after < 0.9
        assert raw.startswith(b"HTTP/1.")
        assert b" 200 " in raw.split(b"\r\n", 1)[0]
        assert b"text/event-stream" in raw
        assert b": keepalive" in raw
        assert raw.endswith(b'data: {"ok": 1}\n\n')
        assert upstream.requests == 1

    def test_connect_retry_preserves_early_keepalives_and_sends_one_post(self, monkeypatch):
        upstream = _SlowUpstream(delay_s=0)
        server, cache, client = _proxy_to(
            upstream, early_headers_after_s=0.02, early_keepalive_s=0.02
        )
        open_stream = client.stream
        connections = []

        @contextlib.contextmanager
        def flaky_stream(*args, **kwargs):
            connections.append(1)
            if len(connections) == 1:
                raise httpx.ConnectError("TLS interrupted")
            with open_stream(*args, **kwargs) as response:
                yield response

        monkeypatch.setattr(client, "stream", flaky_stream)
        try:
            _, raw = _post(server)
        finally:
            server.shutdown()
            server.server_close()
            cache.stop()
            client.close()
            upstream.close()
        assert raw.count(b"HTTP/1.0 200") == 1
        assert b": keepalive" in raw
        assert raw.endswith(b'data: {"ok": 1}\n\n')
        assert upstream.requests == 1
        assert len(connections) == 2

    def test_early_path_is_visible_in_proxy_diagnostics(self, monkeypatch, capsys):
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS", "1")
        monkeypatch.delenv("UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE", raising=False)
        upstream = _SlowUpstream(delay_s=1.0)
        self._run(upstream, early_headers_after_s=0.2, early_keepalive_s=0.2)
        events = [
            json.loads(line.removeprefix("[ucode-relay] "))
            for line in capsys.readouterr().err.splitlines()
            if line.startswith("[ucode-relay] ")
        ]
        names = [event["event"] for event in events]
        assert names.count("early_stream_headers_sent") == 1
        keepalives = [e["count"] for e in events if e["event"] == "early_stream_keepalive_sent"]
        assert keepalives and keepalives == list(range(1, len(keepalives) + 1))

    def test_stalled_upstream_gets_one_parallel_request_and_relays_its_answer(
        self, monkeypatch, capsys
    ):
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS", "1")
        monkeypatch.delenv("UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE", raising=False)
        upstream = _SlowUpstream(delay_s=2.0, later_delay_s=0)
        headers_after, raw = self._run(
            upstream, early_headers_after_s=0.1, early_keepalive_s=0.1, early_hedge_after_s=0.3
        )
        assert headers_after < 1
        assert raw.count(b"HTTP/1.0 200") == 1
        assert raw.endswith(b'data: {"ok": 1}\n\n')
        assert raw.count(b'data: {"ok": 1}') == 1
        assert upstream.requests == 2
        assert capsys.readouterr().err.count('"event":"upstream_hedge_start"') == 1

    def test_fast_failing_hedge_does_not_discard_the_pending_original(self):
        error = b'{"error": {"code": 429, "message": "hedge rejected"}}'
        upstream = _SlowUpstream(delay_s=1.0, later_delay_s=0, later_status=429, later_body=error)
        _, raw = self._run(
            upstream, early_headers_after_s=0.1, early_keepalive_s=0.1, early_hedge_after_s=0.2
        )
        assert raw.endswith(b'data: {"ok": 1}\n\n')
        assert b"hedge rejected" not in raw
        assert upstream.requests == 2

    def test_both_attempts_failing_relays_an_in_stream_error(self):
        error = b'{"error": {"code": 503, "message": "still down"}}'
        upstream = _SlowUpstream(delay_s=0.6, status=503, body=error, later_delay_s=0)
        _, raw = self._run(
            upstream, early_headers_after_s=0.1, early_keepalive_s=0.1, early_hedge_after_s=0.2
        )
        assert b" 200 " in raw.split(b"\r\n", 1)[0]
        assert b'data: {"error": {"code": 503, "message": "still down"' in raw
        assert upstream.requests == 2

    def test_held_http_failure_beats_a_later_transport_error(self):
        error = b'{"error": {"code": 503, "message": "gateway overloaded"}}'
        upstream = _SlowUpstream(
            delay_s=0.6, status=503, body=error, later_delay_s=1.2, later_drop=True
        )
        _, raw = self._run(
            upstream, early_headers_after_s=0.1, early_keepalive_s=0.1, early_hedge_after_s=0.2
        )
        assert b'"code": 503, "message": "gateway overloaded"' in raw
        assert upstream.requests == 2

    def test_original_answering_first_aborts_the_in_flight_hedge(self):
        upstream = _SlowUpstream(delay_s=0.6, later_delay_s=10.0)
        server, cache, client = _proxy_to(
            upstream, early_headers_after_s=0.1, early_keepalive_s=0.1, early_hedge_after_s=0.2
        )
        try:
            _, raw = _post(server)
            deadline = time.monotonic() + 3
            while upstream.disconnects == 0 and time.monotonic() < deadline:
                time.sleep(0.05)
        finally:
            server.shutdown()
            server.server_close()
            cache.stop()
            client.close()
            upstream.close()
        assert raw.endswith(b'data: {"ok": 1}\n\n')
        assert upstream.requests == 2
        assert upstream.disconnects == 1

    def test_upstream_answering_before_the_hedge_threshold_gets_one_request(self):
        upstream = _SlowUpstream(delay_s=0.6)
        _, raw = self._run(
            upstream, early_headers_after_s=0.1, early_keepalive_s=0.1, early_hedge_after_s=5.0
        )
        assert raw.endswith(b'data: {"ok": 1}\n\n')
        assert upstream.requests == 1

    def test_hedge_is_sent_at_most_once(self):
        upstream = _SlowUpstream(delay_s=1.5, later_delay_s=1.5)
        _, raw = self._run(
            upstream, early_headers_after_s=0.1, early_keepalive_s=0.1, early_hedge_after_s=0.2
        )
        assert raw.count(b'data: {"ok": 1}') == 1
        assert upstream.requests == 2

    def test_fast_upstream_logs_no_early_event(self, monkeypatch, capsys):
        monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS", "1")
        upstream = _SlowUpstream(delay_s=0)
        self._run(upstream, early_headers_after_s=5.0)
        assert "early_stream" not in capsys.readouterr().err

    def test_upstream_error_after_early_headers_is_an_in_stream_error(self):
        body = json.dumps(
            {"error": {"code": 429, "message": "slow down", "status": "RESOURCE_EXHAUSTED"}}
        ).encode()
        upstream = _SlowUpstream(delay_s=1.0, status=429, body=body)
        _, raw = self._run(upstream, early_headers_after_s=0.3, early_keepalive_s=0.2)
        assert b" 200 " in raw.split(b"\r\n", 1)[0]
        assert b'data: {"error": {"code": 429, "message": "slow down"' in raw

    def test_fast_upstream_keeps_its_real_status(self):
        body = b'{"error": {"code": 429, "message": "slow down"}}'
        upstream = _SlowUpstream(delay_s=0, status=429, body=body)
        _, raw = self._run(upstream, early_headers_after_s=5.0)
        assert b" 429 " in raw.split(b"\r\n", 1)[0]
        assert b": keepalive" not in raw

    def test_disabled_by_default_waits_for_upstream_headers(self):
        upstream = _SlowUpstream(delay_s=0.8)
        headers_after, raw = self._run(upstream)
        assert headers_after >= 0.7
        assert b": keepalive" not in raw

    def test_only_sse_stream_requests_are_eligible(self):
        upstream = _SlowUpstream(delay_s=0.8)
        server, cache, client = _proxy_to(
            upstream, early_headers_after_s=0.2, early_keepalive_s=0.2
        )
        try:
            headers_after, raw = _post(
                server, "/ai-gateway/gemini/v1beta/models/m:streamGenerateContent"
            )
        finally:
            server.shutdown()
            server.server_close()
            cache.stop()
            client.close()
            upstream.close()
        assert headers_after >= 0.7
        assert b": keepalive" not in raw


class TestUpstreamConnectRetry:
    class _ConnectErrorStream:
        """Stream context manager whose __enter__ fails to establish the connection."""

        def __init__(self, error):
            self._error = error

        def __enter__(self):
            raise self._error

        def __exit__(self, *_a):
            return False

    class _FlakyClient:
        def __init__(self, errors, response):
            self._errors = list(errors)
            self._response = response
            self.stream_calls = 0
            self.sent_headers = []

        def stream(self, _method, _url, headers, content, extensions=None):
            self.stream_calls += 1
            self.sent_headers.append(headers)
            if self._errors:
                return TestUpstreamConnectRetry._ConnectErrorStream(self._errors.pop(0))
            return self._response

    def _run(self, client, monkeypatch):
        sleeps: list[float] = []
        monkeypatch.setattr(gateway_proxy.time, "sleep", sleeps.append)
        output = _Collect()
        _handle_handler(client, _FakeCache(), output)._handle()
        return output, sleeps

    @pytest.mark.parametrize(
        "error", [httpx.ConnectError("TLS failed"), httpx.ConnectTimeout("connect timeout")]
    )
    def test_connect_failure_is_retried_then_relayed(self, monkeypatch, error):
        client = self._FlakyClient([error], _FakeResp(200, b"answer"))
        output, sleeps = self._run(client, monkeypatch)
        assert client.stream_calls == 2
        assert sleeps == [0.5]
        assert b"200 OK" in output.data
        assert output.data.endswith(b"answer")
        assert client.sent_headers[0] == client.sent_headers[1]

    def test_connect_failures_are_capped_at_three_attempts(self, monkeypatch):
        error = httpx.ConnectError("SSL UNEXPECTED_EOF_WHILE_READING")
        client = self._FlakyClient([error, error, error], _FakeResp(200, b"answer"))
        output, sleeps = self._run(client, monkeypatch)
        assert client.stream_calls == 3
        assert sleeps == [0.5, 1.0]
        assert bytes(output.data).startswith(b"HTTP/1.0 502 ")
        assert b"gateway proxy upstream error" in output.data

    def test_post_send_failure_is_not_retried(self, monkeypatch):
        class InterruptedResponse(_FakeResp):
            def iter_raw(self, _n=None):
                yield b"partial"
                raise httpx.ReadError("stream interrupted")

        client = self._FlakyClient([], InterruptedResponse(200))
        output, sleeps = self._run(client, monkeypatch)
        assert client.stream_calls == 1
        assert sleeps == []
        assert output.data.endswith(b"partial")

    @pytest.mark.parametrize(
        "error", [httpx.WriteError("write interrupted"), httpx.ReadTimeout("headers timed out")]
    )
    def test_failure_after_connect_is_not_retried(self, monkeypatch, error):
        client = self._FlakyClient([error], _FakeResp(200, b"answer"))
        output, sleeps = self._run(client, monkeypatch)
        assert client.stream_calls == 1
        assert sleeps == []
        assert bytes(output.data).startswith(b"HTTP/1.0 502 ")

    def test_connect_error_from_response_body_is_not_retried(self, monkeypatch):
        class InterruptedResponse(_FakeResp):
            def iter_raw(self, _n=None):
                yield b"partial"
                raise httpx.ConnectError("raised after headers")

        client = self._FlakyClient([], InterruptedResponse(200))
        output, sleeps = self._run(client, monkeypatch)
        assert client.stream_calls == 1
        assert sleeps == []
        assert output.data.endswith(b"partial")

    def test_connect_retry_after_auth_refresh_keeps_the_refreshed_token(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr(gateway_proxy.time, "sleep", sleeps.append)
        client = _FakeClient(
            [
                _FakeResp(401, b"expired"),
                self._ConnectErrorStream(httpx.ConnectError("TLS interrupted")),
                _FakeResp(200, b"answer"),
            ]
        )
        cache = _FakeCache()
        output = _Collect()
        _handle_handler(client, cache, output)._handle()
        assert cache.refreshed == 1
        assert client.sent_tokens == ["Bearer tok1", "Bearer tok2", "Bearer tok2"]
        assert sleeps == [0.5]
        assert output.data.endswith(b"answer")

    def test_connect_retry_diagnostics_do_not_include_error_details(self, monkeypatch, capsys):
        monkeypatch.setenv(gateway_proxy._DIAGNOSTICS_ENV, "1")
        monkeypatch.delenv(gateway_proxy._DIAGNOSTICS_FILE_ENV, raising=False)
        client = self._FlakyClient(
            [httpx.ConnectError("private-detail")], _FakeResp(200, b"answer")
        )
        output, _ = self._run(client, monkeypatch)
        logged = capsys.readouterr().err
        retries = [
            json.loads(line.removeprefix("[ucode-relay] "))
            for line in logged.splitlines()
            if line.startswith("[ucode-relay] {") and '"upstream_connect_retry"' in line
        ]
        assert len(retries) == 1
        assert retries[0]["error_type"] == "ConnectError"
        assert retries[0]["attempt"] == 1
        assert "private-detail" not in logged and "tok1" not in logged
        assert output.data.endswith(b"answer")
