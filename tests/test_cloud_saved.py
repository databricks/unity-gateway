"""Tests for in-Sandbox terminal bookmarks and their bound workspace client."""

from __future__ import annotations

import json
import sys
import threading
import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

from ucode import cloud_saved

_LINUX_ONLY = pytest.mark.skipif(sys.platform != "linux", reason="Requires Linux Sandbox /proc")


def test_bookmark_retry_backs_off_and_stops_after_its_budget():
    retry = cloud_saved.BookmarkRetry()
    now = 0.0
    for delay in (1, 2, 4, 8, 16, 32, 64, 128, 256, 300, 300, 300):
        assert retry.ready(now)
        retry.failed(now)
        assert retry.next_attempt == now + delay
        assert not retry.ready(now + delay - 0.01)
        now += delay
    assert not retry.ready(now + 1_000_000)


def _attempt(home, terminal, attempt):
    state = home / ".ug-cloud"
    state.mkdir(parents=True, exist_ok=True)
    (state / f"{terminal}.attempt").write_text(attempt)


def _proc_tree(monkeypatch, tmp_path, directory):
    proc = tmp_path / "proc"
    monkeypatch.setattr(cloud_saved, "_PROC", proc)
    for pid, children in ((100, "101"), (101, ""), (200, "")):
        root = proc / str(pid)
        (root / "fd").mkdir(parents=True)
        (root / "task" / str(pid)).mkdir(parents=True)
        (root / "task" / str(pid) / "children").write_text(children)
        parent = 100 if pid == 101 else 0
        (root / "stat").write_text(
            f"{pid} (codex) " + " ".join(["S", str(parent)] + ["0"] * 17 + ["123"])
        )
        (root / "cmdline").write_bytes(b"codex\0")
    return proc


def _rollout(path, session, directory, source="cli", **extra):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": session, "cwd": str(directory), "source": source, **extra},
            }
        )
    )


@pytest.mark.parametrize(
    ("agent", "resumed"),
    [
        ("claude", False),
        ("claude", True),
        pytest.param("codex", False, marks=_LINUX_ONLY),
        ("codex", True),
    ],
)
def test_start_and_exit_bookmarks(monkeypatch, tmp_path, agent, resumed):
    home = tmp_path / "home"
    key, terminal, attempt, native = (
        uuid.uuid4().hex,
        uuid.uuid4().hex,
        uuid.uuid4().hex,
        str(uuid.uuid4()),
    )
    _attempt(home, terminal, attempt)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    session = native if agent == "claude" or resumed else ""
    if not session:
        assert (
            cloud_saved.save(key, terminal, agent, "/src/app", "", "probe", attempt, 100, "123")
            is None
        )
        client.workspace.upload.assert_not_called()
        proc = _proc_tree(monkeypatch, tmp_path, "/src/app")
        rollout = home / "codex" / "sessions" / "2026" / "rollout-test.jsonl"
        _rollout(rollout, native, "/src/app")
        (proc / "101" / "fd" / "3").symlink_to(rollout)
    assert (
        cloud_saved.save(
            key,
            terminal,
            agent,
            "/src/app",
            session,
            "start" if session else "probe",
            attempt,
            100,
            "123",
        )
        == native
    )
    path, data = client.workspace.upload.call_args.args
    assert path == f"/Users/test@example.org/.ug-cloud-{key}/{terminal}.json"
    assert json.loads(data) == {
        "agent": agent,
        "directory": "/src/app",
        "session": native,
        "title": "",
    }
    if agent == "codex":
        index = home / "codex" / "session_index.jsonl"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text(json.dumps({"id": native, "thread_name": "Retry token=private"}))
    else:
        index = home / "claude" / "projects" / "app" / f"{native}.jsonl"
        index.parent.mkdir(parents=True)
        index.write_text(
            json.dumps({"type": "ai-title", "sessionId": native, "aiTitle": "Retry token=private"})
        )
    cloud_saved.save(key, terminal, agent, "/src/app", native, "exit", attempt, 100, "123")
    assert json.loads(client.workspace.upload.call_args.args[1]) == {
        "agent": agent,
        "directory": "/src/app",
        "session": native,
        "title": "Retry token=<redacted>",
    }
    client.workspace.upload.reset_mock()
    cloud_saved.save(key, terminal, agent, "/src/app", native, "exit", attempt, 100, "123")
    client.workspace.upload.assert_not_called()


