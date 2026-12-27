"""Behavioral coverage for session-local Smart Router controls."""

import errno
import hashlib
import json
import multiprocessing
import ntpath
import os
import re
import shlex
import stat
import subprocess
import sys
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from ucode import cli, config_io, skills
from ucode.constants import AGENT_CLAUDE, AGENT_CODEX, SMART_ROUTING_ENV_KEYS
from ucode.os_compatibility.file_io_cross_os import open_text_read_shared
from ucode.os_compatibility.file_lock_cross_os import acquire_exclusive_file_lock, release_file_lock
from ucode.skills import SMART_ROUTER_SKILL
from ucode.smart_routing import orchestrator, pricing, session_env, v2

runner = CliRunner()


def _user_transcript(tmp_path, text):
    path = tmp_path / "transcript.jsonl"
    path.write_text(json.dumps({"type": "user", "message": {"content": text}}) + "\n")
    return str(path)


def test_background_completion_does_not_replace_user_prompt(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    payload = {"session_id": "s1", "prompt": "original request"}
    orchestrator._remember_user_task(payload, agent=AGENT_CLAUDE)
    orchestrator.note_spawn({"session_id": "s1", "tool_use_id": "tool-1"}, agent=AGENT_CLAUDE)
    notification = "<task-notification><task-id>task-1</task-id><tool-use-id>tool-1</tool-use-id>done</task-notification>"

    orchestrator._remember_user_task({**payload, "prompt": notification}, agent=AGENT_CLAUDE)

    task = orchestrator._session_file(payload, "task")
    assert task.read_text() == "original request"
    untracked = notification.replace("tool-1", "user-pasted")
    orchestrator._remember_user_task({**payload, "prompt": untracked}, agent=AGENT_CLAUDE)
    assert task.read_text() == untracked


def test_subagent_hand_back_continues_the_turn(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    payload = {"session_id": "s1", "prompt": "original request"}
    orchestrator._remember_user_task(payload, agent=AGENT_CLAUDE)
    orchestrator.note_spawn({"session_id": "s1", "tool_use_id": "tool-1"}, agent=AGENT_CLAUDE)
    hand_back = (
        '<agent-message from="a16b921d8775a3651">\n[Subagent hand-back] The text below is the '
        "final report of a subagent.\n  Implemented the glue.\n</agent-message>"
    )
    # Only a started subagent's agent_id makes its hand-back a continuation.
    assert not orchestrator.synthetic_prompt({**payload, "prompt": hand_back})

    orchestrator.note_subagent_start(
        {"session_id": "s1", "agent_id": "a16b921d8775a3651"}, agent=AGENT_CLAUDE
    )
    orchestrator._remember_user_task({**payload, "prompt": hand_back}, agent=AGENT_CLAUDE)

    task = orchestrator._session_file(payload, "task")
    assert task.read_text() == "original request"
    assert orchestrator.synthetic_prompt({**payload, "prompt": hand_back})
    # An unclosed envelope or one naming another agent is the user's own text.
    for typed in (hand_back.removesuffix("</agent-message>"), hand_back.replace("a16b9", "ffff9")):
        assert not orchestrator.synthetic_prompt({**payload, "prompt": typed})
        orchestrator._remember_user_task({**payload, "prompt": typed}, agent=AGENT_CLAUDE)
        assert task.read_text() == typed


def test_subagent_hand_back_makes_no_prompt_route(monkeypatch, tmp_path):
    from ucode.smart_routing.claude_hooks import FIRST_PROMPT_SOCKET_ENV

    monkeypatch.delenv(FIRST_PROMPT_SOCKET_ENV, raising=False)
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)

    def no_route(**_kwargs):
        raise AssertionError("a subagent hand-back must not start a prompt route")

    monkeypatch.setattr(orchestrator, "effective_environment", no_route)
    orchestrator.note_subagent_start(
        {"session_id": "s1", "agent_id": "agent-1"}, agent=AGENT_CLAUDE
    )
    hand_back = '<agent-message from="agent-1">\n[Subagent hand-back] done\n</agent-message>'

    assert (
        orchestrator.routed_prompt_output(
            {"session_id": "s1", "prompt": hand_back}, agent=AGENT_CLAUDE, launch={"host": "h"}
        )
        is None
    )


def test_only_authenticated_inspection_preserves_user_task(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    payload = {"session_id": "s1", "prompt": "original request"}
    orchestrator._remember_user_task(payload, agent=AGENT_CLAUDE)
    inspection = "Background work has made no observed progress: inspect the agents"
    monkeypatch.setenv("UCODE_CLAUDE_INSPECTION_TEXT", inspection)
    orchestrator._remember_user_task(
        {**payload, "prompt": inspection, "source": "system"}, agent=AGENT_CLAUDE
    )
    task = orchestrator._session_file(payload, "task")
    assert task.read_text() == "original request"
    orchestrator._remember_user_task(
        {**payload, "prompt": inspection, "source": "user"}, agent=AGENT_CLAUDE
    )
    assert task.read_text() == inspection
    monkeypatch.delenv("UCODE_CLAUDE_INSPECTION_TEXT")
    later = f"Please analyze: {inspection}"
    orchestrator._remember_user_task(
        {**payload, "prompt": later, "source": "system"}, agent=AGENT_CLAUDE
    )
    assert task.read_text() == later


def test_explorer_filter_log_keeps_a_bounded_tail(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")

    for _ in range(orchestrator._EXPLORER_FILTER_MAX_ENTRIES + 5):
        orchestrator._record_explorer_filter({"session_id": "s1"}, ["model"], fallback=False)

    log = orchestrator._session_file({"session_id": "s1"}, "explorer-filter")
    assert log is not None
    assert len(log.read_text(encoding="utf-8").splitlines()) == (
        orchestrator._EXPLORER_FILTER_MAX_ENTRIES
    )


def test_explorer_filter_empty_menu_uses_root_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "_orchestrator_context", lambda *_args: ("root", {"rate": 1}))
    monkeypatch.setattr(
        orchestrator, "_blended", lambda _prices, model: Decimal(10 if model == "root" else 100)
    )
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_session_root_model", lambda *_args: "root")
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "explorer"}}

    assert orchestrator.explorer_route_models(payload, ["costly"], agent=AGENT_CLAUDE) == []
    pick = orchestrator.explorer_root_pick(payload, [], agent=AGENT_CLAUDE)
    assert pick is not None and pick.model == "root"


@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_explorer_root_fallback_is_not_declined(
    monkeypatch, tmp_path, isolated_codex_config, agent
):
    from ucode.smart_routing import codex_routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_session_root_model", lambda *_args: "root")
    prices = {"root": Decimal(10), "costly": Decimal(11)}
    monkeypatch.setattr(orchestrator, "_orchestrator_context", lambda *_args: ("root", prices))
    monkeypatch.setattr(orchestrator, "_blended", lambda rates, model: rates[model])
    payload = {
        "session_id": "s1",
        "tool_name": "Agent" if agent == AGENT_CLAUDE else "spawn_agent",
        "tool_input": (
            {"subagent_type": "ug-smart-router:explorer", "prompt": "inspect"}
            if agent == AGENT_CLAUDE
            else {"agent_type": "explorer", "message": "inspect"}
        ),
    }
    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(
            v2,
            "request_claude_routing_decision",
            lambda *_args, **_kwargs: pytest.fail("empty explorer menu must use the root"),
        )
        output = v2.route_claude_subagent(
            payload,
            workspace="https://example.com",
            token="token",
            available_models=["costly"],
        )
        assert output["model"] == "root"
    else:
        monkeypatch.setattr(
            codex_routing,
            "request_routing_decision",
            lambda *_args, **_kwargs: pytest.fail("empty explorer menu must use the root"),
        )
        output = codex_routing.route_pre_tool_use(
            payload,
            workspace="https://example.com",
            token="token",
            available_models=["costly"],
        )
        assert output["hookSpecificOutput"]["permissionDecision"] == "allow"
        assert output["hookSpecificOutput"]["updatedInput"]["model"] == "root"


@pytest.mark.parametrize(
    ("frontmatter", "expected"),
    [
        ('---\nmetadata:\n  version: "2.3.4"\n---\n', "2.3.4"),
        ("---\nmetadata:\n    version: '2.3.4'\n---\n", "2.3.4"),
        ("---\nmetadata:\n  owner:\n    version: nested\n  version: actual\n---\n", "actual"),
        ("---\nmetadata:\n  owner:\n    version: nested\n---\n", None),
        ("---\nmetadata:\n  # Release version\n\n  version: actual\n---\n", "actual"),
        ("---\nmetadata:\n  author: owner\nother:\n  version: unrelated\n---\n", None),
    ],
)
def test_orchestrator_skill_version_reads_direct_metadata_child(
    tmp_path, monkeypatch, frontmatter, expected
):
    (tmp_path / "SKILL.claude.md").write_text(frontmatter)
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: tmp_path)

    assert orchestrator.skill_version(agent="claude") == expected


def test_orchestrator_skill_version_selects_the_codex_entrypoint(tmp_path, monkeypatch):
    (tmp_path / "SKILL.claude.md").write_text('---\nmetadata:\n  version: "1.0"\n---\n')
    (tmp_path / "SKILL.codex.md").write_text('---\nmetadata:\n  version: "2.0"\n---\n')
    monkeypatch.setattr(orchestrator, "skill_directory", lambda: tmp_path)

    assert orchestrator.skill_version(agent="codex") == "2.0"


