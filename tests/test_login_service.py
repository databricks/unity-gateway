"""ug's per-user login services: install, restart and removal on each OS."""

from __future__ import annotations

import http.client
import json
import os
import plistlib
import re
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import Mock

import pytest

from ucode import login_service, managed_files

_SERVICE_PATH = login_service.service_path
_PROBE = login_service.probe
_RUN = login_service._run
SERVICE = login_service.LoginService(label="com.databricks.ug-test", unit="ug-test.service")
ARGV = ["/opt/ug/bin/ug", "copilot-app-relay"]


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setattr(login_service, "service_path", _SERVICE_PATH)
    monkeypatch.setattr(login_service, "_run", _RUN)
    monkeypatch.setattr(login_service.Path, "home", lambda: tmp_path)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    for name in login_service.SERVICE_ENV:
        monkeypatch.setenv(name, "unset")
        monkeypatch.delenv(name)


def _os(monkeypatch, value):
    monkeypatch.setattr(login_service, "current_os", lambda: value)


def test_systemd_unit_lifecycle(tmp_path, monkeypatch):
    _os(monkeypatch, managed_files.OS.LINUX)
    commands = []
    monkeypatch.setattr(
        login_service.subprocess_cross_os,
        "run",
        Mock(side_effect=lambda argv, **_: commands.append(argv[2:])),
    )
    path = tmp_path / ".config" / "systemd" / "user" / "ug-test.service"

    login_service.ensure(SERVICE, ARGV)
    text = path.read_text()
    assert text.startswith(login_service.MARKER)
    assert "StartLimitIntervalSec=0" in text
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    assert 'ExecStart="/opt/ug/bin/ug" "copilot-app-relay"' in text
    assert "Restart=on-failure" in text
    assert 'Environment="PATH=/usr/bin"' in text
    assert "WantedBy=default.target" in text
    login_service.ensure(SERVICE, ARGV)
    login_service.ensure(SERVICE, ARGV, restart=True)
    assert login_service.installed(SERVICE)
    assert login_service.remove(SERVICE)
    assert not path.exists()
    assert not login_service.remove(SERVICE)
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
    monkeypatch.setattr(login_service.os, "getuid", lambda: 501, raising=False)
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

    monkeypatch.setattr(login_service.subprocess_cross_os, "run", Mock(side_effect=launchctl))
    path = tmp_path / "Library" / "LaunchAgents" / "com.databricks.ug-test.plist"

    login_service.ensure(SERVICE, ARGV)
    assert plistlib.loads(path.read_bytes()) == {
        "Label": "com.databricks.ug-test",
        "ProgramArguments": ARGV,
        "EnvironmentVariables": {"PATH": "/usr/bin"},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
    }
    login_service.ensure(SERVICE, ARGV)
    login_service.ensure(SERVICE, ARGV, restart=True)
    assert login_service.remove(SERVICE)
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

    monkeypatch.setattr(login_service.subprocess_cross_os, "run", Mock(side_effect=schtasks))
    path = tmp_path / ".ucode" / "com.databricks.ug-test.xml"

    login_service.ensure(SERVICE, ["C:\\py\\pythonw.exe", "-m", "ucode.cli", "copilot-app-relay"])
    assert path.read_bytes().startswith((b"\xff\xfe", b"\xfe\xff"))
    task = path.read_text(encoding="utf-16")
    assert "<Command>C:\\py\\pythonw.exe</Command>" in task
    assert "<Arguments>-m ucode.cli copilot-app-relay</Arguments>" in task
    assert "<UserId>CORP\\dev</UserId>" in task
    argv = ["C:\\py\\pythonw.exe", "-m", "ucode.cli", "copilot-app-relay"]
    login_service.ensure(SERVICE, argv)
    login_service.ensure(SERVICE, argv, restart=True)
    assert login_service.remove(SERVICE)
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
    env = login_service.service_env()
    assert env["HTTPS_PROXY"] == "http://proxy.example.com:8080"
    assert env["no_proxy"] == ".example.com"
    assert env["SSL_CERT_FILE"] == "/etc/corp/ca.pem"


