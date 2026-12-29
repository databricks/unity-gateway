import gzip
import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

import tests.e2e_cuj.helpers.tui_request_recorder as recorder_module
from tests.e2e_cuj.helpers.tui_request_recorder import (
    RecordedRequest,
    RecordedResponse,
    TuiRequestRecorder,
)
from tests.integration.utils import request_recorder
from tests.integration.utils.harness import UserSession
from ucode.smart_routing import route_validation

_MESSAGES_PATH = "/ai-gateway/anthropic/v1/messages"
_PRIVATE = "PRIVATE-prompt-tool-name-argument-model-header-error"


@pytest.fixture
def recorder():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = json.dumps({"result": "ok"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("x-request-id", "test-request-id")
            self.send_header("request-id", "secondary-request-id")
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        with TuiRequestRecorder(endpoint) as recorder:
            yield recorder
        server.shutdown()
        thread.join()


def assert_request(request: RecordedRequest):
    assert request.payload["task"]["prompt"] == "hello"


def assert_response(response: RecordedResponse):
    assert response.status_code == 200
    assert response.payload["result"] == "ok"


def test_route_diagnostics_include_every_recorded_prompt_without_disclosing_it(recorder):
    path = "/ai-gateway/routing/v1/routes:select"
    prompts = ["first private prompt", "second private prompt"]
    for prompt in prompts:
        httpx.post(f"{recorder.url}{path}", json={"task": {"prompt": prompt}})
    evidence = recorder.route_select_diagnostics()
    assert len(evidence) == 2
    for item, prompt in zip(evidence, prompts, strict=True):
        assert item["prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
        assert item["prompt_length"] == len(prompt)
        assert item["status"] == 200
        assert item["response_request_id"] == "test-request-id"
        assert item["timestamp"]
        assert prompt not in json.dumps(item)


def test_chat_tool_diagnostics_follow_forwarded_requests_without_disclosing_content(recorder):
    path = "/ai-gateway/mlflow/v1/chat/completions"
    value = "secret-fixture-value"
    model = "example-model"
    httpx.post(f"{recorder.url}{path}", json={"model": model, "messages": []})
    checkpoint = recorder.checkpoint()
    for messages in (
        [{"role": "user", "content": value}],
        [{"role": "tool", "content": value}],
        [{"role": "tool", "content": "different"}],
        [{"role": "tool", "content": [{"text": value}]}],
    ):
        httpx.post(f"{recorder.url}{path}", json={"model": model, "messages": messages})
    httpx.post(f"{recorder.url}{path}", json={"model": "another-model", "messages": []})
    httpx.post(f"{recorder.url}{path}", content=b"not json")
    httpx.post(f"{recorder.url}/unrelated", json={"model": model})

    evidence = recorder.chat_tool_diagnostics(checkpoint, model, value)
    assert [item["fixture_in_tool_result"] for item in evidence] == [
        False,
        True,
        False,
        None,
        False,
        None,
    ]
    assert [item["tool_messages"] for item in evidence] == [0, 1, 1, 1, 0, None]
    assert [item["requested_model_matches"] for item in evidence] == [
        True,
        True,
        True,
        True,
        False,
        None,
    ]
    assert all(
        item["status"] == 200 and item["response_request_id"] == "test-request-id"
        for item in evidence
    )
    assert all(item["timestamp"] for item in evidence)
    assert value not in json.dumps(evidence)
    assert "different" not in json.dumps(evidence)


def test_chat_tool_diagnostics_wait_for_an_inflight_response():
    release = threading.Event()
    path = "/ai-gateway/mlflow/v1/chat/completions"
    response = (200, {"x-request-id": "delayed-response"}, b"")
    with _protocol_upstream([response], release) as upstream, ThreadPoolExecutor() as executor:
        with request_recorder.TuiRequestRecorder(upstream) as proxy:
            sent = executor.submit(
                httpx.post, proxy.url + path, json={"model": "model", "messages": []}
            )
            proxy.expect_request(path=path, timeout=5)
            timer = threading.Timer(0.2, release.set)
            timer.start()
            try:
                evidence = proxy.chat_tool_diagnostics(0, "model", "value", response_wait=10)
            finally:
                release.set()
                timer.join()
            assert sent.result(timeout=5).status_code == 200
            assert evidence[0]["status"] == 200
            assert evidence[0]["response_request_id"] == "delayed-response"
            assert evidence[0]["transport_error"] is False


@pytest.mark.parametrize("transport_failure", [False, True])
def test_chat_tool_diagnostics_distinguish_upstream_and_transport_502(transport_failure):
    path = "/ai-gateway/mlflow/v1/chat/completions"
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        upstream = (
            nullcontext(f"http://127.0.0.1:{unavailable.getsockname()[1]}")
            if transport_failure
            else _protocol_upstream([(502, {}, b"upstream error")])
        )
        with upstream as endpoint, request_recorder.TuiRequestRecorder(endpoint) as proxy:
            response = httpx.post(proxy.url + path, json={"model": "model", "messages": []})
            evidence = proxy.chat_tool_diagnostics(0, "model", "value")

    assert response.status_code == 502
    assert evidence[0]["status"] == 502
    assert evidence[0]["transport_error"] is transport_failure


def test_chat_tool_diagnostics_preserve_headers_after_truncated_response():
    path = "/ai-gateway/mlflow/v1/chat/completions"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Length", "1000000")
            self.send_header("x-request-id", "upstream-header-id")
            self.end_headers()
            self.wfile.write(b"partial")
            self.close_connection = True

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with request_recorder.TuiRequestRecorder(
                f"http://127.0.0.1:{server.server_port}"
            ) as proxy:
                with httpx.stream(
                    "POST", proxy.url + path, json={"model": "model", "messages": []}, timeout=10
                ) as response:
                    assert response.status_code in (200, 502)
                evidence = proxy.chat_tool_diagnostics(0, "model", "value", response_wait=10)
        finally:
            server.shutdown()
            thread.join()

    assert evidence[0]["transport_error"] is True
    assert evidence[0]["upstream_status"] == 200
    assert evidence[0]["response_request_id"] == "upstream-header-id"


def test_chat_tool_diagnostics_filter_ci_metadata():
    valid = {
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_JOB": "copilot-job",
        "GITHUB_SHA": "a" * 40,
        "RUNNER_OS": "Windows",
    }
    assert request_recorder._safe_ci_metadata({**valid, "SECRET": "private"}) == valid
    invalid = dict.fromkeys(valid, "private!")
    assert request_recorder._safe_ci_metadata(invalid) == dict.fromkeys(valid)


def test_chat_tool_diagnostics_artifact_filters_process_environment(tmp_path):
    env = {
        name: os.environ[name]
        for name in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
        if name in os.environ
    }
    env.update(
        GITHUB_RUN_ID="123",
        GITHUB_RUN_ATTEMPT="2",
        GITHUB_JOB="private!",
        GITHUB_SHA="a" * 40,
        RUNNER_OS="Windows",
        PRIVATE_TEST_SECRET="not-for-artifact",
    )
    script = """
import sys
from pathlib import Path
from tests.integration.utils.harness import UserSession
from tests.integration.utils.request_recorder import TuiRequestRecorder
base = Path(sys.argv[1])
session = UserSession(base / 'session', base, Path(sys.executable), base / 'artifacts')
recorder = TuiRequestRecorder('http://127.0.0.1:1')
with recorder.record_chat_tool_diagnostics(session, 'model', 'fixture', 'tool.json'):
    pass
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    text = (tmp_path / "artifacts/tool.json").read_text()
    assert json.loads(text)["ci"] == {
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_JOB": None,
        "GITHUB_SHA": "a" * 40,
        "RUNNER_OS": "Windows",
    }
    assert "not-for-artifact" not in text
    assert "private!" not in text


@pytest.mark.parametrize("fail", [False, True])
def test_chat_tool_diagnostics_are_saved_after_task(recorder, protocol_session, fail):
    value = "secret-fixture-value"
    path = "/ai-gateway/mlflow/v1/chat/completions"
    with pytest.raises(RuntimeError, match="task failed") if fail else nullcontext():
        with recorder.record_chat_tool_diagnostics(
            protocol_session, "example-model", value, "tool.json"
        ):
            httpx.post(
                f"{recorder.url}{path}",
                json={"model": "example-model", "messages": [{"role": "tool", "content": value}]},
            )
            if fail:
                raise RuntimeError("task failed")

    text = (protocol_session.artifacts / "tool.json").read_text()
    evidence = json.loads(text)
    assert evidence["requests"][0]["fixture_in_tool_result"] is True
    assert evidence["requests"][0]["status"] == 200
    assert value not in text


def test_chat_tool_diagnostics_recording_error_preserves_task_failure(
    recorder, protocol_session, capsys
):
    with pytest.raises(RuntimeError, match="task failed"):
        with recorder.record_chat_tool_diagnostics(
            protocol_session, "example-model", "secret-fixture-value", "missing/tool.json"
        ):
            raise RuntimeError("task failed")

    output = capsys.readouterr().out
    assert "FileNotFoundError" in output
    assert "secret-fixture-value" not in output


def test_records_request_and_response(recorder):
    path = "/test/requests"
    checkpoint = recorder.checkpoint()
    httpx.post(f"{recorder.url}{path}", json={"task": {"prompt": "hello"}})

    request = recorder.expect_request(method="POST", path=path)
    assert recorder.requests_after(checkpoint) == (request,)
    assert_request(request)
    assert_response(recorder.response_for(request))


def test_records_stream_timing_in_protocol_evidence(protocol_session):
    first_received = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", "18")
            self.end_headers()
            time.sleep(0.08)
            self.wfile.write(b"data: a\n\n")
            self.wfile.flush()
            first_received.wait(5)
            time.sleep(0.08)
            self.wfile.write(b"data: b\n\n")
            self.wfile.flush()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        upstream = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with request_recorder.record_claude_response_protocol(
                protocol_session, upstream
            ) as proxy:
                with httpx.stream("POST", proxy.url + _MESSAGES_PATH, json={}) as response:
                    chunks = response.iter_raw()
                    first = next(chunks)
                    first_received.set()
                    assert first + b"".join(chunks) == b"data: a\n\ndata: b\n\n"
        finally:
            server.shutdown()
            thread.join()

    evidence = json.loads((protocol_session.artifacts / "stream-timings.json").read_text())
    assert evidence[0]["time_to_first_byte_ms"] >= 60
    assert evidence[0]["max_inter_chunk_gap_ms"] >= 60
    assert evidence[0]["chunk_count"] >= 2
    assert evidence[0]["complete"] is True
    assert evidence[0]["is_sse"] is True


def test_validation_forwarding_records_safe_upstream_timings(recorder):
    path = request_recorder.ROUTE_VALIDATION_PATH
    started = time.monotonic()
    response = httpx.post(
        f"{recorder.url}{path}",
        headers={"Authorization": "Bearer synthetic-secret"},
        json={"prompt": "private-prompt"},
    )
    elapsed_ms = (time.monotonic() - started) * 1000
    assert response.status_code == 200
    [row] = recorder.validation_timings()
    assert row["status_code"] == 200
    assert row["request_id"] == "test-request-id"
    timings = route_validation._NetworkTimings()
    timings.trace("response.headers", {"headers": response.headers.raw})
    assert f"request_id={row['request_id']}" in timings.summary()
    names = {event["name"] for event in row["events"]}
    assert {
        "connection.connect_tcp.started",
        "connection.connect_tcp.complete",
        "http11.receive_response_headers.complete",
    } <= names
    assert all(
        isinstance(event["elapsed_ms"], int) and 0 <= event["elapsed_ms"] <= elapsed_ms
        for event in row["events"]
    )
    assert "private-prompt" not in json.dumps(row)
    assert "synthetic-secret" not in json.dumps(row)


def test_validation_forwarding_preserves_safe_refused_upstream_evidence():
    with socket.socket() as unavailable:
        unavailable.bind(("127.0.0.1", 0))
        upstream = f"http://127.0.0.1:{unavailable.getsockname()[1]}"
        with TuiRequestRecorder(upstream) as recorder:
            response = httpx.post(
                f"{recorder.url}{request_recorder.ROUTE_VALIDATION_PATH}",
                headers={"Authorization": "Bearer synthetic-secret"},
                json={"prompt": "private-prompt"},
            )
            assert response.status_code == 502
            request = recorder.expect_request(
                method="POST", path=request_recorder.ROUTE_VALIDATION_PATH
            )
            assert recorder.response_for(request).status_code == 502
            [timing] = recorder.validation_timings()
            assert timing["sequence"] == request.sequence
            assert timing["transport_error"] == "ConnectError"
            assert any(
                event["name"] == "connection.connect_tcp.failed" for event in timing["events"]
            )
            assert all(isinstance(event["elapsed_ms"], int) for event in timing["events"])
            assert "private-prompt" not in json.dumps(timing)
            assert "synthetic-secret" not in json.dumps(timing)


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([(b"request-id", b"secondary"), (b"x-request-id", b"primary")], "primary"),
        ([(b"x-request-id", b"\xffsecret"), (b"request-id", b"safe")], "safe"),
        ([(b"x-request-id", b"Bearer secret")], None),
        ([(b"x-request-id", b"a"), (b"x-request-id", b"b")], "a"),
        ([(b"x-databricks-request-id", b"databricks-id")], "databricks-id"),
    ],
)
def test_request_id_selectors_agree_across_process_boundary(headers, expected):
    assert route_validation.safe_request_id(headers) == expected
    assert request_recorder.safe_request_id(headers) == expected


def test_rejected_inference_reports_tool_setup_without_conversation():
    payload = {
        "model": "glm",
        "system": "secret system",
        "messages": [{"role": "user", "content": "secret prompt"}],
        "tool_choice": {"type": "auto"},
        "tools": [
            {"name": "Read", "input_schema": {"type": "object"}},
            {"name": "SubagentHandback", "defer_loading": True, "description": "secret"},
        ],
    }
    request = RecordedRequest(1, "POST", "/messages", {}, json.dumps(payload).encode())

    class Rejected:
        def response_for(self, request, timeout):
            return RecordedResponse(
                400, {}, b'{"error_code": "BAD_REQUEST", "message": "Bearer private-token"}'
            )

    with pytest.raises(AssertionError) as rejected:
        request_recorder.assert_served(Rejected(), request, "glm")

    details = rejected.value.args[0]
    assert details["tool_choice"] == {"type": "auto"}
    assert details["tools"] == [
        {"name": "Read", "defer_loading": None},
        {"name": "SubagentHandback", "defer_loading": True},
    ]
    assert "secret" not in str(details)
    assert "private-token" not in str(details)


@pytest.mark.parametrize("status", [429, 503])
def test_overloaded_inference_reports_rate_headers_without_secret_headers(status):
    request = RecordedRequest(1, "POST", "/messages", {}, b'{"model":"glm"}')

    class Rejected:
        def requests_after(self, checkpoint):
            return ()

        def response_for(self, request, timeout):
            return RecordedResponse(
                status,
                {"retry-after": "30", "x-ratelimit-remaining": "0", "authorization": "secret"},
                b'{"error_code":"OVERLOADED"}',
            )

    with pytest.raises(AssertionError) as error:
        request_recorder.assert_served(Rejected(), request, "glm")
    details = error.value.args[0]
    assert details["response_headers"] == {"retry-after": "30", "x-ratelimit-remaining": "0"}
    assert "OVERLOADED" in details["response_body"]
    assert "secret" not in str(details)


class _FinishedRecorder:
    """The part of `TuiRequestRecorder` that `assert_served` reads, with every response in."""

    def __init__(self, *exchanges: tuple[RecordedRequest, RecordedResponse]) -> None:
        self._exchanges = exchanges

    def response_for(self, request, *, timeout):
        return next(response for sent, response in self._exchanges if sent == request)

    recorded_response = response_for

    def requests_after(self, checkpoint):
        return tuple(sent for sent, _ in self._exchanges if sent.sequence > checkpoint)


@pytest.mark.parametrize(
    ("status", "resent", "resend_status", "served"),
    [
        (429, b'{"model":"glm"}', 200, True),
        (429, b'{"model":"glm"}', 429, False),
        (429, b'{"model":"glm","messages":[]}', 200, False),
        (503, b'{"model":"glm"}', 200, False),
    ],
)
def test_assert_served_accepts_only_a_rate_limit_the_agent_recovered_from(
    status, resent, resend_status, served
):
    limited = RecordedResponse(status, {"retry-after": "60"}, b'{"code":"REQUEST_LIMIT_EXCEEDED"}')
    first = RecordedRequest(1, "POST", "/messages", {}, b'{"model":"glm"}')
    second = RecordedRequest(2, "POST", "/messages", {}, resent)
    recorder = _FinishedRecorder(
        (first, limited), (second, RecordedResponse(resend_status, {}, b"answer"))
    )

    if served:
        request_recorder.assert_served(recorder, first, "glm")
    else:
        with pytest.raises(AssertionError) as error:
            request_recorder.assert_served(recorder, first, "glm")
        assert error.value.args[0]["status"] == status


def test_overloaded_response_evidence_includes_allowlisted_headers_and_body():
    response = RecordedResponse(
        429,
        {"retry-after": "7", "x-request-id": "req", "authorization": "secret"},
        b'{"error_code":"RATE_LIMITED"}',
    )
    evidence = request_recorder._overload_details(response)
    assert evidence["headers"] == {"retry-after": "7", "x-request-id": "req"}
    assert "RATE_LIMITED" in evidence["body"]
    assert "secret" not in str(evidence)
    private = RecordedResponse(429, {}, json.dumps(_message()).encode())
    assert _PRIVATE not in str(request_recorder._overload_details(private))


def test_overload_diagnostics_never_archive_free_text_credentials():
    response = RecordedResponse(
        429,
        {},
        json.dumps(
            {
                "error": {
                    "message": "Bearer private-token and private-prompt",
                    "code": "REQUEST_LIMIT_EXCEEDED",
                    "type": "rate_limit_error",
                    "param": "model",
                }
            }
        ).encode(),
    )
    evidence = request_recorder._overload_details(response)
    assert "private" not in str(evidence)
    assert "REQUEST_LIMIT_EXCEEDED" in evidence["body"]
    assert "rate_limit_error" in evidence["body"]


def test_overload_diagnostics_do_not_fail_on_malformed_compression():
    response = RecordedResponse(429, {"content-encoding": "gzip"}, b"not-gzip")
    assert request_recorder._overload_details(response)["body"] == "<invalid response omitted>"


@pytest.mark.parametrize("code_key", ["code", "error_code"])
@pytest.mark.parametrize("encoding", ["text", "exact_text", "object", "json_object", "json_error"])
def test_bad_request_diagnostics_classify_validation_without_archiving_text(code_key, encoding):
    text = "thinking.adaptive.block_binding: Extra inputs are not permitted; Bearer private-token"
    message = text
    if encoding == "exact_text":
        message = "thinking.adaptive.block_binding: Extra inputs are not permitted"
    elif encoding == "object":
        message = {"message": text, "private-key": "private-value"}
    elif encoding in {"json_object", "json_error"}:
        message = json.dumps({"message" if encoding == "json_object" else "error": text})
    response = RecordedResponse(
        400, {}, json.dumps({code_key: "BAD_REQUEST", "message": message}).encode()
    )

    evidence = request_recorder._overload_details(response)
    details = json.loads(evidence["body"])
    assert details["message_shape"] == {"json_error": "json_object", "exact_text": "text"}.get(
        encoding, encoding
    )
    assert details["bad_request_keys"] == [code_key]
    assert details["exact_block_binding_message"] == (encoding == "exact_text")
    assert details["validation_markers"] == [
        "block_binding",
        "adaptive_block_binding_path",
        "extra_inputs_forbidden",
    ]
    if encoding in {"json_object", "json_error"}:
        assert details["nested_message_only"] == (encoding == "json_object")
    assert "private" not in str(evidence)
    assert "Bearer" not in str(evidence)


def _configured_session(recorder, tmp_path, commands):
    class Session:
        home = tmp_path

        def configure(self, args):
            commands.append(args)
            app = self.home / ".ucode"
            app.mkdir(exist_ok=True)
            (app / "state.json").write_text(
                json.dumps(
                    {
                        "state_version": 3,
                        "current_workspace": recorder.upstream,
                        "workspaces": {
                            recorder.upstream: {
                                "available_tools": ["claude", "codex"],
                                "claude_models": {"haiku": "system.ai.claude-haiku-4-5"},
                            }
                        },
                    }
                )
            )
            (app / "refresh_ts.json").write_text(
                json.dumps(
                    {
                        recorder.upstream: {
                            "outcome": "published",
                            "policy_fingerprint": {"exists": False},
                        }
                    }
                )
            )

    return Session()


def test_configures_isolated_session_state_for_recorder(recorder, tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(recorder_module, "WORKSPACE_POLICY_PATH", tmp_path / "absent.json")

    recorder.configure_session(
        _configured_session(recorder, tmp_path, commands),
        ["configure", "--disable-databricks-ai-tools"],
    )

    assert commands == [
        [
            "configure",
            "--disable-databricks-ai-tools",
            "--workspace",
            recorder.upstream,
        ]
    ]
    state = json.loads((tmp_path / ".ucode/state.json").read_text())
    assert state["current_workspace"] == recorder.url
    assert state["workspaces"][recorder.url] == state["workspaces"][recorder.upstream]
    refresh = json.loads((tmp_path / ".ucode/refresh_ts.json").read_text())
    assert refresh[recorder.url] == refresh[recorder.upstream]
    # Without an installed policy there is nothing to retarget before a launch.
    recorder.prepare_launch()
    assert json.loads((tmp_path / ".ucode/refresh_ts.json").read_text()) == refresh


@pytest.mark.skipif(sys.platform == "win32", reason="CUJs run on Linux")
def test_retargets_an_installed_policy_to_the_recorder(recorder, tmp_path, monkeypatch):
    policy = tmp_path / "managed-settings.json"
    policy.write_text(json.dumps({"workspace": recorder.upstream, "config": {"spec_version": 1}}))
    monkeypatch.setattr(recorder_module, "WORKSPACE_POLICY_PATH", policy)
    copies = []

    def fake_sudo_cp(command, check):
        assert command[:2] == ["sudo", "cp"] and check is True
        copies.append(command[3])
        policy.write_text(Path(command[2]).read_text())

    monkeypatch.setattr(recorder_module.subprocess, "run", fake_sudo_cp)

    recorder.configure_session(_configured_session(recorder, tmp_path, []), ["configure"])

    assert copies == [str(policy)]
    assert json.loads(policy.read_text())["workspace"] == recorder.url
    entry = json.loads((tmp_path / ".ucode/refresh_ts.json").read_text())[recorder.url]
    assert "last_checked_at" not in entry
    assert entry["policy_fingerprint"]["exists"] is True


@contextmanager
def _protocol_upstream(responses, release=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, headers, body = responses.pop(0)
            if release is not None:
                assert release.wait(10)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            if release is not None:
                release.set()
            server.shutdown()
            thread.join()


def _message(block_type="text", stop_reason="end_turn"):
    return {
        "type": "message",
        "model": _PRIVATE,
        "content": [
            {
                "type": block_type,
                "text": f"<tool_call>Agent({_PRIVATE})",
                "name": _PRIVATE,
                "input": {"value": _PRIVATE},
                "id": _PRIVATE,
            },
        ],
        "stop_reason": stop_reason,
    }


def _sse(block_type="tool_use", stop_reason="tool_use"):
    events = [
        {"type": "message_start", "message": {**_message(), "content": [], "stop_reason": None}},
        {"type": "content_block_start", "content_block": _message(block_type)["content"][0]},
        {"type": "content_block_delta", "delta": {"type": _PRIVATE, "text": _PRIVATE}},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason}},
        {"type": "message_stop"},
    ]
    return b"".join(
        f": comment {_PRIVATE}\r\nevent: {event['type']}\r\ndata: {{\r\ndata: {json.dumps(event)[1:]}\r\n\r\n".encode()
        for event in events
    )


@pytest.mark.parametrize(
    "body,media_type,encoding,status,state,types,reasons",
    [
        (
            json.dumps(_message()).encode(),
            "application/json",
            None,
            200,
            "complete",
            ["text"],
            ["end_turn"],
        ),
        (json.dumps(_message()).encode(), None, None, 200, "complete", ["text"], ["end_turn"]),
        (
            json.dumps(_message()).encode(),
            "text/plain",
            None,
            200,
            "complete",
            ["text"],
            ["end_turn"],
        ),
        (
            json.dumps(_message("tool_use", "tool_use")).encode(),
            "application/json",
            None,
            200,
            "complete",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            json.dumps(_message("server_tool_use")).encode(),
            "application/json",
            None,
            200,
            "complete",
            ["server_tool_use"],
            ["end_turn"],
        ),
        (
            json.dumps({**_message(), "content": _message()["content"] * 2}).encode(),
            "application/json",
            None,
            200,
            "complete",
            ["text"],
            ["end_turn"],
        ),
        (
            # mtime=0 keeps the bytes, and so the test id, identical across xdist workers.
            gzip.compress(json.dumps(_message()).encode(), mtime=0),
            "application/json",
            "gzip",
            200,
            "complete",
            ["text"],
            ["end_turn"],
        ),
        (
            _sse(),
            "text/event-stream; charset=utf-8",
            None,
            200,
            "complete",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            _sse("text", "end_turn"),
            "text/event-stream",
            None,
            200,
            "complete",
            ["text"],
            ["end_turn"],
        ),
        (
            gzip.compress(_sse(), mtime=0),
            "text/event-stream",
            "gzip",
            200,
            "complete",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            _sse() + b"\n",
            "text/event-stream",
            None,
            200,
            "complete",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            _sse() + b"\n : whitespace\n: unfinished comment\nevent: ping",
            "text/event-stream",
            None,
            200,
            "complete",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            _sse() + b'data: {"type": "ping"}',
            "text/event-stream",
            None,
            200,
            "incomplete",
            ["tool_use"],
            ["tool_use"],
        ),
        (_sse() + _sse(), "text/event-stream", None, 200, "malformed", ["tool_use"], ["tool_use"]),
        (
            b'data: {"type": "message_stop"}\n\n' + _sse(),
            "text/event-stream",
            None,
            200,
            "malformed",
            [],
            [],
        ),
        (
            _sse().removesuffix(b"\r\n\r\n"),
            "text/event-stream",
            None,
            200,
            "incomplete",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            _sse() + b"data: {broken}\n\n",
            "text/event-stream",
            None,
            200,
            "malformed",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            _sse() + f'data: {{"type": "{_PRIVATE}"}}\n\n'.encode(),
            "text/event-stream",
            None,
            200,
            "unknown",
            ["tool_use"],
            ["tool_use"],
        ),
        (
            f'data: {{"type": "error", "error": "{_PRIVATE}"}}\n\n'.encode(),
            "text/event-stream",
            None,
            200,
            "error",
            [],
            [],
        ),
        (
            b'event: message_stop\ndata: {"type": "message_start"}\n\n',
            "text/event-stream",
            None,
            200,
            "malformed",
            [],
            [],
        ),
        (
            json.dumps(_message(_PRIVATE, _PRIVATE)).encode(),
            "application/json",
            None,
            200,
            "complete",
            ["unknown"],
            ["unknown"],
        ),
        (
            json.dumps({**_message(), "stop_reason": {_PRIVATE: _PRIVATE}}).encode(),
            "application/json",
            None,
            200,
            "malformed",
            ["text"],
            [],
        ),
        (
            json.dumps({**_message(), "content": [_message()["content"][0], _PRIVATE]}).encode(),
            "application/json",
            None,
            200,
            "malformed",
            ["text"],
            [],
        ),
        (
            json.dumps(_message(stop_reason=None)).encode(),
            "application/json",
            None,
            200,
            "incomplete",
            ["text"],
            [],
        ),
        (
            json.dumps({"type": "error", "error": _PRIVATE}).encode(),
            "application/json",
            None,
            400,
            "error",
            [],
            [],
        ),
        (
            f'{{"{_PRIVATE}": "{_PRIVATE}"}}'.encode(),
            "application/json",
            None,
            200,
            "malformed",
            [],
            [],
        ),
        (b"[]", "application/json", None, 200, "malformed", [], []),
        (_PRIVATE.encode(), "application/json", None, 502, "error", [], []),
        (_PRIVATE.encode(), None, None, 401, "error", [], []),
        (json.dumps(_message("tool_use")).encode(), "application/json", None, 429, "error", [], []),
        (b"bad gzip", "application/json", "gzip", 500, "error", [], []),
        (b"\xff", "text/event-stream", None, 200, "decode_error", [], []),
        (b"bad gzip", "application/json", "gzip", 200, "decode_error", [], []),
        (_PRIVATE.encode(), "text/html", None, 502, "error", [], []),
    ],
)
def test_claude_protocol_projects_only_safe_response_metadata(
    body, media_type, encoding, status, state, types, reasons
):
    headers = {"X-Private": _PRIVATE}
    if media_type is not None:
        headers["Content-Type"] = media_type
    if encoding:
        headers["Content-Encoding"] = encoding
    with _protocol_upstream([(status, headers, body)]) as upstream:
        with request_recorder.TuiRequestRecorder(upstream) as recorder:
            # Consume raw bytes so malformed compression is tested by the snapshot alone.
            with httpx.stream(
                "POST", recorder.url + _MESSAGES_PATH, json={"prompt": _PRIVATE}
            ) as response:
                list(response.iter_raw())
            request = recorder.expect_request(path=_MESSAGES_PATH)
            recorder.response_for(request, timeout=5)
            rows = recorder._claude_response_protocol()
    assert rows == [
        {
            "sequence": 1,
            "status_code": status,
            "state": state,
            "content_block_types": types,
            "stop_reasons": reasons,
        }
    ]
    assert _PRIVATE not in json.dumps(rows)


def test_claude_protocol_keeps_history_and_pending_without_waiting():
    response = (200, {"Content-Type": "application/json"}, json.dumps(_message()).encode())
    release = threading.Event()
    release.set()
    with _protocol_upstream([response] * 4, release) as upstream:
        with request_recorder.TuiRequestRecorder(upstream) as recorder:
            httpx.get(recorder.url + _MESSAGES_PATH)
            httpx.post(recorder.url + "/other")
            httpx.post(recorder.url + _MESSAGES_PATH)
            request = recorder.expect_request(method="POST", path=_MESSAGES_PATH)
            recorder.response_for(request, timeout=5)
            recorder.checkpoint()
            release.clear()
            with ThreadPoolExecutor() as pool:
                pending = pool.submit(httpx.post, recorder.url + _MESSAGES_PATH, timeout=10)
                request = recorder.expect_request(path=_MESSAGES_PATH, after=3, timeout=5)
                try:
                    snapshot = pool.submit(recorder._claude_response_protocol).result(timeout=2)
                    assert snapshot == [
                        {
                            "sequence": 3,
                            "status_code": 200,
                            "state": "complete",
                            "content_block_types": ["text"],
                            "stop_reasons": ["end_turn"],
                        },
                        {
                            "sequence": 4,
                            "status_code": None,
                            "state": "pending",
                            "content_block_types": [],
                            "stop_reasons": [],
                        },
                    ]
                finally:
                    release.set()
                pending.result(timeout=5)


@pytest.fixture
def protocol_session(tmp_path):
    return UserSession(tmp_path / "session", tmp_path, Path(sys.executable), tmp_path / "artifacts")


@pytest.mark.parametrize("fail", [False, True])
def test_claude_protocol_context_records_history_after_exit(protocol_session, fail):
    response = (200, {"Content-Type": "application/json"}, json.dumps(_message()).encode())
    failure = AssertionError("calculation failed before response assertions")
    with _protocol_upstream([response] * 2) as upstream:
        try:
            with request_recorder.record_claude_response_protocol(
                protocol_session, upstream
            ) as recorder:
                for _ in range(2):
                    httpx.post(recorder.url + _MESSAGES_PATH)
                    recorder.checkpoint()
                if fail:
                    raise failure
        except AssertionError as error:
            assert fail and error is failure
        else:
            assert not fail, "The calculation failure was suppressed"
    assert recorder._client.is_closed
    rows = json.loads((protocol_session.artifacts / "claude-response-protocol.json").read_text())
    assert [row["sequence"] for row in rows] == [1, 2]
    assert all(row["state"] == "complete" for row in rows)


@pytest.mark.parametrize("outlives_drain", [False, True])
def test_claude_protocol_context_snapshots_after_existing_drain(
    protocol_session, monkeypatch, outlives_drain
):
    response = (200, {"Content-Type": "application/json"}, json.dumps(_message()).encode())
    release = threading.Event()
    timer = threading.Timer(1, release.set)
    if outlives_drain:
        monkeypatch.setattr(request_recorder, "_DRAIN_SECONDS", 0.02)
    with _protocol_upstream([response], release) as upstream, ThreadPoolExecutor() as pool:
        try:
            with request_recorder.record_claude_response_protocol(
                protocol_session, upstream
            ) as recorder:
                pending = pool.submit(httpx.post, recorder.url + _MESSAGES_PATH, timeout=10)
                recorder.expect_request(path=_MESSAGES_PATH, timeout=5)
                if not outlives_drain:
                    timer.start()
            rows = json.loads(
                (protocol_session.artifacts / "claude-response-protocol.json").read_text()
            )
            assert rows == [
                {
                    "sequence": 1,
                    "status_code": None if outlives_drain else 200,
                    "state": "pending" if outlives_drain else "complete",
                    "content_block_types": [] if outlives_drain else ["text"],
                    "stop_reasons": [] if outlives_drain else ["end_turn"],
                }
            ]
        finally:
            release.set()
            timer.cancel()
        pending.result(timeout=5)


def test_claude_protocol_context_records_early_failure(protocol_session):
    failure = AssertionError("configure failed")
    with pytest.raises(AssertionError) as caught:
        with request_recorder.record_claude_response_protocol(
            protocol_session, "http://127.0.0.1:1"
        ):
            raise failure
    assert caught.value is failure
    assert (
        json.loads((protocol_session.artifacts / "claude-response-protocol.json").read_text()) == []
    )


def test_claude_protocol_context_preserves_failure_when_record_write_fails(protocol_session):
    path = protocol_session.artifacts / "claude-response-protocol.json"
    path.mkdir()
    failure = AssertionError("original calculation failure")
    with pytest.raises(AssertionError) as caught:
        with request_recorder.record_claude_response_protocol(
            protocol_session, "http://127.0.0.1:1"
        ):
            raise failure
    assert caught.value is failure
    assert failure.__notes__ == ["Claude response protocol evidence could not be recorded."]
    assert json.loads((protocol_session.artifacts / "stream-timings.json").read_text()) == []
    assert caught.tb.tb_next is None
    assert (
        caught.tb.tb_frame.f_code.co_name
        == "test_claude_protocol_context_preserves_failure_when_record_write_fails"
    )


def test_claude_protocol_context_does_not_suppress_write_failure_in_ambient_except(
    protocol_session,
):
    (protocol_session.artifacts / "claude-response-protocol.json").mkdir()
    try:
        raise AssertionError("unrelated handled failure")
    except AssertionError as ambient:
        with pytest.raises(OSError):
            with request_recorder.record_claude_response_protocol(
                protocol_session, "http://127.0.0.1:1"
            ):
                pass
        assert not getattr(ambient, "__notes__", [])


@pytest.fixture
def held_upstream():
    """An upstream whose response body stays open until the test releases it."""
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"he")
            self.wfile.flush()
            release.wait(10)
            self.wfile.write(b"ld")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_address[1]}", release
        release.set()
        server.shutdown()
        thread.join()


def _start_held_request(recorder):
    bodies = []
    thread = threading.Thread(
        target=lambda: bodies.append(httpx.get(f"{recorder.url}/held", timeout=10).content)
    )
    thread.start()
    recorder.expect_request(method="GET", path="/held", timeout=5)
    return thread, bodies


def test_recorded_response_waits_up_to_the_timeout_for_an_in_flight_response(held_upstream):
    endpoint, release = held_upstream
    with TuiRequestRecorder(endpoint) as recorder:
        thread, _ = _start_held_request(recorder)
        request = recorder.expect_request(method="GET", path="/held")
        assert recorder.recorded_response(request) is None
        assert recorder.recorded_response(request, timeout=0.05) is None
        release.set()
        response = recorder.recorded_response(request, timeout=10)
        assert response is not None and response.status_code == 200
        assert recorder.recorded_response(request) is response
        thread.join(5)


def test_teardown_waits_for_in_flight_forward_before_closing_client(held_upstream):
    endpoint, release = held_upstream
    recorder = TuiRequestRecorder(endpoint).__enter__()
    thread, bodies = _start_held_request(recorder)

    threading.Timer(0.3, release.set).start()
    recorder.__exit__(None, None, None)

    thread.join(5)
    assert bodies == [b"held"]
    assert recorder._client.is_closed


def test_teardown_leaves_client_open_for_forward_that_outlives_drain(held_upstream, monkeypatch):
    # Closing the client under a still-streaming forward frees its socket descriptor while the
    # forward's TLS reader keeps using that number; a reused descriptor then corrupts another
    # connection in the process. The forward must finish on its own connection instead.
    monkeypatch.setattr(request_recorder, "_DRAIN_SECONDS", 0.2)
    endpoint, release = held_upstream
    recorder = TuiRequestRecorder(endpoint).__enter__()
    thread, bodies = _start_held_request(recorder)

    recorder.__exit__(None, None, None)
    assert not recorder._client.is_closed

    release.set()
    thread.join(5)
    assert bodies == [b"held"]


_CODEX_LISTING = {
    "models": [
        {"slug": "system.ai.gpt-6-1-terra", "visibility": "list"},
        {"slug": "system.ai.glm-5-2", "visibility": "list"},
        {"slug": "system.ai.kimi-k3", "visibility": "list"},
        {"slug": "ug_e2e.models.gpt_luna", "visibility": "list"},
        {"slug": "system.ai.gpt-6-luna", "visibility": "hide"},
    ]
}


def test_gpt_models_only_keeps_system_ai_gpt_entries_and_passes_other_bodies_through():
    kept = json.loads(recorder_module.gpt_models_only(json.dumps(_CODEX_LISTING).encode()))
    assert [row["slug"] for row in kept["models"]] == [
        "system.ai.gpt-6-1-terra",
        "system.ai.gpt-6-luna",
    ]
    assert kept["models"][1]["visibility"] == "hide"
    for body in (b"not json", b'{"error": "denied"}', b'["models"]'):
        assert recorder_module.gpt_models_only(body) == body


def test_response_rewrite_serves_and_records_the_decoded_rewritten_body():
    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            body = gzip.compress(json.dumps(_CODEX_LISTING).encode(), mtime=0)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Upstream) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        with TuiRequestRecorder(f"http://127.0.0.1:{server.server_address[1]}") as recorder:
            recorder.response_rewrites[recorder_module.CODEX_MODELS_PATH] = (
                recorder_module.gpt_models_only
            )
            rewritten = httpx.get(f"{recorder.url}{recorder_module.CODEX_MODELS_PATH}")
            untouched = httpx.get(f"{recorder.url}/other")
            for response, expected in ((rewritten, 2), (untouched, len(_CODEX_LISTING["models"]))):
                assert response.status_code == 200
                assert len(response.json()["models"]) == expected
            first, second = recorder.requests_after(0)
            seen = recorder.response_for(first)
            assert [row["slug"] for row in seen.payload["models"]] == [
                "system.ai.gpt-6-1-terra",
                "system.ai.gpt-6-luna",
            ]
            assert "content-encoding" not in seen.headers
            assert recorder.response_for(second).headers["content-encoding"] == "gzip"
        server.shutdown()
        thread.join()
