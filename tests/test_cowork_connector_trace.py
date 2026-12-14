import json
import logging
import os
import runpy
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ucode.mcp_proxy_daemon import _log_diagnostic

DIAGNOSTICS = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos/diagnostics.py"
diagnostics = runpy.run_path(str(DIAGNOSTICS))
capture_connector_trace = diagnostics["capture_connector_trace"]
READINESS = DIAGNOSTICS.parents[1] / "connector-readiness.py"
warm_shared_backend = runpy.run_path(str(READINESS))["warm_shared_backend"]
checker = runpy.run_path(str(READINESS.parent / "mcp-connect-check.py"))
warmup_path = runpy.run_path(str(READINESS.parent / "macos/warmup-path.py"))


@pytest.fixture
def account_shell_environment(tmp_path, monkeypatch):
    if os.name == "nt":
        return None
    invoked = tmp_path / "account-shell-invoked"
    shell = tmp_path / "account-shell"
    shell.write_text(
        "#!/bin/sh\n"
        f": > {shlex.quote(str(invoked))}\n"
        "command printf '\\036UG-COWORK-PATH\\037%s\\000' '/usr/bin:/bin'\n"
    )
    shell.chmod(0o700)
    startup = tmp_path / "python-startup"
    startup.mkdir()
    # The account lookup occurs in the checker child, sometimes below another parent.
    (startup / "sitecustomize.py").write_text(
        "import pwd\n"
        "original_getpwuid = pwd.getpwuid\n"
        "def getpwuid(uid):\n"
        f"    return pwd.struct_passwd((*original_getpwuid(uid)[:-1], {str(shell)!r}))\n"
        "pwd.getpwuid = getpwuid\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(startup))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    return invoked


def test_connector_failure_artifact_keeps_correlated_metadata_without_payloads(tmp_path):
    root = tmp_path / "proxy"
    session = root / "private-runtime-key"
    session.mkdir(parents=True)
    log = session / "transport.log"
    logger = logging.Logger("connector-test")
    handler = logging.FileHandler(log)
    logger.addHandler(handler)
    now = time.time_ns() // 1_000_000
    session_id = "0123456789abcdef"
    request_id = "fedcba9876543210"
    _log_diagnostic(logger, session_id, "session_start", {}, timestamp_ms=now - 2)
    _log_diagnostic(
        logger,
        session_id,
        "request_start",
        {"request_id": request_id, "method": "POST", "body": "private prompt"},
        timestamp_ms=now,
    )
    _log_diagnostic(
        logger,
        session_id,
        "transport",
        {
            "request_id": request_id,
            "phase": "connection.connect_tcp.failed",
            "error_type": "ConnectError",
            "elapsed_ms": 35,
            "authorization": "Bearer private-token",
        },
        timestamp_ms=now,
    )
    _log_diagnostic(logger, session_id, "session_end", {}, timestamp_ms=now + 60_000)
    handler.close()
    with log.open("a") as stream:
        stream.write('mcp-diagnostic {"event":{},"timestamp_ms":1}\n')
    evidence = tmp_path / "evidence"
    evidence.mkdir()

    capture_connector_trace(root, evidence, now - 1)

    artifact = (evidence / "connector-trace.json").read_text()
    result = json.loads(artifact)
    assert result["event"] == "connector_readiness_failure"
    assert result["traceRoot"] == "present"
    assert result["filesObserved"] == 1
    assert [event["event"] for event in result["events"]] == ["request_start", "transport"]
    assert all(event["session_id"] == session_id for event in result["events"])
    assert all(event["request_id"] == request_id for event in result["events"])
    assert result["events"][1]["error_type"] == "ConnectError"
    assert "private" not in artifact
    assert "authorization" not in artifact
    assert "body" not in artifact


def test_connector_failure_artifact_reports_missing_transport_logs(tmp_path):
    capture_connector_trace(tmp_path / "missing", tmp_path, 0)

    result = json.loads((tmp_path / "connector-trace.json").read_text())
    assert result["traceRoot"] == "missing"
    assert result["filesObserved"] == 0
    assert result["events"] == []
    assert result["truncated"] is False


def test_connector_trace_bounds_runtime_directory_discovery(tmp_path):
    limit = diagnostics["_TRACE_DIRECTORY_LIMIT"]
    root = tmp_path / "proxy"
    for index in range(limit + 1):
        (root / str(index)).mkdir(parents=True)
    # The current run's directory is the newest; the cap must keep it regardless of
    # iteration order.
    newest = root / str(limit)
    (newest / "transport.log").write_text("")
    now = time.time()
    os.utime(newest, (now + 10, now + 10))

    capture_connector_trace(root, tmp_path, 0)

    result = json.loads((tmp_path / "connector-trace.json").read_text())
    assert result["traceRoot"] == "present"
    assert result["truncated"] is True
    assert result["filesObserved"] == 1


def test_connector_trace_reports_unreadable_files(tmp_path):
    (tmp_path / "proxy" / "session" / "transport.log").mkdir(parents=True)
    capture_connector_trace(tmp_path / "proxy", tmp_path, 0)
    result = json.loads((tmp_path / "connector-trace.json").read_text())
    assert result["filesUnreadable"] == 1
    assert result["events"] == []

    not_a_directory = tmp_path / "not-a-directory"
    not_a_directory.write_text("")
    capture_connector_trace(not_a_directory, tmp_path, 0)
    result = json.loads((tmp_path / "connector-trace.json").read_text())
    assert result["scanErrors"] == 1


@pytest.mark.skipif(os.name == "nt", reason="macOS probe uses POSIX signals")
@pytest.mark.parametrize("phase", ["root-list", "directory-list", "stat", "open"])
def test_connector_trace_propagates_real_stop_signals(tmp_path, phase):
    log = tmp_path / "session" / "transport.log"
    log.parent.mkdir()
    log.write_text("")
    script = """
import os, runpy, signal, sys
from pathlib import Path
diagnostics = runpy.run_path(sys.argv[1])
class StopPath(type(Path())):
    def iterdir(self):
        if sys.argv[3] == 'directory-list':
            os.kill(os.getpid(), signal.SIGTERM)
        return super().iterdir()
    def stat(self, *, follow_symlinks=True):
        if sys.argv[3] == 'stat':
            os.kill(os.getpid(), signal.SIGTERM)
        return super().stat(follow_symlinks=follow_symlinks)
    def open(self, *args, **kwargs):
        if sys.argv[3] == 'open':
            os.kill(os.getpid(), signal.SIGTERM)
        return super().open(*args, **kwargs)
class Root:
    def iterdir(self):
        if sys.argv[3] == 'root-list':
            os.kill(os.getpid(), signal.SIGTERM)
        return iter([StopPath(sys.argv[2]).parent])
def stop(*args):
    raise diagnostics['ProbeStopped']('stopped')
signal.signal(signal.SIGTERM, stop)
try:
    diagnostics['capture_connector_trace'](Root(), Path(sys.argv[2]).parent, 0)
except diagnostics['ProbeStopped']:
    print('stop propagated')
else:
    sys.exit('stop was swallowed')
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(DIAGNOSTICS), str(log), phase],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert result.stdout.strip() == "stop propagated"


def test_connector_timeout_is_a_distinct_runtime_error(tmp_path):
    readiness = runpy.run_path(str(DIAGNOSTICS.parents[1] / "connector-readiness.py"))
    log = tmp_path / "main.log"
    log.write_text("")
    with pytest.raises(readiness["ConnectorTimeout"], match="web_search connector did not connect"):
        readiness["wait_for_connector"](log, 0, "", time.monotonic() - 1)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ('{"jsonrpc":"2.0","id":1,"error":{"code":-1,"message":"secret"}}', "rpc_error"),
        ('{"jsonrpc":"2.0","id":2,"result":{}}', "eof"),
        ("not json", "invalid_response"),
        ('{"jsonrpc":"2.0","id":1,"result":{}}', "invalid_response"),
    ],
)
def test_connector_checker_rejects_invalid_responses(reply, expected):
    source = "import sys; sys.stdin.readline(); " + f"print({reply!r}, flush=True)"
    if expected != "eof":
        source += "; sys.stdin.read()"
    result = checker["check"]({"command": sys.executable, "args": ["-c", source]}, dict(os.environ))
    assert result["status"] == expected
    assert result["returncode"] == 0
    assert result["initialized"] is False
    assert "secret" not in json.dumps(result)


def test_connector_checker_reports_nonzero_exit_and_timeout():
    failed = checker["check"](
        {"command": sys.executable, "args": ["-c", "import sys; sys.exit(7)"]},
        dict(os.environ),
    )
    assert failed["status"] == "nonzero_exit"
    assert failed["returncode"] == 7
    timed_out = checker["check"](
        {"command": sys.executable, "args": ["-c", "import time; time.sleep(30)"]},
        dict(os.environ),
        timeout=0.1,
    )
    assert timed_out["status"] == "timeout"
    assert timed_out["initialized"] is False
    assert timed_out["shutdown"] in {"terminated", "killed"}


def test_connector_checker_rejects_unbounded_response():
    result = checker["check"](
        {
            "command": sys.executable,
            "args": ["-c", "import sys; sys.stdout.write('x' * 300000); sys.stdout.flush()"],
        },
        dict(os.environ),
    )
    assert result["status"] == "response_too_large"
    assert result["initialized"] is False


@pytest.mark.skipif(os.name == "nt", reason="macOS probe uses POSIX signals")
@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_connector_checker_reaps_child_if_stopped_during_cleanup(tmp_path, stop_signal):
    ready = tmp_path / "cleanup-ready"
    leaked = tmp_path / "leaked"
    source = (
        "import sys,time; from pathlib import Path; "
        "sys.stdin.readline(); print('bad', flush=True); sys.stdin.read(); "
        "Path(sys.argv[1]).write_text('1'); "
        "time.sleep(3); Path(sys.argv[2]).write_text('leaked')"
    )
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "managedMcpServers": [
                    {
                        "name": "web_search",
                        "command": sys.executable,
                        "args": ["-c", source, str(ready), str(leaked)],
                    }
                ]
            }
        )
    )
    child = subprocess.Popen(
        [
            sys.executable,
            str(READINESS.parent / "mcp-connect-check.py"),
            "--profile",
            str(profile),
            "--server",
            "web_search",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists(), "connector did not enter cleanup"
        child.send_signal(stop_signal)
        child.communicate(timeout=10)
        assert child.returncode == (143 if stop_signal == signal.SIGTERM else -signal.SIGINT)
        time.sleep(3.2)
        assert not leaked.exists(), "connector outlived cancelled checker"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


def test_warm_shared_backend_answers_initialize_through_the_profile_connector(
    tmp_path, account_shell_environment
):
    responder = tmp_path / "responder.py"
    responder.write_text(
        "import json, sys\n"
        "sys.stdin.readline()\n"
        'sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": 1, "result": '
        '{"protocolVersion": "2025-06-18", "capabilities": {}, '
        '"serverInfo": {"name": "test", "version": "1"}}}) + "\\n")\n'
        "sys.stdout.flush()\n"
        "sys.stdin.read()  # A healthy server drains stdin until the client closes it.\n"
    )
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "managedMcpServers": [
                    {"name": "web_search", "command": sys.executable, "args": [str(responder)]}
                ]
            }
        )
    )
    evidence = tmp_path / "evidence"
    evidence.mkdir()

    warm_shared_backend(evidence, profile, "web_search")

    artifact = (evidence / "mcp-warmup.json").read_text()
    record = json.loads(artifact)
    if os.name == "nt":
        assert record == {"warmup": "returned", "returncode": 0, "pathStatus": "unavailable"}
        return
    assert account_shell_environment.exists()
    assert set(record) == {"warmup", "returncode", "pathStatus", "defaultEnvironment"}
    assert record["pathStatus"] == "available"
    assert record["returncode"] == 0
    assert record["defaultEnvironment"]["initialized"] is True
    assert record["defaultEnvironment"]["status"] == "initialized"
    assert record["defaultEnvironment"]["returncode"] == 0
    assert record["defaultEnvironment"]["shutdown"] == "graceful"
    # Only allowlisted status is persisted, never raw connector output or argv.
    assert str(responder) not in artifact


def test_warm_shared_backend_records_unavailable_connector_without_raising(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    empty_profile = tmp_path / "empty-profile.json"
    empty_profile.write_text(json.dumps({"managedMcpServers": []}))

    warm_shared_backend(evidence, empty_profile, "web_search")
    first = json.loads((evidence / "mcp-warmup.json").read_text())

    warm_shared_backend(evidence, tmp_path / "absent-profile.json", "web_search")
    second = json.loads((evidence / "mcp-warmup.json").read_text())

    # A failed warm-up stays evidence-only: the launch proceeds regardless.
    for record in (first, second):
        assert record["warmup"] == "returned"
        assert record["returncode"] != 0
        assert record["reportParsed"] is False


def test_warm_shared_backend_reports_parent_launch_failure_without_raising(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()

    # A NUL byte makes the launch itself fail on the warm-up's side of the subprocess.
    warm_shared_backend(evidence, Path(str(tmp_path / "profile") + "\0bad"), "web_search")

    assert json.loads((evidence / "mcp-warmup.json").read_text()) == {
        "warmup": "unavailable",
        "errorType": "ValueError",
    }


@pytest.mark.skipif(os.name == "nt", reason="macOS probe uses POSIX signals")
def test_warm_shared_backend_propagates_real_stop_signals(tmp_path, account_shell_environment):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    script = """
import json, os, runpy, signal, sys
from pathlib import Path
readiness = runpy.run_path(sys.argv[1])
diagnostics = runpy.run_path(Path(sys.argv[1]).parent / "macos/diagnostics.py")
def stop(*_args):
    raise diagnostics["ProbeStopped"]("stopped")
signal.signal(signal.SIGTERM, stop)
profile = Path(sys.argv[2])
killer = (
    "import os, signal, sys, time; from pathlib import Path; "
    "os.kill(int(sys.argv[1]), signal.SIGTERM); "
    "time.sleep(1); Path(sys.argv[2]).write_text('leaked')"
)
profile.write_text(
    json.dumps(
        {
            "managedMcpServers": [
                {
                    "name": "web_search",
                    "command": sys.executable,
                    "args": ["-c", killer, str(os.getpid()), str(profile.parent / 'leaked')],
                }
            ]
        }
    )
)
try:
    readiness["warm_shared_backend"](Path(sys.argv[3]), profile, "web_search")
except diagnostics["ProbeStopped"]:
    print("stop propagated")
else:
    sys.exit("stop was swallowed")
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(READINESS),
            str(tmp_path / "profile.json"),
            str(evidence),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert result.stdout.strip() == "stop propagated"
    assert account_shell_environment.exists()
    assert not (evidence / "mcp-warmup.json").exists()
    time.sleep(1.2)
    assert not (tmp_path / "leaked").exists()


@pytest.mark.skipif(os.name == "nt", reason="macOS probe uses POSIX signals")
@pytest.mark.parametrize(
    "repeat_signal", [signal.SIGTERM, getattr(signal, "SIGALRM", signal.SIGTERM), signal.SIGINT]
)
def test_warm_shared_backend_waits_for_cleanup_after_repeated_stop(
    tmp_path, repeat_signal, account_shell_environment
):
    connector = tmp_path / "connector.py"
    connector.write_text("""
import signal, sys, time
from pathlib import Path
root = Path(sys.argv[1])
def stop(*_args):
    (root / 'stopping').write_text('1')
    time.sleep(1)
    (root / 'stopped').write_text('1')
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
(root / 'started').write_text('1')
time.sleep(30)
""")
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "managedMcpServers": [
                    {
                        "name": "web_search",
                        "command": sys.executable,
                        "args": [str(connector), str(tmp_path)],
                    }
                ]
            }
        )
    )
    parent_script = """
import runpy, signal, sys
from pathlib import Path
readiness = runpy.run_path(sys.argv[1])
diagnostics = runpy.run_path(Path(sys.argv[1]).parent / 'macos/diagnostics.py')
def stop(*_args):
    raise diagnostics['ProbeStopped']('stopped')
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGALRM, stop)
try:
    readiness['warm_shared_backend'](Path(sys.argv[2]), Path(sys.argv[3]), 'web_search')
except (diagnostics['ProbeStopped'], KeyboardInterrupt):
    print('stop propagated')
"""
    parent = subprocess.Popen(
        [sys.executable, "-c", parent_script, str(READINESS), str(tmp_path), str(profile)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for marker in ("started", "stopping"):
            if marker == "stopping":
                parent.send_signal(signal.SIGTERM)
            deadline = time.monotonic() + 10
            while not (tmp_path / marker).exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert (tmp_path / marker).exists(), f"missing {marker} marker"
        parent.send_signal(repeat_signal)
        stdout, stderr = parent.communicate(timeout=15)
        assert parent.returncode == 0, stderr
        assert stdout.strip() == "stop propagated"
        assert account_shell_environment.exists()
        assert (tmp_path / "stopped").exists(), "parent returned before child cleanup"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals and process groups required")
@pytest.mark.parametrize(
    "stop_signal",
    [signal.SIGTERM, signal.SIGINT, getattr(signal, "SIGALRM", signal.SIGTERM)],
    ids=["term", "int", "alarm"],
)
def test_warm_shared_backend_stop_during_spawn_reaps_checker_and_connector(
    tmp_path, account_shell_environment, stop_signal
):
    connector = tmp_path / "connector.py"
    connector.write_text("""
import os, signal, sys, time
from pathlib import Path
root = Path(sys.argv[1])
def stop(*_args):
    (root / 'stopped').touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
(root / 'connector-pid').write_text(str(os.getpid()))
time.sleep(30)
""")
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "managedMcpServers": [
                    {
                        "name": "web_search",
                        "command": sys.executable,
                        "args": [str(connector), str(tmp_path)],
                    }
                ]
            }
        )
    )
    # Inject cancellation after the real spawn but before its handle reaches the caller.
    source = """
import os, runpy, signal, subprocess, sys, time
from pathlib import Path
script, profile, root, signum = sys.argv[1:]
root = Path(root)
readiness = runpy.run_path(script)
diagnostics = runpy.run_path(Path(script).parent / 'macos/diagnostics.py')
def stop(*_args):
    raise diagnostics['ProbeStopped']('stopped')
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGALRM, stop)
original = readiness['process'].popen
spawned = []
def stop_after_spawn(*args, **kwargs):
    child = original(*args, **kwargs)
    spawned.append(child)
    deadline = time.monotonic() + 5
    while not (root / 'connector-pid').exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (root / 'connector-pid').exists(), 'connector did not start'
    os.kill(os.getpid(), int(signum))
    return child
readiness['process'].popen = stop_after_spawn
try:
    try:
        readiness['warm_shared_backend'](root, Path(profile), 'web_search')
    except (diagnostics['ProbeStopped'], KeyboardInterrupt):
        print('stop propagated', flush=True)
    else:
        sys.exit('stop was swallowed')
    assert spawned[0].poll() is not None, 'checker survived cancellation during spawn'
    assert (root / 'stopped').exists(), 'connector did not finish cleanup'
    try:
        os.kill(int((root / 'connector-pid').read_text()), 0)
    except ProcessLookupError:
        pass
    else:
        sys.exit('connector survived cancellation during spawn')
finally:
    for child in spawned:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=8)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
"""
    parent = subprocess.Popen(
        [
            sys.executable,
            "-c",
            source,
            str(READINESS),
            str(profile),
            str(tmp_path),
            str(stop_signal),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = parent.communicate(timeout=30)
        assert parent.returncode == 0, stderr
        assert stdout.strip() == "stop propagated"
        assert account_shell_environment.exists()
        assert not (tmp_path / "mcp-warmup.json").exists()
    finally:
        try:
            os.killpg(parent.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        parent.wait(timeout=3)


def test_capture_failure_is_reported_without_raising(tmp_path):
    (tmp_path / "connector-trace.json").mkdir()
    report = {}
    diagnostics["capture_connector_trace_safely"](tmp_path / "proxy", tmp_path, 0, report)
    assert report["connectorTraceCapture"] == "unavailable"


def test_connector_trace_prefers_recent_files_and_events(tmp_path):
    file_limit = diagnostics["_TRACE_FILE_LIMIT"]
    event_limit = diagnostics["_TRACE_EVENT_LIMIT"]
    root = tmp_path / "proxy"
    now = time.time_ns() // 1_000_000
    for index in range(file_limit + 2):
        directory = root / str(index)
        directory.mkdir(parents=True)
        path = directory / "transport.log"
        event = {"event": "session_start", "timestamp_ms": now - 1000 + index}
        path.write_text("mcp-diagnostic " + json.dumps(event) + "\n")
        os.utime(path, (index + 1, index + 1))

    capture_connector_trace(root, tmp_path, now - 2000)
    result = json.loads((tmp_path / "connector-trace.json").read_text())
    timestamps = [event["timestamp_ms"] for event in result["events"]]
    assert result["truncated"] is True
    assert result["filesObserved"] == file_limit
    assert len(timestamps) == file_limit
    assert min(timestamps) == now - 1000 + 2  # the two oldest files are dropped
    assert max(timestamps) == now - 1000 + file_limit + 1

    for path in root.glob("*/transport.log"):
        path.unlink()
    path = root / "0" / "transport.log"
    path.write_text(
        "".join(
            "mcp-diagnostic "
            + json.dumps({"event": "session_start", "timestamp_ms": now - i})
            + "\n"
            for i in range(event_limit + 8, 0, -1)
        )
    )
    capture_connector_trace(root, tmp_path, now - 1000)
    result = json.loads((tmp_path / "connector-trace.json").read_text())
    timestamps = [event["timestamp_ms"] for event in result["events"]]
    assert result["truncated"] is True
    assert len(timestamps) == event_limit
    assert min(timestamps) == now - event_limit
    assert max(timestamps) == now - 1

    path.write_text(
        "private" * 30_000
        + "\nmcp-diagnostic "
        + json.dumps({"event": "session_start", "timestamp_ms": now - 1})
        + "\n"
    )
    capture_connector_trace(root, tmp_path, now - 1000)
    artifact = (tmp_path / "connector-trace.json").read_text()
    result = json.loads(artifact)
    assert result["truncated"] is True
    assert len(result["events"]) == 1
    assert "private" not in artifact


@pytest.mark.skipif(os.name != "posix", reason="account shell requires POSIX")
def test_desktop_warmup_path_order_and_server_override(tmp_path, monkeypatch):
    import pwd
    from types import SimpleNamespace

    shell = tmp_path / "account-shell"
    shell.write_text(
        "#!/bin/sh\ncommand printf '\\036UG-COWORK-PATH\\037%s\\000' '/first:/shared:/first'\n"
    )
    shell.chmod(0o700)
    monkeypatch.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_shell=str(shell)))
    environment = {"PATH": "/shared:/last", "HOME": str(tmp_path)}
    path, status = warmup_path["desktop_warmup_path"](environment)
    assert status == "available"
    assert path == "/first:/shared:/last"
    capture = tmp_path / "capture"
    source = (
        "import json,os,sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_text(os.environ['PATH']); sys.stdin.readline(); "
        "print(json.dumps({'jsonrpc':'2.0','id':1,'result':{'protocolVersion':'2025-06-18',"
        "'capabilities':{},'serverInfo':{'name':'test','version':'1'}}}),flush=True); "
        "sys.stdin.read()"
    )
    outcome = checker["check"](
        {
            "command": sys.executable,
            "args": ["-c", source, str(capture)],
            "env": {"PATH": "/profile-override"},
        },
        {**environment, "PATH": path},
    )
    assert outcome["initialized"] is True
    assert capture.read_text() == "/profile-override"
    assert "/profile-override" not in json.dumps(outcome)
    assert "/first" not in json.dumps(outcome)


@pytest.mark.skipif(os.name != "posix", reason="account shell requires POSIX")
@pytest.mark.parametrize("source", ["caller", "login-shell"])
@pytest.mark.parametrize("unsupported_path", ["/bin:", "relative:/bin", "/bin:relative"])
def test_desktop_warmup_path_rejects_empty_or_relative_components(
    tmp_path, monkeypatch, source, unsupported_path
):
    import pwd
    from types import SimpleNamespace

    login_path = unsupported_path if source == "login-shell" else "/bin"
    shell = tmp_path / "account-shell"
    shell.write_text(
        f"#!/bin/sh\ncommand printf '\\036UG-COWORK-PATH\\037%s\\000' '{login_path}'\n"
    )
    shell.chmod(0o700)
    monkeypatch.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_shell=str(shell)))
    environment = {"PATH": unsupported_path if source == "caller" else "/bin"}
    original = dict(environment)
    assert warmup_path["desktop_warmup_path"](environment) == (None, "unavailable")
    assert environment == original


