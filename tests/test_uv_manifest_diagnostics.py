"""Exercise the setup-uv transport observer without replacing fetch or its events."""

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.mark.parametrize("outcome", ["success", "truncated", "unrelated", "bounded"])
def test_manifest_network_evidence_keeps_transport_errors_without_content(tmp_path, outcome):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Set-Cookie", "private-cookie")
            if outcome == "truncated":
                self.send_header("Content-Length", "500")
            self.end_headers()
            self.wfile.write(b"private-manifest-body")

        def log_message(self, *args):
            pass

    source = (
        Path(__file__).parents[1] / ".github/actions/setup-test-tools/uv-network-diagnostics.cjs"
    )
    observer = tmp_path / "directory\\with spaces" / "observer.cjs"
    observer.parent.mkdir(parents=True)
    shutil.copyfile(source, observer)
    node = shutil.which("node")
    if node is None and not os.environ.get("CI"):
        pytest.skip("Node is not installed locally")
    assert node is not None, "Node is required for the setup-uv action diagnostics test"
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    path = "/other" if outcome == "unrelated" else "/astral-sh/versions/main/v1/uv.ndjson"
    try:
        result = subprocess.run(
            [
                node,
                "-e",
                "(async () => { for (let i = 0; i < Number(process.argv[2]); i++) {"
                "const response = await fetch(process.argv[1], "
                "{headers: {Authorization: 'Bearer private-token'}});"
                "await response.text(); } })().then(() => process.exitCode = 0)"
                ".catch(error => { console.error(error.cause?.code ?? error.code ?? error.name);"
                "process.exitCode = 7; })",
                f"http://127.0.0.1:{server.server_port}{path}",
                "21" if outcome == "bounded" else "1",
            ],
            env={**os.environ, "NODE_OPTIONS": f"--require={json.dumps(str(observer))}"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert result.returncode == (7 if outcome == "truncated" else 0), result.stderr
    events = [
        json.loads(line.removeprefix("[uv-manifest] "))
        for line in result.stderr.splitlines()
        if line.startswith("[uv-manifest] ")
    ]
    if outcome == "unrelated":
        assert events == []
    elif outcome == "bounded":
        assert len(events) == 60
        assert {row["request"] for row in events} == set(range(1, 21))
        for request in range(1, 21):
            assert [row["event"] for row in events if row["request"] == request] == [
                "request_start",
                "response_headers",
                "response_complete",
            ]
    else:
        assert [row["event"] for row in events] == [
            "request_start",
            "response_headers",
            "request_error" if outcome == "truncated" else "response_complete",
        ]
        assert events[1]["status"] == 200
        if outcome == "truncated":
            assert events[-1]["error_code"] in (
                "UND_ERR_SOCKET",
                "UND_ERR_RES_CONTENT_LENGTH_MISMATCH",
            )
        else:
            assert events[-1]["error_code"] is None
        assert all(row["request"] == events[0]["request"] for row in events)
    assert "private" not in result.stderr and "127.0.0.1" not in result.stderr
