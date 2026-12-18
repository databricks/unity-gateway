"""Tests for ucode.cloud_saved: the in-Sandbox bookmark hook and its workspace client."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ucode import cloud_saved


def _ok(stdout: str = "", returncode: int = 0, stderr: str = ""):
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_bookmark_hooks_are_scoped_to_a_persistent_cloud_terminal(monkeypatch):
    config = {"hooks": {"Stop": [{"hooks": [{"command": "existing"}]}]}}
    monkeypatch.delenv(cloud_saved.RECORD_ENV, raising=False)
    cloud_saved.add_codex_hooks(config)
    assert list(config["hooks"]) == ["Stop"] and len(config["hooks"]["Stop"]) == 1
    marker = uuid.uuid4().hex + "/" + uuid.uuid4().hex
    monkeypatch.setenv(cloud_saved.RECORD_ENV, marker)
    config["features.hooks"] = False
    cloud_saved.add_codex_hooks(config)
    assert config["features.hooks"] is True
    assert os.environ[cloud_saved.RECORD_ENV] == "hook:" + marker
    assert not cloud_saved.hooks()  # A nested ug inherits no launch marker.
    assert config["hooks"]["Stop"][0]["hooks"][0]["command"] == "existing"
    for event in ("Stop", "UserPromptSubmit"):
        command = config["hooks"][event][-1]["hooks"][0]["command"]
        assert shlex.split(command) == [sys.executable, "-I", "-m", "ucode.cloud_saved"]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_bookmark_only_saves_exact_session_metadata(monkeypatch, tmp_path, agent):
    key, terminal, session = uuid.uuid4().hex, uuid.uuid4().hex, str(uuid.uuid4())
    monkeypatch.setenv(cloud_saved.RECORD_ENV, f"hook:{key}/{terminal}")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    metadata = json.dumps([agent, "/src/app", None]).encode().hex()
    pane = Mock(return_value=_ok(metadata + ":\n"))
    monkeypatch.setattr(cloud_saved, "run", pane)
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    payload = {
        "session_id": session,
        "prompt": "private prompt",
        "hook_event_name": "UserPromptSubmit",
    }
    cloud_saved._save(payload | {"agent_id": "child"})
    client.workspace.upload.assert_not_called()
    cloud_saved._save(payload)
    path, data = client.workspace.upload.call_args.args
    assert path == f"/Users/test@example.org/.ug-cloud-{key}/{terminal}.json"
    record = {"session": session, "agent": agent, "directory": "/src/app", "title": ""}
    assert json.loads(data) == record
    pane.return_value = _ok(f"{metadata}:{hashlib.sha256(data).hexdigest()}\n")
    sleep = Mock()
    monkeypatch.setattr(cloud_saved.time, "sleep", sleep)
    cloud_saved._save(payload | {"hook_event_name": "Stop"})
    sleep.assert_not_called()
    assert client.workspace.upload.call_count == 1
    title = "Retry policy token=private"
    if agent == "claude":
        index = tmp_path / "projects" / "app" / f"{session}.jsonl"
        index.parent.mkdir(parents=True)
        rows = [
            {"type": "ai-title", "aiTitle": title, "sessionId": session},
            {"type": "user", "message": "private prompt", "sessionId": session},
        ]
    else:
        index = tmp_path / "session_index.jsonl"
        rows = [
            {"id": session, "thread_name": title},
            {"id": str(uuid.uuid4()), "thread_name": "Other task"},
        ]
    index.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    cloud_saved._save(payload | {"hook_event_name": "Stop"})
    _, updated = client.workspace.upload.call_args.args
    assert json.loads(updated) == record | {"title": "Retry policy token=<redacted>"}
    digest = hashlib.sha256(updated).hexdigest()
    pane.return_value = _ok(f"{metadata}:{digest}\n")
    client.workspace.upload.reset_mock()
    cloud_saved._save(payload)
    client.workspace.upload.assert_not_called()


def test_bookmark_failure_cannot_leak_hook_input_or_credentials(monkeypatch, capsys):
    import io

    monkeypatch.setattr(sys, "stdin", io.StringIO('{"prompt":"private prompt"}'))
    monkeypatch.setattr(cloud_saved, "_save", Mock(side_effect=RuntimeError("private token")))
    cloud_saved.main()
    out, err = capsys.readouterr()
    assert out == "" and "could not save" in err and "private" not in err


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


def test_a_title_missing_from_the_index_keeps_the_last_saved_one(monkeypatch, tmp_path):
    key, terminal, session = uuid.uuid4().hex, uuid.uuid4().hex, str(uuid.uuid4())
    monkeypatch.setenv(cloud_saved.RECORD_ENV, f"hook:{key}/{terminal}")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    metadata = json.dumps(["codex", "/src/app", None]).encode().hex()
    pane = Mock(return_value=_ok(f"{metadata}:olddigest:Retry policy\n"))
    monkeypatch.setattr(cloud_saved, "run", pane)
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    cloud_saved._save({"session_id": session, "hook_event_name": "UserPromptSubmit"})
    _, data = client.workspace.upload.call_args.args
    assert json.loads(data)["title"] == "Retry policy"
