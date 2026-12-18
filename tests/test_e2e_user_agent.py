"""End-to-end test that headers ucode injects reach the wire — the agent's own
User-Agent, and admin-supplied managed ``http_headers``.

We don't talk to a real Databricks workspace here — instead we stand up a
tiny HTTP capture server on localhost, point each agent's *_BASE_URL at it,
launch the agent, and assert on the headers the server saw.

The server returns a canned error so the agent itself fails; we don't care
about the agent's exit code, only the headers that arrived before it bailed.
This is the cheapest way to verify "ucode wired the UA into the request"
end-to-end without TLS, real models, or workspace credentials.

Skipped per-agent when the binary isn't installed.
"""

from __future__ import annotations

import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.integration.utils.harness import process_group_options, redact_text, stop_process
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.telemetry import agent_version, ucode_user_agent, ug_version


def _require_binary(binary: str):
    if not shutil.which(binary):
        pytest.skip(f"`{binary}` is not installed")


class _CapturedRequest:
    """Bag of fields recorded by the capture server for one inbound request."""

    def __init__(self, method: str, path: str, headers: dict[str, str], body: bytes = b""):
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body


class _CaptureServer:
    """HTTP server that records every inbound request's method/path/headers
    and replies 401 with a JSON error so the agent fails fast and exits."""

    def __init__(self):
        self.requests: list[_CapturedRequest] = []
        self.timeout_output: tuple[str, str] | None = None
        self.redaction_env: dict[str, str] = {}
        self.condition = threading.Condition()
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        captured = self.requests
        condition = self.condition
        lock = self._lock

        class Handler(BaseHTTPRequestHandler):
            def _record_and_reply(self):
                # Drain any request body so the client doesn't block on write.
                length = int(self.headers.get("Content-Length") or 0)
                raw = b""
                try:
                    if length:
                        raw = self.rfile.read(length)
                    elif "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                        raw = self._read_chunked()
                except Exception:
                    pass
                with lock:
                    captured.append(
                        _CapturedRequest(
                            method=self.command,
                            path=self.path,
                            headers=dict(self.headers.items()),
                            body=raw,
                        )
                    )
                body = json.dumps(
                    {"error": {"type": "invalid_api_key", "message": "ucode test capture"}}
                ).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                with condition:
                    condition.notify_all()

            def _read_chunked(self) -> bytes:
                out = b""
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        # Consume optional trailers up to the final blank line.
                        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                            pass
                        return out
                    out += self.rfile.read(size)
                    self.rfile.readline()  # CRLF after chunk data

            def do_GET(self):  # noqa: N802
                self._record_and_reply()

            def do_POST(self):  # noqa: N802
                self._record_and_reply()

            def log_message(self, format, *args):  # noqa: A002
                # Silence the default stderr access log.
                pass

        # Bind to an ephemeral port on localhost.
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    def clear_requests(self) -> None:
        with self._lock:
            self.requests.clear()

    def first_request_with_path_prefix(
        self, prefix: str, body_contains: str | None = None
    ) -> _CapturedRequest | None:
        with self._lock:
            snapshot = list(self.requests)
        for req in snapshot:
            if not req.path.startswith(prefix):
                continue
            if body_contains is not None and body_contains not in req.body.decode(errors="replace"):
                continue
            return req
        return None


def _opencode_dependency_version(binary: str) -> str:
    path = Path(binary)
    manifests = (
        path.resolve().parent.parent / "package.json",
        path.parent / "node_modules/opencode-ai/package.json",
    )
    for manifest in manifests:
        if manifest.is_file():
            package = json.loads(manifest.read_text(encoding="utf-8"))
            version = package.get("version")
            if (
                package.get("name") == "opencode-ai"
                and isinstance(version, str)
                and re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version)
            ):
                return version
    return agent_version.__wrapped__(binary)


@pytest.mark.parametrize("layout", ["package-bin", "global-shim"])
@pytest.mark.parametrize("version", ["1.19.6", "1.19.6-beta.1+build.2"])
def test_opencode_dependency_version_uses_npm_metadata(tmp_path, layout, version):
    package = tmp_path / "node_modules" / "opencode-ai"
    (package / "bin").mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": "opencode-ai", "version": version}))
    binary = package / "bin" / "opencode" if layout == "package-bin" else tmp_path / "opencode.cmd"
    binary.touch()
    assert _opencode_dependency_version(str(binary)) == version


def test_opencode_dependency_version_uses_native_probe_without_npm_metadata(tmp_path, monkeypatch):
    binary = tmp_path / "opencode"
    binary.touch()
    monkeypatch.setattr(
        agent_version, "__wrapped__", lambda value: "2.0.0" if value == str(binary) else "unknown"
    )
    assert _opencode_dependency_version(str(binary)) == "2.0.0"


