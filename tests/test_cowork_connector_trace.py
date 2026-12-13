import json
import logging
import os
import runpy
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode.mcp_proxy_daemon import _log_diagnostic

DIAGNOSTICS = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/macos/diagnostics.py"
diagnostics = runpy.run_path(str(DIAGNOSTICS))
capture_connector_trace = diagnostics["capture_connector_trace"]
READINESS = DIAGNOSTICS.parents[1] / "connector-readiness.py"
warm_shared_backend = runpy.run_path(str(READINESS))["warm_shared_backend"]
checker = runpy.run_path(str(READINESS.parent / "mcp-connect-check.py"))
identity = runpy.run_path(str(READINESS.parent / "mcp-identity-diagnostics.py"))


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


def test_identity_diagnostics_compare_keys_without_values_or_hashes():
    raw = (
        struct.pack("=i", 2)
        + b"/tmp/python\0\0python\0script.py\0"
        + b"PATH=/desktop path\0DATABRICKS_BEARER=desktop-secret\0XDG_CUSTOM=private\0"
    )
    actual = identity["_darwin_environment"](raw)
    baseline = {"PATH": "/warm path", "DATABRICKS_BEARER": "warm-secret"}
    result = identity["compare_start_environments"](actual, {"fullEnvironment": baseline})
    assert result == {
        "fullEnvironment": {
            "differentKeys": ["DATABRICKS_BEARER", "PATH"],
            "otherDifferenceCount": 1,
            "externalBearerCommand": False,
            "cwdInIdentity": False,
        }
    }
    serialized = json.dumps(result)
    assert all(value not in serialized for value in ("desktop-secret", "warm-secret", "private"))
    actual = {"DATABRICKS_BEARER_COMMAND": "secret-command", "PRIVATE_NAME": "secret-value"}
    result = identity["compare_start_environments"](actual, {"fullEnvironment": {}})
    assert result["fullEnvironment"] == {
        "differentKeys": ["DATABRICKS_BEARER_COMMAND"],
        "otherDifferenceCount": 1,
        "externalBearerCommand": False,
        "cwdInIdentity": True,
    }
    assert all(
        value not in json.dumps(result)
        for value in ("secret-command", "secret-value", "PRIVATE_NAME")
    )
    with pytest.raises(ValueError):
        identity["_darwin_environment"](struct.pack("=i", 2) + b"/tmp/python\0\0one\0")
    assert identity["external_bearer_command"]({"DATABRICKS_BEARER_COMMAND": "  "}) is False
    assert identity["cwd_in_identity"]({"PATH": "/bin", "DATABRICKS_BEARER_COMMAND": "  "})
    assert identity["cwd_in_identity"]({"PATH": "/bin", "DATABRICKS_BEARER_COMMAND": "cmd"})
    assert identity["cwd_in_identity"]({"PATH": "relative"})
    assert not identity["cwd_in_identity"]({"PATH": "/bin"})


@pytest.mark.skipif(os.name != "posix", reason="process cwd inspection requires POSIX")
def test_identity_diagnostics_compares_process_cwd_without_recording_paths(tmp_path):
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
    )
    try:
        assert identity["cwd_matches"](child.pid, str(tmp_path)) is True
        assert identity["cwd_matches"](child.pid, os.getcwd()) is False
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.skipif(os.name != "posix", reason="process environment inspection requires POSIX")
def test_identity_diagnostics_rejects_empty_process_environment():
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env={},
        stdin=subprocess.DEVNULL,
    )
    try:
        assert identity["process_environment"](child.pid) is None
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_path_shape_preserves_order_without_recording_private_paths():
    caller = "/private/caller-one:/usr/bin:/private/caller-two"
    relay = (
        "/usr/local/bin:/private/caller-two:/bin:/private/unknown::/usr/sbin:/private/caller-one"
    )
    result = identity["path_shape"](relay, caller)
    assert result == {
        "status": "available",
        "components": [
            {"system": "usr_local_bin"},
            {"callerIndex": 2},
            {"system": "bin"},
            {"unknown": True},
            {"empty": True},
            {"system": "usr_sbin"},
            {"callerIndex": 0},
        ],
        "unknownCount": 1,
    }
    assert "/private/" not in json.dumps(result)
    assert identity["path_shape"](None, caller)["unknownCount"] is None
    assert identity["path_shape"](":".join(["/x"] * 257), caller)["status"] == "unavailable"


@pytest.mark.skipif(os.name != "posix", reason="account and process inspection require POSIX")
def test_path_source_comparisons_return_only_booleans():
    import pwd

    shell = pwd.getpwuid(os.getuid()).pw_shell
    assert identity["shell_matches_account"]({"SHELL": shell}) is True
    assert identity["shell_matches_account"]({"SHELL": shell}, os.getpid()) is True
    assert identity["shell_matches_account"]({"SHELL": shell + "/different"}) is False
    assert identity["shell_matches_account"]({}) is None
    assert identity["process_start_path_matches"](os.getpid(), {"PATH": "synthetic"}) is False
    assert identity["process_start_path_matches"](os.getpid(), {}) is None


