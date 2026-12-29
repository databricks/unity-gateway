"""Native hook approval over real pipes to a misbehaving stand-in app-server process.

`tests/test_codex_desktop_routing.py` covers approval decisions with an in-process client. These
tests run `_native_client` itself against `fixtures/codex_app_server_fake.py`, so JSON-RPC framing,
response limits, the response wait and process cleanup are exercised end to end.
"""

import json
import queue
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from ucode.agents import codex
from ucode.agents.desktop import codex_hook_approval as approval
from ucode.os_compatibility import subprocess_cross_os

FAKE_APP_SERVER = Path(__file__).parent / "fixtures" / "codex_app_server_fake.py"
POSIX = sys.platform != "win32"
UNSUPPORTED = "Native Codex does not support this hook approval request"
# Bounds the real waits so failure paths finish in about a second; the requested values are
# asserted separately.
WAIT_CAP_SECONDS = 1
# A loaded CI runner can take seconds to start Python, so the capped wait starts only once the
# fake has logged ug's first request and installed its signal handling.
FAKE_STARTUP_DEADLINE_SECONDS = 30
MATCHER = "spawn_agent"
UG_COMMAND = "ug-hook route"


def _hook(path, key, command, digest):
    return {
        "source": "user",
        "sourcePath": str(path),
        "eventName": "preToolUse",
        "handlerType": "command",
        "matcher": MATCHER,
        "command": command,
        "enabled": True,
        "isManaged": False,
        "key": key,
        "currentHash": digest,
    }


@pytest.fixture
def home(tmp_path):
    home = tmp_path / ".codex"
    home.mkdir()
    path = home / "hooks.json"
    inventory = [
        _hook(path, "foreign", "echo other", "foreign-digest"),
        _hook(path, "ug", UG_COMMAND, "ug-digest"),
    ]
    (home / "inventory.json").write_text(json.dumps(inventory))
    return home


@pytest.fixture
def app_server(monkeypatch, home):
    """Start the stand-in instead of Codex and keep each real process for cleanup checks."""
    started = []
    real_popen = subprocess_cross_os.popen

    def serve(mode, exit_before_first_write=False, native_cli=None):
        def popen(args, **kwargs):
            binary = str(native_cli) if native_cli is not None else codex.SPEC["binary"]
            assert args == [binary, "app-server", "--stdio"]
            assert kwargs["cwd"] == home
            process = real_popen([sys.executable, str(FAKE_APP_SERVER), mode], **kwargs)
            if exit_before_first_write:
                process.wait(timeout=FAKE_STARTUP_DEADLINE_SECONDS)
            real_wait = process.wait

            def wait(timeout=None):
                capped = WAIT_CAP_SECONDS if timeout is None else min(timeout, WAIT_CAP_SECONDS)
                return real_wait(timeout=capped)

            process.wait = wait
            started.append(process)
            return process

        monkeypatch.setattr(subprocess_cross_os, "popen", popen)
        return started

    yield serve
    for process in started:
        if process.poll() is None:
            process.kill()
            process.communicate()


def _requests(home):
    return [json.loads(line) for line in (home / "requests.jsonl").read_text().splitlines()]


def _assert_cleaned_up(process, stopped_by=None):
    assert process.returncode is not None, "app-server left running"
    if POSIX and stopped_by is not None:
        assert process.returncode == -stopped_by
    assert process.stdin.closed
    assert process.stdout.closed


def test_approve_trusts_only_ug_hook_over_real_pipes(home, app_server):
    started = app_server("ok")

    approval.approve(home / "hooks.json", MATCHER, UG_COMMAND)

    assert json.loads((home / "trust.json").read_text()) == {"ug": {"trusted_hash": "ug-digest"}}
    requests = _requests(home)
    assert [request["method"] for request in requests] == [
        "initialize",
        "initialized",
        "hooks/list",
        "config/value/write",
        "hooks/list",
    ]
    assert all(request["id"] == request["method"] for request in requests if "id" in request)
    assert "id" not in requests[1]
    assert requests[0]["params"]["capabilities"] == {"experimentalApi": True}
    assert requests[3]["params"] == {
        "keyPath": "hooks.state",
        "value": {"ug": {"trusted_hash": "ug-digest"}},
        "mergeStrategy": "upsert",
        "filePath": str(home / "config.toml"),
    }
    [process] = started
    _assert_cleaned_up(process, signal.SIGTERM)


def test_approve_uses_bundled_native_cli_when_provided(home, app_server):
    native_cli = home.parent / "bundled-codex"
    started = app_server("ok", native_cli=native_cli)

    approval.approve(home / "hooks.json", MATCHER, UG_COMMAND, native_cli=native_cli)

    [process] = started
    _assert_cleaned_up(process, signal.SIGTERM)