@pytest.fixture
def opencode_dependency_setup(tmp_path, monkeypatch):
    package = tmp_path / "node_modules" / "opencode-ai"
    (package / "bin").mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"name": "opencode-ai", "version": "1.2.3"}))
    opencode = package / "bin" / "opencode"
    opencode.touch()
    npm = tmp_path / ("npm.cmd" if os.name == "nt" else "npm")
    original_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name, *args, **kwargs: (
            str(npm)
            if name == "npm"
            else str(opencode)
            if name == "opencode"
            else original_which(name, *args, **kwargs)
        ),
    )
    base = tmp_path / "worker"
    base.mkdir()

    class Factory:
        def getbasetemp(self):
            return base

    return npm, base, Factory()


@pytest.mark.parametrize(
    ("prefix", "expected_code"),
    [
        ("npm ERR!", "E401"),
        ("npm error", "E401"),
        ("unexpected", "unavailable"),
        ("timeout", "timed out"),
    ],
)
def test_opencode_dependency_setup_reports_safe_npm_failure(
    opencode_dependency_setup, monkeypatch, prefix, expected_code
):
    npm, base, factory = opencode_dependency_setup
    if os.name == "nt":
        npm.write_text(
            f"@echo {prefix} code E401 1>&2\r\n@echo private-npm-value 1>&2\r\n@exit /b 1\r\n"
        )
    else:
        npm.write_text(
            f"#!/bin/sh\necho '{prefix} code E401' >&2\necho private-npm-value >&2\nexit 1\n"
        )
        npm.chmod(0o755)
    if prefix == "timeout":

        def timed_out(args, **kwargs):
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])

        monkeypatch.setattr(subprocess_cross_os, "run", timed_out)

    with pytest.raises(RuntimeError, match=expected_code) as failure:
        opencode_dependencies.__wrapped__(factory, "master")
    detail = str(failure.value)
    marker = (base / "opencode-dependencies" / "setup-result").read_text()
    assert expected_code in detail and expected_code in marker
    assert "private-npm-value" not in detail + marker
    npm.unlink()
    with pytest.raises(AssertionError, match=expected_code) as repeated:
        opencode_dependencies.__wrapped__(factory, "master")
    assert "private-npm-value" not in str(repeated.value)


@pytest.mark.parametrize(
    ("code", "exhaust"), [("ENOTFOUND", False), ("EAI_AGAIN", False), ("ENOTFOUND", True)]
)
def test_opencode_dependency_setup_retries_dns_failure(
    tmp_path, opencode_dependency_setup, monkeypatch, code, exhaust
):
    npm, base, factory = opencode_dependency_setup
    delays = runpy.run_path(str(Path(__file__).parents[1] / "scripts/ci_npm_install.py"))[
        "DNS_RETRY_DELAYS_SECONDS"
    ]
    failures = len(delays) + 1 if exhaust else 1
    counter = tmp_path / "attempts"
    script = tmp_path / "npm_stub.py"
    script.write_text(
        "import pathlib, sys\n"
        f"path = pathlib.Path({str(counter)!r})\n"
        "count = int(path.read_text()) + 1 if path.exists() else 1\n"
        "path.write_text(str(count))\n"
        f"if count <= {failures}:\n"
        f"    print('npm error code {code}', file=sys.stderr)\n"
        "    sys.exit(1)\n"
    )
    if os.name == "nt":
        npm.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        npm.write_text(f"#!{sys.executable}\n" + script.read_text())
        npm.chmod(0o755)
    from types import SimpleNamespace

    sleeps = []
    monkeypatch.setattr(
        sys.modules[__name__],
        "time",
        SimpleNamespace(monotonic=time.monotonic, sleep=sleeps.append),
    )
    if exhaust:
        with pytest.raises(RuntimeError, match=code):
            opencode_dependencies.__wrapped__(factory, "master")
        directory = base / "opencode-dependencies"
        assert code in (directory / "setup-result").read_text()
        assert int(counter.read_text()) == len(delays) + 1 and sleeps == list(delays)
    else:
        directory = opencode_dependencies.__wrapped__(factory, "master")
        assert counter.read_text() == "2" and sleeps == list(delays[:1])
        assert (directory / "setup-result").read_text() == "ok"


