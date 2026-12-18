"""Loopback refresh proxy for Claude gateway requests.

A relayed Model Provider Service authenticates the caller's own Anthropic
subscription OAuth (which Claude Code owns in the `Authorization` header) and
carries a Databricks credential in the `X-Databricks-AI-Gateway-Token` swap
header. Native gateway discovery instead carries the Databricks credential in
`Authorization`. The proxy refreshes the applicable header and streams responses
back verbatim.

With relayed OSS-routing on, the proxy picks per request by the requested model:
Databricks-hosted ids (system.ai / OSS) take the gateway-auth path while relayed
subscription models keep the OAuth passthrough, so one Claude Code session can use
both. A customer Unity Catalog model service (``catalog.schema.name``) may route to a
relayed provider, so it keeps the OAuth passthrough plus the swap header and drops the
model-provider-service header, letting the service's own routing pick the destination.

The gateway-auth proxy serves agents that can only hold a static credential
(Copilot CLI): the agent authenticates to the proxy with a per-session secret,
and the proxy swaps it for a fresh Databricks token on allowlisted gateway paths.

Security invariants (mirroring `databricks.py` token handling):
  - Binds 127.0.0.1 only; never exposed off-host.
  - Never logs header values or bodies. The Databricks token lives in memory,
    refreshed off the request path; the Anthropic OAuth in `Authorization` is
    passed through untouched in relayed mode and never logged.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hmac
import json
import os
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from urllib.parse import unquote

import httpx

from ucode import metrics
from ucode.constants import AGENT_CLAUDE, AGENT_CODEX, CLAUDE_RELAY_PATH
from ucode.env import env_bool
from ucode.workspace import workspace_headers

# Header we overwrite with the freshly-minted Databricks credential. Any
# client-supplied value is replaced, so a stale settings.json value can't leak.
AI_GATEWAY_TOKEN_HEADER = "X-Databricks-AI-Gateway-Token"
AUTHORIZATION_HEADER = "Authorization"
# Header that routes a request to a specific Model Provider Service. Dropped when a
# request is re-routed to a Databricks-hosted model so the gateway serves it directly.
MODEL_PROVIDER_SERVICE_HEADER = "Databricks-Model-Provider-Service"
# Hop-by-hop headers must not be forwarded across a proxy.
HOP_BY_HOP_HEADERS = frozenset(
    h.lower()
    for h in (
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    )
)
# Per-operation upstream timeouts. `read` is generous because model turns stream
# over a single response and Anthropic emits SSE pings, so inter-chunk gaps stay
# small; `connect`/`pool` fail fast when the gateway is unreachable.
UPSTREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=600.0, pool=10.0)
# Default SSE comment sent while a Gemini stream waits for upstream headers: SSE parsers ignore it.
EARLY_STREAM_KEEPALIVE = b": keepalive\n\n"
UPSTREAM_CONNECT_ATTEMPTS = 3
UPSTREAM_CONNECT_RETRY_BACKOFF_S = 0.5


# Refresh once the token has less than this many seconds of life left. Databricks
# access tokens live ~1h; a 10-min buffer leaves ample headroom for a retry.
_REFRESH_BUFFER_S = 600
# How often the background thread re-checks freshness. Cheap: it only shells out
# to the CLI when actually within the buffer, otherwise it's a bare clock compare.
_REFRESHER_POLL_S = 120
# Assumed lifetime when a token carries no decodable `exp` (defensive fallback).
_DEFAULT_TTL_S = 3600
# Opt-in transport diagnostics for intermittent streaming failures. Events only
# contain locally-generated request ids, timings, status codes, byte counts,
# and exception class names — never headers, bodies, or credentials.
_DIAGNOSTICS_ENV = "UCODE_RELAYED_PROXY_DIAGNOSTICS"
_DIAGNOSTICS_FILE_ENV = "UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE"
_DIAGNOSTICS_FILE_LOCK = threading.Lock()


def _diagnostics_enabled() -> bool:
    return env_bool(_DIAGNOSTICS_ENV)


def log_proxy_diagnostic(event: str, **fields: object) -> None:
    if not _diagnostics_enabled():
        return
    payload = {"event": event, "timestamp_ms": int(time.time() * 1000), **fields}
    line = f"[ucode-relay] {json.dumps(payload, sort_keys=True, separators=(',', ':'))}\n"
    if path := os.environ.get(_DIAGNOSTICS_FILE_ENV):
        try:
            # Windows append writes on separate file handles are not atomic.
            with _DIAGNOSTICS_FILE_LOCK:
                with open(path, "a", encoding="utf-8") as log:
                    log.write(line)
            return
        except OSError:
            # Keep diagnostic evidence if the destination becomes unavailable.
            sys.stderr.write(
                "[ucode-relay] Could not write proxy diagnostics file; using stderr.\n"
            )
    sys.stderr.write(line)
    sys.stderr.flush()


def _jwt_exp(token: str) -> float | None:
    """Best-effort `exp` (epoch seconds) from a JWT access token, else None."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)  # restore base64 padding
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, ValueError, KeyError, binascii.Error, json.JSONDecodeError):
        return None


def log_token_refresh_failure(exc: BaseException) -> None:
    """Surface (never silently swallow) a refresh failure, without leaking any
    token or header value."""
    sys.stderr.write(
        f"[ucode] Databricks token refresh failed: {exc}. If the session stalls, "
        "run `databricks auth login` for your workspace profile.\n"
    )


