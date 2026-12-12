import runpy
import socket
from pathlib import Path

import pytest

PAT_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/desktop-pat.py"


@pytest.mark.parametrize("dns_error", [socket.EAI_NONAME, socket.EAI_AGAIN])
def test_desktop_pat_revoke_retries_dns_failures(monkeypatch, tmp_path, dns_error):
    pat = runpy.run_path(str(PAT_SCRIPT))
    calls = []

    def request(path, payload, **kwargs):
        calls.append((path, payload))
        if len(calls) == 1:
            raise pat["urllib"].error.URLError(socket.gaierror(dns_error, "DNS failure"))
        return {}

    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda seconds: None)
    state = tmp_path / "pat-id"
    state.write_text("token-1")
    pat["revoke"](state)
    assert calls == [("/api/2.0/token/delete", {"token_id": "token-1"})] * 2
    assert not state.exists()


@pytest.mark.parametrize(("dns_error", "attempts"), [(socket.EAI_NONAME, 3), (socket.EAI_FAIL, 1)])
def test_desktop_pat_revoke_fails_and_keeps_state_on_dns_errors(
    monkeypatch, tmp_path, dns_error, attempts
):
    pat = runpy.run_path(str(PAT_SCRIPT))
    calls = []

    def request(path, payload, **kwargs):
        calls.append((path, payload))
        raise pat["urllib"].error.URLError(socket.gaierror(dns_error, "DNS failure"))

    monkeypatch.setitem(pat["revoke"].__globals__, "call", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda seconds: None)
    state = tmp_path / "pat-id"
    state.write_text("token-1")
    with pytest.raises(RuntimeError, match=rf"{attempts} attempt\(s\): URLError \(gaierror\)"):
        pat["revoke"](state)
    assert calls == [("/api/2.0/token/delete", {"token_id": "token-1"})] * attempts
    assert state.read_text() == "token-1"


def test_pat_create_reports_phases_and_safe_retry_elapsed_without_secrets(
    monkeypatch, tmp_path, capsys
):
    import io
    import json
    import urllib.error

    pat = runpy.run_path(str(PAT_SCRIPT))
    attempts = []

    def request(request, timeout):
        attempts.append(timeout)
        if len(attempts) == 1:
            raise urllib.error.URLError(
                socket.gaierror(socket.EAI_AGAIN, "private resolver detail")
            )
        return io.BytesIO(b'{"token_info":{"token_id":"owned-id"},"token_value":"private-token"}')

    # Only workspace HTTP is substituted; create, DNS retry, persistence, and diagnostics stay real.
    monkeypatch.setenv("UCODE_TEST_WORKSPACE", "https://workspace.example")
    monkeypatch.setitem(pat["call"].__globals__, "get_databricks_token", lambda _: "private-bearer")
    monkeypatch.setattr(pat["urllib"].request, "urlopen", request)
    monkeypatch.setattr(pat["time"], "sleep", lambda _: None)
    state, config = tmp_path / "state", tmp_path / "config"
    pat["create"](config, "desktop-ci", state)
    captured = capsys.readouterr()
    events = [
        json.loads(line.removeprefix("desktop-pat-create ")) for line in captured.err.splitlines()
    ]
    assert [event["attempt"] for event in events if event["phase"] == "attempt"] == [1, 2]
    assert {event["phase"] for event in events} >= {
        "bearer_lookup",
        "http_request",
        "response_body",
        "persist",
        "failed",
    }
    assert all(event["elapsedSeconds"] >= 0 for event in events)
    assert "private" not in captured.err
    assert state.read_text() == "owned-id"
    assert "private-token" in config.read_text()
    assert attempts == [30, 30]