@pytest.mark.skipif(os.name != "posix", reason="account shell requires POSIX")
def test_desktop_warmup_path_timeout_kills_shell_descendants(tmp_path, monkeypatch):
    import pwd
    from types import SimpleNamespace

    shell = tmp_path / "account-shell"
    sentinel = tmp_path / "survived"
    shell.write_text(f"#!/bin/sh\n(/bin/sleep 1; /usr/bin/touch '{sentinel}') &\nwait\n")
    shell.chmod(0o700)
    monkeypatch.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_shell=str(shell)))
    start = time.monotonic()
    path, status = warmup_path["desktop_warmup_path"](dict(os.environ), timeout=0.15)
    assert (path, status) == (None, "timeout")
    assert time.monotonic() - start < 2
    time.sleep(1.1)
    assert not sentinel.exists()
    assert warmup_path["desktop_warmup_path"]({"PATH": ""}) == (None, "unavailable")
    shell.write_text("#!/bin/sh\nprintf 'private output without marker'\n")
    assert warmup_path["desktop_warmup_path"](dict(os.environ)) == (None, "unavailable")
    shell.write_text("#!/bin/sh\nexit 1\n")
    assert warmup_path["desktop_warmup_path"](dict(os.environ)) == (None, "unavailable")


@pytest.mark.skipif(os.name != "posix", reason="account shell requires POSIX signals")
@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_desktop_warmup_path_cancellation_reaps_descendants(tmp_path, stop_signal):
    shell = tmp_path / "account-shell"
    ready, sentinel = tmp_path / "ready", tmp_path / "survived"
    shell.write_text(
        f"#!/bin/sh\n/bin/touch '{ready}'\n(/bin/sleep 2; /usr/bin/touch '{sentinel}') &\nwait\n"
    )
    shell.chmod(0o700)
    script = """
import os, pwd, runpy, signal, sys
from types import SimpleNamespace
pwd.getpwuid = lambda uid: SimpleNamespace(pw_shell=sys.argv[2])
def stop(signum, frame):
    raise KeyboardInterrupt()
signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
try:
    runpy.run_path(sys.argv[1])['desktop_warmup_path'](dict(os.environ), timeout=10)
except KeyboardInterrupt:
    print('cancelled', flush=True)
"""
    child = subprocess.Popen(
        [sys.executable, "-c", script, str(READINESS.parent / "macos/warmup-path.py"), str(shell)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        child.send_signal(stop_signal)
        stdout, _ = child.communicate(timeout=5)
        assert child.returncode == 0 and stdout.strip() == "cancelled"
        time.sleep(2.1)
        assert not sentinel.exists()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@pytest.mark.skipif(os.name != "posix", reason="POSIX signals and process groups required")
@pytest.mark.parametrize("subject", ["shell", "connector"])
@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_stop_during_spawn_reaps_started_process(tmp_path, subject, stop_signal):
    ready, leaked = tmp_path / "ready", tmp_path / "leaked"
    shell = tmp_path / "account-shell"
    shell.write_text(
        f"#!/bin/sh\n/bin/touch '{ready}'\n(/bin/sleep 1; /usr/bin/touch '{leaked}') &\nwait\n"
    )
    shell.chmod(0o700)
    # Inject the stop at the OS spawn boundary; both child processes are real.
    source = """
import os, pwd, runpy, signal, sys, time
from pathlib import Path
from types import SimpleNamespace
kind, script, shell, ready, leaked, signum = sys.argv[1:]
module = runpy.run_path(script)
if kind == 'shell':
    pwd.getpwuid = lambda uid: SimpleNamespace(pw_shell=shell)
    def stop(signum, frame):
        raise KeyboardInterrupt()
    signal.signal(signal.SIGTERM, stop)
else:
    signal.signal(signal.SIGTERM, module['stop_check'])
original = module['process'].popen
def stop_after_spawn(*args, **kwargs):
    child = original(*args, **kwargs)
    deadline = time.monotonic() + 5
    while not Path(ready).exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not Path(ready).exists():
        child.kill()
        child.wait()
        raise RuntimeError('child did not start')
    os.kill(os.getpid(), int(signum))
    return child
module['process'].popen = stop_after_spawn
try:
    if kind == 'shell':
        module['desktop_warmup_path'](dict(os.environ), timeout=5)
    else:
        code = ("import time; from pathlib import Path; "
                "Path(%r).touch(); time.sleep(1); Path(%r).touch()") % (ready, leaked)
        module['check']({'command': sys.executable, 'args': ['-c', code]}, dict(os.environ))
except (KeyboardInterrupt, module.get('CheckStopped', KeyboardInterrupt)):
    print('cancelled', flush=True)
else:
    sys.exit('cancellation lost')
"""
    script_path = READINESS.parent / (
        "macos/warmup-path.py" if subject == "shell" else "mcp-connect-check.py"
    )
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            source,
            subject,
            str(script_path),
            str(shell),
            str(ready),
            str(leaked),
            str(stop_signal.value),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        stdout, stderr = child.communicate(timeout=10)
        assert child.returncode == 0, stderr
        assert stdout.strip() == "cancelled"
        time.sleep(1.2)
        assert not leaked.exists(), "child outlived cancellation during process creation"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