class TokenCache:
    """Holds the current Databricks token and its expiry, refreshing lazily as it
    nears expiry.

    A background thread refreshes proactively so the request path rarely blocks,
    but the request path also refreshes on demand — which is what carries the
    token across events the timer can't (laptop sleep suspends the monotonic
    clock, so a fixed interval silently stops advancing). All refreshes are
    single-flighted through ``_refresh_lock`` so a burst of requests at the expiry
    boundary triggers exactly one CLI call, not a thundering herd on the shared
    token cache."""

    def __init__(
        self,
        token_provider: Callable[[bool], str],
        *,
        force_refresh_near_expiry: bool = False,
        on_refresh_failure: Callable[[BaseException], None] = log_token_refresh_failure,
    ) -> None:
        # token_provider(force_refresh) mints a fresh token from the same source the
        # client agent uses, so the proxy authenticates as the same principal (e.g.
        # a per-user custom-OAuth token, not the default CLI profile).
        self._token_provider = token_provider
        self._force_refresh_near_expiry = force_refresh_near_expiry
        # Agents that own the terminal (a TUI) need failures kept off stderr.
        self._on_refresh_failure = on_refresh_failure
        self._state_lock = threading.Lock()  # guards _token / _expiry (brief)
        self._refresh_lock = threading.Lock()  # single-flights the CLI refresh
        self._stop = threading.Event()
        self._token = ""
        self._expiry = 0.0
        self._generation = 0
        # Preserve the existing non-forced relayed-auth fetch. Gateway discovery
        # opts into a forced fetch so its static client token starts with a full TTL.
        self._refresh(force=force_refresh_near_expiry)

    def _refresh(self, *, force: bool) -> None:
        """Mint a token and record its expiry."""
        token = self._token_provider(force)
        expiry = _jwt_exp(token) or (time.time() + _DEFAULT_TTL_S)
        with self._state_lock:
            # A non-forced lookup may only return the same rejected cached token.
            if force or token != self._token:
                self._generation += 1
            self._token = token
            self._expiry = expiry

    def _fresh_enough(self) -> bool:
        with self._state_lock:
            return bool(self._token) and time.time() < self._expiry - _REFRESH_BUFFER_S

    def _ensure_fresh(self) -> None:
        if self._fresh_enough():
            return
        with self._refresh_lock:
            if self._fresh_enough():  # another thread refreshed while we waited
                return
            try:
                self._refresh(force=self._force_refresh_near_expiry)
            except RuntimeError as exc:
                # Keep serving the current token; a request that then 401s triggers
                # a forced refresh + retry (see _ProxyHandler._handle).
                self._on_refresh_failure(exc)

    @property
    def token(self) -> str:
        return self.token_snapshot()[0]

    def token_snapshot(self) -> tuple[str, int]:
        """The current token and its refresh generation, read together."""
        self._ensure_fresh()
        with self._state_lock:
            return self._token, self._generation

    def report_refresh_failure(self, exc: BaseException) -> None:
        self._on_refresh_failure(exc)

    def refresh(self, *, rejected_generation: int | None = None) -> None:
        """Refresh unless another caller already replaced the rejected generation."""
        with self._refresh_lock:
            with self._state_lock:
                if rejected_generation is not None and rejected_generation != self._generation:
                    return
            self._refresh(force=True)

    def run_refresher(self) -> None:
        while not self._stop.wait(_REFRESHER_POLL_S):
            try:
                self._ensure_fresh()
            except Exception as exc:  # noqa: BLE001 - a stray error must NOT kill the thread
                # If this thread dies, nothing refreshes and the session lapses at
                # the ~1h mark until restart. Log and keep looping instead.
                self._on_refresh_failure(exc)

    def stop(self) -> None:
        self._stop.set()


def forwarded_request_headers(
    handler: BaseHTTPRequestHandler,
    token: str,
    token_header: str = AI_GATEWAY_TOKEN_HEADER,
    extra_strip: frozenset[str] = frozenset(),
) -> dict[str, str]:
    strip_on_forward = HOP_BY_HOP_HEADERS | {token_header.lower()} | extra_strip
    headers = {
        key: value for key, value in handler.headers.items() if key.lower() not in strip_on_forward
    }
    headers[token_header] = f"Bearer {token}"
    # Don't let httpx's default `Accept-Encoding: gzip, deflate` ask for a compressed body the
    # client never requested: the response is relayed raw, and Codex can't decode gzip.
    if not any(key.lower() == "accept-encoding" for key in headers):
        headers["Accept-Encoding"] = "identity"
    return headers


# On the Databricks-hosted path the gateway credential goes in `Authorization` (so the
# caller's Anthropic OAuth is replaced), and the swap + MPS headers are dropped so the
# gateway serves the model directly instead of relaying to the subscription MPS.
_DATABRICKS_ROUTE_STRIP = frozenset(
    {AI_GATEWAY_TOKEN_HEADER.lower(), MODEL_PROVIDER_SERVICE_HEADER.lower()}
)


def is_databricks_routed_model(model: str | None) -> bool:
    """True when ``model`` is a Databricks-hosted (gateway-served) id rather than a model
    the relayed Anthropic subscription serves.

    Databricks ids are namespace-qualified (``system.ai.*``, ``catalog.schema.model``,
    ``databricks-*``); the relayed subscription uses Anthropic's bare canonical names
    (``claude-opus-4-1``, ``claude-sonnet-4-5``, ...), which never carry a dot."""
    if not model:
        return False
    return "." in model or model.startswith("databricks-")


def is_uc_model_service(model: str | None) -> bool:
    """True when ``model`` names a customer Unity Catalog model service (``catalog.schema.name``,
    not ``system.*`` or ``databricks-*``)."""
    if not model or model.startswith(("system.", "databricks-")):
        return False
    return model.count(".") >= 2


def _uses_openai_provider_model(model: str | None) -> bool:
    """A missing model uses the provider default. Native OpenAI IDs may contain a version dot."""
    return not model or not (
        is_uc_model_service(model) or model.startswith(("system.", "databricks-"))
    )


def _request_model(body: bytes | None) -> str | None:
    """The ``model`` field of a JSON request body, or None when absent/unparseable."""
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return None
    model = payload.get("model") if isinstance(payload, dict) else None
    return model if isinstance(model, str) else None


def _grpc_status(http_status: int) -> str:
    """The Google API `status` string for an HTTP status, as Gemini error payloads carry it."""
    return {
        400: "INVALID_ARGUMENT",
        401: "UNAUTHENTICATED",
        403: "PERMISSION_DENIED",
        404: "NOT_FOUND",
        429: "RESOURCE_EXHAUSTED",
        499: "CANCELLED",
        500: "INTERNAL",
        502: "UNAVAILABLE",
        503: "UNAVAILABLE",
        504: "DEADLINE_EXCEEDED",
    }.get(http_status, "UNKNOWN")