def test_forget_removes_only_ug_trust_over_real_pipes(home, app_server):
    foreign = {"foreign": {"trusted_hash": "foreign-digest"}}
    (home / "trust.json").write_text(json.dumps({**foreign, "ug": {"trusted_hash": "ug-digest"}}))
    started = app_server("ok")

    approval.forget(home / "hooks.json", MATCHER, UG_COMMAND)

    assert json.loads((home / "trust.json").read_text()) == foreign
    requests = _requests(home)
    assert [request["method"] for request in requests] == [
        "initialize",
        "initialized",
        "hooks/list",
        "config/read",
        "config/value/write",
        "hooks/list",
    ]
    assert requests[4]["params"]["mergeStrategy"] == "replace"
    assert requests[4]["params"]["value"] == foreign
    [process] = started
    _assert_cleaned_up(process, signal.SIGTERM)


@pytest.mark.parametrize(
    ("mode", "cause"),
    [
        ("malformed", UNSUPPORTED),
        ("non_object", UNSUPPORTED),
        ("oversized", UNSUPPORTED),
        ("error", UNSUPPORTED),
        ("exit_after_initialize", UNSUPPORTED),
        ("other_home", "Codex is using a different home directory."),
    ],
)
def test_approve_rejects_unusable_app_server_without_waiting(home, app_server, mode, cause):
    started = app_server(mode)

    with pytest.raises(RuntimeError, match="Codex could not confirm") as raised:
        approval.approve(home / "hooks.json", MATCHER, UG_COMMAND)

    # A bad or missing response fails at once rather than through the response timeout.
    assert str(raised.value.__cause__) == cause
    assert not (home / "trust.json").exists()
    [process] = started
    _assert_cleaned_up(process, None if mode == "exit_after_initialize" else signal.SIGTERM)


def test_approve_reports_app_server_that_exits_before_ug_writes(home, app_server):
    started = app_server("exit_immediately", exit_before_first_write=True)

    with pytest.raises(RuntimeError, match="Codex could not confirm") as raised:
        approval.approve(home / "hooks.json", MATCHER, UG_COMMAND)

    assert isinstance(raised.value.__cause__, OSError), raised.value.__cause__
    [process] = started
    _assert_cleaned_up(process)


def test_approve_reports_app_server_that_exits_before_answering(home, app_server):
    started = app_server("exit_before_answering")

    with pytest.raises(RuntimeError, match="Codex could not confirm") as raised:
        approval.approve(home / "hooks.json", MATCHER, UG_COMMAND)

    assert str(raised.value.__cause__) == UNSUPPORTED
    assert [request["method"] for request in _requests(home)] == ["initialize"]
    [process] = started
    _assert_cleaned_up(process)


def _wait_for_fake_to_log_a_request(home):
    log = home / "requests.jsonl"
    deadline = time.monotonic() + FAKE_STARTUP_DEADLINE_SECONDS
    while not (log.exists() and log.read_text()):
        assert time.monotonic() < deadline, "stand-in app-server never read a request"
        time.sleep(0.05)


@pytest.fixture
def response_waits(monkeypatch, home):
    requested = []

    class PromptQueue(queue.Queue):
        def get(self, block=True, timeout=None):
            requested.append(timeout)
            _wait_for_fake_to_log_a_request(home)
            capped = WAIT_CAP_SECONDS if timeout is None else min(timeout, WAIT_CAP_SECONDS)
            return super().get(block, capped)

    monkeypatch.setattr(approval, "queue", SimpleNamespace(Queue=PromptQueue, Empty=queue.Empty))
    return requested


def test_approve_times_out_on_silent_app_server(home, app_server, response_waits):
    started = app_server("silent")

    with pytest.raises(RuntimeError, match="Codex could not confirm") as raised:
        approval.approve(home / "hooks.json", MATCHER, UG_COMMAND)

    assert str(raised.value.__cause__) == "Native hook approval timed out"
    assert response_waits == [10]
    assert [request["method"] for request in _requests(home)] == ["initialize"]
    [process] = started
    _assert_cleaned_up(process, signal.SIGTERM)


@pytest.mark.skipif(not POSIX, reason="Windows terminate() is already a hard kill")
def test_approve_kills_app_server_that_ignores_terminate(home, app_server, response_waits):
    started = app_server("ignore_sigterm")

    with pytest.raises(RuntimeError, match="Codex could not confirm"):
        approval.approve(home / "hooks.json", MATCHER, UG_COMMAND)

    [process] = started
    _assert_cleaned_up(process, signal.SIGKILL)