def test_never_replaces_or_removes_a_service_file_ug_did_not_write(tmp_path, monkeypatch):
    _os(monkeypatch, managed_files.OS.LINUX)
    run = Mock()
    monkeypatch.setattr(login_service.subprocess_cross_os, "run", run)
    path = login_service.service_path(SERVICE)
    path.parent.mkdir(parents=True)
    path.write_text("[Service]\nExecStart=/bin/true\n")
    with pytest.raises(RuntimeError, match="unmanaged"):
        login_service.ensure(SERVICE, ARGV)
    assert not login_service.remove(SERVICE)
    assert path.read_text() == "[Service]\nExecStart=/bin/true\n"
    run.assert_not_called()


def test_systemd_escapes_arguments():
    text = login_service._unit_text(["/opt/u g/ug", "--x", "100%$HOME"], {})
    assert 'ExecStart="/opt/u g/ug" "--x" "100%%$$HOME"' in text


def test_only_the_login_service_installs_services():
    root = Path(login_service.__file__).parent
    manager = re.compile(r"\b(launchctl|systemctl|schtasks)\b|LaunchAgents|\[Install\]")
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file()
        and path.suffix in (".py", ".sh", ".ps1", ".mjs", ".ts")
        and path.name != "login_service.py"
        and manager.search(path.read_text(encoding="utf-8", errors="replace"))
    ]
    # Every always-on background process is a listener of ug's one login service.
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
        login_service, "_start_route", lambda entry, port: _unbound(entry.name, port)
    )
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        port = probe_socket.getsockname()[1]
    entries = [
        login_service.Listener("alpha", "/alpha/", "ucode.x:a", strip_prefix=True),
        login_service.Listener("beta", "/s3cret/", "ucode.x:b", exact_paths=["/mcp/readonly"]),
    ]
    callers.clear()
    callers.append(True)
    server = login_service.start(entries, port, "k3y", caller_allowed=lambda peer, p: callers[-1])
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
    monkeypatch.setattr(login_service, "probe", _PROBE)
    login_service._save({"port": host, "key": "k3y", "listeners": {}})
    assert login_service.probe() == ("ours", frozenset({"alpha", "beta"}))
    login_service._save({"port": host, "key": "another-key", "listeners": {}})
    assert login_service.probe()[0] == "other"
    versions = iter(["0.9.0", "1.0.0"])
    monkeypatch.setattr(login_service, "_ug_version", lambda: next(versions))
    login_service._save({"port": host, "key": "k3y", "listeners": {}})
    assert login_service.probe()[0] == "stale"


def test_probe_sees_nothing_listening(monkeypatch):
    monkeypatch.setattr(login_service, "probe", _PROBE)
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    login_service._save({"port": port, "key": "k", "listeners": {}})
    assert login_service.probe() == ("down", frozenset())


@pytest.fixture
def units(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(login_service, "ug_argv", lambda sub: ["/opt/ug/bin/ug", *sub])
    monkeypatch.setattr(
        login_service,
        "ensure",
        lambda service, argv, restart=False, env=None: calls.append(
            ("ensure", service.unit, restart)
        ),
    )
    monkeypatch.setattr(
        login_service, "remove", lambda service: calls.append(("remove", service.unit)) or True
    )
    monkeypatch.setattr(
        login_service, "installed", lambda service: service is login_service.SERVICE
    )
    monkeypatch.delenv(login_service.PORT_ENV, raising=False)
    return calls


def test_enable_picks_a_port_once_and_runs_one_service(units):
    port = login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    assert port in login_service.PORT_RANGE
    assert port not in login_service._services_ports()
    assert login_service.enable(login_service.Listener("beta", "/beta/", "ucode.x:b")) == port
    assert sorted(login_service.listeners()) == ["alpha", "beta"]
    assert login_service.url("/beta/v1") == f"http://127.0.0.1:{port}/beta/v1"
    if os.name != "nt":
        assert login_service.config_path().stat().st_mode & 0o777 == 0o600
    assert {call[1] for call in units if call[0] == "ensure"} == {"ug-login.service"}
    # The Codex service earlier ug versions installed goes only once Codex migrates off it.
    assert ("remove", "ug-codex-otel.service") not in units


def test_an_unchanged_listener_starts_a_stopped_service_without_a_restart(units, monkeypatch):
    entry = login_service.Listener("alpha", "/alpha/", "ucode.x:a")
    login_service.enable(entry)
    monkeypatch.setattr(login_service, "probe", lambda **_: ("ours", frozenset({"alpha"})))
    units.clear()
    login_service.enable(entry)
    assert units[0] == ("ensure", "ug-login.service", False)


def test_the_port_setting_wins(units, monkeypatch):
    monkeypatch.setenv(login_service.PORT_ENV, "24680")
    assert login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a")) == 24680
    monkeypatch.setenv(login_service.PORT_ENV, "80")
    with pytest.raises(RuntimeError, match=login_service.PORT_ENV):
        login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))


