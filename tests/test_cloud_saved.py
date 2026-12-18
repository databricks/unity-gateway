"""Tests for in-Sandbox terminal bookmarks and their bound workspace client."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from ucode import cloud_saved


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("resumed", [False, True])
def test_start_and_exit_bookmarks(monkeypatch, tmp_path, agent, resumed):
    home = tmp_path / "home"
    state = home / ".ug-cloud"
    state.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    key, terminal, native = uuid.uuid4().hex, uuid.uuid4().hex, str(uuid.uuid4())
    session = native if agent == "claude" or resumed else ""
    started = state / f"{terminal}.started"
    started.touch()
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    cloud_saved.save(key, terminal, agent, "/src/app", session, "start")
    path, data = client.workspace.upload.call_args.args
    assert path == f"/Users/test@example.org/.ug-cloud-{key}/{terminal}.json"
    assert json.loads(data) == {
        "agent": agent,
        "directory": "/src/app",
        "session": session or None,
        "title": "",
    }
    if agent == "codex":
        index = home / "codex" / "session_index.jsonl"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text(json.dumps({"id": native, "thread_name": "Retry token=private"}))
        if not resumed:
            rollout = home / "codex" / "sessions" / "2026" / "rollout-test.jsonl"
            rollout.parent.mkdir(parents=True)
            rollout.write_text(
                json.dumps(
                    {
                        "timestamp": datetime.now(UTC).isoformat(),
                        "type": "session_meta",
                        "payload": {"id": native, "cwd": "/src/app"},
                    }
                )
            )
    else:
        index = home / "claude" / "projects" / "app" / f"{native}.jsonl"
        index.parent.mkdir(parents=True)
        index.write_text(
            json.dumps({"type": "ai-title", "sessionId": native, "aiTitle": "Retry token=private"})
        )
    cloud_saved.save(key, terminal, agent, "/src/app", session, "exit")
    assert json.loads(client.workspace.upload.call_args.args[1]) == {
        "agent": agent,
        "directory": "/src/app",
        "session": native,
        "title": "Retry token=<redacted>",
    }
    client.workspace.upload.reset_mock()
    cloud_saved.save(key, terminal, agent, "/src/app", session, "exit")
    client.workspace.upload.assert_not_called()


def test_ambiguous_fresh_codex_rollouts_do_not_select_a_session(monkeypatch, tmp_path):
    state = tmp_path / ".ug-cloud"
    state.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    key, terminal = uuid.uuid4().hex, uuid.uuid4().hex
    (state / f"{terminal}.started").touch()
    rollouts = tmp_path / "codex" / "sessions" / "2026"
    rollouts.mkdir(parents=True)
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    first = str(uuid.uuid4())
    for n, session in enumerate((first, str(uuid.uuid4()))):
        (rollouts / f"rollout-{n}.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "type": "session_meta",
                    "payload": {"id": session, "cwd": "/src/app"},
                }
            )
        )
        cloud_saved.save(key, terminal, "codex", "/src/app", "", "exit")
        record = json.loads(client.workspace.upload.call_args.args[1])
        assert record == {
            "agent": "codex",
            "directory": "/src/app",
            "session": first if n == 0 else None,
            "title": "",
        }


def test_missing_title_source_is_safe(monkeypatch, tmp_path):
    (tmp_path / ".ug-cloud").mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "missing"))
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    session = str(uuid.uuid4())
    cloud_saved.save(uuid.uuid4().hex, uuid.uuid4().hex, "claude", "/src/app", session, "exit")
    assert json.loads(client.workspace.upload.call_args.args[1])["title"] == ""


def test_bookmark_client_uses_the_mounted_credential_not_the_ambient_environment(
    monkeypatch, tmp_path
):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".databrickscfg").write_text(
        "[DEFAULT]\nhost = https://test.cloud.databricks.com\ntoken = mounted-token\n"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("DATABRICKS_HOST", "https://other.cloud.databricks.com")
    monkeypatch.setenv("DATABRICKS_TOKEN", "ambient-token")
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "other")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "elsewhere.cfg"))
    monkeypatch.setenv("DATABRICKS_CLIENT_ID", "ambient-client")
    monkeypatch.setattr(
        "ucode.state.load_state",
        lambda: {
            "workspace": "https://test.cloud.databricks.com/",
            "profile": "DEFAULT",
            "use_pat": True,
        },
    )
    # The SDK would look the host up over the network to learn its cloud.
    monkeypatch.setattr("databricks.sdk.config.Config._resolve_host_metadata", lambda self: None)
    config = cloud_saved._workspace_client().config
    assert config.host == "https://test.cloud.databricks.com"
    assert config.token == "mounted-token"
    # A credential for a different workspace than the Sandbox was validated for is refused.
    monkeypatch.setattr(
        "ucode.state.load_state",
        lambda: {
            "workspace": "https://x.cloud.databricks.com",
            "profile": "DEFAULT",
            "use_pat": True,
        },
    )
    with pytest.raises(RuntimeError):
        cloud_saved._workspace_client()
