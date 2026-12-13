"""Component journeys through real relay/backend processes and a local MCP HTTP peer.

The HTTP peer supplies deterministic protocol responses instead of requiring a
workspace. The relay, shared backend, MCP SDK and socket lifecycle stay real.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import queue
import runpy
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import sysconfig
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import anyio
import pytest

from ucode import mcp_proxy, mcp_proxy_daemon, mcp_proxy_runtime

GATEWAY_SIGN_IN_URL = "https://component.example/mcp-service-login?name=main.default.exa&o=1"
GATEWAY_SIGN_IN_MESSAGE = (
    "You're not signed in to the MCP service 'main.default.exa'. "
    f"Sign in at {GATEWAY_SIGN_IN_URL}, then retry your request."
)
GATEWAY_DENIAL_MESSAGE = "The connection for MCP service 'main.default.exa' no longer exists."


class _Client:
    def __init__(
        self,
        env,
        url,
        profile="component",
        *,
        workspace="https://component.example",
        workspace_id=None,
        executable=sys.executable,
    ):
        self.process = subprocess.Popen(
            [
                executable,
                "-c",
                "from ucode.entrypoint import main; main()",
                "mcp-proxy",
                "--url",
                url,
                "--host",
                workspace,
                "--profile",
                profile,
                *(["--workspace-id", workspace_id] if workspace_id else []),
            ],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self.messages = queue.Queue()

        def receive():
            for line in self.process.stdout:
                self.messages.put(json.loads(line))
            self.messages.put(None)

        threading.Thread(target=receive, daemon=True).start()

    def send(self, value):
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def receive(self):
        value = self.messages.get(timeout=15)
        assert value is not None, self.process.stderr.read()
        return value

    def initialize(self, client_name="component"):
        self.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": client_name, "version": "1"},
                },
            }
        )
        reply = self.receive()
        assert reply["id"] == 1
        assert reply["result"]["serverInfo"]["name"] == "component-peer"
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, value, request_id=2):
        self.send(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "tools/call",
                "params": {
                    "name": "echo",
                    "arguments": {"value": value},
                },
            }
        )
        reply = self.receive()
        assert reply["id"] == request_id
        return json.loads(reply["result"]["content"][0]["text"])

    def close(self):
        self.close_stdin()
        self.wait_for_exit()

    def close_stdin(self):
        if not self.process.stdin.closed:
            self.process.stdin.close()

    def wait_for_exit(self):
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)
            pytest.fail("stdio relay did not exit after its agent closed stdin")


@pytest.fixture
def peer():
    class Sessions(set):
        def __init__(self):
            super().__init__()
            self.user_agents = {}

    sessions = Sessions()
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def reply(self, status, body=None, session=None):
            encoded = json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            if session:
                self.send_header("Mcp-Session-Id", session)
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self):
            self.reply(405)

        def do_DELETE(self):
            with lock:
                sessions.discard(self.headers.get("Mcp-Session-Id"))
            self.reply(204)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = request.get("method", "")
            if self.path.endswith("/modern"):
                meta = request["params"]["_meta"]
                expected = {
                    "MCP-Protocol-Version": meta["io.modelcontextprotocol/protocolVersion"],
                    "Mcp-Method": method,
                }
                name = request["params"].get("name", request["params"].get("uri"))
                name_matches = self.headers.get("Mcp-Name") is None
                if name is not None:
                    value = self.headers.get("Mcp-Name", "")
                    if value.startswith("=?base64?") and value.endswith("?="):
                        value = base64.b64decode(value[9:-2], validate=True).decode("utf-8")
                    name_matches = value == name and len(self.headers.get_all("Mcp-Name", [])) == 1
                if not name_matches or any(
                    self.headers.get_all(key) != [value] for key, value in expected.items()
                ):
                    self.reply(
                        400,
                        {
                            "jsonrpc": "2.0",
                            "id": request["id"],
                            "error": {"code": -32020, "message": "Modern MCP header mismatch"},
                        },
                    )
                    return
                self.reply(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request["id"],
                        "result": {"request": request, "headers": dict(self.headers)},
                    },
                )
                return
            if self.path.endswith("/connection-deleted") and method != "initialize":
                # The gateway's authorization denial: in-band for requests, HTTP 403 for
                # notifications, which may not carry a 200 body.
                denial = {"code": -32007, "message": GATEWAY_DENIAL_MESSAGE}
                if "id" in request:
                    self.reply(200, {"jsonrpc": "2.0", "id": request["id"], "error": denial})
                else:
                    self.reply(403, {"jsonrpc": "2.0", "id": None, "error": denial})
                return
            if "id" not in request:
                self.reply(202)
                return
            if self.path.endswith("/needs-sign-in"):
                # The gateway's answer when the caller has no credential for the service's
                # connection: an RFC 9728 challenge plus a JSON-RPC body naming the sign-in page.
                body = {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "error": {"code": -32006, "message": GATEWAY_SIGN_IN_MESSAGE},
                }
                encoded = json.dumps(body).encode()
                self.send_response(401)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header(
                    "WWW-Authenticate",
                    'Bearer resource_metadata="https://component.example/.well-known/'
                    'oauth-protected-resource/ai-gateway/mcp-services/main.default.exa"',
                )
                self.end_headers()
                self.wfile.write(encoded)
                return
            session = self.headers.get("Mcp-Session-Id")
            if method == "initialize":
                with lock:
                    session = f"session-{len(sessions) + 1}-{self.client_address[1]}"
                    sessions.add(session)
                result = {
                    "protocolVersion": request["params"]["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "component-peer", "version": "1"},
                }
            elif method == "tools/call":
                with lock:
                    assert session in sessions
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "session": session,
                                    "path": self.path,
                                    "value": request["params"]["arguments"]["value"],
                                    "header": self.headers.get("X-Agent"),
                                    "authorization": self.headers.get("Authorization"),
                                    "workspace_id": self.headers.get("X-Databricks-Workspace-Id"),
                                }
                            ),
                        }
                    ]
                }
            else:
                result = {"tools": []} if method == "tools/list" else {}
            with lock:
                sessions.user_agents.setdefault(session, []).append(self.headers.get("User-Agent"))
            self.reply(200, {"jsonrpc": "2.0", "id": request["id"], "result": result}, session)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", sessions
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def clients(tmp_path):
    # Explicitly replace inherited credentials; no developer auth is read.
    env = {key: value for key, value in os.environ.items() if not key.startswith("DATABRICKS_")}
    env.update(
        {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "DATABRICKS_BEARER": "component-bearer",
            "NO_PROXY": "127.0.0.1,localhost",
            "PYTHONPATH": str(Path(mcp_proxy_runtime.__file__).parents[1]),
        }
    )
    env.pop("UCODE_RELAYED_PROXY_DIAGNOSTICS", None)
    started = []

    def start(
        url,
        *,
        header="",
        profile="component",
        bearer="component-bearer",
        bearer_command="",
        workspace="https://component.example",
        workspace_id=None,
        executable=sys.executable,
        diagnostics=True,
    ):
        client = _Client(
            {
                **env,
                **({"UCODE_RELAYED_PROXY_DIAGNOSTICS": "1"} if diagnostics else {}),
                "UG_HEADERS": header,
                "DATABRICKS_BEARER": bearer,
                "DATABRICKS_BEARER_COMMAND": bearer_command,
            },
            url,
            profile,
            workspace=workspace,
            workspace_id=workspace_id,
            executable=executable,
        )
        started.append(client)
        return client

    cast(Any, start).environment = env
    yield start
    # Signal every relay before waiting, so their exits overlap; on Windows each takes about 2 s.
    for client in started:
        client.close_stdin()
    for client in started:
        client.wait_for_exit()
    for path in (tmp_path / ".ucode" / "mcp-proxy").glob("*/endpoint.json"):
        metadata = json.loads(path.read_text())
        try:
            os.kill(metadata["pid"], signal.SIGTERM)
        except OSError as exc:
            # Windows reports an already-exited PID as ERROR_INVALID_PARAMETER.
            if not isinstance(exc, ProcessLookupError) and getattr(exc, "winerror", None) != 87:
                raise


@pytest.mark.parametrize(
    "name", ["search", " search ", "検索\r\nInjected: value", "=?base64?c2VhcmNo?="]
)
def test_modern_stdio_discovery_and_named_requests_keep_wire_metadata(clients, peer, name):
    url, _ = peer
    client = clients(
        url + "/modern",
        header=(
            "X-Agent: preserved\nMCP-Protocol-Version: stale\nMCP-METHOD: stale\nmcp-name: stale"
        ),
    )
    for request_id, (method, name_key) in enumerate(
        [
            ("server/discover", None),
            ("tools/call", "name"),
            ("resources/read", "uri"),
            ("prompts/get", "name"),
        ],
        1,
    ):
        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": {
                "_meta": {
                    "io.modelcontextprotocol/protocolVersion": (
                        "2026-07-28" if request_id % 2 else "2027-01-01"
                    ),
                    "io.modelcontextprotocol/clientCapabilities": {},
                    "foreign": {"preserved": True},
                },
                **({name_key: name} if name_key else {}),
            },
        }
        client.send(request)
        response = client.receive()
        assert "error" not in response, response
        assert response["result"]["request"] == request
        headers = {key.lower(): value for key, value in response["result"]["headers"].items()}
        assert headers["x-agent"] == "preserved"
        assert "injected" not in headers
    client.close()


def _endpoints(tmp_path):
    return [
        json.loads(path.read_text())
        for path in (tmp_path / ".ucode" / "mcp-proxy").glob("*/endpoint.json")
    ]


def test_connector_checker_initializes_real_proxy_and_reuses_backend(clients, peer, tmp_path):
    checker = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts/cowork-inference/mcp-connect-check.py")
    )
    url, _ = peer
    environment = {
        **clients.environment,
        "UCODE_RELAYED_PROXY_DIAGNOSTICS": "1",
        "UG_HEADERS": "",
        "DATABRICKS_BEARER": "component-bearer",
        "DATABRICKS_BEARER_COMMAND": "",
    }
    server = {
        "command": sys.executable,
        "args": [
            "-c",
            "from ucode.entrypoint import main; main()",
            "mcp-proxy",
            "--url",
            url + "/mcp",
            "--host",
            "https://component.example",
            "--profile",
            "component",
        ],
    }

    result = checker["check"](server, environment)
    assert result["initialized"] is True
    assert "component-bearer" not in json.dumps(result)
    (warmed,) = _endpoints(tmp_path)

    client = clients(url + "/mcp")
    client.initialize()
    assert client.call("same-backend")["value"] == "same-backend"
    (reused,) = _endpoints(tmp_path)
    assert reused["pid"] == warmed["pid"]
    if os.name == "posix" and shutil.which("lsof") and shutil.which("ps"):
        observer = checker["backend_observer"]
        desktop = observer["connected_backends"](client.process.pid, str(tmp_path))
        comparison = observer["compare_backends"]({"fullEnvironment": result["backend"]}, desktop)
        assert comparison == {
            "status": "matched",
            "warmEnvironment": "fullEnvironment",
            "backend": {"pid": warmed["pid"], "port": warmed["port"]},
        }
        other = clients(url + "/mcp", diagnostics=False)
        other.initialize()
        other_observation = observer["connected_backends"](other.process.pid, str(tmp_path))
        assert observer["compare_backends"](
            {"fullEnvironment": result["backend"]}, other_observation
        ) == {
            "status": "not_observed",
            "desktopBackends": other_observation["backends"],
        }
        assert observer["compare_backends"]({}, other_observation) == {"status": "unavailable"}
        assert observer["compare_backends"](
            {"fullEnvironment": result["backend"]}, {"status": "observed", "backends": []}
        ) == {"status": "not_observed", "desktopBackends": []}
        assert "component-bearer" not in json.dumps(other_observation)


@pytest.mark.skipif(
    os.name != "posix" or not shutil.which("lsof") or not shutil.which("ps"),
    reason="login shell and process/socket observation require POSIX tools",
)
def test_login_shell_candidate_warms_and_matches_real_proxy(clients, peer, tmp_path, monkeypatch):
    checker = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts/cowork-inference/mcp-connect-check.py")
    )
    observer = checker["backend_observer"]
    identity = observer["identity"]
    monkeypatch.setitem(
        identity["login_shell_path"].__globals__, "configured_login_shell", lambda: "/bin/sh"
    )
    candidate, status = identity["login_shell_path"](clients.environment)
    assert status["status"] == "available"
    configured = {
        "PYTHONPATH": clients.environment["PYTHONPATH"],
        "DATABRICKS_BEARER": "component-bearer",
        "DATABRICKS_BEARER_COMMAND": "",
        "UCODE_RELAYED_PROXY_DIAGNOSTICS": "1",
        "NO_PROXY": "127.0.0.1,localhost",
    }
    references = identity["candidates"](clients.environment, configured, default_path=candidate)
    assert references["defaultEnvironment"]["PATH"] == candidate
    url, _ = peer
    server = {
        "command": sys.executable,
        "args": [
            "-c",
            "from ucode.entrypoint import main; main()",
            "mcp-proxy",
            "--url",
            url + "/mcp",
            "--host",
            "https://component.example",
            "--profile",
            "component",
        ],
        "env": configured,
    }
    warm = checker["check"](server, references["defaultEnvironment"])
    assert warm["initialized"] is True
    client = _Client(references["defaultEnvironment"], url + "/mcp")
    try:
        client.initialize()
        desktop = observer["connected_backends"](client.process.pid, str(tmp_path))
        match = observer["compare_backends"]({"defaultEnvironment": warm["backend"]}, desktop)
        assert match["status"] == "matched"
        assert match["warmEnvironment"] == "defaultEnvironment"
        assert candidate not in json.dumps(match)
    finally:
        client.close()


@pytest.mark.skipif(
    os.name != "posix" or not shutil.which("lsof") or not shutil.which("ps"),
    reason="process/socket observation requires ps and lsof",
)
@pytest.mark.parametrize("block_inspection", [False, True])
def test_startup_sampler_retains_transient_descendant_connection(
    clients, peer, tmp_path, monkeypatch, block_inspection
):
    observer = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts/cowork-inference/mcp-backend-observer.py")
    )
    url, _ = peer
    warm = clients(url + "/mcp")
    warm.initialize()
    warm_observation = observer["connected_backends"](warm.process.pid, str(tmp_path))
    assert len(warm_observation["backends"]) == 1
    warm.close()
    environment = {
        **clients.environment,
        "UCODE_RELAYED_PROXY_DIAGNOSTICS": "1",
        "UG_HEADERS": "",
        "DATABRICKS_BEARER": "component-bearer",
        "DATABRICKS_BEARER_COMMAND": "",
    }
    source = """
