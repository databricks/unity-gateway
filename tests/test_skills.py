"""Tests for skills shipped with Unity Gateway."""

import json
import shlex
from pathlib import Path

import pytest

from ucode import claude_answer_delivery, claude_transcript, skills
from ucode.claude_transcript import NIL_UUID
from ucode.smart_routing import orchestrator, session_env


def _write_skill(root: Path, name: str, content: str = "version one") -> Path:
    skill = root / name
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(content)
    references = skill / "references"
    references.mkdir()
    (references / "details.md").write_text("details")
    return skill


@pytest.fixture
def bundled_skill(tmp_path, monkeypatch):
    source = tmp_path / "source"
    skill = _write_skill(source, skills.SMART_ROUTER_SKILL)
    monkeypatch.setattr(skills, "_skills_source", lambda: source)
    return skill, tmp_path / "home"


@pytest.mark.parametrize(
    ("agent", "root"), [("claude", ".claude/skills"), ("codex", ".codex/skills")]
)
@pytest.mark.parametrize("agent_specific", [False, True])
def test_copies_named_skill_to_agent_directory(bundled_skill, agent, root, agent_specific):
    source_skill, home = bundled_skill
    _write_skill(source_skill.parent, "second-skill")
    if agent_specific:
        source_skill.joinpath("SKILL.md").unlink()
        for name in ("claude", "codex"):
            source_skill.joinpath(f"SKILL.{name}.md").write_text(f"{name} instructions")

    installed = skills.install_skill(skills.SMART_ROUTER_SKILL, agent, home)

    assert installed == home / root / "smart-router"
    expected = f"{agent} instructions" if agent_specific else "version one"
    assert installed.joinpath("SKILL.md").read_text() == expected
    assert installed.joinpath("references/details.md").read_text() == "details"
    assert not home.joinpath(root, "second-skill").exists()


@pytest.mark.parametrize("entrypoint", ["SKILL.md", "SKILL.codex.md"])
def test_reinstall_replaces_changed_bundle_and_skips_unchanged_bundle(
    bundled_skill, monkeypatch, entrypoint
):
    source_skill, home = bundled_skill
    source_skill.joinpath(entrypoint).write_text("version one")
    installed = skills.install_skill(skills.SMART_ROUTER_SKILL, "codex", home)

    installed.joinpath("stale.txt").write_text("remove me")
    source_skill.joinpath(entrypoint).write_text("version two")

    installed = skills.install_skill(skills.SMART_ROUTER_SKILL, "codex", home)

    assert installed.joinpath("SKILL.md").read_text() == "version two"
    assert not installed.joinpath("stale.txt").exists()
    assert list(installed.parent.iterdir()) == [installed]

    def fail_copy(*_args, **_kwargs):
        pytest.fail("unchanged skills should not be replaced")

    monkeypatch.setattr(skills.shutil, "copytree", fail_copy)

    installed_again = skills.install_skill(skills.SMART_ROUTER_SKILL, "codex", home)

    assert installed_again == installed


FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def orchestrator_session(bundled_skill, monkeypatch):
    """An orchestrator-on session with the skill installed for both agents.

    Returns each agent's installed skill directory.
    """
    source_skill, home = bundled_skill
    source = _write_skill(source_skill.parent, skills.SMART_ROUTER_ORCHESTRATOR_SKILL)
    source.joinpath("SKILL.md").unlink()
    installed = {}
    for name in ("claude", "codex"):
        source.joinpath(f"SKILL.{name}.md").write_text(f"{name} instructions")
        installed[name] = skills.install_skill(skills.SMART_ROUTER_ORCHESTRATOR_SKILL, name, home)
    monkeypatch.setenv("ENABLE_SMART_ROUTER_ORCHESTRATOR", "1")
    monkeypatch.setenv("ENABLE_SMART_ROUTING_SUBAGENT_ONLY", "1")
    session_env.start_session()
    return installed


