"""Bounded, content-free server evidence for loopback validation tests."""

import json
import threading
import time
from contextlib import suppress
from http.server import ThreadingHTTPServer


class ValidationTraceServer(ThreadingHTTPServer):
    def __init__(self, address, handler):
        self.started = time.monotonic()
        self.validation_events = []
        self.dropped_events = 0
        self.event_lock = threading.Lock()
        super().__init__(address, handler)

    def record(self, event):
        with suppress(Exception), self.event_lock:
            if event in {
                "connection_accepted_unclassified",
                "headers_received",
                "request_received",
                "response_ended",
            }:
                if len(self.validation_events) < 64:
                    self.validation_events.append((event, time.monotonic()))
                else:
                    self.dropped_events += 1

    def get_request(self):
        request, address = super().get_request()
        self.record("connection_accepted_unclassified")
        return request, address

    def diagnostics(self):
        try:
            with self.event_lock:
                events = list(self.validation_events)
                dropped = self.dropped_events
            return json.dumps(
                {
                    "clock": "milliseconds_since_server_start",
                    "dropped_events": dropped,
                    "server_events": [
                        (name, round((timestamp - self.started) * 1000))
                        for name, timestamp in events
                    ],
                    "unavailable": ["job_url", "request_id", "client_probe_events"],
                },
                sort_keys=True,
            )
        except Exception:
            return '{"diagnostics":"unavailable"}'
