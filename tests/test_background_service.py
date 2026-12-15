"""ug's per-user background services: install, restart and removal on each OS."""

from __future__ import annotations

import http.client
import json
import os
import plistlib
import re
import socket
import socketserver
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import Mock

import pytest

from ucode import background_service, managed_files

_SERVICE_PATH = background_service.service_path
_PROBE = background_service.probe
_RUN = background_service._run
SERVICE = background_service.BackgroundService(
    label="com.databricks.ug-test", unit="ug-test.service"
)
ARGV = ["/opt/ug/bin/ug", "copilot-app-relay"]


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(background_service, "service_path", _SERVICE_PATH)
    monkeypatch.setattr(background_service, "_run", _RUN)
    monkeypatch.setattr(background_service.Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    for name in background_service.SERVICE_ENV:
        monkeypatch.setenv(name, "unset")
        monkeypatch.delenv(name)


def _os(monkeypatch, value):
    monkeypatch.setattr(background_service, "current_os", lambda: value)


def test_systemd_unit_lifecycle(tmp_path, monkeypatch):
    _os(monkeypatch, managed_files.OS.LINUX)
    commands = []
    monkeypatch.setattr(
        background_service.subprocess_cross_os,
        "run",
        Mock(side_effect=lambda argv, **_: commands.append(argv[2:])),
    )
    path = tmp_path / ".config" / "systemd" / "user" / "ug-test.service"

    background_service.ensure(SERVICE, ARGV)
    text = path.read_text()
    assert text.startswith(background_service.MARKER)
    assert "StartLimitIntervalSec=0" in text
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    assert 'ExecStart="/opt/ug/bin/ug" "copilot-app-relay"' in text
    assert "Restart=on-failure" in text
    assert 'Environment="PATH=/usr/bin"' in text
    assert "WantedBy=default.target" in text
    background_service.ensure(SERVICE, ARGV)
    background_service.ensure(SERVICE, ARGV, restart=True)
    assert background_service.installed(SERVICE)
    assert background_service.remove(SERVICE)
    assert not path.exists()
    assert not background_service.remove(SERVICE)
    assert commands == [
        ["link", str(path)],
        ["daemon-reload"],
        ["enable", "ug-test.service"],
        ["restart", "ug-test.service"],
        # Unchanged: start a stopped one without restarting a running one.
        ["enable", "ug-test.service"],
        ["start", "ug-test.service"],
        ["enable", "ug-test.service"],
        ["restart", "ug-test.service"],
        ["disable", "--now", "ug-test.service"],
        ["daemon-reload"],
    ]


def test_launch_agent_lifecycle(tmp_path, monkeypatch):
    _os(monkeypatch, managed_files.OS.MACOS)
    monkeypatch.setattr(background_service.os, "getuid", lambda: 501, raising=False)
    target = "gui/501/com.databricks.ug-test"
    loaded = False
    commands = []

    def launchctl(argv, **_kwargs):
        nonlocal loaded
        commands.append(argv[1:])
        if argv[1] == "bootstrap":
            loaded = True
        elif argv[1] == "bootout":
            loaded = False
        elif not loaded:
            raise CalledProcessError(113, argv, stderr="Could not find service")

    monkeypatch.setattr(background_service.subprocess_cross_os, "run", Mock(side_effect=launchctl))
    path = tmp_path / "Library" / "LaunchAgents" / "com.databricks.ug-test.plist"

    background_service.ensure(SERVICE, ARGV)
    assert plistlib.loads(path.read_bytes()) == {
        "Label": "com.databricks.ug-test",
        "ProgramArguments": ARGV,
        "EnvironmentVariables": {"PATH": "/usr/bin"},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
    }
    background_service.ensure(SERVICE, ARGV)
    background_service.ensure(SERVICE, ARGV, restart=True)
    assert background_service.remove(SERVICE)
    assert not path.exists()
    assert commands == [
        ["print", target],
        ["bootstrap", "gui/501", str(path)],
        ["print", target],
        ["print", target],
        ["bootout", target],
        ["print", target],
        ["bootstrap", "gui/501", str(path)],
        ["bootout", target],
    ]


def test_scheduled_task_lifecycle(tmp_path, monkeypatch):
    _os(monkeypatch, managed_files.OS.WINDOWS)
    monkeypatch.setenv("USERDOMAIN", "CORP")
    monkeypatch.setenv("USERNAME", "dev")
    registered = running = False
    verbs = []

    def schtasks(argv, **_kwargs):
        nonlocal registered, running
        verb = argv[1]
        verbs.append(verb)
        assert argv[2:4] == ["/TN", "com.databricks.ug-test"]
        if verb == "/Create":
            registered = True
        elif verb == "/Delete":
            registered = running = False
        elif not registered or (verb == "/End" and not running):
            raise CalledProcessError(1, argv, stderr="ERROR:")
        elif verb in ("/Run", "/End"):
            running = verb == "/Run"

    monkeypatch.setattr(background_service.subprocess_cross_os, "run", Mock(side_effect=schtasks))
    path = tmp_path / ".ucode" / "com.databricks.ug-test.xml"

    background_service.ensure(
        SERVICE, ["C:\\py\\pythonw.exe", "-m", "ucode.cli", "copilot-app-relay"]
    )
    assert path.read_bytes().startswith((b"\xff\xfe", b"\xfe\xff"))
    task = path.read_text(encoding="utf-16")
    assert "<Command>C:\\py\\pythonw.exe</Command>" in task
    assert "<Arguments>-m ucode.cli copilot-app-relay</Arguments>" in task
    assert "<UserId>CORP\\dev</UserId>" in task
    argv = ["C:\\py\\pythonw.exe", "-m", "ucode.cli", "copilot-app-relay"]
    background_service.ensure(SERVICE, argv)
    background_service.ensure(SERVICE, argv, restart=True)
    assert background_service.remove(SERVICE)
    assert not registered and not path.exists()
    assert verbs == [
        *["/End", "/Create", "/Run"],
        *["/Query", "/Run"],
        *["/Query", "/End", "/Run"],
        *["/End", "/Delete"],
    ]


def test_carries_proxy_and_tls_settings(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    monkeypatch.setenv("no_proxy", ".example.com")
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/corp/ca.pem")
    env = background_service.service_env()
    assert env["HTTPS_PROXY"] == "http://proxy.example.com:8080"
    assert env["no_proxy"] == ".example.com"
    assert env["SSL_CERT_FILE"] == "/etc/corp/ca.pem"


def test_never_replaces_or_removes_a_service_file_ug_did_not_write(tmp_path, monkeypatch):
    _os(monkeypatch, managed_files.OS.LINUX)
    run = Mock()
    monkeypatch.setattr(background_service.subprocess_cross_os, "run", run)
    path = background_service.service_path(SERVICE)
    path.parent.mkdir(parents=True)
    path.write_text("[Service]\nExecStart=/bin/true\n")
    with pytest.raises(RuntimeError, match="unmanaged"):
        background_service.ensure(SERVICE, ARGV)
    assert not background_service.remove(SERVICE)
    assert path.read_text() == "[Service]\nExecStart=/bin/true\n"
    run.assert_not_called()


def test_systemd_escapes_arguments():
    text = background_service._unit_text(["/opt/u g/ug", "--x", "100%$HOME"], {})
    assert 'ExecStart="/opt/u g/ug" "--x" "100%%$$HOME"' in text


def test_only_the_background_service_installs_services():
    root = Path(background_service.__file__).parent
    manager = re.compile(r"\b(launchctl|systemctl|schtasks)\b|LaunchAgents|\[Install\]")
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file()
        and path.suffix in (".py", ".sh", ".ps1", ".mjs", ".ts")
        and path.name != "background_service.py"
        and manager.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    # Every always-on background process is a listener of ug's one background service.
    assert offenders == []


class _Echo(BaseHTTPRequestHandler):
    """A listener's handler: answers its name and the path it saw."""

    name = "echo"
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        return

    def do_GET(self):
        body = f"{self.name} {self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _unbound(name: str, port: int) -> socketserver.BaseServer:
    handler = type(f"{name}Handler", (_Echo,), {"name": name})
    server = socketserver.TCPServer(("127.0.0.1", port), handler, bind_and_activate=False)
    server.socket.close()
    return server


callers: list[bool] = []


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setattr(
        background_service, "_start_route", lambda entry, port: _unbound(entry.name, port)
    )
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = probe_socket.getsockname()[1]
    entries = [
        background_service.Listener("alpha", "/alpha/", "ucode.x:a", strip_prefix=True),
        background_service.Listener("beta", "/s3cret/", "ucode.x:b", exact_paths=["/mcp/readonly"]),
    ]
    callers.clear()
    callers.append(True)
    server = background_service.start(
        entries, port, "k3y", caller_allowed=lambda peer, p: callers[-1]
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield port
    server.shutdown()
    server.server_close()


def _get(conn: http.client.HTTPConnection, path: str) -> tuple[int, str]:
    conn.request("GET", path)
    response = conn.getresponse()
    return response.status, response.read().decode()


def test_routes_each_connection_by_its_first_path(host):
    alpha = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    assert _get(alpha, "/alpha/v1/traces") == (200, "alpha /v1/traces")
    assert _get(alpha, "/alpha/v1/traces?x=1") == (200, "alpha /v1/traces?x=1")
    beta = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    assert _get(beta, "/s3cret/responses") == (200, "beta /s3cret/responses")
    for conn in (alpha, beta):
        conn.close()


def test_another_listeners_request_on_the_same_connection_is_misdirected(host):
    conn = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    assert _get(conn, "/alpha/x")[0] == 200
    assert _get(conn, "/s3cret/x")[0] == 421
    conn.close()
    retry = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    assert _get(retry, "/s3cret/x") == (200, "beta /s3cret/x")
    retry.close()


def test_unknown_paths_get_404(host):
    conn = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    assert _get(conn, "/nobody/here")[0] == 404
    conn.close()


def test_health_proves_the_service_and_lists_its_listeners(host, monkeypatch):
    monkeypatch.setattr(background_service, "probe", _PROBE)
    background_service._save({"port": host, "key": "k3y", "listeners": {}})
    assert background_service.probe() == ("ours", frozenset({"alpha", "beta"}))
    background_service._save({"port": host, "key": "another-key", "listeners": {}})
    assert background_service.probe()[0] == "other"
    versions = iter(["0.9.0", "1.0.0"])
    monkeypatch.setattr(background_service, "_ug_version", lambda: next(versions))
    background_service._save({"port": host, "key": "k3y", "listeners": {}})
    assert background_service.probe()[0] == "stale"


def test_probe_sees_nothing_listening(monkeypatch):
    monkeypatch.setattr(background_service, "probe", _PROBE)
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    background_service._save({"port": port, "key": "k", "listeners": {}})
    assert background_service.probe() == ("down", frozenset())


@pytest.fixture
def units(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(background_service, "ug_argv", lambda sub: ["/opt/ug/bin/ug", *sub])
    monkeypatch.setattr(
        background_service,
        "ensure",
        lambda service, argv, restart=False, env=None: calls.append(
            ("ensure", service.unit, restart)
        ),
    )
    monkeypatch.setattr(
        background_service,
        "remove",
        lambda service, **_kwargs: calls.append(("remove", service.unit)) or True,
    )
    monkeypatch.setattr(
        background_service, "installed", lambda service: service is background_service.SERVICE
    )
    monkeypatch.delenv(background_service.PORT_ENV, raising=False)
    return calls


def test_enable_picks_a_port_once_and_runs_one_service(units):
    port = background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    assert port in background_service.PORT_RANGE
    assert port not in background_service._services_ports()
    assert (
        background_service.enable(background_service.Listener("beta", "/beta/", "ucode.x:b"))
        == port
    )
    assert sorted(background_service.listeners()) == ["alpha", "beta"]
    assert background_service.url("/beta/v1") == f"http://127.0.0.1:{port}/beta/v1"
    if os.name != "nt":
        assert background_service.config_path().stat().st_mode & 0o777 == 0o600
    assert {call[1] for call in units if call[0] == "ensure"} == {"ug-background.service"}
    # The Codex service earlier ug versions installed goes only once Codex migrates off it.
    assert ("remove", "ug-codex-otel.service") not in units


def test_fixed_claude_listener_shares_service_without_moving_existing_port(monkeypatch):
    monkeypatch.setattr(
        background_service,
        "_start_route",
        lambda entry, port: _unbound("claude", port),
    )
    ports = []
    for _ in range(2):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            ports.append(sock.getsockname()[1])
    main_port, fixed_port = ports
    entry = background_service.Listener(
        "claude",
        "/claude-subscription-relay/",
        "ucode.x:claude",
        strip_prefix=True,
        fixed_port=fixed_port,
    )
    main = background_service.start([entry], main_port, "key", caller_allowed=lambda *_: True)
    fixed = background_service.start([entry], fixed_port, "key", caller_allowed=lambda *_: True)
    threads = [
        threading.Thread(target=server.serve_forever, daemon=True) for server in (main, fixed)
    ]
    for thread in threads:
        thread.start()
    try:
        assert main.routes == {}
        assert sorted(fixed.routes) == ["claude"]
        first = http.client.HTTPConnection("127.0.0.1", fixed_port, timeout=5)
        second = http.client.HTTPConnection("127.0.0.1", fixed_port, timeout=5)
        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(_get, first, "/claude-subscription-relay/v1/messages")
            two = pool.submit(_get, second, "/claude-subscription-relay/v1/messages")
            assert one.result() == (200, "claude /v1/messages")
            assert two.result() == (200, "claude /v1/messages")
        first.close()
        assert _get(second, "/claude-subscription-relay/v1/messages") == (
            200,
            "claude /v1/messages",
        )
        second.close()
        assert main.server_address[1] == main_port
    finally:
        for server in (main, fixed):
            server.shutdown()
            server.server_close()


def test_fixed_port_collision_is_refused_before_listener_registration(units, tmp_path, monkeypatch):
    monkeypatch.setattr(background_service.config_io, "APP_DIR", tmp_path)
    holder = socketserver.TCPServer(("127.0.0.1", 0), _Echo)
    thread = threading.Thread(target=holder.serve_forever, daemon=True)
    thread.start()
    fixed_port = holder.server_address[1]
    entry = background_service.Listener(
        "claude",
        "/claude-subscription-relay/",
        "ucode.x:claude",
        fixed_port=fixed_port,
    )
    try:
        with pytest.raises(RuntimeError, match="fixed endpoint"):
            background_service.enable(entry)
        assert background_service.listener("claude") is None
        assert units == []
    finally:
        holder.shutdown()
        holder.server_close()


@pytest.mark.parametrize(
    ("replacement_host", "replacement_workspace_id"),
    [("https://workspace-a", "99"), ("https://workspace-b", "42")],
)
def test_fixed_listener_cannot_retarget_existing_clients_to_another_workspace(
    tmp_path, monkeypatch, replacement_host, replacement_workspace_id
):
    monkeypatch.setattr(background_service.config_io, "APP_DIR", tmp_path)
    registered = background_service.Listener(
        "claude",
        "/claude-subscription-relay/",
        "ucode.x:claude",
        args={"host": "https://workspace-a", "workspace_id": "42"},
        host="https://workspace-a",
        workspace_id="42",
        fixed_port=background_service.CLAUDE_RELAY_FIXED_PORT,
    )
    background_service._save(
        {
            "port": 24681,
            "key": "private-test-key",
            "listeners": {registered.name: background_service.asdict(registered)},
        }
    )
    replacement = background_service.Listener(
        **{
            **background_service.asdict(registered),
            "args": {"host": replacement_host, "workspace_id": replacement_workspace_id},
            "host": replacement_host,
            "workspace_id": replacement_workspace_id,
        }
    )

    with pytest.raises(RuntimeError, match="another workspace"):
        background_service.enable(replacement)

    assert background_service.listener("claude") == registered


def test_simultaneous_fixed_listener_registration_is_serialized(units, tmp_path, monkeypatch):
    monkeypatch.setattr(background_service.config_io, "APP_DIR", tmp_path)
    entry = background_service.Listener(
        "claude",
        "/claude-subscription-relay/",
        "ucode.x:claude",
        fixed_port=background_service.CLAUDE_RELAY_FIXED_PORT,
    )
    service_up = False
    ensure_calls = []

    def probe_port(*_args, **_kwargs):
        return ("ours", frozenset({"claude"})) if service_up else ("down", frozenset())

    def ensure(*_args, **_kwargs):
        nonlocal service_up
        ensure_calls.append(1)
        service_up = True

    monkeypatch.setattr(background_service, "probe_port", probe_port)
    monkeypatch.setattr(background_service, "ensure", ensure)
    monkeypatch.setattr(background_service, "wait_until_up", lambda *_a, **_k: "ours")
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: background_service.enable(entry), range(8)))

    assert len(set(results)) == 1
    assert background_service.listener("claude") == entry
    assert len(ensure_calls) == 1


@pytest.mark.parametrize(("initial_state", "restart"), [("down", False), ("stale", True)])
def test_fixed_listener_recovers_after_service_crash_or_stale_version(
    units, tmp_path, monkeypatch, initial_state, restart
):
    monkeypatch.setattr(background_service.config_io, "APP_DIR", tmp_path)
    entry = background_service.Listener(
        "claude",
        "/claude-subscription-relay/",
        "ucode.x:claude",
        fixed_port=background_service.CLAUDE_RELAY_FIXED_PORT,
    )
    background_service._save(
        {
            "port": 24681,
            "key": "private-test-key",
            "listeners": {entry.name: background_service.asdict(entry)},
        }
    )
    service_up = False
    ensure_calls = []

    def probe_port(*_args, **_kwargs):
        if service_up:
            return "ours", frozenset({"claude"})
        return initial_state, frozenset()

    def ensure(*_args, **kwargs):
        nonlocal service_up
        ensure_calls.append(kwargs["restart"])
        service_up = True

    monkeypatch.setattr(background_service, "probe_port", probe_port)
    monkeypatch.setattr(background_service, "ensure", ensure)

    assert background_service.ensure_running("claude") == "ours"
    assert ensure_calls == [restart]


def test_an_unchanged_listener_starts_a_stopped_service_without_a_restart(units, monkeypatch):
    entry = background_service.Listener("alpha", "/alpha/", "ucode.x:a")
    background_service.enable(entry)
    monkeypatch.setattr(
        background_service, "probe_port", lambda *_a, **_k: ("ours", frozenset({"alpha"}))
    )
    units.clear()
    background_service.enable(entry)
    assert units[0] == ("ensure", "ug-background.service", False)


def test_the_port_setting_wins(units, monkeypatch):
    monkeypatch.setenv(background_service.PORT_ENV, "24680")
    assert (
        background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
        == 24680
    )
    monkeypatch.setenv(background_service.PORT_ENV, "80")
    with pytest.raises(RuntimeError, match=background_service.PORT_ENV):
        background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))


