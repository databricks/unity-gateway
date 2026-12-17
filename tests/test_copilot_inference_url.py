"""GitHub Copilot's managed copilotInferenceUrl: pointing it at ug's seat relay and taking it out."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.background_service_fakes import fake_background_service
from ucode import background_service, copilot_seat_relay, managed_files
from ucode.agents.desktop import copilot_inference_url as inference

WS = "https://example.cloud.databricks.com"
STATE = {"workspace": WS, "profile": "dev"}
MPS = "copilot-seats"
ADMIN = {"telemetry": {"filePath": "/var/log/copilot.jsonl"}, "model": "auto"}


@pytest.fixture
def managed(tmp_path, monkeypatch):
    """GitHub Copilot's managed settings under ``tmp_path``, written through ug's real reconcile
    and revert with the privileged step faked, and ug's background service faked."""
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
    service = fake_background_service(monkeypatch)

    class Managed:
        def __init__(self):
            self.path = path
            self.writes = writes
            self.service = service

        def doc(self) -> dict:
            return json.loads(path.read_text())

        def seed(self, doc: dict) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(doc, indent=2) + "\n")

    return Managed()


def _setup(state: dict = STATE) -> str | None:
    return copilot_seat_relay.configure(state, MPS) or inference.configure()


def _relay_url() -> str:
    return f"http://127.0.0.1:{background_service.port()}/copilot-seat-relay"


def test_configure_adds_the_url_beside_the_admins_keys_and_revert_restores_them(managed):
    managed.seed(ADMIN)
    original = managed.path.read_text()

    assert _setup() is None

    assert managed.doc() == {**ADMIN, inference.URL_KEY: _relay_url()}
    assert background_service.port() in background_service.PORT_RANGE
    assert inference.status().active

    assert _setup() is None
    assert len(managed.writes) == 1

    assert inference.remove() == "removed"
    assert managed.path.read_text() == original


def test_configure_creates_the_file_and_revert_deletes_it(managed):
    assert _setup() is None
    assert list(managed.doc()) == [inference.URL_KEY]

    assert inference.remove() == "removed"
    assert not managed.path.exists()
    assert inference.remove() == "not set up"


def test_never_replaces_another_gateways_url(managed):
    managed.seed({inference.URL_KEY: "https://gateway.example.com/copilot"})

    problem = _setup()

    assert problem is not None and "another gateway" in problem
    assert managed.doc() == {inference.URL_KEY: "https://gateway.example.com/copilot"}


def test_leaves_an_admins_auth_provider_alone(managed):
    managed.seed({inference.AUTH_PROVIDER_KEY: {"path": "/usr/local/bin/token"}})

    problem = _setup()

    assert problem is not None and inference.AUTH_PROVIDER_KEY in problem
    assert managed.writes == []


def test_needs_the_seat_relay(managed):
    problem = inference.configure()
    assert problem is not None and "seat relay" in problem
    assert not managed.path.exists()


def test_moves_an_earlier_relays_url_to_the_seat_relay(managed):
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
                        "workspace": WS,
                        "profile": "dev",
                        "provider_service": MPS,
                        "secret": "s3cret",
                    },
                }
            },
        }
    )
    managed.seed({inference.URL_KEY: "http://127.0.0.1:24680/s3cret"})

    assert _setup() is None

    assert managed.doc() == {inference.URL_KEY: "http://127.0.0.1:24680/copilot-seat-relay"}


def test_a_new_port_moves_the_url(managed, monkeypatch):
    assert _setup() is None
    monkeypatch.setenv(background_service.PORT_ENV, "24680")

    assert _setup() is None

    assert managed.doc()[inference.URL_KEY] == "http://127.0.0.1:24680/copilot-seat-relay"


@pytest.mark.parametrize("skip", ["user", "env"])
def test_runs_that_write_no_machine_wide_settings_skip_it(managed, monkeypatch, skip):
    if skip == "user":
        monkeypatch.setattr(managed_files, "_config_scope", "user")
    else:
        monkeypatch.setenv(managed_files.SKIP_OS_SETTINGS_ENV, "1")

    problem = _setup()

    assert problem is not None and "--user" in problem
    # The CLI and VS Code still get the relay; only the app's machine-wide key is skipped.
    assert list(background_service.listeners()) == ["copilot-seat-relay"]
    assert not managed.path.exists()


def test_a_denied_write_tells_the_admin_what_to_set(managed, monkeypatch, capsys):
    def denied(target, text):
        raise PermissionError("administrator rights are required")

    monkeypatch.setattr(managed_files, "_privileged_replace", denied)

    problem = _setup()

    assert problem is not None
    out = " ".join(capsys.readouterr().out.split())
    assert f'"{inference.URL_KEY}": "{_relay_url()}"' in out
    assert "managed-settings.json" in out


def test_remove_fails_while_the_url_still_names_the_relay(managed, monkeypatch):
    assert _setup() is None

    def denied(target, text=None):
        raise PermissionError("denied")

    monkeypatch.setattr(managed_files, "_privileged_replace", denied)
    monkeypatch.setattr(managed_files, "_privileged_remove", denied)

    assert inference.remove().startswith("failed")


def test_status_names_what_is_missing_and_the_cross_client_effect(managed):
    assert _setup() is None
    status = inference.status()
    assert status.active
    assert "machine-wide" in status.notes[0] and "Copilot CLI and VS Code" in status.notes[0]
    assert status.notes[-1] == "Last relayed turn: none yet"

    managed.service.up = False
    status = inference.status()
    assert not status.active
    assert any("isn't running" in warning for warning in status.warnings)

    managed.service.up = True
    managed.seed({})
    status = inference.status()
    assert not status.active
    assert any("go to GitHub directly" in warning for warning in status.warnings)


def test_status_shows_the_last_relayed_turn(managed):
    assert _setup() is None
    copilot_seat_relay.status_path().write_text(
        json.dumps({"last_turn": {"time": "2026-12-11T17:00:00+00:00", "status": 200}})
    )

    assert inference.status().notes[-1] == "Last relayed turn: 2026-12-11T17:00:00+00:00 (200)"


def test_a_session_refuses_a_managed_url_on_another_port(managed):
    assert _setup() is None
    managed.seed({inference.URL_KEY: "http://127.0.0.1:24681/copilot-seat-relay"})

    url, refusal = copilot_seat_relay.launch_url(STATE, MPS)

    assert url is None and refusal is not None and "24681" in refusal
