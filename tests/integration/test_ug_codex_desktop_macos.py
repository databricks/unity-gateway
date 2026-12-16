"""CUJ: configure Codex through ug, then complete a turn in the real ChatGPT desktop app on macOS."""

import os
import time
from pathlib import Path

import pytest
from utils.agents.codex import completed_task_models as completed_native_task_models
from utils.codex_desktop import (
    MCP_SERVICE,
    SKILL_NAME,
    assert_desktop_routing_hook_trusted,
    assert_desktop_skill_mcp_session,
    configure_databricks_token_profile,
    wait_for_desktop_file_task,
    wait_for_skill_answer,
    wait_for_submitted_prompt,
    write_search_skill,
)
from utils.evidence import (
    FileTask,
    agent_sessions,
    assert_completed_task_model,
    assert_subagent_routed,
    assistant_answers,
    completed_task_models,
    correlate_codex_spawns,
    fresh_id,
    is_child_session,
    read_jsonl,
)
from utils.macos_app import OSASCRIPT, MacApp, matches
from utils.managed import use_managed_config_fixture

pytestmark = [pytest.mark.managed_fixture, pytest.mark.macos_desktop, pytest.mark.codex]

# The CI job installs this app at a pinned version and the harness launches it with its updater
# off, so every launch must run exactly that build. Harness-latest installs the newest appcast
# build instead and leaves this unset.
CHATGPT_APP = Path("/Applications/ChatGPT.app")
CHATGPT_CODEX_CLI = CHATGPT_APP / "Contents/Resources/codex-cli/bin/codex"
PINNED_APP_VERSION = os.environ.get("CHATGPT_APP_VERSION") or None
# The managed_workspace_default fixture's Codex default model.
MANAGED_CODEX_MODEL = "system.ai.gpt-5-6-sol"
DESKTOP_V1_PARENT_MODEL = "system.ai.glm-5-3-flash"


def select_engineering_onboarding(app: MacApp) -> None:
    """Select Engineering in either desktop onboarding control variant."""
    deadline = time.monotonic() + 180
    while True:
        tree = app.read_tree()
        for role in ("AXRadioButton", "AXCheckBox"):
            if any(matches(row, role, "Engineering") for row in tree):
                app.click(role, "Engineering")
                return
        if time.monotonic() >= deadline:
            app.session.record(
                "chatgpt-onboarding-tree.json", {"waiting_for": "Engineering", "tree": tree}
            )
            raise AssertionError("ChatGPT never showed the Engineering onboarding choice")
        time.sleep(2)


def dismiss_skip_setup_dialog(app: MacApp) -> None:
    """Dismiss the Skip setup? dialog and verify the app left that screen.

    One native command activates the app, waits for the button and clicks it, so the wait and
    the click can no longer race on two traversals. The app can drop that click, so it is
    repeated while the dialog stays. A dialog that survives fails with the stuck AX tree
    recorded."""
    app.click_until_gone("AXButton", "Go to ChatGPT", 120)


def start_desktop(app: MacApp) -> None:
    select_engineering_onboarding(app)
    app.click("AXButton", "Continue")
    app.click("AXButton", "Skip")
    dismiss_skip_setup_dialog(app)


def complete_desktop_prompt(app, session, marker: str, expected_model: str) -> None:
    prompt = f"Reply with exactly {marker} and nothing else."
    type_prompt(app, prompt)
    app.click("AXButton", "Send")
    try:
        wait_for_submitted_prompt(session, prompt)
        app.wait_for("AXStaticText", marker, 300)
    finally:
        session.record("agent-sessions.json", agent_sessions(session, "codex"))
    deadline = time.monotonic() + 60
    while not completed_task_models(session, "codex", marker):
        assert time.monotonic() < deadline, "The app never recorded the completed turn"
        time.sleep(1)
    assert_completed_task_model(session, "codex", marker, expected_model)


