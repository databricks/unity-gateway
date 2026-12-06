"""Gemini launch telemetry is bounded, private and preserves process outcomes."""

import http.client
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from tests import gemini_launch_diagnostics
from tests.gemini_launch_diagnostics import _events, run_with_diagnostics

CASE = "1234567890abcdef12345678"
MODEL = "system.ai.gemini-4-carbon"


def _run(cmd, *, env, timeout):
    return subprocess.run(cmd, env=env, timeout=timeout, capture_output=True, text=True)


def test_timeout_retains_correlated_events_without_payloads(tmp_path):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path / "artifacts")}
    env["GITHUB_RUN_ID"] = "123"
    env["GITHUB_RUN_ATTEMPT"] = "2"
    script = """
import json, os, time, urllib.request

def record(**attrs):
    return {"attributes": [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]}
records = [
    record(**{"event.name": "gemini_cli.config", "event.timestamp": "2026-12-05T10:00:00Z", "session.id": "session-secret"}),
    record(**{"event.name": "gemini_cli.api_request", "event.timestamp": "2026-12-05T10:00:01Z", "session.id": "session-secret", "prompt_id": "prompt-secret", "request_text": "raw prompt secret"}),
    record(**{"event.name": "ignored", "error.message": "raw error secret"}),
]
payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": records}]}]}
req = urllib.request.Request(os.environ['GEMINI_TELEMETRY_OTLP_ENDPOINT'] + '/v1/logs', data=json.dumps(payload).encode(), headers={'Content-Type':'application/json'})
with urllib.request.urlopen(req, timeout=2): pass
time.sleep(30)
"""
    with pytest.raises(subprocess.TimeoutExpired):
        run_with_diagnostics(_run, [sys.executable, "-c", script], env, 5, CASE, MODEL, attempt=2)
    artifact = tmp_path / "artifacts" / f"{CASE}.json"
    text = artifact.read_text()
    data = json.loads(text)
    assert data["outcome"] == "timeout"
    assert data["case_id"] == CASE and data["model"] == MODEL
    assert data["run_id"] == "123" and data["run_attempt"] == "2"
    assert data["native_capture"] == "received"
    assert data["collector_drained"] is True
    assert data["native_events"][0]["timestamp"] == "2026-12-05T10:00:00+00:00"
    assert [event["event"] for event in data["native_events"]] == [
        "gemini_cli.config",
        "gemini_cli.api_request",
    ]
    assert (
        data["native_events"][0]["session_id_sha256"]
        == data["native_events"][1]["session_id_sha256"]
    )
    assert data["native_events"][1]["prompt_id_sha256"]
    assert data["unavailable"] == ["child_pid", "request_id", "trace_id", "first_response"]
    for secret in ("session-secret", "prompt-secret", "raw prompt secret", "raw error secret"):
        assert secret not in text


def test_completed_process_and_missing_export_are_reported(tmp_path):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path)}
    result = run_with_diagnostics(
        _run,
        [sys.executable, "-c", "raise SystemExit(7)"],
        env,
        10,
        CASE,
        MODEL,
        attempt=2,
    )
    assert result.returncode == 7
    data = json.loads((tmp_path / f"{CASE}.json").read_text())
    assert data["outcome"] == "exited" and data["returncode"] == 7
    assert data["native_capture"] == "unavailable" and data["native_events"] == []


def test_diagnostics_disabled_preserves_environment():
    env = {"EXISTING": "value"}
    seen = []

    def run(cmd, *, env, timeout):
        seen.append((cmd, env, timeout))
        return "result"

    assert run_with_diagnostics(run, ["cmd"], env, 3, CASE, MODEL, attempt=2) == "result"
    assert seen == [(["cmd"], env, 3)]


def test_first_attempt_keeps_original_environment(tmp_path):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path)}
    env["EXISTING"] = "value"
    calls = []

    def run(cmd, *, env, timeout):
        calls.append((cmd, env, timeout))
        return "result"

    assert run_with_diagnostics(run, ["cmd"], env, 3, CASE, MODEL, attempt=1) == "result"
    assert calls == [(["cmd"], env, 3)]
    assert not (tmp_path / f"{CASE}.json").exists()


@pytest.mark.parametrize(
    "exclusions",
    [
        {},
        {"NO_PROXY": "upper.example"},
        {"no_proxy": "lower.example"},
        # Windows aliases environment keys by case.
        {
            "NO_PROXY": "upper.example",
            "no_proxy": "upper.example" if os.name == "nt" else "lower.example",
        },
    ],
)
def test_retry_excludes_loopback_from_both_proxy_environment_variants(tmp_path, exclusions):
    env = {key: value for key, value in os.environ.items() if key not in ("NO_PROXY", "no_proxy")}
    env.update(exclusions)
    env["UG_GEMINI_DIAGNOSTICS_DIR"] = str(tmp_path)
    result = run_with_diagnostics(
        _run,
        [
            sys.executable,
            "-c",
            "import json, os; print(json.dumps({k: os.environ[k] for k in ('NO_PROXY', 'no_proxy')}))",
        ],
        env,
        5,
        CASE,
        MODEL,
        attempt=2,
    )
    assert result.returncode == 0, result.stderr
    actual = json.loads(result.stdout)
    for key, other in (("NO_PROXY", "no_proxy"), ("no_proxy", "NO_PROXY")):
        assert (
            actual[key] == exclusions.get(key, exclusions.get(other, "")) + ",127.0.0.1,localhost"
        )
        assert env.get(key) == exclusions.get(key)