def test_launchd_path_comparison_is_bounded_and_returns_no_path(monkeypatch):
    globals_ = identity["path_matches_launchd"].__globals__
    monkeypatch.setitem(globals_, "sys", SimpleNamespace(platform="darwin"))

    def run(args, **kwargs):
        assert args == ["/bin/launchctl", "getenv", "PATH"]
        assert kwargs["timeout"] == 2
        assert kwargs["stderr"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(args, 0, stdout="/private/path\n")

    monkeypatch.setitem(globals_, "process", SimpleNamespace(run=run))
    assert identity["path_matches_launchd"]({"PATH": "/private/path"}) is True
    assert identity["path_matches_launchd"]({"PATH": "/different"}) is False

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("launchctl", 2)

    monkeypatch.setitem(globals_, "process", SimpleNamespace(run=timeout))
    assert identity["path_matches_launchd"]({"PATH": "/private/path"}) is None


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


def test_warm_shared_backend_answers_initialize_through_the_profile_connector(tmp_path):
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
    assert set(record) == {"warmup", "returncode", "fullEnvironment", "defaultEnvironment"}
    assert record["returncode"] == 0
    for name in ("fullEnvironment", "defaultEnvironment"):
        assert record[name]["initialized"] is True
        assert record[name]["status"] == "initialized"
        assert record[name]["returncode"] == 0
        assert record[name]["shutdown"] == "graceful"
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
def test_warm_shared_backend_propagates_real_stop_signals(tmp_path):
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
    assert not (evidence / "mcp-warmup.json").exists()
    time.sleep(1.2)
    assert not (tmp_path / "leaked").exists()


@pytest.mark.skipif(os.name == "nt", reason="macOS probe uses POSIX signals")
@pytest.mark.parametrize(
    "repeat_signal", [signal.SIGTERM, getattr(signal, "SIGALRM", signal.SIGTERM), signal.SIGINT]
)
def test_warm_shared_backend_waits_for_cleanup_after_repeated_stop(tmp_path, repeat_signal):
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
        assert (tmp_path / "stopped").exists(), "parent returned before child cleanup"
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait()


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


def test_unknown_path_sources_report_only_indexes(tmp_path):
    paths = tmp_path / "private-paths"
    paths.write_text("/private/system-one\n/private/system-two\n")
    directory = tmp_path / "secret-directory"
    directory.mkdir()
    (directory / "secret-z").write_text("/private/z\n")
    (directory / "secret-a").write_text("/private/a\n/private/second\n")
    result = identity["unknown_path_sources"](
        "/private/a:/usr/bin:/private/system-two:/private/missing:/private/second",
        "/private/caller",
        paths_file=paths,
        paths_dir=directory,
    )
    assert result == {
        "status": "available",
        "matches": [
            {"relayIndex": 0, "fileIndex": 1, "componentIndex": 0},
            {"relayIndex": 2, "fileIndex": 0, "componentIndex": 1},
            {"relayIndex": 4, "fileIndex": 1, "componentIndex": 1},
        ],
        "unmatchedCount": 1,
    }
    assert "private" not in json.dumps(result) and "secret" not in json.dumps(result)
    paths.unlink()
    partial = identity["unknown_path_sources"](
        "/private/system-two", "", paths_file=paths, paths_dir=directory
    )
    assert partial["status"] == "partial" and partial["unmatchedCount"] == 1
    assert identity["unknown_path_sources"](None, "")["status"] == "unavailable"


@pytest.mark.skipif(os.name != "posix", reason="shell probes require POSIX")
def test_shell_path_candidates_use_real_shell_without_exposing_paths(monkeypatch, tmp_path):
    import threading

    globals_ = identity["compare_shell_paths"].__globals__
    monkeypatch.setitem(globals_, "configured_account_shell", lambda: "/bin/sh")
    environment = {
        "PATH": "/private/first:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "SECRET": "sensitive",
    }
    result = identity["compare_shell_paths"](
        environment["PATH"], environment, True, threading.Event()
    )
    assert result["status"] == "complete"
    assert len(result["candidates"]) == 8
    assert result["candidates"]["inherited_c"]["exact"] is True
    assert result["candidates"]["default_c"]["exact"] is True
    assert "/private/" not in json.dumps(result) and "sensitive" not in json.dumps(result)
    mismatch = identity["compare_shell_paths"]("/different", environment, True, threading.Event())
    assert mismatch["candidates"]["inherited_c"]["exact"] is False
    assert (
        identity["compare_shell_paths"](None, environment, True, threading.Event())["status"]
        == "unavailable"
    )
    assert (
        identity["compare_shell_paths"]("/x", environment, False, threading.Event())["status"]
        == "unavailable"
    )
    assert globals_["_path_union"]("/a:/b:/a", "/b:/c") == "/a:/b:/c"
    assert globals_["_path_union"]("/a::/b", "/b") is None


@pytest.mark.skipif(os.name != "posix", reason="process-group cleanup requires POSIX")
def test_shell_path_timeout_and_stop_kill_descendants(tmp_path):
    import threading

    shell = tmp_path / "slow-shell"
    sentinel = tmp_path / "survived"
    shell.write_text(f"#!/bin/sh\n(sleep 1; touch '{sentinel}') &\nwait\n")
    shell.chmod(0o700)
    start = time.monotonic()
    value, status = identity["shell_path"](
        str(shell), "-c", dict(os.environ), timeout=0.15, stop=threading.Event()
    )
    assert value is None and status == "timeout"
    assert time.monotonic() - start < 2
    stopped = threading.Event()
    timer = threading.Timer(0.15, stopped.set)
    timer.start()
    try:
        value, status = identity["shell_path"](
            str(shell), "-c", dict(os.environ), timeout=3, stop=stopped
        )
        assert value is None and status == "stopped"
    finally:
        timer.join()
    time.sleep(1.1)
    assert not sentinel.exists()