@pytest.mark.parametrize("isaac_launch_mode", [None, "omni"])
@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize(
    "payload",
    [
        {"hook_event_name": "UserPromptSubmit"},
        {"hook_event_name": "SessionStart", "source": "compact"},
    ],
)
def test_orchestrator_injects_the_installed_agent_instructions(
    orchestrator_session, monkeypatch, agent, payload, isaac_launch_mode
):
    if isaac_launch_mode is None:
        monkeypatch.delenv("ISAAC_LAUNCH_MODE", raising=False)
    else:
        monkeypatch.setenv("ISAAC_LAUNCH_MODE", isaac_launch_mode)
    installed = orchestrator_session[agent]

    settings = {}
    orchestrator.sync_hooks(settings, agent=agent)
    hook = settings["hooks"][payload["hook_event_name"]][0]["hooks"][0]
    assert shlex.split(hook["command"])[-2:] == ["--agent", agent]
    output = orchestrator.hook_output(payload, agent=agent)

    assert output is not None
    context = output["hookSpecificOutput"]["additionalContext"]
    workflow = installed.joinpath("SKILL.md").read_text()
    assert workflow == f"{agent} instructions"
    guidance = (
        f"\n\n{orchestrator.THIN_ROOT_GUIDANCE}"
        f"\n\n{orchestrator.FAST_DISPATCH_GUIDANCE}"
        f"\n\n{orchestrator.REVIEW_ROLE_GUIDANCE}"
        if agent == "codex"
        else ""
    )
    assert context.endswith(workflow + guidance)

    session_env.set_session_environment({"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"})
    output = orchestrator.hook_output(payload, agent=agent)
    assert output["hookSpecificOutput"]["additionalContext"].endswith(orchestrator.DISABLED_CONTEXT)
    session_env.set_session_environment({})
    output = orchestrator.hook_output(payload, agent=agent)
    assert output["hookSpecificOutput"]["additionalContext"] == context


def _submit(transcript: Path, agent: str = "claude") -> str | None:
    """The context a prompt injects, or None when the hook skips it."""
    payload = {"hook_event_name": "UserPromptSubmit", "transcript_path": str(transcript)}
    output = orchestrator.hook_output(payload, agent=agent)
    return None if output is None else output["hookSpecificOutput"]["additionalContext"]


def _record(transcript: Path, *entries: dict) -> list[str]:
    """Append entries, each a child of the previous one unless it names its own parent."""
    lines = transcript.read_text().splitlines() if transcript.exists() else []
    linked = [entry for entry in map(json.loads, lines) if "uuid" in entry]
    parent = linked[-1]["uuid"] if linked else None
    uuids = []
    with transcript.open("a", encoding="utf-8") as file:
        for entry in entries:
            uuid = f"entry-{len(lines) + len(uuids)}"
            uuids.append(uuid)
            file.write(json.dumps({"parentUuid": parent, **entry, "uuid": uuid}) + "\n")
            parent = uuid
    return uuids


def _record_leaf(transcript: Path, leaf: str) -> None:
    """Append the uuid-less active-leaf record Claude writes, for example after a rewind."""
    with transcript.open("a", encoding="utf-8") as file:
        file.write(json.dumps({"type": "last-prompt", "leafUuid": leaf}) + "\n")


def _injected(context: str, *, preview: bool = False, event: str = "UserPromptSubmit") -> dict:
    # Claude keeps only a 2K preview of hook output over its 10,000-character cap.
    text = f"<persisted-output>\nPreview (first 2KB):\n{context[:2000]}\n...\n</persisted-output>"
    return {
        "type": "attachment",
        "attachment": {
            "type": "hook_additional_context",
            "hookEvent": event,
            "content": [text if preview else context],
        },
    }


REPLY = {"type": "assistant", "message": {"content": []}}


def _reminder(context: str) -> str:
    context_id = orchestrator._CONTEXT_ID_PATTERN.match(context).group(1)
    return f"{orchestrator.REMINDER_ID_PREFIX}{context_id}] {orchestrator.CONTEXT_REMINDER}"


@pytest.mark.parametrize("preview", [False, True])
def test_orchestrator_context_is_not_repeated_once_delivered(
    orchestrator_session, tmp_path, preview
):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first, preview=preview), REPLY)

    assert _submit(transcript) == _reminder(first)