@pytest.mark.parametrize(
    "hook_input",
    [
        pytest.param({"hook_event_name": "UserPromptSubmit"}, id="UserPromptSubmit"),
        pytest.param({"hook_event_name": "SessionStart", "source": "compact"}, id="SessionStart"),
    ],
)
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_orchestrator_hook_activates_in_fresh_process(tmp_path, agent, hook_input):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    result = subprocess.run(
        [sys.executable, "-m", "ucode.smart_routing.orchestrator", "--agent", agent],
        input=json.dumps(hook_input),
        env={
            **os.environ,
            "SMART_ROUTER_CONFIG_VERSION": "subagent_orch_v0",
            session_env.SESSION_ENV_VAR: str(controls),
        },
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    output = json.loads(result.stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == hook_input["hook_event_name"]
    assert "Smart Router Orchestrator is on for this session." in output["additionalContext"]


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_generated_hooks_ignore_project_packages_that_shadow_stdlib(tmp_path, monkeypatch, agent):
    """A ``types/`` package in the project must not break UG's hooks (report f1242b33)."""
    monkeypatch.setenv("SMART_ROUTER_CONFIG_VERSION", "subagent_orch_v0")
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    project = tmp_path / "project"
    (project / "types").mkdir(parents=True)
    (project / "types" / "__init__.py").write_text(
        "raise ImportError('project types/ shadowed stdlib')\n"
    )
    settings: dict = {}
    orchestrator.sync_hooks(settings, agent=agent)
    commands = {
        event: group["hooks"][0]["command"]
        for event, groups in settings["hooks"].items()
        for group in groups
    }
    for event in ("UserPromptSubmit", "SessionStart"):
        hook_input = {"hook_event_name": event, "source": "compact"}
        result = subprocess.run(
            shlex.split(commands[event]),
            cwd=project,
            input=json.dumps(hook_input),
            env={**os.environ, session_env.SESSION_ENV_VAR: str(controls)},
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stderr
        assert result.stderr == ""
        output = json.loads(result.stdout)["hookSpecificOutput"]
        assert "Smart Router Orchestrator is on for this session." in output["additionalContext"]
    handlers = [group["hooks"][0] for groups in settings["hooks"].values() for group in groups]
    for handler in handlers:
        prefix = [sys.executable, "-P", "-m", orchestrator.HOOK_MODULE]
        assert shlex.split(handler["command"])[:4] == prefix
        if agent == "codex":
            assert handler["command_windows"].startswith(subprocess.list2cmdline(prefix))


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_record_root_model_cli_writes_the_readers_record(tmp_path, monkeypatch, agent):
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ucode.smart_routing.orchestrator",
            "--agent",
            agent,
            "--record-root-model",
            "system.ai.claude-opus-4-8",
        ],
        input=json.dumps({"session_id": "s1"}),
        env={
            **os.environ,
            "SMART_ROUTER_CONFIG_VERSION": "subagent_orch_v0",
            session_env.SESSION_ENV_VAR: str(controls),
        },
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    payload = {"session_id": "s1"}
    record = orchestrator._session_file(payload, "root-model")
    assert record.read_text(encoding="utf-8") == "system.ai.claude-opus-4-8"
    if agent == "claude":
        assert orchestrator._session_root_model(payload, agent) == "system.ai.claude-opus-4-8"


def _env_without_safe_path():
    # PYTHONSAFEPATH would stop the cwd from shadowing the stdlib, so the without -P cases would pass for the wrong reason.
    return {key: value for key, value in os.environ.items() if key != "PYTHONSAFEPATH"}


def _project_shadowing_stdlib(tmp_path):
    project = tmp_path / "project"
    (project / "types").mkdir(parents=True)
    (project / "types" / "__init__.py").write_text(
        "raise ImportError('project types/ shadowed stdlib')\n"
    )
    return project


def _launcher_argvs():
    from ucode.agents import cursor
    from ucode.agents.desktop import cowork_routing

    workspace = "https://example.databricks.com"
    return {
        "cursor-auth-helper": cursor.build_gateway_auth_argv(
            {"workspace": workspace, "profile": "p"}
        ),
        "cowork-hook": cowork_routing.hook_argv(workspace),
    }


@pytest.mark.parametrize("isolated", [False, True], ids=["without-P", "with-P"])
@pytest.mark.parametrize("launcher", ["cursor-auth-helper", "cowork-hook"])
def test_launcher_python_commands_ignore_project_packages_that_shadow_stdlib(
    tmp_path, launcher, isolated
):
    """Launchers that run in the user's project (Cursor's key helper, Cowork hooks) must not let a project ``types/`` package shadow the stdlib."""
    argv = _launcher_argvs()[launcher]
    assert argv[1] == "-P"
    if not isolated:
        del argv[1]
    result = subprocess.run(
        [*argv, "--help"],
        cwd=_project_shadowing_stdlib(tmp_path),
        env=_env_without_safe_path(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ("project types/ shadowed stdlib" in result.stderr) is not isolated, result.stderr
    assert (result.returncode == 0) is isolated, result.stderr


@pytest.mark.parametrize("isolated", [False, True], ids=["without-P", "with-P"])
def test_claude_mod_python_commands_ignore_project_packages_that_shadow_stdlib(tmp_path, isolated):
    """The Claude mod's /smart-router and root-record commands, run from a project whose
    ``types/`` package would shadow the stdlib (report f1242b33), need ``python -P``."""
    controls = tmp_path / "controls.json"
    controls.write_text("{}")
    project = _project_shadowing_stdlib(tmp_path)
    python = [sys.executable, "-P"] if isolated else [sys.executable]
    commands = [
        ["-m", "ucode.smart_routing.session_env", "--disable-smart-routing"],
        ["-m", "ucode.cli", "claude", "--enable-smart-routing"],
        [
            "-m",
            "ucode.smart_routing.orchestrator",
            "--agent",
            "claude",
            "--record-root-model",
            "m1",
        ],
    ]
    results = [
        subprocess.run(
            python + command,
            cwd=project,
            input=json.dumps({"session_id": "s1"}),
            env={
                **_env_without_safe_path(),
                "SMART_ROUTER_CONFIG_VERSION": "subagent_orch_v0",
                session_env.SESSION_ENV_VAR: str(controls),
            },
            capture_output=True,
            text=True,
            timeout=30,
        )
        for command in commands
    ]
    for result in results:
        assert ("project types/ shadowed stdlib" in result.stderr) is not isolated, result.stderr
    if isolated:
        assert [result.returncode for result in results] == [0, 0, 0], [r.stderr for r in results]
        assert json.loads(results[0].stdout.splitlines()[-1]) == {"changed": True}
        assert "Smart Router is on for this session" in " ".join(results[1].stdout.split())
        records = list(controls.parent.glob("orchestrator-root-model-*"))
        assert [record.read_text(encoding="utf-8") for record in records] == ["m1"]


def test_session_end_cleanup_registers_without_the_orchestrator_feature(monkeypatch):
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    settings = {}
    orchestrator.sync_hooks(settings, agent=AGENT_CLAUDE)
    # Routing writes mod-route markers with the orchestrator feature off, so the cleanup
    # that removes them must register for every routed session.
    assert "SessionEnd" in settings["hooks"]
    assert "UserPromptSubmit" not in settings["hooks"]
    assert "SessionStart" not in settings["hooks"]
    codex = {}
    orchestrator.sync_hooks(codex, agent=AGENT_CODEX)
    assert "SessionEnd" not in codex.get("hooks", {})


def test_record_session_root_model_clears_when_the_orchestrator_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(tmp_path / "env.json"))
    payload = {"session_id": "s1"}
    record = orchestrator._session_file(payload, "root-model")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    assert orchestrator.record_session_root_model(
        payload, "system.ai.claude-opus-4-8", agent=AGENT_CLAUDE
    )
    assert record.read_text(encoding="utf-8") == "system.ai.claude-opus-4-8"
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: False)
    assert orchestrator.record_session_root_model(payload, "ignored", agent=AGENT_CLAUDE)
    # A root recorded before the orchestrator turned off must not price later turns.
    assert not record.exists()


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_subagent_audit_mismatch_is_silent(monkeypatch, caplog, agent):
    caplog.set_level("DEBUG", logger="ucode.cli")
    audit = Mock(
        return_value={
            "matches_router_decision": False,
            "requested_model": "requested",
            "model": "launched",
        }
    )
    monkeypatch.setattr(f"ucode.smart_routing.{agent}_routing.record_subagent_start", audit)
    result = runner.invoke(
        cli.app,
        [f"{agent}-router-hook", "record-subagent"],
        input="{}",
        env={"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1"},
    )
    assert result.exit_code == 0, result.output
    assert result.stdout == result.stderr == ""
    audit.assert_called_once_with({})
    assert "router requested requested" in caplog.text
    assert "started launched" in caplog.text


@pytest.fixture(autouse=True)
def _checkout_skill_bundle(monkeypatch):
    # An editable Python install can still contain an older wheel's copied skill resources.
    monkeypatch.setattr(skills, "_skills_source", lambda: Path(__file__).parents[1] / "skills")
    monkeypatch.setattr(session_env, "CONTROLS_READ_RETRY_SECONDS", 0)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_smart_routed_session_installs_skill(tmp_path, monkeypatch, agent):
    monkeypatch.delenv(session_env.SESSION_ENV_VAR, raising=False)
    monkeypatch.setenv("UCODE_SMART_ROUTER_PYTHON", "/older/install/python")

    session_path = v2._prepare_smart_router_session(agent)

    home = config_io.APP_DIR.parent
    assert home.joinpath(f".{agent}/skills/{SMART_ROUTER_SKILL}/SKILL.md").is_file()
    assert not home.joinpath(f".agents/skills/{SMART_ROUTER_SKILL}").exists()
    assert session_path == Path(os.environ[session_env.SESSION_ENV_VAR])
    assert Path(os.environ[session_env.SESSION_ENV_VAR]).is_file()
    assert os.environ["UCODE_SMART_ROUTER_PYTHON"] == sys.executable


@pytest.mark.skipif(os.name == "nt", reason="The session launcher is a POSIX shell script")
def test_session_python_imports_ucode_unpacked_beside_the_entry_point(tmp_path, monkeypatch):
    # ug run as `<python> <dir>/ug`, with ucode unpacked into <dir>: only sys.path[0] holds
    # it. The base interpreter stands in for a runtime whose site-packages lack ucode.
    package_root = Path(session_env.__file__).resolve().parents[2]
    elsewhere = [entry for entry in sys.path[1:] if Path(entry or ".").resolve() != package_root]
    monkeypatch.setattr(sys, "path", [str(package_root), *elsewhere])
    monkeypatch.setattr(sys, "executable", sys._base_executable)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "caller entry"))
    probe = "import os, sys, ucode; print(ucode.__file__); print(os.environ['PYTHONPATH']); print(sys.argv[1:])"
    bare = subprocess.run([sys.executable, "-P", "-c", probe], capture_output=True, text=True)
    assert "No module named 'ucode'" in bare.stderr

    env: dict[str, str] = {}
    session_env.start_session(env, directory=tmp_path)
    result = subprocess.run(
        [env[session_env.SESSION_PYTHON_ENV_VAR], "-P", "-c", probe, "two words"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert result.stdout.splitlines() == [
        str(package_root / "ucode" / "__init__.py"),
        f"{package_root}:{tmp_path / 'caller entry'}",
        "['two words']",
    ]


@pytest.mark.skipif(os.name == "nt", reason="Exercises the skill's POSIX shell commands")
def test_claude_skill_toggles_with_launch_installation_despite_shadowed_path(tmp_path, monkeypatch):
    agent = "claude"
    # Keep the venv path (including spaces), not its resolved system Python symlink.
    installation = tmp_path / "launch installation"
    installation.symlink_to(sys.prefix, target_is_directory=True)
    monkeypatch.setattr(sys, "executable", str(installation / "bin" / "python"))
    shadow = tmp_path / "other-installation"
    shadow.mkdir()
    other_ug = shadow / "ug"
    other_ug.write_text("#!/bin/sh\necho 'wrong ug installation' >&2\nexit 97\n")
    other_ug.chmod(0o755)
    monkeypatch.setenv("PATH", str(shadow) + os.pathsep + os.environ.get("PATH", ""))

    session_path = v2._prepare_smart_router_session(agent)
    skill = config_io.APP_DIR.parent / f".{agent}/skills/{SMART_ROUTER_SKILL}/SKILL.md"
    commands = re.findall(r"`([^`\n]*--(?:enable|disable)-smart-routing)`", skill.read_text())

    for action in ("disable", "enable"):
        command = next(cmd for cmd in commands if f" {agent} --{action}-" in cmd)
        result = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=tmp_path,
            env={**os.environ, "NO_COLOR": "1"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert f"Smart Router is {'off' if action == 'disable' else 'on'}" in result.stdout
        expected = dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0") if action == "disable" else {}
        assert json.loads(session_path.read_text()) == expected


@pytest.mark.parametrize(
    "write_step,error_number",
    [
        ("mkstemp", errno.EACCES),
        ("mkstemp", errno.EROFS),
        ("replace", errno.EACCES),
        ("replace", errno.EPERM),
        ("replace", errno.EROFS),
        ("mkstemp", errno.ENOSPC),
        ("replace", errno.ENOSPC),
    ],
)
def test_launcher_flags_control_routing_hook(tmp_path, monkeypatch, write_step, error_number):
    session_file = tmp_path / "env.json"
    session_file.write_text("{}")
    env = {
        session_env.SESSION_ENV_VAR: str(session_file),
        v2.ENABLE_SMART_ROUTING_ENV_VAR: "0",
        v2.ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        "DATABRICKS_BEARER": "token",
    }
    route = Mock(return_value=None)
    monkeypatch.setattr("ucode.smart_routing.codex_routing.route_pre_tool_use", route)
    hook_args = [
        "codex-router-hook",
        "route-subagent",
        "--host",
        "https://example.com",
        "--model",
        "system.ai.gpt-5-6-sol",
    ]
    payload = '{"tool_name":"collaboration.spawn_agent","tool_input":{"message":"fix it"}}'

    before = session_file.read_bytes()
    with monkeypatch.context() as denied:
        # Model a sandbox-denied read while leaving the actual controls available for comparison.
        denied.setattr(session_env, "_read", Mock(side_effect=PermissionError("sandbox denied")))
        for flag in ("--disable-smart-routing", "--enable-smart-routing"):
            result = runner.invoke(cli.app, ["codex", flag], env=env)
            assert result.exit_code == 1
            assert "Request native command approval" in " ".join(result.output.split())
            assert "Smart Router is" not in result.output
            assert session_file.read_bytes() == before

    with monkeypatch.context() as denied:
        # Inject filesystem failures at the raw and wrapped atomic-write boundaries.
        target, attribute = {
            "mkstemp": (config_io.tempfile, "mkstemp"),
            "replace": (config_io, "replace_file"),
        }[write_step]
        original = getattr(target, attribute)

        def fail_session_write(*args, **kwargs):
            path = (
                kwargs["dir"]
                if write_step == "mkstemp"
                else args[-1 if write_step == "replace" else 0]
            )
            if Path(path) in (session_file, session_file.parent):
                raise OSError(error_number, os.strerror(error_number))
            return original(*args, **kwargs)

        denied.setattr(target, attribute, fail_session_write)
        for flag in ("--disable-smart-routing", "--enable-smart-routing"):
            current = (
                {}
                if flag == "--disable-smart-routing"
                else dict.fromkeys(v2.SMART_ROUTING_ENV_KEYS, "0")
            )
            session_file.write_text(json.dumps(current))
            before = session_file.read_bytes()
            result = runner.invoke(cli.app, ["codex", flag], env=env)
            assert result.exit_code == 1
            output = " ".join(result.output.split())
            assert "writing Smart Router session controls" in output
            assert ("Request native command approval" in output) == (error_number != errno.ENOSPC)
            if error_number == errno.ENOSPC:
                assert os.strerror(errno.ENOSPC) in output
            assert "Smart Router is" not in output
            assert isinstance(result.exception, SystemExit)
            assert session_file.read_bytes() == before
            assert not list(session_file.parent.glob(".env.json.*.tmp"))

    session_file.write_text("{}")
    assert runner.invoke(cli.app, ["codex", "--disable-smart-routing"], env=env).exit_code == 0
    assert runner.invoke(cli.app, hook_args, input=payload, env=env).exit_code == 0
    route.assert_not_called()

    assert runner.invoke(cli.app, ["codex", "--enable-smart-routing"], env=env).exit_code == 0
    assert runner.invoke(cli.app, hook_args, input=payload, env=env).exit_code == 0
    route.assert_called_once()


@pytest.mark.parametrize(
    "launch_mode,reason,turned_off",
    [
        ("omni", None, True),
        (None, None, False),
        ("direct", "too short", False),
        (None, "the router picked a weak model", True),
    ],
)
def test_omni_launches_turn_routing_off_without_a_reason(tmp_path, launch_mode, reason, turned_off):
    session_file = tmp_path / "env.json"
    session_file.write_text("{}")
    env = {
        session_env.SESSION_ENV_VAR: str(session_file),
        "ISAAC_SMART_ROUTER_FEEDBACK": "1",
        "ISAAC_LAUNCH_MODE": launch_mode,
    }
    args = ["claude", "--disable-smart-routing"]
    if reason is not None:
        args += ["--smart-router-feedback", reason]

    result = runner.invoke(cli.app, args, env=env)

    assert result.exit_code == (0 if turned_off else 2), result.output
    saved = json.loads(session_file.read_text())
    assert saved == (dict.fromkeys(v2.SMART_ROUTING_ENV_KEYS, "0") if turned_off else {})


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_session_controls_reply_with_the_session_state(tmp_path, agent):
    session_file = tmp_path / "env.json"
    session_file.write_text("{}")
    env = {session_env.SESSION_ENV_VAR: str(session_file)}
    replies = []

    for flag in (
        "--disable-smart-routing",
        "--disable-smart-routing",
        "--enable-smart-routing",
        "--enable-smart-routing",
    ):
        result = runner.invoke(cli.app, [agent, flag], env=env)
        assert result.exit_code == 0, result.output
        replies.append(" ".join(result.output.split()))

    assert replies == [
        "✔ Smart Router is off for this session",
        "✔ Smart Router is already off for this session",
        "✔ Smart Router is on for this session",
        "✔ Smart Router is already on for this session",
    ]


@pytest.mark.parametrize(
    ("current", "enabled"),
    [
        pytest.param({}, True, id="enabled"),
        pytest.param(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"), False, id="disabled"),
        pytest.param(
            {"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"},
            False,
            id="partial-disabled",
        ),
    ],
)
def test_unchanged_session_controls_need_only_read_access(tmp_path, monkeypatch, current, enabled):
    controls = tmp_path / "env.json"
    controls.write_text(json.dumps(current))
    before = controls.read_bytes()
    env = {session_env.SESSION_ENV_VAR: str(controls)}
    open_path = Path.open

    def deny_control_writes(path, mode="r", *args, **kwargs):
        # Model a sandbox that allows control reads but denies creating or opening a writer.
        if path.parent == tmp_path and any(flag in mode for flag in "wax+"):
            raise PermissionError("The sandbox permits only reads.")
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_control_writes)
    assert session_env.set_session_environment(current, env=env) is False
    if not enabled:
        assert session_env.disable_session_routing(env=env) is False
    changed = dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0") if enabled else {}
    with pytest.raises(RuntimeError, match="controls"):
        session_env.set_session_environment(changed, env=env)
    assert controls.read_bytes() == before


def _write_overlapping_session_controls(env, ready, release, results):
    with pytest.MonkeyPatch.context() as patch:
        if release is not None:
            write = session_env.atomic_write_json

            def paused_write(*args, **kwargs):
                ready.set()
                if not release.wait(15):
                    raise TimeoutError("The competing writer did not finish.")
                return write(*args, **kwargs)

            # Pause the filesystem boundary; both processes use the real control writer.
            patch.setattr(session_env, "atomic_write_json", paused_write)
        else:
            ready.set()
        results.put(
            session_env.set_session_environment(dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"), env=env)
        )


def test_overlapping_session_writers_confirm_one_change(tmp_path):
    context = multiprocessing.get_context("spawn")
    ready, competing_ready, release = (context.Event() for _ in range(3))
    results = context.Queue()
    env = {}
    controls = session_env.start_session(env, directory=tmp_path)
    first = context.Process(
        target=_write_overlapping_session_controls, args=(env, ready, release, results)
    )
    second = context.Process(
        target=_write_overlapping_session_controls, args=(env, competing_ready, None, results)
    )
    first.start()
    try:
        assert ready.wait(15), "The first writer never reached the filesystem."
        second.start()
        assert competing_ready.wait(15), "The competing writer never started."
        second.join(1)
        assert second.is_alive(), "A competing writer bypassed the unfinished change."
    finally:
        release.set()
        for process in (first, second):
            if process.pid is not None:
                process.join(15)
                if process.is_alive():
                    process.kill()
                    process.join(5)
    assert first.exitcode == second.exitcode == 0
    assert sorted(results.get(timeout=5) for _ in range(2)) == [False, True]
    assert not session_env.session_routing_enabled(controls)


def test_native_off_returns_only_actual_routing_transitions(tmp_path):
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "COLUMNS": "20",
        "UCODE_QUIET_STARTUP": "1",
    }
    controls = session_env.start_session(env, directory=tmp_path)
    for before, changed in (
        ({}, True),
        (dict.fromkeys(SMART_ROUTING_ENV_KEYS, "0"), False),
        ({"ENABLE_SMART_ROUTING_V2": "0", "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"}, False),
    ):
        session_env.set_session_environment(before, env=env)
        result = subprocess.run(
            [sys.executable, "-m", "ucode.smart_routing.session_env", "--disable-smart-routing"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert json.loads(result.stdout) == {"changed": changed}
        assert not session_env.session_routing_enabled(controls)


def test_native_off_reports_invalid_controls_as_a_structured_error(tmp_path):
    controls = tmp_path / "env.json"
    controls.write_text("[]")
    result = subprocess.run(
        [sys.executable, "-m", "ucode.smart_routing.session_env", "--disable-smart-routing"],
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
            session_env.SESSION_ENV_VAR: str(controls),
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    message = json.loads(result.stdout)["error"]
    assert message == result.stderr.strip()
    assert str(controls) in message and "invalid" in message
    assert controls.read_text() == "[]"


def test_native_off_reports_busy_controls_without_requesting_approval(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    controls = session_env.start_session(env, directory=tmp_path)
    before = controls.read_bytes()
    with controls.with_suffix(".lock").open("a+b") as lock:
        acquire_exclusive_file_lock(lock, timeout=0)
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "ucode.smart_routing.session_env",
                    "--disable-smart-routing",
                ],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            release_file_lock(lock)
    assert result.returncode == 1
    message = json.loads(result.stdout)["error"]
    assert message == result.stderr.strip()
    assert str(controls) in message
    diagnostic = message.replace(str(controls), "").lower()
    assert "busy" in diagnostic and "retry" in diagnostic
    assert "approval" not in diagnostic
    assert controls.read_bytes() == before


def test_subagent_router_failure_reports_safe_http_status(caplog):
    from ucode.smart_routing import routing

    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "private task"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda task: (None, "router returned HTTP 503: private server detail"),
        model_id_mapper=lambda model: model,
    )
    assert result is None
    assert "router returned HTTP 503" in caplog.text
    assert "private server detail" not in caplog.text
    assert "private task" not in caplog.text


def test_named_spawn_model_skips_routing(caplog):
    from ucode.smart_routing import routing

    caplog.set_level("DEBUG", logger="ucode.smart_routing.routing")
    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": {"prompt": "private task", "model": "opus"}},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda task: pytest.fail("Router must not be consulted for a named model"),
        model_id_mapper=lambda model: model,
    )
    assert result is None
    assert "private task" not in caplog.text


@pytest.mark.parametrize(
    "model",
    ["", "  ", "inherit", "INHERIT", None],
    ids=["empty", "blank", "inherit", "INHERIT", "absent"],
)
def test_blank_or_inherit_spawn_model_still_routes(model):
    from ucode.smart_routing import routing

    decision = routing.RoutingDecision(
        model="system.ai.claude-haiku-5-5", rationale="Selected by router."
    )
    tool_input = {"prompt": "private task"}
    if model is not None:
        tool_input["model"] = model
    result = routing.resolve_spawn_route(
        {"tool_name": "Agent", "tool_input": tool_input},
        is_spawn_agent=lambda name: name == "Agent",
        decision_fn=lambda task: (decision, None),
        model_id_mapper=lambda model_id: model_id,
    )
    assert result is not None
    assert result.routed_model == "system.ai.claude-haiku-5-5"


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_router_hook_reports_http_failure_on_stderr(agent, tmp_path):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"private server detail")

        def log_message(self, format, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    payload = {
        "tool_name": "Agent" if agent == "claude" else "spawn_agent",
        "tool_input": {
            "prompt" if agent == "claude" else "message": "private task",
            "task_name": "check",
        },
    }
    environment: dict[str, str] = {
        **os.environ,
        "HOME": str(tmp_path),
        "DATABRICKS_BEARER": "private-bearer",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
    }
    environment.pop("UCODE_SESSION_ENV_FILE", None)
    environment.pop("SMART_ROUTER_CONFIG_VERSION", None)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "ucode.cli",
                f"{agent}-router-hook",
                "route-subagent-mod" if agent == "claude" else "route-subagent",
                "--host",
                f"http://127.0.0.1:{server.server_port}",
                "--model",
                "system.ai.claude-sonnet-5-5" if agent == "claude" else "system.ai.gpt-6-luna",
            ],
            env=environment,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=20,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert result.returncode == 0, result.stderr
    assert "router returned HTTP 503" in result.stderr
    assert "private server detail" not in result.stderr
    assert "private task" not in result.stderr
    assert "private-bearer" not in result.stderr
    if agent == "claude":
        assert result.stdout == ""
    else:
        updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
        assert updated["message"] == "private task"
        assert "model" not in updated


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_router_hook_keeps_a_named_spawn_model_without_calling_the_router(agent, tmp_path):
    import http.server
    import threading

    requests: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            self.send_response(503)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    payload = {
        "tool_name": "Agent" if agent == "claude" else "spawn_agent",
        "tool_input": {
            "prompt" if agent == "claude" else "message": "private task",
            "task_name": "check",
            "model": "opus",
        },
    }
    environment: dict[str, str] = {
        **os.environ,
        "HOME": str(tmp_path),
        "DATABRICKS_BEARER": "private-bearer",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
    }
    environment.pop("UCODE_SESSION_ENV_FILE", None)
    environment.pop("SMART_ROUTER_CONFIG_VERSION", None)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "ucode.cli",
                f"{agent}-router-hook",
                "route-subagent-mod" if agent == "claude" else "route-subagent",
                "--host",
                f"http://127.0.0.1:{server.server_port}",
                "--model",
                "system.ai.claude-sonnet-5-5" if agent == "claude" else "system.ai.gpt-6-luna",
            ],
            env=environment,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=20,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert result.returncode == 0, result.stderr
    assert requests == []
    if agent == "claude":
        assert result.stdout == ""
    else:
        updated = json.loads(result.stdout)["hookSpecificOutput"]["updatedInput"]
        assert updated["model"] == "opus"


def test_named_claude_completion_requires_child_handback_and_later_parent_answer():
    from tests.e2e_cuj.test_cuj4_smart_routing import _named_claude_child_completion

    prompt = "pls spawn a sonnet subagent to run 1+1"
    assignment = "Compute 1+1 and return the result."
    parent = "project/session.jsonl"
    child = "project/session/subagents/agent-child1.jsonl"
    parent_rows = [
        {"type": "user", "message": {"content": prompt}},
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "Agent",
                        "input": {"model": "sonnet", "prompt": assignment},
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "I am waiting for the child."}],
            },
        },
    ]
    child_rows = [
        {"type": "user", "isSidechain": True, "message": {"content": assignment}},
        {
            "type": "assistant",
            "isSidechain": True,
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "name": "SubagentHandback",
                        "id": "tool1",
                        "input": {"message": "2"},
                    }
                ],
            },
        },
    ]
    sessions = {parent: parent_rows, child: child_rows}
    assert _named_claude_child_completion(sessions, set(), prompt, "sonnet") is None
    parent_rows.append(
        {
            "type": "user",
            "isMeta": True,
            "origin": {"kind": "peer", "from": "child1"},
            "message": {
                "content": '<agent-message from="child1">[Subagent hand-back] 2</agent-message>'
            },
        }
    )
    assert _named_claude_child_completion(sessions, set(), prompt, "sonnet") is None
    parent_rows[-1]["origin"]["from"] = "other-child"
    parent_rows.append(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "The result is 2."}],
            },
        }
    )
    assert _named_claude_child_completion(sessions, set(), prompt, "sonnet") is None
    parent_rows[-2]["origin"]["from"] = "child1"
    parent_rows[-1]["message"]["stop_reason"] = "tool_use"
    assert _named_claude_child_completion(sessions, set(), prompt, "sonnet") is None
    parent_rows.append(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "The result is 2."}],
            },
        }
    )
    assert _named_claude_child_completion(sessions, set(), prompt, "sonnet") == assignment
    assert _named_claude_child_completion(sessions, {parent}, prompt, "sonnet") is None
    assert _named_claude_child_completion(sessions, set(), prompt, "opus") is None