@pytest.mark.parametrize(
    ("prefix", "entrypoint", "message"),
    [
        ("/alpha/x/", "ucode.x:a", "overlapping"),
        ("/al/", "ucode.x:a", None),
        ("/ug-background/x/", "ucode.x:a", "/ug-background/"),
        ("nope", "ucode.x:a", "prefix"),
        ("/gamma/", "os:system", "entry point"),
    ],
)
def test_listener_paths_never_overlap(units, prefix, entrypoint, message):
    background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    gamma = background_service.Listener("gamma", prefix, entrypoint)
    if message is None:
        background_service.enable(gamma)
        return
    with pytest.raises(RuntimeError, match=message):
        background_service.enable(gamma)


def test_a_port_held_by_another_program_is_refused(units, monkeypatch):
    monkeypatch.setattr(background_service, "probe_port", lambda *_a, **_k: ("other", frozenset()))
    with pytest.raises(RuntimeError, match="Another program holds"):
        background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))


def test_disable_stops_the_service_with_its_last_listener(units, monkeypatch):
    monkeypatch.setattr(background_service, "probe_port", lambda *_a, **_k: ("down", frozenset()))
    background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    background_service.enable(background_service.Listener("beta", "/beta/", "ucode.x:b"))
    units.clear()
    assert background_service.disable("alpha")
    assert units == [("ensure", "ug-background.service", True)]
    assert background_service.disable("beta")
    assert units[-1] == ("remove", "ug-background.service")
    assert not background_service.config_path().exists()
    assert not background_service.disable("beta")