def test_orchestrator_resume_delivers_full_context_before_the_first_rewound_prompt(
    orchestrator_session, tmp_path
):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first), REPLY)
    # --resume-session-at has not written a new prompt or leaf record yet.
    assert _submit(transcript) == _reminder(first)

    settings = {}
    orchestrator.sync_hooks(settings, agent="claude")
    assert "resume" in settings["hooks"]["SessionStart"][0]["matcher"].split("|")
    payload = {
        "hook_event_name": "SessionStart",
        "source": "resume",
        "transcript_path": str(transcript),
    }
    output = orchestrator.hook_output(payload, agent="claude")

    # Rewind can discard SessionStart output; the first prompt must carry the workflow.
    assert output is None
    resumed = _submit(transcript)
    assert resumed.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert resumed != first
    assert "claude instructions" in resumed
    # A blocked first prompt records no delivery, so its replay must still get the full copy.
    assert _submit(transcript) == resumed
    _record(transcript, _injected(resumed), REPLY)
    assert _submit(transcript) == _reminder(resumed)

    compacted = orchestrator.hook_output(
        {"hook_event_name": "SessionStart", "source": "compact"}, agent="claude"
    )
    assert compacted["hookSpecificOutput"]["additionalContext"] == resumed
    assert orchestrator.hook_output(payload, agent="claude") is None
    again = _submit(transcript)
    assert again.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert again != resumed
    _record(transcript, _injected(again), REPLY)
    assert _submit(transcript) == _reminder(again)


@pytest.mark.parametrize("error", [PermissionError, RuntimeError])
def test_orchestrator_resume_write_failure_never_suppresses_the_workflow(
    orchestrator_session, tmp_path, monkeypatch, error
):
    transcript = tmp_path / "transcript.jsonl"
    previous = _submit(transcript)
    _record(transcript, _injected(previous), REPLY)
    controls = {}
    session_env.start_session(controls, directory=tmp_path / "new-launch")
    for key, value in controls.items():
        monkeypatch.setenv(key, value)

    def deny_write(*_args, **_kwargs):
        raise error("read-only session controls")

    # Permission fault injection also exercises read-only controls on Windows ACL filesystems.
    monkeypatch.setattr(orchestrator, "atomic_write_json", deny_write)
    assert (
        orchestrator.hook_output(
            {"hook_event_name": "SessionStart", "source": "resume"}, agent="claude"
        )
        is None
    )
    first = _submit(transcript)
    assert first.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert first != previous
    assert "claude instructions" in first
    _record(transcript, _injected(first), REPLY)
    assert _submit(transcript).startswith(orchestrator.CONTEXT_ID_PREFIX)