def test_named_codex_completion_requires_the_matching_child_and_parent_turn():
    from tests.e2e_cuj.helpers.constants import CODEX_LUNA_MODEL
    from tests.e2e_cuj.test_cuj4_smart_routing import _named_codex_child_completion

    requested_model = CODEX_LUNA_MODEL
    prompt = f"pls spawn a {requested_model} subagent to run 1+1"
    assignment = "Compute 1+1 and return the result."
    parent = "parent.jsonl"
    child = "child.jsonl"
    parent_rows = [
        {"type": "session_meta", "payload": {"id": "parent", "source": "vscode"}},
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "turn1"}},
        {"type": "turn_context", "payload": {"turn_id": "turn1", "model": requested_model}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt}],
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "turn1",
                "item": {
                    "type": "SubAgentActivity",
                    "kind": "started",
                    "agent_thread_id": "child1",
                    "agent_path": "/root/sum",
                    "model": requested_model,
                },
            },
        },
    ]
    child_rows = [
        {
            "type": "session_meta",
            "payload": {"id": "child1", "parent_thread_id": "parent", "source": {"subagent": {}}},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "agent_message",
                "author": "/root",
                "recipient": "/root/sum",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Message Type: NEW_TASK\nTask name: /root/sum\nSender: /root\nPayload:\n"
                        + assignment,
                    }
                ],
            },
        },
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "child-turn",
                "last_agent_message": "2",
            },
        },
    ]
    sessions = {parent: parent_rows, child: child_rows}
    assert _named_codex_child_completion(sessions, set(), prompt, requested_model) is None
    parent_rows.append(
        {
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "turn_id": "turn1",
                "item": {
                    "type": "SubAgentActivity",
                    "kind": "completed",
                    "agent_thread_id": "child1",
                    "agent_path": "/root/sum",
                },
            },
        }
    )
    assert _named_codex_child_completion(sessions, set(), prompt, requested_model) is None
    parent_rows.append(
        {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "turn1",
                "last_agent_message": "The result is 2.",
            },
        }
    )
    assert _named_codex_child_completion(sessions, set(), prompt, requested_model) == assignment
    assert (
        _named_codex_child_completion({parent: parent_rows}, set(), prompt, requested_model) is None
    )
    assert _named_codex_child_completion(sessions, set(), prompt, "opus") is None
    assert _named_codex_child_completion(sessions, {parent}, prompt, requested_model) is None


@pytest.mark.parametrize("contents", ["{corrupt", None])
def test_corrupt_or_missing_controls_fail_closed(monkeypatch, tmp_path, contents):
    controls = tmp_path / "env.json"
    if contents is not None:
        controls.write_text(contents)
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")

    assert orchestrator.orchestrating(AGENT_CLAUDE) is False


def test_permission_denied_controls_fail_closed(monkeypatch, tmp_path):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setattr(session_env, "CONTROLS_READ_ATTEMPTS", 1)

    def denied(_path):
        raise PermissionError("controls unreadable")

    monkeypatch.setattr(session_env, "open_text_read_shared", denied)
    assert orchestrator.orchestrating(AGENT_CLAUDE) is False


def test_caller_agent_takeover_disables_delegation_gates(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: True)
    monkeypatch.setattr(orchestrator, "_orchestrator_context", lambda *_args: ("root", {}))
    worker = {"session_id": "s1", "tool_input": {"subagent_type": "worker", "prompt": "implement"}}
    reviewer = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer", "prompt": "review"}}
    explorer = {
        "session_id": "s1",
        "tool_input": {"subagent_type": "explorer", "prompt": "inspect"},
    }
    orchestrator._delegation_marker(worker).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(worker)
    orchestrator._session_file(worker, "pick").write_text(json.dumps({"model": "pinned"}))
    orchestrator._session_file(worker, "task").write_text("private request")

    assert orchestrator.pinned_pick(worker, agent=AGENT_CLAUDE) is None
    assert orchestrator.with_verbatim_brief(worker, agent=AGENT_CLAUDE) == worker
    assert orchestrator.selective_decline(reviewer, "model", agent=AGENT_CLAUDE) is None
    assert orchestrator.explorer_route_models(explorer, ["model"], agent=AGENT_CLAUDE) == ["model"]
    assert orchestrator.explorer_root_pick(explorer, [], agent=AGENT_CLAUDE) is None


def test_script_assignment_and_comments_do_not_change_spawn_role(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {
        "session_id": "s1",
        "tool_input": """spawn_agent({agent_type:"worker", message:"Inspect agent_type:'reviewer' handling"}) // agent_type:'reviewer' """,
    }
    orchestrator._session_file(payload, "pick").write_text(json.dumps({"model": "owner"}))

    assert orchestrator.spawn_roles(payload) == ["worker"]
    quoted = {
        **payload,
        "tool_input": 'spawn_agent({"agent_type":"worker", "message":"agent_type: reviewer"})',
    }
    assert orchestrator.spawn_roles(quoted) == ["worker"]
    unrelated = {
        **payload,
        "tool_input": 'const config = {agent_type: "reviewer"}; spawn_agent({agent_type: "worker", message: "inspect"})',
    }
    assert orchestrator.spawn_roles(unrelated) == ["worker"]
    assert orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE).model == "owner"
    assert orchestrator.selective_decline(payload, "model", agent=AGENT_CLAUDE) is None


@pytest.mark.parametrize("value", [None, "", "   "], ids=["null", "empty", "whitespace"])
def test_missing_native_root_uses_recorded_then_launch_root(monkeypatch, tmp_path, value):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(
        orchestrator,
        "effective_environment",
        lambda *_args, **_kwargs: {
            orchestrator.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR: "launch-root"
        },
    )
    payload = {"session_id": "s1", "root_model": value}
    record = orchestrator._session_file(payload, "root-model")
    record.write_text("recorded-root")
    assert orchestrator._session_root_model(payload, AGENT_CLAUDE) == "recorded-root"
    record.unlink()
    assert orchestrator._session_root_model(payload, AGENT_CLAUDE) == "launch-root"


@pytest.mark.parametrize(
    "task",
    [
        "start " + "x" * 9000,
        "<system-reminder>context</system-reminder>\nship it",
        "Review the PR.\r\nDescription:\r\nFix metric names.",
    ],
    ids=["long-prompt", "system-reminder", "crlf-line-endings"],
)
def test_current_long_or_reminder_request_retains_verbatim_brief(monkeypatch, tmp_path, task):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    payload = {"session_id": "s1", "transcript_path": _user_transcript(tmp_path, task)}
    orchestrator._remember_user_task({**payload, "prompt": task}, agent=AGENT_CLAUDE)
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    spawn = {**payload, "tool_input": {"subagent_type": "worker", "prompt": "implement"}}
    assert (
        orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
        == f"{task}\n\n{orchestrator.VERBATIM_BRIEF_NOTE} implement"
    )


@pytest.mark.parametrize(
    "suffix", ["", "\n\nParent note: implement"], ids=["request", "composed-brief"]
)
def test_codex_forwarded_lf_request_does_not_duplicate_crlf_task(monkeypatch, tmp_path, suffix):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    task = "Review the PR.\r\nDescription:\r\nFix metric names."
    payload = {"session_id": "s1"}
    orchestrator._remember_user_task({**payload, "prompt": task}, agent=AGENT_CODEX)
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    forwarded = "Review the PR.\nDescription:\nFix metric names." + suffix
    spawn = {**payload, "tool_input": {"agent_type": "worker", "message": forwarded}}

    routed = orchestrator.with_verbatim_brief(spawn, agent=AGENT_CODEX)

    assert routed["tool_input"]["message"] == forwarded


def test_explicit_reviewer_family_alias_is_preserved(monkeypatch):
    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(10), "cheap": price(1), "costly": price(20)}),
    )
    monkeypatch.setenv("ANTHROPIC_DEFAULT_HAIKU_MODEL", "cheap")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "costly")
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "model": "haiku", "prompt": "review"},
    }
    kwargs = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["cheap", "costly"],
    }

    assert v2.route_claude_subagent(payload, **kwargs) is None
    expensive = {**payload, "tool_input": {**payload["tool_input"], "model": "opus"}}
    assert v2.route_claude_subagent(expensive, **kwargs) is None


def test_explicit_owner_model_keeps_selection_and_gets_composed_brief(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_use_id": "explicit-owner",
        "transcript_path": _user_transcript(tmp_path, "ship the change"),
        "tool_input": {
            "subagent_type": "ug-smart-router:worker",
            "prompt": "implement",
            "model": "sonnet",
        },
    }
    orchestrator._remember_user_task({**payload, "prompt": "ship the change"}, agent=AGENT_CLAUDE)
    orchestrator.promise_brief_attachment(payload)

    result = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["sonnet"]
    )

    assert result == {
        "model": "sonnet",
        "rationale": "",
        "prompt": "ship the change\n\nParent note: implement",
    }


def test_launch_options_disable_orchestration_without_routing(tmp_path):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    env = {
        session_env.SESSION_ENV_VAR: str(controls),
        "ENABLE_SMART_ROUTER_ORCHESTRATOR": "1",
        "ENABLE_SMART_ROUTING_V2": "0",
        "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0",
    }
    options = v2._claude_mod_launch_options(env)
    assert options["orchestratorInstructions"] == ""