class _ProxyHandler(BaseHTTPRequestHandler):
    # Set by the server factory.
    cache: TokenCache
    client: httpx.Client
    upstream_base: httpx.URL
    allowed_path_prefixes: tuple[str, ...] = ("/",)
    allowed_methods: frozenset[str] | None = None
    allow_node_fetch_mode = True
    token_header = AI_GATEWAY_TOKEN_HEADER
    # Applied last so neither the agent nor an admin header can select another workspace.
    workspace_selector: Mapping[str, str] = {}
    metrics_workspace = ""
    metrics_proxy_mode = "gateway_auth"
    # Seconds to wait for upstream headers before answering an eligible SSE stream with a
    # synthetic 200; 0 disables. Only the gateway-auth handler implements it.
    early_headers_after_s: float = 0.0
    early_keepalive_s: float = 15.0
    # Seconds of early-header waiting after which one parallel upstream request is sent; 0 disables.
    early_hedge_after_s: float = 0.0
    _early_headers_sent = False

    def log_message(self, format: str, *args: object) -> None:
        return

    def _safe_send_error(self, code: int, message: str) -> None:
        # The client (Claude Code) may already have disconnected, in which case
        # reporting the error writes to a dead socket and raises again; swallow it.
        if self._early_headers_sent:
            # The 200 is already out, so the failure has to travel inside the stream.
            self._write_stream_error(code, message)
            return
        try:
            self.send_error(code, message)
        except OSError:
            pass

    def _forward_target(self, body: bytes | None) -> tuple[str, frozenset[str], str]:
        return self.token_header, frozenset(), "forward"

    def _request_body(self, body: bytes | None) -> bytes | None:
        """The body to forward; ``body`` unchanged unless a subclass rewrites it."""
        return body

    def _added_headers(self, body: bytes | None) -> dict[str, str]:
        """Headers to send with this request; they replace the client's of the same name."""
        return {}

    def _on_refresh_failure(self, exc: RuntimeError) -> bool:
        """Report a failed forced refresh; True means a response was already sent."""
        log_token_refresh_failure(exc)
        return False

    def _is_local_non_browser_client(self) -> bool:
        port = cast(ThreadingHTTPServer, self.server).server_port
        hosts = [self.headers[name] for name in self.headers.keys() if name.lower() == "host"]
        if len(hosts) != 1 or hosts[0] not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return False
        fetch_modes = [
            self.headers[name] for name in self.headers.keys() if name.lower() == "sec-fetch-mode"
        ]
        has_node_fetch_mode = (
            self.allow_node_fetch_mode
            and len(fetch_modes) == 1
            and fetch_modes[0].strip().lower() == "cors"
        )
        return not any(
            name.lower() in _BROWSER_REQUEST_HEADERS
            or (
                name.lower().startswith(_BROWSER_REQUEST_HEADER_PREFIX)
                and not (has_node_fetch_mode and name.lower() == "sec-fetch-mode")
            )
            for name in self.headers.keys()
        )

    def _reject(self, status: int, message: str) -> None:
        self.close_connection = True
        self._safe_send_error(status, message)

    def _handle(self) -> None:
        if not _is_allowed_gateway_path(self.path, self.allowed_path_prefixes):
            self._reject(404, "Not found")
            return
        if self.allowed_methods is not None and self.command not in self.allowed_methods:
            self._reject(405, "Method not allowed")
            return
        if not self._is_local_non_browser_client():
            self._reject(403, "Forbidden")
            return
        self._metric_started = time.monotonic()
        self._metric_labels: dict[str, object] = {
            "proxy_mode": self.metrics_proxy_mode,
            "api_operation": metrics.api_operation(self.path),
            "http_method": self.command,
        }
        self._metric_bytes = 0
        self._metric_disconnected = False
        self._metric_error = None
        try:
            self._forward()
        except Exception as exc:
            self._metric_error = exc
            raise
        finally:
            metrics.record(
                metrics.PROXY_REQUEST_DURATION_MS,
                (time.monotonic() - self._metric_started) * 1000,
                workspace=self.metrics_workspace,
                **self._metric_labels,
                client_disconnected=self._metric_disconnected,
            )
            metrics.record(
                metrics.PROXY_RESPONSE_BYTES,
                self._metric_bytes,
                workspace=self.metrics_workspace,
                **self._metric_labels,
            )
            if self._metric_error is not None:
                metrics.failure(
                    metrics.PROXY_REQUEST_OPERATION,
                    self._metric_error,
                    workspace=self.metrics_workspace,
                    phase="agent_session",
                    continued_with_fallback=False,
                    **self._metric_labels,
                )

    def _auth_rejection_is_final(self, resp: httpx.Response) -> bool:
        """Whether a 401/403 (body already read) is a denial a fresh Databricks token can't fix, so
        it is relayed without the refresh and retry. Subclasses decide from the body."""
        return False

    def _metric_headers(self, status: int, attempt: int, started: float) -> None:
        self._metric_labels["http_status_code"] = status
        metrics.record(
            metrics.PROXY_UPSTREAM_HEADERS_DURATION_MS,
            (time.monotonic() - started) * 1000,
            workspace=self.metrics_workspace,
            **self._metric_labels,
            attempt=attempt,
        )

    def _metric_first_byte(self, started: float) -> int:
        elapsed_ms = round((time.monotonic() - started) * 1000)
        metrics.record(
            metrics.PROXY_FIRST_BYTE_DURATION_MS,
            elapsed_ms,
            workspace=self.metrics_workspace,
            **self._metric_labels,
        )
        return elapsed_ms

    @contextlib.contextmanager
    def _open_upstream(
        self,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        extensions: dict[str, Any] | None,
        on_connect_retry: Callable[[int, httpx.ConnectError | httpx.ConnectTimeout], None],
        client: httpx.Client | None = None,
    ) -> Iterator[httpx.Response]:
        for attempt in range(1, UPSTREAM_CONNECT_ATTEMPTS + 1):
            entered = False
            try:
                with (client or self.client).stream(
                    self.command, url, headers=headers, content=body, extensions=extensions
                ) as response:
                    entered = True
                    yield response
                return
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # Once the stream opens, replay could duplicate a request the gateway received.
                if entered or attempt == UPSTREAM_CONNECT_ATTEMPTS:
                    raise
                on_connect_retry(attempt, exc)
                time.sleep(UPSTREAM_CONNECT_RETRY_BACKOFF_S * attempt)

    def _write_stream_error(self, status: int, message: str) -> None:
        """Report a failure inside an SSE stream whose 200 headers already went out."""
        payload = {"error": {"code": status, "message": message, "status": _grpc_status(status)}}
        try:
            self.wfile.write(b"\n\ndata: " + json.dumps(payload).encode() + b"\n\n")
            self.wfile.flush()
        except OSError as exc:
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                self._metric_disconnected = True

    def _forward(self) -> None:
        url = self.upstream_base.join(self.path.lstrip("/"))
        upstream_path_prefixes = tuple(
            self.upstream_base.path.rstrip("/") + prefix for prefix in self.allowed_path_prefixes
        )
        if (url.scheme, url.host, url.port) != (
            self.upstream_base.scheme,
            self.upstream_base.host,
            self.upstream_base.port,
        ) or not _is_allowed_gateway_path(url.path, upstream_path_prefixes):
            self._reject(404, "Not found")
            return
        diagnostic_id = uuid.uuid4().hex[:12]
        started = time.monotonic()
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self._request_body(self.rfile.read(length) if length else None)
        url = str(url)
        token_header, extra_strip, route_label = self._forward_target(body)
        added = self._added_headers(body)
        added_names = {name.lower() for name in added}
        log_proxy_diagnostic(
            "request_start",
            request_id=diagnostic_id,
            method=self.command,
            path=self.path.split("?", 1)[0],
            route=route_label,
        )

        def request_headers(token: str) -> dict[str, str]:
            headers = forwarded_request_headers(
                self, token, token_header, extra_strip=extra_strip | added_names
            )
            headers.update(added)
            if self.workspace_selector:
                selector_names = {name.lower() for name in self.workspace_selector}
                headers = {
                    name: value
                    for name, value in headers.items()
                    if name.lower() not in selector_names
                }
                headers.update(self.workspace_selector)
            return headers

        attempt = 1

        def trace_transport(name: str, _info: dict[str, Any]) -> None:
            log_proxy_diagnostic(
                "upstream_transport",
                request_id=diagnostic_id,
                attempt=attempt,
                phase=name,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )

        extensions = {"trace": trace_transport} if _diagnostics_enabled() else None

        def log_connect_retry(
            retry_attempt: int, exc: httpx.ConnectError | httpx.ConnectTimeout
        ) -> None:
            log_proxy_diagnostic(
                "upstream_connect_retry",
                request_id=diagnostic_id,
                attempt=retry_attempt,
                error_type=type(exc).__name__,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            sys.stderr.write(
                f"[ucode-relay] Upstream connect failed ({type(exc).__name__}); retrying "
                f"{retry_attempt + 1}/{UPSTREAM_CONNECT_ATTEMPTS}.\n"
            )
            sys.stderr.flush()

        try:
            # First attempt with the current token.
            token, generation = self.cache.token_snapshot()
            metrics.bind(self.metrics_workspace, token)
            headers = request_headers(token)
            log_proxy_diagnostic(
                "upstream_request_start",
                request_id=diagnostic_id,
                attempt=attempt,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            with self._open_upstream(url, headers, body, extensions, log_connect_retry) as resp:
                self._metric_headers(resp.status_code, 1, started)
                log_proxy_diagnostic(
                    "upstream_headers",
                    request_id=diagnostic_id,
                    attempt=attempt,
                    status=resp.status_code,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                )
                if resp.status_code not in (401, 403):
                    self._relay_response(resp, diagnostic_id=diagnostic_id, started=started)
                    return
                # Auth rejected. Drain the (small) error body so the pooled
                # connection can be reused, then fall through to one retry.
                resp.read()
                if self._auth_rejection_is_final(resp):
                    self._relay_response(resp, diagnostic_id=diagnostic_id, started=started)
                    return
            # A relayed 401/403 may be a stale Databricks swap token rather than a
            # bad Anthropic OAuth — the two are indistinguishable from the status
            # alone. Force-refresh the Databricks token and retry once. If it was the
            # Anthropic layer, the retry still 401s and we relay it verbatim, so a
            # genuine re-auth is triggered; a stale-Databricks 401 self-heals here
            # instead of surfacing to Claude Code as a spurious Anthropic prompt.
            try:
                self.cache.refresh(rejected_generation=generation)
            except RuntimeError as exc:
                # Refresh failed: the Databricks OAuth session is dead (not just the
                # access token) and can't be re-minted non-interactively. Surface the
                # `databricks auth login` hint rather than silently relaying a bare 401,
                # which otherwise reads as an Anthropic `/login` prompt and sends the
                # user to the wrong re-auth. Still retry + relay with the existing token.
                if self._on_refresh_failure(exc):
                    self._metric_error = exc
                    self._metric_labels["http_status_code"] = 401
                    return
            token = self.cache.token
            metrics.bind(self.metrics_workspace, token)
            headers = request_headers(token)
            attempt = 2
            log_proxy_diagnostic(
                "upstream_request_start",
                request_id=diagnostic_id,
                attempt=attempt,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            metrics.record(
                metrics.PROXY_AUTH_RETRY_COUNT,
                1,
                workspace=self.metrics_workspace,
                **{k: v for k, v in self._metric_labels.items() if k != "http_status_code"},
            )
            with self._open_upstream(url, headers, body, extensions, log_connect_retry) as resp:
                self._metric_headers(resp.status_code, 2, started)
                log_proxy_diagnostic(
                    "upstream_headers",
                    request_id=diagnostic_id,
                    attempt=attempt,
                    status=resp.status_code,
                    elapsed_ms=round((time.monotonic() - started) * 1000),
                )
                self._relay_response(resp, diagnostic_id=diagnostic_id, started=started)
        except (BrokenPipeError, ConnectionResetError):
            self._metric_disconnected = True
            # Client closed before/while we relayed headers — routine on cancel.
            log_proxy_diagnostic(
                "client_disconnect",
                request_id=diagnostic_id,
                phase="request",
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            return
        except httpx.HTTPError as exc:
            self._metric_error = exc
            # Upstream failed before any bytes reached the client; a 502 is still
            # sendable. (An HTTP *status* like 429 is not an error here — httpx
            # only raises for transport failures — so real gateway errors are
            # relayed verbatim by `_relay_response`.)
            log_proxy_diagnostic(
                "upstream_request_error",
                request_id=diagnostic_id,
                error_type=type(exc).__name__,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            self._metric_labels["http_status_code"] = 502
            self._safe_send_error(502, "gateway proxy upstream error")

    # Streaming passthrough: forward chunks as they arrive so SSE token streaming
    # is not buffered (buffering would add full-response latency to first token).
    # `iter_raw` preserves any Content-Encoding verbatim (we relay that header),
    # so the proxy stays byte-transparent.
    def _relay_response(
        self,
        resp: httpx.Response,
        *,
        diagnostic_id: str | None = None,
        started: float | None = None,
    ) -> None:
        started = started if started is not None else time.monotonic()
        if resp.status_code >= 400:
            self._metric_error = f"HTTP {resp.status_code}"
        chunks = 0
        bytes_relayed = 0
        first_byte_ms: int | None = None
        try:
            if not self._early_headers_sent:
                self.send_response(resp.status_code)
                for key, value in resp.headers.items():
                    if key.lower() not in HOP_BY_HOP_HEADERS:
                        self.send_header(key, value)
                self.end_headers()
            # Do not pass a fixed chunk size here. httpx accumulates bytes until
            # that size is reached, which can hide small SSE heartbeat frames
            # from Claude Code for minutes during a slow artifact/tool call.
            # With ``chunk_size=None`` (the default), raw upstream chunks are
            # yielded as they arrive and pings keep the downstream connection
            # alive even before the model produces a large content block.
            for chunk in resp.iter_raw():
                if chunk:
                    if first_byte_ms is None:
                        first_byte_ms = self._metric_first_byte(started)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    chunks += 1
                    bytes_relayed += len(chunk)
                    self._metric_bytes = bytes_relayed
            log_proxy_diagnostic(
                "response_complete",
                request_id=diagnostic_id,
                status=resp.status_code,
                chunks=chunks,
                bytes=bytes_relayed,
                first_byte_ms=first_byte_ms,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
        except (BrokenPipeError, ConnectionResetError):
            self._metric_disconnected = True
            # Client (Claude Code) closed the connection mid-response — routine on
            # cancelled turns / SSE teardown. Nothing left to relay to, so stop
            # quietly rather than crashing the handler thread.
            log_proxy_diagnostic(
                "client_disconnect",
                request_id=diagnostic_id,
                phase="response",
                chunks=chunks,
                bytes=bytes_relayed,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            return
        except httpx.HTTPError as exc:
            self._metric_error = exc
            # Upstream dropped mid-stream. Headers (and status) may already be
            # sent, so we can't reliably signal a fresh error — stop and let the
            # client see a truncated stream rather than corrupt the framing.
            # (Once synthetic SSE headers went out, the error is reported in-stream.)
            if self._early_headers_sent:
                self._write_stream_error(502, "gateway proxy upstream error")
            log_proxy_diagnostic(
                "upstream_stream_error",
                request_id=diagnostic_id,
                error_type=type(exc).__name__,
                status=resp.status_code,
                chunks=chunks,
                bytes=bytes_relayed,
                elapsed_ms=round((time.monotonic() - started) * 1000),
            )
            return

    # Forward every method: this is a transparent pass-through, so routing any
    # `do_<METHOD>` lookup to `_handle` lets the gateway reject unsupported methods.
    def __getattr__(self, name: str):
        if name.startswith("do_"):
            return self._handle
        raise AttributeError(name)


# A UC model service keeps the relay credentials but must not be pinned to the launch's
# model provider service: its own routing chooses the destination.
_MODEL_SERVICE_ROUTE_STRIP = frozenset({MODEL_PROVIDER_SERVICE_HEADER.lower()})


class _RelayProxyHandler(_ProxyHandler):
    # Set by the server factory: ``(model, databricks_token)`` -> True when the UC model service
    # includes a subscription-relay destination for this agent.
    routes_to_subscription_relay: Callable[[str, str], bool] | None = None

    gateway_strip = _DATABRICKS_ROUTE_STRIP

    def _use_provider_relay(self, model: str | None) -> bool:
        return not is_databricks_routed_model(model)

    def _is_relay_backed_model_service(self, model: str | None) -> bool:
        if not model or not is_uc_model_service(model) or self.routes_to_subscription_relay is None:
            return False
        return self.routes_to_subscription_relay(model, self.cache.token)

    def _forward_target(self, body: bytes | None) -> tuple[str, frozenset[str], str]:
        model = _request_model(body)
        if self._is_relay_backed_model_service(model):
            return self.token_header, _MODEL_SERVICE_ROUTE_STRIP, "relay-model-service"
        if self._use_provider_relay(model):
            return self.token_header, frozenset(), "relay"
        return AUTHORIZATION_HEADER, self.gateway_strip, "databricks"


class _ManagedClaudeRelayHandler(_RelayProxyHandler):
    managed_lease: Callable[[BaseHTTPRequestHandler], None] | None = None

    def _handle(self) -> None:
        from ucode.os_compatibility.loopback_peer_cross_os import same_user

        if not self.path.startswith(CLAUDE_RELAY_PATH + "/"):
            self._reject(404, "Not found")
            return
        if not same_user(
            self.client_address[1], cast(ThreadingHTTPServer, self.server).server_port
        ):
            self._reject(403, "Forbidden")
            return
        if self.path == CLAUDE_RELAY_PATH + "/_ug/lease" and self.managed_lease:
            self.managed_lease(self)
            return
        self.path = self.path.removeprefix(CLAUDE_RELAY_PATH)
        super()._handle()


# Gateway model routes a gateway-auth proxy session may reach. Everything else
# (workspace REST APIs included) is refused, so the session secret only buys inference.
GATEWAY_MODEL_PATH_PREFIXES = (
    "/ai-gateway/anthropic/",
    "/ai-gateway/mlflow/v1/",
    "/ai-gateway/openai/v1/",
)
_ANTHROPIC_PATH_PREFIX = "/ai-gateway/anthropic/"
# The agent's credential headers carry the session secret, never a Databricks token.
_SESSION_CREDENTIAL_HEADERS = frozenset({"authorization", "x-api-key"})


def _is_allowed_gateway_path(path: str, prefixes: tuple[str, ...]) -> bool:
    if not path.startswith("/") or path.startswith("//") or "#" in path:
        return False
    decoded = path.split("?", 1)[0]
    # Decode until stable so a double-encoded dot segment can't reach another API.
    while (next_decoded := unquote(decoded)) != decoded:
        decoded = next_decoded
    if (
        decoded.startswith("//")
        or any(char in decoded for char in "\\?#")
        or any(ord(char) <= 32 or ord(char) == 127 for char in decoded)
        or any(segment in (".", "..") for segment in decoded.split("/"))
    ):
        return False
    try:
        relative = httpx.URL(decoded.lstrip("/"))
    except httpx.InvalidURL:
        return False
    return not relative.scheme and not relative.host and decoded.startswith(prefixes)


def _bearer_value(value: str | None) -> str | None:
    if not value:
        return None
    scheme, _, credential = value.partition(" ")
    return credential.strip() if scheme.lower() == "bearer" else None


class _GatewayAuthProxyHandler(_ProxyHandler):
    # Set by the server factory.
    session_secret: str
    added_headers: Mapping[str, str]
    allowed_path_prefixes: tuple[str, ...]
    sign_in_hint: str
    dropped_chat_completions_fields: frozenset[str]
    path_rewriter: Callable[[str], str] | None = None
    body_rewriter: Callable[[str, bytes], bytes] | None = None
    bad_request_rewriter: Callable[[bytes], bytes | None] | None = None
    request_headers_adder: Callable[[Message, bytes | None], Mapping[str, str]] | None = None
    discarded_paths: frozenset[str] = frozenset()

    def _early_headers_eligible(self) -> bool:
        path, _, query = self.path.partition("?")
        return (
            self.early_headers_after_s > 0
            and self.command == "POST"
            and path.endswith(":streamGenerateContent")
            and "alt=sse" in query.split("&")
        )

    def _send_early_headers(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.flush()
        self._early_headers_sent = True
        self._metric_labels["http_status_code"] = 200

    @contextlib.contextmanager
    def _open_upstream(
        self,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        extensions: dict[str, Any] | None,
        on_connect_retry: Callable[[int, httpx.ConnectError | httpx.ConnectTimeout], None],
    ):
        """Open the upstream stream; if its headers lag, give the client a 200 and keepalives.

        Thinking models can take longer than a client's header timeout to produce the first
        byte, and the client then retries the whole request. The upstream status is not known
        yet, so a later failure is reported as an in-stream error event.
        """
        if not self._early_headers_eligible():
            with super()._open_upstream(url, headers, body, extensions, on_connect_retry) as resp:
                yield resp
            return
        ready = threading.Event()
        lock = threading.Lock()
        # A successful (< 400) open wins at once; a failure wins only when no other attempt is
        # still pending, and a held HTTP error beats a later transport exception, so the client
        # gets the gateway's real status.
        state: dict[str, Any] = {"done": False, "pending": 0, "hedge_pending": False}
        # The hedge gets its own client, so it opens a fresh connection whose socket the trace
        # captures; shutting that socket down aborts a losing in-flight hedge (closing alone does
        # not wake a blocked read). shortcut: a losing original on the shared pool runs until its
        # headers or read timeout.
        hedge_client: list[httpx.Client] = []
        hedge_sockets: list[socket.socket] = []

        def hedge_trace(name: str, info: dict[str, Any]) -> None:
            if name == "connection.connect_tcp.complete":
                sock = info["return_value"].get_extra_info("socket")
                if sock is not None:
                    hedge_sockets.append(sock)
            if extensions is not None:
                extensions["trace"](name, info)

        def abort_hedge() -> None:
            for sock in hedge_sockets:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
            hedge_client[0].close()

        def settle(
            hedge: bool, stream: Any, resp: httpx.Response | None, exc: BaseException | None
        ) -> None:
            with lock:
                state["pending"] -= 1
                state["hedge_pending"] = state["hedge_pending"] and not hedge
                if state["done"]:
                    losers = [stream]
                else:
                    held = state.pop("held", None)
                    candidate = (stream, resp, exc)
                    if held is not None and held[1] is not None and resp is None:
                        candidate, held = held, candidate
                    losers = [held[0]] if held else []
                    if (resp is not None and resp.status_code < 400) or state["pending"] == 0:
                        state.update(
                            done=True, stream=candidate[0], resp=candidate[1], error=candidate[2]
                        )
                        ready.set()
                    else:
                        state["held"] = candidate
                hedge_lost = state["done"] and state["hedge_pending"]
            for loser in losers:
                if loser is not None:
                    loser.__exit__(None, None, None)
            if hedge_lost:
                abort_hedge()

        def open_stream(client: httpx.Client | None) -> None:
            attempt_extensions = (
                extensions if client is None else {**(extensions or {}), "trace": hedge_trace}
            )
            stream = super(_GatewayAuthProxyHandler, self)._open_upstream(
                url, headers, body, attempt_extensions, on_connect_retry, client
            )
            try:
                resp = stream.__enter__()
            except BaseException as exc:
                settle(client is not None, None, None, exc)
                return
            settle(client is not None, stream, resp, None)

        def start_attempt(client: httpx.Client | None = None) -> None:
            with lock:
                state["pending"] += 1
                state["hedge_pending"] = state["hedge_pending"] or client is not None
            threading.Thread(target=open_stream, args=(client,), daemon=True).start()

        start_attempt()
        waited_s = 0.0
        hedged = False
        try:
            wait_s = (
                self.early_keepalive_s if self._early_headers_sent else self.early_headers_after_s
            )
            keepalives = 0
            while not ready.wait(wait_s):
                waited_s += wait_s
                if not self._early_headers_sent:
                    self._send_early_headers()
                    log_proxy_diagnostic(
                        "early_stream_headers_sent", after_s=self.early_headers_after_s
                    )
                else:
                    self.wfile.write(EARLY_STREAM_KEEPALIVE)
                    self.wfile.flush()
                    keepalives += 1
                    log_proxy_diagnostic("early_stream_keepalive_sent", count=keepalives)
                if not hedged and 0 < self.early_hedge_after_s <= waited_s and not ready.is_set():
                    # The client never sees this wait end on its own (keepalives defeat its
                    # header timeout), so a stalled gateway request gets one parallel twin.
                    hedged = True
                    log_proxy_diagnostic("upstream_hedge_start", after_s=round(waited_s, 3))
                    hedge_client.append(
                        httpx.Client(timeout=self.client.timeout, follow_redirects=False)
                    )
                    start_attempt(hedge_client[0])
                wait_s = self.early_keepalive_s
        except BaseException:
            # The client went away while waiting; release the upstream when it opens.
            with lock:
                state["done"] = True
                held = state.pop("held", None)
                streams = [state.pop("stream", None), held and held[0]]
            for stream in streams:
                if stream is not None:
                    stream.__exit__(None, None, None)
            if hedge_client:
                abort_hedge()
            raise
        try:
            if state["error"] is not None:
                raise state["error"]
            yield state["resp"]
        finally:
            if state["stream"] is not None:
                state["stream"].__exit__(None, None, None)
            if hedge_client:
                hedge_client[0].close()

    def _relay_early(self, resp: httpx.Response, **kwargs: Any) -> None:
        """Relay a response whose 200 SSE headers were already sent to the client."""
        if resp.status_code < 400:
            return super()._relay_response(resp, **kwargs)
        self._metric_error = f"HTTP {resp.status_code}"
        self._metric_labels["http_status_code"] = resp.status_code
        body = resp.read()
        if self.bad_request_rewriter is not None and resp.status_code == 400:
            body = self.bad_request_rewriter(body) or body
        try:
            error = json.loads(body).get("error")
        except (ValueError, AttributeError):
            error = None
        if isinstance(error, dict):
            event = json.dumps({"error": error}).encode()
        else:
            message = body.decode("utf-8", "replace")[:500] or f"HTTP {resp.status_code}"
            event = json.dumps(
                {
                    "error": {
                        "code": resp.status_code,
                        "message": message,
                        "status": _grpc_status(resp.status_code),
                    }
                }
            ).encode()
        try:
            self.wfile.write(b"\n\ndata: " + event + b"\n\n")
            self.wfile.flush()
            self._metric_bytes = len(event)
        except OSError as exc:
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                self._metric_disconnected = True

    def _relay_response(self, resp: httpx.Response, **kwargs: Any) -> None:
        if self._early_headers_sent:
            return self._relay_early(resp, **kwargs)
        # `read` decodes only these encodings, so the body goes out without Content-Encoding.
        encoding = resp.headers.get("content-encoding", "identity").strip().lower()
        if (
            self.bad_request_rewriter is None
            or resp.status_code != 400
            or encoding not in ("identity", "gzip", "deflate")
        ):
            return super()._relay_response(resp, **kwargs)
        started = kwargs.get("started")
        started = started if started is not None else time.monotonic()
        body = resp.read()
        body = self.bad_request_rewriter(body) or body
        self._metric_error = "HTTP 400"
        try:
            self.send_response(400)
            for key, value in resp.headers.items():
                if key.lower() not in {*HOP_BY_HOP_HEADERS, "content-encoding"}:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self._metric_first_byte(started)
            self.wfile.write(body)
            self.wfile.flush()
            self._metric_bytes = len(body)
        except OSError as exc:
            if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
                self._metric_disconnected = True

    def _request_body(self, body: bytes | None) -> bytes | None:
        if body and self.body_rewriter is not None:
            body = self.body_rewriter(self.path, body)
        if not body or not self.dropped_chat_completions_fields:
            return body
        if not self.path.split("?", 1)[0].endswith("/chat/completions"):
            return body
        try:
            payload = json.loads(body)
        except ValueError:
            return body
        if not isinstance(payload, dict) or self.dropped_chat_completions_fields.isdisjoint(
            payload
        ):
            return body
        for field in self.dropped_chat_completions_fields:
            payload.pop(field, None)
        return json.dumps(payload).encode()

    def _has_session_secret(self) -> bool:
        expected = self.session_secret.encode()
        for presented in (
            _bearer_value(self.headers.get(AUTHORIZATION_HEADER)),
            self.headers.get("x-api-key"),
        ):
            if presented and hmac.compare_digest(presented.encode(), expected):
                return True
        return False

    def _reject(self, status: int, message: str) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            self.rfile.read(length)
        self._send_json_error(status, message)

    def _send_json_error(self, status: int, message: str) -> None:
        if self._early_headers_sent:
            self._write_stream_error(status, message)
            return
        # Shaped like the upstream dialect so the agent shows the message instead of
        # a generic transport failure.
        if self.path.startswith(_ANTHROPIC_PATH_PREFIX):
            error_type = "authentication_error" if status == 401 else "not_found_error"
            payload = {"type": "error", "error": {"type": error_type, "message": message}}
        else:
            payload = {"error": {"message": message, "type": "invalid_request_error"}}
        body = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def _handle(self) -> None:
        if not _is_allowed_gateway_path(self.path, self.allowed_path_prefixes):
            self._reject(404, "This path is not served by the Unity Gateway proxy.")
            return
        if not self._has_session_secret():
            self._reject(401, "Missing or invalid Unity Gateway session credential.")
            return
        if self.path.split("?", 1)[0] in self.discarded_paths:
            self._discard()
            return
        if self.path_rewriter is not None:
            rewritten = self.path_rewriter(self.path)
            # A rewrite must stay on a path the session may reach.
            if not _is_allowed_gateway_path(rewritten, self.allowed_path_prefixes):
                self._reject(404, "This path is not served by the Unity Gateway proxy.")
                return
            self.path = rewritten
        super()._handle()

    def _discard(self) -> None:
        """Accept and drop a request the gateway has no route for, with an empty success."""
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length:
            self.rfile.read(length)
        try:
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except OSError:
            pass

    def _forward_target(self, body: bytes | None) -> tuple[str, frozenset[str], str]:
        return self.token_header, _SESSION_CREDENTIAL_HEADERS, "gateway"

    def _request_headers(self, body: bytes | None) -> Mapping[str, str]:
        if self.request_headers_adder is None:
            return {}
        try:
            return self.request_headers_adder(self.headers, body)
        except Exception as exc:
            # The headers only label the request, so a failure must not cost the request.
            log_proxy_diagnostic("request_headers_failed", error=type(exc).__name__)
            return {}

    def _added_headers(self, body: bytes | None) -> dict[str, str]:
        per_request = self._request_headers(body)
        overridden = {name.lower() for name in per_request}
        return {
            **{
                name: value
                for name, value in self.added_headers.items()
                if name.lower() not in overridden
            },
            **per_request,
        }

    def _on_refresh_failure(self, exc: RuntimeError) -> bool:
        self.cache.report_refresh_failure(exc)
        self._send_json_error(401, f"Databricks sign-in expired. {self.sign_in_hint}")
        return True


_BROWSER_REQUEST_HEADERS = frozenset({"origin", "cookie"})
_BROWSER_REQUEST_HEADER_PREFIX = "sec-fetch-"


class _OtelProxyHandler(_ProxyHandler):
    """Forwards only OTLP POSTs under ``/v1/`` from a local, non-browser client."""

    allowed_path_prefixes = ("/v1/",)
    allowed_methods = frozenset({"POST"})
    allow_node_fetch_mode = False


class _LoopbackHTTPServer(ThreadingHTTPServer):
    # Windows permits sharing an active listener when SO_REUSEADDR is enabled.
    allow_reuse_address = ThreadingHTTPServer.allow_reuse_address and os.name != "nt"


def _start_proxy(
    workspace: str,
    token_provider: Callable[[bool], str],
    port: int,
    *,
    upstream_path: str,
    token_header: str,
    handler_type: type[_ProxyHandler],
    force_refresh_near_expiry: bool,
    fallback_on_bind_error: bool = True,
    handler_attrs: Mapping[str, object] | None = None,
    metrics_proxy_mode: str = "gateway_auth",
    on_refresh_failure: Callable[[BaseException], None] = log_token_refresh_failure,
    bind: bool = True,
) -> tuple[ThreadingHTTPServer, TokenCache, httpx.Client]:
    """Start the loopback refresh proxy + its background token refresher.

    Without ``bind``, the server has no socket of its own: ug's background service passes it the
    connections for its route on the shared ``port`` (see ``ucode.background_service``).

    Binds ``port``, optionally falling back to an OS-assigned port when occupied.
    The caller reads ``server.server_address[1]`` for the actual port. Desktop
    disables fallback because its exporter keeps the configured port.

    ``token_provider(force_refresh)`` mints the token from the same source the
    client agent authenticates with.

    Returns (server, cache, client); the caller runs the server (e.g. in a
    thread) and calls shutdown()/cache.stop()/client.close() on exit.
    """
    upstream_base = f"{workspace.rstrip('/')}/{upstream_path.lstrip('/')}"
    cache = TokenCache(
        token_provider,
        force_refresh_near_expiry=force_refresh_near_expiry,
        on_refresh_failure=on_refresh_failure,
    )
    # One pooled, keep-alive client shared across handler threads: reuses TCP+TLS
    # to the gateway instead of a fresh handshake per request. Don't follow
    # redirects — a proxy relays 3xx verbatim.
    client = httpx.Client(base_url=upstream_base, timeout=UPSTREAM_TIMEOUT, follow_redirects=False)

    handler = cast(
        type[_ProxyHandler],
        type(
            "BoundProxyHandler",
            (handler_type,),
            {
                "cache": cache,
                "client": client,
                "upstream_base": client.base_url,
                "token_header": token_header,
                "workspace_selector": workspace_headers(workspace),
                "metrics_workspace": workspace,
                "metrics_proxy_mode": metrics_proxy_mode,
                **(handler_attrs or {}),
            },
        ),
    )
    if not bind:
        server = _LoopbackHTTPServer(("127.0.0.1", port), handler, bind_and_activate=False)
        server.socket.close()
        server.server_port = port
        metrics.start_periodic()
        threading.Thread(target=cache.run_refresher, daemon=True).start()
        return server, cache, client
    try:
        server = _LoopbackHTTPServer(("127.0.0.1", port), handler)
    except OSError:
        if not fallback_on_bind_error:
            cache.stop()
            client.close()
            raise
        # Cached port is occupied (stale proxy from a killed session). Port 0 lets
        # the OS pick any free port; the caller reconciles the base URL to it.
        server = _LoopbackHTTPServer(("127.0.0.1", 0), handler)

    metrics.start_periodic()
    refresher = threading.Thread(target=cache.run_refresher, daemon=True)
    refresher.start()
    return server, cache, client


# Each subscription relay's gateway route and request handler, by agent; another relayed
# provider (e.g. Copilot's) adds an entry here.
_RELAY_ROUTES: dict[str, tuple[str, type[_ProxyHandler]]] = {
    AGENT_CLAUDE: ("ai-gateway/anthropic/", _RelayProxyHandler),
    # Direct Codex CLI and Desktop provider launches pin one provider.
    AGENT_CODEX: ("ai-gateway/codex/", _ProxyHandler),
}


def start_relay_proxy(
    workspace: str,
    token_provider: Callable[[bool], str],
    port: int,
    *,
    agent: str = AGENT_CLAUDE,
    managed_lease: Callable[[BaseHTTPRequestHandler], None] | None = None,
    fallback_on_bind_error: bool = True,
    routes_to_subscription_relay: Callable[[str, str], bool] | None = None,
    bind: bool = True,
) -> tuple[ThreadingHTTPServer, TokenCache, httpx.Client]:
    """Start ``agent``'s subscription relay proxy (see ``_RELAY_ROUTES``).

    ``routes_to_subscription_relay(model, databricks_token)`` tells the relay which UC model
    services keep the relay credentials."""
    upstream_path, handler_type = _RELAY_ROUTES[agent]
    handler_attrs: dict[str, object] = {"allowed_path_prefixes": ("/v1/",)}
    if managed_lease is not None:
        handler_type = _ManagedClaudeRelayHandler
        fallback_on_bind_error = False
        handler_attrs["managed_lease"] = staticmethod(managed_lease)
    if routes_to_subscription_relay:
        handler_attrs["routes_to_subscription_relay"] = staticmethod(routes_to_subscription_relay)
    if agent == AGENT_CODEX and routes_to_subscription_relay:
        handler_type = _RelayProxyHandler
        handler_attrs.update(
            {
                "_use_provider_relay": lambda self, model: (
                    bool(self.headers.get(MODEL_PROVIDER_SERVICE_HEADER))
                    and _uses_openai_provider_model(model)
                ),
                "gateway_strip": _DATABRICKS_ROUTE_STRIP | {"chatgpt-account-id"},
            }
        )
    return _start_proxy(
        workspace,
        token_provider,
        port,
        upstream_path=upstream_path,
        token_header=AI_GATEWAY_TOKEN_HEADER,
        handler_type=handler_type,
        force_refresh_near_expiry=False,
        fallback_on_bind_error=fallback_on_bind_error,
        handler_attrs=handler_attrs,
        metrics_proxy_mode="relay",
        bind=bind,
    )


def start_otel_proxy(
    workspace: str,
    token_provider: Callable[[bool], str],
    *,
    port: int = 0,
    bind: bool = True,
) -> tuple[ThreadingHTTPServer, TokenCache, httpx.Client]:
    """Start the Codex OTLP proxy, optionally on desktop's persistent port."""
    return _start_proxy(
        workspace,
        token_provider,
        port,
        upstream_path="ai-gateway/otel/",
        metrics_proxy_mode="otel",
        token_header=AUTHORIZATION_HEADER,
        handler_type=_OtelProxyHandler,
        force_refresh_near_expiry=True,
        fallback_on_bind_error=False,
        bind=bind,
    )


def start_gateway_auth_proxy(
    workspace: str,
    token_provider: Callable[[bool], str],
    *,
    session_secret: str,
    added_headers: Mapping[str, str],
    sign_in_hint: str,
    on_refresh_failure: Callable[[BaseException], None] = log_token_refresh_failure,
    dropped_chat_completions_fields: Iterable[str] = (),
    allowed_path_prefixes: tuple[str, ...] = GATEWAY_MODEL_PATH_PREFIXES,
    path_rewriter: Callable[[str], str] | None = None,
    body_rewriter: Callable[[str, bytes], bytes] | None = None,
    bad_request_rewriter: Callable[[bytes], bytes | None] | None = None,
    request_headers_adder: Callable[[Message, bytes | None], Mapping[str, str]] | None = None,
    discarded_paths: Iterable[str] = (),
    early_headers_after_s: float = 0.0,
    early_keepalive_s: float = 15.0,
    early_hedge_after_s: float = 0.0,
) -> tuple[ThreadingHTTPServer, TokenCache, httpx.Client]:
    """Start a per-session proxy for agents that only hold a static credential.

    The agent sends ``session_secret`` as its API key; the proxy accepts it only on
    ``allowed_path_prefixes`` and forwards with a fresh Databricks token plus
    ``added_headers``, after removing ``dropped_chat_completions_fields`` from Chat
    Completions request bodies. ``path_rewriter`` maps an accepted request path to the
    gateway path it is forwarded to, and ``body_rewriter(path, body)`` adjusts a request
    body for the gateway. ``bad_request_rewriter(body)`` may replace the body of a gateway 400
    (returning None relays it as it is). ``request_headers_adder(headers, body)`` gives more
    headers for one request, which win over ``added_headers``. ``discarded_paths`` are answered
    with an empty 200 and never forwarded. With ``early_headers_after_s`` > 0, a Gemini
    ``:streamGenerateContent?alt=sse`` request whose upstream headers take longer than that gets
    a synthetic ``200 text/event-stream`` plus an SSE comment every ``early_keepalive_s``, and a
    later upstream failure is sent as an in-stream error event; once that wait reaches
    ``early_hedge_after_s`` (> 0), one parallel upstream request is sent and the first to answer
    is relayed. Binds an OS-assigned port, read from ``server.server_address[1]``.
    """
    return _start_proxy(
        workspace,
        token_provider,
        0,
        upstream_path="",
        token_header=AUTHORIZATION_HEADER,
        handler_type=_GatewayAuthProxyHandler,
        force_refresh_near_expiry=True,
        fallback_on_bind_error=False,
        handler_attrs={
            "session_secret": session_secret,
            "added_headers": dict(added_headers),
            "allowed_path_prefixes": allowed_path_prefixes,
            "sign_in_hint": sign_in_hint,
            "dropped_chat_completions_fields": frozenset(dropped_chat_completions_fields),
            # staticmethod: a plain function on the handler class would bind as a method.
            "path_rewriter": staticmethod(path_rewriter) if path_rewriter else None,
            "body_rewriter": staticmethod(body_rewriter) if body_rewriter else None,
            "bad_request_rewriter": (
                staticmethod(bad_request_rewriter) if bad_request_rewriter else None
            ),
            "request_headers_adder": (
                staticmethod(request_headers_adder) if request_headers_adder else None
            ),
            "discarded_paths": frozenset(discarded_paths),
            "early_headers_after_s": early_headers_after_s,
            "early_keepalive_s": early_keepalive_s,
            "early_hedge_after_s": early_hedge_after_s,
        },
        on_refresh_failure=on_refresh_failure,
    )