@pytest.mark.parametrize("read_only", [False, True])
def test_orchestrator_failed_resume_never_trusts_a_previous_epoch(
    orchestrator_session, tmp_path, monkeypatch, read_only
):
    transcript = tmp_path / "transcript.jsonl"
    resume = {"hook_event_name": "SessionStart", "source": "resume"}
    assert orchestrator.hook_output(resume, agent="claude") is None
    previous = _submit(transcript)
    _record(transcript, _injected(previous), REPLY)
    state = session_env.session_env_path().with_suffix(".orchestrator-resume.json")
    file_mode = state.stat().st_mode & 0o777
    directory_mode = state.parent.stat().st_mode & 0o777

    def disk_full(*_args, **_kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(orchestrator, "atomic_write_json", disk_full)
    if read_only:
        state.chmod(0o444)
        state.parent.chmod(0o555)
    try:
        assert orchestrator.hook_output(resume, agent="claude") is None
        for _ in range(2):
            context = _submit(transcript)
            assert context.startswith(orchestrator.CONTEXT_ID_PREFIX)
            assert context != previous
            assert "claude instructions" in context
            _record(transcript, _injected(context), REPLY)
    finally:
        state.parent.chmod(directory_mode)
        if state.exists():
            state.chmod(file_mode)


def test_orchestrator_native_generation_survives_permission_recovery_in_the_same_launch(
    orchestrator_session, tmp_path, monkeypatch
):
    transcript = tmp_path / "transcript.jsonl"
    resume = {"hook_event_name": "SessionStart", "source": "resume"}
    assert orchestrator.hook_output(resume, agent="claude") is None
    state = session_env.session_env_path().with_suffix(".orchestrator-resume.json")
    old_epoch = state.read_bytes()
    monkeypatch.setenv("UCODE_CLAUDE_ORCHESTRATOR_EPOCH", "native-generation-one")
    previous = _submit(transcript)
    _record(transcript, _injected(previous), REPLY)
    compact = orchestrator.hook_output(
        {"hook_event_name": "SessionStart", "source": "compact"}, agent="claude"
    )
    assert compact["hookSpecificOutput"]["additionalContext"] == previous

    def deny(*_args, **_kwargs):
        raise PermissionError("read-only session controls")

    with monkeypatch.context() as denied:
        denied.setattr(orchestrator, "atomic_write_json", deny)
        denied.setattr(type(state), "unlink", deny)
        denied.setattr(type(state), "write_bytes", deny)
        # The native process updates its independent generation before resume hook commands.
        monkeypatch.setenv("UCODE_CLAUDE_ORCHESTRATOR_EPOCH", "native-generation-two")
        assert orchestrator.hook_output(resume, agent="claude") is None
    assert state.read_bytes() == old_epoch
    resumed = _submit(transcript)
    assert resumed.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert resumed != previous
    assert "claude instructions" in resumed
    _record(transcript, _injected(resumed), REPLY)
    assert _submit(transcript) == _reminder(resumed)


def test_new_session_discards_inherited_native_generation(
    orchestrator_session, tmp_path, monkeypatch
):
    transcript = tmp_path / "transcript.jsonl"
    monkeypatch.setenv("UCODE_CLAUDE_ORCHESTRATOR_EPOCH", "parent-generation")
    previous = _submit(transcript)
    _record(transcript, _injected(previous), REPLY)
    env = {"UCODE_CLAUDE_ORCHESTRATOR_EPOCH": "parent-generation"}
    session_env.start_session(env, directory=tmp_path)
    assert "UCODE_CLAUDE_ORCHESTRATOR_EPOCH" not in env
    monkeypatch.delenv("UCODE_CLAUDE_ORCHESTRATOR_EPOCH")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert (
        orchestrator.hook_output(
            {"hook_event_name": "SessionStart", "source": "resume"}, agent="claude"
        )
        is None
    )
    resumed = _submit(transcript)
    assert resumed.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert resumed != previous
    _record(transcript, _injected(resumed), REPLY)
    assert _submit(transcript) == _reminder(resumed)


def test_orchestrator_resume_invalidates_when_native_generation_cannot_rotate(
    orchestrator_session, tmp_path, monkeypatch
):
    transcript = tmp_path / "transcript.jsonl"
    resume = {"hook_event_name": "SessionStart", "source": "resume"}
    monkeypatch.setenv("UCODE_CLAUDE_ORCHESTRATOR_EPOCH", "unchanged-native-generation")
    assert orchestrator.hook_output(resume, agent="claude") is None
    previous = _submit(transcript)
    _record(transcript, _injected(previous), REPLY)
    assert orchestrator.hook_output(resume, agent="claude") is None
    resumed = _submit(transcript)
    assert resumed.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert resumed != previous
    _record(transcript, _injected(resumed), REPLY)
    assert _submit(transcript) == _reminder(resumed)


def test_orchestrator_native_generation_stays_stable_when_marker_is_unreadable(
    orchestrator_session, tmp_path, monkeypatch
):
    transcript = tmp_path / "transcript.jsonl"
    monkeypatch.setenv("UCODE_CLAUDE_ORCHESTRATOR_EPOCH", "native-generation")

    def deny(*_args, **_kwargs):
        raise PermissionError("unreadable session controls")

    monkeypatch.setattr(type(transcript), "read_bytes", deny)
    first = _submit(transcript)
    _record(transcript, _injected(first), REPLY)
    assert _submit(transcript) == _reminder(first)
    monkeypatch.setenv("UCODE_CLAUDE_ORCHESTRATOR_EPOCH", "resumed-generation")
    resumed = _submit(transcript)
    assert resumed.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert resumed != first


def test_orchestrator_unreadable_resume_state_never_suppresses_the_workflow(
    orchestrator_session, tmp_path
):
    transcript = tmp_path / "transcript.jsonl"
    _record(transcript, _injected(_submit(transcript)), REPLY)
    state = session_env.session_env_path().with_suffix(".orchestrator-resume.json")
    state.unlink()
    state.mkdir()

    for _ in range(2):
        context = _submit(transcript)
        assert context.startswith(orchestrator.CONTEXT_ID_PREFIX)
        assert "claude instructions" in context
        _record(transcript, _injected(context), REPLY)


def test_orchestrator_context_repeats_when_no_reply_followed(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first))

    assert _submit(transcript) == first