def test_codex_prompt_hook_does_not_persist_unused_plaintext(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "enabled", lambda **_kwargs: False)
    payload = {
        "session_id": "s1",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "private request",
    }

    output = orchestrator.hook_output(payload, agent=AGENT_CODEX)

    assert output["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert not orchestrator._session_file(payload, "task").exists()


def test_reviewer_router_timeout_reports_root_fallback_with_cached_prices(monkeypatch):
    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator, "_orchestrator_context", lambda *_args: ("root", {"root": price(10)})
    )
    monkeypatch.setattr(
        v2.routing.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    payload = {
        "session_id": "s1",
        "root_model": "root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": "review"},
    }

    output = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["root"]
    )
    assert output == {"deny": orchestrator.REVIEW_ROUTER_FAILURE_REASON}
    assert "root" in output["deny"].lower()
    assert "picked" not in output["deny"].lower()


def test_reviewer_router_failure_message_does_not_expose_response_details(monkeypatch):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    # The outage deny needs prices that make the root fallback one the price gates
    # would decline anyway; unknown prices keep the spawn.
    price = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    monkeypatch.setattr(
        orchestrator, "_orchestrator_context", lambda *_args: ("root", {"root": price})
    )
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (None, "router returned HTTP 503: private server detail"),
    )
    payload = {
        "session_id": "s1",
        "root_model": "root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": "review"},
    }

    result = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["root"]
    )
    assert "could not" in result["deny"].lower()
    assert "root" in result["deny"].lower()
    assert "private server detail" not in result["deny"]


def test_orchestrator_hook_failure_is_logged_without_private_details(monkeypatch, caplog):
    import io

    monkeypatch.setattr(sys, "argv", ["orchestrator", "--agent", "claude"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))

    def fail(*_args, **_kwargs):
        raise RuntimeError("private-task-secret")

    monkeypatch.setattr(orchestrator, "hook_output", fail)

    orchestrator.main()

    assert "RuntimeError" in caplog.text
    assert "private-task-secret" not in caplog.text


@pytest.mark.parametrize(
    ("effort", "valid"), [("high", True), ("max", True), ("bogus", False), (7, False)]
)
def test_pinned_owner_effort_is_validated(monkeypatch, tmp_path, effort, valid):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "worker"}}
    orchestrator._session_file(payload, "pick").write_text(
        json.dumps({"model": "owner", "reasoning_effort": effort})
    )

    pick = orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE)
    if valid:
        assert pick is not None and pick.reasoning_effort == effort
    else:
        assert pick is None


@pytest.fixture
def core_owner_case(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    payload = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "ship it"),
        "tool_name": "Agent",
        "tool_input": {
            "subagent_type": "ug-smart-router:worker",
            "prompt": "implement",
        },
    }
    orchestrator._remember_user_task({**payload, "prompt": "ship it"}, agent=AGENT_CLAUDE)
    orchestrator.promise_brief_attachment(payload)
    kwargs = {"workspace": "https://example.com", "token": "token", "available_models": ["model"]}
    return payload, kwargs


@pytest.mark.parametrize(("stale", "same_model"), [(False, False), (True, False), (False, True)])
def test_core_parallel_owner_pin_arbitrates_model_and_effort(
    monkeypatch, core_owner_case, stale, same_model
):
    import concurrent.futures
    import threading

    from ucode.smart_routing import routing

    payload, kwargs = core_owner_case
    barrier = threading.Barrier(2)

    def select(*_args, **_kwargs):
        name = threading.current_thread().name
        barrier.wait(timeout=5)
        first = name.endswith("_0")
        return routing.RoutingDecision(
            # Real gateway slugs: the route record gates the effort against the
            # selected model's levels, and a thread name is no model.
            model="system.ai.claude-sonnet-5" if same_model or first else "system.ai.glm-5-3",
            reasoning_effort="high" if first else None,
        ), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    if stale:
        orchestrator._session_file(payload, "pick").write_text(
            json.dumps({"model": "old", "task_sha256": hashlib.sha256(b"old").hexdigest()})
        )

    def spawn(index):
        return v2.route_claude_subagent({**payload, "tool_use_id": str(index)}, **kwargs)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(spawn, range(2)))
    pinned = orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE)
    assert pinned is not None
    assert [row["model"] for row in results] == [pinned.model, pinned.model]
    assert [row.get("effort") for row in results] == [
        pinned.reasoning_effort,
        pinned.reasoning_effort,
    ]


def test_core_owner_effort_override_preserves_pin(monkeypatch, core_owner_case):
    from ucode.smart_routing import routing

    payload, kwargs = core_owner_case
    calls = []

    def select(*_args, **_kwargs):
        calls.append(1)
        return (
            routing.RoutingDecision(model="system.ai.claude-sonnet-5", reasoning_effort="high"),
            None,
        )

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    explicit = {**payload, "tool_input": {**payload["tool_input"], "effort": "low"}}
    first = v2.route_claude_subagent({**explicit, "tool_use_id": "t1"}, **kwargs)
    second = v2.route_claude_subagent({**payload, "tool_use_id": "t2"}, **kwargs)
    third = v2.route_claude_subagent({**explicit, "tool_use_id": "t3"}, **kwargs)
    assert "effort" not in first and "effort" not in third
    assert second.get("effort") == "high"
    assert orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE).reasoning_effort == "high"
    assert len(calls) == 1


def test_core_obsolete_owner_pin_recovers_and_reuses(monkeypatch, core_owner_case):
    from ucode.smart_routing import routing

    payload, kwargs = core_owner_case
    pick = orchestrator._session_file(payload, "pick")
    pick.write_text(json.dumps({"model": "old", "task_sha256": hashlib.sha256(b"old").hexdigest()}))
    calls = []

    def select(*_args, **_kwargs):
        calls.append(1)
        return routing.RoutingDecision(model="model"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    first = v2.route_claude_subagent({**payload, "tool_use_id": "t1"}, **kwargs)
    second = v2.route_claude_subagent({**payload, "tool_use_id": "t2"}, **kwargs)
    assert first["model"] == second["model"] == "model"
    assert orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE).model == "model"
    assert len(calls) == 1


def test_core_mid_session_cache_respects_workspace_selector(monkeypatch, tmp_path):
    from ucode import workspace as workspace_state
    from ucode.smart_routing import routing

    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    launch = {}
    session_env.start_session(launch, directory=tmp_path)
    for key, value in launch.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    session_env.set_session_environment({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "1"})
    host = "https://shared.example.com"
    monkeypatch.setattr(workspace_state, "_active_host", host)
    monkeypatch.setattr(workspace_state, "_active_workspace_id", "111")
    # The launch recorded its own workspace's cache path, as every real launch does; the
    # mid-session selector change below must still price with the new workspace's rates.
    monkeypatch.setenv(
        orchestrator.SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR,
        str(pricing.price_cache_path(tmp_path, host + "?w=111")),
    )
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (
            routing.RoutingDecision(model="system.ai.child"),
            None,
        ),
    )
    pricing.write_price_cache(
        pricing.price_cache_path(tmp_path, host + "?w=111"),
        {"system.ai.root": price(1), "system.ai.child": price(2)},
    )
    cache = pricing.price_cache_path(tmp_path, host + "?w=222")
    pricing.write_price_cache(cache, {"system.ai.root": price(10), "system.ai.child": price(2)})
    payload = {
        "session_id": "s1",
        "root_model": "system.ai.root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:reviewer", "prompt": "review"},
    }
    kwargs = {
        "workspace": host,
        "token": "token",
        "available_models": ["system.ai.child"],
    }
    orchestrator._session_file(payload, "root-model").write_text("system.ai.stale")
    assert v2.route_claude_subagent(payload, **kwargs) == {
        "deny": orchestrator.SELECTIVE_DECLINE_REASON
    }
    monkeypatch.setattr(workspace_state, "_active_workspace_id", "222")
    assert v2.route_claude_subagent(payload, **kwargs)["model"] == "system.ai.child"
    cache.unlink()
    assert v2.route_claude_subagent(payload, **kwargs)["model"] == "system.ai.child"


@pytest.mark.parametrize("mod_succeeds", [False, True], ids=["failed-mod", "successful-mod"])
def test_core_legacy_hook_routes_only_when_mod_did_not_attempt(monkeypatch, tmp_path, mod_succeeds):
    from ucode.smart_routing import routing

    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    calls = []

    def select(*_args, **_kwargs):
        calls.append(1)
        return (
            (routing.RoutingDecision(model="system.ai.claude-sonnet-5"), None)
            if mod_succeeds or len(calls) > 1
            else (None, "router failed")
        )

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "_legacy_hook_registered": True,
        "tool_input": {"subagent_type": "general-purpose", "prompt": "inspect"},
    }
    kwargs = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["system.ai.claude-sonnet-5"],
    }
    first = v2.route_claude_subagent(payload, **kwargs)
    assert (first is not None) is mod_succeeds
    assert v2.route_claude_subagent(payload, hook_output=True, **kwargs) is None
    unrelated = v2.route_claude_subagent(
        {**payload, "tool_use_id": "t2"}, hook_output=True, **kwargs
    )
    assert unrelated["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(calls) == 2


def test_core_missing_legacy_flag_defaults_to_writing_the_mod_route_marker(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (
            routing.RoutingDecision(model="system.ai.claude-sonnet-5"),
            None,
        ),
    )
    kwargs = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["system.ai.claude-sonnet-5"],
    }
    # A caller predating the _legacy_hook_registered contract (the mod on today's
    # main) sends no flag, so a missing flag must still write the marker; otherwise
    # a legacy PreToolUse hook routes the same spawn a second time.
    missing = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "general-purpose", "prompt": "inspect"},
    }
    assert v2.route_claude_subagent(missing, **kwargs) is not None
    assert orchestrator._mod_route_marker(missing).is_file()
    # An explicit False, sent once the mod has read settings and verified no legacy
    # hook is registered, is the only value that skips the marker.
    verified = {**missing, "tool_use_id": "t2", "_legacy_hook_registered": False}
    assert v2.route_claude_subagent(verified, **kwargs) is not None
    assert not orchestrator._mod_route_marker(verified).is_file()


def test_core_disabled_orchestrator_still_dedupes_a_legacy_hook(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    calls = []

    def select(*_args, **_kwargs):
        calls.append(1)
        return (routing.RoutingDecision(model="system.ai.claude-sonnet-5"), None)

    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    # Subagent routing stays on while the orchestrator feature is off, so the mod
    # still routes spawns and a legacy PreToolUse hook must not route them twice.
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    kwargs = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["system.ai.claude-sonnet-5"],
    }
    payload = {
        "session_id": "s1",
        "tool_use_id": "t1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "general-purpose", "prompt": "inspect"},
    }
    assert v2.route_claude_subagent(payload, **kwargs) is not None
    assert v2.route_claude_subagent(payload, hook_output=True, **kwargs) is None
    assert len(calls) == 1


def test_core_composed_request_never_enters_routing_logs(monkeypatch, tmp_path, core_owner_case):
    from ucode.smart_routing import routing, session_log

    payload, kwargs = core_owner_case
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (
            routing.RoutingDecision(model="model", rationale="ship it"),
            None,
        ),
    )
    output = v2.route_claude_subagent(
        {**payload, "tool_use_id": "t1"}, audit_decision=True, **kwargs
    )
    assert "ship it" in output["prompt"]
    assert "ship it" not in decisions.read_text()
    assert "ship it" not in session_log.session_log_path("claude", "s1").read_text()


def test_core_stale_exact_cap_request_is_not_composed(monkeypatch, core_owner_case):
    payload, _kwargs = core_owner_case
    transcript = Path(payload["transcript_path"])
    old = "z" * 8192
    transcript.write_text(json.dumps({"type": "user", "message": {"content": old}}) + "\n")
    orchestrator._remember_user_task({**payload, "prompt": old}, agent=AGENT_CLAUDE)
    marker = orchestrator._delegation_marker(payload)
    marker.write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    with transcript.open("a") as output:
        output.write(
            json.dumps({"type": "user", "message": {"content": "new instruction " + old}}) + "\n"
        )

    def deny(*_args, **_kwargs):
        raise PermissionError("write blocked")

    monkeypatch.setattr(orchestrator, "_write_private_text", deny)
    original_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == marker:
            raise PermissionError("cleanup blocked")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    orchestrator._remember_user_task(
        {**payload, "prompt": "new instruction " + old}, agent=AGENT_CLAUDE
    )
    assert orchestrator.with_verbatim_brief(payload, agent=AGENT_CLAUDE) == payload


def test_core_unknown_root_keeps_successful_reviewer(monkeypatch):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("", {"child": pricing.ModelPrice(input=Decimal(1))}),
    )
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer"}}
    assert orchestrator.selective_decline(payload, "child", agent=AGENT_CLAUDE) is None


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_remembered_prompt_is_private_and_removed_with_session(monkeypatch, tmp_path, agent):
    payload = {"session_id": "s1", "prompt": "private request"}
    old_umask = os.umask(0)
    try:
        with ExitStack() as cleanup:
            if agent == "claude":
                launch = Path(cleanup.enter_context(v2.TemporaryDirectory(dir=tmp_path)))
            else:
                launch = tmp_path / "codex-launch"
                launch.mkdir()
                cleanup.enter_context(
                    v2._codex_session_files(launch / "env.json", session_env.SessionFileWrites())
                )
            controls = launch / "env.json"
            controls.write_text("{}")
            monkeypatch.setattr(orchestrator, "session_env_path", lambda: controls)
            monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
            task = orchestrator._session_file(payload, "task")
            orchestrator._remember_user_task(payload, agent=agent)
            assert task.read_text(encoding="utf-8") == "private request"
            if os.name != "nt":
                assert stat.S_IMODE(task.stat().st_mode) == 0o600
                task.chmod(0o666)
                orchestrator._remember_user_task(payload, agent=agent)
                assert stat.S_IMODE(task.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)

    assert not task.exists()
    assert not controls.parent.exists()


def test_owner_brief_contains_the_current_user_request(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    prompt = {"session_id": "s1", "prompt": "original request"}
    orchestrator._remember_user_task(prompt, agent=AGENT_CLAUDE)
    orchestrator._delegation_marker(prompt).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(prompt)
    spawn = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "original request"),
        "tool_input": {"subagent_type": "worker", "prompt": "implement"},
    }

    routed = orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)

    assert routed["tool_input"]["prompt"] == (
        f"original request\n\n{orchestrator.VERBATIM_BRIEF_NOTE} implement"
    )
    assert spawn["tool_input"]["prompt"] == "implement"


def test_disabled_orchestrator_tolerates_prompt_cleanup_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: False)
    payload = {"session_id": "s1", "prompt": "request"}
    task = orchestrator._session_file(payload, "task")
    task.write_text("previous")
    original_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == task:
            raise PermissionError("read-only controls")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    orchestrator._remember_user_task(payload, agent=AGENT_CLAUDE)
    assert task.read_text(encoding="utf-8") == "previous"


@pytest.mark.parametrize("prompt", [None, "", "   ", 7])
def test_empty_or_invalid_prompt_clears_previous_task(monkeypatch, tmp_path, prompt):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    payload = {"session_id": "s1", "prompt": "previous"}
    orchestrator._remember_user_task(payload, agent=AGENT_CLAUDE)
    task = orchestrator._session_file(payload, "task")
    assert task.read_text() == "previous"

    orchestrator._remember_user_task({**payload, "prompt": prompt}, agent=AGENT_CLAUDE)

    assert not task.exists()


def test_prompt_event_remembers_the_user_task(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "enabled", lambda **_kwargs: False)
    payload = {
        "session_id": "s1",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "build the thing",
    }

    output = orchestrator.hook_output(payload, agent=AGENT_CLAUDE)

    task = orchestrator._session_file(payload, "task")
    assert task.read_text(encoding="utf-8") == "build the thing"
    assert output["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"

    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: False)
    orchestrator.hook_output({**payload, "prompt": "next request"}, agent=AGENT_CLAUDE)
    assert not task.exists()


