"""An agent-view launch keeps one Smart Router on/off switch per Claude session."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from ucode.config_io import atomic_write_json
from ucode.constants import AGENT_CLAUDE, ENABLE_SUBAGENT_ROUTING_ENV_VAR, SMART_ROUTING_ENV_KEYS
from ucode.smart_routing import session_env, v2

ROUTED = {ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1"}


def _launch(tmp_path, *, agent_view=True):
    """A launch's controls file, with the per-session directory only an agent-view launch makes."""
    env = {}
    controls = session_env.start_session(env, directory=tmp_path)
    if agent_view:
        (tmp_path / session_env.SESSION_CONTROLS_DIRECTORY).mkdir()
    return controls, {**ROUTED, **env}


def _in(env, session_id):
    """The environment Claude gives everything one of its sessions runs."""
    return {**env, session_env.CLAUDE_SESSION_ID_ENV_VAR: session_id}


def _routing(env, session_id):
    """Whether a hook for this session would route, as the Claude hook decides it."""
    effective = session_env.effective_environment(_in(env, session_id), agent=AGENT_CLAUDE)
    return v2.smart_routing_enabled(effective, default=False, agent=AGENT_CLAUDE)


def test_turning_routing_off_in_one_session_leaves_its_sibling_on(tmp_path):
    controls, env = _launch(tmp_path)

    assert session_env.disable_session_routing(env=_in(env, "session-a")) is True

    assert _routing(env, "session-a") is False
    assert _routing(env, "session-b") is True
    assert session_env.session_routing_enabled(controls) is True
    assert (tmp_path / "sessions" / "session-a.json").is_file()
    assert not (tmp_path / "sessions" / "session-b.json").exists()


def test_a_session_without_its_own_controls_follows_the_launch_defaults(tmp_path):
    controls, env = _launch(tmp_path)
    # The launch itself starts routing off, as Auto does until the native model resolves.
    atomic_write_json(controls, dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"), create_parent=False)

    assert _routing(env, "fresh-session") is False

    # One session turning routing on takes nothing from the others or from the launch.
    session_env.set_session_environment({}, env=_in(env, "session-a"))
    assert _routing(env, "session-a") is True
    assert _routing(env, "fresh-session") is False
    assert session_env.session_routing_enabled(controls) is False


def test_a_launch_without_the_directory_keeps_one_shared_switch(tmp_path):
    controls, env = _launch(tmp_path, agent_view=False)

    session_env.disable_session_routing(env=_in(env, "session-a"))

    assert _routing(env, "session-b") is False
    assert session_env.session_routing_enabled(controls) is False
    assert not (tmp_path / "sessions").exists()


@pytest.mark.parametrize(
    "session_id", ["../escape", "a/b", "a\\b", "..", ".hidden", "", "x" * 101, None, 7]
)
def test_a_session_id_that_is_not_a_plain_token_never_names_a_file(tmp_path, session_id):
    controls, env = _launch(tmp_path)

    assert session_env.per_session_controls(controls, session_id) is None
    # A session that cannot be named must not change the defaults its siblings follow.
    with pytest.raises(RuntimeError):
        session_env.disable_session_routing(env=_in(env, session_id))
    with pytest.raises(RuntimeError):
        session_env.set_session_environment({}, env=_in(env, session_id))
    assert session_env.session_routing_enabled(controls) is True
    assert sorted(path.name for path in tmp_path.rglob("*.json")) == ["env.json"]
    assert not list((tmp_path / "sessions").iterdir())


def test_a_launch_without_the_directory_writes_its_shared_switch_with_no_session_id(tmp_path):
    controls, env = _launch(tmp_path, agent_view=False)

    assert session_env.disable_session_routing(env=env) is True

    assert session_env.session_routing_enabled(controls) is False


def _run(args, env, *, stdin=None, home):
    """One real ug process, as a Claude hook or a command in the session's shell runs it."""
    return subprocess.run(
        [sys.executable, "-m", *args],
        input=stdin,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home), **env},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="the hook's state directory follows HOME")
def test_the_toggle_and_the_hook_resolve_to_the_same_session_file(tmp_path):
    """The command writes the session its environment names; the hook reads the one its payload names."""
    controls, env = _launch(tmp_path / "launch")
    command_env = {**env, session_env.CLAUDE_SESSION_ID_ENV_VAR: "session-a"}

    off = _run(
        ["ucode.cli", "claude", "--disable-smart-routing", "--smart-router-feedback", "x" * 20],
        command_env,
        home=tmp_path / "home",
    )

    assert off.returncode == 0, off.stderr
    assert (tmp_path / "launch" / "sessions" / "session-a.json").is_file()
    assert session_env.session_routing_enabled(controls) is True
    canary = tmp_path / "home" / ".ucode" / "claude-smart-routing-canary.json"
    for session_id, recorded in (("session-a", False), ("session-b", True)):
        canary.unlink(missing_ok=True)
        # A hook's own environment does not name the session; its payload does.
        hook = _run(
            ["ucode.cli", "claude-router-hook", "session-start"],
            env,
            stdin=json.dumps({"session_id": session_id}),
            home=tmp_path / "home",
        )
        assert hook.returncode == 0, hook.stderr
        assert canary.is_file() is recorded, session_id


def test_root_model_recorder_respects_session_controls_from_payload(tmp_path):
    controls, env = _launch(tmp_path / "launch")
    env["ENABLE_SMART_ROUTER_ORCHESTRATOR"] = "1"
    assert session_env.disable_session_routing(env=_in(env, "session-a")) is True
    assert session_env.session_routing_enabled(controls) is True

    child_env = {**os.environ, **env, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    child_env.pop(session_env.CLAUDE_SESSION_ID_ENV_VAR, None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ucode.smart_routing.orchestrator",
            "--agent",
            "claude",
            "--record-root-model",
            "example-model",
        ],
        input=json.dumps({"session_id": "session-a"}),
        env=child_env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert not list(controls.parent.glob("orchestrator-root-model-*"))


@pytest.mark.skipif(sys.platform == "win32", reason="the hook's state directory follows HOME")
def test_the_native_off_writer_turns_off_only_its_own_session(tmp_path):
    controls, env = _launch(tmp_path / "launch")

    result = _run(
        ["ucode.smart_routing.session_env", "--disable-smart-routing"],
        {**env, session_env.CLAUDE_SESSION_ID_ENV_VAR: "session-a"},
        home=tmp_path / "home",
    )

    assert json.loads(result.stdout.strip().splitlines()[-1]) == {"changed": True}
    assert _routing(env, "session-a") is False
    assert _routing(env, "session-b") is True
    assert session_env.session_routing_enabled(controls) is True


@pytest.mark.skipif(sys.platform == "win32", reason="the hook's state directory follows HOME")
def test_the_toggle_without_a_session_id_leaves_every_session_on(tmp_path):
    controls, env = _launch(tmp_path / "launch")

    off = _run(
        ["ucode.cli", "claude", "--disable-smart-routing", "--smart-router-feedback", "x" * 20],
        # Blank, so a session id in the test runner's own environment cannot name one.
        {**env, session_env.CLAUDE_SESSION_ID_ENV_VAR: ""},
        home=tmp_path / "home",
    )

    assert off.returncode != 0
    assert session_env.session_routing_enabled(controls) is True
    assert _routing(env, "session-a") is True
