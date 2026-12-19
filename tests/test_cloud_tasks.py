"""Sandbox worker tests. A local stand-in for the Workspace API never contacts a workspace."""

import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path
from unittest.mock import Mock

import pytest

from ucode import cloud_tasks
from ucode.cloud_terminal import tmux_argv


def _request():
    task = f"task-{uuid.uuid4().hex}"
    return {
        "task": task,
        "agent": "claude",
        "sandbox": "ug-cloud-" + task,
        "created": "2026-12-19T01:00:00Z",
        "empty_project": True,
        "argv": [sys.executable, "-c", "print('answer')"],
    }


def _start(tmp_path, monkeypatch, request):
    client = Mock()
    client.current_user.me.return_value.user_name = "me@example.org"
    monkeypatch.setattr(cloud_tasks.cloud_saved, "_workspace_client", lambda: client)
    monkeypatch.setattr(cloud_tasks.time, "sleep", lambda _: None)
    (tmp_path / "request.json").write_text(json.dumps(request))
    client.api_client.do.return_value = {
        "name": "sandboxes/" + request["sandbox"],
        "create_time": request["created"],
        "spec": {"storage": {"persistence_enabled": False}},
    }
    return client


@pytest.mark.parametrize("code", [0, 7])
def test_result_is_saved_before_self_delete(tmp_path, monkeypatch, code):
    request = _request()
    request["argv"][-1] = (
        f"import sys; print('private', file=sys.stderr); print('answer'); sys.exit({code})"
    )
    client = _start(tmp_path, monkeypatch, request)
    cloud_tasks._worker(tmp_path)
    events = client.mock_calls
    writes = [c for c in events if c[0] == "workspace.upload"]
    assert [json.loads(c.args[1])["state"] for c in writes] == [
        "running",
        "failed" if code else "completed",
    ]
    result = json.loads(writes[-1].args[1])
    assert result["output"] == "answer" + os.linesep and result["exit_code"] == code
    assert "private" not in str(writes)
    assert events[-1].args == ("DELETE", "/api/2.0/sandboxes/" + request["sandbox"])
    assert not (tmp_path / "request.json").exists()


@pytest.mark.parametrize(
    "change", ["reused", "different_generation", "persistent", "different_id", "upload_failure"]
)
def test_do_not_delete_unowned_or_unsaved_task(tmp_path, monkeypatch, change):
    request = _request()
    if change == "reused":
        request["created"] = ""
    if change == "different_id":
        request["sandbox"] = "other"
    client = _start(tmp_path, monkeypatch, request)
    row = client.api_client.do.return_value
    if change == "different_generation":
        row["create_time"] = "later"
    if change == "persistent":
        row["spec"]["storage"]["persistence_enabled"] = True
    if change == "upload_failure":
        client.workspace.upload.side_effect = [None, *([OSError("offline")] * 4)]
    cloud_tasks._worker(tmp_path)
    assert not any(c.args[0] == "DELETE" for c in client.api_client.do.call_args_list)
    if change == "upload_failure":
        assert json.loads((tmp_path / "result.json").read_text())["output"] == "answer" + os.linesep


@pytest.mark.parametrize("extra", [0, 1])
def test_worker_caps_output_and_redacts_tokens(extra):
    prefix = "token=private123 "
    size = cloud_tasks.MAX_OUTPUT - len(prefix) + extra
    result = cloud_tasks._execute(
        [sys.executable, "-c", f"print({prefix!r} + 'x' * {size}, end='')"]
    )
    assert result["truncated"] is bool(extra)
    assert result["output"] == "token=<redacted> " + "x" * (size - extra)


def test_worker_caps_saved_utf8_after_redaction(monkeypatch):
    monkeypatch.setattr(cloud_tasks, "MAX_OUTPUT", 18)
    result = cloud_tasks._execute(
        [sys.executable, "-c", "import sys; sys.stdout.buffer.write('token=x 訂'.encode())"]
    )
    assert result["truncated"]
    assert result["output"] == "token=<redacted> "


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_tmux_worker_returns_before_completion(tmp_path, monkeypatch, capsys):
    """Only the storage adapter is replaced. Exercise real tmux and agent subprocesses."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_TMPDIR", raising=False)
    monkeypatch.chdir(tmp_path)
    request = _request()
    request["created"] = ""
    request["argv"] = [
        sys.executable,
        "-c",
        """
from pathlib import Path
import time
for _ in range(200):
    if Path('release').exists():
        print('Finished after the client left')
        break
    time.sleep(0.05)
else:
    raise SystemExit(3)
""",
    ]
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from ucode import cloud_tasks
def upload(path, data, **kwargs):
    Path('next').write_bytes(data)
    Path('next').replace('workspace')
cloud_tasks.cloud_saved._workspace_client = lambda: SimpleNamespace(
    workspace=SimpleNamespace(mkdirs=lambda root: None,upload=upload),
    current_user=SimpleNamespace(me=lambda: SimpleNamespace(user_name='test@example.org')))
sys.exit(cloud_tasks.main())
"""
    monkeypatch.setattr(
        cloud_tasks,
        "_worker_argv",
        lambda path: [sys.executable, "-I", "-c", script, "work", str(path)],
    )
    try:
        cloud_tasks._submit(request)
        assert capsys.readouterr().out.strip() == request["task"]
        assert json.loads(Path("workspace").read_text())["state"] == "running"
        Path("release").touch()
        for _ in range(100):
            record = json.loads(Path("workspace").read_text())
            if record["state"] != "running":
                break
            time.sleep(0.05)
        assert record["output"].strip() == "Finished after the client left"
    finally:
        cloud_tasks.run([*tmux_argv(request["task"]), "kill-server"], capture_output=True)


@pytest.mark.parametrize(("fresh", "empty"), [(True, True), (True, False), (False, True)])
def test_codex_git_check_only_skipped_for_empty_fresh_project(tmp_path, monkeypatch, fresh, empty):
    request = _request()
    request.update(agent="codex", empty_project=fresh, created="", argv=["codex", "exec", "prompt"])
    _start(tmp_path, monkeypatch, request)
    project = tmp_path / "project"
    project.mkdir()
    if not empty:
        (project / "README").touch()
    monkeypatch.chdir(project)
    execute = Mock(return_value={"state": "completed", "exit_code": 0, "output": "answer"})
    monkeypatch.setattr(cloud_tasks, "_execute", execute)
    cloud_tasks._worker(tmp_path)
    assert ("--skip-git-repo-check" in execute.call_args.args[0]) == (fresh and empty)
