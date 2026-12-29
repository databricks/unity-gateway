"""Record TUI HTTP requests while forwarding them to a real workspace."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlsplit

import httpx

_STRIPPED_HEADERS = {
    "connection",
    "content-length",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
_SECRET_HEADERS = {
    "authorization",
    "cookie",
    "proxy-authorization",
    "set-cookie",
    "x-api-key",
    "x-databricks-ai-gateway-token",
}
# How long teardown waits for in-flight forwards before leaving their connections to them.
_DRAIN_SECONDS = 10
ROUTE_VALIDATION_PATH = "/ai-gateway/routing/v1/routes:validate"
_TIMED_HTTP_EVENTS = (
    "connect_tcp.started",
    "connect_tcp.complete",
    "connect_tcp.failed",
    "start_tls.started",
    "start_tls.complete",
    "start_tls.failed",
    "send_request_headers.started",
    "receive_response_headers.started",
    "receive_response_headers.complete",
    "receive_response_headers.failed",
)
_CONTENT_BLOCK_TYPES = {"text", "tool_use", "server_tool_use", "thinking", "redacted_thinking"}
_STOP_REASONS = {
    "end_turn",
    "max_tokens",
    "stop_sequence",
    "tool_use",
    "pause_turn",
    "refusal",
    "model_context_window_exceeded",
}
# The statuses whose evidence is captured through _overload_details.
_OVERLOAD_STATUSES = {429, 503}


def safe_request_id(headers: list[tuple[bytes, bytes]]) -> str | None:
    values: dict[str, str] = {}
    for key, value in headers:
        try:
            name, request_id = key.decode("ascii").lower(), value.decode("ascii")
        except UnicodeDecodeError:
            continue
        if name in ("x-request-id", "request-id", "x-databricks-request-id") and re.fullmatch(
            r"[A-Za-z0-9._:-]{1,128}", request_id
        ):
            values.setdefault(name, request_id)
    return next(
        (
            values[name]
            for name in ("x-request-id", "request-id", "x-databricks-request-id")
            if name in values
        ),
        None,
    )


def _safe_ci_metadata(environ: Mapping[str, str]) -> dict[str, str | None]:
    return {
        name: value if re.fullmatch(pattern, value := environ.get(name, "")) else None
        for name, pattern in (
            ("GITHUB_RUN_ID", r"[0-9]{1,32}"),
            ("GITHUB_RUN_ATTEMPT", r"[0-9]{1,8}"),
            ("GITHUB_JOB", r"[A-Za-z0-9_-]{1,100}"),
            ("GITHUB_SHA", r"[0-9a-f]{40}"),
            ("RUNNER_OS", r"[A-Za-z]{1,16}"),
        )
    }


@dataclass(frozen=True)
class RecordedRequest:
    sequence: int
    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    @property
    def payload(self) -> Any:
        """The JSON request payload."""
        return json.loads(self.body)


@dataclass(frozen=True)
class RecordedResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes
    transport_error: bool = False
    upstream_status: int | None = None
    upstream_request_id: str | None = None

    @property
    def payload(self) -> Any:
        """The JSON response payload."""
        return json.loads(self.body)


class _Server(ThreadingHTTPServer):
    daemon_threads = True


class TuiRequestRecorder:
    """A per-test recording reverse proxy for requests made by a TUI."""

    def __init__(self, upstream: str) -> None:
        parsed = urlsplit(upstream)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("upstream must be an absolute HTTP(S) URL")
        self.upstream = upstream.rstrip("/")
        self._condition = threading.Condition()
        self._requests: list[RecordedRequest] = []
        self._responses: dict[int, RecordedResponse] = {}
        self._stream_timings: dict[int, dict[str, Any]] = {}
        self._validation_timings: dict[int, dict[str, Any]] = {}
        self._in_flight = 0
        # Per-path GET body rewrites: the agent gets the rewritten body and the recorder keeps it.
        self.response_rewrites: dict[str, Callable[[bytes], bytes]] = {}
        self._client: httpx.Client | None = None
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("TuiRequestRecorder is not running")
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> Self:
        # One connection per forwarded request: a pooled keep-alive connection that the gateway
        # or a load balancer closed while idle fails on reuse with "Server disconnected without
        # sending a response". The request is never resent; this only avoids reuse.
        self._client = httpx.Client(
            timeout=None,
            follow_redirects=False,
            limits=httpx.Limits(max_keepalive_connections=0),
        )
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def forward(self) -> None:
                with recorder._condition:
                    recorder._in_flight += 1
                try:
                    recorder._forward(self)
                finally:
                    with recorder._condition:
                        recorder._in_flight -= 1
                        recorder._condition.notify_all()

            do_GET = forward
            do_POST = forward

        self._server = _Server(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        assert self._server and self._thread and self._client
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        # Handler threads are daemons, so a forward can still be streaming here. Closing its
        # socket from this thread frees the descriptor while OpenSSL keeps reading the old
        # number, which a later connection in this process may reuse: that thread then reads
        # (and corrupts) the new connection's bytes. Close only once forwards have drained;
        # a forward that outlives the wait closes its own connection when it finishes.
        with self._condition:
            drained = self._condition.wait_for(lambda: self._in_flight == 0, timeout=_DRAIN_SECONDS)
        if drained:
            self._client.close()

    def checkpoint(self) -> int:
        with self._condition:
            return len(self._requests)

    def validation_timings(self) -> list[dict]:
        """Return only validation transport timing, status and safe request IDs."""
        with self._condition:
            return json.loads(json.dumps(list(self._validation_timings.values())))

    def requests_after(self, checkpoint: int) -> tuple[RecordedRequest, ...]:
        """Return the requests recorded after a session boundary."""
        with self._condition:
            return tuple(request for request in self._requests if request.sequence > checkpoint)

    def stream_timings(self) -> list[dict[str, Any]]:
        """Snapshot body-chunk timing without recording request or response content."""
        with self._condition:
            return [row.copy() for row in self._stream_timings.values()]

    def chat_tool_diagnostics(
        self, after: int, model: str, value: str, *, response_wait: float = 1
    ) -> list[dict]:
        """Report whether a tool message reached this recorder, without recording content."""
        requests = [
            request
            for request in self.requests_after(after)
            if request.method == "POST" and request.path == "/ai-gateway/mlflow/v1/chat/completions"
        ]
        result = []
        deadline = time.monotonic() + response_wait
        for request in requests:
            response = self.recorded_response(request, timeout=max(0, deadline - time.monotonic()))
            try:
                payload = request.payload
            except (ValueError, UnicodeDecodeError):
                payload = None
            messages = payload.get("messages") if isinstance(payload, dict) else None
            # Malformed messages are unknown; a valid list with no tool messages is negative.
            tools = (
                [
                    message
                    for message in messages
                    if isinstance(message, dict) and message.get("role") == "tool"
                ]
                if isinstance(messages, list)
                and all(isinstance(message, dict) for message in messages)
                else None
            )
            contents = [message.get("content") for message in tools] if tools is not None else None
            matching = (
                any(value in content for content in contents)
                if contents is not None and all(isinstance(content, str) for content in contents)
                else None
            )
            headers = (
                [(key.encode(), item.encode()) for key, item in response.headers.items()]
                if response
                else []
            )
            result.append(
                {
                    "sequence": request.sequence,
                    "timestamp": request.timestamp,
                    "requested_model_matches": payload.get("model") == model
                    if isinstance(payload, dict)
                    else None,
                    "tool_messages": len(tools) if tools is not None else None,
                    "fixture_in_tool_result": matching,
                    "status": response.status_code if response else None,
                    "transport_error": response.transport_error if response else None,
                    "upstream_status": response.upstream_status
                    if response and response.transport_error
                    else None,
                    "response_request_id": response.upstream_request_id
                    if response and response.transport_error
                    else safe_request_id(headers),
                }
            )
        return result

    @contextmanager
    def record_chat_tool_diagnostics(self, session, model: str, value: str, filename: str):
        """Keep a redacted snapshot even if the launched task fails."""
        checkpoint = self.checkpoint()
        try:
            yield
        finally:
            try:
                session.record(
                    filename,
                    {
                        "model": model,
                        "ci": _safe_ci_metadata(os.environ),
                        "requests": self.chat_tool_diagnostics(checkpoint, model, value),
                    },
                )
            except Exception as error:
                print(f"Could not record Copilot tool diagnostics: {type(error).__name__}")

    def record_evidence(self, session, failure: BaseException | None) -> None:
        """Write stream timing and protocol evidence without masking `failure`."""
        try:
            session.record("stream-timings.json", self.stream_timings())
            session.record("claude-response-protocol.json", self._claude_response_protocol())
            overloads = self._overload_responses()
            if overloads:
                session.record("overload-responses.json", overloads)
        except BaseException:
            if failure is None:
                raise
            failure.add_note("Claude response protocol evidence could not be recorded.")

    def route_select_diagnostics(self) -> list[dict]:
        """Describe every routing exchange without exposing its prompt or headers."""
        with self._condition:
            exchanges = [
                (request, self._responses.get(request.sequence))
                for request in self._requests
                if request.method == "POST" and request.path.endswith("/routes:select")
            ]
        result = []
        for request, response in exchanges:
            try:
                payload = request.payload
            except (ValueError, UnicodeDecodeError):
                payload = {}
            task = payload.get("task") if isinstance(payload, dict) else None
            prompt = task.get("prompt") if isinstance(task, dict) else None
            headers = (
                [(key.encode(), value.encode()) for key, value in response.headers.items()]
                if response
                else []
            )
            result.append(
                {
                    "timestamp": request.timestamp,
                    "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()
                    if isinstance(prompt, str)
                    else None,
                    "prompt_length": len(prompt) if isinstance(prompt, str) else None,
                    "status": response.status_code if response else None,
                    "response_request_id": safe_request_id(headers),
                }
            )
        return result

    def expect_request(
        self,
        *,
        method: str | None = None,
        path: str | None = None,
        after: int = 0,
        timeout: float = 30,
    ) -> RecordedRequest:
        deadline = time.monotonic() + timeout
        method = method.upper() if method else None
        with self._condition:
            while True:
                for request in self._requests:
                    if (
                        request.sequence > after
                        and (method is None or request.method == method)
                        and (path is None or request.path == path)
                    ):
                        return request
                if (remaining := deadline - time.monotonic()) <= 0:
                    raise AssertionError(f"Timed out waiting for TUI request: {method} {path}")
                self._condition.wait(remaining)

    def response_for(self, request: RecordedRequest, *, timeout: float = 30) -> RecordedResponse:
        """Wait for the response sent back for a recorded request."""
        response = self.recorded_response(request, timeout=timeout)
        if response is None:
            raise AssertionError(f"Timed out waiting for response to request {request.sequence}")
        return response

    def recorded_response(
        self, request: RecordedRequest, *, timeout: float = 0
    ) -> RecordedResponse | None:
        """The response sent for a request, waiting up to `timeout`; None if none arrived."""
        deadline = time.monotonic() + timeout
        with self._condition:
            while request.sequence not in self._responses:
                if (remaining := deadline - time.monotonic()) <= 0:
                    return None
                self._condition.wait(remaining)
            return self._responses[request.sequence]

    def _claude_response_protocol(self) -> list[dict]:
        with self._condition:
            responses = [
                (request.sequence, self._responses.get(request.sequence))
                for request in self._requests
                if request.method == "POST" and request.path == "/ai-gateway/anthropic/v1/messages"
            ]
        return [
            {"sequence": sequence, **_response_protocol(response)}
            for sequence, response in responses
        ]

    def _overload_responses(self) -> list[dict]:
        with self._condition:
            responses = list(self._responses.items())
        return [
            {"sequence": sequence, **_overload_details(response)}
            for sequence, response in responses
            if response.status_code in _OVERLOAD_STATUSES
        ]

    def _forward(self, handler: BaseHTTPRequestHandler) -> None:
        assert self._client
        length = int(handler.headers.get("Content-Length", 0))
        body = handler.rfile.read(length) if length else b""
        parsed = urlsplit(handler.path)
        headers = {
            name.lower(): "<redacted>" if name.lower() in _SECRET_HEADERS else value
            for name, value in handler.headers.items()
        }
        validation_started_ns = time.monotonic_ns()
        with self._condition:
            request = RecordedRequest(
                sequence=len(self._requests) + 1,
                method=handler.command,
                path=parsed.path,
                headers=headers,
                body=body,
            )
            self._requests.append(request)
            self._stream_timings[request.sequence] = {
                "sequence": request.sequence,
                "status_code": None,
                "is_sse": None,
                "time_to_first_byte_ms": None,
                "max_inter_chunk_gap_ms": None,
                "chunk_count": 0,
                "complete": False,
            }
            if request.path == ROUTE_VALIDATION_PATH:
                self._validation_timings[request.sequence] = {
                    "sequence": request.sequence,
                    "events": [],
                }
            self._condition.notify_all()

        def trace(event: str, _info: dict[str, Any]) -> None:
            if event.endswith(_TIMED_HTTP_EVENTS):
                with self._condition:
                    self._validation_timings[request.sequence]["events"].append(
                        {
                            "name": event,
                            "elapsed_ms": round(
                                (time.monotonic_ns() - validation_started_ns) / 1_000_000
                            ),
                        }
                    )

        forwarded_headers = {
            name: value
            for name, value in handler.headers.items()
            if name.lower() not in _STRIPPED_HEADERS
        }
        stream_started = time.monotonic()
        last_chunk = None
        upstream_status = None
        upstream_request_id = None
        try:
            with self._client.stream(
                handler.command,
                f"{self.upstream}{handler.path}",
                headers=forwarded_headers,
                content=body,
                extensions={"trace": trace} if request.path == ROUTE_VALIDATION_PATH else None,
            ) as response:
                upstream_status = response.status_code
                upstream_request_id = safe_request_id(response.headers.raw)
                with self._condition:
                    timing = self._stream_timings[request.sequence]
                    timing["status_code"] = response.status_code
                    timing["is_sse"] = (
                        response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                        == "text/event-stream"
                    )
                if request.path == ROUTE_VALIDATION_PATH:
                    request_id = safe_request_id(response.headers.raw)
                    with self._condition:
                        self._validation_timings[request.sequence].update(
                            status_code=response.status_code, request_id=request_id
                        )
                rewrite = (
                    self.response_rewrites.get(request.path) if request.method == "GET" else None
                )
                # A rewrite reads the decoded body, so the upstream's encoding no longer applies.
                decoded = "content-encoding" if rewrite else None
                handler.send_response(response.status_code)
                for name, value in response.headers.items():
                    if name.lower() not in _STRIPPED_HEADERS and name.lower() != decoded:
                        handler.send_header(name, value)
                handler.end_headers()
                response_body = bytearray()
                connected = True
                for chunk in [rewrite(response.read())] if rewrite else response.iter_raw():
                    now = time.monotonic()
                    with self._condition:
                        timing["chunk_count"] += 1
                        if last_chunk is None:
                            timing["time_to_first_byte_ms"] = (now - stream_started) * 1000
                        else:
                            gap = (now - last_chunk) * 1000
                            timing["max_inter_chunk_gap_ms"] = max(
                                timing["max_inter_chunk_gap_ms"] or 0, gap
                            )
                    response_body.extend(chunk)
                    if connected:
                        try:
                            handler.wfile.write(chunk)
                            handler.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError):
                            connected = False
                    # Measure gaps from the end of the forward so a slow client reader is not
                    # reported as an upstream stall.
                    last_chunk = time.monotonic()
                with self._condition:
                    timing["complete"] = True
                    self._responses[request.sequence] = RecordedResponse(
                        status_code=response.status_code,
                        headers={
                            name.lower(): (
                                "<redacted>" if name.lower() in _SECRET_HEADERS else value
                            )
                            for name, value in response.headers.items()
                            if name.lower() != decoded
                        },
                        body=bytes(response_body),
                    )
                    self._condition.notify_all()
        except httpx.HTTPError as error:
            # Record the transport failure so a waiter sees the 502 the agent saw
            # instead of timing out for a response that can never arrive.
            with self._condition:
                if request.path == ROUTE_VALIDATION_PATH:
                    self._validation_timings[request.sequence]["transport_error"] = type(
                        error
                    ).__name__
                self._responses.setdefault(
                    request.sequence,
                    RecordedResponse(
                        status_code=502,
                        headers={},
                        body=f"upstream request failed: {type(error).__name__}: {error}".encode(),
                        transport_error=True,
                        upstream_status=upstream_status,
                        upstream_request_id=upstream_request_id,
                    ),
                )
                self._condition.notify_all()
            handler.send_error(502, "upstream request failed")


def _rate_limit_headers(response: RecordedResponse) -> dict[str, str]:
    return {
        name: value
        for name, value in response.headers.items()
        if name.lower() in {"retry-after", "x-request-id", "server"}
        or name.lower().startswith("x-ratelimit-")
    }


def _overload_details(response: RecordedResponse) -> dict:
    try:
        body = httpx.Response(
            response.status_code, headers=response.headers, content=response.body
        ).text
    except httpx.DecodingError:
        return {
            "status": response.status_code,
            "headers": _rate_limit_headers(response),
            "body": "<invalid response omitted>",
        }
    try:
        payload = json.loads(body)
    except ValueError:
        payload = None
    fields = {}
    if isinstance(payload, dict) and set(payload) & {"error", "error_code", "code"}:
        nested = payload.get("error")
        for source in (payload, nested if isinstance(nested, dict) else {}):
            for name in ("code", "error_code", "type", "param", "status"):
                value = source.get(name)
                if (
                    value is None
                    or type(value) is int
                    or (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", value))
                ):
                    if name in source:
                        fields["code" if name == "error_code" else name] = value
        if response.status_code == 400:
            message = payload.get("message")
            shape = "missing_or_other"
            if isinstance(message, str):
                try:
                    decoded = json.loads(message)
                    shape = "json_object" if isinstance(decoded, dict) else "json_other"
                    fields["nested_message_only"] = isinstance(decoded, dict) and set(decoded) == {
                        "message"
                    }
                except (ValueError, RecursionError):
                    shape = "text"
            elif isinstance(message, dict):
                shape = "object"
            fields["message_shape"] = shape
            fields["exact_block_binding_message"] = (
                message == "thinking.adaptive.block_binding: Extra inputs are not permitted"
            )
            fields["bad_request_keys"] = [
                key for key in ("code", "error_code") if payload.get(key) == "BAD_REQUEST"
            ]
            fields["validation_markers"] = [
                label
                for label, marker in (
                    ("block_binding", "block_binding"),
                    ("adaptive_block_binding_path", "thinking.adaptive.block_binding"),
                    ("extra_inputs_forbidden", "Extra inputs are not permitted"),
                )
                if marker in body
            ]
    body = json.dumps(fields) if fields else "<non-error response omitted>"
    return {"status": response.status_code, "headers": _rate_limit_headers(response), "body": body}


def _response_protocol(response: RecordedResponse | None) -> dict:
    result = {
        "status_code": response.status_code if response else None,
        "state": "pending" if response is None else "incomplete",
        "content_block_types": [],
        "stop_reasons": [],
    }
    if response is None:
        return result
    if response.status_code >= 400:
        result["state"] = "error"
        return result

    def observe(value, allowed, key):
        if not isinstance(value, str):
            raise ValueError
        label = value if value in allowed else "unknown"
        if label not in result[key]:
            result[key].append(label)

    def message(value):
        if not isinstance(value, dict) or value.get("type") != "message":
            raise ValueError
        blocks = value.get("content")
        if not isinstance(blocks, list):
            raise ValueError
        for block in blocks:
            if not isinstance(block, dict):
                raise ValueError
            observe(block.get("type"), _CONTENT_BLOCK_TYPES, "content_block_types")
        reason = value.get("stop_reason")
        if reason is not None:
            observe(reason, _STOP_REASONS, "stop_reasons")

    try:
        decoded = httpx.Response(
            response.status_code, headers=response.headers, content=response.body
        )
        media_type = decoded.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type != "text/event-stream":
            payload = decoded.json()
            if isinstance(payload, dict) and payload.get("type") == "error":
                result["state"] = "error"
            else:
                message(payload)
                if result["stop_reasons"]:
                    result["state"] = "complete"
        else:
            frames = (
                decoded.content.decode("utf-8")
                .replace("\r\n", "\n")
                .replace("\r", "\n")
                .split("\n\n")
            )
            tail = frames.pop()
            started = stopped = unknown = False
            for frame in frames:
                data = []
                event = None
                for line in frame.split("\n"):
                    field, _, value = line.partition(":")
                    value = value.removeprefix(" ")
                    if field == "data":
                        data.append(value)
                    elif field == "event":
                        event = value
                if not data:
                    continue
                payload = json.loads("\n".join(data))
                if not isinstance(payload, dict):
                    raise ValueError
                kind = payload.get("type")
                if not isinstance(kind, str) or (event is not None and event != kind):
                    raise ValueError
                if (kind == "message_start" and started) or (
                    kind
                    in {
                        "content_block_start",
                        "content_block_delta",
                        "content_block_stop",
                        "message_delta",
                        "message_stop",
                    }
                    and (not started or stopped)
                ):
                    raise ValueError
                if kind == "message_start":
                    message(payload.get("message"))
                    started = True
                elif kind == "content_block_start":
                    block = payload.get("content_block")
                    if not isinstance(block, dict):
                        raise ValueError
                    observe(block.get("type"), _CONTENT_BLOCK_TYPES, "content_block_types")
                elif kind == "message_delta":
                    delta = payload.get("delta")
                    if not isinstance(delta, dict):
                        raise ValueError
                    reason = delta.get("stop_reason")
                    if reason is not None:
                        observe(reason, _STOP_REASONS, "stop_reasons")
                elif kind == "message_stop":
                    stopped = True
                elif kind == "error":
                    result["state"] = "error"
                elif kind not in {"ping", "content_block_delta", "content_block_stop"}:
                    unknown = True
            if result["state"] != "error":
                if unknown:
                    result["state"] = "unknown"
                elif (
                    started
                    and stopped
                    and not any(
                        line == "data" or line.startswith("data:") for line in tail.split("\n")
                    )
                    and result["stop_reasons"]
                ):
                    result["state"] = "complete"
    except (httpx.DecodingError, UnicodeError):
        result["state"] = "decode_error"
    except (ValueError, RecursionError):
        result["state"] = "malformed"
    return result


@contextmanager
def record_claude_response_protocol(session, workspace: str) -> Iterator[TuiRequestRecorder]:
    recorder = TuiRequestRecorder(workspace)
    failure = None
    try:
        with recorder:
            yield recorder
    except BaseException as error:
        failure = error
        raise
    finally:
        recorder.record_evidence(session, failure)


def assert_served(recorder, request, model):
    """The request asked for `model` and got a non-empty HTTP 200, or a 429 it recovered from.

    A brief rate limit passes only when the agent itself resent the same request and that got
    the 200. An unretried or still-limited request fails, as does any other status.
    """
    assert request.payload["model"] == model, request.payload
    response = recorder.response_for(request, timeout=240)
    if response.status_code == 429:
        later = recorder.requests_after(request.sequence)
        if _served_native_retry(recorder, later, request) is not None:
            return
    diagnostic = _overload_details(response) if response.status_code != 200 else None
    assert response.status_code == 200, {
        "status": response.status_code,
        "model": request.payload["model"],
        "output_config": request.payload.get("output_config"),
        "thinking": request.payload.get("thinking"),
        "tool_choice": request.payload.get("tool_choice"),
        "tools": [
            {"name": tool.get("name"), "defer_loading": tool.get("defer_loading")}
            for tool in request.payload.get("tools", [])
        ],
        "response_headers": diagnostic["headers"]
        if diagnostic and response.status_code in _OVERLOAD_STATUSES
        else {},
        "response_body": diagnostic["body"] if diagnostic else "",
    }
    assert response.body, "Inference response was empty"


def _served_native_retry(recorder, later, request):
    """The one of the `later` requests that resent `request` and got a non-empty HTTP 200."""
    for candidate in later:
        if (
            candidate.method == request.method
            and candidate.path == request.path
            and candidate.payload == request.payload
        ):
            # A short wait covers a retry whose response is still being recorded; an abandoned
            # one must not hold up the original failure.
            response = recorder.recorded_response(candidate, timeout=10)
            if response and response.status_code == 200 and response.body:
                return candidate
    return None


def served_inference_request(recorder, requests, request, agent):
    """Require HTTP 200 or a verified native retry (429, Codex 5xx, Claude/Copilot compatibility)."""
    model = request.payload["model"]
    # Claude 2.1.290 may remove display, then safeguards after separate Bedrock
    # validation errors. Inspect recorded traffic only; never replay or edit it.
    # Each field may disappear once, and the full task/model/budget/effort must survive.
    for _ in range(3):
        payload = request.payload
        thinking = payload.get("thinking", {})
        thinking_type = thinking.get("type")
        response = recorder.response_for(request, timeout=240)
        if response.status_code == 429 or (agent == "codex" and 500 <= response.status_code < 600):
            # Agents resend the same request after a rate limit, and Codex also after a transient
            # gateway 5xx. Inspect recorded traffic only; an unretried or still-failing request
            # falls through to the assert.
            later = requests[requests.index(request) + 1 :]
            retry = _served_native_retry(recorder, later, request)
            if retry is not None:
                return retry
        error_message = None
        if agent in {"claude", "copilot"} and response.status_code == 400:
            try:
                error = httpx.Response(
                    response.status_code, headers=response.headers, content=response.body
                ).json()
                if isinstance(error, dict) and error.get("error_code") == "BAD_REQUEST":
                    if agent == "copilot" and isinstance(error.get("message"), str):
                        error_message = error["message"]
                    detail = json.loads(error.get("message", ""))
                    if isinstance(detail, dict) and set(detail) == {"message"}:
                        error_message = detail["message"]
            except (ValueError, TypeError):
                pass
        expected_retry = None
        if (
            agent == "claude"
            and thinking_type in {"adaptive", "enabled"}
            and thinking.get("display") == "updates"
            and error_message
            == f"thinking.{thinking_type}.display: Input should be 'summarized', 'omitted'"
        ):
            expected_retry = {
                **payload,
                "thinking": {key: value for key, value in thinking.items() if key != "display"},
            }
        elif (
            agent == "claude"
            and "safeguards" in payload
            and error_message == "safeguards: Extra inputs are not permitted"
        ):
            expected_retry = {key: value for key, value in payload.items() if key != "safeguards"}
        elif (
            agent == "copilot"
            and thinking_type == "adaptive"
            and thinking.get("block_binding") == {"prefix_mismatch_behavior": "drop_block"}
            and isinstance(error_message, str)
            and re.search(
                r"\bthinking\.adaptive\.block_binding(?:\s*:\s*|\s+)Extra inputs are not permitted\b",
                error_message,
            )
        ):
            # Copilot 1.0.91 removes this unsupported Bedrock field before retrying.
            expected_retry = {
                **payload,
                "thinking": {
                    key: value for key, value in thinking.items() if key != "block_binding"
                },
            }
        following = requests[requests.index(request) + 1 :] if response.status_code == 400 else ()
        # Parent and child traffic can interleave on the same endpoint.
        retry = next(
            (
                candidate
                for candidate in following
                if candidate.method == request.method
                and candidate.path == request.path
                and candidate.payload.get("system") == payload.get("system")
                and candidate.payload.get("metadata") == payload.get("metadata")
            ),
            None,
        )
        if expected_retry is None:
            try:
                assert_served(recorder, request, model)
            except AssertionError as error:
                if agent == "copilot" and response.status_code == 400:
                    summary = {"same_context_retry": retry is not None}
                    if retry is not None:
                        retry_thinking = retry.payload.get("thinking")
                        retry_thinking = retry_thinking if isinstance(retry_thinking, dict) else {}
                        without_binding = {
                            **payload,
                            "thinking": {k: v for k, v in thinking.items() if k != "block_binding"},
                        }
                        known_fields = (
                            "model",
                            "messages",
                            "system",
                            "metadata",
                            "tools",
                            "tool_choice",
                            "thinking",
                            "output_config",
                            "max_tokens",
                            "stream",
                            "temperature",
                        )
                        summary.update(
                            only_block_binding_removed="block_binding" in thinking
                            and retry.payload == without_binding,
                            changed_fields=[
                                key
                                for key in known_fields
                                if payload.get(key) != retry.payload.get(key)
                            ],
                            changed_thinking_fields=[
                                key
                                for key in ("type", "display", "block_binding", "budget_tokens")
                                if thinking.get(key) != retry_thinking.get(key)
                            ],
                            other_fields_changed={
                                k: v for k, v in payload.items() if k not in known_fields
                            }
                            != {k: v for k, v in retry.payload.items() if k not in known_fields},
                        )
                    error.add_note(f"Copilot compatibility evidence (values omitted): {summary}")
                raise
            return request
        assert retry is not None, f"{agent} compatibility rejection had no retry"
        assert retry.payload == expected_retry, (
            f"{agent} compatibility retry changed more than the rejected field",
            error_message,
            retry.payload,
        )
        request = retry
    raise AssertionError(f"{agent} compatibility retries did not reach a successful response")
