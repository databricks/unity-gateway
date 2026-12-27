"""Detached, bounded metric buffer; flush on a timer, agent handoff, or parent exit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections import defaultdict, deque
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import urlsplit, urlunsplit

from ucode import tls
from ucode.metrics import EXPORT_INTERVAL_SECONDS, MAX_HANDOFF_BYTES, MAX_OBSERVATIONS

if TYPE_CHECKING:
    from opentelemetry.sdk.metrics.export import MetricsData

_ARCLET_REGION_FILE = Path("/etc/arclet/region")
_METRIC_PROXY_DIR = Path("/etc/metric_proxy")
INGEST_PATH = "/api/2.0/ai-gateway/ug-cli/otel/v1/metrics"
EXPORT_TIMEOUT_SECONDS = 5
MAX_POINTS_PER_REQUEST = 100
DURATION_BOUNDS = (
    1,
    5,
    10,
    25,
    50,
    100,
    250,
    500,
    1000,
    2500,
    5000,
    10000,
    30000,
    60000,
    120000,
    300000,
    600000,
    3600000,
)
BYTE_BOUNDS = (256, 1024, 4096, 16384, 65536, 262144, 1048576, 4194304, 16777216)


def _test_diagnostic(event: str, **values: int | bool) -> None:
    directory = os.environ.get("UG_TEST_METRICS_DIAGNOSTICS")
    if not directory:
        return
    with suppress(OSError):
        path = os.path.join(directory, f"exporter-{os.getpid()}.jsonl")
        with open(path, "a", encoding="utf-8") as output:
            output.write(
                json.dumps({"event": event, "monotonic_ns": time.monotonic_ns(), **values}) + "\n"
            )


def start_exporter():
    from ucode.os_compatibility import subprocess_cross_os

    options: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if sys.platform == "win32"
        else {"start_new_session": True}
    )
    reporter = subprocess_cross_os.popen(
        [sys.executable, "-P", "-m", "ucode.metrics.exporter"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=False,
        bufsize=0,
        **options,
    )
    assert reporter.stdin is not None
    try:
        # Unbuffered, nonblocking writes cannot hold up a command, even if the child stalls.
        os.set_blocking(reporter.stdin.fileno(), False)
    except Exception:
        reporter.stdin.close()
        raise
    return reporter


class ExportBuffer:
    def __init__(self):
        self.pending: deque = deque(maxlen=MAX_OBSERVATIONS)
        self.credentials: dict = {}
        self.workspace: str | None = None
        self.context: dict = {}
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.closed = threading.Event()

    def receive(self, message: dict) -> None:
        diagnostics_enabled = bool(os.environ.get("UG_TEST_METRICS_DIAGNOSTICS"))
        with self.lock:
            if "credentials" in message:
                self.credentials = message["credentials"]
            if self.workspace is None and message.get("workspace"):
                self.workspace = message["workspace"]
                self.pending = deque(
                    ((w or self.workspace, n, v, a) for w, n, v, a in self.pending),
                    maxlen=MAX_OBSERVATIONS,
                )
            context = message.get("context", {})
            if context != self.context:
                for _, _, _, attrs in self.pending:
                    if "command" in context:
                        attrs["command"] = context["command"]
                    if "agent" in context and attrs.get("agent") in (None, "unknown"):
                        attrs["agent"] = context["agent"]
                self.context = context
            for workspace, name, value, labels in message.get("observations", []):
                self.pending.append((workspace or self.workspace, name, value, labels))
            if diagnostics_enabled:
                pending_count = len(self.pending)
                credential_count = len(self.credentials)
        if diagnostics_enabled:
            _test_diagnostic(
                "frame",
                pending=pending_count,
                credentials=credential_count,
                flush=bool(message.get("flush")),
            )
        if message.get("flush"):
            self.wake.set()

    def read(self, stream: BinaryIO) -> None:
        _test_diagnostic("reader-ready")
        try:
            while line := stream.readline(MAX_HANDOFF_BYTES + 1):
                if len(line) > MAX_HANDOFF_BYTES or not line.endswith(b"\n"):
                    _test_diagnostic("invalid-frame")
                    break
                self.receive(json.loads(line))
            else:
                _test_diagnostic("eof")
        except Exception:
            _test_diagnostic("read-error")
            return
        finally:
            _test_diagnostic("closed")
            self.closed.set()
            self.wake.set()

    def drain(self) -> list[dict]:
        grouped: dict[str, list] = defaultdict(list)
        with self.lock:
            unbound: deque = deque(maxlen=MAX_OBSERVATIONS)
            for workspace, name, value, labels in self.pending:
                if workspace in self.credentials:
                    grouped[workspace].append((name, value, labels))
                else:
                    unbound.append((workspace, name, value, labels))
            self.pending = unbound
            pending_count = len(unbound)
            batches = [
                {
                    "workspace": workspace,
                    "token": self.credentials[workspace][0],
                    "headers": self.credentials[workspace][1],
                    "observations": points,
                }
                for workspace, points in grouped.items()
            ]
        _test_diagnostic(
            "drain", batches=len(batches), pending=pending_count, closed=self.closed.is_set()
        )
        return batches

    def run(self, stream: BinaryIO) -> None:
        # Keep draining the pipe while SDK initialization or an HTTP upload is in progress.
        threading.Thread(target=self.read, args=(stream,), daemon=True).start()
        while True:
            self.wake.wait(EXPORT_INTERVAL_SECONDS)
            self.wake.clear()
            closed = self.closed.is_set()
            batches = self.drain()
            for batch in batches:
                try:
                    export_batch(batch)
                except Exception:
                    _test_diagnostic("export-error")
            if closed:
                return


def _read_host_metadata(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def _client_region() -> str | None:
    region = _read_host_metadata(_ARCLET_REGION_FILE)
    if not region and _read_host_metadata(_METRIC_PROXY_DIR / "env") == "arca":
        region = _read_host_metadata(_METRIC_PROXY_DIR / "region")
    return f"aws-{region}" if region else None


def aggregate(observations: list) -> MetricsData | None:
    import platform

    from opentelemetry.metrics import Counter as ApiCounter
    from opentelemetry.metrics import Histogram as ApiHistogram
    from opentelemetry.sdk.metrics import Counter, Histogram, MeterProvider
    from opentelemetry.sdk.metrics.export import AggregationTemporality, InMemoryMetricReader
    from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
    from opentelemetry.sdk.resources import Resource

    from ucode.metrics import COUNTER_METRICS, METRICS, PROXY_RESPONSE_BYTES, _labels
    from ucode.telemetry import normalize_arch, normalize_os, ug_version

    resource_attributes = {
        "ug_version": ug_version(),
        "os": normalize_os(sys.platform),
        "arch": normalize_arch(platform.machine()),
    }
    if region := _client_region():
        resource_attributes["client_region"] = region
    reader = InMemoryMetricReader(
        preferred_temporality={
            Counter: AggregationTemporality.DELTA,
            Histogram: AggregationTemporality.DELTA,
        }
    )
    provider = MeterProvider(
        metric_readers=[reader],
        shutdown_on_exit=False,
        resource=Resource(resource_attributes),
        views=[
            View(
                instrument_type=Histogram,
                instrument_name="*_duration_ms",
                aggregation=ExplicitBucketHistogramAggregation(DURATION_BOUNDS),
            ),
            View(
                instrument_name=PROXY_RESPONSE_BYTES,
                aggregation=ExplicitBucketHistogramAggregation(BYTE_BOUNDS),
            ),
        ],
    )
    try:
        meter = provider.get_meter("unity-gateway.cli")
        instruments: dict[str, ApiCounter | ApiHistogram] = {}
        for name, value, labels in observations:
            if name not in METRICS:
                continue
            if name not in instruments:
                instruments[name] = (
                    meter.create_counter(name, unit="1")
                    if name in COUNTER_METRICS
                    else meter.create_histogram(
                        name, unit="By" if name == PROXY_RESPONSE_BYTES else "ms"
                    )
                )
            instrument = instruments[name]
            if isinstance(instrument, ApiCounter):
                instrument.add(int(value), _labels(labels))
            else:
                instrument.record(value, _labels(labels))
        return reader.get_metrics_data()
    finally:
        provider.shutdown()


def export_batch(batch: dict) -> None:
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
    from opentelemetry.sdk.metrics import Counter, Histogram
    from opentelemetry.sdk.metrics.export import AggregationTemporality, MetricExportResult
    from requests import PreparedRequest, Session
    from requests.auth import AuthBase

    parsed = urlsplit(batch["workspace"])
    if parsed.scheme != "https" or not parsed.netloc:
        return
    endpoint = urlunsplit((parsed.scheme, parsed.netloc, INGEST_PATH, "", ""))

    class NoRedirectSession(Session):
        def post(self, url, *args, **kwargs):
            # A telemetry redirect must never forward a workspace bearer to another host.
            kwargs["allow_redirects"] = False
            return super().post(url, *args, **kwargs)

    class WorkspaceBearerAuth(AuthBase):
        def __call__(self, r: PreparedRequest) -> PreparedRequest:
            r.headers["Authorization"] = f"Bearer {batch['token']}"
            return r

    session = NoRedirectSession()
    # Explicit auth prevents Requests from replacing the workspace bearer via .netrc.
    session.auth = WorkspaceBearerAuth()
    _test_diagnostic("sdk-ready")
    exporter = OTLPMetricExporter(
        endpoint=endpoint,
        timeout=EXPORT_TIMEOUT_SECONDS,
        session=session,
        headers=batch["headers"],
        preferred_temporality={
            Counter: AggregationTemporality.DELTA,
            Histogram: AggregationTemporality.DELTA,
        },
    )
    try:
        observations = batch["observations"]
        for start in range(0, len(observations), MAX_POINTS_PER_REQUEST):
            _test_diagnostic("aggregate-start")
            data = aggregate(observations[start : start + MAX_POINTS_PER_REQUEST])
            _test_diagnostic("aggregate-done", has_data=data is not None)
            if data is not None:
                _test_diagnostic("http-start")
                success = exporter.export(data) == MetricExportResult.SUCCESS
                _test_diagnostic("http-done", success=success)
                if not success:
                    break
    finally:
        exporter.shutdown()


def main() -> None:
    _test_diagnostic("started")
    with suppress(Exception):
        tls.apply()
        _test_diagnostic("tls-ready")
        ExportBuffer().run(sys.stdin.buffer)


if __name__ == "__main__":
    main()
