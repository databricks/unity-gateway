"""Pointing GitHub Copilot's managed copilotInferenceUrl at ug's relay, and taking it out again."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ucode import copilot_app_relay, login_service, managed_files
from ucode.agents.desktop import copilot_app_inference as inference

WS = "https://example.cloud.databricks.com"
STATE = {"workspace": WS, "profile": "dev"}
MPS = "copilot-seats"
ADMIN = {"telemetry": {"filePath": "/var/log/copilot.jsonl"}, "model": "auto"}


@pytest.fixture
def managed(tmp_path, monkeypatch):
    """GitHub Copilot's managed settings under ``tmp_path``, written through ug's real reconcile
    and revert with the privileged step faked; ``services`` records the login service calls."""
    path = inference.copilot_managed_settings_path()
    writes: list[str] = []

    def replace(target: Path, text: str) -> None:
        assert target == path
        writes.append(text)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    monkeypatch.setattr(managed_files, "current_os", lambda: managed_files.OS.LINUX)
    monkeypatch.setattr(managed_files, "managed_files_supported", lambda: True)
    monkeypatch.setattr(managed_files, "_privileged_replace", replace)
    monkeypatch.setattr(managed_files, "_privileged_remove", lambda target: target.unlink())
    monkeypatch.setattr(managed_files, "_print_managed_write_permission", lambda display: None)
    managed_files.request_explicit_managed_writes("ug configure")
    services: list[tuple] = []
    running = {"up": False, "state": "ours"}

    def ensure(service, argv, *, restart=False, env=None):
        assert service is login_service.SERVICE
        services.append(("ensure", argv[1], restart))
        running["up"] = True

    def remove(service):
        if service is login_service.SERVICE:
            services.append(("remove",))
            running["up"] = False
        return True

    def probe(**_):
        if not running["up"]:
            return "down", frozenset()
        return running["state"], frozenset(login_service.listeners())

    monkeypatch.setattr(login_service, "ensure", ensure)
    monkeypatch.setattr(login_service, "remove", remove)
    monkeypatch.setattr(login_service, "installed", lambda service: running["up"])
    monkeypatch.setattr(login_service, "ug_argv", lambda sub: ["/opt/ug/bin/ug", *sub])
    monkeypatch.setattr(login_service, "probe", probe)
    monkeypatch.setattr(login_service.time, "sleep", lambda seconds: None)
    monkeypatch.delenv(login_service.PORT_ENV, raising=False)

    class Managed:
        def __init__(self):
            self.path = path
            self.writes = writes
            self.services = services
            self.running = running

        def doc(self) -> dict:
            return json.loads(path.read_text())

        def seed(self, doc: dict) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(doc, indent=2) + "\n")

    return Managed()


def test_configure_adds_the_url_beside_the_admins_keys_and_revert_restores_them(managed):
    managed.seed(ADMIN)
    original = managed.path.read_text()

    assert inference.configure(STATE, MPS) is None

    config = copilot_app_relay.load_config()
    assert config is not None
    url = copilot_app_relay.inference_url(config)
    assert url == f"http://127.0.0.1:{login_service.port()}/{config.secret}"
    assert login_service.port() in login_service.PORT_RANGE
    assert managed.doc() == {**ADMIN, inference.URL_KEY: url}
    assert managed.services == [("ensure", "login-service", True)]
    assert inference.status(MPS).active

    assert inference.configure(STATE, MPS) is None
    assert len(managed.writes) == 1
    assert managed.services[-1] == ("ensure", "login-service", False)

    assert inference.remove() == "removed"
    assert managed.path.read_text() == original
    assert managed.services[-1] == ("remove",)
    assert copilot_app_relay.load_config() is None


def test_configure_creates_the_file_and_revert_deletes_it(managed):
    assert inference.configure(STATE, MPS) is None
    assert list(managed.doc()) == [inference.URL_KEY]

    assert inference.remove() == "removed"
    assert not managed.path.exists()


def test_never_replaces_another_gateways_url(managed):
    managed.seed({inference.URL_KEY: "https://gateway.example.com/copilot"})

    problem = inference.configure(STATE, MPS)

    assert problem is not None and "another gateway" in problem
    assert managed.doc() == {inference.URL_KEY: "https://gateway.example.com/copilot"}
    assert managed.services == []


def test_leaves_an_admins_auth_provider_alone(managed):
    managed.seed({inference.AUTH_PROVIDER_KEY: {"path": "/usr/local/bin/token"}})

    problem = inference.configure(STATE, MPS)

    assert problem is not None and inference.AUTH_PROVIDER_KEY in problem
    assert managed.writes == []


def test_writes_no_url_while_the_relay_is_down(managed, monkeypatch):
    monkeypatch.setattr(login_service, "wait_until_up", lambda name, **_: "down")

    problem = inference.configure(STATE, MPS)

    assert problem is not None and "didn't answer" in problem
    assert not managed.path.exists()


def test_refuses_a_port_another_program_holds(managed, monkeypatch):
    monkeypatch.setattr(login_service, "probe", lambda **_: ("other", frozenset()))
    monkeypatch.setenv(login_service.PORT_ENV, "24680")

    problem = inference.configure(STATE, MPS)

    assert problem is not None and "127.0.0.1:24680" in problem
    assert login_service.PORT_ENV in problem
    assert managed.services == [] and not managed.path.exists()


def test_a_new_port_moves_the_url_and_keeps_the_secret(managed, monkeypatch):
    assert inference.configure(STATE, MPS) is None
    first = copilot_app_relay.load_config()
    monkeypatch.setenv(login_service.PORT_ENV, "24680")

    assert inference.configure(STATE, MPS) is None

    moved = copilot_app_relay.load_config()
    assert moved is not None and first is not None
    assert moved.secret == first.secret
    assert managed.doc()[inference.URL_KEY] == f"http://127.0.0.1:24680/{first.secret}"
    assert managed.services[-1] == ("ensure", "login-service", True)


def test_a_failed_port_move_puts_the_service_back_where_the_url_points(managed, monkeypatch):
    assert inference.configure(STATE, MPS) is None
    first_port = login_service.port()
    first_url = managed.doc()[inference.URL_KEY]
    monkeypatch.setenv(login_service.PORT_ENV, "24680")

    def denied(target, text):
        raise PermissionError("denied")

    monkeypatch.setattr(managed_files, "_privileged_replace", denied)

    assert inference.configure(STATE, MPS) is not None

    assert login_service.port() == first_port
    assert managed.doc()[inference.URL_KEY] == first_url
    # The URL ug wrote for the old port is still ug's, so a later configure isn't refused.
    monkeypatch.setattr(managed_files, "_privileged_replace", lambda t, text: t.write_text(text))
    assert inference.configure(STATE, MPS) is None
    assert managed.doc()[inference.URL_KEY].startswith("http://127.0.0.1:24680/")


def test_a_saved_port_survives_a_configure_without_the_setting(managed, monkeypatch):
    monkeypatch.setenv(login_service.PORT_ENV, "24680")
    assert inference.configure(STATE, MPS) is None
    monkeypatch.delenv(login_service.PORT_ENV)

    assert inference.configure(STATE, MPS) is None

    assert managed.doc()[inference.URL_KEY].startswith("http://127.0.0.1:24680/")


def test_the_relay_gets_the_configuring_state_and_shell_settings(managed, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.com:8080")
    state = {**STATE, "use_pat": True, "copilot_http_headers": {"X-Team": "data"}}

    assert inference.configure(state, MPS) is None

    config = copilot_app_relay.load_config()
    assert config is not None
    assert config.state == {"use_pat": True, "copilot_http_headers": {"X-Team": "data"}}
    env = login_service._load()["env"]
    assert env["HTTPS_PROXY"] == "http://proxy.example.com:8080"


def test_status_warns_about_a_service_from_an_earlier_ug(managed):
    assert inference.configure(STATE, MPS) is None
    managed.running["state"] = "stale"

    status = inference.status(MPS)

    assert status.active
    assert any("earlier ug" in warning for warning in status.warnings)


@pytest.mark.parametrize("scope", ["bare", "global", "user"])
def test_configure_scopes(managed, monkeypatch, scope):
    if scope == "global":
        monkeypatch.setattr(managed_files, "_machine_wide_only", True)
    if scope == "user":
        monkeypatch.setattr(managed_files, "_config_scope", "user")

    problem = inference.configure(STATE, MPS)

    if scope == "bare":
        assert problem is None and inference.URL_KEY in managed.doc()
        return
    # The relay runs per user, and --user writes no machine-wide settings.
    assert problem is not None
    assert ("--global" if scope == "global" else "--user") in problem
    assert managed.services == [] and not managed.path.exists()


def test_skip_os_settings_skips_it(managed, monkeypatch):
    monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")

    assert inference.configure(STATE, MPS) is not None
    assert not managed.path.exists()


def test_a_denied_write_tells_the_admin_what_to_set(managed, monkeypatch, capsys):
    def denied(target, text):
        raise PermissionError("administrator rights are required")

    monkeypatch.setattr(managed_files, "_privileged_replace", denied)

    problem = inference.configure(STATE, MPS)

    config = copilot_app_relay.load_config()
    assert problem is not None and config is not None
    out = " ".join(capsys.readouterr().out.split())
    assert f'"{inference.URL_KEY}": "{copilot_app_relay.inference_url(config)}"' in out
    assert "managed-settings.json" in out


def test_revert_keeps_the_relay_while_the_url_still_points_at_it(managed, monkeypatch):
    assert inference.configure(STATE, MPS) is None

    def denied(target, text=None):
        raise PermissionError("denied")

    monkeypatch.setattr(managed_files, "_privileged_replace", denied)
    monkeypatch.setattr(managed_files, "_privileged_remove", denied)

    result = inference.remove()

    assert result.startswith("failed")
    assert ("remove",) not in managed.services
    assert copilot_app_relay.load_config() is not None


def test_revert_without_a_setup_is_a_no_op(managed):
    assert inference.remove() == "not set up"
    assert managed.services == []


def test_status_names_what_is_missing(managed, monkeypatch):
    assert inference.configure(STATE, MPS) is None
    managed.running["up"] = False
    status = inference.status(MPS)
    assert not status.active
    assert any("isn't running" in warning and "fail" in warning for warning in status.warnings)
    assert status.notes[-1] == "Last relayed turn: none yet"
    assert "machine-wide" in status.notes[0] and "Copilot CLI and VS Code" in status.notes[0]

    managed.running["up"] = True
    managed.seed({})
    status = inference.status(MPS)
    assert not status.active
    assert any("go to GitHub directly" in warning for warning in status.warnings)

    monkeypatch.setattr(login_service, "probe", lambda **_: ("other", frozenset()))
    assert any("Another program holds" in w for w in inference.status(MPS).warnings)

    assert not inference.status("another-service").active


def test_status_shows_the_last_relayed_turn(managed):
    assert inference.configure(STATE, MPS) is None
    copilot_app_relay.status_path().write_text(
        json.dumps({"last_turn": {"time": "2026-12-11T17:00:00+00:00", "status": 200}})
    )

    assert inference.status(MPS).notes[-1] == "Last relayed turn: 2026-12-11T17:00:00+00:00 (200)"


class TestLaunchCheck:
    """`ug copilot` and VS Code's seat sessions: the device URL outranks their own relay for
    built-in inference."""

    def test_no_managed_url_is_fine(self, managed):
        assert inference.check_launch(WS, MPS) is None

    def test_ugs_running_relay_is_fine(self, managed, capsys):
        assert inference.configure(STATE, MPS) is None
        capsys.readouterr()
        assert inference.check_launch(WS, MPS) is None
        assert capsys.readouterr().out == ""

    def test_a_stopped_service_is_started_first(self, managed):
        assert inference.configure(STATE, MPS) is None
        managed.running["up"] = False
        managed.services.clear()

        assert inference.check_launch(WS, MPS) is None
        assert managed.services == [("ensure", "login-service", False)]

    def test_refuses_when_the_service_does_not_come_up(self, managed, monkeypatch):
        assert inference.configure(STATE, MPS) is None
        managed.running["up"] = False
        monkeypatch.setattr(login_service, "ensure", lambda *a, **k: None)

        refusal = inference.check_launch(WS, MPS)

        assert refusal is not None and "isn't answering" in refusal and "ug status" in refusal

    def test_refuses_to_send_the_token_to_another_program(self, managed, monkeypatch):
        assert inference.configure(STATE, MPS) is None
        monkeypatch.setattr(login_service, "probe", lambda **_: ("other", frozenset()))

        refusal = inference.check_launch(WS, MPS)

        assert refusal is not None and "Another program holds" in refusal
        assert "GitHub token" in refusal and "ug status" in refusal

    def test_warns_when_the_relay_serves_another_service(self, managed, capsys):
        assert inference.configure(STATE, MPS) is None
        capsys.readouterr()

        assert inference.check_launch(WS, "other-seats") is None
        out = " ".join(capsys.readouterr().out.split())
        assert f"go through {MPS}" in out and "not other-seats" in out

    def test_warns_about_another_gateway(self, managed, capsys):
        managed.seed({inference.URL_KEY: "https://gateway.example.com/copilot/s3cret"})

        assert inference.check_launch(WS, MPS) is None
        out = " ".join(capsys.readouterr().out.split())
        assert "gateway.example.com" in out and "s3cret" not in out


def test_launch_refuses_a_url_on_another_port_than_the_service(managed):
    assert inference.configure(STATE, MPS) is None
    login_service._save({**login_service._load(), "port": 24681})

    refusal = inference.check_launch(WS, MPS)

    assert refusal is not None and "ug configure --agents copilot" in refusal