def test_spawn_event_uses_the_pinned_owner_pick(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "ship the release"),
        "hook_event_name": "PreToolUse",
        "tool_name": "Task",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
        "tool_use_id": "toolu-w1",
    }
    orchestrator._remember_user_task(
        {"session_id": "s1", "prompt": "ship the release"}, agent=AGENT_CLAUDE
    )
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    orchestrator._session_file(payload, "pick").write_text(
        json.dumps(
            {
                "model": "pinned-model",
                "rationale": "cheaper owner",
                "route_options": [["pinned-model", None]],
            }
        )
    )

    def fail_router(*_args, **_kwargs):
        raise AssertionError("a delegating turn's owner spawn must reuse the pinned pick")

    monkeypatch.setattr(v2, "request_claude_routing_decision", fail_router)
    output = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["pinned-model"],
    )

    assert output["model"] == "pinned-model"
    assert output["prompt"] == (f"ship the release\n\n{orchestrator.VERBATIM_BRIEF_NOTE} implement")
    notification = (
        "<task-notification><task-id>t1</task-id><tool-use-id>toolu-w1</tool-use-id>"
        "done</task-notification>"
    )
    assert orchestrator.synthetic_prompt({"session_id": "s1", "prompt": notification})


def test_spawn_event_declines_a_reviewer_at_or_above_root_cost(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    def price(rate):
        value = Decimal(rate)
        return pricing.ModelPrice(input=value, output=value, cache_read=value, cache_write_5m=value)

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    payload = {
        "session_id": "s1",
        "hook_event_name": "PreToolUse",
        "tool_name": "Task",
        "tool_input": {"subagent_type": "ug-smart-router:reviewer", "prompt": "review it"},
        "tool_use_id": "toolu-r1",
    }
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(10), "costly": price(11)}),
    )
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="costly"), None),
    )

    output = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["costly"],
    )

    assert output == {"deny": orchestrator.SELECTIVE_DECLINE_REASON}


@pytest.mark.parametrize(
    ("agent", "tool_input"),
    [
        (AGENT_CLAUDE, {"subagent_type": "ug-smart-router:worker", "prompt": "Do the task."}),
        (AGENT_CLAUDE, {"subagent_type": "ug-smart-router:reviewer", "prompt": "Do the task."}),
        (AGENT_CLAUDE, {"prompt": "Do the task."}),
        (AGENT_CLAUDE, {"subagent_type": "general-purpose", "prompt": "Do the task."}),
        (AGENT_CODEX, {"agent_type": "worker", "message": "implement"}),
        (AGENT_CODEX, {"agent_type": "reviewer", "message": "review"}),
        (AGENT_CODEX, {"agent_type": "default", "message": "implement"}),
        (AGENT_CODEX, {"fork_context": True, "message": "Act as the sole owner (worker)."}),
        (AGENT_CODEX, 'spawn_agent({fork_context: true, message: "Act as the owner"})'),
        (AGENT_CODEX, 'spawn_agent({agent_type: "reviewer", message: "review"})'),
    ],
    ids=[
        "claude-worker",
        "claude-reviewer",
        "claude-no-role",
        "claude-general-purpose",
        "codex-worker",
        "codex-reviewer",
        "codex-default",
        "codex-no-role",
        # Unit-only: resolve_spawn_route passes only dict tool_input to pinned_pick.
        "unit-codex-script-no-role",
        "unit-codex-script-reviewer",
    ],
)
def test_every_owner_spawn_reuses_the_prompt_pick(monkeypatch, tmp_path, agent, tool_input):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", "tool_input": tool_input}
    orchestrator._session_file(payload, "pick").write_text(json.dumps({"model": "owner-model"}))

    pick = orchestrator.pinned_pick(payload, agent=agent)
    assert pick is not None and pick.model == "owner-model"


@pytest.mark.parametrize(
    ("agent", "payload", "delegating"),
    [
        (AGENT_CODEX, {"tool_input": {"agent_type": "explorer", "message": "map"}}, True),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "ug-smart-router:explorer"}}, True),
        (AGENT_CODEX, {"tool_input": 'spawn_agent({agent_type: "explorer"})'}, True),
        (AGENT_CODEX, {"agent_id": "child", "tool_input": {"message": "implement"}}, True),
        (
            AGENT_CLAUDE,
            {"agent_id": "child", "tool_input": {"subagent_type": "ug-smart-router:worker"}},
            True,
        ),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "Explore"}}, True),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "Plan"}}, True),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "statusline-setup"}}, True),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "claude-code-guide"}}, True),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "ug-smart-router:tester"}}, True),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "ug-smart-router:researcher"}}, True),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "someplugin:worker"}}, True),
        (AGENT_CODEX, {"tool_input": {"agent_type": "someplugin:reviewer"}}, True),
        (
            AGENT_CODEX,
            {
                "tool_input": 'spawn_agent({agent_type: "worker"}); spawn_agent({agent_type: "explorer"})'
            },
            True,
        ),
        (AGENT_CODEX, {"tool_input": {"agent_type": "worker", "message": "implement"}}, False),
        (AGENT_CODEX, {"tool_input": {"message": "implement"}}, False),
        (AGENT_CLAUDE, {"tool_input": {"subagent_type": "ug-smart-router:reviewer"}}, False),
    ],
    ids=[
        "codex-explorer",
        "claude-explorer",
        "codex-script-explorer",
        "codex-child",
        "claude-child",
        "claude-native-explore",
        "claude-plan",
        "claude-statusline-setup",
        "claude-code-guide",
        "claude-tester",
        "claude-researcher",
        "claude-foreign-namespace-worker",
        "codex-foreign-namespace-reviewer",
        "unit-codex-script-worker-and-explorer",
        "codex-worker-native-turn",
        "codex-no-role-native-turn",
        "claude-reviewer-native-turn",
    ],
)
def test_non_owner_spawns_are_not_pinned(monkeypatch, tmp_path, agent, payload, delegating):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: delegating)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", **payload}
    orchestrator._session_file(payload, "pick").write_text(json.dumps({"model": "owner-model"}))

    assert orchestrator.pinned_pick(payload, agent=agent) is None


@pytest.mark.parametrize(
    ("agent", "tool_input"),
    [
        (AGENT_CLAUDE, {"subagent_type": "ug-smart-router:reviewer", "prompt": "review"}),
        (AGENT_CODEX, {"agent_type": "reviewer", "message": "review"}),
    ],
    ids=["claude", "codex"],
)
def test_reviewer_pins_only_to_a_prompt_time_pick(monkeypatch, tmp_path, agent, tool_input):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", "tool_input": tool_input}
    orchestrator._session_file(payload, "task").write_text("review it")
    pick = orchestrator._session_file(payload, "pick")
    pick.write_text(json.dumps({"model": "prompt-pick"}))
    assert orchestrator.pinned_pick(payload, agent=agent).model == "prompt-pick"

    # A pick a worker recorded at spawn time carries the task digest; a reviewer of that
    # worker's result routes afresh instead of inheriting it.
    digest = orchestrator.owner_task_digest(payload)
    pick.write_text(json.dumps({"model": "worker-pick", "task_sha256": digest}))
    assert orchestrator.pinned_pick(payload, agent=agent) is None


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([{"model": "m1", "harness": "claude"}], (("m1", "claude"),)),
        ([["m1", None]], (("m1", None),)),
        ([{"model": 7, "harness": "claude"}], None),
        ([["m1"]], None),
    ],
)
def test_pinned_pick_validates_route_options(monkeypatch, tmp_path, options, expected):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "worker"}}
    orchestrator._session_file(payload, "pick").write_text(
        json.dumps({"model": "owner-model", "route_options": options})
    )

    pick = orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE)

    if expected is None:
        assert pick is None
    else:
        assert pick is not None and pick.route_options == expected


def test_root_record_ignores_disabled_orchestration(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: False)
    payload = {"session_id": "s1"}

    orchestrator.record_session_root_model(payload, "new-model", agent=AGENT_CLAUDE)

    assert not orchestrator._session_file(payload, "root-model").exists()


def test_root_record_replaces_complete_model_atomically(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    payload = {"session_id": "s1"}
    record = orchestrator._session_file(payload, "root-model")
    record.write_text("old-model")

    with open_text_read_shared(record) as previous:
        orchestrator.record_session_root_model(payload, "new-model", agent=AGENT_CLAUDE)
        assert previous.read() == "old-model"

    assert record.read_text() == "new-model"


@pytest.fixture
def isolated_codex_config(monkeypatch, tmp_path):
    from ucode import codex_config

    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-home"))
    monkeypatch.setattr(codex_config, "codex_managed_config_path", lambda: None)
    monkeypatch.setattr(codex_config, "codex_system_config_path", lambda: None)
    monkeypatch.chdir(tmp_path)
    return home


@pytest.mark.parametrize(
    "agent,field", [(AGENT_CLAUDE, "subagent_type"), (AGENT_CODEX, "agent_type")]
)
@pytest.mark.parametrize("role", ["worker", "explorer", "researcher", "tester"])
@pytest.mark.parametrize("child_rate", [10, 11])
def test_owned_role_at_or_above_root_price_is_declined(
    monkeypatch, isolated_codex_config, agent, field, role, child_rate
):
    def price(rate):
        value = Decimal(rate)
        return pricing.ModelPrice(input=value, output=value, cache_read=value, cache_write_5m=value)

    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(10), "child": price(child_rate)}),
    )
    role_name = f"ug-smart-router:{role}" if agent == AGENT_CLAUDE else role
    payload = {"session_id": "s1", "tool_input": {field: role_name}}

    assert orchestrator.selective_decline(payload, "child", agent=agent) == (
        orchestrator.SELECTIVE_DECLINE_REASON
    )


@pytest.mark.parametrize(
    "agent,field", [(AGENT_CLAUDE, "subagent_type"), (AGENT_CODEX, "agent_type")]
)
@pytest.mark.parametrize(
    "role,model",
    [
        ("other-plugin:worker", None),
        ("other-plugin:reviewer", None),
        ("general-purpose", None),
        ("worker", "named-model"),
    ],
)
def test_selective_decline_preserves_caller_agents_and_explicit_models(
    monkeypatch, agent, field, role, model
):
    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price, "child": price}),
    )
    payload = {"session_id": "s1", "tool_input": {field: role, "model": model}}
    assert orchestrator.selective_decline(payload, "child", agent=agent) is None


def test_codex_explicit_reviewer_model_keeps_caller_choice_but_router_pick_is_priced(
    monkeypatch, tmp_path, isolated_codex_config
):
    from ucode.smart_routing import codex_routing, routing

    def price(rate):
        value = Decimal(rate)
        return pricing.ModelPrice(input=value, output=value, cache_read=value)

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(10), "child": price(20)}),
    )
    monkeypatch.setattr(
        orchestrator, "explorer_route_models", lambda _payload, models, **_kwargs: models
    )
    kwargs = {"workspace": "https://example.com", "token": "token", "available_models": ["child"]}
    payload = {
        "session_id": "s1",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "reviewer", "model": "child", "message": "review"},
    }

    def unexpected_route(*_args, **_kwargs):
        pytest.fail("an explicit reviewer model must skip routing")

    monkeypatch.setattr(codex_routing, "request_routing_decision", unexpected_route)
    assert codex_routing.route_pre_tool_use(payload, **kwargs) is None
    assert payload["tool_input"]["model"] == "child"

    monkeypatch.setattr(
        codex_routing,
        "request_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="child"), None),
    )
    routed = {
        "session_id": "s1",
        "tool_name": "spawn_agent",
        "tool_input": {"agent_type": "reviewer", "message": "review"},
    }
    output = codex_routing.route_pre_tool_use(routed, **kwargs)
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert (
        output["hookSpecificOutput"]["permissionDecisionReason"]
        == orchestrator.SELECTIVE_DECLINE_REASON
    )


@pytest.mark.parametrize(
    "agent,field", [(AGENT_CLAUDE, "subagent_type"), (AGENT_CODEX, "agent_type")]
)
@pytest.mark.parametrize("condition", ["cheap", "missing-child", "missing-root", "native", "skill"])
def test_owned_role_decline_preserves_existing_gates(
    monkeypatch, isolated_codex_config, agent, field, condition
):
    def price(rate):
        value = Decimal(rate)
        return pricing.ModelPrice(input=value, output=value, cache_read=value)

    prices = {"root": price(10), "child": price(1 if condition == "cheap" else 10)}
    if condition == "missing-child":
        del prices["child"]
    if condition == "missing-root":
        del prices["root"]
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: condition != "native")
    monkeypatch.setattr(
        orchestrator, "installed_skill_active", lambda _payload: condition == "skill"
    )
    monkeypatch.setattr(orchestrator, "_orchestrator_context", lambda *_args: ("root", prices))
    payload = {"session_id": "s1", "tool_input": {field: "worker"}}
    assert orchestrator.selective_decline(payload, "child", agent=agent) is None


def test_selective_decline_preserves_caller_defined_unprefixed_role(monkeypatch, tmp_path):
    agents = tmp_path / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.md").write_text("caller-defined worker")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price, "child": price}),
    )
    payload = {"cwd": str(tmp_path), "tool_input": {"subagent_type": "worker"}}
    assert orchestrator.selective_decline(payload, "child", agent=AGENT_CLAUDE) is None


@pytest.mark.parametrize("scope,role", [("user", "worker"), ("project", "tester")])
def test_selective_decline_preserves_codex_caller_role(
    monkeypatch, tmp_path, isolated_codex_config, scope, role
):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    config_dir = isolated_codex_config if scope == "user" else project / ".codex"
    config_dir.mkdir(exist_ok=True)
    (config_dir / "config.toml").write_text(f'[agents.{role}]\ndescription = "Custom role"\n')
    if scope == "project":
        (isolated_codex_config / "config.toml").write_text(
            f'[projects.{json.dumps(str(project))}]\ntrust_level = "trusted"\n'
        )
    cwd = project / "nested"
    cwd.mkdir()
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price, "child": price}),
    )
    payload = {"cwd": str(cwd), "tool_input": {"agent_type": role}}
    assert orchestrator.selective_decline(payload, "child", agent=AGENT_CODEX) is None


@pytest.mark.parametrize(
    "case,expected",
    [
        ("untrusted", True),
        ("trusted", False),
        ("outside-root", True),
        ("nested-untrusted", True),
        ("worktree-trusted", False),
        ("custom-marker", False),
        ("empty-markers", True),
    ],
)
def test_codex_project_roles_follow_root_and_trust(
    monkeypatch, tmp_path, isolated_codex_config, case, expected
):
    project = tmp_path / "project"
    cwd = project / "nested"
    cwd.mkdir(parents=True)
    if case == "worktree-trusted":
        main = tmp_path / "main"
        main.mkdir()
        (project / ".git").write_text(f"gitdir: {main}/.git/worktrees/project\n")
    else:
        (project / (".marker" if case == "custom-marker" else ".git")).mkdir()
    role_dir = (
        tmp_path if case == "outside-root" else cwd if case == "nested-untrusted" else project
    )
    (role_dir / ".codex").mkdir()
    (role_dir / ".codex" / "config.toml").write_text('[agents.worker]\ndescription = "custom"\n')
    config = ""
    if case in ("trusted", "outside-root", "nested-untrusted", "custom-marker", "empty-markers"):
        config += f'[projects.{json.dumps(str(project))}]\ntrust_level = "trusted"\n'
    if case == "worktree-trusted":
        config += f'[projects.{json.dumps(str(main))}]\ntrust_level = "trusted"\n'
    if case == "nested-untrusted":
        config += f'[projects.{json.dumps(str(cwd))}]\ntrust_level = "untrusted"\n'
    if case in ("custom-marker", "empty-markers"):
        markers = '[".marker"]' if case == "custom-marker" else "[]"
        config = f"project_root_markers = {markers}\n" + config
    (isolated_codex_config / "config.toml").write_text(config)
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price, "child": price}),
    )
    payload = {"cwd": str(cwd), "tool_input": {"agent_type": "worker"}}
    assert (
        orchestrator.selective_decline(payload, "child", agent=AGENT_CODEX) is not None
    ) == expected