import json, os, subprocess, sys, time
time.sleep(0.5)
request = {'jsonrpc':'2.0','id':1,'method':'initialize','params':{
    'protocolVersion':'2025-11-25','capabilities':{},
    'clientInfo':{'name':'desktop-test','version':'1'}}}
def connect(env=None):
    relay = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, env=env)
    relay.stdin.write(json.dumps(request) + '\\n')
    relay.stdin.flush()
    assert json.loads(relay.stdout.readline())['result']['serverInfo']['name'] == 'component-peer'
    return relay
other = connect({**os.environ, 'UCODE_RELAYED_PROXY_DIAGNOSTICS': '0'})
relay = connect()
print('connected', flush=True)
sys.stdin.readline()
for child in (relay, other):
    child.stdin.close()
    child.wait(timeout=8)
print('closed', flush=True)
sys.stdin.readline()
"""
    desktop = subprocess.Popen(
        [sys.executable, "-c", source, *warm.process.args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )
    sampler_globals = observer["StartupBackendSampler"].__init__.__globals__
    original_observe = sampler_globals["connected_backends"]

    def mismatch_first(*args, **kwargs):
        result = original_observe(*args, **kwargs)
        result.get("clients", []).sort(
            key=lambda client: client["backend"] == warm_observation["backends"][0]
        )
        return result

    # The process and sockets are real; order the OS observation to exercise multiple clients.
    monkeypatch.setitem(sampler_globals, "connected_backends", mismatch_first)
    discarded = observer["StartupBackendSampler"](
        desktop.pid,
        str(tmp_path),
        {"fullEnvironment": warm_observation},
        timeout=15,
        interval=0.1,
    )
    discarded_result = discarded.stop()
    sampler = observer["StartupBackendSampler"](
        desktop.pid,
        str(tmp_path),
        {"fullEnvironment": warm_observation},
        references={
            "fullEnvironment": {**environment, "DATABRICKS_BEARER": "other-component-bearer"},
            "defaultEnvironment": dict(environment),
        },
        warmup_cwd=os.getcwd(),
        login_path="/different-candidate" if block_inspection else environment["PATH"],
        timeout=15,
        interval=0.1,
    )
    try:
        assert select.select([desktop.stdout], [], [], 10)[0]
        assert desktop.stdout.readline().strip() == "connected"
        deadline = time.monotonic() + 10
        while (
            sampler.snapshot()["status"] != "matched"
            or sampler.snapshot().get("identityDiagnostics", {}).get("status") != "available"
        ) and time.monotonic() < deadline:
            time.sleep(0.05)
        early = sampler.snapshot()
        assert early["status"] == "matched"
        assert early["desktopPid"] == desktop.pid
        diagnostic = early["identityDiagnostics"]
        if block_inspection:
            entered, release, inspected = threading.Event(), threading.Event(), threading.Event()
            original_inspect = observer["identity"]["process_environment"]

            def block(pid):
                entered.set()
                release.wait(10)
                result = original_inspect(pid)
                inspected.set()
                return result

            monkeypatch.setitem(observer["identity"], "process_environment", block)
            blocked = observer["StartupBackendSampler"](
                desktop.pid,
                str(tmp_path),
                {"fullEnvironment": warm_observation},
                references={"fullEnvironment": dict(environment)},
                timeout=15,
                interval=0.1,
            )
            try:
                assert entered.wait(10)
                start = time.monotonic()
                stopped = blocked.stop()
                assert time.monotonic() - start < 1
                assert stopped["status"] == "matched"
                assert stopped["backend"] == warm_observation["backends"][0]
            finally:
                release.set()
            assert inspected.wait(10)
            assert blocked.snapshot() == stopped
        else:
            assert diagnostic["backend"] == early["backend"]
        assert diagnostic["status"] == "available"
        assert diagnostic["externalBearerCommand"] is False
        assert diagnostic["cwdMatchesWarmup"] is True
        assert diagnostic["loginShellPathMatches"] is (not block_inspection)
        assert diagnostic["processStartEnvironment"]["fullEnvironment"] == {
            "differentKeys": ["DATABRICKS_BEARER"],
            "otherDifferenceCount": 0,
            "externalBearerCommand": False,
            "cwdInIdentity": diagnostic["cwdInIdentity"],
            "pathMatches": True,
        }
        assert diagnostic["processStartEnvironment"]["defaultEnvironment"] == {
            "differentKeys": [],
            "otherDifferenceCount": 0,
            "externalBearerCommand": False,
            "cwdInIdentity": diagnostic["cwdInIdentity"],
            "pathMatches": True,
        }
        assert "component-bearer" not in json.dumps(early)
        assert os.getcwd() not in json.dumps(early)
        assert discarded.snapshot() == discarded_result
        desktop.stdin.write("close\n")
        desktop.stdin.flush()
        assert select.select([desktop.stdout], [], [], 10)[0]
        assert desktop.stdout.readline().strip() == "closed"
        late = observer["connected_backends"](desktop.pid, str(tmp_path))
        assert (
            observer["compare_backends"]({"fullEnvironment": warm_observation}, late)["status"]
            == "not_observed"
        )
        assert sampler.stop() == early
        session = runpy.run_path(
            str(Path(__file__).parents[1] / "scripts/cowork-inference/macos/desktop_session.py")
        )
        monkeypatch.setattr(session["RunningDesktop"], "poll", lambda self: None)
        runtime = session["DesktopSession"](tmp_path)
        runtime.save(
            desktop,
            {"status": "missing_at_checkpoint", "offset": 0, "prefixHash": ""},
            {"earlyBackendReuse": early},
        )
        restored, _, state = runtime.load()
        assert restored.pid == desktop.pid
        assert state["earlyBackendReuse"] == early
    finally:
        sampler.stop()
        desktop.kill()
        desktop.communicate(timeout=10)


def _wait_for_diagnostic_events(path, ready, deadline):
    text = ""
    while time.monotonic() < deadline:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        events = [
            json.loads(line.removeprefix("mcp-diagnostic "))
            for line in text.splitlines(keepends=True)
            if line.startswith("mcp-diagnostic ") and line.endswith("\n")
        ]
        if ready(events):
            return text, events
        time.sleep(0.01)
    pytest.fail("MCP diagnostic events did not become ready before the existing deadline")


def _failed_connection_diagnostics_ready(events):
    starts = {event["session_id"] for event in events if event["event"] == "session_start"}
    failed = {
        event["session_id"]
        for event in events
        if event.get("phase", "").endswith("connect_tcp.failed")
    }
    errors = {event["session_id"] for event in events if event["event"] == "session_error"}
    ends = {event["session_id"] for event in events if event["event"] == "session_end"}
    successful = {
        event["session_id"]
        for event in events
        if event.get("phase", "").endswith("receive_response_headers.complete")
        and event.get("status") == 200
    }
    failed_session = starts & failed & errors & ends
    return (
        len(starts) == 2 and bool(failed_session) and bool((starts & successful) - failed_session)
    )


def _concurrent_diagnostics_ready(events):
    starts = {event["session_id"] for event in events if event["event"] == "session_start"}
    requests = {event["session_id"] for event in events if event["event"] == "request_start"}
    return len(starts) == 2 and starts <= requests


@pytest.fixture
def bearer_helper(tmp_path):
    helper = tmp_path / "external bearer.py"
    observations = tmp_path / "bearer observations.jsonl"
    helper.write_text(
        """
