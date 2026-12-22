from __future__ import annotations

import base64
import datetime
import io
import ipaddress
import json
import os
import ssl
import subprocess
import sys
import textwrap
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from scripts import quarantine_fetch
from tests import quarantine as quarantine_plugin

REPO_ROOT = Path(__file__).resolve().parent.parent


class _Reply:
    """A minimal stand-in for the object urllib.request.urlopen returns."""

    def __init__(self, body, status=200):
        self._body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self._body).encode()


def _capture_urlopen(monkeypatch, body):
    """Patch urlopen to record the request it was called with and return `body`."""
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append(request)
        return _Reply(body)

    monkeypatch.setattr(quarantine_fetch.urllib.request, "urlopen", fake_urlopen)
    return calls


def _http_error(status, body):
    return urllib.error.HTTPError(
        "https://ws.example.com", status, "Forbidden", {}, io.BytesIO(json.dumps(body).encode())
    )


def test_mint_workspace_token_uses_m2m_oauth(monkeypatch, capsys):
    calls = _capture_urlopen(monkeypatch, {"access_token": "ws-tok"})
    token = quarantine_fetch.mint_workspace_token(
        {
            "LAKEBASE_WORKSPACE_HOST": "ws.example.com/?o=1",
            "DATABRICKS_CLIENT_ID": "sp-id",
            "DATABRICKS_CLIENT_SECRET": "sp-secret",
        },
        "m2m",
    )
    assert token == "ws-tok"
    request = calls[0]
    assert request.full_url == "https://ws.example.com/oidc/v1/token"
    assert request.data == b"grant_type=client_credentials&scope=all-apis"
    expected = base64.b64encode(b"sp-id:sp-secret").decode()
    assert request.headers["Authorization"] == f"Basic {expected}"
    assert "POST /oidc/v1/token (m2m) -> 200" in capsys.readouterr().out


def test_mint_workspace_token_bearer_source_returns_the_static_token():
    assert (
        quarantine_fetch.mint_workspace_token({"DATABRICKS_BEARER": "static"}, "bearer") == "static"
    )


def test_json_request_logs_stage_status_and_sanitized_error(monkeypatch, capsys):
    def forbidden(_request, timeout=None):
        raise _http_error(403, {"error_code": "PERMISSION_DENIED", "message": "not a member"})

    monkeypatch.setattr(quarantine_fetch.urllib.request, "urlopen", forbidden)
    with pytest.raises(ValueError, match="GET /x -> HTTP 403.*PERMISSION_DENIED not a member"):
        quarantine_fetch._json_request("GET /x", object())
    assert capsys.readouterr().out == ""  # errors carry the detail; the log stays clean


def test_json_request_swallows_unparseable_error_bodies(monkeypatch):
    def broken(_request, timeout=None):
        raise urllib.error.HTTPError(
            "https://ws.example.com", 500, "boom", {}, io.BytesIO(b"<html>")
        )

    monkeypatch.setattr(quarantine_fetch.urllib.request, "urlopen", broken)
    with pytest.raises(ValueError, match="HTTP 500$"):
        quarantine_fetch._json_request("GET /x", object())


def test_identity_name_reads_scim_username(monkeypatch):
    calls = _capture_urlopen(monkeypatch, {"userName": "app-uuid-or-email"})
    assert quarantine_fetch.identity_name("https://ws.example.com", "tok") == "app-uuid-or-email"
    request = calls[0]
    assert request.full_url == "https://ws.example.com/api/2.0/preview/scim/v2/Me"
    assert request.headers["Authorization"] == "Bearer tok"


def test_mint_pg_password_posts_the_endpoint_name(monkeypatch):
    calls = _capture_urlopen(monkeypatch, {"token": "pg-tok", "expire_time": "soon"})
    token = quarantine_fetch.mint_pg_password(
        "https://ws.example.com", "ws-tok", "projects/p/branches/b/endpoints/e"
    )
    assert token == "pg-tok"
    request = calls[0]
    assert request.full_url == "https://ws.example.com/api/2.0/postgres/credentials"
    assert json.loads(request.data) == {"endpoint": "projects/p/branches/b/endpoints/e"}
    assert request.headers["Authorization"] == "Bearer ws-tok"