def test_orchestrator_context_repeats_after_compaction(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(
        transcript,
        _injected(first),
        REPLY,
        {"type": "system", "subtype": "compact_boundary"},
        REPLY,
    )

    assert _submit(transcript) == first


def test_orchestrator_context_repeats_when_the_session_state_changes(
    orchestrator_session, tmp_path
):
    transcript = tmp_path / "transcript.jsonl"
    on = _submit(transcript)
    _record(transcript, _injected(on), REPLY)

    session_env.set_session_environment({"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"})
    off = _submit(transcript)
    assert off.endswith(orchestrator.DISABLED_CONTEXT)
    _record(transcript, _injected(off), REPLY)
    assert _submit(transcript) is None

    session_env.set_session_environment({})
    assert _submit(transcript) == on


def test_orchestrator_context_from_compaction_counts_without_a_reply(
    orchestrator_session, tmp_path
):
    transcript = tmp_path / "transcript.jsonl"
    compacted = {"hook_event_name": "SessionStart", "source": "compact"}
    context = orchestrator.hook_output(compacted, agent="claude")["hookSpecificOutput"][
        "additionalContext"
    ]
    _record(
        transcript,
        {"type": "system", "subtype": "compact_boundary"},
        _injected(context, event="SessionStart"),
    )

    assert _submit(transcript) == _reminder(context)


def test_orchestrator_context_repeats_after_a_rewind(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first), REPLY)
    # A rewind appends the new branch with a parent from before the delivered copy.
    _record(transcript, {"type": "user", "parentUuid": None})

    assert _submit(transcript) == first


def test_orchestrator_context_repeats_when_delivery_is_beyond_the_tail(
    orchestrator_session, tmp_path, monkeypatch
):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first), REPLY)
    monkeypatch.setattr(orchestrator, "TRANSCRIPT_TAIL_BYTES", 4096)
    _record(transcript, *[{**REPLY, "message": {"content": ["x" * 100]}}] * 60)

    assert _submit(transcript) == first


def test_orchestrator_reminder_does_not_count_as_a_delivery(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(_reminder(first)), REPLY)

    assert _submit(transcript) == first


def test_orchestrator_context_repeats_when_the_skill_changes(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    _record(transcript, _injected(_submit(transcript)), REPLY)

    orchestrator.skill_directory().joinpath("SKILL.claude.md").write_text("updated instructions")
    updated = _submit(transcript)

    assert updated.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert updated.endswith("updated instructions")


def test_orchestrator_context_repeats_when_answer_delivery_changes(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    _record(transcript, _injected(_submit(transcript)), REPLY)

    session_env.session_env_path().parent.joinpath(
        claude_answer_delivery.CAPABILITY_FILE
    ).write_text("")
    updated = _submit(transcript)

    assert updated.startswith(orchestrator.CONTEXT_ID_PREFIX)
    assert claude_answer_delivery.AVAILABLE_CONTEXT in updated


def test_orchestrator_context_repeats_after_a_rewind_recorded_as_leaf_metadata(
    orchestrator_session, tmp_path
):
    transcript = tmp_path / "transcript.jsonl"
    (root,) = _record(transcript, {"type": "user"})
    first = _submit(transcript)
    _record(transcript, _injected(first), REPLY)
    # Before the new branch's first entry, Claude records only the rewound leaf.
    _record_leaf(transcript, root)

    assert _submit(transcript) == first


@pytest.mark.parametrize("leaf", ["newest", "reply", "nil"])
def test_orchestrator_context_is_not_repeated_with_a_recorded_leaf(
    orchestrator_session, tmp_path, leaf
):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _injected_uuid, reply, newest = _record(transcript, _injected(first), REPLY, {"type": "user"})
    # Claude records the newest entry, a leaf trailing at the reply, or a nil leaf after an
    # interrupted prompt.
    _record_leaf(transcript, {"newest": newest, "reply": reply, "nil": NIL_UUID}[leaf])

    assert _submit(transcript) == _reminder(first)


def test_orchestrator_reminder_repeats_on_every_later_prompt(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first), REPLY)
    reminder = _submit(transcript)
    _record(transcript, _injected(reminder), REPLY)

    assert _submit(transcript) == reminder == _reminder(first)


@pytest.mark.parametrize("leaf", ["parent", None, [], 42, {}])
def test_orchestrator_context_is_injected_after_a_malformed_parent(
    orchestrator_session, tmp_path, leaf
):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first), REPLY)
    if leaf == "parent":
        _record(transcript, {"type": "user", "parentUuid": []})
    else:
        with transcript.open("a", encoding="utf-8") as file:
            file.write(json.dumps({"type": "last-prompt", "leafUuid": leaf}) + "\n")

    assert _submit(transcript) == first


