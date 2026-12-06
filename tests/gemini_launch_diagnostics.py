"""Retain bounded native Gemini lifecycle metadata for CI launch failures."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import subprocess
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# Gemini buffers native events, and api_request precedes actual HTTP dispatch.
_EVENTS = {
    "gemini_cli.config",
    "gemini_cli.user_prompt",
    "gemini_cli.api_request",
    "gemini_cli.api_response",
    "gemini_cli.api_error",
}
_MAX_BYTES = 2_000_000
_MAX_EVENTS = 100


def _id(value):
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    return hashlib.sha256(value.encode()).hexdigest()


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.isoformat() if parsed.tzinfo else None
    except ValueError:
        return None


def _events(payload):
    """Discard all unapproved OTLP fields before retaining any records."""
    result = []
    for resource in payload.get("resourceLogs", []):
        for scope in resource.get("scopeLogs", []):
            for record in scope.get("logRecords", []):
                attrs = {
                    item["key"]: item["value"]
                    for item in record.get("attributes", [])
                    if item.get("key")
                    in {"event.name", "event.timestamp", "session.id", "prompt_id", "status_code"}
                }
                name = attrs.get("event.name", {}).get("stringValue")
                if name not in _EVENTS:
                    continue
                if len(result) == _MAX_EVENTS:
                    return result, True
                status_value = attrs.get("status_code", {})
                status = str(status_value.get("intValue", status_value.get("stringValue", "")))
                status = (
                    int(status)
                    if len(status) == 3
                    and status.isascii()
                    and status.isdigit()
                    and 100 <= int(status) <= 599
                    else None
                )
                result.append(
                    {
                        "event": name,
                        "timestamp": _timestamp(
                            attrs.get("event.timestamp", {}).get("stringValue")
                        ),
                        "session_id_sha256": _id(attrs.get("session.id", {}).get("stringValue")),
                        "prompt_id_sha256": _id(attrs.get("prompt_id", {}).get("stringValue")),
                        "status_code": status,
                    }
                )
    return result, False


def _read_body(handler):
    if handler.headers.get("Transfer-Encoding", "").lower() == "chunked":
        chunks = []
        length = 0
        while True:
            line = handler.rfile.readline(128)
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size < 0:
                raise ValueError("invalid chunk size")
            if size == 0:
                if handler.rfile.readline(128) != b"\r\n":
                    raise ValueError("unexpected trailer")
                return b"".join(chunks)
            length += size
            if length > _MAX_BYTES:
                raise ValueError("body too large")
            chunks.append(handler.rfile.read(size))
            if len(chunks[-1]) != size or handler.rfile.read(2) != b"\r\n":
                raise ValueError("incomplete chunk")
    length = int(handler.headers.get("Content-Length", "0"))
    if length < 0 or length > _MAX_BYTES:
        raise ValueError("body too large")
    body = handler.rfile.read(length)
    if len(body) != length:
        raise ValueError("incomplete body")
    return body


class _Collector(ThreadingHTTPServer):
    def __init__(self):
        self.token = secrets.token_urlsafe(24)
        self.events = []
        self.lock = threading.Lock()
        self.condition = threading.Condition(self.lock)
        self.inflight = 0
        self.received = False
        self.failed = False
        self.truncated = False
        super().__init__(("127.0.0.1", 0), _Handler)

    def process_request(self, request, client_address):
        with self.condition:
            self.inflight += 1
        try:
            super().process_request(request, client_address)
        except Exception:
            with self.condition:
                self.inflight -= 1
                self.condition.notify_all()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self.condition:
                self.inflight -= 1
                self.condition.notify_all()

    def handle_error(self, request, client_address):
        # Never print telemetry bodies or errors from the native exporter.
        self.failed = True


class _Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(2)

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path not in (
            f"/{self.server.token}/v1/logs",
            f"/{self.server.token}/v1/metrics",
            f"/{self.server.token}/v1/traces",
        ):
            self.send_error(404)
            return
        try:
            body = _read_body(self)
            if self.path.endswith("/v1/logs"):
                events, truncated = _events(json.loads(body))
                with self.server.lock:
                    remaining = max(0, _MAX_EVENTS - len(self.server.events))
                    self.server.events.extend(events[:remaining])
                    self.server.truncated |= truncated or len(events) > remaining
                    self.server.received = True
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")
        except Exception:
            self.server.failed = True
            self.send_error(400)


def _safe_env(env, name, pattern):
    value = env.get(name, "")
    return value if re.fullmatch(pattern, value) else None


def run_with_diagnostics(
    run, cmd, env, timeout, case_id, model, *, attempt=1, collector_factory=_Collector
):
    """Run once, capturing allowlisted metadata on an existing retry."""
    destination = env.get("UG_GEMINI_DIAGNOSTICS_DIR")
    if not destination or attempt < 2:
        return run(cmd, env=env, timeout=timeout)
    collector = None
    try:
        collector = collector_factory()
        thread = threading.Thread(
            target=collector.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )
        thread.start()
    except Exception:
        if collector is not None:
            collector.server_close()
        return run(cmd, env=env, timeout=timeout)

    native_env = {
        **env,
        "GEMINI_TELEMETRY_ENABLED": "true",
        "GEMINI_TELEMETRY_TARGET": "local",
        "GEMINI_TELEMETRY_OTLP_ENDPOINT": f"http://127.0.0.1:{collector.server_port}/{collector.token}",
        "GEMINI_TELEMETRY_OTLP_PROTOCOL": "http",
        "GEMINI_TELEMETRY_USE_COLLECTOR": "false",
        "GEMINI_TELEMETRY_USE_CLI_AUTH": "false",
        "GEMINI_TELEMETRY_LOG_PROMPTS": "false",
        "GEMINI_TELEMETRY_TRACES_ENABLED": "false",
        "NO_PROXY": env.get("NO_PROXY", env.get("no_proxy", "")) + ",127.0.0.1,localhost",
        "no_proxy": env.get("no_proxy", env.get("NO_PROXY", "")) + ",127.0.0.1,localhost",
    }
    native_env.pop("GEMINI_TELEMETRY_OUTFILE", None)
    started = datetime.now(UTC).isoformat()
    outcome = "error"
    returncode = None
    try:
        result = run(cmd, env=native_env, timeout=timeout)
        outcome = "exited"
        returncode = result.returncode
        return result
    except subprocess.TimeoutExpired:
        outcome = "timeout"
        raise
    finally:
        ended = datetime.now(UTC).isoformat()
        try:
            collector.shutdown()
            collector.server_close()
            with collector.condition:
                drained = collector.condition.wait_for(lambda: not collector.inflight, timeout=1)
                events = collector.events.copy()
                received = collector.received
                truncated = collector.truncated
            info = {
                "case_id": case_id if re.fullmatch(r"[0-9a-f]{24}", case_id or "") else None,
                "model": model if re.fullmatch(r"system\.ai\.[a-z0-9-]{1,80}", model) else None,
                "run_id": _safe_env(env, "GITHUB_RUN_ID", r"[0-9]{1,24}"),
                "run_attempt": _safe_env(env, "GITHUB_RUN_ATTEMPT", r"[0-9]{1,8}"),
                "test_attempt": attempt,
                "job": _safe_env(env, "GITHUB_JOB", r"[A-Za-z0-9_-]{1,100}"),
                "sha": _safe_env(env, "GITHUB_SHA", r"[0-9a-f]{40}"),
                "gemini_version": _safe_env(env, "UG_GEMINI_CI_VERSION", r"[0-9]+\.[0-9]+\.[0-9]+"),
                "python_version": sys.version.split()[0],
                "invocation_started": started,
                "invocation_ended": ended,
                "outcome": outcome,
                "returncode": returncode,
                "timeout_seconds": timeout,
                "unavailable": ["child_pid", "request_id", "trace_id", "first_response"],
                "native_capture": "received" if received else "unavailable",
                "collector_error": collector.failed,
                "collector_drained": drained,
                "events_truncated": truncated,
                "native_events": events,
            }
            if info["case_id"]:
                directory = Path(destination)
                directory.mkdir(parents=True, exist_ok=True)
                (directory / f"{info['case_id']}.json").write_text(
                    json.dumps(info), encoding="utf-8"
                )
        except Exception:
            # Diagnostics are best-effort and must not replace the test result.
            print("Gemini launch diagnostics unavailable", file=sys.stderr)