def type_prompt(app: MacApp, prompt: str) -> None:
    deadline = time.monotonic() + 180
    while True:
        assert time.monotonic() < deadline, "ChatGPT never accepted the prompt"
        app.click("AXTextArea", None, timeout=120)
        app.session.run(
            "-e",
            'on run argv\ntell application "System Events"\n'
            "set frontmost of (first process whose unix id is (item 1 of argv as integer)) to true\n"
            'keystroke "a" using command down\nkey code 51\nend tell\nend run',
            str(app.proc.pid),
            binary=OSASCRIPT,
            timeout=60,
        )
        app.type_line(prompt, submit=False)
        try:
            app.wait_for("AXTextArea", prompt, 10)
            return
        except AssertionError as error:
            if str(error) != f"{app.name} never showed AXTextArea {prompt!r}":
                raise


def desktop_child_prompt(task: FileTask, model: str | None = None) -> str:
    model_clause = (
        f"Set the child's model to {model}. " if model else ("Do not specify the child's model. ")
    )
    return (
        "Keep your own model unchanged. Delegate to one fresh native child. "
        f"{model_clause}"
        f"Ask the child: {task.prompt_with_path} Do not read the file yourself. Wait for the "
        "child, then reply only with its result."
    )


def run_desktop_child_task(app, session, task: FileTask, prompt: str) -> None:
    type_prompt(app, prompt)
    app.click("AXButton", "Send")
    wait_for_submitted_prompt(session, prompt)
    wait_for_desktop_file_task(app, session, task)
    task.assert_completed(session, "codex", child=True)
    task.assert_completed(session, "codex")


def routing_decisions(session) -> list[dict]:
    return read_jsonl(session.home / ".ucode/codex-smart-routing-decisions.jsonl")


def assert_child_task_model(session, task: FileTask, expected: str) -> None:
    models = {
        model
        for path, records in agent_sessions(session, "codex").items()
        if is_child_session("codex", path, records)
        for model in completed_native_task_models(records, task.value)
    }
    session.record(
        "desktop-child-task-models.json", {"task": task.filename, "models": sorted(models)}
    )
    assert models == {expected}, models


def assert_desktop_parent_version(session, version: str) -> None:
    contexts = [
        row["payload"]
        for path, records in agent_sessions(session, "codex").items()
        if not is_child_session("codex", path, records)
        for row in records
        if row.get("type") == "turn_context"
    ]
    session.record(f"desktop-{version}-parent-contexts.json", contexts)
    assert contexts and all(
        context.get("multi_agent_version") == version for context in contexts
    ), contexts


