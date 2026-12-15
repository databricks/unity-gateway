"""CUJ: `ug copilot` on a Model Provider Service that relays the developer's GitHub Copilot seat."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest
from utils.codex_desktop import configure_databricks_token_profile
from utils.constants import COPILOT_HEADLESS_FLAGS
from utils.evidence import FileTask, assert_no_session_registry_left

pytestmark = [pytest.mark.live, pytest.mark.copilot, pytest.mark.copilot_seat]


class _Recorder(BaseHTTPRequestHandler):
    """Stands in for a proxy named in the environment: records what reaches it and refuses it."""

    requests: list[str] = []

    def _record(self):
        self.requests.append(f"{self.command} {self.path}")
        self.send_response(502)
        self.end_headers()

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_CONNECT = _record

    def log_message(self, *args):
        return None


def _recording_proxy() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _host(request: str) -> str:
    """The host a proxied request was for: `CONNECT host:port` or `GET http://host/...`."""
    method, _, target = request.partition(" ")
    if method == "CONNECT":
        return target.rsplit(":", 1)[0].strip("[]")
    return urlsplit(target).hostname or ""


def _assert_token_not_in_ug_or_copilot_files(session, token: str) -> None:
    encoded = token.encode()
    for folder in (".ucode", ".copilot"):
        for path in (session.home / folder).rglob("*"):
            if path.is_file() and not path.is_symlink():
                assert encoded not in path.read_bytes(), f"{path} holds the GitHub token"


def _assert_pat_only_in_its_profile(session, pat: str) -> None:
    """The background service reads the PAT from the CLI profile; no unit, task or state file holds it."""
    profile = session.home / ".databrickscfg"
    encoded = pat.encode()
    for path in session.home.rglob("*"):
        if path.is_file() and not path.is_symlink() and path != profile:
            assert encoded not in path.read_bytes(), f"{path} holds the Databricks credential"


def test_ug_copilot_seat_relay_headless_task(
    live_session, workspace, copilot_seat_provider, copilot_seat_github_token
):
    """Scenario: configure Copilot on a seat-relay provider, then run a headless prompt through
    `ug copilot` with a plain HTTP proxy named in the environment and no loopback exception.

    Expected: Copilot, signed in to GitHub through GH_TOKEN, completes the file task through the
    relay; nothing bound for ug's loopback relay reaches the proxy, because the launch environment
    exempts loopback from it (Copilot's own calls to GitHub go through it too);
    the Databricks PAT stays in its CLI profile, the GitHub token lands in none of ug's or
    Copilot's files, and the session registry is gone afterwards.
    """
    session = live_session
    pat = session.env["DATABRICKS_BEARER"]
    # The seat relay runs in ug's background service, which the OS starts without this shell's
    # environment, so it signs in through a saved PAT profile, as the desktop journeys do.
    profile = configure_databricks_token_profile(session, workspace)
    proxy = _recording_proxy()
    _Recorder.requests.clear()
    try:
        session.env["HTTP_PROXY"] = f"http://127.0.0.1:{proxy.server_address[1]}"
        session.env.pop("NO_PROXY", None)
        session.env.pop("no_proxy", None)
        session.env["GH_TOKEN"] = copilot_seat_github_token
        session.run(
            "configure",
            "--agents",
            "copilot",
            "--provider",
            copilot_seat_provider,
            "--workspace",
            workspace,
            "--profile",
            profile,
            "--use-pat",
            "--skip-validate",
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
        )
        task = FileTask(session)
        result = session.run("copilot", "-p", task.prompt, *COPILOT_HEADLESS_FLAGS, timeout=240)
    finally:
        proxy.shutdown()
        proxy.server_close()
        # `ug configure` started ug's background service for the seat relay; revert stops it.
        session.run("revert")

    task.assert_headless_answer("copilot", result)
    session.record("seat-relay-proxy-requests.json", list(_Recorder.requests))
    proxied_loopback = [r for r in _Recorder.requests if _host(r) in _LOOPBACK_HOSTS]
    assert proxied_loopback == [], _Recorder.requests
    # Copilot's own GitHub calls reach the proxy, so the loopback check isn't passing because
    # Copilot ignored the proxy altogether.
    assert _Recorder.requests, "Copilot sent nothing through the proxy named in HTTP_PROXY"
    _assert_pat_only_in_its_profile(session, pat)
    _assert_token_not_in_ug_or_copilot_files(session, copilot_seat_github_token)
    assert_no_session_registry_left(session)
