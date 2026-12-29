"""Exercise Pi's HTTP observer through a real Node subprocess."""

import importlib.util
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.pi_timeout_diagnostics import run_pi


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
@pytest.mark.parametrize("send_request", [False, True])
def test_pi_http_diagnostics_survive_timeout_without_private_data(tmp_path, send_request):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"private-response")
            self.wfile.flush()
            released.wait(30)

        def log_message(self, *_args):
            pass

    released = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_TEMP": str(tmp_path),
        "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "a" * 24}),
    }
    script = (
        f"fetch('http://127.0.0.1:{server.server_port}/private-path:streamGenerateContent?private-query', "
        "{method:'POST',headers:{authorization:'private-token'},body:'private-prompt'})"
        ".then(r=>r.text());setTimeout(()=>{},30000)"
        if send_request
        else "setTimeout(()=>{},30000)"
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                run_pi, [shutil.which("node"), "-e", script], env, 15, "gemini", "system.ai.test"
            )
            expected = {"observer_ready"}
            if send_request:
                expected.update({"request_created", "request_body_sent", "response_headers"})
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                files = list(tmp_path.glob("pi-launch-diagnostics-http-*.jsonl"))
                text = files[0].read_text(encoding="utf-8") if files else ""
                if all(f'"event":"{event}"' in text for event in expected):
                    break
                time.sleep(0.05)
            else:
                pytest.fail("Node did not persist the expected diagnostics before the deadline")
            with pytest.raises(subprocess.TimeoutExpired):
                future.result(timeout=20)
    finally:
        released.set()
        server.shutdown()
        server.server_close()
        thread.join()
    files = list(tmp_path.glob("pi-launch-diagnostics-http-*.jsonl"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    assert all(event["case_id"] == "a" * 24 for event in events)
    kinds = {event["event"] for event in events}
    assert "observer_ready" in kinds
    if send_request:
        assert {"request_created", "request_body_sent", "response_headers"} <= kinds
        headers = next(event for event in events if event["event"] == "response_headers")
        assert headers["status"] == 200 and headers["request_kind"] == "gemini_generate"
        assert headers["local_request_id"] is not None
    else:
        assert kinds == {"observer_ready"}
    assert "private" not in text


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_pi_http_diagnostics_keep_recent_events_under_the_cap(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_TEMP": str(tmp_path),
        "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_ci_case": "a" * 24}),
    }
    script = (
        "(async()=>{for(let i=0;i<50;i++){"
        f"const r=await fetch('http://127.0.0.1:{server.server_port}/');"
        "await r.text()}})().catch(()=>process.exit(1))"
    )
    try:
        result = run_pi([shutil.which("node"), "-e", script], env, 30, "gemini", "system.ai.test")
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert result.returncode == 0
    artifact = next(tmp_path.glob("pi-launch-diagnostics-http-*.jsonl"))
    rows = [json.loads(line) for line in artifact.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 128
    assert rows[0]["local_request_id"] > 1
    assert rows[-1]["event"] == "response_complete" and rows[-1]["local_request_id"] == 50


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
@pytest.mark.parametrize("observer_present", [True, False])
def test_pi_observer_handles_unicode_path_and_missing_file(tmp_path, observer_present):
    from tests import pi_timeout_diagnostics

    directory = tmp_path / "测试 observer"
    directory.mkdir()
    module_path = directory / "pi_timeout_diagnostics.py"
    shutil.copyfile(Path(pi_timeout_diagnostics.__file__), module_path)
    if observer_present:
        shutil.copyfile(
            Path(pi_timeout_diagnostics.__file__).with_name("pi_http_diagnostics.cjs"),
            directory / "pi_http_diagnostics.cjs",
        )
    spec = importlib.util.spec_from_file_location("pi_test_copy", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = {**os.environ, "GITHUB_ACTIONS": "true", "RUNNER_TEMP": str(tmp_path)}
    result = module.run_pi(
        [shutil.which("node"), "-e", "console.log('ok')"], env, 10, "gemini", "system.ai.test"
    )
    assert result.returncode == 0 and result.stdout.strip() == "ok"
    assert bool(list(tmp_path.glob("pi-launch-diagnostics-http-*.jsonl"))) == observer_present


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_pi_http_snapshot_survives_a_temporarily_open_artifact(tmp_path):
    allow_response = threading.Event()
    response_sent = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            assert allow_response.wait(8)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            self.wfile.flush()
            response_sent.set()

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {**os.environ, "GITHUB_ACTIONS": "true", "RUNNER_TEMP": str(tmp_path)}
    script = (
        f"fetch('http://127.0.0.1:{server.server_port}/').then(r=>r.text())"
        ".then(()=>setTimeout(()=>{},1000))"
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                run_pi, [shutil.which("node"), "-e", script], env, 10, "gemini", "system.ai.test"
            )
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                files = list(tmp_path.glob("pi-launch-diagnostics-http-*.jsonl"))
                if files and '"event":"request_body_sent"' in files[0].read_text(encoding="utf-8"):
                    break
                time.sleep(0.05)
            else:
                pytest.fail("Node did not record the request")
            with files[0].open("rb"):
                allow_response.set()
                assert response_sent.wait(5)
                time.sleep(0.15)
            assert future.result(timeout=10).returncode == 0
        rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        assert "response_complete" in {row["event"] for row in rows}
    finally:
        allow_response.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
@pytest.mark.parametrize("node_options", [None, "", "--no-warnings"])
def test_pi_observer_is_not_inherited_by_node_children(tmp_path, node_options):
    env = {**os.environ, "GITHUB_ACTIONS": "true", "RUNNER_TEMP": str(tmp_path)}
    if node_options is None:
        env.pop("NODE_OPTIONS", None)
    else:
        env["NODE_OPTIONS"] = node_options
    script = (
        "const {spawnSync}=require('node:child_process');"
        "const r=spawnSync(process.execPath,['-e',"
        "\"console.log(JSON.stringify(process.env.NODE_OPTIONS ?? null))\"],{encoding:'utf8'});"
        "process.stdout.write(r.stdout);process.exitCode=r.status"
    )
    result = run_pi([shutil.which("node"), "-e", script], env, 10, "gemini", "system.ai.test")
    assert result.returncode == 0 and json.loads(result.stdout) == node_options
    assert len(list(tmp_path.glob("pi-launch-diagnostics-http-*.jsonl"))) == 1


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_pi_http_diagnostics_write_failure_preserves_process_result(tmp_path):
    env = {
        **os.environ,
        "GITHUB_ACTIONS": "true",
        "RUNNER_TEMP": str(tmp_path / "missing"),
        "NODE_OPTIONS": "--no-warnings",
    }
    result = run_pi(
        [
            shutil.which("node"),
            "-e",
            "console.log(process.env.NODE_OPTIONS.includes('--no-warnings'))",
        ],
        env,
        5,
        "gemini",
        "system.ai.test",
    )
    assert result.returncode == 0 and result.stdout.strip() == "true"