@_LINUX_ONLY
def test_codex_session_requires_open_root_rollout_in_pane_tree(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    proc = _proc_tree(monkeypatch, tmp_path, "/src/app")
    sessions = home / "codex" / "sessions"
    root, other, child = (str(uuid.uuid4()) for _ in range(3))
    rootfile, otherfile, childfile = (sessions / f"rollout-{n}.jsonl" for n in range(3))
    directory = tmp_path / "project"
    directory.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(directory, target_is_directory=True)
    _rollout(rootfile, root, directory)
    _rollout(otherfile, other, directory)
    _rollout(
        childfile, child, directory, {"subagent": {"thread_spawn": {"parent_thread_id": root}}}
    )
    (proc / "200" / "fd" / "3").symlink_to(otherfile)
    (proc / "100" / "fd" / "3").symlink_to(otherfile)
    (proc / "100" / "cmdline").write_bytes(b"cat\0")
    assert cloud_saved.discover_codex_session(str(alias), 100, "123") is None
    (proc / "101" / "fd" / "3").symlink_to(rootfile)
    (proc / "101" / "fd" / "4").symlink_to(childfile)
    assert cloud_saved.discover_codex_session(str(alias), 100, "123") == root
    (proc / "101" / "fd" / "5").symlink_to(otherfile)
    assert cloud_saved.discover_codex_session(str(alias), 100, "123") is None
    assert cloud_saved.discover_codex_session(str(alias), 100, "old-pid") is None


@_LINUX_ONLY
def test_codex_discovery_rejects_recycled_descendant_pid(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    proc = _proc_tree(monkeypatch, tmp_path, str(tmp_path))
    rollout = home / "codex" / "sessions" / "rollout-test.jsonl"
    _rollout(rollout, str(uuid.uuid4()), tmp_path)
    (proc / "101" / "fd" / "3").symlink_to(rollout)

    def recycled(pid):
        if pid == 101:
            (proc / "101" / "stat").write_text(
                "101 (codex) " + " ".join(["S", "999"] + ["0"] * 17 + ["456"])
            )
        return True

    monkeypatch.setattr(cloud_saved, "_is_codex_process", recycled)
    assert cloud_saved.discover_codex_session(str(tmp_path), 100, "123") is None


def test_overlapping_attempts_serialize_and_preserve_title(monkeypatch, tmp_path):
    key, terminal, old, new = (uuid.uuid4().hex for _ in range(4))
    session = str(uuid.uuid4())
    _attempt(tmp_path, terminal, old)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cloud_saved, "_title", lambda *_: "A title " + "suffix " * 20)
    entered, release, second_entered = threading.Event(), threading.Event(), threading.Event()
    records = []
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"

    def upload(_path, data, **_kwargs):
        if not records:
            entered.set()
            assert release.wait(5)
        else:
            second_entered.set()
        records.append(json.loads(data))

    client.workspace.upload.side_effect = upload
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    errors = []

    def write(attempt, phase):
        try:
            cloud_saved.save(
                key, terminal, "claude", "/src/app", session, phase, attempt, 100, "123"
            )
        except Exception as exc:
            errors.append(exc)

    first = threading.Thread(target=write, args=(old, "exit"))
    second = threading.Thread(target=write, args=(new, "start"))
    first.start()
    try:
        assert entered.wait(5)
        _attempt(tmp_path, terminal, new)
        second.start()
        assert not second_entered.wait(0.2)
    finally:
        release.set()
        first.join(6)
        if second.ident:
            second.join(6)
    assert not first.is_alive() and not second.is_alive() and not errors
    assert len(records) == 2
    assert records[0]["title"].endswith("suffix")
    assert len(records[0]["title"]) > 64 and records[1]["title"] == records[0]["title"]
    write(old, "exit")
    assert len(records) == 2


def test_title_is_preserved_when_reopening_under_a_new_terminal(monkeypatch, tmp_path):
    key, first, second, attempt_a, attempt_b = (uuid.uuid4().hex for _ in range(5))
    session = str(uuid.uuid4())
    _attempt(tmp_path, first, attempt_a)
    _attempt(tmp_path, second, attempt_b)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cloud_saved, "_title", lambda *_: "Previously saved title")
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    cloud_saved.save(key, first, "codex", "/src/app", session, "exit", attempt_a, 100, "123")
    monkeypatch.setattr(cloud_saved, "_title", lambda *_: "")
    cloud_saved.save(key, second, "codex", "/src/app", session, "start", attempt_b, 100, "123")
    assert (
        json.loads(client.workspace.upload.call_args.args[1])["title"] == "Previously saved title"
    )


def test_missing_title_source_is_safe(monkeypatch, tmp_path):
    terminal, attempt = uuid.uuid4().hex, uuid.uuid4().hex
    _attempt(tmp_path, terminal, attempt)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "missing"))
    client = Mock()
    client.current_user.me.return_value.user_name = "test@example.org"
    monkeypatch.setattr(cloud_saved, "_workspace_client", lambda: client)
    session = str(uuid.uuid4())
    cloud_saved.save(
        uuid.uuid4().hex, terminal, "claude", "/src/app", session, "exit", attempt, 100, "123"
    )
    assert json.loads(client.workspace.upload.call_args.args[1])["title"] == ""


@pytest.mark.parametrize(
    "workspace_id", ["111", "bad-id", "", 111, "1b4e28ba-2fa1-11d2-883f-0016d3cca427"]
)
def test_bookmark_client_binds_saved_workspace_selector(monkeypatch, tmp_path, workspace_id):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".databrickscfg").write_text(
        "[DEFAULT]\nhost = https://test.cloud.databricks.com\ntoken = mounted-token\nworkspace_id = 999\n"
    )
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("DATABRICKS_WORKSPACE_ID", "888")
    monkeypatch.setattr(
        "ucode.state.load_state",
        lambda: {
            "workspace": "https://test.cloud.databricks.com",
            "profile": "DEFAULT",
            "use_pat": True,
            "workspace_id": workspace_id,
        },
    )
    monkeypatch.setattr("databricks.sdk.config.Config._resolve_host_metadata", lambda self: None)
    if workspace_id != "111":
        with pytest.raises(RuntimeError):
            cloud_saved._workspace_client()
    else:
        config = cloud_saved._workspace_client().config
        assert config.workspace_id == "111"
        assert config._custom_headers == {
            "X-Databricks-Org-Id": "111",
            "X-Databricks-Workspace-Id": "111",
        }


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
    monkeypatch.setenv("DATABRICKS_WORKSPACE_ID", "999")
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
    assert not config.workspace_id
    assert config._custom_headers == {}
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