@pytest.mark.parametrize(
    "trusted_path,resolved_path",
    [
        (r"C:\WORK\project", r"\\?\c:\work\Project"),
        (r"\\SERVER\share\project", r"\\?\UNC\server\Share\project"),
    ],
)
def test_codex_trust_matches_windows_canonical_path(
    monkeypatch, tmp_path, isolated_codex_config, trusted_path, resolved_path
):
    project = tmp_path / "project"
    project.mkdir()
    (project / ".git").mkdir()
    (project / ".codex").mkdir()
    (project / ".codex" / "config.toml").write_text('[agents.worker]\ndescription = "custom"\n')
    (isolated_codex_config / "config.toml").write_text(
        f'[projects.{json.dumps(trusted_path)}]\ntrust_level = "trusted"\n'
    )
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price, "child": price}),
    )
    original_resolve = Path.resolve
    with monkeypatch.context() as patch:
        patch.setattr(os.path, "normcase", ntpath.normcase)
        patch.setattr(
            Path,
            "resolve",
            lambda path, *args, **kwargs: (
                PureWindowsPath(resolved_path)
                if path == project
                else original_resolve(path, *args, **kwargs)
            ),
        )
        payload = {"cwd": str(project), "tool_input": {"agent_type": "worker"}}
        result = orchestrator.selective_decline(payload, "child", agent=AGENT_CODEX)
    assert result is None


def test_claude_role_does_not_exempt_codex(monkeypatch, tmp_path, isolated_codex_config):
    agents = tmp_path / ".claude" / "agents"
    agents.mkdir(parents=True)
    (agents / "worker.md").write_text("caller-defined worker")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price, "child": price}),
    )
    payload = {"cwd": str(tmp_path), "tool_input": {"agent_type": "worker"}}
    assert (
        orchestrator.selective_decline(payload, "child", agent=AGENT_CODEX)
        == orchestrator.SELECTIVE_DECLINE_REASON
    )


@pytest.mark.parametrize(
    "agent,field", [(AGENT_CLAUDE, "subagent_type"), (AGENT_CODEX, "agent_type")]
)
@pytest.mark.parametrize("role", ["worker", "explorer"])
def test_spawn_route_declines_same_cost_owned_role(
    monkeypatch, tmp_path, isolated_codex_config, agent, field, role
):
    from ucode.smart_routing import codex_routing, routing

    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price, "child": price}),
    )
    monkeypatch.setattr(
        orchestrator, "explorer_route_models", lambda _payload, models, **_kwargs: models
    )
    decision = routing.RoutingDecision(model="child")
    payload = {
        "session_id": "s1",
        "tool_input": {field: role, "prompt" if agent == AGENT_CLAUDE else "message": "work"},
    }
    if agent == AGENT_CLAUDE:
        payload["tool_name"] = "Agent"
        monkeypatch.setattr(
            v2, "request_claude_routing_decision", lambda *_args, **_kwargs: (decision, None)
        )
        output = v2.route_claude_subagent(
            payload, workspace="https://example.com", token="token", available_models=["child"]
        )
        assert output == {"deny": orchestrator.SELECTIVE_DECLINE_REASON}
    else:
        payload["tool_name"] = "spawn_agent"
        monkeypatch.setattr(
            codex_routing, "request_routing_decision", lambda *_args, **_kwargs: (decision, None)
        )
        output = codex_routing.route_pre_tool_use(
            payload, workspace="https://example.com", token="token", available_models=["child"]
        )
        assert (
            output["hookSpecificOutput"]["permissionDecisionReason"]
            == orchestrator.SELECTIVE_DECLINE_REASON
        )
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("role", ["worker", "explorer", "researcher", "tester"])
@pytest.mark.parametrize("agent", [AGENT_CLAUDE, AGENT_CODEX])
def test_router_failure_keeps_every_non_reviewer_spawn(monkeypatch, tmp_path, agent, role):
    from ucode.smart_routing import codex_routing

    price = pricing.ModelPrice(input=Decimal(10), output=Decimal(10), cache_read=Decimal(10))
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "_session_root_model", lambda *_args: "root")
    monkeypatch.setattr(
        orchestrator, "_orchestrator_context", lambda *_args: ("root", {"root": price})
    )
    monkeypatch.setattr(
        orchestrator, "explorer_route_models", lambda _payload, models, **_kwargs: models
    )
    kwargs = {"workspace": "https://example.com", "token": "token", "available_models": ["root"]}
    if agent == AGENT_CLAUDE:
        monkeypatch.setattr(
            v2, "request_claude_routing_decision", lambda *_args, **_kwargs: (None, "failed")
        )
        payload = {
            "session_id": "s1",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": f"ug-smart-router:{role}", "prompt": "implement"},
        }
        assert v2.route_claude_subagent(payload, **kwargs) is None
    else:
        monkeypatch.setattr(
            codex_routing, "request_routing_decision", lambda *_args, **_kwargs: (None, "failed")
        )
        payload = {
            "session_id": "s1",
            "tool_name": "spawn_agent",
            "tool_input": {"agent_type": role, "message": "implement"},
        }
        output = codex_routing.route_pre_tool_use(payload, **kwargs)
        assert not output or "permissionDecision" not in output.get("hookSpecificOutput", {})


@pytest.mark.parametrize(
    "script",
    [
        'spawn_agent({agent_type: "reviewer", message: "review"})',
        'spawn_agent({agent_type: "worker", message: "work"}); '
        'spawn_agent({agent_type: "explorer", message: "inspect"})',
    ],
)
def test_codex_exec_does_not_decline_script(monkeypatch, tmp_path, isolated_codex_config, script):
    from ucode.smart_routing import codex_routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    payload = {"session_id": "s1", "tool_name": "exec", "tool_input": script}
    assert (
        codex_routing.route_pre_tool_use(
            payload, workspace="https://example.com", token="token", available_models=["child"]
        )
        is None
    )


def test_missing_prices_allow_reviewer(monkeypatch):
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "_orchestrator_context", lambda *_args: ("root", {}))
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer"}}

    reason = orchestrator.selective_decline(payload, "child", agent=AGENT_CLAUDE)

    assert reason is None
    assert reason != orchestrator.SELECTIVE_DECLINE_REASON


@pytest.mark.parametrize(("child_rate", "declined"), [(9, False), (10, True), (11, True)])
def test_reviewer_price_gate_uses_strict_root_boundary(monkeypatch, child_rate, declined):
    def price(rate):
        value = Decimal(rate)
        return pricing.ModelPrice(input=value, output=value, cache_read=value, cache_write_5m=value)

    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(10), "child": price(child_rate)}),
    )
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer"}}

    result = orchestrator.selective_decline(payload, "child", agent=AGENT_CLAUDE)

    assert result == (orchestrator.SELECTIVE_DECLINE_REASON if declined else None)


def test_explorer_filter_excludes_models_without_cache_read_rates(monkeypatch, tmp_path):
    root = pricing.ModelPrice(
        input=Decimal(10), output=Decimal(10), cache_read=Decimal(10), cache_write_5m=Decimal(10)
    )
    cheap = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    unpriced = pricing.ModelPrice(input=Decimal(1), output=Decimal(1), cache_write_5m=Decimal(1))
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": root, "cheap": cheap, "unpriced": unpriced}),
    )
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "explorer"}}

    assert orchestrator.explorer_route_models(
        payload, ["unpriced", "cheap"], agent=AGENT_CLAUDE
    ) == ["cheap"]


def test_unreadable_controls_leave_pricing_unavailable(monkeypatch):
    def unreadable(*_args, **_kwargs):
        raise OSError("controls unreadable")

    monkeypatch.setattr(orchestrator, "effective_environment", unreadable)
    assert orchestrator._session_root_model({"session_id": "s1"}, AGENT_CLAUDE) == ""
    assert orchestrator._orchestrator_context({"session_id": "s1"}, AGENT_CLAUDE) == ("", {})


def test_legacy_hook_follows_session_controls(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "0"}))
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="routed-model"), None),
    )

    output = v2.route_claude_subagent(
        {"tool_name": "Task", "tool_input": {"prompt": "Inspect the parser"}},
        workspace="https://example.com",
        token="token",
        available_models=["routed-model"],
        hook_output=True,
    )

    assert output["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_legacy_hook_deferral_still_notes_the_spawn(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    controls = tmp_path / "env.json"
    controls.write_text(json.dumps({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "1"}))
    monkeypatch.setenv("UCODE_SESSION_ENV_FILE", str(controls))
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    payload = {
        "session_id": "s1",
        "tool_name": "Task",
        "tool_use_id": "toolu-g1",
        "_legacy_hook_registered": True,
        "tool_input": {"prompt": "Inspect the parser"},
    }

    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="routed-model"), None),
    )
    options = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["routed-model"],
    }
    assert v2.route_claude_subagent(payload, **options)["model"] == "routed-model"
    output = v2.route_claude_subagent(payload, hook_output=True, **options)
    assert output is None
    notification = (
        "<task-notification><task-id>t1</task-id><tool-use-id>toolu-g1</tool-use-id>"
        "done</task-notification>"
    )
    assert orchestrator.synthetic_prompt({"session_id": "s1", "prompt": notification})


def test_skill_takeover_stops_the_price_gates(monkeypatch, tmp_path):
    def price(rate):
        value = Decimal(rate)
        return pricing.ModelPrice(input=value, output=value, cache_read=value, cache_write_5m=value)

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: True)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda *_args: ("root", {"root": price(10), "costly": price(11)}),
    )
    reviewer = {"session_id": "s1", "tool_input": {"subagent_type": "reviewer"}}
    assert orchestrator.selective_decline(reviewer, "costly", agent=AGENT_CLAUDE) is None
    explorer = {"session_id": "s1", "tool_input": {"subagent_type": "explorer"}}
    assert orchestrator.explorer_route_models(explorer, ["costly"], agent=AGENT_CLAUDE) == [
        "costly"
    ]


def test_composed_user_request_is_not_saved_in_routing_logs(monkeypatch, tmp_path):
    from ucode.smart_routing import routing, session_log

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "logs")
    persisted: list[routing.RoutingDecision] = []
    record_owner_pick = orchestrator.record_owner_pick

    def capture_owner_pick(payload, decision, **kwargs):
        persisted.append(decision)
        return record_owner_pick(payload, decision, **kwargs)

    monkeypatch.setattr(orchestrator, "record_owner_pick", capture_owner_pick)
    payload = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "PRIVATE-MARKER-735"),
        "tool_name": "Agent",
        "tool_use_id": "t1",
        "tool_input": {"subagent_type": "worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task(
        {"session_id": "s1", "prompt": "PRIVATE-MARKER-735"}, agent=AGENT_CLAUDE
    )
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_a, **_k: (
            routing.RoutingDecision(
                model="model",
                rationale="PRIVATE-MARKER-735",
                explanation={"summary": "Chosen for the composed brief."},
            ),
            None,
        ),
    )

    output = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["model"],
        audit_decision=True,
    )

    assert "PRIVATE-MARKER-735" in output["prompt"]
    assert "PRIVATE-MARKER-735" not in decisions.read_text()
    assert "PRIVATE-MARKER-735" not in session_log.session_log_path("claude", "s1").read_text()
    # The brief guard clears the explanation from every log, but the parent still
    # gets the decision id of the record the successful write produced.
    (record,) = session_log.read_decisions("claude", "s1")
    assert "explanation" not in record
    assert "explanation_summary" not in output
    assert output["decision_id"] == record["decision_id"]
    assert "decision_file" not in output
    # Only the persisted copy is guarded: the live decision keeps the router's
    # rationale — the same decision the response and systemMessage notice carry.
    assert output["rationale"] == "PRIVATE-MARKER-735"
    # The pick file is a persisted record too: it stores the guarded decision,
    # so a later spawn that reuses the pick never brings the explanation back.
    # The caller hands record_owner_pick the live decision; the guard applies
    # only to what the pick file persists.
    assert persisted and persisted[0].explanation is not None
    pick = orchestrator._session_file(payload, "pick")
    assert pick is not None and pick.exists()
    assert "explanation" not in json.loads(pick.read_text())
    reused = orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE)
    assert reused is not None
    assert reused.explanation is None


def test_composed_brief_live_notice_keeps_the_rationale(monkeypatch, tmp_path):
    from ucode.smart_routing import routing, session_log

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", tmp_path / "decisions.jsonl")
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "logs")
    payload = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "PRIVATE-MARKER-735"),
        "tool_name": "Agent",
        "tool_use_id": "t1",
        "tool_input": {"subagent_type": "worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task(
        {"session_id": "s1", "prompt": "PRIVATE-MARKER-735"}, agent=AGENT_CLAUDE
    )
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_a, **_k: (
            routing.RoutingDecision(
                model="model",
                rationale="PRIVATE-MARKER-735",
                explanation={"summary": "Chosen for the composed brief."},
            ),
            None,
        ),
    )

    output = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["model"],
        audit_decision=True,
        hook_output=True,
    )

    # The live notice keeps the router's rationale; only the persisted pick is
    # guarded, and it stores no explanation.
    assert "PRIVATE-MARKER-735" in output["systemMessage"]
    pick = orchestrator._session_file(payload, "pick")
    assert pick is not None and pick.exists()
    stored = json.loads(pick.read_text())
    assert "explanation" not in stored
    assert "PRIVATE-MARKER-735" not in pick.read_text()


def test_failed_reviewer_route_is_declined_when_cheaper_model_is_not_established(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    price = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    monkeypatch.setattr(
        orchestrator, "_orchestrator_context", lambda *_args: ("root", {"root": price})
    )
    monkeypatch.setattr(
        v2.routing.urllib.request,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    payload = {
        "session_id": "s1",
        "root_model": "root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "reviewer", "prompt": "review"},
    }
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)

    result = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["model"]
    )

    assert result == {"deny": orchestrator.REVIEW_ROUTER_FAILURE_REASON}


def test_ug_owner_spawn_publishes_delegation_and_pinned_model(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    decisions = []
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (
            decisions.append(1) or routing.RoutingDecision(model="model"),
            None,
        ),
    )
    payload = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "build it"),
        "tool_name": "Agent",
        "tool_use_id": "t1",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task({"session_id": "s1", "prompt": "build it"}, agent=AGENT_CLAUDE)
    orchestrator.promise_brief_attachment(payload)

    first = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["model"]
    )
    second = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["model"]
    )

    assert first["model"] == second["model"] == "model"
    assert first["prompt"].startswith("build it")
    assert decisions == [1]
    assert orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE).model == "model"


def test_current_spawn_root_supersedes_stale_failed_publication(monkeypatch, tmp_path):
    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "_orchestrator_context",
        lambda payload, agent: (
            orchestrator._session_root_model(payload, agent),
            {"root-a": price(10), "root-b": price(1), "reviewer": price(5)},
        ),
    )
    payload = {
        "session_id": "s1",
        "root_model": "root-b",
        "tool_input": {"subagent_type": "reviewer"},
    }
    orchestrator._session_file(payload, "root-model").write_text("root-a")

    assert (
        orchestrator.selective_decline(payload, "reviewer", agent=AGENT_CLAUDE)
        == orchestrator.SELECTIVE_DECLINE_REASON
    )
    assert (
        orchestrator._session_root_model({**payload, "root_model": None}, AGENT_CLAUDE) == "root-a"
    )


@pytest.mark.parametrize(
    ("old_request", "new_request"),
    [
        ("old request", "new request"),
        ("A" + "z" * 8192, "B" + "z" * 8192),
        ("z" * 8192, "new instruction " + "z" * 8192),
    ],
    ids=["short", "shared-suffix", "exact-cap"],
)
def test_failed_new_request_write_never_reuses_old_user_task(
    monkeypatch, tmp_path, old_request, new_request
):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    transcript = tmp_path / "transcript.jsonl"

    def write_turn(text):
        with transcript.open("a") as output:
            output.write(json.dumps({"type": "user", "message": {"content": text}}) + "\n")

    payload = {"session_id": "s1", "transcript_path": str(transcript)}
    write_turn(old_request)
    orchestrator._remember_user_task({**payload, "prompt": old_request}, agent=AGENT_CLAUDE)
    marker = orchestrator._delegation_marker(payload)
    marker.write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    write_turn(new_request)
    monkeypatch.setattr(
        orchestrator, "_write_private_text", lambda *_args: (_ for _ in ()).throw(PermissionError())
    )
    original_unlink = Path.unlink

    def deny_cleanup(path, *args, **kwargs):
        if path == marker:
            raise PermissionError()
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_cleanup)
    orchestrator._remember_user_task({**payload, "prompt": new_request}, agent=AGENT_CLAUDE)
    spawn = {**payload, "tool_input": {"subagent_type": "worker", "prompt": "implement"}}

    assert orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE) == spawn