def test_orchestrator_installed_skill_context_gets_no_reminder(
    orchestrator_session, tmp_path, monkeypatch
):
    # Stubbed: skill detection reads the user's installed skills, not what this test covers.
    monkeypatch.setattr(orchestrator, "installed_skill_active", lambda _payload: True)
    transcript = tmp_path / "transcript.jsonl"
    context = _submit(transcript)
    assert context.endswith(orchestrator.INSTALLED_SKILL_CONTEXT)
    _record(transcript, _injected(context), REPLY)

    assert _submit(transcript) is None


def test_orchestrator_context_ignores_subagent_replies(orchestrator_session, tmp_path):
    transcript = tmp_path / "transcript.jsonl"
    first = _submit(transcript)
    _record(transcript, _injected(first), {**REPLY, "isSidechain": True})

    assert _submit(transcript) == first


def test_orchestrator_context_is_injected_from_an_unreadable_transcript(
    orchestrator_session, tmp_path
):
    garbage = tmp_path / "garbage.jsonl"
    garbage.write_bytes(b"\x00not json\n{\n")

    for transcript in (tmp_path / "missing.jsonl", garbage):
        assert orchestrator.CLAUDE_AGENT_DESCRIPTION in _submit(transcript)


def test_orchestrator_recognizes_a_delivery_recorded_by_claude_code():
    # Entries Claude Code wrote for a delivered injection and its reply. Paths are scrubbed and
    # the private entries between them dropped, so the reply's parent is the injection.
    transcript = FIXTURES / "claude_transcript_orchestrator.jsonl"

    assert orchestrator._delivered_context_id(str(transcript)) == "19ab87b11dda"


def _codex_injected(context: str, *, role: str = "developer") -> dict:
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "content": [{"type": "input_text", "text": context}],
        },
    }


@pytest.mark.parametrize("launch", [None, {}], ids=["standing", "subagent-only"])
def test_codex_followup_does_not_repeat_the_workflow(orchestrator_session, tmp_path, launch):
    transcript = tmp_path / "rollout.jsonl"
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "transcript_path": str(transcript),
        "prompt": "please spawn a subagent to compute 1+1",
    }
    first = orchestrator.hook_output(payload, agent="codex", launch=launch)
    context = first["hookSpecificOutput"]["additionalContext"]
    workflow = orchestrator_session["codex"].joinpath("SKILL.md").read_text()
    assert workflow in context
    # The native harness may prepend a truncation notice to a persisted developer message.
    _record(transcript, _codex_injected(f"Warning: truncated output\n{context}"))

    for _ in range(3):
        output = orchestrator.hook_output(payload, agent="codex", launch=launch)
        reminder = output["hookSpecificOutput"]["additionalContext"]
        assert workflow not in reminder
        assert orchestrator.CONTEXT_REMINDER in reminder
        if launch is not None:
            assert orchestrator.UNROUTED_DELEGATE_CONTEXT in reminder
        _record(transcript, _codex_injected(reminder))


@pytest.mark.parametrize(
    "boundary",
    [
        {"type": "compacted", "payload": {"message": "summary", "replacement_history": []}},
        {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}},
    ],
    ids=["compaction", "rollback"],
)
def test_codex_reinjects_after_history_changes(orchestrator_session, tmp_path, boundary):
    transcript = tmp_path / "rollout.jsonl"
    first = _submit(transcript, agent="codex")
    _record(transcript, _codex_injected(first), boundary)
    assert _submit(transcript, agent="codex") == first

    compact = orchestrator.hook_output(
        {"hook_event_name": "SessionStart", "source": "compact"}, agent="codex"
    )["hookSpecificOutput"]["additionalContext"]
    assert compact == first
    _record(transcript, _codex_injected(compact))
    assert _submit(transcript, agent="codex") == _reminder(first)