def test_parse_rows_reads_psql_csv():
    text = (
        "test_id,reason,failing_lanes\n"
        'tests/test_a.py::T::case[x],"said ""2 of 10"" runs","{unit-linux,unit-windows}"\n'
        "tests/test_b.py::t,,{unit-linux}\n"
        "tests/test_c.py::t,r,\n"
    )
    assert quarantine_fetch.parse_rows(text) == [
        {
            "test_id": "tests/test_a.py::T::case[x]",
            "reason": 'said "2 of 10" runs',
            "failing_lanes": ["unit-linux", "unit-windows"],
        },
        {"test_id": "tests/test_b.py::t", "reason": "no reason recorded", "failing_lanes": ["unit-linux"]},
        {"test_id": "tests/test_c.py::t", "reason": "r", "failing_lanes": []},
    ]  # fmt: skip


def test_parse_rows_empty_and_bare_output():
    assert quarantine_fetch.parse_rows("") == []
    assert quarantine_fetch.parse_rows("test_id,reason,failing_lanes\n") == []


def _fake_psql(monkeypatch, stdout="", returncode=0):
    calls = {}

    def fake_run(command, input, capture_output, text, timeout, env, check):  # noqa: A002
        calls.update(command=command, input=input, env=env, timeout=timeout)
        return subprocess.CompletedProcess(command, returncode, stdout, "boom")

    monkeypatch.setattr(quarantine_fetch.subprocess, "run", fake_run)
    return calls


def test_run_query_passes_repo_and_branch_as_psql_variables(monkeypatch):
    calls = _fake_psql(
        monkeypatch, stdout="test_id,reason,failing_lanes\ntests/t.py::a,3/10 failed,{}\n"
    )
    env = {
        "LAKEBASE_PG_HOST": "pg.example.com",
        "LAKEBASE_PG_DATABASE": "databricks_postgres",
        "QUARANTINE_TABLE": "quarantined_tests",
        "QUARANTINE_REPO": "databricks/unity-gateway",
        "QUARANTINE_BRANCH": "main",
    }
    rows = quarantine_fetch.run_query(env, "app-uuid", "pg-tok")
    assert rows == [{"test_id": "tests/t.py::a", "reason": "3/10 failed", "failing_lanes": []}]
    command = calls["command"]
    assert command[0] == "psql" and "--csv" in command
    assert command[command.index("--host") + 1] == "pg.example.com"
    assert command[command.index("--dbname") + 1] == "databricks_postgres"
    assert command[command.index("--username") + 1] == "app-uuid"
    assert "--command" not in command  # :'var' only expands in stdin input, not -c
    assert ":'repo'" in calls["input"] and "databricks/unity-gateway" not in calls["input"]
    # Rows are keyed (repo, branch, test_id); the branch binds as a psql variable too.
    assert ":'branch'" in calls["input"] and "main" not in calls["input"]
    assert "branch=main" in command
    assert calls["env"]["PGPASSWORD"] == "pg-tok"
    assert calls["env"]["PGSSLMODE"] == "require"  # libpq defaults to sslmode=prefer


def test_run_query_defaults_to_main_without_an_explicit_branch(monkeypatch):
    calls = _fake_psql(monkeypatch, stdout="test_id,reason,failing_lanes\n")
    quarantine_fetch.run_query(
        {
            "LAKEBASE_PG_HOST": "pg.example.com",
            "LAKEBASE_PG_DATABASE": "db",
            "QUARANTINE_TABLE": "t",
            "QUARANTINE_REPO": "o/r",
        },
        "u",
        "p",
    )
    assert "branch=main" in calls["command"]


def test_run_query_raises_on_psql_failure(monkeypatch):
    _fake_psql(monkeypatch, stdout="", returncode=2)
    with pytest.raises(ValueError, match=r"psql on pg.example.com -> exit 2: boom"):
        quarantine_fetch.run_query(
            {
                "LAKEBASE_PG_HOST": "pg.example.com",
                "LAKEBASE_PG_DATABASE": "db",
                "QUARANTINE_TABLE": "t",
                "QUARANTINE_REPO": "o/r",
            },
            "u",
            "p",
        )


def test_retry_on_timeout_backs_off_then_succeeds():
    sleeps = []
    attempts = []

    def flaky_call():
        attempts.append(1)
        if len(attempts) < 3:
            raise subprocess.TimeoutExpired(["psql"], 15)
        return "rows"

    assert quarantine_fetch.retry_on_timeout(flaky_call, sleep=sleeps.append) == "rows"
    assert sleeps == [2, 4]  # bounded backoff, not a tight retry loop


def test_retry_on_timeout_gives_up_after_the_last_attempt():
    def always_times_out():
        raise subprocess.TimeoutExpired(["psql"], 15)

    with pytest.raises(subprocess.TimeoutExpired):
        quarantine_fetch.retry_on_timeout(always_times_out, attempts=3, sleep=lambda _s: None)