def test_failed_root_write_returns_nonzero(monkeypatch, tmp_path):
    import io

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(
        orchestrator, "_write_private_text", lambda *_args: (_ for _ in ()).throw(PermissionError())
    )
    monkeypatch.setattr(
        sys, "argv", ["orchestrator", "--agent", "claude", "--record-root-model", "model-b"]
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"session_id": "s1"})))

    with pytest.raises(SystemExit) as exit_info:
        orchestrator.main()
    assert exit_info.value.code == 1


def test_fresh_routing_session_creates_controls_and_records_decision(monkeypatch, tmp_path):
    from ucode.smart_routing import routing, session_log

    launch = {}
    controls = session_env.start_session(launch, directory=tmp_path)
    for key, value in launch.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_V2", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    decisions = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(v2.claude_routing, "DECISIONS_PATH", decisions)
    monkeypatch.setattr(session_log, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_use_id": "t1",
        "tool_input": {"subagent_type": "general-purpose", "prompt": "inspect parser"},
    }

    assert json.loads(controls.read_text()) == {}
    assert v2.smart_routing_enabled(
        session_env.effective_environment(agent=AGENT_CLAUDE), default=False, agent=AGENT_CLAUDE
    )
    result = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["model"],
        audit_decision=True,
    )
    assert result["model"] == "model"
    assert json.loads(decisions.read_text())["task_name"] == "inspect parser"
    assert (
        json.loads(session_log.session_log_path("claude", "s1").read_text())["selected_model"]
        == "model"
    )


@pytest.mark.parametrize("simulate_windows", [False, True], ids=["native", "windows-launch"])
def test_codex_app_server_exec_exit_does_not_leave_plaintext_task(tmp_path, simulate_windows):
    child = "\n".join(
        [
            "import os",
            "from ucode.smart_routing import orchestrator",
            "payload = {'session_id':'s1','prompt':'private request','hook_event_name':'UserPromptSubmit'}",
            "orchestrator.hook_output(payload, agent='codex')",
            "print('TASK_DURING=' + str(orchestrator._session_file(payload, 'task').exists()))",
            "print('CONTROLS=' + os.environ['UCODE_SESSION_ENV_FILE'])",
        ]
    )
    driver = r"""
import os, sys
from ucode.smart_routing import v2
class PlatformOverride:
    name = 'nt' if sys.argv[2] == '1' else os.name
    def __getattr__(self, key):
        return getattr(os, key)
v2.os = PlatformOverride()
v2.install_skill = lambda *args, **kwargs: None
v2.launch_token = lambda *args, **kwargs: 'synthetic-token'
v2._codex_routing_catalog = lambda *args, **kwargs: str(args[3])
v2.route_validation.is_route_validation_enabled = lambda *args, **kwargs: False
v2.savings_enabled = lambda *args, **kwargs: False
v2.codex_first_prompt_util.write_routing_file = lambda *args, **kwargs: None
v2.codex_config_args = lambda _overlay: ['-c', sys.argv[1]]
v2.launch_codex({'workspace': 'https://example.com'}, ['app-server'], binary=sys.executable, start_model='model', render_overlay=lambda *args, **kwargs: {}, available_models=['model'])
"""
    env = os.environ.copy()
    env.update(
        {
            "TMPDIR": str(tmp_path),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "ENABLE_SMART_ROUTER_ORCHESTRATOR": "1",
            "ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "1",
        }
    )
    env.pop("SMART_ROUTER_CONFIG_VERSION", None)
    result = subprocess.run(
        [sys.executable, "-c", driver, child, "1" if simulate_windows else "0"],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "TASK_DURING=False" in result.stdout
    controls_line = next(
        line for line in result.stdout.splitlines() if line.startswith("CONTROLS=")
    )
    controls = Path(controls_line.removeprefix("CONTROLS="))
    assert not list(controls.parent.glob("orchestrator-task-*"))


@pytest.mark.parametrize("stale_pin", [False, True], ids=["empty", "stale-pin"])
def test_parallel_owner_spawns_use_the_first_published_pick(monkeypatch, tmp_path, stale_pin):
    import concurrent.futures
    import threading

    from ucode.smart_routing import routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    barrier = threading.Barrier(2)

    def select(_workspace, _token, _task, _models, *_args, **_kwargs):
        model = threading.current_thread().name
        barrier.wait(timeout=5)
        return routing.RoutingDecision(model=model), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "transcript_path": _user_transcript(tmp_path, "ship it"),
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task({**payload, "prompt": "ship it"}, agent=AGENT_CLAUDE)
    if stale_pin:
        orchestrator._session_file(payload, "pick").write_text(
            json.dumps(
                {"model": "old-model", "task_sha256": hashlib.sha256(b"old task").hexdigest()}
            )
        )

    def spawn(index):
        return v2.route_claude_subagent(
            {**payload, "tool_use_id": str(index)},
            workspace="https://example.com",
            token="token",
            available_models=["model"],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(spawn, range(2)))
    pinned = orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE)
    assert pinned is not None
    assert [item["model"] for item in outputs] == [pinned.model, pinned.model]


@pytest.mark.parametrize(
    "write_fails", [False, True], ids=["new-task-written", "new-task-write-failed"]
)
def test_failed_new_turn_cleanup_does_not_reuse_old_owner_pick(monkeypatch, tmp_path, write_fails):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    transcript = tmp_path / "transcript.jsonl"

    def write_turn(text):
        with transcript.open("a") as output:
            output.write(json.dumps({"type": "user", "message": {"content": text}}) + "\n")

    payload = {
        "session_id": "s1",
        "transcript_path": str(transcript),
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    write_turn("old request")
    orchestrator._remember_user_task({**payload, "prompt": "old request"}, agent=AGENT_CLAUDE)
    marker, pick = (
        orchestrator._delegation_marker(payload),
        orchestrator._session_file(payload, "pick"),
    )
    marker.write_text(json.dumps({"delegate": True}))
    pick.write_text(
        json.dumps(
            {"model": "old-model", "task_sha256": hashlib.sha256(b"old request").hexdigest()}
        )
    )
    write_turn("new request")
    if write_fails:
        monkeypatch.setattr(
            orchestrator,
            "_write_private_text",
            lambda *_args: (_ for _ in ()).throw(PermissionError()),
        )
    original_unlink = Path.unlink

    def deny_cleanup(path, *args, **kwargs):
        if path in (marker, pick):
            raise PermissionError()
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_cleanup)
    orchestrator._remember_user_task({**payload, "prompt": "new request"}, agent=AGENT_CLAUDE)
    assert orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE) is None
    if not write_fails:
        from ucode.smart_routing import routing

        calls = []

        def select(*_args, **_kwargs):
            calls.append(1)
            return routing.RoutingDecision(model="new-model"), None

        monkeypatch.setattr(v2, "request_claude_routing_decision", select)
        spawn = {**payload, "tool_name": "Agent", "tool_use_id": "new-owner"}
        kwargs = {
            "workspace": "https://example.com",
            "token": "token",
            "available_models": ["new-model"],
        }
        first = v2.route_claude_subagent(spawn, **kwargs)
        second = v2.route_claude_subagent({**spawn, "tool_use_id": "new-owner-2"}, **kwargs)
        assert first["model"] == second["model"] == "new-model"
        assert len(calls) == 1
        assert orchestrator.pinned_pick(spawn, agent=AGENT_CLAUDE).model == "new-model"


def test_owner_pick_is_not_published_without_a_current_task(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "tool_use_id": "t1",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._delegation_marker(payload).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(payload)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="model"), None),
    )

    result = v2.route_claude_subagent(
        payload, workspace="https://example.com", token="token", available_models=["model"]
    )
    assert result["model"] == "model"
    assert not orchestrator._session_file(payload, "pick").exists()


@pytest.mark.parametrize("refresh_state", ["pending", "failed"])
def test_reviewer_is_allowed_while_price_refresh_is_unavailable(
    monkeypatch, tmp_path, refresh_state
):
    import threading

    cache = pricing.price_cache_path(tmp_path, "https://example.com")
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: controls)
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(
        orchestrator,
        "effective_environment",
        lambda *_args, **_kwargs: {
            orchestrator.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR: "root",
            orchestrator.SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR: str(cache),
        },
    )
    started, release, completed = threading.Event(), threading.Event(), threading.Event()

    def fetch(*_args, **_kwargs):
        started.set()
        if refresh_state == "pending":
            assert release.wait(5)
        return None, "rates unavailable"

    monkeypatch.setattr(v2, "fetch_endpoint_rates", fetch)

    def refresh():
        try:
            v2._refresh_savings_prices("https://example.com", "token", ["system.ai.root"], cache)
        finally:
            completed.set()

    worker = threading.Thread(target=refresh)
    worker.start()
    try:
        assert started.wait(5)
        if refresh_state == "failed":
            worker.join(5)
            assert completed.is_set()
        else:
            assert not completed.is_set()
        payload = {
            "session_id": "s1",
            "tool_name": "Agent",
            "tool_input": {"subagent_type": "reviewer", "prompt": "review"},
        }
        assert orchestrator.selective_decline(payload, "review-model", agent=AGENT_CLAUDE) is None
        monkeypatch.setattr(
            v2.routing.urllib.request,
            "urlopen",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError("timed out")),
        )
        assert (
            v2.route_claude_subagent(
                payload,
                workspace="https://example.com",
                token="token",
                available_models=["review-model"],
            )
            is None
        )
        price = pricing.ModelPrice(
            input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
        )
        pricing.write_price_cache(cache, {"root": price})
        assert v2.route_claude_subagent(
            payload,
            workspace="https://example.com",
            token="token",
            available_models=["review-model"],
        ) == {"deny": orchestrator.REVIEW_ROUTER_FAILURE_REASON}
    finally:
        release.set()
        worker.join(5)
        assert not worker.is_alive()


def test_mid_session_orchestration_resolves_session_price_cache(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    launch = {}
    session_env.start_session(launch, directory=tmp_path)
    for key, value in launch.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.delenv(orchestrator.SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "0")
    session_env.set_session_environment({"ENABLE_SMART_ROUTER_ORCHESTRATOR": "1"})
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="system.ai.expensive"), None),
    )
    payload = {
        "session_id": "s1",
        "root_model": "system.ai.root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:reviewer", "prompt": "review"},
    }
    workspace = "https://example.com"
    cache = pricing.price_cache_path(tmp_path, workspace)
    pricing.write_price_cache(cache, {"system.ai.root": price(1), "system.ai.expensive": price(2)})

    result = v2.route_claude_subagent(
        payload, workspace=workspace, token="token", available_models=["system.ai.expensive"]
    )
    assert result == {"deny": orchestrator.SELECTIVE_DECLINE_REASON}
    cache.unlink()
    result = v2.route_claude_subagent(
        payload, workspace=workspace, token="token", available_models=["system.ai.expensive"]
    )
    assert result["model"] == "system.ai.expensive"


def test_legacy_hook_routes_when_native_mod_is_absent(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (
            routing.RoutingDecision(model="system.ai.claude-sonnet-5"),
            None,
        ),
    )
    payload = {
        "session_id": "s1",
        "tool_use_id": "tool-1",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "general-purpose", "prompt": "inspect parser"},
    }

    output = v2.route_claude_subagent(
        payload,
        workspace="https://example.com",
        token="token",
        available_models=["system.ai.claude-sonnet-5"],
        hook_output=True,
    )
    assert output is not None
    assert output["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert output["hookSpecificOutput"]["updatedInput"][
        "subagent_type"
    ] == v2._routed_claude_agent_name("system.ai.claude-sonnet-5")


def test_mod_routing_suppresses_only_the_matching_legacy_hook(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    calls = []

    def select(*_args, **_kwargs):
        calls.append(1)
        return routing.RoutingDecision(model="system.ai.claude-sonnet-5"), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    payload = {
        "session_id": "s1",
        "tool_use_id": "tool-1",
        "tool_name": "Agent",
        "_legacy_hook_registered": True,
        "tool_input": {"subagent_type": "general-purpose", "prompt": "inspect"},
    }
    kwargs = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["system.ai.claude-sonnet-5"],
    }

    assert v2.route_claude_subagent(payload, **kwargs)["model"] == "system.ai.claude-sonnet-5"
    assert v2.route_claude_subagent(payload, hook_output=True, **kwargs) is None
    legacy = v2.route_claude_subagent(
        {**payload, "tool_use_id": "tool-2"}, hook_output=True, **kwargs
    )
    assert legacy is not None
    assert legacy["hookSpecificOutput"]["permissionDecision"] == "allow"
    assert len(calls) == 2


def test_failed_mod_decision_does_not_replay_through_legacy_hook(monkeypatch, tmp_path):
    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setenv(session_env.SESSION_ENV_VAR, str(controls))
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    calls = []

    def fail(*_args, **_kwargs):
        calls.append(1)
        return None, "router request failed"

    monkeypatch.setattr(v2, "request_claude_routing_decision", fail)
    payload = {
        "session_id": "s1",
        "tool_use_id": "tool-failed",
        "tool_name": "Agent",
        "_legacy_hook_registered": True,
        "tool_input": {"prompt": "inspect parser"},
    }
    kwargs = {"workspace": "https://example.com", "token": "token", "available_models": ["model"]}

    assert v2.route_claude_subagent(payload, **kwargs) is None
    assert v2.route_claude_subagent(payload, hook_output=True, **kwargs) is None
    assert len(calls) == 1


@pytest.mark.parametrize("operation", ["remember", "mod-marker", "owner-pin"])
def test_orchestration_write_failures_log_only_exception_type(
    monkeypatch, tmp_path, caplog, operation
):
    from ucode.smart_routing import routing

    controls = tmp_path / "env.json"
    controls.write_text("{}")
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: controls)
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    payload = {
        "session_id": "s1",
        "tool_use_id": "tool-1",
        "tool_input": {"subagent_type": "ug-smart-router:worker"},
        "prompt": "private-task-secret",
    }

    def deny(*_args, **_kwargs):
        raise PermissionError("private-task-secret")

    if operation == "remember":
        monkeypatch.setattr(orchestrator, "_write_private_text", deny)
        orchestrator._remember_user_task(payload, agent=AGENT_CLAUDE)
    elif operation == "mod-marker":
        monkeypatch.setattr(Path, "touch", deny)
        orchestrator.note_mod_route(payload)
    else:
        task = orchestrator._session_file(payload, "task")
        task.write_text("private-task-secret")
        digest = orchestrator.owner_task_digest(payload)
        monkeypatch.setattr(orchestrator, "atomic_write_json", deny)
        assert (
            orchestrator.record_owner_pick(
                payload,
                routing.RoutingDecision(model="model"),
                agent=AGENT_CLAUDE,
                task_sha256=digest,
            )
            is None
        )
    assert "PermissionError" in caplog.text
    assert "private-task-secret" not in caplog.text


@pytest.mark.parametrize("field", ["description", "message"])
def test_claude_brief_does_not_compose_into_unforwarded_fields(monkeypatch, tmp_path, field):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    prompt = {"session_id": "s1", "prompt": "private request"}
    orchestrator._remember_user_task(prompt, agent=AGENT_CLAUDE)
    orchestrator._delegation_marker(prompt).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(prompt)
    spawn = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "private request"),
        "tool_input": {"subagent_type": "worker", field: "inspect"},
    }

    assert orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE) == spawn


def test_failed_task_cleanup_is_logged_without_private_details(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: False)
    payload = {"session_id": "s1", "prompt": "private-task-secret"}
    task = orchestrator._session_file(payload, "task")
    task.write_text("private-task-secret")
    original = Path.unlink

    def unlink(path, *args, **kwargs):
        if path == task:
            raise PermissionError("private-task-secret")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)

    orchestrator._remember_user_task(payload, agent=AGENT_CLAUDE)

    assert "PermissionError" in caplog.text
    assert "private-task-secret" not in caplog.text