def test_opencode_dependency_retries_share_the_original_deadline(
    opencode_dependency_setup, monkeypatch
):
    from types import SimpleNamespace

    _, base, factory = opencode_dependency_setup
    now = [0.0]
    timeouts = []
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    def fail(command, **kwargs):
        remaining = kwargs["timeout"]
        timeouts.append(remaining)
        if len(timeouts) == 1:
            now[0] += 6
            raise subprocess.CalledProcessError(1, command, stderr=b"npm error code ENOTFOUND\n")
        now[0] += remaining
        raise subprocess.TimeoutExpired(command, remaining)

    monkeypatch.setattr(
        sys.modules[__name__], "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    )
    monkeypatch.setattr(subprocess_cross_os, "run", fail)
    with pytest.raises(RuntimeError, match="timed out after 20s"):
        opencode_dependencies.__wrapped__(factory, "master")
    assert len(timeouts) == 2 and 0 < timeouts[1] < timeouts[0] <= 20
    assert 0 < sum(sleeps) < 20 and now[0] == 20
    assert "timed out after 20s" in (base / "opencode-dependencies/setup-result").read_text()


@pytest.fixture(scope="session")
def opencode_dependencies(tmp_path_factory, worker_id):
    _require_binary("opencode")
    npm = shutil.which("npm")
    assert npm, "npm is required to prepare OpenCode's plugin"
    binary = shutil.which("opencode")
    assert binary, "opencode is required to prepare its plugin"
    version = _opencode_dependency_version(binary)
    assert version != "unknown", "could not determine the installed OpenCode version"
    base = tmp_path_factory.getbasetemp()
    root = base if worker_id == "master" else base.parent
    directory = root / "opencode-dependencies"
    directory.mkdir(exist_ok=True)
    marker = directory / "setup-result"
    with (directory / "setup.lock").open("a+b") as lock:
        acquire_exclusive_file_lock(lock)
        try:
            if not marker.exists():
                marker.write_text("failed")
                command = [
                    npm,
                    "install",
                    "--prefix",
                    str(directory),
                    "--no-audit",
                    "--no-fund",
                    "--fetch-retries=0",
                    f"@opencode-ai/plugin@{version}",
                ]
                retry = runpy.run_path(str(Path(__file__).parents[1] / "scripts/ci_npm_install.py"))
                delays = retry["DNS_RETRY_DELAYS_SECONDS"]
                # Keep all retries inside the fixture's original 20-second limit.
                deadline = time.monotonic() + 20
                try:
                    for attempt in range(len(delays) + 1):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, 20)
                        try:
                            subprocess_cross_os.run(
                                command,
                                check=True,
                                capture_output=True,
                                stdin=subprocess.DEVNULL,
                                timeout=remaining,
                            )
                        except subprocess.CalledProcessError as error:
                            stderr = (error.stderr or b"").decode("utf-8", errors="replace")
                            if attempt == len(delays) or not retry["is_dns_error"](stderr):
                                raise
                            delay = delays[attempt]
                            if time.monotonic() + delay >= deadline:
                                raise
                            time.sleep(delay)
                        else:
                            break
                except subprocess.TimeoutExpired:
                    detail = "OpenCode dependency setup timed out after 20s"
                    marker.write_text(detail)
                    raise RuntimeError(detail) from None
                except subprocess.CalledProcessError as error:
                    stderr = (error.stderr or b"").decode("utf-8", errors="replace")
                    code = re.search(r"(?m)^npm (?:ERR!|error) code ([A-Z0-9_]{1,40})\s*$", stderr)
                    detail = f"OpenCode dependency setup failed: exit={error.returncode}, npm_code={code.group(1) if code else 'unavailable'}"
                    marker.write_text(detail)
                    raise RuntimeError(detail) from None
                marker.write_text("ok")
            result = marker.read_text()
            assert result == "ok", f"OpenCode dependency setup failed in another worker: {result}"
        finally:
            release_file_lock(lock)
    return directory


@pytest.fixture
def capture_server():
    server = _CaptureServer()
    server.start()
    yield server
    server.stop()


@pytest.fixture
def child_readiness(capture_server):
    ready = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(204)
            self.end_headers()
            with capture_server.condition:
                ready.set()
                capture_server.condition.notify_all()

        def log_message(self, format, *args):  # noqa: A002
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", ready
        finally:
            server.shutdown()
            thread.join()


def _expected_ua(agent_name: str, binary: str) -> str:
    return ucode_user_agent(ug_version(), f"{agent_name}/{agent_version(binary)}")


def _assert_ua(req: _CapturedRequest, expected: str) -> None:
    # http.server lowercases header lookup keys; check both common spellings.
    ua = req.headers.get("User-Agent") or req.headers.get("user-agent")
    assert ua == expected, f"User-Agent mismatch.\n  got:      {ua!r}\n  expected: {expected!r}"