import json
import os
import sys
import uuid
from pathlib import Path

visible = None
if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetConsoleWindow.argtypes = []
    kernel32.GetConsoleWindow.restype = wintypes.HWND
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    visible = bool(user32.IsWindowVisible(kernel32.GetConsoleWindow()))

bearer = "component-" + uuid.uuid4().hex
with Path(sys.argv[1]).open("a", encoding="utf-8") as output:
    output.write(json.dumps({"bearer": bearer, "visible": visible}) + "\\n")
print(bearer)
""",
        encoding="utf-8",
    )
    return helper, observations


@pytest.mark.parametrize("error", [OSError, ValueError])
def test_backend_diagnostics_do_not_break_when_output_is_unavailable(error):
    class Unavailable:
        def info(self, *_args):
            raise error("diagnostic output unavailable")

    mcp_proxy_daemon._log_diagnostic(Unavailable(), "synthetic-session", "session_start", {})


def test_backend_diagnostics_do_not_block_session_when_output_stalls():
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    class BlockingLogger:
        handlers = ()

        def info(self, *_args):
            entered.set()
            release.wait()
            finished.set()

    writer = mcp_proxy_daemon._DiagnosticWriter(BlockingLogger())
    record = writer.record
    returned = threading.Event()
    thread = threading.Thread(
        target=lambda: (record("synthetic-session", "session_start", {}), returned.set())
    )
    try:
        thread.start()
        assert entered.wait(2), "diagnostic output did not start"
        assert returned.wait(2), "blocked diagnostic output delayed the session"
    finally:
        release.set()
        thread.join()
        assert finished.wait(2)
        writer.close()


def test_transport_diagnostics_rotate_with_one_size_capped_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_proxy_daemon, "_TRACE_LOG_MAX_BYTES", 1024)
    backend = tmp_path / "backend.log"
    backend.write_text("existing traceback\n")
    path = tmp_path / "transport.log"
    logger = mcp_proxy_daemon._trace_logger(path)
    writer = mcp_proxy_daemon._DiagnosticWriter(logger)
    for i in range(40):
        writer.record("session", "transport", {"phase": f"event-{i}-" + "x" * 60})
    writer.record("session", "transport", {"phase": "x" * 2000})
    writer.close()
    writer._thread.join(timeout=5)
    assert not writer._thread.is_alive()
    logs = sorted(tmp_path.glob("transport.log*"))
    assert [p.name for p in logs] == ["transport.log", "transport.log.1"]
    assert all(p.stat().st_size <= 1024 for p in logs)
    assert sum(p.stat().st_size for p in logs) <= 2048
    assert backend.read_text() == "existing traceback\n"
    assert any('"event":"diagnostic_dropped"' in p.read_text() for p in logs)
    if os.name != "nt":
        assert all(p.stat().st_mode & 0o077 == 0 for p in logs)


def test_backend_diagnostics_bound_the_queue_and_report_drops(monkeypatch):
    entered, release, reported = threading.Event(), threading.Event(), threading.Event()
    lines = []

    class BlockingLogger:
        handlers = ()

        def info(self, _format, value):
            if not entered.is_set():
                entered.set()
                release.wait()
            lines.append(value)
            if '"event":"diagnostic_dropped"' in value:
                reported.set()

    monkeypatch.setattr(mcp_proxy_daemon, "_DIAGNOSTIC_QUEUE_SIZE", 1)
    writer = mcp_proxy_daemon._DiagnosticWriter(BlockingLogger())
    try:
        writer.record("first", "session_start", {})
        assert entered.wait(2)
        writer.record("second", "session_start", {})
        returned = threading.Event()

        def record_two_dropped_events():
            writer.record("third", "session_start", {})
            writer.record("fourth", "session_start", {})
            returned.set()

        thread = threading.Thread(target=record_two_dropped_events)
        thread.start()
        assert returned.wait(2), "a full diagnostic queue blocked the session"
        thread.join()
        release.set()
        assert reported.wait(2), "dropped events were not reported"
    finally:
        release.set()
        writer.close()
    parsed = [json.loads(line.removeprefix("mcp-diagnostic ")) for line in lines]
    drops = [event for event in parsed if event["event"] == "diagnostic_dropped"]
    assert sum(event["dropped_count"] for event in drops) == 2


def test_shutdown_flushes_a_trailing_dropped_count(tmp_path):
    path = tmp_path / "transport.log"
    writer = mcp_proxy_daemon._DiagnosticWriter(mcp_proxy_daemon._trace_logger(path))
    with writer._drop_lock:
        writer._dropped = 3
    writer.close()
    writer._thread.join(timeout=5)
    events = [
        json.loads(line.removeprefix("mcp-diagnostic ")) for line in path.read_text().splitlines()
    ]
    assert [(event["event"], event["dropped_count"]) for event in events] == [
        ("diagnostic_dropped", 3)
    ]


def test_diagnostic_readiness_waits_for_the_failed_session_end(tmp_path):
    path = tmp_path / "backend.log"
    events = [
        {"event": "session_start", "session_id": "good"},
        {"event": "session_start", "session_id": "bad"},
        {
            "event": "transport",
            "session_id": "good",
            "phase": "http11.receive_response_headers.complete",
            "status": 200,
        },
        {"event": "transport", "session_id": "bad", "phase": "connection.connect_tcp.failed"},
        {"event": "session_error", "session_id": "bad"},
        {"event": "session_end", "session_id": "good"},
    ]
    path.write_text("".join("mcp-diagnostic " + json.dumps(event) + "\n" for event in events))
    observed = threading.Event()

    def delayed_sink():
        assert observed.wait(2)
        with path.open("a", encoding="utf-8") as output:
            output.write(
                "mcp-diagnostic " + json.dumps({"event": "session_end", "session_id": "bad"}) + "\n"
            )

    def ready(records):
        observed.set()
        return _failed_connection_diagnostics_ready(records)

    thread = threading.Thread(target=delayed_sink)
    thread.start()
    try:
        _, records = _wait_for_diagnostic_events(path, ready, time.monotonic() + 2)
    finally:
        observed.set()
        thread.join()
    assert any(
        event["event"] == "session_end" and event["session_id"] == "bad" for event in records
    )


def test_diagnostic_readiness_waits_for_both_concurrent_requests(tmp_path):
    path = tmp_path / "backend.log"
    events = [
        {"event": "session_start", "session_id": "first"},
        {"event": "session_start", "session_id": "second"},
        {"event": "request_start", "session_id": "first"},
    ]
    path.write_text("".join("mcp-diagnostic " + json.dumps(event) + "\n" for event in events))
    observed = threading.Event()

    def delayed_sink():
        assert observed.wait(2)
        with path.open("a", encoding="utf-8") as output:
            output.write(
                "mcp-diagnostic "
                + json.dumps({"event": "request_start", "session_id": "second"})
                + "\n"
            )

    def ready(records):
        observed.set()
        return _concurrent_diagnostics_ready(records)

    thread = threading.Thread(target=delayed_sink)
    thread.start()
    try:
        _, records = _wait_for_diagnostic_events(path, ready, time.monotonic() + 2)
    finally:
        observed.set()
        thread.join()
    assert any(
        event["event"] == "request_start" and event["session_id"] == "second" for event in records
    )


def test_backend_logs_session_scoped_transport_events_without_secrets(clients, peer, tmp_path):
    started_ms = int(time.time() * 1000) - 1
    good = clients(peer[0] + "/mcp")
    good.initialize()
    assert good.call("sensitive-query")["value"] == "sensitive-query"
    bad = clients("http://127.0.0.1:1/unreachable")
    bad.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    deadline = time.monotonic() + 8
    assert bad.process.wait(timeout=8) == 2

    (endpoint,) = list((tmp_path / ".ucode" / "mcp-proxy").glob("*/endpoint.json"))
    path = endpoint.parent / "transport.log"
    text, events = _wait_for_diagnostic_events(path, _failed_connection_diagnostics_ready, deadline)
    assert all(isinstance(event["timestamp_ms"], int) for event in events)
    starts = [event for event in events if event["event"] == "session_start"]
    assert len(starts) == 2 and len({event["session_id"] for event in starts}) == 2
    assert any(event.get("phase", "").endswith("connect_tcp.failed") for event in events)
    assert any(event["event"] == "session_error" for event in events)
    assert any(event["event"] == "session_end" for event in events)
    assert any(
        event.get("phase", "").endswith("receive_response_headers.complete")
        and event.get("status") == 200
        for event in events
    )
    backend_text = (endpoint.parent / "backend.log").read_text(encoding="utf-8")
    assert "component-bearer" not in text + backend_text
    assert "sensitive-query" not in text + backend_text
    diagnostics = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts/cowork-inference/macos/diagnostics.py")
    )
    diagnostics["capture_connector_trace"](tmp_path / ".ucode/mcp-proxy", tmp_path, started_ms)
    artifact = (tmp_path / "connector-trace.json").read_text()
    captured = json.loads(artifact)["events"]
    assert any(event.get("phase", "").endswith("connect_tcp.failed") for event in captured)
    assert any(event["event"] == "session_end" for event in captured)
    assert "component-bearer" not in artifact
    assert "sensitive-query" not in artifact


def test_backend_fetches_external_bearer_for_each_request(clients, peer, bearer_helper):
    helper, observations = bearer_helper
    argv = [sys.executable, str(helper), str(observations)]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    client = clients(peer[0] + "/mcp", bearer="", bearer_command=command)
    client.initialize()
    first = client.call("first")
    second = client.call("second", 3)
    assert first["value"] == "first"
    assert second["value"] == "second"
    assert first["authorization"] != second["authorization"]
    minted = {
        f"Bearer {json.loads(line)['bearer']}" for line in observations.read_text().splitlines()
    }
    assert first["authorization"] in minted
    assert second["authorization"] in minted


@pytest.mark.skipif(os.name != "nt", reason="Windows console visibility")
@pytest.mark.parametrize("has_pythonw", [True, False], ids=["pythonw-present", "pythonw-absent"])
def test_backend_has_no_visible_windows_console(
    clients, peer, tmp_path, bearer_helper, has_pythonw
):
    environment = tmp_path / "python"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(environment)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    (environment / "Lib" / "site-packages" / "dependencies.pth").write_text(
        f"import site; site.addsitedir({sysconfig.get_path('purelib')!r})\n", encoding="utf-8"
    )
    pythonw = environment / "Scripts" / "pythonw.exe"
    assert pythonw.is_file()
    if not has_pythonw:
        pythonw.unlink()
    executable = str(environment / "Scripts" / "python.exe")
    helper, observations = bearer_helper
    command = subprocess.list2cmdline([executable, str(helper), str(observations)])
    client = clients(peer[0] + "/mcp", bearer="", bearer_command=command, executable=executable)
    try:
        client.initialize()
    finally:
        for backend_log in tmp_path.glob(".ucode/mcp-proxy/*/backend.log"):
            print(backend_log.read_text(encoding="utf-8", errors="replace"))
    (metadata,) = _endpoints(tmp_path)
    probe = """