def test_disabling_last_listener_keeps_registry_when_service_stop_fails(tmp_path, monkeypatch):
    _os(monkeypatch, managed_files.OS.LINUX)
    monkeypatch.setattr(background_service.config_io, "APP_DIR", tmp_path / "app")
    entry = background_service.Listener("claude", "/claude/", "ucode.x:claude")
    background_service._save(
        {
            "port": 24681,
            "key": "test-key",
            "listeners": {entry.name: background_service.asdict(entry)},
        }
    )
    unit_path = background_service.service_path(background_service.SERVICE)
    unit_path.parent.mkdir(parents=True, exist_ok=True)
    unit_path.write_text(background_service.MARKER, encoding="utf-8")
    monkeypatch.setattr(
        background_service.subprocess_cross_os,
        "run",
        Mock(side_effect=CalledProcessError(1, ["systemctl"], stderr="stop failed")),
    )

    with pytest.raises(RuntimeError, match="stop failed"):
        background_service.disable(entry.name)

    assert background_service.listener(entry.name) == entry
    assert unit_path.exists()
    assert background_service.config_path().exists()


@pytest.mark.parametrize(
    "os_value", [managed_files.OS.LINUX, managed_files.OS.MACOS, managed_files.OS.WINDOWS]
)
def test_verified_remove_is_idempotent_and_checks_platform_stop(tmp_path, monkeypatch, os_value):
    _os(monkeypatch, os_value)
    if os_value is managed_files.OS.MACOS:
        monkeypatch.setattr(background_service.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(background_service.config_io, "APP_DIR", tmp_path / "app")
    path = background_service.service_path(background_service.SERVICE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(background_service.MARKER, encoding="utf-8")
    monkeypatch.setattr(
        background_service,
        "installed",
        lambda service: service is background_service.SERVICE and path.is_file(),
    )
    commands = []
    loaded = True

    def run(argv, **_kwargs):
        nonlocal loaded
        commands.append(argv)
        if argv[:2] == ["launchctl", "print"] and not loaded:
            raise CalledProcessError(113, argv, stderr="Could not find service")
        if argv[:2] == ["launchctl", "bootout"]:
            loaded = False
        return Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(background_service.subprocess_cross_os, "run", run)

    assert background_service.remove(background_service.SERVICE, require_stopped=True)
    assert not path.exists()
    assert not background_service.remove(background_service.SERVICE, require_stopped=True)
    if os_value is managed_files.OS.LINUX:
        assert [argv[-1] for argv in commands] == ["ug-background.service", "daemon-reload"]
    elif os_value is managed_files.OS.MACOS:
        assert [argv[1] for argv in commands] == ["print", "bootout", "print", "print"]
    else:
        assert [argv[1] for argv in commands] == ["/Query", "/End", "/Delete"]


def test_disabling_claude_relay_keeps_other_listeners_running(units, monkeypatch):
    monkeypatch.setattr(background_service, "probe_port", lambda *_a, **_k: ("down", frozenset()))
    monkeypatch.setattr(background_service, "wait_until_up", lambda *_a, **_k: "ours")
    claude = background_service.Listener(
        "claude-subscription-relay", "/claude-relay/", "ucode.x:claude", fixed_port=24161
    )
    codex = background_service.Listener("codex-relay", "/codex-relay/", "ucode.x:codex")
    background_service.enable(claude)
    background_service.enable(codex)
    units.clear()

    assert background_service.disable(claude.name)

    assert set(background_service.listeners()) == {codex.name}
    assert set(json.loads(background_service.config_path().read_text())["listeners"]) == {
        codex.name
    }
    assert units == [("ensure", "ug-background.service", True)]


def test_disabling_listener_restores_registry_when_service_restart_fails(units, monkeypatch):
    background_service.enable(background_service.Listener("claude", "/claude/", "ucode.x:a"))
    background_service.enable(background_service.Listener("codex", "/codex/", "ucode.x:b"))
    before = background_service._load()

    def fail_restart(*_args, **_kwargs):
        raise RuntimeError("service manager is unavailable")

    monkeypatch.setattr(background_service, "ensure", fail_restart)
    with pytest.raises(RuntimeError, match="service manager is unavailable"):
        background_service.disable("claude")

    assert background_service._load() == before
    assert set(background_service.listeners()) == {"claude", "codex"}


def test_move_to_restarts_on_the_new_port(units):
    background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    units.clear()
    background_service.move_to(24680)
    assert background_service.port() == 24680
    assert units == [("ensure", "ug-background.service", True)]


def test_describe_names_each_listener(units, monkeypatch):
    background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    background_service.enable(background_service.Listener("beta", "/beta/", "ucode.x:b"))
    monkeypatch.setattr(
        background_service, "probe_port", lambda *_a, **_k: ("ours", frozenset({"alpha"}))
    )
    rows = dict(background_service.describe())
    assert rows["alpha"].startswith("running on 127.0.0.1:")
    assert rows["beta"].startswith("not running")
    monkeypatch.setattr(background_service, "probe_port", lambda *_a, **_k: ("other", frozenset()))
    assert "another program" in dict(background_service.describe())["alpha"]


def test_a_broken_listener_does_not_stop_the_others(monkeypatch):
    def start_route(entry, port):
        if entry.name == "broken":
            raise RuntimeError("no settings")
        return _unbound(entry.name, port)

    monkeypatch.setattr(background_service, "_start_route", start_route)
    lines = []
    server = background_service.start(
        [
            background_service.Listener("broken", "/broken/", "ucode.x:a"),
            background_service.Listener("alpha", "/alpha/", "ucode.x:b"),
        ],
        0,
        "k",
        log=lines.append,
    )
    try:
        assert sorted(server.routes) == ["alpha"]
        assert "broken" in lines[0]
    finally:
        server.server_close()


def test_one_process_selects_one_workspace_per_host(units):
    background_service.enable(
        background_service.Listener(
            "alpha", "/alpha/", "ucode.x:a", host="https://h", workspace_id="1"
        )
    )
    background_service.enable(
        background_service.Listener(
            "beta", "/beta/", "ucode.x:b", host="https://h", workspace_id="1"
        )
    )
    with pytest.raises(RuntimeError, match="one workspace per host"):
        background_service.enable(
            background_service.Listener(
                "gamma", "/gamma/", "ucode.x:c", host="https://h/", workspace_id="2"
            )
        )


def test_only_configure_records_the_shells_settings(units, monkeypatch):
    from ucode import managed_files

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    monkeypatch.setenv("HTTPS_PROXY", "http://other.example.com:8080")
    background_service.enable(background_service.Listener("beta", "/beta/", "ucode.x:b"))
    assert background_service._load()["env"]["HTTPS_PROXY"] == "http://proxy.example.com:8080"
    managed_files.request_explicit_managed_writes("ug configure")
    background_service.enable(background_service.Listener("beta", "/beta/", "ucode.x:b"))
    assert background_service._load()["env"]["HTTPS_PROXY"] == "http://other.example.com:8080"


def test_nothing_to_run_exits_cleanly(capsys):
    background_service.serve()
    assert "nothing to run" in capsys.readouterr().err


def test_a_service_without_output_streams_writes_to_its_log(monkeypatch):
    monkeypatch.setattr(background_service.sys, "stdout", None)
    monkeypatch.setattr(background_service.sys, "stderr", None)
    background_service.serve()
    assert "nothing to run" in background_service.log_path().read_text(encoding="utf-8")


def test_a_taken_port_starts_no_listener(monkeypatch):
    started = []
    monkeypatch.setattr(
        background_service, "_start_route", lambda entry, port: started.append(entry)
    )
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        with pytest.raises(OSError):
            background_service.start(
                [background_service.Listener("alpha", "/alpha/", "ucode.x:a")],
                holder.getsockname()[1],
                "k",
            )
    assert started == []


def test_a_pat_listener_reads_its_own_pat_without_exporting_it(monkeypatch):
    monkeypatch.setattr("ucode.databricks.resolve_pat_token", lambda profile: f"pat-{profile}")
    monkeypatch.setenv("DATABRICKS_BEARER", "unset")
    monkeypatch.delenv("DATABRICKS_BEARER")

    def oauth(force: bool) -> str:
        return "oauth"

    assert background_service.listener_token({"profile": "a"}, oauth) is oauth
    token = background_service.listener_token({"use_pat": True, "profile": "a"}, oauth)
    assert token(False) == "pat-a"
    assert "DATABRICKS_BEARER" not in os.environ


def test_an_exact_path_reaches_its_listener_unstripped(host):
    conn = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    assert _get(conn, "/mcp/readonly") == (200, "beta /mcp/readonly")
    conn.close()


def test_another_os_user_is_turned_away_before_any_listener(host):
    callers.append(False)
    conn = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    conn.request("GET", "/alpha/x")
    response = conn.getresponse()
    body = json.loads(response.read())
    conn.close()
    assert response.status == 400
    assert "another user of this machine" in body["error"]["message"]


@pytest.mark.parametrize(
    "headers",
    [{"Host": "localhost"}, {"Host": "evil.example"}, {"Origin": "https://evil.example"}],
)
def test_requests_from_browsers_or_other_hosts_are_refused(host, headers):
    conn = http.client.HTTPConnection("127.0.0.1", host, timeout=5)
    conn.request("GET", "/alpha/x", headers={"Host": f"127.0.0.1:{host}", **headers})
    assert conn.getresponse().status == 403
    conn.close()


def test_exact_paths_never_overlap_another_listener(units):
    background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    with pytest.raises(RuntimeError, match="overlapping"):
        background_service.enable(
            background_service.Listener("beta", "/beta/", "ucode.x:b", exact_paths=["/alpha/x"])
        )
    with pytest.raises(RuntimeError, match="can't serve"):
        background_service.enable(
            background_service.Listener(
                "beta", "/beta/", "ucode.x:b", exact_paths=["/ug-background/health"]
            )
        )


def test_enable_replaces_a_listeners_earlier_name(units):
    background_service.enable(background_service.Listener("old", "/same/", "ucode.x:a"))
    background_service.enable(
        background_service.Listener("new", "/same/", "ucode.x:a"), replaces=["old"]
    )
    assert list(background_service.listeners()) == ["new"]


def test_describe_uses_each_listeners_display_name(units, monkeypatch):
    background_service.enable(
        background_service.Listener("alpha", "/alpha/", "ucode.x:a", display="Alpha relay")
    )
    monkeypatch.setattr(
        background_service, "probe_port", lambda *_a, **_k: ("ours", frozenset({"alpha"}))
    )
    assert [row[0] for row in background_service.describe()] == ["Alpha relay"]


def test_the_windows_task_sets_the_configuring_profile_before_ug_loads(monkeypatch, tmp_path):
    _os(monkeypatch, managed_files.OS.WINDOWS)
    monkeypatch.setenv("USERPROFILE", r"D:\case\home")
    argv = background_service.ug_argv(["background-service"])
    assert argv[1] == "-c"
    namespace: dict = {}
    code = argv[2].replace("from ucode.cli import main; main()", "")
    monkeypatch.setattr(background_service.sys, "argv", list(background_service.sys.argv))
    exec(code, namespace)  # noqa: S102 - the bootstrap ug writes into the task
    assert os.environ["USERPROFILE"] == r"D:\case\home"
    assert background_service.sys.argv == ["ug", "background-service"]


def test_systemctl_finds_the_user_manager_without_a_login_session(monkeypatch, tmp_path):
    _os(monkeypatch, managed_files.OS.LINUX)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "unset")
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.setattr(background_service.os, "getuid", lambda: 1000, raising=False)
    runtime = tmp_path / "run"
    (runtime / "bus").mkdir(parents=True)
    monkeypatch.setattr(
        background_service, "Path", lambda p: runtime if p.startswith("/run/user/") else Path(p)
    )
    seen = {}
    monkeypatch.setattr(
        background_service.subprocess_cross_os,
        "run",
        lambda argv, **kwargs: seen.update(kwargs),
    )
    background_service._run(["systemctl", "--user", "daemon-reload"])
    assert seen["env"]["XDG_RUNTIME_DIR"] == str(runtime)


def _renamed_install(monkeypatch, units, *, comes_up: bool) -> int:
    """A service an earlier ug installed as ug-login, with its config under the old name."""
    old = background_service.RENAMED_SERVICE
    background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    chosen = background_service.port()
    background_service.config_path().rename(background_service._renamed_config_path())
    removed: set[str] = set()
    monkeypatch.setattr(
        background_service,
        "installed",
        lambda service: (
            service is background_service.SERVICE or (service is old and old.unit not in removed)
        ),
    )
    unit_remove = background_service.remove

    def remove(service, **kwargs):
        removed.add(service.unit)
        return unit_remove(service, **kwargs)

    monkeypatch.setattr(background_service, "remove", remove)
    monkeypatch.setattr(
        background_service, "_stop", lambda service: units.append(("stop", service.unit))
    )
    monkeypatch.setattr(
        background_service, "_start", lambda service: units.append(("start", service.unit))
    )
    monkeypatch.setattr(
        background_service,
        "wait_until_up",
        lambda name, timeout=8.0: "ours" if comes_up else "down",
    )
    units.clear()
    return chosen


def test_configure_moves_the_renamed_service_on_its_port(units, monkeypatch):
    chosen = _renamed_install(monkeypatch, units, comes_up=True)
    assert background_service.listeners().keys() == {"alpha"}

    background_service.enable(background_service.Listener("beta", "/beta/", "ucode.x:b"))

    assert background_service.port() == chosen
    assert background_service.config_path().exists()
    assert not background_service._renamed_config_path().exists()
    assert units[:3] == [
        ("stop", "ug-login.service"),
        ("ensure", "ug-background.service", True),
        ("remove", "ug-login.service"),
    ]
    assert sorted(background_service.listeners()) == ["alpha", "beta"]


def test_a_new_service_that_doesnt_answer_keeps_the_renamed_one(units, monkeypatch):
    _renamed_install(monkeypatch, units, comes_up=False)

    with pytest.raises(RuntimeError, match="earlier one keeps running"):
        background_service.enable(background_service.Listener("beta", "/beta/", "ucode.x:b"))

    assert units == [
        ("stop", "ug-login.service"),
        ("ensure", "ug-background.service", True),
        ("remove", "ug-background.service"),
        ("start", "ug-login.service"),
    ]
    assert background_service.listeners().keys() == {"alpha"}


def test_revert_removes_the_renamed_service_and_config(units, monkeypatch):
    _renamed_install(monkeypatch, units, comes_up=True)
    monkeypatch.setattr(background_service, "probe_port", lambda *_a, **_k: ("down", frozenset()))

    assert background_service.disable("alpha")

    assert ("remove", "ug-login.service") in units
    assert not background_service.config_path().exists()
    assert not background_service._renamed_config_path().exists()


def test_the_earlier_port_variable_still_picks_the_port(units, monkeypatch):
    monkeypatch.setenv("UG_LOGIN_SERVICE_PORT", "24681")
    assert (
        background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
        == 24681
    )


def test_a_service_from_before_the_rename_probes_as_stale(units, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    class Earlier(BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path != "/ug-login/health":
                self.send_error(404)
                return
            nonce = parse_qs(parts.query)["nonce"][0]
            body = json.dumps(
                {"answer": background_service._answer(key, nonce), "listeners": ["alpha"]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return None

    server = socketserver.TCPServer(("127.0.0.1", 0), Earlier)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        background_service.enable(background_service.Listener("alpha", "/alpha/", "ucode.x:a"))
        config = background_service._load()
        background_service._save({**config, "port": server.server_address[1]})
        key = config["key"]
        monkeypatch.setattr(background_service, "probe", _PROBE)
        assert background_service.probe() == ("stale", frozenset({"alpha"}))
    finally:
        server.shutdown()
        server.server_close()