def _header(req: _CapturedRequest, name: str) -> str | None:
    for key, value in req.headers.items():
        if key.casefold() == name.casefold():
            return value
    return None


_CAPTURE_TIMEOUT_SECONDS = 20


def _run_until_first_request(
    cmd: list[str],
    env: dict[str, str],
    server: _CaptureServer,
    prefix: str,
    timeout: float = _CAPTURE_TIMEOUT_SECONDS,
    *,
    startup_event: threading.Event | None = None,
) -> subprocess.CompletedProcess | None:
    """Stop the agent after the relevant wire request, or report an early exit or timeout."""
    server.timeout_output = None
    server.redaction_env = env
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(
            cmd,
            env=env,
            stdout=stdout,
            stderr=stderr,
            stdin=subprocess.DEVNULL,
            **process_group_options(),
        )

        def notify_exit():
            process.wait()
            with server.condition:
                server.condition.notify_all()

        threading.Thread(target=notify_exit, daemon=True).start()
        with server.condition:
            started = startup_event is None or server.condition.wait_for(
                lambda: startup_event.is_set() or process.poll() is not None,
                timeout=_CAPTURE_TIMEOUT_SECONDS,
            )
            if started:
                ready = server.condition.wait_for(
                    lambda: (
                        server.first_request_with_path_prefix(prefix) is not None
                        or process.poll() is not None
                    ),
                    timeout=timeout,
                )
            else:
                ready = False
        stop_process(process)
        stdout.seek(0)
        stderr.seek(0)
        out, err = stdout.read(), stderr.read()
        if not ready:
            server.timeout_output = (
                redact_text(out.decode("utf-8", errors="replace"), env),
                redact_text(err.decode("utf-8", errors="replace"), env),
            )
            return None
        return subprocess.CompletedProcess(cmd, process.returncode, out, err)


def test_capture_timeout_preserves_redacted_child_output(capture_server, child_readiness):
    ready_url, ready = child_readiness
    script = (
        "import sys, time, urllib.request; "
        "print('failure synthetic-secret', file=sys.stderr, flush=True); "
        f"urllib.request.urlopen({ready_url!r}); "
        "time.sleep(10)"
    )
    env = {**os.environ, "DATABRICKS_BEARER": "synthetic-secret"}
    result = _run_until_first_request(
        [sys.executable, "-c", script],
        env,
        capture_server,
        "/wanted",
        timeout=2,
        startup_event=ready,
    )
    assert result is None
    message = _no_request_msg(capture_server, result)
    assert "failure <redacted>" in message
    assert "synthetic-secret" not in message


def test_capture_early_exit_redacts_child_output(capture_server):
    script = "import sys; print('failure synthetic-secret', file=sys.stderr); sys.exit(1)"
    env = {**os.environ, "DATABRICKS_BEARER": "synthetic-secret"}
    result = _run_until_first_request(
        [sys.executable, "-c", script], env, capture_server, "/wanted"
    )
    assert result is not None and result.returncode == 1
    message = _no_request_msg(capture_server, result)
    assert "failure <redacted>" in message
    assert "synthetic-secret" not in message


def test_capture_stops_agent_after_the_matching_request(capture_server, child_readiness):
    ready_url, ready = child_readiness
    script = (
        "import time, urllib.error, urllib.request\n"
        f"urllib.request.urlopen({ready_url!r})\n"
        "for path in ('/other', '/wanted'):\n"
        f"    url = {capture_server.base_url!r} + path\n"
        "    try: urllib.request.urlopen(url)\n"
        "    except urllib.error.HTTPError: pass\n"
        "time.sleep(60)\n"
    )
    result = _run_until_first_request(
        [sys.executable, "-c", script],
        os.environ.copy(),
        capture_server,
        "/wanted",
        timeout=2,
        startup_event=ready,
    )
    assert result is not None, _no_request_msg(capture_server, result)
    assert [request.path for request in capture_server.requests] == ["/other", "/wanted"]


def test_capture_request_deadline_starts_after_child_readiness(capture_server, child_readiness):
    ready_url, ready = child_readiness
    script = (
        "import time, urllib.error, urllib.request\n"
        "time.sleep(2.2)\n"
        f"urllib.request.urlopen({ready_url!r})\n"
        f"try: urllib.request.urlopen({(capture_server.base_url + '/wanted')!r})\n"
        "except urllib.error.HTTPError: pass\n"
        "time.sleep(60)\n"
    )
    result = _run_until_first_request(
        [sys.executable, "-c", script],
        os.environ.copy(),
        capture_server,
        "/wanted",
        timeout=2,
        startup_event=ready,
    )
    assert result is not None, _no_request_msg(capture_server, result)
    assert [request.path for request in capture_server.requests] == ["/wanted"]