@pytest.mark.parametrize(
    ("prefix", "entrypoint", "message"),
    [
        ("/alpha/x/", "ucode.x:a", "overlapping"),
        ("/al/", "ucode.x:a", None),
        ("/ug-login/x/", "ucode.x:a", "/ug-login/"),
        ("nope", "ucode.x:a", "prefix"),
        ("/gamma/", "os:system", "entry point"),
    ],
)
def test_listener_paths_never_overlap(units, prefix, entrypoint, message):
    login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    gamma = login_service.Listener("gamma", prefix, entrypoint)
    if message is None:
        login_service.enable(gamma)
        return
    with pytest.raises(RuntimeError, match=message):
        login_service.enable(gamma)


def test_a_port_held_by_another_program_is_refused(units, monkeypatch):
    monkeypatch.setattr(login_service, "probe", lambda **_: ("other", frozenset()))
    with pytest.raises(RuntimeError, match="Another program holds"):
        login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))


def test_disable_stops_the_service_with_its_last_listener(units):
    login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    login_service.enable(login_service.Listener("beta", "/beta/", "ucode.x:b"))
    units.clear()
    assert login_service.disable("alpha")
    assert units == [("ensure", "ug-login.service", True)]
    assert login_service.disable("beta")
    assert units[-1] == ("remove", "ug-login.service")
    assert not login_service.config_path().exists()
    assert not login_service.disable("beta")


def test_move_to_restarts_on_the_new_port(units):
    login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    units.clear()
    login_service.move_to(24680)
    assert login_service.port() == 24680
    assert units == [("ensure", "ug-login.service", True)]


def test_describe_names_each_listener(units, monkeypatch):
    login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    login_service.enable(login_service.Listener("beta", "/beta/", "ucode.x:b"))
    monkeypatch.setattr(login_service, "probe", lambda **_: ("ours", frozenset({"alpha"})))
    rows = dict(login_service.describe())
    assert rows["alpha"].startswith("running on 127.0.0.1:")
    assert rows["beta"].startswith("not running")
    monkeypatch.setattr(login_service, "probe", lambda **_: ("other", frozenset()))
    assert "another program" in dict(login_service.describe())["alpha"]