def _fetch_env(**overrides):
    return {
        "LAKEBASE_WORKSPACE_HOST": "ws.example.com",
        "LAKEBASE_ENDPOINT": "projects/p/endpoints/e",
        "LAKEBASE_PG_HOST": "pg.example.com",
        "LAKEBASE_PG_DATABASE": "db",
        "QUARANTINE_TABLE": "t",
        "QUARANTINE_REPO": "o/r",
        "DATABRICKS_BEARER": "static",
        "DATABRICKS_CLIENT_ID": "sp-id",
        "DATABRICKS_CLIENT_SECRET": "sp-secret",
    } | overrides


def test_fetch_prints_the_identity_and_passes_it_to_psql(monkeypatch, capsys):
    _capture_urlopen(
        monkeypatch,
        {"userName": "app-uuid"},  # the Me call; the other stages are patched below
    )
    monkeypatch.setattr(quarantine_fetch, "mint_workspace_token", lambda _env, source: "ws-tok")
    monkeypatch.setattr(quarantine_fetch, "mint_pg_password", lambda _b, _t, _e: "pg-tok")
    calls = _fake_psql(monkeypatch, stdout="test_id,reason,failing_lanes\n")
    assert quarantine_fetch.fetch(_fetch_env()) == []
    out = capsys.readouterr().out
    assert "workspace ws.example.com" in out
    assert "credential source: m2m" in out
    assert "CI identity app-uuid on ws.example.com" in out
    assert calls["command"][calls["command"].index("--username") + 1] == "app-uuid"


def test_fetch_falls_back_to_bearer_when_m2m_fails(monkeypatch, capsys):
    sources_tried = []

    def fake_mint(_env, source):
        sources_tried.append(source)
        if source == "m2m":
            raise ValueError("POST /oidc/v1/token (m2m) -> HTTP 403: not a member")
        return "static"

    _capture_urlopen(monkeypatch, {"userName": "ci-bot@databricks.com"})
    monkeypatch.setattr(quarantine_fetch, "mint_workspace_token", fake_mint)
    monkeypatch.setattr(quarantine_fetch, "mint_pg_password", lambda _b, _t, _e: "pg-tok")
    calls = _fake_psql(monkeypatch, stdout="test_id,reason,failing_lanes\n")
    assert quarantine_fetch.fetch(_fetch_env()) == []
    assert sources_tried == ["m2m", "bearer"]
    out = capsys.readouterr().out
    assert "m2m credential chain failed: ValueError" in out
    assert "credential source: bearer" in out
    assert "CI identity ci-bot@databricks.com on ws.example.com" in out
    assert calls["command"][calls["command"].index("--username") + 1] == "ci-bot@databricks.com"


def test_fetch_raises_the_last_error_when_every_source_fails(monkeypatch):
    monkeypatch.setattr(
        quarantine_fetch,
        "mint_workspace_token",
        lambda _env, _source: (_ for _ in ()).throw(OSError("unreachable")),
    )
    with pytest.raises(OSError, match="unreachable"):
        quarantine_fetch.fetch(_fetch_env())