def test_capture_does_not_wait_for_a_detached_child_holding_output(
    tmp_path, capture_server, child_readiness
):
    ready_url, ready = child_readiness
    release = threading.Event()
    child_ready = tmp_path / "child-ready"

    class HoldChild(BaseHTTPRequestHandler):
        def do_GET(self):
            release.wait(10)
            self.send_response(204)
            self.end_headers()

        def log_message(self, *args):
            pass

    completed = threading.Event()
    result = []
    with ThreadingHTTPServer(("127.0.0.1", 0), HoldChild) as hold_server:
        hold_thread = threading.Thread(target=hold_server.serve_forever, daemon=True)
        hold_thread.start()
        child = (
            "import pathlib, socket; "
            f"s = socket.create_connection(('127.0.0.1', {hold_server.server_port}), timeout=2); "
            "s.settimeout(None); s.sendall(b'GET / HTTP/1.0\\r\\n\\r\\n'); "
            f"pathlib.Path({str(child_ready)!r}).touch(); "
            "s.recv(1)"
        )
        script = (
            "import os, pathlib, subprocess, sys, time, urllib.error, urllib.request\n"
            "options = {'start_new_session': True} if os.name == 'posix' else {'creationflags': 8}\n"
            f"subprocess.Popen([sys.executable, '-c', {child!r}], **options)\n"
            f"while not pathlib.Path({str(child_ready)!r}).exists(): time.sleep(0.01)\n"
            f"urllib.request.urlopen({ready_url!r})\n"
            f"try: urllib.request.urlopen({(capture_server.base_url + '/wanted')!r})\n"
            "except urllib.error.HTTPError: pass\n"
            "time.sleep(60)\n"
        )

        def run():
            try:
                result.append(
                    _run_until_first_request(
                        [sys.executable, "-c", script],
                        os.environ.copy(),
                        capture_server,
                        "/wanted",
                        timeout=2,
                        startup_event=ready,
                    )
                )
            finally:
                with capture_server.condition:
                    completed.set()
                    capture_server.condition.notify_all()

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        try:
            with capture_server.condition:
                capture_server.condition.wait_for(
                    lambda: ready.is_set() or completed.is_set(), timeout=_CAPTURE_TIMEOUT_SECONDS
                )
            finished_without_child = ready.is_set() and completed.wait(3)
        finally:
            release.set()
            worker.join(timeout=5)
            hold_server.shutdown()
            hold_thread.join(timeout=2)
    assert finished_without_child, "capture waited for detached child output handles"
    assert result and result[0] is not None
    assert capture_server.first_request_with_path_prefix("/wanted") is not None


def _no_request_msg(server: _CaptureServer, result: subprocess.CompletedProcess | None) -> str:
    if result is None:
        stdout, stderr = server.timeout_output or ("", "")
        return (
            "Agent timed out before any request reached the capture server.\n"
            f"  stderr: {stderr[:600]!r}\n  stdout: {stdout[:300]!r}"
        )
    stderr = redact_text((result.stderr or b"").decode(errors="replace"), server.redaction_env)[
        :600
    ]
    stdout = redact_text((result.stdout or b"").decode(errors="replace"), server.redaction_env)[
        :300
    ]
    return (
        f"No request reached the capture server.\n"
        f"  paths: {[r.path for r in server.requests]}\n"
        f"  rc:    {result.returncode}\n"
        f"  stderr: {stderr!r}\n"
        f"  stdout: {stdout!r}"
    )


# ---------------------------------------------------------------------------
# Per-agent tests
# ---------------------------------------------------------------------------


