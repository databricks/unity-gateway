"""Bounded, content-free transport evidence for loopback validation tests."""

import json
import threading
import time
from contextlib import suppress

from ucode import databricks, metrics


class ValidationTrace:
    def __init__(self):
        self.started = time.monotonic()
        self.events = []
        self.lock = threading.Lock()
        self.post_json = databricks._http_post_json

    def record(self, attempt, event):
        with suppress(Exception), self.lock:
            if len(self.events) < 64:
                self.events.append(
                    (attempt, event, round((time.monotonic() - self.started) * 1000))
                )

    def post(self, *args, **kwargs):
        attempt = metrics.attempt_number(1)
        self.record(attempt, "probe_entered")
        original_trace = databricks._HTTP_TRACE.get()

        def trace(event, info):
            # Event names are selected explicitly; no URL, headers, payload or error text is stored.
            for name in (
                "transport.pooled",
                "transport.urllib",
                "connection.connect_tcp.started",
                "connection.connect_tcp.complete",
                "connection.connect_tcp.failed",
                "http11.send_request_headers.started",
                "http11.send_request_headers.complete",
                "http11.send_request_body.complete",
                "http11.receive_response_headers.started",
                "http11.receive_response_headers.complete",
                "http11.receive_response_headers.failed",
            ):
                if event == name:
                    self.record(attempt, name)
                    break
            if original_trace:
                original_trace(event, info)

        token = databricks._HTTP_TRACE.set(trace)
        try:
            return self.post_json(*args, **kwargs)
        finally:
            self.record(attempt, "probe_finished")
            databricks._HTTP_TRACE.reset(token)

    def diagnostics(self, validation_events):
        try:
            with self.lock:
                events = list(self.events)
            server_events = [
                (name, round((timestamp - self.started) * 1000))
                for name, timestamp in validation_events[:10]
                if name in {"request_received", "response_ended"}
            ]
            return json.dumps(
                {
                    "test": "retried_route_validation",
                    "clock": "milliseconds_since_fixture_start",
                    "events": events,
                    "server_events": server_events,
                    "unavailable": ["job_url", "request_id"],
                },
                sort_keys=True,
            )
        except Exception:
            return '{"diagnostics":"unavailable"}'
