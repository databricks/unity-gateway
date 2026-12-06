import runpy
import socket
from pathlib import Path

import pytest

from tests.owners import TestOwner

PAT_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cowork-inference/desktop-pat.py"


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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


@pytest.mark.owner(test_owner=TestOwner.LILLY_LUO)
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