class TestClaudeUserAgent:
    def test_user_agent_arrives_at_gateway(self, tmp_path, monkeypatch, capture_server):
        import ucode.config_io as config_io_mod
        from ucode.agents import claude

        _require_binary("claude")
        config_dir = tmp_path / "claude_config"
        config_dir.mkdir()
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", config_dir / "settings.json")
        monkeypatch.setattr(claude, "CLAUDE_BACKUP_PATH", tmp_path / "claude.backup.json")

        # Render the overlay against the capture server (treated as the workspace).
        # render_overlay just builds the env block; we write it ourselves to
        # avoid the apiKeyHelper / save_state plumbing.
        overlay, _ = claude.render_overlay(capture_server.base_url, "test-model")
        claude.CLAUDE_SETTINGS_PATH.write_text(json.dumps(overlay), encoding="utf-8")
        env = {
            **os.environ,
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "ANTHROPIC_API_KEY": "test-key-not-real",
            **overlay["env"],
        }

        result = _run_until_first_request(
            claude.validate_cmd("claude"), env, capture_server, "/ai-gateway/anthropic"
        )

        req = capture_server.first_request_with_path_prefix("/ai-gateway/anthropic")
        assert req is not None, _no_request_msg(capture_server, result)
        _assert_ua(req, _expected_ua("claude", "claude"))

    def test_managed_http_header_arrives_at_gateway(self, tmp_path, monkeypatch, capture_server):
        import ucode.config_io as config_io_mod
        from ucode.agents import claude

        _require_binary("claude")
        config_dir = tmp_path / "claude_config"
        config_dir.mkdir()
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(claude, "CLAUDE_SETTINGS_PATH", config_dir / "settings.json")
        monkeypatch.setattr(claude, "CLAUDE_BACKUP_PATH", tmp_path / "claude.backup.json")

        overlay, _ = claude.render_overlay(
            capture_server.base_url,
            "test-model",
            managed_http_headers={"x-databricks-workspace": "eng-ml-inference"},
        )
        claude.CLAUDE_SETTINGS_PATH.write_text(json.dumps(overlay), encoding="utf-8")
        env = {
            **os.environ,
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "ANTHROPIC_API_KEY": "test-key-not-real",
            **overlay["env"],
        }

        result = _run_until_first_request(
            claude.validate_cmd("claude"), env, capture_server, "/ai-gateway/anthropic"
        )

        req = capture_server.first_request_with_path_prefix("/ai-gateway/anthropic")
        assert req is not None, _no_request_msg(capture_server, result)
        assert _header(req, "x-databricks-workspace") == "eng-ml-inference"


class TestCodexUserAgent:
    def test_user_agent_arrives_at_gateway(self, tmp_path, monkeypatch, capture_server):
        import ucode.config_io as config_io_mod
        from ucode.agents import codex

        _require_binary("codex")
        config_dir = tmp_path / "codex_home" / ".codex"
        config_dir.mkdir(parents=True)
        config_path = config_dir / "ucode.config.toml"

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "codex.backup.toml")

        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            codex.write_tool_config({"workspace": capture_server.base_url})

        # Keep the auth command independent of the developer's login state.
        env = {
            **os.environ,
            "CODEX_HOME": str(config_dir),
            "OPENAI_API_KEY": "test-key-not-real",
            "DATABRICKS_BEARER": "test-key-not-real",
        }
        result = _run_until_first_request(
            codex.validate_cmd("codex"), env, capture_server, "/ai-gateway/codex"
        )

        req = capture_server.first_request_with_path_prefix("/ai-gateway/codex")
        assert req is not None, _no_request_msg(capture_server, result)
        _assert_ua(req, _expected_ua("codex", "codex"))

    def test_managed_http_header_arrives_at_gateway(self, tmp_path, monkeypatch, capture_server):
        import ucode.config_io as config_io_mod
        from ucode.agents import codex

        _require_binary("codex")
        config_dir = tmp_path / "codex_home" / ".codex"
        config_dir.mkdir(parents=True)
        config_path = config_dir / "ucode.config.toml"

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(codex, "CODEX_CONFIG_PATH", config_path)
        monkeypatch.setattr(codex, "CODEX_BACKUP_PATH", tmp_path / "codex.backup.toml")

        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            codex.write_tool_config(
                {
                    "workspace": capture_server.base_url,
                    "codex_http_headers": {"x-databricks-workspace": "eng-ml-inference"},
                }
            )

        env = {
            **os.environ,
            "CODEX_HOME": str(config_dir),
            "OPENAI_API_KEY": "test-key-not-real",
            "DATABRICKS_BEARER": "test-key-not-real",
        }
        result = _run_until_first_request(
            codex.validate_cmd("codex"), env, capture_server, "/ai-gateway/codex"
        )

        req = capture_server.first_request_with_path_prefix("/ai-gateway/codex")
        assert req is not None, _no_request_msg(capture_server, result)
        assert _header(req, "x-databricks-workspace") == "eng-ml-inference"