import ctypes
import sys
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GetConsoleWindow.argtypes = []
kernel32.GetConsoleWindow.restype = wintypes.HWND
kernel32.AttachConsole.argtypes = [wintypes.DWORD]
kernel32.AttachConsole.restype = wintypes.BOOL
kernel32.FreeConsole.argtypes = []
kernel32.FreeConsole.restype = wintypes.BOOL
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

assert kernel32.FreeConsole(), "console observer could not detach its own console"
attached = kernel32.AttachConsole(int(sys.argv[1]))
if attached:
    try:
        window = kernel32.GetConsoleWindow()
        assert not user32.IsWindowVisible(window), "MCP backend has a visible Windows console"
    finally:
        kernel32.FreeConsole()
else:
    error = ctypes.get_last_error()
    assert error == 6, f"AttachConsole failed with {error}, expected ERROR_INVALID_HANDLE (6)"
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(metadata["pid"])],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stderr
    initial_fetches = len(observations.read_text().splitlines())
    first = client.call("no visible console")
    second = client.call("still no visible console", 3)
    assert first["value"] == "no visible console"
    assert second["value"] == "still no visible console"
    assert first["authorization"] != second["authorization"]
    fetches = [json.loads(line) for line in observations.read_text().splitlines()[initial_fetches:]]
    assert len(fetches) >= 2
    assert all(fetch["visible"] is False for fetch in fetches), fetches
    minted = {f"Bearer {fetch['bearer']}" for fetch in fetches}
    assert first["authorization"] in minted
    assert second["authorization"] in minted


