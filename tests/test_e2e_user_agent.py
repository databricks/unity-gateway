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

    def __init__(self, method: str, path: str, headers: dict[str, str]):
        self.method = method
        self.path = path
        self.headers = headers


class _CaptureServer:
    """HTTP server that records every inbound request's method/path/headers
    and replies 401 with a JSON error so the agent fails fast and exits."""

    def __init__(self):
        self.requests: list[_CapturedRequest] = []
        self.timeout_output: tuple[str, str] | None = None
        self.redaction_env: dict[str, str] = {}
        self.condition = threading.Condition()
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

        class Handler(BaseHTTPRequestHandler):
            def _record_and_reply(self):
                # Drain any request body so the client doesn't block on write.
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    try:
                        self.rfile.read(length)
                    except Exception:
                        pass
                captured.append(
                    _CapturedRequest(
                        method=self.command,
                        path=self.path,
                        headers=dict(self.headers.items()),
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

    def first_request_with_path_prefix(self, prefix: str) -> _CapturedRequest | None:
        for req in self.requests:
            if req.path.startswith(prefix):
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


# ---------------------------------------------------------------------------
# ug-journey tests: real `ug` CLI subprocesses against a local fake workspace.
#
# These replaced the monkeypatched per-agent header tests: no monkeypatch, no
# in-process patching. State and agent homes are isolated through the child
# process's real environment (HOME/CODEX_HOME redirects), the same way the
# integration suite drives an installed binary. Each test asserts what an
# operator could observe: the requests ug actually puts on the wire.
# ---------------------------------------------------------------------------


def _ug_binary() -> str:
    """The `ug` console script beside the running interpreter, as CI's venv provides."""
    binary = Path(sys.executable).with_name("ug")
    if not binary.is_file():
        pytest.skip("`ug` console script is not installed next to the test interpreter")
    return str(binary)


def _journey_env(home: Path, **extra: str) -> dict[str, str]:
    """A child environment with an isolated home and no inherited launch headers."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key != "UG_HEADERS" and key != "UCODE_MANAGED_CONFIG_STUB"
    }
    env.update(
        HOME=str(home),
        DATABRICKS_BEARER="test-key-not-real",
        UG_SKIP_OS_SETTINGS="1",
        NO_COLOR="1",
    )
    env.update(extra)
    return env


class _FakeWorkspaceServer:
    """Local HTTP server standing in for a workspace host.

    ``routes`` maps a path substring to the list of canned replies served in
    order (the last one repeats): ``(status, body, extra headers)``. Records
    ``(arrival time, path, headers)`` for every request so tests can assert on
    retries, pagination and selector headers.
    """

    def __init__(self, routes: dict[str, list[tuple[int, bytes, dict[str, str]]]]):
        self.routes = {key: list(value) for key, value in routes.items()}
        self.records: list[tuple[float, str, dict[str, str]]] = []
        self.condition = threading.Condition()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self):
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                status, body, extra = server.reply_for(self.path)
                self.send_response(status)
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                with server.condition:
                    server.records.append((time.monotonic(), self.path, dict(self.headers.items())))
                    server.condition.notify_all()

            do_GET = _reply
            do_POST = _reply

            def log_message(self, *args):
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def reply_for(self, path: str) -> tuple[int, bytes, dict[str, str]]:
        """The canned reply for ``path``: the first matching route's next entry."""
        for key, replies in self.routes.items():
            if key in path:
                return replies.pop(0) if len(replies) > 1 else replies[0]
        return 200, b"{}", {}

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def requests_to(self, path_substring: str) -> list[tuple[float, str, dict[str, str]]]:
        return [record for record in self.records if path_substring in record[1]]

    def wait_for(self, count: int, path_substring: str, timeout: float = 90.0) -> None:
        """Block until ``count`` requests hit ``path_substring`` or the timeout passes."""
        with self.condition:
            self.condition.wait_for(
                lambda: len(self.requests_to(path_substring)) >= count, timeout=timeout
            )


class TestUgLaunchHeaders:
    def test_launch_headers_reach_the_wire_and_the_inherited_coding_agent_is_dropped(
        self, tmp_path, capture_server
    ):
        """A `ug codex` launch forwards valid UG_HEADERS lines only.

        The inherited coding-agent header names whatever launched ug, not this
        launch's agent, so it must be dropped (case-insensitively) before the
        request goes out; invalid header names and control-character values are
        skipped rather than poisoning the request.
        """
        _require_binary("codex")
        home = tmp_path / "home"
        home.mkdir()
        env = _journey_env(
            home,
            CODEX_HOME=str(home / ".codex"),
            UG_HEADERS=(
                "Databricks-Custom-Coding-Agent: parent-session\n"
                "databricks-custom-coding-agent: parent-variant\n"
                "X-Ug-Launch-Header: launch-value\n"
                "Bad Header\tName: invalid\n"
                "X-Ug-Launch-Header: bad\x7fvalue\n"
            ),
        )
        result = _run_until_first_request(
            [_ug_binary(), "codex", "--workspace", capture_server.base_url, "--skip-preflight"],
            env,
            capture_server,
            "/api/ai-gateway/v2/coding-agent-configs",
        )

        req = capture_server.first_request_with_path_prefix(
            "/api/ai-gateway/v2/coding-agent-configs"
        )
        assert req is not None, _no_request_msg(capture_server, result)
        assert _header(req, "X-Ug-Launch-Header") == "launch-value"
        # The inherited coding agent never reaches the gateway, whatever its casing.
        assert _header(req, "databricks-custom-coding-agent") is None
        # Invalid names and control-character values never make it onto the wire.
        for name in req.headers:
            assert " " not in name and "\t" not in name, f"invalid header name sent: {name!r}"

    def test_launch_header_lines_override_inherited_lines_per_name(self, tmp_path, capture_server):
        """`--header` beats an inherited line of the same name, and within UG_HEADERS a
        later line beats an earlier one in any casing — one value each on the wire."""
        _require_binary("codex")
        home = tmp_path / "home"
        home.mkdir()
        env = _journey_env(
            home,
            CODEX_HOME=str(home / ".codex"),
            UG_HEADERS=(
                "X-Ug-Shared: from-parent\n"
                "X-Ug-Case-Note: first-value\n"
                "x-ug-case-note: second-value\n"
            ),
        )
        result = _run_until_first_request(
            [
                _ug_binary(),
                "--header",
                "X-Ug-Shared: from-launch-flag",
                "codex",
                "--workspace",
                capture_server.base_url,
                "--skip-preflight",
            ],
            env,
            capture_server,
            "/api/ai-gateway/v2/coding-agent-configs",
        )
        req = capture_server.first_request_with_path_prefix(
            "/api/ai-gateway/v2/coding-agent-configs"
        )
        assert req is not None, _no_request_msg(capture_server, result)
        assert _header(req, "X-Ug-Shared") == "from-launch-flag"
        assert _header(req, "x-ug-case-note") == "second-value"

    def test_an_invalid_header_flag_fails_the_launch(self, tmp_path, capture_server):
        """`ug --header` rejects a malformed line up front instead of launching with it."""
        _require_binary("codex")
        home = tmp_path / "home"
        home.mkdir()
        result = subprocess.run(
            [
                _ug_binary(),
                "--header",
                "Bad Header: x",
                "codex",
                "--workspace",
                capture_server.base_url,
                "--skip-preflight",
            ],
            env=_journey_env(home, CODEX_HOME=str(home / ".codex")),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        output = result.stdout + result.stderr
        assert result.returncode == 1, output
        assert "--header #1" in output, output


class TestManagedCodexCatalogRetry:
    def test_rate_limited_schema_catalog_fetch_is_retried_and_honors_retry_after(self, tmp_path):
        """A workspace rate-limiting schema model discovery is retried, paced by Retry-After.

        The managed config's `system.ai.*` wildcard expands through the Codex
        model catalog endpoint, the one discovery call with a retry budget; a
        429 with `Retry-After: 3` must produce a second attempt about three
        seconds later, not give up and not fall back to workspace discovery.
        """
        _require_binary("codex")
        server = _FakeWorkspaceServer(
            {
                "/ai-gateway/codex/v1/models": [
                    (
                        429,
                        json.dumps({"error": "too many requests"}).encode(),
                        {"Retry-After": "3"},
                    ),
                    (200, json.dumps({"models": [{"slug": "gpt-x"}]}).encode(), {}),
                ],
                "model-services": [(200, b'{"model_services": []}', {})],
            }
        )
        try:
            home = tmp_path / "home"
            home.mkdir()
            stub = tmp_path / "managed-stub.json"
            stub.write_text(
                json.dumps(
                    {
                        "spec_version": 1,
                        "default_agent": "CODING_AGENT_CODEX",
                        "enabled_agents": [
                            {
                                "agent": "CODING_AGENT_CODEX",
                                "config": {
                                    "models": {"sources": ["system.ai.*"]},
                                    "default_models": {"default_model": "gpt-x"},
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            env = _journey_env(home, UCODE_MANAGED_CONFIG_STUB=str(stub))
            process = subprocess.Popen(
                [
                    _ug_binary(),
                    "configure",
                    "--agents",
                    "codex",
                    "--skip-upgrade",
                    "--workspace",
                    server.base_url,
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            try:
                output, _ = process.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                process.kill()
                output, _ = process.communicate()
                pytest.fail(f"`ug configure` did not finish against the fake workspace:\n{output}")

            attempts = server.requests_to("/ai-gateway/codex/v1/models")
            assert len(attempts) >= 2, (
                "the 429 was not retried; ug gave up on the schema model catalog after one "
                f"attempt.\nug configure output:\n{output}"
            )
            gap = attempts[1][0] - attempts[0][0]
            assert gap >= 2.0, (
                f"the retry fired after only {gap:.2f}s; the server's Retry-After: 3 was "
                f"ignored.\nug configure output:\n{output}"
            )
            assert "Could not expand managed model source" not in output, output
        finally:
            server.stop()


class TestAppsPagination:
    def test_apps_listing_walks_every_page_and_selects_the_workspace(self, tmp_path):
        """`ug mcp add` with an app selector reads the whole apps listing, page by page.

        On a multi-workspace host the listing goes over HTTP with the workspace
        selector headers, and a `next_page_token` must produce the follow-up
        request — an app published on a later page stays selectable.
        """
        _require_binary("codex")
        server = _FakeWorkspaceServer(
            {
                "/.well-known/databricks-config": [(200, b'{"host_type": "unified"}', {})],
                "/api/2.0/apps": [
                    (
                        200,
                        json.dumps(
                            {
                                "apps": [{"name": "mcp-app-one", "url": "http://127.0.0.1:9/app"}],
                                "next_page_token": "page-2",
                            }
                        ).encode(),
                        {},
                    ),
                    (
                        200,
                        json.dumps(
                            {"apps": [{"name": "mcp-app-two", "url": "http://127.0.0.1:9/app"}]}
                        ).encode(),
                        {},
                    ),
                ],
            }
        )
        try:
            home = tmp_path / "home"
            home.mkdir()
            env = _journey_env(home)
            result = subprocess.run(
                [
                    _ug_binary(),
                    "mcp",
                    "add",
                    "--names",
                    "app:mcp-app-two",
                    "--agents",
                    "codex",
                    "--workspace",
                    f"{server.base_url}?w=123",
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            output = result.stdout + result.stderr
            attempts = server.requests_to("/api/2.0/apps")
            assert len(attempts) == 2, (
                f"expected the apps listing to request both pages, saw {len(attempts)} "
                f"request(s): {[a[1] for a in attempts]}\nug mcp add output:\n{output}"
            )
            assert "page_token=page-2" in attempts[1][1], (
                f"the second page was requested without the continuation token: {attempts[1][1]}"
            )
            for _, _, headers in attempts:
                folded = {name.casefold(): value for name, value in headers.items()}
                assert folded.get("x-databricks-workspace-id") == "123", (
                    f"the apps listing went out without the workspace selector headers: {headers}"
                )
                assert folded.get("x-databricks-org-id") == "123", headers
            assert "not in the discovered app list" not in output, output
            assert result.returncode == 0, output
        finally:
            server.stop()


class TestModelServiceListing:
    """`ug configure` against a fake workspace: listing pagination, retries and family picks."""

    def test_walks_pages_retries_and_picks_each_familys_newest_model(self, tmp_path):
        """Model-service discovery pages through next_page_token, retries a transient
        failure, and picks each Claude family's newest id."""
        _require_binary("codex")
        listing = [
            # A transient 500 on the first attempt: the page walk retries it.
            (500, b'{"error": "transient"}', {}),
            (
                200,
                json.dumps(
                    {
                        "model_services": [
                            {"name": "system.ai.claude-opus-4-5"},
                            {"name": "system.ai.claude-opus-4-8"},
                        ],
                        "next_page_token": "page-2",
                    }
                ).encode(),
                {},
            ),
            (
                200,
                json.dumps({"model_services": [{"name": "system.ai.gpt-x"}]}).encode(),
                {},
            ),
        ]
        server = _FakeWorkspaceServer(
            {
                # The schema-scoped walk (parent + filter) carries the scenario.
                "parent=": listing,
                # The unscoped metastore walk sees no services.
                "model-services": [(200, b'{"model_services": []}', {})],
            }
        )
        try:
            home = tmp_path / "home"
            home.mkdir()
            result = subprocess.run(
                [
                    _ug_binary(),
                    "configure",
                    "--agents",
                    "claude,codex",
                    "--skip-upgrade",
                    "--workspace",
                    server.base_url,
                ],
                env=_journey_env(home),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            output = result.stdout + result.stderr
            state = json.loads((home / ".ucode" / "state.json").read_text(encoding="utf-8"))
            # Discovery saves per-workspace state; take the only workspace's entry.
            (workspace_state,) = state["workspaces"].values()
            # The transient failure did not end discovery: the listing was retried.
            scoped = [r for r in server.requests_to("parent=") if "model-services" in r[1]]
            assert len(scoped) >= 2, (
                "the transient 500 was not retried; scoped listing attempts: "
                f"{[r[1] for r in scoped]}\nug configure output:\n{output}"
            )
            # The second page was requested with the continuation token.
            assert any("page_token=page-2" in r[1] for r in scoped), (
                f"the listing never requested the second page: {[r[1] for r in scoped]}"
            )
            # Claude keeps only the newest id of a family; codex keeps the page-2 model.
            claude_models = workspace_state.get("claude_models") or {}
            opus = [str(v) for v in claude_models.values()]
            assert any("claude-opus-4-8" in v for v in opus), (
                f"the newest opus id is missing from the saved state: {claude_models}\n"
                f"ug configure output:\n{output}"
            )
            assert not any("claude-opus-4-5" in v for v in opus), (
                f"an older opus id won the newest-model pick: {claude_models}"
            )
            assert any("gpt-x" in str(m) for m in workspace_state.get("codex_models") or []), (
                "a model published on the second listing page never reached the saved "
                f"codex models: {workspace_state.get('codex_models')}"
            )
        finally:
            server.stop()

    def test_stops_when_a_page_token_repeats(self, tmp_path):
        """A server repeating its own continuation token must end the walk, not loop forever."""
        _require_binary("codex")

        class _LoopingServer(_FakeWorkspaceServer):
            def reply_for(self, path: str) -> tuple[int, bytes, dict[str, str]]:
                if "parent=" in path and "model-services" in path:
                    name = "system.ai.gpt-loop" if "page_token" in path else "system.ai.gpt-first"
                    body = json.dumps(
                        {"model_services": [{"name": name}], "next_page_token": "loop"}
                    ).encode()
                    return 200, body, {}
                return 200, b"{}", {}

        server = _LoopingServer({})
        try:
            home = tmp_path / "home"
            home.mkdir()
            try:
                subprocess.run(
                    [
                        _ug_binary(),
                        "configure",
                        "--agents",
                        "codex",
                        "--skip-upgrade",
                        "--workspace",
                        server.base_url,
                    ],
                    env=_journey_env(home),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=90,
                    cwd=str(Path(__file__).resolve().parents[1]),
                )
            except subprocess.TimeoutExpired as exc:
                scoped = [r for r in server.requests_to("parent=") if "model-services" in r[1]]
                pytest.fail(
                    "the listing never stopped on the repeated page token "
                    f"({len(scoped)} page requests in 90s):\n"
                    f"{(exc.output or b'')!r}"
                )
            scoped = [r for r in server.requests_to("parent=") if "model-services" in r[1]]
            assert len(scoped) <= 3, (
                f"the repeated page token kept the walk going: {len(scoped)} page requests "
                f"({[r[1] for r in scoped]})"
            )
            assert len(scoped) >= 2, (
                f"the walk stopped before the second page: {[r[1] for r in scoped]}"
            )
        finally:
            server.stop()


class TestAppsListPayload:
    def test_apps_listing_accepts_a_raw_list_payload(self, tmp_path):
        """The apps endpoint may answer with a bare JSON list; every entry stays selectable."""
        _require_binary("codex")
        raw_list = json.dumps(
            [
                {"name": "mcp-app-one", "url": "http://127.0.0.1:9/app"},
                {"name": "mcp-app-two", "url": "http://127.0.0.1:9/app"},
            ]
        ).encode()
        server = _FakeWorkspaceServer(
            {
                "/.well-known/databricks-config": [(200, b'{"host_type": "unified"}', {})],
                "/api/2.0/apps": [(200, raw_list, {})],
            }
        )
        try:
            home = tmp_path / "home"
            home.mkdir()
            result = subprocess.run(
                [
                    _ug_binary(),
                    "mcp",
                    "add",
                    "--names",
                    "app:mcp-app-two",
                    "--agents",
                    "codex",
                    "--workspace",
                    f"{server.base_url}?w=123",
                ],
                env=_journey_env(home),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            output = result.stdout + result.stderr
            assert result.returncode == 0, output
            assert "not in the discovered app list" not in output, output
        finally:
            server.stop()


def _write_cli_stubs(directory: Path, *, codex: bool = False) -> tuple[Path, Path | None]:
    """Stub `databricks` (and optionally `codex`) binaries that log their argv.

    The journeys stay real — only the external agent CLI binaries are replaced,
    the way an integration run pins its tool versions. Both stubs answer the
    probes ucode makes (`--version`, `auth token`, `debug models --bundled`).
    Returns the argv log paths (databricks, codex).
    """
    directory.mkdir(parents=True, exist_ok=True)
    databricks_log = directory / "databricks-argv.jsonl"
    codex_log = directory / "codex-argv.jsonl" if codex else None

    def stub(log: Path, *, version: str, answers: str) -> str:
        return f"""#!/usr/bin/env python3
import json
import sys

with open({str(log)!r}, "a") as stream:
    json.dump(sys.argv[1:], stream)
    stream.write("\\n")
args = sys.argv[1:]
if "--version" in args:
    print({version!r})
    raise SystemExit(0)
{answers}
raise SystemExit(0)
"""

    (directory / "databricks").write_text(
        stub(
            databricks_log,
            version="Databricks CLI v1.100.0-stub",
            answers="""if "auth" in args and "token" in args:
    print(json.dumps({"access_token": "stub-token", "token_type": "Bearer", "expires_in": 3600}))
    raise SystemExit(0)""",
        ),
        encoding="utf-8",
    )
    (directory / "databricks").chmod(0o755)
    if codex:
        (directory / "codex").write_text(
            stub(
                codex_log,
                version="codex 0.174.0-stub",
                answers="""if args[:3] == ["debug", "models", "--bundled"]:
    print(json.dumps({"models": [{"slug": "gpt-5.1"}]}))
    raise SystemExit(0)""",
            ),
            encoding="utf-8",
        )
        (directory / "codex").chmod(0o755)
    return databricks_log, codex_log


def _stubbed_env(home: Path, stub_dir: Path, **extra: str) -> dict[str, str]:
    env = _journey_env(home, **extra)
    env["PATH"] = f"{stub_dir}:/usr/bin:/bin"
    return env


class TestTokenHelperProfile:
    def test_the_token_fetch_passes_the_selected_profile_to_the_cli(self, tmp_path):
        """`ug auth-token --profile` must reach `databricks auth token`: without the
        flag the CLI picks whatever profile matches the host first."""
        stub_dir = tmp_path / "bin"
        databricks_log, _ = _write_cli_stubs(stub_dir)
        home = tmp_path / "home"
        home.mkdir()
        env = _stubbed_env(home, stub_dir)
        env.pop("DATABRICKS_BEARER", None)
        result = subprocess.run(
            [
                _ug_binary(),
                "auth-token",
                "--host",
                "https://workspace.example.com",
                "--profile",
                "component",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=90,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "stub-token"
        invocations = [json.loads(line) for line in databricks_log.read_text().splitlines()]
        token_fetches = [argv for argv in invocations if argv[:2] == ["auth", "token"]]
        assert token_fetches, f"the CLI stub never fetched a token: {invocations}"
        assert token_fetches[0] == [
            "auth",
            "token",
            "--host",
            "https://workspace.example.com",
            "--profile",
            "component",
            "--output",
            "json",
        ]


class TestManagedClaudeOverlay:
    def test_admin_headers_replace_ucodes_and_the_helper_ttl_is_pinned(self, tmp_path):
        """The admin's http_headers win by name over ucode's own, and the token
        helper refresh window stays pinned at 15 minutes."""
        server = _FakeWorkspaceServer(
            {
                "parent=": [
                    (
                        200,
                        json.dumps(
                            {"model_services": [{"name": "system.ai.claude-opus-4-8"}]}
                        ).encode(),
                        {},
                    )
                ],
                "model-services": [(200, b'{"model_services": []}', {})],
            }
        )
        try:
            home = tmp_path / "home"
            home.mkdir()
            stub = tmp_path / "managed-stub.json"
            stub.write_text(
                json.dumps(
                    {
                        "spec_version": 1,
                        "default_agent": "CODING_AGENT_CLAUDE_CODE",
                        "enabled_agents": [
                            {
                                "agent": "CODING_AGENT_CLAUDE_CODE",
                                "config": {
                                    "models": {"model_services": ["system.ai.claude-opus-4-8"]},
                                    "http_headers": {"User-Agent": "managed-agent/9"},
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    _ug_binary(),
                    "configure",
                    "--agents",
                    "claude",
                    "--skip-upgrade",
                    "--workspace",
                    server.base_url,
                ],
                env=_journey_env(home, UCODE_MANAGED_CONFIG_STUB=str(stub)),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            assert result.returncode == 0, result.stdout + result.stderr
            settings = json.loads(
                (home / ".claude" / "ucode-settings.json").read_text(encoding="utf-8")
            )
            assert settings["env"]["CLAUDE_CODE_API_KEY_HELPER_TTL_MS"] == "900000"
            header_lines = [
                line
                for line in settings["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
                if line.partition(":")[0].strip().casefold() == "user-agent"
            ]
            assert header_lines == ["User-Agent: managed-agent/9"], header_lines
        finally:
            server.stop()


class TestManagedCodexWildcard:
    def test_a_fully_qualified_catalog_slug_is_expanded_once(self, tmp_path):
        """A provider wildcard must not prefix a catalog slug that already carries
        the provider's own `catalog.schema.` prefix."""
        provider = {
            "name": "main.default.openai-mps",
            "config": {
                "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
                "allow_all_targets": True,
            },
        }
        server = _FakeWorkspaceServer(
            {
                "model-provider-services/main.default.openai-mps": [
                    (200, json.dumps(provider).encode(), {})
                ],
                "/ai-gateway/codex/v1/models": [
                    (
                        200,
                        json.dumps(
                            {"models": [{"slug": "main.default.openai-mps.gpt-x"}]}
                        ).encode(),
                        {},
                    )
                ],
                "parent=": [
                    (
                        200,
                        json.dumps({"model_services": [{"name": "system.ai.gpt-x"}]}).encode(),
                        {},
                    )
                ],
                "model-services": [(200, b'{"model_services": []}', {})],
            }
        )
        try:
            home = tmp_path / "home"
            home.mkdir()
            stub = tmp_path / "managed-stub.json"
            stub.write_text(
                json.dumps(
                    {
                        "spec_version": 1,
                        "default_agent": "CODING_AGENT_CODEX",
                        "enabled_agents": [
                            {
                                "agent": "CODING_AGENT_CODEX",
                                "config": {
                                    "models": {"sources": ["main.default.openai-mps.*"]},
                                    "default_models": {"default_model": "gpt-x"},
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    _ug_binary(),
                    "configure",
                    "--agents",
                    "codex",
                    "--skip-upgrade",
                    "--workspace",
                    server.base_url,
                ],
                env=_journey_env(home, UCODE_MANAGED_CONFIG_STUB=str(stub)),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            state = json.loads((home / ".ucode" / "state.json").read_text(encoding="utf-8"))
            (workspace_state,) = state["workspaces"].values()
            expansions = workspace_state.get("managed_model_source_expansions") or {}
            assert result.returncode == 0, result.stdout + result.stderr
            assert expansions.get("codex", {}).get("main.default.openai-mps.*") == [
                "main.default.openai-mps.gpt-x"
            ], expansions
        finally:
            server.stop()


class TestCodexLaunchProviderHeaders:
    def test_launch_headers_do_not_replace_admin_provider_headers(self, tmp_path):
        """A launch's UG_HEADERS must not overwrite the admin's provider headers
        that the managed config pinned by name."""
        server = _FakeWorkspaceServer(
            {
                "parent=": [
                    (
                        200,
                        json.dumps(
                            {"model_services": [{"name": "system.ai.gpt-5-6-terra"}]}
                        ).encode(),
                        {},
                    )
                ],
                "model-services": [(200, b'{"model_services": []}', {})],
            }
        )
        try:
            stub_dir = tmp_path / "bin"
            _, codex_log = _write_cli_stubs(stub_dir, codex=True)
            home = tmp_path / "home"
            home.mkdir()
            stub = tmp_path / "managed-stub.json"
            stub.write_text(
                json.dumps(
                    {
                        "spec_version": 1,
                        "default_agent": "CODING_AGENT_CODEX",
                        "enabled_agents": [
                            {
                                "agent": "CODING_AGENT_CODEX",
                                "config": {
                                    "models": {"model_services": ["system.ai.gpt-5-6-terra"]},
                                    "default_models": {"default_model": "system.ai.gpt-5-6-terra"},
                                    "http_headers": {"X-Admin-Choice": "admin-value"},
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    _ug_binary(),
                    "codex",
                    "--workspace",
                    server.base_url,
                    "--skip-preflight",
                    "--",
                    "exec",
                    "--skip-git-repo-check",
                    "say hi in 3 words",
                ],
                env=_stubbed_env(
                    home,
                    stub_dir,
                    CODEX_HOME=str(home / ".codex"),
                    UCODE_MANAGED_CONFIG_STUB=str(stub),
                    UG_HEADERS="X-Admin-Choice: launch-value",
                ),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            assert result.returncode == 0, result.stdout + result.stderr
            invocations = [json.loads(line) for line in codex_log.read_text().splitlines()]
            launches = [argv for argv in invocations if "exec" in argv]
            assert launches, f"the codex stub was never launched: {invocations}"
            payload = " ".join(launches[-1])
            assert 'X-Admin-Choice = "admin-value"' in payload, payload
            assert "launch-value" not in payload, payload
            assert f"{server.base_url}/ai-gateway/codex/v1" in payload, payload
        finally:
            server.stop()


class TestCodexRoutingHeaders:
    def test_a_stale_parent_schema_header_is_cleared_when_a_provider_takes_over(self, tmp_path):
        """Switching the codex routing source to a provider service must remove the
        parent-schema header the earlier --model-location configure wrote."""
        _require_binary("python3")
        import tomllib

        provider = {
            "name": "main.default.openai-mps",
            "config": {
                "provider_type": "EXTERNAL_MODEL_PROVIDER_TYPE_OPENAI",
                "allow_all_targets": True,
            },
        }
        server = _FakeWorkspaceServer(
            {
                "model-provider-services/main.default.openai-mps": [
                    (200, json.dumps(provider).encode(), {})
                ],
                "parent=": [
                    (
                        200,
                        json.dumps(
                            {"model_services": [{"name": "system.ai.gpt-5-6-terra"}]}
                        ).encode(),
                        {},
                    )
                ],
                "model-services": [(200, b'{"model_services": []}', {})],
                "/ai-gateway/codex": [
                    (200, json.dumps({"models": [{"slug": "gpt-5.1"}]}).encode(), {})
                ],
            }
        )
        try:
            stub_dir = tmp_path / "bin"
            _write_cli_stubs(stub_dir, codex=True)
            home = tmp_path / "home"
            home.mkdir()
            config = home / ".codex" / "ucode.config.toml"
            base = [
                _ug_binary(),
                "configure",
                "--agents",
                "codex",
                "--skip-upgrade",
                "--workspace",
                server.base_url,
            ]

            def provider_headers() -> dict[str, str]:
                document = tomllib.loads(config.read_text(encoding="utf-8"))
                return (
                    document.get("model_providers", {})
                    .get("Databricks", {})
                    .get("http_headers", {})
                )

            first = subprocess.run(
                base + ["--model-location", "system.ai"],
                env=_stubbed_env(home, stub_dir, CODEX_HOME=str(home / ".codex")),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            assert first.returncode == 0, first.stdout + first.stderr
            assert provider_headers().get("Databricks-Model-Service-Parent-Schema") == ("system.ai")
            second = subprocess.run(
                base + ["--provider", "main.default.openai-mps"],
                env=_stubbed_env(home, stub_dir, CODEX_HOME=str(home / ".codex")),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            assert second.returncode == 0, second.stdout + second.stderr
            headers = provider_headers()
            assert "Databricks-Model-Service-Parent-Schema" not in headers, headers
        finally:
            server.stop()


class TestMcpServerNaming:
    def test_typed_selectors_slug_catalog_and_schema_names(self, tmp_path):
        """A `vector-search:` selector derives a stable server name: the catalog
        and schema are lowercased, whitespace collapsed, and hyphens trimmed."""
        _require_binary("codex")
        import tomllib

        server = _FakeWorkspaceServer(
            {
                "/.well-known/databricks-config": [(200, b'{"host_type": "unified"}', {})],
                "model-services": [(200, b'{"model_services": []}', {})],
            }
        )
        try:
            home = tmp_path / "home"
            (home / ".codex").mkdir(parents=True)
            result = subprocess.run(
                [
                    _ug_binary(),
                    "mcp",
                    "add",
                    "--names",
                    "vector-search:My Catalog.Sales--Demo-",
                    "--agents",
                    "codex",
                    "--workspace",
                    f"{server.base_url}?w=123",
                ],
                env=_journey_env(home, CODEX_HOME=str(home / ".codex")),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            output = result.stdout + result.stderr
            assert result.returncode == 0, output
            document = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
            servers = document.get("mcp_servers", {})
            assert "databricks-vector-search-my-catalog-sales-demo" in servers, servers
            entry = servers["databricks-vector-search-my-catalog-sales-demo"]
            # The URL keeps the raw catalog/schema path; only the name is slugged.
            assert any(
                "vector-search/My Catalog/Sales--Demo-" in str(part) for part in entry["args"]
            ), entry
        finally:
            server.stop()


class TestConfigOnlyClients:
    def test_a_config_file_without_the_cli_keeps_the_client_configurable(self, tmp_path):
        """A codex config file present without the codex CLI keeps codex a
        configurable MCP client even when the client is not named explicitly."""
        _require_binary("codex")
        import tomllib

        server = _FakeWorkspaceServer(
            {
                "/.well-known/databricks-config": [(200, b'{"host_type": "unified"}', {})],
                "model-services": [(200, b'{"model_services": []}', {})],
                "/api/2.0/apps": [
                    (
                        200,
                        json.dumps(
                            {"apps": [{"name": "mcp-app-two", "url": "http://127.0.0.1:9/app"}]}
                        ).encode(),
                        {},
                    )
                ],
            }
        )
        try:
            home = tmp_path / "home"
            (home / ".codex").mkdir(parents=True)
            # First, with the CLI available, register a server so codex is a
            # configured client for this workspace.
            first = subprocess.run(
                [
                    _ug_binary(),
                    "mcp",
                    "add",
                    "--names",
                    "vector-search:main.default",
                    "--agents",
                    "codex",
                    "--workspace",
                    f"{server.base_url}?w=123",
                ],
                env=_journey_env(home, CODEX_HOME=str(home / ".codex")),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            assert first.returncode == 0, first.stdout + first.stderr
            # Then the CLI disappears (a config file remains): an add without
            # --agents must still configure the configured client.
            stub_dir = tmp_path / "bin"
            _write_cli_stubs(stub_dir)  # databricks only: no codex on the PATH
            second = subprocess.run(
                [
                    _ug_binary(),
                    "mcp",
                    "add",
                    "--names",
                    "app:mcp-app-two",
                    "--workspace",
                    f"{server.base_url}?w=123",
                ],
                env=_stubbed_env(home, stub_dir, CODEX_HOME=str(home / ".codex")),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=180,
                cwd=str(Path(__file__).resolve().parents[1]),
            )
            output = second.stdout + second.stderr
            assert second.returncode == 0, output
            document = tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
            servers = document.get("mcp_servers", {})
            assert "databricks-app-mcp-app-two" in servers, servers
        finally:
            server.stop()