class TestOpencodeUserAgent:
    def test_user_agent_arrives_at_gateway(
        self, tmp_path, monkeypatch, capture_server, opencode_dependencies
    ):
        import ucode.config_io as config_io_mod
        from ucode.agents import opencode

        _require_binary("opencode")
        # Redirect via XDG_CONFIG_HOME so the spawned opencode reads from
        # tmp_path instead of the developer's real ~/.config/opencode.
        xdg = tmp_path / "xdg"
        opencode_dir = xdg / "opencode"
        opencode_dir.mkdir(parents=True)
        for name in ("package.json", "package-lock.json"):
            shutil.copy2(opencode_dependencies / name, opencode_dir / name)
        shutil.copytree(opencode_dependencies / "node_modules", opencode_dir / "node_modules")
        monkeypatch.chdir(tmp_path)
        config_path = opencode_dir / "opencode.json"
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(opencode, "OPENCODE_CONFIG_PATH", config_path)
        monkeypatch.setattr(opencode, "OPENCODE_BACKUP_PATH", tmp_path / "opencode.backup.json")

        # Construct a state with localhost base URLs so render_overlay points
        # both providers at the capture server.
        state = {
            "workspace": capture_server.base_url,
            "opencode_models": {"anthropic": ["test-claude-model"]},
            "base_urls": {
                "opencode": {
                    "anthropic": f"{capture_server.base_url}/ai-gateway/anthropic/v1",
                    "gemini": f"{capture_server.base_url}/ai-gateway/gemini/v1beta",
                },
            },
        }
        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            mp.setattr(
                "ucode.agents.opencode.get_databricks_token",
                lambda ws, profile=None, **kwargs: "test-token",
            )
            opencode.write_tool_config(state, "test-claude-model", token="test-token")

        env = {
            **os.environ,
            "OAUTH_TOKEN": "test-token",
            "XDG_CONFIG_HOME": str(xdg),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_STATE_HOME": str(tmp_path / "state"),
            "OPENCODE_DISABLE_MODELS_FETCH": "1",
        }
        result = _run_until_first_request(
            opencode.validate_cmd("opencode"), env, capture_server, "/ai-gateway/anthropic"
        )

        req = capture_server.first_request_with_path_prefix("/ai-gateway/anthropic")
        assert req is not None, _no_request_msg(capture_server, result)
        # The Vercel AI SDK appends its own suffix to UA; ucode's prefix
        # appears at the front. Per upstream investigation, the AI SDK
        # prepends our value then suffixes "ai-sdk/anthropic/X
        # ai-sdk/provider-utils/X runtime/bun/X". We assert the prefix only.
        ua = req.headers.get("User-Agent") or req.headers.get("user-agent") or ""
        expected_prefix = _expected_ua("opencode", "opencode")
        assert ua.startswith(expected_prefix), (
            f"OpenCode UA missing ucode prefix.\n  got:    {ua!r}\n  prefix: {expected_prefix!r}"
        )


class TestGeminiUserAgent:
    def test_user_agent_arrives_at_gateway(self, tmp_path, monkeypatch, capture_server):
        import ucode.config_io as config_io_mod
        from ucode.agents import gemini

        _require_binary("gemini")
        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(gemini, "GEMINI_ENV_PATH", tmp_path / "ucode.env")
        monkeypatch.setattr(gemini, "GEMINI_BACKUP_PATH", tmp_path / "gemini-ucode-env.backup")
        monkeypatch.setattr(gemini, "GEMINI_HOME_DIR", tmp_path / ".gemini-home")
        monkeypatch.setattr(
            gemini, "GEMINI_SETTINGS_PATH", tmp_path / ".gemini-home" / ".gemini" / "settings.json"
        )
        # Run from tmp_path so Gemini sees an untrusted folder (the trust env
        # var built into build_runtime_env handles it).
        monkeypatch.chdir(tmp_path)

        env = gemini.build_runtime_env(capture_server.base_url, "test-model", "test-token")
        result = _run_until_first_request(
            gemini.validate_cmd("gemini"), env, capture_server, "/ai-gateway/gemini"
        )

        req = capture_server.first_request_with_path_prefix("/ai-gateway/gemini")
        assert req is not None, _no_request_msg(capture_server, result)
        _assert_ua(req, _expected_ua("gemini", "gemini"))