def test_concurrent_agents_share_backend_with_distinct_sessions(clients, peer, tmp_path):
    url, sessions = peer
    first = clients(url + "/first", header="X-Agent: first", profile="one")
    second = clients(url + "/second", header="X-Agent: second", profile="two")
    # Both agents use request IDs 1 and 2; response routing must remain private.
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(
            pool.map(
                lambda item: item[0].initialize(item[1]),
                [(first, "first-agent"), (second, "second-agent")],
            )
        )
        responses = list(
            pool.map(lambda item: item[0].call(item[1]), [(first, "α"), (second, "β")])
        )
    assert len(_endpoints(tmp_path)) == 1
    assert responses[0]["session"] != responses[1]["session"]
    assert [(r["path"], r["value"], r["header"]) for r in responses] == [
        ("/first", "α", "first"),
        ("/second", "β", "second"),
    ]
    assert all(r["authorization"] == "Bearer component-bearer" for r in responses)
    (endpoint,) = list((tmp_path / ".ucode" / "mcp-proxy").glob("*/endpoint.json"))
    _, events = _wait_for_diagnostic_events(
        endpoint.parent / "transport.log", _concurrent_diagnostics_ready, time.monotonic() + 15
    )
    session_ids = {event["session_id"] for event in events if event["event"] == "session_start"}
    assert len(session_ids) == 2
    for session_id in session_ids:
        assert any(
            event["session_id"] == session_id and event["event"] == "request_start"
            for event in events
        )
    assert all(event["session_id"] in session_ids for event in events)
    for response, name in zip(responses, ["first-agent", "second-agent"], strict=True):
        assert len(sessions.user_agents[response["session"]]) == 2
        assert all(
            agent == mcp_proxy.ucode_user_agent(mcp_proxy.ug_version(), f"{name}/1")
            for agent in sessions.user_agents[response["session"]]
        )
    first.close()
    assert second.call("still alive", 3)["value"] == "still alive"