def test_fetch_without_credentials_raises_so_main_fails_open(tmp_path, monkeypatch, capsys):
    for name in ("DATABRICKS_BEARER", "DATABRICKS_CLIENT_ID", "DATABRICKS_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    output = tmp_path / "q.json"
    assert quarantine_fetch.main([str(output)]) == 0
    assert json.loads(output.read_text()) == {"tests": []}
    assert "continuing with none" in capsys.readouterr().out


def test_main_fails_open_on_network_error(tmp_path, monkeypatch):
    for name in (
        "LAKEBASE_WORKSPACE_HOST",
        "LAKEBASE_ENDPOINT",
        "LAKEBASE_PG_HOST",
        "LAKEBASE_PG_DATABASE",
        "QUARANTINE_TABLE",
        "QUARANTINE_REPO",
    ):
        monkeypatch.setenv(name, name)
    monkeypatch.setenv("DATABRICKS_BEARER", "tok")

    def boom(*_args, **_kwargs):
        raise OSError("unreachable")

    monkeypatch.setattr(quarantine_fetch.urllib.request, "urlopen", boom)
    output = tmp_path / "q.json"
    assert quarantine_fetch.main([str(output)]) == 0
    assert json.loads(output.read_text()) == {"tests": []}


def test_required_fails_loudly_when_the_fetch_fails(tmp_path, monkeypatch):
    # The Scheduled Flaky Test Runs workflow must not turn an unreachable list into a
    # green run of nothing, so --required turns the fetch error into a nonzero exit.
    for name in (
        "LAKEBASE_WORKSPACE_HOST",
        "LAKEBASE_ENDPOINT",
        "LAKEBASE_PG_HOST",
        "LAKEBASE_PG_DATABASE",
        "QUARANTINE_TABLE",
        "QUARANTINE_REPO",
    ):
        monkeypatch.setenv(name, name)
    monkeypatch.setenv("DATABRICKS_BEARER", "tok")

    def boom(*_args, **_kwargs):
        raise OSError("unreachable")

    monkeypatch.setattr(quarantine_fetch.urllib.request, "urlopen", boom)
    output = tmp_path / "q.json"
    assert quarantine_fetch.main([str(output), "--required"]) == 1
    assert not output.exists()


class _WorkspaceHandler(BaseHTTPRequestHandler):
    # The two endpoints quarantine_fetch hits after the static bearer token: the SCIM
    # identity and the one-hour Lakebase password. Serves plain JSON over loopback TLS.
    def log_message(self, format, *args):  # noqa: A002
        pass

    def _json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/2.0/preview/scim/v2/Me":
            self._json({"userName": "ci-bot@databricks.com"})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path == "/api/2.0/postgres/credentials":
            self._json({"token": "pg-tok"})
        else:
            self.send_error(404)


@pytest.mark.skipif(sys.platform == "win32", reason="the fake psql fixture is a POSIX script")
def test_main_required_retries_a_timed_out_psql_call(tmp_path):
    """The flake this PR fixes, end to end with no patching: run the real script with
    `--required` against a loopback HTTPS workspace and a fake psql on PATH whose first
    call outlasts the 15s per-attempt timeout (pooler cold start). The retry must deliver
    the rows and psql must run exactly twice — the main() → fetch() → run_query() wiring
    that turns --required into the retry budget."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "quarantine fetch fixture")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    ca = tmp_path / "ca.pem"
    ca.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path = tmp_path / "key.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _WorkspaceHandler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(ca, key_path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    count = tmp_path / "psql_calls"
    psql = bin_dir / "psql"
    psql.write_text(
        "#!/bin/sh\n"
        'n=$(cat "$PSQL_CALLS" 2>/dev/null || echo 0)\n'
        'echo $((n + 1)) > "$PSQL_CALLS"\n'
        'if [ "$n" -eq 0 ]; then sleep 16; fi\n'  # first call outlasts the fetcher's 15s timeout
        "printf 'test_id,reason,failing_lanes\\ntests/t.py::a,r,{}\\n'\n"
    )
    psql.chmod(0o755)

    output = tmp_path / "q.json"
    result = subprocess.run(
        [sys.executable, "scripts/quarantine_fetch.py", str(output), "--required"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
        env={
            "PATH": f"{bin_dir}{os.pathsep}/usr/bin:/bin",
            "PSQL_CALLS": str(count),
            "SSL_CERT_FILE": str(ca),  # the child's urllib must trust the loopback workspace
            "LAKEBASE_WORKSPACE_HOST": f"127.0.0.1:{server.server_port}",
            "LAKEBASE_ENDPOINT": "projects/p/endpoints/e",
            "LAKEBASE_PG_HOST": "pooler.example.com",
            "LAKEBASE_PG_DATABASE": "db",
            "QUARANTINE_TABLE": "t",
            "QUARANTINE_REPO": "o/r",
            "DATABRICKS_BEARER": "tok",
        },
    )  # fmt: skip
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    assert result.returncode == 0, result.stdout + result.stderr
    assert count.read_text().strip() == "2"  # one timed-out attempt, one retry
    assert json.loads(output.read_text()) == {
        "tests": [{"test_id": "tests/t.py::a", "reason": "r", "failing_lanes": []}]
    }


_INNER_SUITE = textwrap.dedent(
    """
    import pytest

    class TestK:
        @pytest.mark.parametrize("v", ["a", "b"])
        def test_case(self, v):
            assert True

    def test_plain():
        assert True
    """
)


def _write_inner_suite(tmp_path):
    (tmp_path / "test_inner.py").write_text(_INNER_SUITE)


def _plugin_pytest(tmp_path, target, env, numprocesses="0", extra=()):
    """Run a throwaway suite with the plugin loaded in a fresh pytest process."""
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.quarantine", "-p", "no:cacheprovider",
         "-n", numprocesses, "-rs", "-q", target, "--rootdir", str(tmp_path), *extra],
        capture_output=True, text=True, cwd=REPO_ROOT, env={**_base_env(), **env}, check=False,
    )  # fmt: skip


def _run_inner(tmp_path, quarantine_file, only=False):
    _write_inner_suite(tmp_path)
    env = {"PATH": "", "UG_QUARANTINE_FILE": str(quarantine_file)} if quarantine_file else {}
    if only:
        env["UG_QUARANTINE_ONLY"] = "1"
    return _plugin_pytest(tmp_path, str(tmp_path / "test_inner.py"), env)


def _base_env():
    import os

    return {k: v for k, v in os.environ.items() if k != "UG_QUARANTINE_FILE"} | {
        "PYTHONPATH": str(REPO_ROOT)
    }


def test_plugin_skips_only_listed_ids(tmp_path):
    ids = ["test_inner.py::TestK::test_case[a]"]
    listing = tmp_path / "q.json"
    listing.write_text(json.dumps({"tests": [{"test_id": ids[0], "reason": "3/10 failed"}]}))
    result = _run_inner(tmp_path, listing)
    assert "2 passed, 1 skipped" in result.stdout, result.stdout
    assert "quarantined (flaky): 3/10 failed" in result.stdout


def test_plugin_only_mode_runs_exactly_the_listed_ids(tmp_path):
    # UG_QUARANTINE_ONLY inverts the plugin for the Scheduled Flaky Test Runs workflow:
    # the listed case runs for real (no skip marker, so its outcome is evidence) and
    # everything else is deselected.
    ids = ["test_inner.py::TestK::test_case[a]", "test_inner.py::test_plain"]
    listing = tmp_path / "q.json"
    listing.write_text(json.dumps({"tests": [{"test_id": ids[0], "reason": "3/10 failed"}]}))
    result = _run_inner(tmp_path, listing, only=True)
    assert "1 passed, 2 deselected" in result.stdout, result.stdout + result.stderr
    assert "skipped" not in result.stdout
    assert "quarantined (flaky)" not in result.stdout


def test_plugin_only_mode_with_an_empty_list_runs_nothing(tmp_path):
    # An empty list in only mode deselects everything; pytest then reports "no tests
    # ran" and exits nonzero, so an empty run can never masquerade as a green full pass.
    listing = tmp_path / "q.json"
    listing.write_text(json.dumps({"tests": []}))
    result = _run_inner(tmp_path, listing, only=True)
    assert "3 deselected" in result.stdout, result.stdout + result.stderr
    assert result.returncode == 5  # "no tests ran": never a green full pass


@pytest.mark.parametrize("workers", ["0", "2"])
@pytest.mark.parametrize("passing", [False, True])
def test_plugin_only_mode_fails_on_any_skipped_test(tmp_path, workers, passing):
    if workers != "0":
        pytest.importorskip("xdist")
    (tmp_path / "test_inner.py").write_text(
        "import pytest\n"
        "@pytest.mark.skip(reason='quarantined (flaky): unexpected skip')\n"
        "def test_skipped(): pass\n" + ("def test_passed(): pass\n" if passing else "")
    )
    ids = ["test_inner.py::test_skipped"] + (["test_inner.py::test_passed"] if passing else [])
    listing = tmp_path / "q.json"
    listing.write_text(json.dumps({"tests": [{"test_id": test_id} for test_id in ids]}))
    env = {"UG_QUARANTINE_FILE": str(listing), "UG_QUARANTINE_ONLY": "1"}
    result = _plugin_pytest(tmp_path, str(tmp_path / "test_inner.py"), env, numprocesses=workers)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "skipped" in result.stdout


@pytest.mark.parametrize("workers", ["0", "2"])
def test_plugin_only_mode_fails_when_a_quarantined_case_is_deselected(tmp_path, workers):
    if workers != "0":
        pytest.importorskip("xdist")
    _write_inner_suite(tmp_path)
    listing = tmp_path / "q.json"
    ids = ["test_inner.py::TestK::test_case[a]", "test_inner.py::test_plain"]
    listing.write_text(json.dumps({"tests": [{"test_id": test_id} for test_id in ids]}))
    env = {"UG_QUARANTINE_FILE": str(listing), "UG_QUARANTINE_ONLY": "1"}
    result = _plugin_pytest(
        tmp_path, str(tmp_path / "test_inner.py"), env, numprocesses=workers, extra=("-k", "plain")
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert (
        "Quarantined recovery tests were deselected: test_inner.py::TestK::test_case[a]"
        in result.stdout
    ), result.stdout + result.stderr


def test_plugin_only_mode_never_reaches_a_nested_pytest(tmp_path):
    # A quarantined test that starts its own pytest inherits the environment: with the
    # inverted mode leaking, the nested run deselects its own targets ("no tests ran",
    # exit 5), so the quarantined test fails its own assertion and can never recover in
    # the Scheduled Flaky Test Runs lanes.
    (tmp_path / "test_outer.py").write_text(
        textwrap.dedent(
            """
            import os
            import subprocess
            import sys
            from pathlib import Path

            def test_quarantined_runs_a_nested_pytest():
                inner = str(Path(__file__).with_name("test_inner.py"))
                result = subprocess.run(
                    [sys.executable, "-m", "pytest", "-p", "tests.quarantine",
                     "-p", "no:cacheprovider", "-n", "0", "-q", inner,
                     "--rootdir", str(Path(__file__).parent)],
                    capture_output=True, text=True, env=dict(os.environ),
                )
                assert result.returncode == 0, result.stdout + result.stderr

            def test_plain():
                assert True
            """
        )
    )
    (tmp_path / "test_inner.py").write_text("def test_plain():\n    assert True\n")
    listing = tmp_path / "q.json"
    listing.write_text(
        json.dumps(
            {
                "tests": [
                    {
                        "test_id": "test_outer.py::test_quarantined_runs_a_nested_pytest",
                        "reason": "3/10 failed",
                    }
                ]
            }
        )
    )
    env = {"PATH": "", "UG_QUARANTINE_FILE": str(listing), "UG_QUARANTINE_ONLY": "1"}
    result = _plugin_pytest(tmp_path, str(tmp_path / "test_outer.py"), env)
    assert "1 passed, 1 deselected" in result.stdout, result.stdout + result.stderr


def test_plugin_only_mode_deselects_identically_under_xdist(tmp_path):
    # The recovery lanes run under xdist (the root pyproject's addopts "-n auto"), and
    # each worker collects on its own: without the controller handing them the inverted
    # mode, the workers fall back to skip markers and the quarantined case runs skipped
    # instead of for real — a green run with no recovery evidence.
    pytest.importorskip("xdist")
    _write_inner_suite(tmp_path)
    listing = tmp_path / "q.json"
    listing.write_text(
        json.dumps({"tests": [{"test_id": "test_inner.py::TestK::test_case[a]", "reason": "3/10"}]})
    )
    env = {"PATH": "", "UG_QUARANTINE_FILE": str(listing), "UG_QUARANTINE_ONLY": "1"}
    result = _plugin_pytest(tmp_path, str(tmp_path / "test_inner.py"), env, numprocesses="2")
    # A green run of exactly the quarantined case, with nothing skipped, proves the
    # workers deselected just like the controller.
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout and "skip" not in result.stdout, (
        result.stdout + result.stderr
    )


def test_plugin_ignores_missing_or_corrupt_file(tmp_path):
    corrupt = tmp_path / "q.json"
    corrupt.write_text("{not json")
    assert "3 passed" in _run_inner(tmp_path, corrupt).stdout
    assert "3 passed" in _run_inner(tmp_path, tmp_path / "absent.json").stdout
    assert "3 passed" in _run_inner(tmp_path, None).stdout


# --- Every pytest root: canonical ids, plugin loading, integration skip policy ---------------


def _junit(tmp_path, skips):
    cases = "".join(
        f'<testcase classname="t" name="n{i}"><skipped message="{message}"/></testcase>'
        for i, message in enumerate(skips)
    )
    path = tmp_path / "junit.xml"
    path.write_text(f'<testsuites><testsuite tests="{len(skips)}">{cases}</testsuite></testsuites>')
    return path


def test_integration_runner_tolerates_only_quarantine_skips(tmp_path):
    from scripts.run_integration import require_only_quarantine_skips

    quarantined = "quarantined (flaky): 3/10"
    assert require_only_quarantine_skips(_junit(tmp_path, [quarantined] * 2), 2) == 2
    assert require_only_quarantine_skips(_junit(tmp_path, []), 0) == 0
    with pytest.raises(RuntimeError, match="skipped"):
        require_only_quarantine_skips(_junit(tmp_path, [quarantined, "needs a binary"]), 2)
    with pytest.raises(RuntimeError, match="skipped"):
        require_only_quarantine_skips(_junit(tmp_path, ["quarantined by hand"]), 1)
    with pytest.raises(RuntimeError, match="skipped"):
        require_only_quarantine_skips(_junit(tmp_path, [quarantined]), 1, recovery=True)
    assert require_only_quarantine_skips(_junit(tmp_path, []), 0, recovery=True) == 0


def test_integration_runner_distinguishes_quarantined_from_unselected_tests(tmp_path):
    from scripts.run_integration import check_test_execution, require_only_quarantine_skips

    junit = _junit(tmp_path, ["quarantined (flaky): 3/10"] * 3)
    quarantined = require_only_quarantine_skips(junit, 3)
    assert check_test_execution({"tests": 3}, quarantined, exitcode=0) is True
    with pytest.raises(RuntimeError, match="No integration tests executed"):
        check_test_execution({"tests": 0}, 0, exitcode=0)
    assert check_test_execution({"tests": 3}, 2, exitcode=0) is False  # one test really ran
    assert check_test_execution({"tests": 3}, 3, exitcode=1) is False  # pytest already failed


def test_integration_runner_skip_prefix_is_pinned_to_the_plugin():
    # run_integration cannot import tests.quarantine (it runs from scripts/), so pin the wording:
    # if the plugin's message drifts, every quarantined skip would fail the integration lane.
    from scripts.run_integration import QUARANTINE_SKIP_PREFIX

    assert QUARANTINE_SKIP_PREFIX == f"{quarantine_plugin.REASON_PREFIX}:"


def test_integration_runner_forwards_the_list(monkeypatch, tmp_path):
    from scripts.run_integration import quarantine_list_path

    listing = tmp_path / "quarantine" / "quarantine.json"
    listing.parent.mkdir()
    listing.write_text("{}")
    monkeypatch.delenv("UG_QUARANTINE_FILE", raising=False)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    assert quarantine_list_path() == str(listing)
    monkeypatch.setenv("UG_QUARANTINE_FILE", "/explicit.json")
    assert quarantine_list_path() == "/explicit.json"
    monkeypatch.delenv("UG_QUARANTINE_FILE")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "none"))
    assert quarantine_list_path() is None


def _make_repo(tmp_path):
    """A throwaway repo shaped like this one, with a test in each pytest root."""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    for suite in ("integration", "e2e_cuj"):
        directory = tmp_path / "tests" / suite
        directory.mkdir(parents=True)
        (directory / "pytest.ini").write_text("[pytest]\ntestpaths = .\n")
        (directory / "test_x.py").write_text("def test_a():\n    pass\n")
    unit = tmp_path / "tests" / "test_unit.py"
    unit.write_text("class TestK:\n    def test_a(self):\n        pass\n")
    return tmp_path


@pytest.mark.parametrize(
    ("suite_args", "test_id"),
    [
        (["-c", "tests/integration/pytest.ini", "--confcutdir=tests/integration",
          "tests/integration"], "tests/integration/test_x.py::test_a"),
        (["-c", "tests/e2e_cuj/pytest.ini", "--confcutdir=tests/e2e_cuj", "tests/e2e_cuj"],
         "tests/e2e_cuj/test_x.py::test_a"),
        (["tests/test_unit.py"], "tests/test_unit.py::TestK::test_a"),
    ],
)  # fmt: skip
def test_canonical_id_is_repo_relative_under_every_root(tmp_path, suite_args, test_id):
    repo = _make_repo(tmp_path)
    listing = tmp_path / "q.json"
    listing.write_text(json.dumps({"tests": [{"test_id": test_id, "reason": "r"}]}))
    env = _base_env() | {"UG_QUARANTINE_FILE": str(listing)}
    # Run from a different cwd, as run_integration does, to prove ids ignore it.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "tests.quarantine", "-p", "no:cacheprovider",
         "-n", "0", "-rs", "-q", *suite_args],
        capture_output=True, text=True, cwd=repo, env=env, check=False,
    )  # fmt: skip
    assert "1 skipped" in result.stdout, result.stdout + result.stderr
    assert "quarantined (flaky): r" in result.stdout


def test_real_conftests_load_the_plugin():
    # Each isolated root's own conftest must register the plugin (the root conftest does not apply).
    for path in ("tests/integration/conftest.py", "tests/e2e_cuj/conftest.py"):
        assert 'import_plugin("tests.quarantine")' in (REPO_ROOT / path).read_text()
    assert "tests.quarantine" in (REPO_ROOT / "conftest.py").read_text()


# --- Cowork desktop lanes: the script that replaces the pytest plugin -----------------------


_COWORK_DEFAULT_PAIRS = (
    "inference=cowork::windows::databricks::inference",
    "file=cowork::windows::databricks::file",
)


def _cowork_output(monkeypatch, tmp_path, listing, event="push", pairs=_COWORK_DEFAULT_PAIRS):
    """Run the Cowork flag script against one quarantine listing; return its GITHUB_OUTPUT."""
    quarantine_dir = tmp_path / "quarantine"
    quarantine_dir.mkdir(exist_ok=True)
    listing_file = quarantine_dir / "quarantine.json"
    if listing is None:
        listing_file.unlink(missing_ok=True)
    else:
        listing_file.write_text(listing)
    output = tmp_path / "github-output"
    output.write_text("")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    result = subprocess.run(
        [sys.executable, "scripts/cowork_quarantine.py", *pairs],
        capture_output=True, text=True, cwd=REPO_ROOT, env=_base_env(), check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    return result.stdout, output.read_text()


def test_cowork_script_any_of_flag_is_true_when_any_listed_id_is_quarantined(monkeypatch, tmp_path):
    # cowork.yml's routing bootstrap joins both routing checks of a leg with `+`.
    listing = json.dumps({"tests": [{"test_id": "cowork::macos::databricks::routing-off"}]})
    pair = (
        "routing-bootstrap=cowork::macos::databricks::routing-on"
        "+cowork::macos::databricks::routing-off"
    )
    _, outputs = _cowork_output(monkeypatch, tmp_path, listing, pairs=(pair,))
    assert outputs == "list-status=loaded\nrouting-bootstrap=true\n"
    _, outputs = _cowork_output(monkeypatch, tmp_path, json.dumps({"tests": []}), pairs=(pair,))
    assert outputs == "list-status=loaded_empty\nrouting-bootstrap=false\n"


@pytest.mark.parametrize("pair", ["a=+b", "a=b+", "a=b++c", "a=", "=b", "a"])
def test_cowork_script_rejects_malformed_pairs(tmp_path, pair):
    result = subprocess.run(
        [sys.executable, "scripts/cowork_quarantine.py", pair],
        capture_output=True, text=True, cwd=REPO_ROOT, env=_base_env(), check=False,
    )  # fmt: skip
    assert result.returncode != 0
    assert "expected <output>=<test_id>" in result.stderr


def test_cowork_script_flags_only_quarantined_checks(monkeypatch, tmp_path):
    listing = json.dumps(
        {
            "tests": [
                {"test_id": "cowork::windows::databricks::inference", "reason": "2/10 failed"},
                {"test_id": "cowork::windows::databricks::file", "reason": ""},
            ]
        }
    )
    stdout, outputs = _cowork_output(monkeypatch, tmp_path, listing)
    assert stdout == (
        "::warning::Cowork check quarantined: cowork::windows::databricks::inference (2/10 failed)\n"
        "::warning::Cowork check quarantined: cowork::windows::databricks::file "
        "(no reason recorded)\n"
    )
    assert outputs == "list-status=loaded\ninference=true\nfile=true\n"


def test_cowork_script_fails_open_without_the_quarantined_ids(monkeypatch, tmp_path):
    listing = json.dumps({"tests": [{"test_id": "cowork::macos::databricks::skill"}]})
    for source, status in ((listing, "loaded"), ("{not json", "invalid"), (None, "unavailable")):
        stdout, outputs = _cowork_output(monkeypatch, tmp_path, source)
        assert outputs == f"list-status={status}\ninference=false\nfile=false\n"
        assert ("without quarantine softening" in stdout) is (status != "loaded")


def test_cowork_script_treats_scheduled_runs_like_any_other(monkeypatch, tmp_path):
    # Every event type softens quarantined checks alike: real recovery outcomes come only
    # from the Scheduled Flaky Test Runs workflow, whose lanes never soften a check.
    listing = json.dumps(
        {"tests": [{"test_id": "cowork::windows::databricks::inference", "reason": "2/10 failed"}]}
    )
    _, outputs = _cowork_output(monkeypatch, tmp_path, listing, event="schedule")
    assert outputs == "list-status=loaded\ninference=true\nfile=false\n"


@pytest.mark.parametrize(
    ("listing", "status"),
    [
        ('{"tests": []}', "loaded_empty"),
        ('{"tests": {}}', "invalid"),
        ('{"tests": [null]}', "invalid"),
        ('{"tests": [{"test_id": 1}]}', "invalid"),
        (None, "unavailable"),
    ],
)
def test_cowork_quarantine_status_distinguishes_empty_from_unavailable(
    monkeypatch, tmp_path, listing, status
):
    stdout, outputs = _cowork_output(monkeypatch, tmp_path, listing)
    assert f"list-status={status}\n" in outputs
    assert "inference=false\nfile=false\n" in outputs
    assert ("::warning::" in stdout) is (status != "loaded_empty")