def test_a_broken_listener_does_not_stop_the_others(monkeypatch):
    def start_route(entry, port):
        if entry.name == "broken":
            raise RuntimeError("no settings")
        return _unbound(entry.name, port)

    monkeypatch.setattr(login_service, "_start_route", start_route)
    lines = []
    server = login_service.start(
        [
            login_service.Listener("broken", "/broken/", "ucode.x:a"),
            login_service.Listener("alpha", "/alpha/", "ucode.x:b"),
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
    login_service.enable(
        login_service.Listener("alpha", "/alpha/", "ucode.x:a", host="https://h", workspace_id="1")
    )
    login_service.enable(
        login_service.Listener("beta", "/beta/", "ucode.x:b", host="https://h", workspace_id="1")
    )
    with pytest.raises(RuntimeError, match="one workspace per host"):
        login_service.enable(
            login_service.Listener(
                "gamma", "/gamma/", "ucode.x:c", host="https://h/", workspace_id="2"
            )
        )


def test_only_configure_records_the_shells_settings(units, monkeypatch):
    from ucode import managed_files

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    monkeypatch.setenv("HTTPS_PROXY", "http://other.example.com:8080")
    login_service.enable(login_service.Listener("beta", "/beta/", "ucode.x:b"))
    assert login_service._load()["env"]["HTTPS_PROXY"] == "http://proxy.example.com:8080"
    managed_files.request_explicit_managed_writes("ug configure")
    login_service.enable(login_service.Listener("beta", "/beta/", "ucode.x:b"))
    assert login_service._load()["env"]["HTTPS_PROXY"] == "http://other.example.com:8080"


def test_nothing_to_run_exits_cleanly(capsys):
    login_service.serve()
    assert "nothing to run" in capsys.readouterr().err


def test_a_service_without_output_streams_writes_to_its_log(monkeypatch):
    monkeypatch.setattr(login_service.sys, "stdout", None)
    monkeypatch.setattr(login_service.sys, "stderr", None)
    login_service.serve()
    assert "nothing to run" in login_service.log_path().read_text(encoding="utf-8")


def test_a_taken_port_starts_no_listener(monkeypatch):
    started = []
    monkeypatch.setattr(login_service, "_start_route", lambda entry, port: started.append(entry))
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        with pytest.raises(OSError):
            login_service.start(
                [login_service.Listener("alpha", "/alpha/", "ucode.x:a")],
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

    assert login_service.listener_token({"profile": "a"}, oauth) is oauth
    token = login_service.listener_token({"use_pat": True, "profile": "a"}, oauth)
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
    login_service.enable(login_service.Listener("alpha", "/alpha/", "ucode.x:a"))
    with pytest.raises(RuntimeError, match="overlapping"):
        login_service.enable(
            login_service.Listener("beta", "/beta/", "ucode.x:b", exact_paths=["/alpha/x"])
        )
    with pytest.raises(RuntimeError, match="can't serve"):
        login_service.enable(
            login_service.Listener("beta", "/beta/", "ucode.x:b", exact_paths=["/ug-login/health"])
        )


def test_enable_replaces_a_listeners_earlier_name(units):
    login_service.enable(login_service.Listener("old", "/same/", "ucode.x:a"))
    login_service.enable(login_service.Listener("new", "/same/", "ucode.x:a"), replaces=["old"])
    assert list(login_service.listeners()) == ["new"]


def test_describe_uses_each_listeners_display_name(units, monkeypatch):
    login_service.enable(
        login_service.Listener("alpha", "/alpha/", "ucode.x:a", display="Alpha relay")
    )
    monkeypatch.setattr(login_service, "probe", lambda **_: ("ours", frozenset({"alpha"})))
    assert [row[0] for row in login_service.describe()] == ["Alpha relay"]


def test_the_windows_task_sets_the_configuring_profile_before_ug_loads(monkeypatch, tmp_path):
    _os(monkeypatch, managed_files.OS.WINDOWS)
    monkeypatch.setenv("USERPROFILE", r"D:\case\home")
    argv = login_service.ug_argv(["login-service"])
    assert argv[1] == "-c"
    namespace: dict = {}
    code = argv[2].replace("from ucode.cli import main; main()", "")
    monkeypatch.setattr(login_service.sys, "argv", list(login_service.sys.argv))
    exec(code, namespace)  # noqa: S102 - the bootstrap ug writes into the task
    assert os.environ["USERPROFILE"] == r"D:\case\home"
    assert login_service.sys.argv == ["ug", "login-service"]


def test_systemctl_finds_the_user_manager_without_a_login_session(monkeypatch, tmp_path):
    _os(monkeypatch, managed_files.OS.LINUX)
    monkeypatch.setenv("XDG_RUNTIME_DIR", "unset")
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.setattr(login_service.os, "getuid", lambda: 1000, raising=False)
    runtime = tmp_path / "run"
    (runtime / "bus").mkdir(parents=True)
    monkeypatch.setattr(
        login_service, "Path", lambda p: runtime if p.startswith("/run/user/") else Path(p)
    )
    seen = {}
    monkeypatch.setattr(
        login_service.subprocess_cross_os,
        "run",
        lambda argv, **kwargs: seen.update(kwargs),
    )
    login_service._run(["systemctl", "--user", "daemon-reload"])
    assert seen["env"]["XDG_RUNTIME_DIR"] == str(runtime)