def test_default_schema_server_count_initializes_within_startup_budget(clients, peer, tmp_path):
    """Catch proxy overhead when a client checks 17 default-sized servers in sequence."""
    url, _ = peer
    started = time.monotonic()
    for i in range(17):
        clients(f"{url}/server-{i}").initialize()
    elapsed = time.monotonic() - started
    assert len(_endpoints(tmp_path)) == 1
    assert elapsed < 15, f"17 MCP servers initialized in {elapsed:.1f}s"


def test_explicit_user_agent_takes_precedence_over_client_info(clients, peer):
    url, sessions = peer
    client = clients(url + "/mcp", header="uSeR-aGeNt: custom/1")
    client.initialize("agent-from-client-info")
    session = client.call("hello")["session"]

    assert sessions.user_agents[session] == ["custom/1", "custom/1"]


def test_different_credential_environments_use_separate_backends(clients, peer, tmp_path):
    url, _ = peer
    first = clients(url + "/mcp", bearer="credential-one")
    second = clients(url + "/mcp", bearer="credential-two")
    first.initialize()
    second.initialize()
    assert first.call("one")["authorization"] == "Bearer credential-one"
    assert second.call("two")["authorization"] == "Bearer credential-two"
    assert len(_endpoints(tmp_path)) == 2


