"""CI Git transfers must fail when stalled, before the planning job expires."""

import os
import re
import shutil
import subprocess
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


@pytest.mark.parametrize("workflow", ["ci.yml", "integration.yml"])
def test_ci_git_transfers_have_a_stall_deadline(workflow):
    source = (WORKFLOWS / workflow).read_text()
    environment = source.split("\nenv:\n", 1)[1].split("\n\n", 1)[0]
    settings = dict(re.findall(r"(?m)^  (GIT_HTTP_LOW_SPEED_\w+): ['\"]?(\d+)", environment))
    assert int(settings["GIT_HTTP_LOW_SPEED_LIMIT"]) == 1
    stall_seconds = int(settings["GIT_HTTP_LOW_SPEED_TIME"])
    assert stall_seconds > 0
    shortest_job_minutes = min(map(int, re.findall(r"(?m)^    timeout-minutes: (\d+)$", source)))
    # Three fetch attempts and two maximum backoffs leave 30s for setup/cleanup.
    assert 3 * stall_seconds + 2 * 20 + 30 < shortest_job_minutes * 60


@pytest.mark.parametrize("stalled", [False, True])
def test_git_stall_deadline_preserves_healthy_fetches(tmp_path, stalled):
    git = shutil.which("git")
    assert git, "CI checkout requires Git"
    environment = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_HTTP_LOW_SPEED_LIMIT": "1",
        # Exercise Git's actual transfer deadline without adding 30s to the suite.
        "GIT_HTTP_LOW_SPEED_TIME": "1",
        "NO_PROXY": "127.0.0.1",
        "no_proxy": "127.0.0.1",
    }
    remote = tmp_path / "remote"
    checkout = tmp_path / "checkout"
    for args in (
        ["init", str(checkout)],
        ["init", str(remote)],
        [
            "-C",
            str(remote),
            "-c",
            "user.name=CI",
            "-c",
            "user.email=ci@example.invalid",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        ["-C", str(remote), "update-server-info"],
    ):
        subprocess.run(
            [git, *args],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=10,
        )
    release = Event()

    class Handler(SimpleHTTPRequestHandler):
        def do_GET(self):
            if stalled:
                self.send_response(200)
                self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
                self.send_header("Content-Length", "1000")
                self.end_headers()
                release.wait(10)
            else:
                super().do_GET()

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Handler, directory=str(remote / ".git")))
    thread = Thread(target=server.serve_forever)
    thread.start()
    try:
        result = subprocess.run(
            [
                git,
                "-C",
                str(checkout),
                "fetch",
                "--no-tags",
                f"http://127.0.0.1:{server.server_port}/",
                "HEAD",
            ],
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    assert not thread.is_alive()
    if stalled:
        assert result.returncode != 0
        assert "Operation too slow" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert (checkout / ".git/FETCH_HEAD").read_text().strip()
