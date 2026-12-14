"""Client telemetry contracts, using the real OTel SDK and protobuf encoder."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest
from opentelemetry.sdk.metrics.export import AggregationTemporality

from tests.conftest import metric_observations as observations
from ucode import databricks, metrics, workspace
from ucode.metrics import exporter
from ucode.metrics.exporter import start_exporter

HOST = "https://dbc-test.cloud.databricks.com"


def test_bounds_buffer_and_drops_oldest(metrics_recorder):
    for n in range(1500):
        metrics.record("http_request_duration_ms", n, api_operation="models_list")
    assert len(metrics_recorder.pending) == 1000
    assert metrics_recorder.pending[0][2] == 500
    assert metrics_recorder.pending[-1][2] == 1499


def test_concurrent_observations_keep_individual_labels(metrics_recorder):
    def emit(i):
        with metrics.measure("databricks_token_fetch_duration_ms", token_source="cli"):
            metrics.annotate(in_process_cache_hit=bool(i % 2))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(emit, range(50)))
    labels = [
        attrs for _, attrs in observations(metrics_recorder, "databricks_token_fetch_duration_ms")
    ]
    assert len(labels) == 50
    assert sum(attrs["in_process_cache_hit"] for attrs in labels) == 25


def test_awaited_duration_override_replaces_the_measured_duration(metrics_recorder):
    with metrics.measure("databricks_token_fetch_duration_ms", token_source="cli"):
        metrics.record_awaited_duration("databricks_token_fetch_duration_ms", 4321)
    [(value, attrs)] = observations(metrics_recorder, "databricks_token_fetch_duration_ms")
    assert value == 4321
    assert attrs["token_source"] == "cli"
    assert "awaited_duration_ms" not in attrs


def test_awaited_duration_targets_the_named_measurement_when_nested(metrics_recorder):
    with metrics.measure("databricks_token_fetch_duration_ms", token_source="cli"):
        with metrics.measure("http_request_duration_ms", api_operation="models_list"):
            metrics.record_awaited_duration("databricks_token_fetch_duration_ms", 4321)

    # The inner http measurement keeps its own wall time; the named token-fetch
    # measurement gets the awaited duration.
    [(inner_ms, inner_attrs)] = observations(metrics_recorder, "http_request_duration_ms")
    assert inner_ms < 4321
    assert "awaited_duration_ms" not in inner_attrs
    [(outer_ms, outer_attrs)] = observations(metrics_recorder, "databricks_token_fetch_duration_ms")
    assert outer_ms == 4321
    assert "awaited_duration_ms" not in outer_attrs


def test_workspace_handoffs_do_not_mix_tokens_or_selected_ids(metrics_recorder, monkeypatch):
    shared = "https://shared.cloud.databricks.com"
    workspace.activate(shared, "111")
    metrics.bind(shared, "first-token")
    with metrics.measure("ug_usage_duration_ms", workspace=shared):
        workspace.activate(shared, "222")
        metrics.bind(shared, "second-token")
    metrics.record("ug_usage_duration_ms", 4)
    try:
        rows = list(metrics_recorder.pending)
        assert rows[0][0] == f"{shared}?w=111"
        assert rows[1][0] == f"{shared}?w=222"
        assert metrics_recorder.credentials[f"{shared}?w=111"] == (
            "first-token",
            {"X-Databricks-Org-Id": "111", "X-Databricks-Workspace-Id": "111"},
        )
        assert metrics_recorder.credentials[f"{shared}?w=222"][0] == "second-token"
    finally:
        workspace.activate(None, None)


def test_no_credentials_means_no_upload_or_login(monkeypatch):
    upload = Mock(side_effect=AssertionError("unbound telemetry must not upload"))
    login = Mock(side_effect=AssertionError("telemetry must not acquire credentials"))
    monkeypatch.setattr(exporter, "export_batch", upload)
    monkeypatch.setattr(databricks, "get_databricks_token", login)
    message = {"observations": [[None, "dependency_setup_duration_ms", 12, {}]]}
    exporter.ExportBuffer().run(io.BytesIO(json.dumps(message).encode() + b"\n"))
    upload.assert_not_called()
    login.assert_not_called()


def test_startup_includes_login_and_stops_once_at_handoff(metrics_recorder, monkeypatch):
    ticks = iter([12.0, 12.0])
    metrics_recorder.started = 2.0
    monkeypatch.setattr(metrics.time, "perf_counter", lambda: next(ticks))
    monkeypatch.setattr(metrics_recorder, "start_periodic", lambda: None)
    metrics.start_agent("claude", preflight_skipped=True, first_time_setup=True)
    metrics.mark_login()
    captured = []
    monkeypatch.setattr(
        metrics_recorder, "flush", lambda: captured.extend(list(metrics_recorder.pending))
    )
    metrics.agent_handoff()
    metrics.agent_handoff()
    startup = [row for row in captured if row[1] == "ug_startup_duration_ms"]
    assert len(startup) == 1
    assert startup[0][2] == 10000
    assert startup[0][3]["interactive_login"] is True
    assert startup[0][3]["preflight_skipped"] is True
    assert metrics_recorder.phase == "agent_session"


def test_failed_startup_is_flushed_with_its_duration(metrics_recorder, monkeypatch):
    metrics.start_agent("codex")
    metrics.failure("databricks_token_fetch", RuntimeError("credential failed"))
    captured = []
    monkeypatch.setattr(
        metrics_recorder, "flush", lambda: captured.extend(list(metrics_recorder.pending))
    )
    metrics.finish()
    assert sum(row[1] == "ug_startup_duration_ms" for row in captured) == 1
    errors = [row[3] for row in captured if row[1] == "ug_cli_error"]
    assert errors[0]["phase"] == "startup"
    assert errors[0]["operation"] == "databricks_token_fetch"


def test_exporter_labels_observations_buffered_before_the_launcher_is_known():
    buffer = exporter.ExportBuffer()
    buffer.receive(
        {
            "workspace": HOST,
            "credentials": {HOST: ("fake-token", {})},
            "observations": [[HOST, "dependency_setup_duration_ms", 12, {}]],
        }
    )
    buffer.receive({"context": {"command": "claude", "launcher": "omni"}})
    # Same context again, so only the incoming observation can pick the label up.
    buffer.receive(
        {
            "context": {"command": "claude", "launcher": "omni"},
            "observations": [[HOST, "ug_cli_error", 1, {}]],
        }
    )
    [batch] = buffer.drain()
    assert batch["observations"] == [
        ("dependency_setup_duration_ms", 12, {"command": "claude", "launcher": "omni"}),
        ("ug_cli_error", 1, {"launcher": "omni"}),
    ]


def test_periodic_export_uses_60_seconds_and_stops(monkeypatch):
    buffer = exporter.ExportBuffer()
    buffer.receive(
        {
            "workspace": HOST,
            "credentials": {HOST: ("fake-token", {})},
            "observations": [[HOST, "ug_usage_duration_ms", 12, {}]],
        }
    )
    uploaded = []
    waits = []
    real_wait = buffer.wake.wait
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb", buffering=0) as reader, os.fdopen(write_fd, "wb") as writer:

        def upload(batch):
            uploaded.append((batch, buffer.closed.is_set(), writer.closed))
            writer.close()

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 1:
                # Expire the interval while stdin remains open, without sleeping a minute.
                assert not buffer.closed.is_set()
                assert not buffer.wake.is_set()
                return False
            assert real_wait(2), "exporter did not stop after EOF"
            return True

        monkeypatch.setattr(exporter, "export_batch", upload)
        monkeypatch.setattr(buffer.wake, "wait", wait)
        try:
            buffer.run(reader)
        finally:
            writer.close()
            assert buffer.closed.wait(2), "stdin reader did not stop"
    assert waits == [60, 60]
    assert len(uploaded) == 1
    batch, reader_closed, writer_closed = uploaded[0]
    assert not reader_closed and not writer_closed
    assert batch["observations"] == [("ug_usage_duration_ms", 12, {})]


@pytest.fixture
def reporter_pipe():
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    child = Mock(stdin=os.fdopen(write_fd, "wb", buffering=0))
    child.poll.return_value = None
    with os.fdopen(read_fd, "rb", buffering=0) as reader:
        try:
            yield child, reader
        finally:
            child.stdin.close()


def test_reporter_replacement_closes_pipe_under_lock_but_spawns_outside(
    metrics_recorder, reporter_pipe, monkeypatch
):
    runtime = metrics_recorder
    closed_under_lock = []
    spawned_under_lock = []

    class RetiredPipe(io.BytesIO):
        def close(self):
            closed_under_lock.append(runtime.lock.locked())
            super().close()

    runtime.reporter = Mock(stdin=RetiredPipe())
    runtime.reporter.poll.return_value = 0
    child, _ = reporter_pipe

    def spawn():
        spawned_under_lock.append(runtime.lock.locked())
        runtime.stop.set()
        return child

    monkeypatch.setattr(exporter, "start_exporter", spawn)
    runtime._export_loop()
    assert closed_under_lock == [True]
    assert spawned_under_lock == [False]
    assert runtime.reporter is child
    assert child.stdin.closed


def fill_pipe(child):
    while True:
        try:
            os.write(child.stdin.fileno(), b"x" * 4096)
        except BlockingIOError:
            return


def test_busy_reporter_keeps_queue_bounded_without_more_children(metrics_recorder, reporter_pipe):
    child, _ = reporter_pipe
    fill_pipe(child)
    metrics_recorder.reporter = child
    for n in range(1100):
        metrics.record("proxy_response_bytes", n)
    metrics.flush()
    exporter.start_exporter.assert_not_called()
    assert len(metrics_recorder.pending) == 1000


@pytest.mark.parametrize("busy", ["pipe", "lock"])
def test_shutdown_drops_tail_without_waiting_for_busy_export(metrics_recorder, reporter_pipe, busy):
    child, _ = reporter_pipe
    fill_pipe(child)
    metrics_recorder.reporter = child
    metrics.record("ug_usage_duration_ms", 12)
    if busy == "lock":
        metrics_recorder.lock.acquire()
    finished = threading.Event()

    def shutdown():
        metrics.finish()
        finished.set()

    worker = threading.Thread(target=shutdown, daemon=True)
    worker.start()
    try:
        assert finished.wait(2), "shutdown waited for the busy exporter"
        assert metrics._runtime is None
        assert metrics_recorder.stop.is_set()
        exporter.start_exporter.assert_not_called()
        child.wait.assert_not_called()
    finally:
        if busy == "lock":
            metrics_recorder.lock.release()
        worker.join(timeout=2)


def test_shutdown_failure_preserves_command_exception(metrics_recorder, monkeypatch):
    metrics.start_agent("codex")
    original = RuntimeError("command failed")
    # Fault the clock and upload boundaries, not the cleanup method under test.
    monkeypatch.setattr(metrics.time, "perf_counter", Mock(side_effect=OSError("clock failed")))
    monkeypatch.setattr(exporter, "start_exporter", Mock(side_effect=OSError("spawn failed")))

    with pytest.raises(RuntimeError) as raised:
        try:
            raise original
        finally:
            metrics.finish()

    assert raised.value is original
    assert metrics._runtime is None
    assert metrics_recorder.stop.is_set()


def test_export_failure_does_not_change_command_result(metrics_recorder, monkeypatch):
    metrics.bind(HOST, "not-a-real-token")
    metrics.record("ug_usage_duration_ms", 10)
    attempted = threading.Event()

    def fail_upload(*_):
        attempted.set()
        raise OSError("full")

    monkeypatch.setattr(exporter, "start_exporter", fail_upload)
    metrics.flush()
    assert attempted.wait(2)
    assert observations(metrics_recorder, "ug_usage_duration_ms")[0][0] == 10


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OSError("connection reset at /oauth/token"), "network_error"),
        ("network unavailable during login", "network_error"),
        (TimeoutError("/oauth/token timed out"), "timeout"),
        (PermissionError("token file"), "permission_denied"),
        (RuntimeError("HTTP 401 while fetching token"), "http_401"),
        (RuntimeError("HTTP 503 during login"), "http_503"),
        (RuntimeError("invalid token"), "authentication_failed"),
    ],
)
def test_error_classification_preserves_failure_cause(metrics_recorder, error, expected):
    metrics.failure("databricks_token_fetch", error)
    assert observations(metrics_recorder, "ug_cli_error")[0][1]["error_code"] == expected


def test_error_reporting_failure_preserves_original_exception(metrics_recorder):
    class UnprintableError(RuntimeError):
        def __str__(self):
            raise ValueError("error formatting failed")

    original = UnprintableError()
    calls = []

    @metrics.timed("ug_usage_duration_ms")
    def command():
        calls.append("called")
        raise original

    with pytest.raises(UnprintableError) as raised:
        command()
    assert raised.value is original
    assert calls == ["called"]


def test_error_reporting_failure_preserves_returned_result(metrics_recorder):
    class UnprintableReason(str):
        def __str__(self):
            raise ValueError("error formatting failed")

    result = ([], UnprintableReason("fetch failed"))
    calls = []

    @metrics.timed("coding_agent_config_fetch_duration_ms", reason_result=True)
    def fetch():
        calls.append("called")
        return result

    assert fetch() is result
    assert calls == ["called"]


def test_error_reporting_survives_concurrent_shutdown(metrics_recorder):
    entered = threading.Event()
    resume = threading.Event()
    failures = []

    class PausedReason(str):
        def __str__(self):
            entered.set()
            assert resume.wait(2), "shutdown did not release error reporting"
            return super().__str__()

    def report():
        try:
            with metrics.measure("ug_usage_duration_ms"):
                metrics.failure("ug_usage", PausedReason("fetch failed"))
        except Exception as error:
            failures.append(error)

    worker = threading.Thread(target=report, daemon=True)
    worker.start()
    try:
        assert entered.wait(2)
        metrics.finish()
    finally:
        resume.set()
        worker.join(timeout=2)

    assert not worker.is_alive()
    assert not failures
    assert metrics._runtime is None


def test_final_error_is_not_duplicated_when_wrapped(metrics_recorder):
    @metrics.timed("databricks_token_fetch_duration_ms")
    def fetch():
        raise TimeoutError("https://private.example/secret?token=secret")

    try:
        fetch()
    except TimeoutError as exc:
        try:
            raise RuntimeError("wrapped secret") from exc
        except RuntimeError as outer:
            metrics.failure("command", outer)
    errors = observations(metrics_recorder, "ug_cli_error")
    assert len(errors) == 1
    assert errors[0][1]["error_code"] == "timeout"
    assert "secret" not in json.dumps(list(metrics_recorder.pending))


@pytest.mark.parametrize("phase", ["startup", "command", "agent_session"])
def test_errors_cover_every_phase_with_recovery_labels(metrics_recorder, phase):
    metrics_recorder.phase = phase
    metrics.failure("skills_refresh", "HTTP 503 private response", continued_with_fallback=True)
    value, attrs = observations(metrics_recorder, "ug_cli_error")[0]
    assert value == 1
    assert attrs["phase"] == phase
    assert attrs["error_code"] == "http_503"
    assert attrs["continued_with_fallback"] is True


def test_recovered_function_records_returned_error(metrics_recorder):
    @metrics.timed(
        "coding_agent_config_fetch_duration_ms", reason_result=True, continued_with_fallback=True
    )
    def load():
        return [], "HTTP 403 details that must not be logged"

    assert load()[0] == []
    value, attrs = observations(metrics_recorder, "ug_cli_error")[0]
    assert value == 1
    assert attrs["continued_with_fallback"]


def metric_data(data):
    return {
        metric.name: metric
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def test_sdk_aggregates_histograms_and_delta_counters_without_empty_metrics():
    result = exporter.aggregate(
        [
            ("ug_usage_duration_ms", 10, {"command": "usage", "show_all": False}),
            ("ug_usage_duration_ms", 30, {"command": "usage", "show_all": False}),
            (
                "ug_cli_error",
                1,
                {"phase": "command", "operation": "ug_usage", "error_code": "timeout"},
            ),
            (
                "ug_cli_error",
                1,
                {"phase": "command", "operation": "ug_usage", "error_code": "timeout"},
            ),
        ]
    )
    data = metric_data(result)
    assert set(data) == {"ug_usage_duration_ms", "ug_cli_error"}
    hist = data["ug_usage_duration_ms"].data
    assert hist.aggregation_temporality == AggregationTemporality.DELTA
    point = hist.data_points[0]
    assert (point.count, point.sum, point.min, point.max) == (2, 40, 10, 30)
    assert sum(point.bucket_counts) == 2
    assert len(point.bucket_counts) == len(point.explicit_bounds) + 1
    assert data["ug_cli_error"].data.data_points[0].value == 2
    assert data["ug_cli_error"].data.is_monotonic
    resource = result.resource_metrics[0].resource.attributes
    assert {"ug_version", "os", "arch"} <= set(resource)


def test_sdk_preserves_individual_labels_and_excludes_unknown_attributes():
    result = exporter.aggregate(
        [
            ("ug_usage_duration_ms", 10, {"show_all": False, "prompt": "private"}),
            ("ug_usage_duration_ms", 30, {"show_all": True, "api_operation": "https://private"}),
        ]
    )
    points = metric_data(result)["ug_usage_duration_ms"].data.data_points
    assert {p.attributes["show_all"] for p in points} == {False, True}
    assert all(set(p.attributes) == {"show_all"} for p in points)


def test_standard_exporter_wire_format_and_workspace_headers(monkeypatch):
    import requests

    sent = []

    def send(_session, prepared, **kwargs):
        sent.append((prepared, kwargs, _session.trust_env))
        response = requests.Response()
        response.status_code = 200
        response._content = b""
        return response

    # Intercept after preparation so real Requests authentication runs without network access.
    monkeypatch.setattr(requests.Session, "send", send)
    netrc_lookup = Mock(side_effect=AssertionError("telemetry must use its bound bearer"))
    monkeypatch.setattr(requests.sessions, "get_netrc_auth", netrc_lookup)
    exporter.export_batch(
        {
            "workspace": HOST + "?w=111",
            "token": "fake-token",
            "headers": {"X-Databricks-Workspace-Id": "111"},
            "observations": [("ug_usage_duration_ms", 10, {"show_all": False})],
        }
    )
    assert len(sent) == 1
    prepared, kwargs, trust_env = sent[0]
    headers = prepared.headers
    assert headers["Content-Type"] == "application/x-protobuf"
    assert headers["Authorization"] == "Bearer fake-token"
    assert headers["X-Databricks-Workspace-Id"] == "111"
    assert prepared.url == HOST + "/api/2.0/ai-gateway/ug-cli/otel/v1/metrics"
    assert trust_env is True
    netrc_lookup.assert_not_called()
    assert kwargs["allow_redirects"] is False
    request = ExportMetricsServiceRequest.FromString(prepared.body)
    metric = request.resource_metrics[0].scope_metrics[0].metrics[0]
    assert metric.name == "ug_usage_duration_ms"
    assert metric.histogram.aggregation_temporality == 1  # OTLP DELTA
    assert metric.histogram.data_points[0].count == 1


def test_exporter_stops_after_disabled_endpoint(monkeypatch):
    import requests

    calls = []

    def post(_session, url, **kwargs):
        calls.append(url)
        response = requests.Response()
        response.status_code = 404
        response._content = b""
        return response

    monkeypatch.setattr(requests.Session, "post", post)
    exporter.export_batch(
        {
            "workspace": HOST,
            "token": "fake",
            "headers": {},
            "observations": [("ug_usage_duration_ms", n, {}) for n in range(250)],
        }
    )
    assert len(calls) == 1


def test_recording_does_not_import_sdk_or_http_client(monkeypatch):
    monkeypatch.setenv("UG_ENABLE_METRICS_EXPORT", "1")
    code = "from ucode import metrics; metrics.begin('usage'); metrics.record('ug_usage_duration_ms', 1); import sys; print('opentelemetry.sdk' in sys.modules); print('requests' in sys.modules)"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "False\nFalse\n"


def test_subagent_trigger_is_scoped(metrics_recorder):
    assert metrics.routing_trigger() == "first_prompt"
    with metrics.subagent_routing():
        assert metrics.routing_trigger() == "subagent"
    assert metrics.routing_trigger() == "first_prompt"


def test_detached_handoff_keeps_token_off_argv_and_does_not_wait(
    metrics_recorder, monkeypatch, reporter_pipe
):
    from ucode.os_compatibility import subprocess_cross_os

    child, reader = reporter_pipe
    # Popen returns a blocking pipe; start_exporter must make it nonblocking.
    os.set_blocking(child.stdin.fileno(), True)
    spawn = Mock(return_value=child)
    monkeypatch.setattr(subprocess_cross_os, "popen", spawn)
    # Exercise the actual process setup, with only OS process creation substituted.
    returned = start_exporter()
    assert returned is child
    assert not os.get_blocking(child.stdin.fileno())
    metrics_recorder.reporter = child
    metrics_recorder.bind(HOST, "fake-workspace-token")
    metrics_recorder.record("ug_usage_duration_ms", 10, HOST, {"command": "usage"})
    metrics_recorder.close()
    child.wait.assert_not_called()
    child.communicate.assert_not_called()
    args, kwargs = spawn.call_args
    assert "fake-workspace-token" not in str(args)
    assert "env" not in kwargs
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs.get("start_new_session") or kwargs.get("creationflags")
    buffer = exporter.ExportBuffer()
    buffer.read(reader)
    batch = buffer.drain()[0]
    assert batch["token"] == "fake-workspace-token"
    assert batch["observations"] == [("ug_usage_duration_ms", 10, {"command": "usage"})]


@pytest.mark.parametrize("value", ["0", "false", "invalid"])
def test_export_disabled_creates_no_buffer_thread_or_uploader(monkeypatch, value):
    monkeypatch.setattr(metrics, "_runtime", None)
    monkeypatch.setenv("UG_ENABLE_METRICS_EXPORT", value)
    thread = Mock()
    upload = Mock()
    monkeypatch.setattr(metrics.threading, "Thread", thread)
    monkeypatch.setattr(exporter, "start_exporter", upload)

    metrics.begin("claude")
    metrics.start_agent("claude")
    metrics.bind(HOST, "fake-token")
    metrics.record("ug_startup_duration_ms", 1)
    metrics.start_periodic()
    metrics.agent_handoff()
    metrics.finish()

    assert metrics._runtime is None
    thread.assert_not_called()
    upload.assert_not_called()


@pytest.mark.parametrize("value", [None, "1", "true"])
def test_export_enabled_collects_and_hands_off_metrics(monkeypatch, reporter_pipe, value):
    monkeypatch.setattr(metrics, "_runtime", None)
    if value is None:
        monkeypatch.delenv("UG_ENABLE_METRICS_EXPORT", raising=False)
    else:
        monkeypatch.setenv("UG_ENABLE_METRICS_EXPORT", value)
    child, reader = reporter_pipe
    spawn = Mock(return_value=child)
    monkeypatch.setattr(exporter, "start_exporter", spawn)
    metrics.begin("usage")
    runtime = metrics._runtime
    try:
        deadline = time.monotonic() + 2
        while runtime.reporter is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert runtime.reporter is child
        # Synchronize only the test with startup; contention drops are covered separately.
        with runtime.lock:
            pass
        metrics.bind(HOST, "fake-token")
        metrics.record("ug_usage_duration_ms", 12)
        deadline = time.monotonic() + 2
        while runtime.pending and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not runtime.pending
    finally:
        metrics.finish()
        runtime.thread.join(timeout=2)
    spawn.assert_called_once_with()
    buffer = exporter.ExportBuffer()
    buffer.read(reader)
    assert buffer.drain() == [
        {
            "workspace": HOST,
            "token": "fake-token",
            "headers": {},
            "observations": [("ug_usage_duration_ms", 12, {"command": "usage"})],
        }
    ]


def test_collection_uses_ug_flag_independently_of_global_otel_setting(monkeypatch):
    monkeypatch.setattr(metrics, "_runtime", None)
    monkeypatch.setenv("UG_ENABLE_METRICS_EXPORT", "1")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    upload = Mock(return_value=None)
    monkeypatch.setattr(exporter, "start_exporter", upload)
    metrics.begin("usage")
    runtime = metrics._runtime
    try:
        metrics.record("ug_usage_duration_ms", 12)
        assert len(metrics._runtime.pending) == 1
    finally:
        metrics.finish()
        runtime.thread.join(timeout=2)


def test_interactive_dependency_prompt_is_visible_through_nested_installer(metrics_recorder):
    with metrics.measure("dependency_setup_duration_ms", interactive_wait=False):
        with metrics.measure("dependency_install_duration_ms", dependency="codex"):
            metrics.mark_interactive_wait()
    assert observations(metrics_recorder, "dependency_setup_duration_ms")[0][1]["interactive_wait"]


def test_partial_pipe_writes_preserve_complete_batches(
    metrics_recorder, reporter_pipe, monkeypatch
):
    child, reader = reporter_pipe
    for n in range(1000):
        metrics.record("ug_usage_duration_ms", n)
    metrics_recorder.reporter = child
    metrics.bind(HOST, "fake-token")
    assert metrics_recorder.unsent, "batch should exceed the OS pipe capacity"

    progress = threading.Condition()
    bytes_read = 0
    frames_received = 0

    class ProgressReader(io.RawIOBase):
        def readable(self):
            return True

        def readinto(self, target):
            nonlocal bytes_read
            count = reader.readinto(target)
            with progress:
                bytes_read += count
                progress.notify_all()
            return count

    class CountingBuffer(exporter.ExportBuffer):
        def receive(self, message):
            nonlocal frames_received
            super().receive(message)
            with progress:
                frames_received += 1
                progress.notify_all()

    buffer = CountingBuffer()
    buffered_reader = io.BufferedReader(ProgressReader())

    def receive():
        try:
            buffer.read(buffered_reader)
        finally:
            with progress:
                progress.notify_all()

    def diagnostics():
        return f"bytes remaining={len(metrics_recorder.unsent)}, frames received={frames_received}"

    # Keep the test's producer in control of writes; worker behavior has separate coverage.
    monkeypatch.setattr(metrics_recorder, "start_periodic", lambda: None)
    receiver = threading.Thread(target=receive, daemon=True)
    receiver.start()
    try:
        deadline = time.monotonic() + 30
        seen_bytes = 0
        with progress:
            while metrics_recorder.unsent:
                remaining = deadline - time.monotonic()
                assert remaining > 0, diagnostics()
                ready = progress.wait_for(
                    lambda seen=seen_bytes: bytes_read > seen or buffer.closed.is_set(),
                    timeout=min(5, remaining),
                )
                assert ready and not buffer.closed.is_set(), diagnostics()
                seen_bytes = bytes_read
                metrics.flush()
            remaining = deadline - time.monotonic()
            assert remaining > 0, diagnostics()
            ready = progress.wait_for(
                lambda: frames_received > 0 or buffer.closed.is_set(), timeout=min(5, remaining)
            )
            assert ready and frames_received > 0, diagnostics()
    finally:
        metrics.finish()
        receiver.join(timeout=2)
        if not receiver.is_alive():
            buffered_reader.close()
    assert not receiver.is_alive(), diagnostics()
    batch = buffer.drain()[0]
    assert batch["token"] == "fake-token"
    assert [row[1] for row in batch["observations"]] == list(range(1000))


def test_final_network_failure_clears_previous_http_status(metrics_recorder):
    with metrics.measure(metrics.CODING_AGENT_CONFIG_FETCH_DURATION_MS):
        metrics.annotate(http_status_code=503)
        metrics.annotate(http_status_code=None)
    [(_, labels)] = observations(metrics_recorder, metrics.CODING_AGENT_CONFIG_FETCH_DURATION_MS)
    assert "http_status_code" not in labels


def test_resolve_endpoint_reports_its_own_operation():
    resolve = (
        "https://ws/api/ai-gateway/v2/coding-agent-configs:resolveCodingAgentConfig?principal=a"
    )
    listing = "https://ws/api/ai-gateway/v2/coding-agent-configs"
    assert metrics.api_operation(resolve) == metrics.CODING_AGENT_CONFIG_RESOLVE_OPERATION
    assert metrics.api_operation(listing) == "coding_agent_config_fetch"


def test_resolve_duration_is_a_known_metric(metrics_recorder):
    with metrics.measure(metrics.CODING_AGENT_CONFIG_RESOLVE_DURATION_MS):
        pass
    [(_, labels)] = observations(metrics_recorder, metrics.CODING_AGENT_CONFIG_RESOLVE_DURATION_MS)
    assert labels["command"] == "claude"


@pytest.mark.parametrize("interactive", [False, True])
@pytest.mark.parametrize("handoff", [False, True])
def test_prompt_labels_startup_and_enclosing_configuration(
    metrics_recorder, monkeypatch, interactive, handoff
):
    from ucode import ui

    monkeypatch.setattr(ui.sys.stdin, "isatty", lambda: interactive)
    monkeypatch.setattr(ui.console, "input", lambda *_args: "answer")
    monkeypatch.setattr(metrics_recorder, "start_periodic", lambda: None)
    metrics.start_agent("claude")
    with metrics.measure(metrics.AGENT_CONFIGURATION_DURATION_MS, interactive_wait=False):
        with metrics.measure(metrics.DEPENDENCY_SETUP_DURATION_MS, interactive_wait=False):
            assert ui.prompt_for_text("Value") == "answer"
    assert (
        observations(metrics_recorder, metrics.AGENT_CONFIGURATION_DURATION_MS)[0][1][
            "interactive_wait"
        ]
        is interactive
    )
    assert (
        observations(metrics_recorder, metrics.DEPENDENCY_SETUP_DURATION_MS)[0][1][
            "interactive_wait"
        ]
        is interactive
    )
    if handoff:
        metrics.agent_handoff()
    else:
        metrics.finish()
    [(_, startup_labels)] = observations(metrics_recorder, metrics.UG_STARTUP_DURATION_MS)
    assert startup_labels["interactive_wait"] is interactive


@pytest.mark.parametrize(
    "terminal,root,dry_run,expected",
    [
        (True, False, False, True),
        (False, False, False, False),
        (True, True, False, False),
        (True, False, True, False),
    ],
)
def test_privileged_command_marks_possible_password_wait(
    metrics_recorder, monkeypatch, terminal, root, dry_run, expected
):
    from ucode import managed_files

    monkeypatch.setattr(managed_files, "_running_as_root", lambda: root)
    monkeypatch.setattr(managed_files, "_sudo_may_prompt", lambda: terminal)
    monkeypatch.setattr(managed_files, "is_dry_run", lambda: dry_run)
    metrics.start_agent("claude")
    with metrics.measure(metrics.AGENT_CONFIGURATION_DURATION_MS, interactive_wait=False):
        managed_files._sudo_command("true")
    assert (
        observations(metrics_recorder, metrics.AGENT_CONFIGURATION_DURATION_MS)[0][1][
            "interactive_wait"
        ]
        is expected
    )


@pytest.mark.parametrize(
    ("args", "ug_headers", "launch_mode", "launcher"),
    [
        (["--header", "Databricks-Custom-Client-Surfaces: a,isaac"], None, " OMNI ", "omni"),
        (["--header", "Databricks-Custom-Client-Surfaces: isaac"], None, None, "isaac"),
        ([], "databricks-custom-client-surfaces: a,Isaac", "omni", "omni"),
        ([], None, "omni", "ug"),
    ],
)
def test_startup_labels_who_launched_ug(
    metrics_recorder, monkeypatch, args, ug_headers, launch_mode, launcher
):
    from typer.testing import CliRunner

    from ucode.cli import app

    monkeypatch.setenv("UG_HEADERS", ug_headers or "")
    monkeypatch.setenv("ISAAC_LAUNCH_MODE", launch_mode or "")
    # Recorded before the callback learns the launcher, like `cli_import_duration_ms` at import.
    metrics.record("dependency_setup_duration_ms", 1)
    # `--help` still runs ug's own callback, which sets the label, without launching anything.
    result = CliRunner().invoke(app, [*args, "status", "--help"])
    assert result.exit_code == 0, result.output
    # Read the recorded observations, which only keep allowlisted labels.
    monkeypatch.setattr(metrics_recorder, "start_periodic", lambda: None)
    monkeypatch.setattr(metrics_recorder, "flush", lambda: None)
    metrics.start_agent("claude")
    metrics.agent_handoff()
    [(_, startup)] = observations(metrics_recorder, "ug_startup_duration_ms")
    [(_, earlier)] = observations(metrics_recorder, "dependency_setup_duration_ms")
    assert startup["launcher"] == earlier["launcher"] == launcher


def test_invalid_header_launch_still_labels_the_failed_startup(metrics_recorder, monkeypatch):
    from typer.testing import CliRunner

    from ucode.cli import app

    monkeypatch.setenv("UG_HEADERS", "")
    monkeypatch.setenv("ISAAC_LAUNCH_MODE", "")
    result = CliRunner().invoke(
        app,
        [
            "--header",
            "Databricks-Custom-Client-Surfaces: isaac",
            "--header",
            "bad header",
            "status",
        ],
    )
    assert result.exit_code == 1
    assert metrics_recorder.common["launcher"] == "isaac"