@pytest.mark.parametrize("reset", [False, True], ids=["eof", "reset"])
def test_backend_disconnect_reports_reconnect(reset):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=3) as relay_socket:
            backend_socket, _ = listener.accept()
            if reset:
                # SO_LINGER's fields are unsigned shorts on Windows and ints on Unix.
                backend_socket.setsockopt(
                    socket.SOL_SOCKET,
                    socket.SO_LINGER,
                    struct.pack("HH" if os.name == "nt" else "ii", 1, 0),
                )
            backend_socket.close()
            read_fd, write_fd = os.pipe()
            with os.fdopen(read_fd, "rb") as stdin:
                try:
                    with pytest.raises(RuntimeError, match="disconnected.*Reconnect"):
                        mcp_proxy_runtime.relay(relay_socket, stdin, io.BytesIO(), io.BytesIO())
                finally:
                    # Unblock the relay's reader before closing its fd on Windows.
                    os.close(write_fd)


def test_gateway_sign_in_challenge_reaches_the_agent(clients, peer):
    client = clients(peer[0] + "/needs-sign-in")
    client.send(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "component", "version": "1"},
            },
        }
    )
    reply = client.receive()
    assert reply["id"] == 1
    assert reply["error"]["code"] == -32006
    assert GATEWAY_SIGN_IN_URL in reply["error"]["message"]
    client.close()
    assert client.process.returncode == 0, client.process.stderr.read()
    # The session that saw the challenge must not take the shared backend down with it.
    other = clients(peer[0] + "/mcp")
    other.initialize()
    assert other.call("still-serving")["value"] == "still-serving"


def test_gateway_denial_of_a_notification_keeps_the_session(clients, peer):
    client = clients(peer[0] + "/connection-deleted")
    client.initialize()
    client.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    reply = client.receive()
    assert reply["id"] == 2
    assert reply["error"] == {"code": -32007, "message": GATEWAY_DENIAL_MESSAGE}
    client.close()
    assert client.process.returncode == 0, client.process.stderr.read()


def test_backend_crash_fails_session_and_next_agent_restarts(clients, peer, tmp_path):
    url, _ = peer
    first = clients(url + "/mcp")
    first.initialize()
    (metadata,) = _endpoints(tmp_path)
    os.kill(metadata["pid"], signal.SIGTERM)
    assert first.process.wait(timeout=8) == 2
    assert "disconnected" in first.process.stderr.read()
    second = clients(url + "/mcp")
    second.initialize()
    assert second.call("restarted")["value"] == "restarted"
    (replacement,) = _endpoints(tmp_path)
    assert replacement["pid"] != metadata["pid"]


def test_workspace_selectors_are_isolated_on_the_same_host(clients, peer, tmp_path):
    host, _ = peer
    first = clients(host + "/mcp", workspace=host, workspace_id="101")
    second = clients(host + "/mcp", workspace=host, workspace_id="202")
    third = clients(host + "/mcp", workspace=host, workspace_id="101")
    for client in [first, second, third]:
        client.initialize()
    assert [client.call("routing")["workspace_id"] for client in [first, second, third]] == [
        "101",
        "202",
        "101",
    ]
    assert len(_endpoints(tmp_path)) == 2


def test_private_endpoint_rejects_unauthenticated_local_connections(clients, peer, tmp_path):
    first = clients(peer[0] + "/mcp")
    first.initialize()
    (metadata,) = _endpoints(tmp_path)
    with socket.create_connection(("127.0.0.1", metadata["port"]), timeout=2) as sock:
        sock.sendall(b'{"secret":"incorrect"}\n')
        assert sock.recv(1024) == b""
    assert first.call("authenticated")["value"] == "authenticated"
    if os.name != "nt":
        (path,) = (tmp_path / ".ucode" / "mcp-proxy").glob("*/endpoint.json")
        assert path.stat().st_mode & 0o077 == 0
        assert path.parent.stat().st_mode & 0o077 == 0


def test_diagnostics_are_opt_in_and_isolate_shared_backends(clients, peer, tmp_path):
    url = peer[0] + "/mcp"
    ordinary = clients(url, diagnostics=False)
    ordinary.initialize()
    assert ordinary.call("ordinary")["value"] == "ordinary"
    (ordinary_endpoint,) = (tmp_path / ".ucode/mcp-proxy").glob("*/endpoint.json")

    traced = clients(url, diagnostics=True)
    traced.initialize()
    assert traced.call("traced")["value"] == "traced"
    endpoints = list((tmp_path / ".ucode/mcp-proxy").glob("*/endpoint.json"))
    assert len(endpoints) == 2
    traced_endpoint = next(p for p in endpoints if p != ordinary_endpoint)
    _wait_for_diagnostic_events(
        traced_endpoint.parent / "transport.log",
        lambda events: any(e["event"] == "request_start" for e in events),
        time.monotonic() + 8,
    )
    assert not list(ordinary_endpoint.parent.glob("transport.log*"))