class TestPiUserAgent:
    def test_user_agent_arrives_at_gateway(self, tmp_path, monkeypatch, capture_server):
        import ucode.config_io as config_io_mod
        from ucode.agents import pi

        _require_binary("pi")
        pi_home = tmp_path / "pi-home"
        pi_dir = pi_home / ".pi" / "agent"
        config_path = pi_dir / "models.json"

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(pi, "PI_UCODE_HOME", pi_home)
        monkeypatch.setattr(pi, "PI_CONFIG_DIR", pi_dir)
        monkeypatch.setattr(pi, "PI_CONFIG_PATH", config_path)
        monkeypatch.setattr(pi, "PI_SETTINGS_PATH", pi_dir / "settings.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_BACKUP_PATH", tmp_path / "pi-settings.backup.json")
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", tmp_path / "pi.backup.json")

        state = {
            "workspace": capture_server.base_url,
            "claude_models": {"sonnet": "test-claude-model"},
            "codex_models": [],
            "gemini_models": [],
            "base_urls": {
                "pi": {
                    "claude": f"{capture_server.base_url}/ai-gateway/anthropic",
                    "openai": f"{capture_server.base_url}/ai-gateway/codex/v1",
                    "gemini": f"{capture_server.base_url}/ai-gateway/gemini/v1beta",
                },
            },
        }
        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            mp.setattr(
                "ucode.agents.pi.get_databricks_token",
                lambda ws, profile=None, **kwargs: "test-token",
            )
            pi.write_tool_config(state, "test-claude-model", token="test-token")

        monkeypatch.delenv("PI_CACHE_RETENTION", raising=False)
        env = pi.build_runtime_env("test-token")
        # Pi now resolves its apiKey by running `ucode auth-token`. The static
        # bearer short-circuit gives that command something to print without a
        # real workspace behind the capture server.
        env["DATABRICKS_BEARER"] = "test-token"
        result = _run_until_first_request(
            pi.validate_cmd("pi"), env, capture_server, "/ai-gateway/anthropic"
        )

        req = capture_server.first_request_with_path_prefix("/ai-gateway/anthropic")
        assert req is not None, _no_request_msg(capture_server, result)
        _assert_ua(req, _expected_ua("pi", "pi"))
        assert _header(req, "x-session-affinity"), "missing x-session-affinity header"

        def _cache_controls(node):
            if isinstance(node, dict):
                if isinstance(node.get("cache_control"), dict):
                    yield node["cache_control"]
                for v in node.values():
                    yield from _cache_controls(v)
            elif isinstance(node, list):
                for v in node:
                    yield from _cache_controls(v)

        payload = json.loads(req.body)
        assert any(cc.get("ttl") == "1h" for cc in _cache_controls(payload)), req.body[:500]

    def test_prompt_cache_retention_on_wire(self, tmp_path, monkeypatch, capture_server):
        import ucode.config_io as config_io_mod
        from ucode.agents import pi

        _require_binary("pi")
        pi_home = tmp_path / "pi-home"
        pi_dir = pi_home / ".pi" / "agent"

        monkeypatch.setattr(config_io_mod, "APP_DIR", tmp_path)
        monkeypatch.setattr(pi, "PI_UCODE_HOME", pi_home)
        monkeypatch.setattr(pi, "PI_CONFIG_DIR", pi_dir)
        monkeypatch.setattr(pi, "PI_CONFIG_PATH", pi_dir / "models.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_PATH", pi_dir / "settings.json")
        monkeypatch.setattr(pi, "PI_SETTINGS_BACKUP_PATH", tmp_path / "pi-settings.backup.json")
        monkeypatch.setattr(pi, "PI_BACKUP_PATH", tmp_path / "pi.backup.json")

        gpt, oss = "system.ai.gpt-5", "system.ai.gpt-oss-120b"
        state = {
            "workspace": capture_server.base_url,
            "claude_models": {},
            "codex_models": [gpt, oss],
            "gemini_models": [],
            "base_urls": {
                "pi": {
                    "claude": f"{capture_server.base_url}/ai-gateway/anthropic",
                    "openai": f"{capture_server.base_url}/ai-gateway/codex/v1",
                    "gemini": f"{capture_server.base_url}/ai-gateway/gemini/v1beta",
                },
            },
        }
        with pytest.MonkeyPatch().context() as mp:
            mp.setattr("ucode.state.save_state", lambda s: None)
            mp.setattr(
                "ucode.agents.pi.get_databricks_token",
                lambda ws, profile=None, **kwargs: "test-token",
            )
            pi.write_tool_config(state, gpt, token="test-token")

        monkeypatch.delenv("PI_CACHE_RETENTION", raising=False)
        env = pi.build_runtime_env("test-token")
        env["DATABRICKS_BEARER"] = "test-token"

        bodies: dict[str, str] = {}
        prefix = "/ai-gateway/codex/v1"
        for model in (gpt, oss):
            # Both models share the route, and the run stops at the first request on it, so the
            # second run must not see the first run's request.
            capture_server.clear_requests()
            cmd = [*pi.validate_cmd("pi"), "--model", f"databricks-openai/{model}"]
            result = _run_until_first_request(cmd, env, capture_server, prefix)
            req = capture_server.first_request_with_path_prefix(
                prefix, body_contains=model.split(".")[-1]
            )
            assert req is not None, _no_request_msg(capture_server, result)
            bodies[model] = req.body.decode(errors="replace")

        assert '"prompt_cache_retention":"24h"' in bodies[gpt].replace(" ", ""), bodies[gpt][:300]
        assert '"prompt_cache_retention"' not in bodies[oss].replace(" ", ""), bodies[oss][:300]