def test_ug_codex_desktop_macos_completes_a_gateway_turn(live_session, workspace):
    """Scenario: configure managed Codex, then route and preserve native Desktop children.

    Expected: the app completes a gateway turn, automatically trusts UG's owned PreToolUse handler,
    routes fresh children without an explicit model, and keeps the
    parent on the v1 GLM model. Each routed child completes a real file read, and its native
    transcript model matches its recorded decision.
    An explicit child model bypasses routing, and turning Desktop routing off preserves another
    native child without a new decision. Onboarding, prompts, Send, and any read-only
    file permission use visible native controls; nothing is seeded. GUI rendering of unrelated
    screens, MCP, tracing, and revert while the app runs are not covered. A subsequent click on an
    absent label fails with the native accessibility tree before the fatal error, captured in
    command evidence.
    """
    session = live_session
    marker = fresh_id()
    use_managed_config_fixture(session, "codex_desktop_v1")
    profile = configure_databricks_token_profile(session, workspace)
    session.run(
        "configure",
        "--agents",
        "codex",
        "--profile",
        profile,
        "--use-pat",
        "--skip-upgrade",
        timeout=240,
    )
    session.run("codex-desktop-smart-routing", "on")
    assert_desktop_routing_hook_trusted(session, CHATGPT_CODEX_CLI)

    with MacApp(session, CHATGPT_APP, "chatgpt") as app:
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        start_desktop(app)
        complete_desktop_prompt(app, session, marker, DESKTOP_V1_PARENT_MODEL)
        sessions = agent_sessions(session, "codex").values()
        origins = [
            (record["payload"]["originator"], record["payload"]["model_provider"])
            for records in sessions
            for record in records
            if record.get("type") == "session_meta"
        ]
        assert origins == [("Codex Desktop", "Databricks")], origins
        answers = [answer for records in sessions for answer in assistant_answers("codex", records)]
        assert [answer.strip() for answer in answers] == [marker], answers
        assert_completed_task_model(session, "codex", marker, DESKTOP_V1_PARENT_MODEL)
        assert_desktop_parent_version(session, "v1")

        routed_task = FileTask(session)
        decisions_before = routing_decisions(session)
        try:
            run_desktop_child_task(app, session, routed_task, desktop_child_prompt(routed_task))
        finally:
            decisions_after = routing_decisions(session)
            session.record(
                f"desktop-routing-{routed_task.filename}.json",
                {"decisions": decisions_after, "sessions": agent_sessions(session, "codex")},
            )
        new_decisions = decisions_after[len(decisions_before) :]
        pairs = correlate_codex_spawns(
            agent_sessions(session, "codex"), new_decisions, routed_task.filename
        )
        assert_completed_task_model(session, "codex", routed_task.value, DESKTOP_V1_PARENT_MODEL)
        for decision, child_id in pairs:
            assert_subagent_routed(
                session,
                "codex",
                routed_task,
                decision_ids={decision["decision_id"]},
                child_ids={child_id},
                file_read_evidence=True,
            )

        explicit_task = FileTask(session)
        decisions_before = routing_decisions(session)
        run_desktop_child_task(
            app,
            session,
            explicit_task,
            desktop_child_prompt(explicit_task, DESKTOP_V1_PARENT_MODEL),
        )
        assert_child_task_model(session, explicit_task, DESKTOP_V1_PARENT_MODEL)
        assert routing_decisions(session)[len(decisions_before) :] == []

        session.run("codex-desktop-smart-routing", "off")
        off_task = FileTask(session)
        decisions_before = routing_decisions(session)
        run_desktop_child_task(app, session, off_task, desktop_child_prompt(off_task))
        assert_child_task_model(session, off_task, DESKTOP_V1_PARENT_MODEL)
        assert routing_decisions(session)[len(decisions_before) :] == []

        missing_click = session.run(
            "click",
            str(app.proc.pid),
            "AXButton",
            "__ug_missing_target__",
            "1",
            binary=app.client,
            ok=False,
            timeout=60,
        )
        assert missing_click.returncode != 0
        lines = missing_click.stderr.split("\n")
        assert lines[0] == f"Accessibility tree at failed click (PID {app.proc.pid}):", lines
        fatal_index = next(
            (
                index
                for index, line in enumerate(lines)
                if "Fatal error: No AXButton labelled __ug_missing_target__" in line
            ),
            None,
        )
        assert fatal_index is not None, lines
        # Traversal failures surface between the tree and the fatal error, prefixed to stay
        # separable from the four-column tree rows.
        tree_rows = [
            line for line in lines[1:fatal_index] if line and not line.startswith("AX error: ")
        ]
        assert tree_rows, lines
        assert all(len(row.split("\t")) == 4 for row in tree_rows), tree_rows
        assert any(row.split("\t")[0].startswith("AX") for row in tree_rows), tree_rows