def test_real_pytest_retry_enables_only_the_second_attempt(tmp_path):
    script = tmp_path / "test_retry.py"
    script.write_text(
        """import os, subprocess
from tests.gemini_launch_diagnostics import run_with_diagnostics

def test_retry(request):
    attempt = getattr(request.node, "execution_count", 1)
    def run(cmd, *, env, timeout):
        assert ("GEMINI_TELEMETRY_OTLP_ENDPOINT" in env) == (attempt > 1)
        if attempt == 1:
            raise AssertionError("first attempt")
        return subprocess.CompletedProcess(cmd, 0)
    run_with_diagnostics(run, ["cmd"], dict(os.environ), 1, "1234567890abcdef12345678", "system.ai.gemini-4-carbon", attempt=attempt)
"""
    )
    env = {
        **os.environ,
        "PYTEST_ADDOPTS": "",
        "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path / "artifacts"),
    }
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", os.devnull, str(script), "--reruns", "1", "-q"],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout and "1 rerun" in result.stdout
    artifact = json.loads((tmp_path / "artifacts" / f"{CASE}.json").read_text())
    assert artifact["test_attempt"] == 2


def test_artifact_write_failure_does_not_replace_timeout(tmp_path):
    destination = tmp_path / "not-a-directory"
    destination.write_text("x")
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(destination)}

    def timeout(cmd, *, env, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    with pytest.raises(subprocess.TimeoutExpired):
        run_with_diagnostics(timeout, ["cmd"], env, 1, CASE, MODEL, attempt=2)


def test_negative_chunk_size_is_rejected_before_reading_a_body():
    class Reader(io.BytesIO):
        def read(self, size=-1):
            pytest.fail("negative chunk must not trigger a body read")

    handler = SimpleNamespace(headers={"Transfer-Encoding": "chunked"}, rfile=Reader(b"-1\r\n"))
    with pytest.raises(ValueError):
        gemini_launch_diagnostics._read_body(handler)


def test_native_events_are_bounded_and_ignored_payloads_are_discarded():
    event = {
        "attributes": [
            {"key": "event.name", "value": {"stringValue": "gemini_cli.api_request"}},
            {"key": "request_text", "value": {"stringValue": "secret"}},
        ]
    }
    for count in (99, 100, 101):
        payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [event] * count}]}]}
        events, truncated = _events(payload)
        assert len(events) == min(count, 100)
        assert truncated is (count > 100)
        assert "secret" not in json.dumps(events)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"intValue": "200"}, 200),
        ({"stringValue": "503"}, 503),
        ({"intValue": "600"}, None),
        ({"stringValue": "secret"}, None),
    ],
)
def test_status_metadata_accepts_only_http_codes(value, expected):
    event = {
        "attributes": [
            {"key": "event.name", "value": {"stringValue": "gemini_cli.api_error"}},
            {"key": "status_code", "value": value},
        ]
    }
    events, _ = _events({"resourceLogs": [{"scopeLogs": [{"logRecords": [event]}]}]})
    assert events[0]["status_code"] == expected


def test_timestamp_requires_timezone():
    assert (
        gemini_launch_diagnostics._timestamp("2026-12-05T10:00:00Z") == "2026-12-05T10:00:00+00:00"
    )
    assert gemini_launch_diagnostics._timestamp("2026-12-05T10:00:00") is None


@pytest.mark.parametrize("extra", [0, 1])
def test_truncation_across_native_batches(tmp_path, extra):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path)}
    event = {"attributes": [{"key": "event.name", "value": {"stringValue": "gemini_cli.config"}}]}

    def run(cmd, *, env, timeout):
        endpoint = urlsplit(env["GEMINI_TELEMETRY_OTLP_ENDPOINT"])
        for count in (100, extra):
            if not count:
                continue
            payload = {"resourceLogs": [{"scopeLogs": [{"logRecords": [event] * count}]}]}
            connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=2)
            connection.request("POST", endpoint.path + "/v1/logs", json.dumps(payload))
            assert connection.getresponse().status == 200
            connection.close()
        return subprocess.CompletedProcess(cmd, 0)

    run_with_diagnostics(run, ["cmd"], env, 3, CASE, MODEL, attempt=2)
    artifact = json.loads((tmp_path / f"{CASE}.json").read_text())
    assert len(artifact["native_events"]) == 100
    assert artifact["events_truncated"] is bool(extra)


