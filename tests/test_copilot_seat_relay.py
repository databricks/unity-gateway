"""ug's GitHub Copilot seat relay: the relay against a fake gateway, its listener in ug's login
service, and its setup, launch checks and status."""

from __future__ import annotations

import contextlib
import json
import socket
import threading

import httpx
import pytest

from tests.background_service_fakes import fake_background_service
from tests.test_copilot_relay import _Upstream
from ucode import background_service, copilot_seat_relay

GITHUB_TOKEN = "gho_appcallertoken123"
DATABRICKS_TOKEN = "dbx-app-token-456"
MPS = "main.ai.copilot_seats"
COPILOT_HOST = "api.individual.githubcopilot.com"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def gateway():
    upstream = _Upstream()
    yield upstream
    upstream.close()


def _config(gateway) -> copilot_seat_relay.RelayConfig:
    return copilot_seat_relay.new_config(gateway.base_url, "dev", MPS)


@contextlib.contextmanager
def _relay(config, tmp_path, *, token=None, **kwargs):
    port = _free_port()
    server, cache, client = copilot_seat_relay.start(
        config,
        token or (lambda force: DATABRICKS_TOKEN),
        port,
        headers={"x-databricks-use-coding-agent-mode": "true"},
        request_headers_adder=None,
        status_file=tmp_path / "status.json",
        copilot_host=lambda authorization: COPILOT_HOST,
        bind=True,
        **kwargs,
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield httpx.Client(base_url=f"http://127.0.0.1:{port}/copilot-seat-relay", trust_env=False)
    finally:
        cache.stop()
        server.shutdown()
        server.server_close()
        client.close()


def _post(client: httpx.Client, path: str) -> httpx.Response:
    return client.post(
        path,
        headers={"Authorization": f"Bearer {GITHUB_TOKEN}"},
        content=b'{"model":"auto","input":"hi"}',
    )


def test_relays_inference_to_the_gateway_with_both_credentials(gateway, tmp_path):
    config = _config(gateway)
    with _relay(config, tmp_path) as client:
        response = _post(client, "/responses")
    assert response.status_code == 200
    [request] = gateway.requests
    assert request["path"] == "/ai-gateway/openai/v1/responses"
    assert request["headers"]["authorization"] == f"Bearer {GITHUB_TOKEN}"
    assert request["headers"]["x-databricks-ai-gateway-token"] == f"Bearer {DATABRICKS_TOKEN}"
    assert request["headers"]["databricks-model-provider-service"] == MPS
    assert request["headers"]["x-databricks-github-copilot-api-host"] == COPILOT_HOST
    last = json.loads((tmp_path / "status.json").read_text())["last_turn"]
    assert (last["path"], last["status"]) == ("/ai-gateway/openai/v1/responses", 200)


@pytest.mark.parametrize(
    ("path", "upstream"),
    [
        ("/chat/completions", "/ai-gateway/openai/v1/chat/completions"),
        ("/v1/messages", "/ai-gateway/anthropic/v1/messages"),
    ],
)
def test_maps_each_inference_wire(gateway, tmp_path, path, upstream):
    with _relay(_config(gateway), tmp_path) as client:
        assert _post(client, path).status_code == 200
    assert [request["path"] for request in gateway.requests] == [upstream]


def test_refuses_a_websocket_so_the_runtime_falls_back_to_http(gateway, tmp_path):
    with _relay(_config(gateway), tmp_path) as client:
        response = client.get(
            "/responses",
            headers={
                "Authorization": f"Bearer {GITHUB_TOKEN}",
                "Connection": "Upgrade",
                "Upgrade": "websocket",
            },
        )
    assert response.status_code == 426
    assert gateway.requests == []


def test_lists_no_models_of_its_own(gateway, tmp_path):
    with _relay(_config(gateway), tmp_path) as client:
        response = client.get("/v1/models", headers={"Authorization": f"Bearer {GITHUB_TOKEN}"})
    assert response.status_code == 200
    assert response.json() == {"object": "list", "data": []}
    assert gateway.requests == []


def test_serves_only_below_its_base_path(gateway, tmp_path):
    config = _config(gateway)
    with _relay(config, tmp_path) as client:
        response = httpx.post(
            str(client.base_url).replace("/copilot-seat-relay", "/elsewhere") + "/responses",
            headers={"Authorization": f"Bearer {GITHUB_TOKEN}"},
            content=b"{}",
            trust_env=False,
        )
    assert response.status_code == 404
    assert gateway.requests == []


def test_a_failed_first_token_gives_the_sign_in_hint(gateway, tmp_path):
    def no_login(force: bool) -> str:
        raise RuntimeError("login expired")

    gateway._status = 401
    config = _config(gateway)
    with _relay(
        config, tmp_path, token=copilot_seat_relay._first_token_may_fail(no_login)
    ) as client:
        response = _post(client, "/responses")
    assert response.status_code == 400
    assert "Databricks sign-in expired" in response.json()["error"]["message"]
    last = json.loads((tmp_path / "status.json").read_text())["last_turn"]
    assert last["status"] == "sign_in_failed"


class TestRoute:
    @pytest.fixture
    def started(self, monkeypatch):
        calls: list[dict] = []

        def start(config, token_provider, port, **kwargs):
            calls.append({"config": config, "port": port, **kwargs})
            return "server", None, None

        monkeypatch.setattr(copilot_seat_relay, "start", start)
        monkeypatch.setattr("ucode.databricks.apply_pat_environment", lambda state: None)
        return calls

    def test_serves_this_users_connections_with_the_saved_state(self, started, monkeypatch):
        config = copilot_seat_relay.new_config(
            "https://a.cloud.databricks.com",
            "dev",
            MPS,
            state={
                "use_pat": True,
                "workspace_id": "123",
                "copilot_http_headers": {"X-Team": "data"},
                "agents": ["x"],
            },
        )
        # ug configured for another workspace since: the relay keeps serving the app's setup.
        monkeypatch.setattr(
            "ucode.state.load_state", lambda: {"workspace": "https://b.cloud.databricks.com"}
        )
        tokens_for = []
        monkeypatch.setattr(
            "ucode.agents.copilot._token_provider",
            lambda state: tokens_for.append(dict(state)) or (lambda force: "t"),
        )
        pinned = []
        monkeypatch.setattr("ucode.workspace.pin", lambda host, wsid: pinned.append((host, wsid)))

        assert copilot_seat_relay.route(config.listener().args, 24680) == "server"

        [call] = started
        assert (call["config"], call["port"]) == (config, 24680)
        assert call["headers"]["X-Team"] == "data"
        assert pinned == [(config.workspace, "123")]
        [state] = tokens_for
        assert state["workspace"] == "https://a.cloud.databricks.com"
        assert (state["profile"], state["use_pat"]) == ("dev", True)
        assert "agents" not in config.state

    def test_needs_readable_settings(self, started):
        with pytest.raises(RuntimeError, match="unreadable"):
            copilot_seat_relay.route({"secret": "x"}, 24680)

    def test_its_listener_serves_only_its_prefix(self):
        config = copilot_seat_relay.new_config("https://a.cloud.databricks.com", None, MPS)
        listener = config.listener()
        assert listener.prefix == "/copilot-seat-relay/"
        assert listener.exact_paths == []
        assert not listener.strip_prefix

    def test_an_earlier_relays_path_secret_is_kept_for_its_managed_url(self):
        legacy = copilot_seat_relay._config(
            {"workspace": "https://a", "profile": None, "provider_service": MPS, "secret": "s3"}
        )
        assert legacy is not None and legacy.legacy_secret == "s3"


@pytest.fixture
def service(monkeypatch):
    return fake_background_service(monkeypatch)


STATE = {"workspace": "https://example.cloud.databricks.com", "profile": "dev"}


class TestLifecycle:
    def test_configure_registers_one_listener_and_waits_for_it(self, service):
        assert copilot_seat_relay.configure(STATE, MPS) is None
        assert list(background_service.listeners()) == ["copilot-seat-relay"]
        assert copilot_seat_relay.url(copilot_seat_relay.load_config()) == (
            f"http://127.0.0.1:{background_service.port()}/copilot-seat-relay"
        )
        assert service.calls == [("ensure", "background-service", True)]

    def test_configure_moves_an_earlier_app_relay_listener(self, service):
        background_service._save(
            {
                "port": 24680,
                "key": "k",
                "listeners": {
                    "copilot-app-relay": {
                        "name": "copilot-app-relay",
                        "prefix": "/s3cret/",
                        "entrypoint": "ucode.copilot_app_relay:route",
                        "args": {
                            "workspace": STATE["workspace"],
                            "profile": "dev",
                            "provider_service": MPS,
                            "secret": "s3cret",
                        },
                    }
                },
            }
        )
        assert copilot_seat_relay.load_config().legacy_secret == "s3cret"

        assert copilot_seat_relay.configure(STATE, MPS) is None

        assert list(background_service.listeners()) == ["copilot-seat-relay"]
        assert copilot_seat_relay.legacy_secret() == "s3cret"
        assert background_service.port() == 24680

    def test_global_configure_skips_it(self, service, monkeypatch):
        from ucode import managed_files

        monkeypatch.setattr(managed_files, "_machine_wide_only", True)
        assert "--global" in copilot_seat_relay.configure(STATE, MPS)
        assert background_service.listeners() == {}

    def test_a_service_that_does_not_answer_is_reported(self, service, monkeypatch):
        monkeypatch.setattr(background_service, "wait_until_up", lambda name, **_: "other")
        problem = copilot_seat_relay.configure(STATE, MPS)
        assert problem is not None and "another program holds its port" in problem

    def test_remove_takes_the_listener_and_the_service_out(self, service):
        assert copilot_seat_relay.configure(STATE, MPS) is None
        assert copilot_seat_relay.remove()
        assert service.calls[-1] == ("remove",)
        assert copilot_seat_relay.load_config() is None
        assert not copilot_seat_relay.remove()

    def test_status_names_what_is_missing(self, service):
        assert copilot_seat_relay.status()[0] is False
        assert copilot_seat_relay.configure(STATE, MPS) is None
        serving, warnings, notes = copilot_seat_relay.status()
        assert serving and warnings == () and notes == ("Last relayed turn: none yet",)
        service.up = False
        serving, warnings, _ = copilot_seat_relay.status()
        assert not serving and "isn't running" in warnings[0]


class TestLaunchUrl:
    """`ug copilot` and VS Code's seat sessions send every Copilot API call to the shared relay."""

    def test_a_launch_with_no_relay_registers_it(self, service):
        url, refusal = copilot_seat_relay.launch_url(STATE, MPS)

        assert refusal is None
        assert url == f"http://127.0.0.1:{background_service.port()}/copilot-seat-relay"
        config = copilot_seat_relay.load_config()
        assert config is not None and config.provider_service == MPS
        assert config.workspace == STATE["workspace"]
        assert any(call[0] == "ensure" for call in service.calls)

    def test_refuses_with_the_reason_when_the_relay_cant_be_set_up(self, service, monkeypatch):
        monkeypatch.setattr(background_service, "wait_until_up", lambda name, **_: "other")

        url, refusal = copilot_seat_relay.launch_url(STATE, MPS)

        assert url is None
        assert "couldn't set up" in refusal and "another program holds its port" in refusal

    def test_refuses_a_session_for_another_provider(self, service):
        assert copilot_seat_relay.configure(STATE, MPS) is None

        url, refusal = copilot_seat_relay.launch_url(STATE, "main.ai.other_seats")

        assert url is None
        assert f"set up for {MPS} on {STATE['workspace']}" in refusal
        assert "ug configure --agents copilot --provider main.ai.other_seats" in refusal
        assert copilot_seat_relay.load_config().provider_service == MPS

    def test_refuses_a_session_on_another_workspace(self, service):
        assert copilot_seat_relay.configure(STATE, MPS) is None
        other = {**STATE, "workspace": "https://other.cloud.databricks.com"}

        url, refusal = copilot_seat_relay.launch_url(other, MPS)

        assert url is None and f"on {STATE['workspace']}" in refusal
        assert copilot_seat_relay.launch_url({**STATE, "workspace": STATE["workspace"] + "/"}, MPS)[
            0
        ]

    def test_the_running_relay_serves_the_session(self, service, capsys):
        assert copilot_seat_relay.configure(STATE, MPS) is None
        capsys.readouterr()
        url, refusal = copilot_seat_relay.launch_url(STATE, MPS)
        assert refusal is None
        assert url == f"http://127.0.0.1:{background_service.port()}/copilot-seat-relay"
        assert capsys.readouterr().out == ""

    def test_a_stopped_service_is_started_first(self, service):
        assert copilot_seat_relay.configure(STATE, MPS) is None
        service.up = False
        service.calls.clear()

        assert copilot_seat_relay.launch_url(STATE, MPS)[0] is not None
        assert service.calls == [("ensure", "background-service", False)]

    def test_refuses_when_the_service_does_not_come_up(self, service, monkeypatch):
        assert copilot_seat_relay.configure(STATE, MPS) is None
        service.up = False
        monkeypatch.setattr(background_service, "ensure", lambda *a, **k: None)

        url, refusal = copilot_seat_relay.launch_url(STATE, MPS)

        assert url is None and "isn't answering" in refusal and "ug status" in refusal

    def test_refuses_to_send_the_token_to_another_program(self, service, monkeypatch):
        assert copilot_seat_relay.configure(STATE, MPS) is None
        monkeypatch.setattr(background_service, "probe", lambda **_: ("other", frozenset()))

        url, refusal = copilot_seat_relay.launch_url(STATE, MPS)

        assert url is None and "Another program holds" in refusal
        assert "GitHub token" in refusal and "ug status" in refusal

    def test_warns_that_this_sessions_headers_are_not_sent(self, service, monkeypatch, capsys):
        monkeypatch.setenv("UG_HEADERS", "X-Team: data")
        assert copilot_seat_relay.configure(STATE, MPS) is None
        assert copilot_seat_relay.load_config().state["launch_headers"] == {"X-Team": "data"}
        monkeypatch.setenv("UG_HEADERS", "X-Team: other")
        capsys.readouterr()

        assert copilot_seat_relay.launch_url(STATE, MPS)[0] is not None
        assert "UG_HEADERS" in capsys.readouterr().out


def test_the_background_service_routes_every_call_and_github_mcp_to_the_relay(gateway, tmp_path):
    """The relay behind ug's real background-service router: every call below its base path reaches it,
    GitHub MCP below `/github-mcp/` included; nothing is served at the root; the router turns away
    another OS user before the relay sees anything."""
    from unittest import mock

    config = _config(gateway)
    port = _free_port()
    github = _Upstream()
    callers = {"allowed": True}

    def route(entry, chosen):
        server, _cache, _client = copilot_seat_relay.start(
            config,
            lambda force: DATABRICKS_TOKEN,
            chosen,
            headers={},
            request_headers_adder=None,
            status_file=tmp_path / "status.json",
            copilot_host=lambda authorization: COPILOT_HOST,
            direct_base_url=lambda host: github.base_url,
        )
        return server

    with mock.patch.object(background_service, "_start_route", route):
        host = background_service.start(
            [config.listener()], port, "k", caller_allowed=lambda peer, p: callers["allowed"]
        )
    threading.Thread(target=host.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    auth = {"Authorization": f"Bearer {GITHUB_TOKEN}"}
    try:
        with httpx.Client(trust_env=False) as client:
            assert client.get(f"{base}/copilot-seat-relay/models", headers=auth).status_code == 200
            assert (
                client.post(
                    f"{base}/copilot-seat-relay/github-mcp/readonly", headers=auth, content=b"{}"
                ).status_code
                == 200
            )
            assert (
                client.post(f"{base}/mcp/readonly", headers=auth, content=b"{}").status_code == 404
            )
            callers["allowed"] = False
            refused = client.post(
                f"{base}/copilot-seat-relay/responses", headers=auth, content=b"x" * 200_000
            )
    finally:
        host.shutdown()
        host.server_close()
        github.close()
    assert [request["path"] for request in gateway.requests] == ["/ai-gateway/v1/models"]
    assert [request["path"] for request in github.requests] == ["/mcp/readonly"]
    assert refused.status_code == 400
    assert "another user of this machine" in refused.json()["error"]["message"]