def test_backend_exits_after_last_client_disconnects(tmp_path):
    directory = tmp_path / "idle-backend"
    directory.mkdir()

    async def scenario():
        backend = asyncio.create_task(mcp_proxy_daemon.run_backend(directory, idle_timeout=0.15))
        async with asyncio.timeout(5):
            while not (directory / "endpoint.json").exists():
                await asyncio.sleep(0.01)
            metadata = json.loads((directory / "endpoint.json").read_text())
            reader, writer = await asyncio.open_connection("127.0.0.1", metadata["port"])
            writer.write(json.dumps({"secret": metadata["secret"]}).encode() + b"\n")
            await writer.drain()
            assert json.loads(await reader.readline()) == {"ready": True}
            # A connected agent keeps the backend alive, even before session setup.
            await asyncio.sleep(0.2)
            assert not backend.done()
            writer.close()
            await writer.wait_closed()
            await backend
        assert not (directory / "endpoint.json").exists()

    asyncio.run(scenario())


def test_idle_backend_waits_for_queued_session_end(tmp_path, monkeypatch):
    directory = tmp_path / "idle-backend"
    directory.mkdir()
    entered = threading.Event()
    release = threading.Event()
    lines = []

    class BlockingLogger:
        handlers = []

        def info(self, _format, line):
            if '"event":"session_end"' in line:
                entered.set()
                assert release.wait(5)
            lines.append(line)

    async def no_op_run(*args, **kwargs):
        return None

    monkeypatch.setenv("UCODE_RELAYED_PROXY_DIAGNOSTICS", "1")
    monkeypatch.setattr(mcp_proxy_daemon, "_trace_logger", lambda _path: BlockingLogger())
    monkeypatch.setattr(mcp_proxy_daemon, "session_token_provider", lambda *args: lambda: "token")
    monkeypatch.setattr(mcp_proxy_daemon, "_run", no_op_run)

    async def scenario():
        backend = asyncio.create_task(mcp_proxy_daemon.run_backend(directory, idle_timeout=0.1))
        try:
            async with asyncio.timeout(5):
                while not (directory / "endpoint.json").exists():
                    await asyncio.sleep(0.01)
                metadata = json.loads((directory / "endpoint.json").read_text())
                reader, writer = await asyncio.open_connection("127.0.0.1", metadata["port"])
                writer.write(json.dumps({"secret": metadata["secret"]}).encode() + b"\n")
                await writer.drain()
                assert json.loads(await reader.readline()) == {"ready": True}
                writer.write(
                    json.dumps({"url": "http://example", "workspace": "example"}).encode() + b"\n"
                )
                await writer.drain()
                await reader.read()
                assert await asyncio.to_thread(entered.wait, 2)
                await asyncio.sleep(0.25)
                assert not backend.done()
                release.set()
                await backend
                writer.close()
                await writer.wait_closed()
        finally:
            release.set()

    asyncio.run(scenario())
    assert any('"event":"session_end"' in line for line in lines)


def test_pat_tokens_are_scoped_to_each_session(monkeypatch):
    # Replace only credential resolution: production providers and auth hooks run.
    monkeypatch.delenv("DATABRICKS_BEARER", raising=False)
    monkeypatch.setattr(mcp_proxy_daemon, "resolve_pat_token", lambda profile: f"pat-{profile}")
    first = mcp_proxy_daemon.session_token_provider("https://one", "one", True)
    second = mcp_proxy_daemon.session_token_provider("https://two", "two", True)

    async def scenario():
        async def authorize(provider):
            request = mcp_proxy._httpx().Request("POST", "https://component.example/mcp")
            auth = mcp_proxy._build_token_auth(
                str(request.url),
                "https://component.example",
                None,
                use_pat=True,
                token_provider=provider,
            )
            flow = auth.async_auth_flow(request)
            try:
                return (await anext(flow)).headers["Authorization"]
            finally:
                await flow.aclose()

        tokens = await asyncio.gather(authorize(first), authorize(second))
        assert tokens == ["Bearer pat-one", "Bearer pat-two"]

    asyncio.run(scenario())
    assert "DATABRICKS_BEARER" not in os.environ


def test_login_output_reaches_only_its_own_client():
    async def scenario():
        accepted = asyncio.Queue()

        async def accept(reader, writer):
            await accepted.put(mcp_proxy_daemon._SessionIO(reader, writer))

        server = await asyncio.start_server(accept, "127.0.0.1", 0)
        async with server:
            first_reader, first_writer = await asyncio.open_connection(
                "127.0.0.1", server.sockets[0].getsockname()[1]
            )
            first = await accepted.get()
            second_reader, second_writer = await asyncio.open_connection(
                "127.0.0.1", server.sockets[0].getsockname()[1]
            )
            second = await accepted.get()
            try:
                async with first.login_output() as output:
                    # A real subprocess writes to the fd the login CLI receives.
                    await anyio.to_thread.run_sync(
                        lambda: subprocess.run(
                            [sys.executable, "-c", "print('browser login URL')"],
                            stdin=subprocess.DEVNULL,
                            stdout=output,
                            stderr=output,
                            timeout=5,
                            check=True,
                        )
                    )
                    async with asyncio.timeout(3):
                        assert json.loads(await first_reader.readline()) == {
                            "stderr": "browser login URL" + os.linesep
                        }
                await second.send({"message": "second session"})
                assert json.loads(await second_reader.readline()) == {"message": "second session"}
            finally:
                for writer in [first_writer, second_writer, first.writer, second.writer]:
                    writer.close()
                    await writer.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("contents", ["not JSON", "[]", '{"protocol":1,"port":-1}'])
def test_invalid_endpoint_metadata_is_recoverable(tmp_path, contents):
    (tmp_path / "endpoint.json").write_text(contents)
    assert mcp_proxy_runtime._connect(tmp_path) is None


def test_runtime_directory_cannot_be_a_symlink(tmp_path):
    destination = tmp_path / "private"
    destination.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(destination, target_is_directory=True)
    with pytest.raises(RuntimeError, match="private to your user"):
        mcp_proxy_runtime.private_directory(link)


def test_bad_session_does_not_stop_other_agents(clients, peer):
    good = clients(peer[0] + "/mcp")
    good.initialize()
    bad = clients("http://127.0.0.1:1/unreachable")
    bad.send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert bad.process.wait(timeout=8) == 2
    assert good.call("survived")["value"] == "survived"
