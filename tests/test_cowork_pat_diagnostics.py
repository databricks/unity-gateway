"""Real threads and a stalled HTTP body exercise bounded revocation evidence."""

import json
import os
import runpy
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PAT_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/desktop-pat.py"


def test_revoke_timeout_snapshot_is_bounded_and_excludes_locals(tmp_path):
    record = runpy.run_path(str(PAT_SCRIPT))["record_revoke_timeout"]
    entered, release = threading.Event(), threading.Event()

    def blocked(depth):
        credential = "private-local-value"
        if depth:
            return blocked(depth - 1)
        entered.set()
        release.wait(5)
        return credential

    worker = threading.Thread(target=blocked, args=(30,))
    worker.start()
    try:
        assert entered.wait(5)
        state = tmp_path / "state"
        record(state, worker, 2)
        raw = (tmp_path / "state.diagnostics.json").read_text()
        data = json.loads(raw)
        assert data["event"] == "desktop_pat_revoke_timeout"
        assert data["attempt"] == 2
        assert len(data["frames"]) == 16 and data["truncated"]
        assert any(frame["function"] == "blocked" for frame in data["frames"])
        assert all(set(frame) == {"function", "line"} for frame in data["frames"])
        assert "private-local-value" not in raw and str(tmp_path) not in raw
        record(tmp_path / "missing" / "state", worker, 2)
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()


def test_revoke_timeout_capture_denial_still_records_the_timeout(tmp_path):
    state = tmp_path / "state"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import runpy, sys, threading
from pathlib import Path
record = runpy.run_path(sys.argv[1])["record_revoke_timeout"]
def deny_frames(event, args):
    if event == "sys._current_frames":
        raise RuntimeError("private-audit-detail")
sys.addaudithook(deny_frames)
record(Path(sys.argv[2]), threading.current_thread(), 1)
def deny_write(event, args):
    if event == "open" and str(args[0]).endswith(".diagnostics.json"):
        raise RuntimeError("private-write-detail")
sys.addaudithook(deny_write)
record(Path(sys.argv[2]), threading.current_thread(), 2)
""",
            str(PAT_SCRIPT),
            str(state),
        ],
        env={**os.environ, "GITHUB_RUN_ID": "private-run-id", "GITHUB_RUN_ATTEMPT": "9" * 30},
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    )
    raw = state.with_name("state.diagnostics.json").read_text()
    data = json.loads(raw)
    assert data["capture_failed"] is True
    assert data["attempt"] == 1
    assert data["github_run_id"] is None and data["github_run_attempt"] is None
    assert "private-run-id" not in raw and "9" * 30 not in raw
    assert "private-audit-detail" not in raw + result.stdout + result.stderr
    assert "private-write-detail" not in raw + result.stdout + result.stderr


def test_real_revoke_deadline_preserves_state_and_retains_private_safe_evidence(tmp_path):
    stop = threading.Event()

    class SlowBody(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            try:
                while not stop.wait(0.1):
                    self.wfile.write(b" ")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowBody)
    serving = threading.Thread(target=server.serve_forever)
    serving.start()
    state = tmp_path / "state"
    state.write_text("private-token-id")
    try:
        result = subprocess.run(
            [sys.executable, str(PAT_SCRIPT), "revoke", "--state", str(state)],
            env={
                **os.environ,
                "UCODE_TEST_WORKSPACE": f"http://127.0.0.1:{server.server_port}",
                "NO_PROXY": "127.0.0.1",
                "no_proxy": "127.0.0.1",
                "DATABRICKS_BEARER": "private-bearer",
                "GITHUB_RUN_ID": "12345",
                "GITHUB_RUN_ATTEMPT": "2",
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        serving.join(5)
    assert result.returncode != 0 and "TimeoutError (deadline)" in result.stderr
    assert state.read_text() == "private-token-id"
    raw = state.with_name("state.diagnostics.json").read_text()
    data = json.loads(raw)
    assert data["attempt"] == 1
    assert data["github_run_id"] == "12345" and data["github_run_attempt"] == "2"
    assert any(frame["function"] == "read" for frame in data["frames"])
    assert len(data["frames"]) <= 16
    assert all(
        secret not in raw for secret in ("private-token-id", "private-bearer", str(tmp_path))
    )