def test_ug_codex_desktop_macos_routes_default_v2_children(live_session, workspace):
    """Scenario: configure the managed default GPT model, then route a native Desktop child.

    Expected: the app completes a gateway turn on the managed default, its parent context uses
    native v2 collaboration, UG's owned hook is automatically trusted, and each fresh child reads
    the file on the model selected for its assignment. Onboarding and the
    prompt use visible native controls; nothing is seeded.
    """
    session = live_session
    marker = fresh_id()
    use_managed_config_fixture(session, "codex_desktop_v2")
    profile = configure_databricks_token_profile(session, workspace)
    session.run(
        "configure",
        "--agents",
        "codex",
        "--profile",
        profile,
        "--use-pat",
        "--skip-upgrade",
        timeout=240,
    )
    session.run("codex-desktop-smart-routing", "on")
    assert_desktop_routing_hook_trusted(session, CHATGPT_CODEX_CLI)

    with MacApp(session, CHATGPT_APP, "chatgpt") as app:
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        start_desktop(app)
        complete_desktop_prompt(app, session, marker, MANAGED_CODEX_MODEL)
        assert_desktop_parent_version(session, "v2")

        routed_task = FileTask(session)
        assignment = routed_task.prompt_with_path
        prompt = (
            "Use the native collaboration spawn tool in code mode to start a fresh child. "
            "Set fork_turns to none and omit the model. Give the child this exact message: "
            f'"{assignment}" Wait for the child and reply only with its result.'
        )
        decisions_before = routing_decisions(session)
        try:
            run_desktop_child_task(app, session, routed_task, prompt)
        finally:
            decisions_after = routing_decisions(session)
            session.record(
                f"desktop-routing-{routed_task.filename}.json",
                {"decisions": decisions_after, "sessions": agent_sessions(session, "codex")},
            )
        new_decisions = decisions_after[len(decisions_before) :]
        pairs = correlate_codex_spawns(
            agent_sessions(session, "codex"),
            new_decisions,
            routed_task.filename,
            v2_assignment=assignment,
        )
        assert_completed_task_model(session, "codex", routed_task.value, MANAGED_CODEX_MODEL)
        for decision, child_id in pairs:
            assert {option["model"] for option in decision["route_options"]} == {
                MANAGED_CODEX_MODEL,
                DESKTOP_V1_PARENT_MODEL,
            }
            assert_subagent_routed(
                session,
                "codex",
                routed_task,
                decision_ids={decision["decision_id"]},
                child_ids={child_id},
                file_read_evidence=True,
            )


def test_ug_codex_desktop_macos_skill_calls_mcp(live_session, workspace):
    """Scenario: use an authenticated profile, add web_search, and invoke a skill in the desktop GUI.

    Expected: the existing CI credential is saved through the CLI and its identity verified before
    configure/add. The app and MCP use that token profile with no inherited bearer override.
    Browser OAuth and refresh are not covered. The skill reference supplies the hidden query and token.
    The app displays that token and its Databricks-backed completed turn records successful
    native MCP web_search receipts with the exact query on the managed model. User onboarding
    and Send use visible controls; the rollout must record the submitted prompt before the
    answer wait. The expected search is approved with Allow once; no approval/config state is
    seeded. UC skill downloads, connector
    browser sign-in and built-in web search are outside this journey.
    """
    session = live_session
    profile = configure_databricks_token_profile(session, workspace)
    marker = fresh_id()
    query = f"Databricks Unity Catalog documentation {fresh_id()}"
    write_search_skill(session.home, query, marker)
    use_managed_config_fixture(session, "managed_workspace_default")
    session.run(
        "configure",
        "--agents",
        "codex",
        "--profile",
        profile,
        "--use-pat",
        "--skip-upgrade",
        timeout=240,
    )
    session.run("mcp", "add", "--agents", "codex", "--names", MCP_SERVICE, timeout=240)

    with MacApp(session, CHATGPT_APP, "chatgpt") as app:
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        select_engineering_onboarding(app)
        app.click("AXButton", "Continue")
        app.click("AXButton", "Skip")
        dismiss_skip_setup_dialog(app)
        try:
            prompt = f"Use ${SKILL_NAME}. Follow its instructions and reply with only its completion token."
            type_prompt(app, prompt)
            app.click("AXButton", "Send")
            wait_for_submitted_prompt(session, prompt)
            wait_for_skill_answer(app, query, marker, "AXStaticText", "AXButton", 300)
        finally:
            session.record("agent-sessions.json", agent_sessions(session, "codex"))
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", marker):
            assert time.monotonic() < deadline, "The app never recorded the completed skill turn"
            time.sleep(1)
        assert_desktop_skill_mcp_session(session, query, marker, MANAGED_CODEX_MODEL)