def test_codex_reinjects_after_toggles_or_workflow_changes(orchestrator_session, tmp_path):
    transcript = tmp_path / "rollout.jsonl"
    first = _submit(transcript, agent="codex")
    _record(transcript, _codex_injected(first))
    session_env.set_session_environment({"ENABLE_SMART_ROUTING_SUBAGENT_ONLY": "0"})
    disabled = _submit(transcript, agent="codex")
    assert orchestrator.DISABLED_CONTEXT in disabled
    _record(transcript, _codex_injected(disabled))
    assert _submit(transcript, agent="codex") is None
    session_env.set_session_environment({})
    assert _submit(transcript, agent="codex") == first
    _record(transcript, _codex_injected(first))

    orchestrator.skill_directory().joinpath("SKILL.codex.md").write_text("updated workflow")
    updated = _submit(transcript, agent="codex")
    assert "updated workflow" in updated
    _record(transcript, _codex_injected(updated))
    assert _submit(transcript, agent="codex") == _reminder(updated)


@pytest.mark.parametrize("role", ["user", "assistant", "tool"])
def test_codex_quotations_do_not_count_as_delivery(orchestrator_session, tmp_path, role):
    transcript = tmp_path / "rollout.jsonl"
    first = _submit(transcript, agent="codex")
    _record(transcript, _codex_injected(first, role=role))
    assert _submit(transcript, agent="codex") == first


def test_codex_missing_or_unreadable_transcript_keeps_full_context(orchestrator_session, tmp_path):
    transcript = tmp_path / "rollout.jsonl"
    first = _submit(transcript, agent="codex")
    assert _submit(transcript, agent="codex") == first
    transcript.mkdir()
    assert _submit(transcript, agent="codex") == first


def test_uninstalls_one_skill_from_agent_roots(bundled_skill):
    source_skill, home = bundled_skill
    _write_skill(source_skill.parent, "second-skill")
    skills.install_skill(skills.SMART_ROUTER_SKILL, "claude", home)
    skills.install_skill(skills.SMART_ROUTER_SKILL, "codex", home)
    skills.install_skill("second-skill", "codex", home)

    removed = skills.uninstall_skill(skills.SMART_ROUTER_SKILL, home)

    assert removed == [
        home / ".claude/skills/smart-router",
        home / ".codex/skills/smart-router",
    ]
    assert all(not path.exists() for path in removed)
    assert home.joinpath(".codex/skills/second-skill/SKILL.md").is_file()
    assert skills.uninstall_skill(skills.SMART_ROUTER_SKILL, home) == []


def test_uninstall_unlinks_all_global_aliases_without_removing_targets(tmp_path):
    home = tmp_path / "home"
    aliases = [
        home / root / skills.SMART_ROUTER_SKILL
        for root in (".claude/skills", ".codex/skills", ".agents/skills")
    ]
    targets = [tmp_path / "targets" / str(index) for index in range(len(aliases))]
    for target in targets[:-1]:
        target.mkdir(parents=True)
    for alias, target in zip(aliases, targets, strict=True):
        alias.parent.mkdir(parents=True)
        alias.symlink_to(target)

    removed = skills.uninstall_skill(skills.SMART_ROUTER_SKILL, home)

    assert removed == aliases
    assert all(not alias.is_symlink() for alias in aliases)
    assert all(target.is_dir() for target in targets[:-1])
    assert not targets[-1].exists()


def test_rejects_invalid_install_requests(tmp_path):
    with pytest.raises(ValueError, match="Invalid skill name"):
        skills.install_skill("../smart-router", "codex", tmp_path)
    with pytest.raises(ValueError, match="Invalid skill name"):
        skills.uninstall_skill("../smart-router", tmp_path)
    with pytest.raises(ValueError, match="Unsupported skill agent"):
        skills.install_skill(skills.SMART_ROUTER_SKILL, "other", tmp_path)


def test_codex_discovery_completion_requires_coverage_and_validation(tmp_path, monkeypatch):
    source = Path(__file__).parents[1] / "skills"
    monkeypatch.setattr(skills, "_skills_source", lambda: source)

    installed = skills.install_skill(skills.SMART_ROUTER_ORCHESTRATOR_SKILL, "codex", tmp_path)
    instructions = " ".join(installed.joinpath("SKILL.md").read_text().split())

    assert (
        "The child returns once every obligation is covered and required validation is complete, "
        "or a named blocker prevents completion" in instructions
    )


def test_transcript_reader_yields_nothing_for_a_path_with_a_nul_byte(tmp_path):
    assert list(claude_transcript.recent_entries(str(tmp_path / "nul\x00.jsonl"), 4096)) == []
