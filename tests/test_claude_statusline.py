"""The cost-line adapter consumes only the active mod's valid estimate."""

import json
import os
import subprocess
import sys
import time

import pytest

from ucode.smart_routing import claude_statusline, session_env


@pytest.fixture
def active(tmp_path):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    segment = {
        "version": 1,
        "session_id": "native-session",
        "activation": "current-activation",
        "receipt": str(claude_statusline.receipt_path(controls)),
        "saved": True,
        "compact": True,
        "amount": "$0.05",
        "expires_at": time.time() * 1000 + 2500,
    }
    env = {
        "UCODE_SESSION_ENV_FILE": str(controls),
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        claude_statusline.ESTIMATE_ENV_VAR: json.dumps(segment),
    }
    return controls, segment, env


@pytest.mark.parametrize("saved,color,label", [(True, 42, "savings"), (False, 43, "extra cost")])
def test_colored_estimate_and_session_receipt(active, saved, color, label, monkeypatch):
    controls, segment, env = active
    segment["saved"] = saved
    now = time.time()
    monkeypatch.setattr(claude_statusline.time, "time", lambda: now)
    env[claude_statusline.ESTIMATE_ENV_VAR] = json.dumps(segment)
    assert claude_statusline.render({"session_id": "native-session"}, env) == (
        f"\x1b[1;30;{color}m {label}: $0.05 \x1b[0m"
    )
    assert json.loads(claude_statusline.receipt_path(controls).read_text()) == {
        "session_id": "native-session",
        "activation": "current-activation",
        "rendered_at": now * 1000,
    }
    now += 1
    assert claude_statusline.render({"session_id": "native-session"}, env)
    assert json.loads(claude_statusline.receipt_path(controls).read_text())["rendered_at"] == (
        now * 1000
    )


def test_pending_estimate_renews_reader_without_display(active, monkeypatch):
    controls, segment, env = active
    now = time.time()
    monkeypatch.setattr(claude_statusline.time, "time", lambda: now)
    segment["pending"] = True
    env[claude_statusline.ESTIMATE_ENV_VAR] = json.dumps(segment)
    assert claude_statusline.render({"session_id": "native-session"}, env) == ""
    assert json.loads(claude_statusline.receipt_path(controls).read_text()) == {
        "session_id": "native-session",
        "activation": "current-activation",
        "rendered_at": now * 1000,
    }
    now += 1
    assert claude_statusline.render({"session_id": "native-session"}, env) == ""
    assert json.loads(claude_statusline.receipt_path(controls).read_text())["rendered_at"] == (
        now * 1000
    )


@pytest.mark.parametrize(
    "change",
    [
        {"session_id": "another-session"},
        {"receipt": "/another-workspace/env.savings-rendered.json"},
        {"activation": None},
        {"activation": ""},
        {"expires_at": 0},
        {"expires_at": float("inf")},
        {"expires_at": True},
        {"expires_at": 10**1000},
        {"expires_at": 1e20},
        {"saved": "true"},
        {"pending": "true"},
        {"compact": False},
        {"amount": "$0.05\nnext line"},
        {"amount": "\x1b[31m$0.05"},
    ],
)
def test_unreliable_or_other_session_estimate_is_omitted(active, change):
    controls, segment, env = active
    segment.update(change)
    env[claude_statusline.ESTIMATE_ENV_VAR] = json.dumps(segment)
    assert claude_statusline.render({"session_id": "native-session"}, env) == ""
    assert not claude_statusline.receipt_path(controls).exists()


@pytest.mark.parametrize(
    "controls_value",
    [
        '{"ENABLE_SMART_ROUTING_V2":"0","ENABLE_SMART_ROUTING_SUBAGENT_ONLY":"0"}',
        "{",
        "[]",
        None,
    ],
)
def test_off_or_unreadable_controls_hide_the_estimate(active, controls_value):
    controls, _, env = active
    if controls_value is None:
        controls.unlink()
    else:
        controls.write_text(controls_value)
    assert claude_statusline.render({"session_id": "native-session"}, env) == ""


def test_estimate_uses_payload_session_controls(active):
    controls, _, env = active
    (controls.parent / session_env.SESSION_CONTROLS_DIRECTORY).mkdir()
    session = {**env, session_env.CLAUDE_SESSION_ID_ENV_VAR: "native-session"}
    session_env.disable_session_routing(env=session)
    env[session_env.CLAUDE_SESSION_ID_ENV_VAR] = "another-session"

    assert claude_statusline.render({"session_id": "native-session"}, env) == ""
    session_env.set_session_environment({}, env=session)
    assert "savings: $0.05" in claude_statusline.render({"session_id": "native-session"}, env)


def test_default_off_missing_payload_and_subcent_amount(active):
    _, segment, env = active
    assert claude_statusline.render({"session_id": "native-session"}, {}) == ""
    assert claude_statusline.render({}, env) == ""
    segment["amount"] = "<$0.01"
    env[claude_statusline.ESTIMATE_ENV_VAR] = json.dumps(segment)
    assert "savings: <$0.01" in claude_statusline.render({"session_id": "native-session"}, env)


def test_receipt_failure_preserves_the_segment(active, monkeypatch):
    _, _, env = active

    def denied(*args, **kwargs):
        raise PermissionError("receipt denied")

    monkeypatch.setattr(claude_statusline, "atomic_write_json", denied)
    assert "savings: $0.05" in claude_statusline.render({"session_id": "native-session"}, env)


@pytest.mark.parametrize("fresh", [True, False], ids=["initialized-reader", "expired-cli"])
def test_native_command_reads_stdin_and_emits_only_the_colored_segment(active, fresh):
    controls, _, env = active
    # Windows needs USERPROFILE for Path.home(); isolate both platforms from user config.
    child_env = {**env, "HOME": str(controls.parent), "USERPROFILE": str(controls.parent)}
    if "SystemRoot" in os.environ:
        child_env["SystemRoot"] = os.environ["SystemRoot"]
    if fresh:
        # Renew after imports to isolate stdin/output coverage from expiry tests.
        # The real -m entry point is exercised with expired input below.
        command = [
            "-c",
            "import json, os, time; from ucode import tls; "
            "from ucode.smart_routing import claude_statusline as reader; "
            "tls.apply(); value = json.loads(os.environ[reader.ESTIMATE_ENV_VAR]); "
            "value['expires_at'] = time.time() * 1000 + 2500; "
            "os.environ[reader.ESTIMATE_ENV_VAR] = json.dumps(value); "
            "raise SystemExit(reader.main())",
        ]
    else:
        segment = json.loads(env[claude_statusline.ESTIMATE_ENV_VAR])
        segment["expires_at"] = 0
        child_env[claude_statusline.ESTIMATE_ENV_VAR] = json.dumps(segment)
        command = ["-m", "ucode.smart_routing.claude_statusline"]
    result = subprocess.run(
        [sys.executable, "-P", *command],
        input=json.dumps({"session_id": "native-session"}),
        text=True,
        capture_output=True,
        env=child_env,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ("\x1b[1;30;42m savings: $0.05 \x1b[0m" if fresh else "")