def test_collector_closes_incomplete_headers(tmp_path):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path)}

    def run(cmd, *, env, timeout):
        endpoint = urlsplit(env["GEMINI_TELEMETRY_OTLP_ENDPOINT"])
        with socket.create_connection((endpoint.hostname, endpoint.port), timeout=8) as connection:
            connection.sendall(b"POST / HTTP/1.1\r\nHost:")
            try:
                assert connection.recv(1) == b""
            except ConnectionResetError:
                pass
        return subprocess.CompletedProcess(cmd, 0)

    run_with_diagnostics(run, ["cmd"], env, 3, CASE, MODEL, attempt=2)


def test_inflight_export_at_process_exit(tmp_path):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path)}
    connections = []
    entered = threading.Event()
    release = threading.Event()

    class PausedCollector(gemini_launch_diagnostics._Collector):
        def process_request_thread(self, request, client_address):
            entered.set()
            # Delay handler setup so its socket timeout cannot race child startup.
            release.wait(10)
            super().process_request_thread(request, client_address)

    def run(cmd, *, env, timeout):
        endpoint = urlsplit(env["GEMINI_TELEMETRY_OTLP_ENDPOINT"])
        connection = socket.create_connection((endpoint.hostname, endpoint.port), timeout=8)
        connections.append(connection)
        connection.sendall(
            f"POST {endpoint.path}/v1/logs HTTP/1.1\r\nHost: localhost\r\n"
            "Content-Length: 100\r\n\r\n{".encode()
        )
        assert entered.wait(5)
        return _run(cmd, env=env, timeout=timeout)

    started = time.monotonic()
    try:
        result = run_with_diagnostics(
            run,
            [sys.executable, "-c", "raise SystemExit(7)"],
            env,
            5,
            CASE,
            MODEL,
            attempt=2,
            collector_factory=PausedCollector,
        )
        assert result.returncode == 7
        assert time.monotonic() - started < 5
        artifact = json.loads((tmp_path / f"{CASE}.json").read_text())
        assert artifact["outcome"] == "exited" and artifact["returncode"] == 7
        assert artifact["collector_drained"] is False
        assert artifact["native_events"] == []
        release.set()
        # The socket inactivity timeout eventually finishes the outstanding handler.
        response = http.client.HTTPResponse(connections[0])
        response.begin()
        assert response.status == 400
        response.read()
        response.close()
        assert connections[0].recv(1) == b""
    finally:
        release.set()
        for connection in connections:
            connection.close()


@pytest.mark.parametrize("invalid", ["wrong-token", "oversized-fixed", "oversized-chunked"])
def test_collector_rejects_untrusted_input(tmp_path, invalid):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path)}

    def run(cmd, *, env, timeout):
        endpoint = urlsplit(env["GEMINI_TELEMETRY_OTLP_ENDPOINT"])
        connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=2)
        path = "/wrong-token/v1/logs" if invalid == "wrong-token" else endpoint.path + "/v1/logs"
        connection.putrequest("POST", path)
        if invalid == "oversized-chunked":
            connection.putheader("Transfer-Encoding", "chunked")
        else:
            size = gemini_launch_diagnostics._MAX_BYTES + 1 if invalid == "oversized-fixed" else 0
            connection.putheader("Content-Length", str(size))
        connection.endheaders()
        if invalid == "oversized-chunked":
            connection.send(f"{gemini_launch_diagnostics._MAX_BYTES + 1:x}\r\n".encode())
        response = connection.getresponse()
        assert response.status == (404 if invalid == "wrong-token" else 400)
        response.read()
        connection.close()
        return subprocess.CompletedProcess(cmd, 0)

    run_with_diagnostics(run, ["cmd"], env, 3, CASE, MODEL, attempt=2)
    artifact = json.loads((tmp_path / f"{CASE}.json").read_text())
    assert artifact["native_capture"] == "unavailable" and artifact["native_events"] == []


def test_collector_error_does_not_hide_received_events(tmp_path):
    env = {**os.environ, "UG_GEMINI_DIAGNOSTICS_DIR": str(tmp_path)}
    event = {"attributes": [{"key": "event.name", "value": {"stringValue": "gemini_cli.config"}}]}

    def run(cmd, *, env, timeout):
        endpoint = urlsplit(env["GEMINI_TELEMETRY_OTLP_ENDPOINT"])
        good = json.dumps({"resourceLogs": [{"scopeLogs": [{"logRecords": [event]}]}]})
        for body, status in (("invalid-json", 400), (good, 200)):
            connection = http.client.HTTPConnection(endpoint.hostname, endpoint.port, timeout=2)
            connection.request("POST", endpoint.path + "/v1/logs", body)
            assert connection.getresponse().status == status
            connection.close()
        return subprocess.CompletedProcess(cmd, 0)

    run_with_diagnostics(run, ["cmd"], env, 3, CASE, MODEL, attempt=2)
    artifact = json.loads((tmp_path / f"{CASE}.json").read_text())
    assert artifact["native_capture"] == "received"
    assert artifact["collector_error"] is True
    assert len(artifact["native_events"]) == 1