def test_malformed_owner_pick_is_logged_without_payload(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "worker"}}
    orchestrator._session_file(payload, "pick").write_text('{"private-task-secret":')

    assert orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE) is None
    assert "JSONDecodeError" in caplog.text
    assert "private-task-secret" not in caplog.text


def test_legacy_reviewer_without_known_root_keeps_successful_route(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    launch = {}
    session_env.start_session(launch, directory=tmp_path)
    for key, value in launch.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.delenv(orchestrator.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, raising=False)
    monkeypatch.delenv(orchestrator.SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="system.ai.child"), None),
    )
    workspace = "https://example.com"
    price = pricing.ModelPrice(
        input=Decimal(1), output=Decimal(1), cache_read=Decimal(1), cache_write_5m=Decimal(1)
    )
    pricing.write_price_cache(
        pricing.price_cache_path(tmp_path, workspace), {"system.ai.child": price}
    )
    payload = {
        "session_id": "s1",
        "tool_use_id": "legacy-review",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:reviewer", "prompt": "review"},
    }

    output = v2.route_claude_subagent(
        payload,
        workspace=workspace,
        token="token",
        available_models=["system.ai.child"],
        hook_output=True,
    )
    assert output is not None
    assert output["hookSpecificOutput"]["permissionDecision"] == "allow"


def test_corrupt_delegation_marker_is_logged_without_payload(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    payload = {"session_id": "s1"}
    orchestrator._delegation_marker(payload).write_text('{"private-task-secret":')

    assert not orchestrator._delegating_turn(payload, AGENT_CLAUDE)
    assert "JSONDecodeError" in caplog.text
    assert "private-task-secret" not in caplog.text


def test_unreadable_root_record_logs_failure_before_launch_fallback(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(
        orchestrator,
        "effective_environment",
        lambda *_args, **_kwargs: {
            orchestrator.SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR: "launch-root"
        },
    )
    payload = {"session_id": "s1"}
    root = orchestrator._session_file(payload, "root-model")
    root.write_text("old-root")
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == root:
            raise PermissionError("private-root-detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)

    assert orchestrator._session_root_model(payload, AGENT_CLAUDE) == "launch-root"
    assert "PermissionError" in caplog.text
    assert "private-root-detail" not in caplog.text


def test_lazy_price_cache_preserves_workspace_selector(monkeypatch, tmp_path):
    from ucode import workspace as workspace_state
    from ucode.smart_routing import routing

    def price(value):
        rate = Decimal(value)
        return pricing.ModelPrice(input=rate, output=rate, cache_read=rate, cache_write_5m=rate)

    launch = {}
    session_env.start_session(launch, directory=tmp_path)
    for key, value in launch.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SMART_ROUTER_CONFIG_VERSION", raising=False)
    monkeypatch.delenv(orchestrator.SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, raising=False)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    host = "https://shared.example.com"
    monkeypatch.setattr(workspace_state, "_active_host", host)
    monkeypatch.setattr(workspace_state, "_active_workspace_id", "111")
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (routing.RoutingDecision(model="system.ai.child"), None),
    )
    pricing.write_price_cache(
        pricing.price_cache_path(tmp_path, host + "?w=111"),
        {"system.ai.root": price(1), "system.ai.child": price(2)},
    )
    pricing.write_price_cache(
        pricing.price_cache_path(tmp_path, host + "?w=222"),
        {"system.ai.root": price(10), "system.ai.child": price(2)},
    )
    payload = {
        "session_id": "s1",
        "root_model": "system.ai.root",
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:reviewer", "prompt": "review"},
    }

    result = v2.route_claude_subagent(
        payload, workspace=host, token="token", available_models=["system.ai.child"]
    )
    assert result == {"deny": orchestrator.SELECTIVE_DECLINE_REASON}
    monkeypatch.setattr(workspace_state, "_active_workspace_id", "222")
    result = v2.route_claude_subagent(
        payload, workspace=host, token="token", available_models=["system.ai.child"]
    )
    assert result["model"] == "system.ai.child"


def test_owner_pin_preserves_routed_effort_and_explicit_override(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    calls = []

    def select(*_args, **_kwargs):
        calls.append(1)
        return routing.RoutingDecision(
            model="system.ai.claude-sonnet-5", reasoning_effort="high"
        ), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    payload = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "ship it"),
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task({**payload, "prompt": "ship it"}, agent=AGENT_CLAUDE)
    kwargs = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["system.ai.claude-sonnet-5"],
    }

    first = v2.route_claude_subagent({**payload, "tool_use_id": "t1"}, **kwargs)
    second = v2.route_claude_subagent({**payload, "tool_use_id": "t2"}, **kwargs)
    explicit = {
        **payload,
        "tool_use_id": "t3",
        "tool_input": {**payload["tool_input"], "effort": "low"},
    }
    third = v2.route_claude_subagent(explicit, **kwargs)
    assert first.get("effort") == second.get("effort") == "high"
    assert "effort" not in third
    assert len(calls) == 1


def test_same_model_parallel_owners_adopt_winning_effort(monkeypatch, tmp_path):
    import concurrent.futures
    import threading

    from ucode.smart_routing import routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    barrier = threading.Barrier(2)

    def select(*_args, **_kwargs):
        effort = "high" if threading.current_thread().name.endswith("_0") else None
        barrier.wait(timeout=5)
        return routing.RoutingDecision(
            model="system.ai.claude-sonnet-5", reasoning_effort=effort
        ), None

    monkeypatch.setattr(v2, "request_claude_routing_decision", select)
    payload = {
        "session_id": "s1",
        "tool_name": "Agent",
        "transcript_path": _user_transcript(tmp_path, "ship it"),
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task({**payload, "prompt": "ship it"}, agent=AGENT_CLAUDE)

    def spawn(index):
        return v2.route_claude_subagent(
            {**payload, "tool_use_id": str(index)},
            workspace="https://example.com",
            token="token",
            available_models=["system.ai.claude-sonnet-5"],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        outputs = list(pool.map(spawn, range(2)))
    pinned = orchestrator.pinned_pick(payload, agent=AGENT_CLAUDE)
    assert pinned is not None
    assert [item.get("effort") for item in outputs] == [
        pinned.reasoning_effort,
        pinned.reasoning_effort,
    ]


def test_explicit_first_owner_effort_does_not_erase_the_pinned_router_effort(monkeypatch, tmp_path):
    from ucode.smart_routing import routing

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    monkeypatch.setattr(
        v2,
        "request_claude_routing_decision",
        lambda *_args, **_kwargs: (
            routing.RoutingDecision(model="system.ai.claude-sonnet-5", reasoning_effort="high"),
            None,
        ),
    )
    payload = {
        "session_id": "s1",
        "transcript_path": _user_transcript(tmp_path, "ship it"),
        "tool_name": "Agent",
        "tool_input": {"subagent_type": "ug-smart-router:worker", "prompt": "implement"},
    }
    orchestrator._remember_user_task({**payload, "prompt": "ship it"}, agent=AGENT_CLAUDE)
    kwargs = {
        "workspace": "https://example.com",
        "token": "token",
        "available_models": ["system.ai.claude-sonnet-5"],
    }
    first_payload = {
        **payload,
        "tool_use_id": "t1",
        "tool_input": {**payload["tool_input"], "effort": "low"},
    }

    first = v2.route_claude_subagent(first_payload, **kwargs)
    second = v2.route_claude_subagent({**payload, "tool_use_id": "t2"}, **kwargs)
    assert "effort" not in first
    assert second.get("effort") == "high"


def test_prompt_pick_keeps_explanation_for_spawn(monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    payload = {"session_id": "s1", "tool_input": {"agent_type": "worker"}}
    explanation = {"summary": "Chosen by a refinement rule."}
    pick = orchestrator._session_file(payload, "pick")
    pick.write_text(json.dumps({"model": "owner-model", "explanation": explanation}))
    assert orchestrator.pinned_pick(payload, agent=AGENT_CODEX).explanation == explanation
    # A pick read as plain state re-checks the explanation: a missing summary or
    # identities naming another request drop it instead of crashing the receipt.
    pick.write_text(json.dumps({"model": "owner-model", "explanation": {"models": []}}))
    assert orchestrator.pinned_pick(payload, agent=AGENT_CODEX).explanation is None
    pick.write_text(
        json.dumps(
            {
                "model": "owner-model",
                "explanation": {"summary": "Chosen by a refinement rule.", "session_id": "other"},
            }
        )
    )
    assert orchestrator.pinned_pick(payload, agent=AGENT_CODEX).explanation is None
    # A stored dict comes back allowlisted: unknown fields never reach the
    # receipt or the session log, the summary is sanitized, a models list that
    # is not entirely well-formed entries is dropped, and an invalid name is
    # dropped rather than stored as None.
    pick.write_text(
        json.dumps(
            {
                "model": "owner-model",
                "explanation": {
                    "selected_model": "model-b",
                    "summary": "Chosen \x1b[31mby\x07 a refinement rule.",
                    "task_understanding": ["\x1b[31munderstanding"],
                    "formula": {"score": "junk"},
                    "evidence": {"session_id": "s1"},
                    "models": [
                        {
                            "id": "model-b",
                            "name": "\x1b[31m",
                            "reason": "Best fit.",
                            "selected": True,
                            "formula": "leak",
                        },
                        "not-a-dict",
                    ],
                },
            }
        )
    )
    assert orchestrator.pinned_pick(payload, agent=AGENT_CODEX).explanation == {
        "selected_model": "model-b",
        "summary": "Chosen by a refinement rule.",
    }
    pick.write_text(
        json.dumps(
            {
                "model": "owner-model",
                "explanation": {
                    "summary": "Chosen by a refinement rule.",
                    "models": [{"id": "model-b", "name": "Model \x1b[31mB", "selected": True}],
                },
            }
        )
    )
    assert orchestrator.pinned_pick(payload, agent=AGENT_CODEX).explanation == {
        "summary": "Chosen by a refinement rule.",
        "models": [{"id": "model-b", "name": "Model B", "selected": True}],
    }


def test_a_held_spawn_history_lock_cannot_stall_the_hook(monkeypatch, tmp_path):
    """A spawn-history writer that cannot get the lock gives up at its bound, so a held lock
    cannot stall the hook past its registered limit."""
    import time

    from ucode.os_compatibility.file_lock_cross_os import (
        acquire_exclusive_file_lock,
        release_file_lock,
    )

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_SPAWN_HISTORY_LOCK_TIMEOUT_S", 0.2)
    payload = {"session_id": "s1"}
    path = orchestrator._session_file(payload, "spawned-tool-uses")
    path.parent.mkdir(parents=True, exist_ok=True)
    holder = path.with_name(path.name + ".lock").open("a+")
    acquire_exclusive_file_lock(holder)
    try:
        started = time.monotonic()
        orchestrator.note_subagent_start(
            {"session_id": "s1", "agent_id": "a16b921d8775a3651"}, agent=AGENT_CLAUDE
        )
        elapsed = time.monotonic() - started
    finally:
        release_file_lock(holder)
        holder.close()
    assert elapsed < 2.0, elapsed
    assert not path.exists() or "a16b921d8775a3651" not in path.read_text()


def test_owner_pick_past_its_deadline_is_not_written(monkeypatch, tmp_path):
    """A free lock takes a zero timeout, so the deadline is checked once the lock is held."""
    import time

    from ucode.smart_routing import routing as routing_module

    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "_delegating_turn", lambda *_args: True)
    monkeypatch.setattr(orchestrator, "_owner_roles", lambda *_args: frozenset({"worker"}))
    monkeypatch.setattr(orchestrator, "owner_task_digest", lambda _payload: "digest")
    payload = {"session_id": "s1", "tool_input": {"subagent_type": "worker"}}
    decision = routing_module.RoutingDecision(model="model-a")
    result = orchestrator.record_owner_pick(
        payload,
        decision,
        agent=AGENT_CLAUDE,
        task_sha256="digest",
        deadline=time.monotonic() - 1,
    )
    assert result is None
    assert not orchestrator._session_file(payload, "pick").exists()


@pytest.mark.parametrize(
    "marker",
    [{"isMeta": True}, {"origin": {"kind": "peer"}}],
    ids=["nested-meta", "peer-origin"],
)
def test_nested_meta_peer_attachment_keeps_owner_request_for_multiple_spawns(
    monkeypatch, tmp_path, marker
):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    monkeypatch.setattr(orchestrator, "orchestrating", lambda _agent: True)
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: False)
    monkeypatch.setattr(orchestrator, "caller_agents_active", lambda _payload: False)
    task = "Use opus for this review"
    transcript = Path(_user_transcript(tmp_path, task))
    prompt = {"session_id": "s1", "transcript_path": str(transcript), "prompt": task}
    orchestrator._remember_user_task(prompt, agent=AGENT_CLAUDE)
    orchestrator._delegation_marker(prompt).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(prompt)
    for i in range(3):
        if i == 1:
            peer = '<cross-session-message from="peer">Use sonnet</cross-session-message>'
            with transcript.open("a") as output:
                output.write(
                    json.dumps(
                        {
                            "type": "attachment",
                            "attachment": {"type": "queued_command", "prompt": peer, **marker},
                        }
                    )
                    + "\n"
                )
            assert orchestrator.synthetic_prompt({**prompt, "prompt": peer})
            orchestrator._remember_user_task({**prompt, "prompt": peer}, agent=AGENT_CLAUDE)
        spawn = {**prompt, "tool_input": {"subagent_type": "worker", "prompt": f"review {i}"}}
        assert (
            task
            in orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
        )
    orchestrator.reset_turn(prompt)
    assert not orchestrator._session_file(prompt, "task").exists()
    new_task = "Fix the reported issue"
    with transcript.open("a") as output:
        output.write(json.dumps({"type": "user", "message": {"content": new_task}}) + "\n")
    orchestrator._remember_user_task({**prompt, "prompt": new_task}, agent=AGENT_CLAUDE)
    orchestrator._delegation_marker(prompt).write_text(json.dumps({"delegate": True}))
    orchestrator.promise_brief_attachment(prompt)
    next_brief = orchestrator.with_verbatim_brief(spawn, agent=AGENT_CLAUDE)["tool_input"]["prompt"]
    assert new_task in next_brief
    assert task not in next_brief


@pytest.mark.parametrize("blocks", [False, True], ids=["text", "block-list"])
def test_an_earlier_queued_peer_message_is_still_synthetic(monkeypatch, tmp_path, blocks):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    peer = '<cross-session-message from="peer">hello</cross-session-message>'
    prompt = [{"type": "text", "text": peer}] if blocks else peer
    path = tmp_path / "transcript.jsonl"
    entries = [
        {"type": "user", "message": {"content": "original request"}},
        {
            "type": "attachment",
            "attachment": {"type": "queued_command", "origin": {"kind": "peer"}, "prompt": prompt},
        },
        {
            "type": "attachment",
            "attachment": {"type": "queued_command", "prompt": "a later mid-turn note"},
        },
    ]
    path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    assert orchestrator.synthetic_prompt(
        {"session_id": "s1", "transcript_path": str(path), "prompt": peer}
    )


@pytest.mark.parametrize("queued_user_turn", [False, True], ids=["typed", "queued"])
def test_user_text_that_looks_like_peer_message_starts_a_new_turn(
    monkeypatch, tmp_path, queued_user_turn
):
    monkeypatch.setattr(orchestrator, "session_env_path", lambda: tmp_path / "env.json")
    peer = '<cross-session-message from="peer">hello</cross-session-message>'
    path = tmp_path / "transcript.jsonl"
    # An older matching peer entry sits before the user's own identical-looking turn.
    queued = {"type": "queued_command", "origin": {"kind": "peer"}, "prompt": peer}
    user_turn = (
        {"type": "attachment", "attachment": {"type": "queued_command", "prompt": peer}}
        if queued_user_turn
        else {"type": "user", "message": {"content": peer}}
    )
    path.write_text(
        json.dumps({"type": "attachment", "attachment": queued})
        + "\n"
        + json.dumps(user_turn)
        + "\n"
    )
    assert not orchestrator.synthetic_prompt(
        {"session_id": "s1", "transcript_path": str(path), "prompt": peer}
    )
