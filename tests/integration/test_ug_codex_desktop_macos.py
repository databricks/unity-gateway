"""CUJ: configure Codex through ug, then complete a turn in the real ChatGPT desktop app on macOS."""

import os
import time
from pathlib import Path

import pytest
from utils.agents.codex import completed_task_models as completed_native_task_models
from utils.codex_desktop import (
    MCP_SERVICE,
    SKILL_NAME,
    approve_only_desktop_routing_hook,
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
    fresh_id,
    is_child_session,
    read_jsonl,
    tool_outputs,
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


def assert_desktop_v1_parent(session) -> None:
    contexts = [
        row["payload"]
        for path, records in agent_sessions(session, "codex").items()
        if not is_child_session("codex", path, records)
        for row in records
        if row.get("type") == "turn_context"
    ]
    session.record("desktop-v1-parent-contexts.json", contexts)
    assert contexts and all(context.get("multi_agent_version") == "v1" for context in contexts), (
        contexts
    )


def test_ug_codex_desktop_macos_completes_a_gateway_turn(live_session, workspace):
    """Scenario: configure managed Codex, then route and preserve native Desktop children.

    Expected: the app completes a gateway turn, approves only UG's owned PreToolUse handler through
    Codex's native hooks browser, routes one fresh child without an explicit model, and keeps the
    parent on the v1 GLM model. The routed child completes a real file read, and its native
    transcript model matches the recorded decision.
    An explicit child model bypasses routing, and turning Desktop routing off preserves another
    native child without a new decision. Onboarding, prompts, Send, hook trust, and any read-only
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
    approve_only_desktop_routing_hook(session, CHATGPT_CODEX_CLI)

    with MacApp(session, CHATGPT_APP, "chatgpt") as app:
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        select_engineering_onboarding(app)
        app.click("AXButton", "Continue")
        app.click("AXButton", "Skip")
        dismiss_skip_setup_dialog(app)
        prompt = f"Reply with exactly {marker} and nothing else."
        type_prompt(app, prompt)
        app.click("AXButton", "Send")
        try:
            wait_for_submitted_prompt(session, prompt)
            app.wait_for("AXStaticText", marker, 300)
        finally:
            session.record("agent-sessions.json", agent_sessions(session, "codex"))
        # The answer can render before the rollout records the completed turn; keep the app open.
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", marker):
            assert time.monotonic() < deadline, "The app never recorded the completed turn"
            time.sleep(1)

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
        assert_desktop_v1_parent(session)

        routed_task = FileTask(session)
        decisions_before = routing_decisions(session)
        run_desktop_child_task(app, session, routed_task, desktop_child_prompt(routed_task))
        decisions_after = routing_decisions(session)
        new_decisions = decisions_after[len(decisions_before) :]
        assert len(new_decisions) == 1, new_decisions
        decision = new_decisions[0]
        assert_child_task_model(session, routed_task, decision["requested_model"])
        assert_completed_task_model(session, "codex", routed_task.value, DESKTOP_V1_PARENT_MODEL)
        assert_subagent_routed(
            session,
            "codex",
            routed_task,
            decision_ids={decision["decision_id"]},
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


def test_ug_codex_desktop_macos_smart_router_session_toggles(live_session, workspace):
    """Scenario: invoke the installed Smart Router skill on, off, and on in one Desktop thread.

    Expected: each command completes through the real native app, two enabled child file tasks
    match gateway routing decisions, and the disabled task completes with no routing decision.
    The original thread and parent model stay unchanged. Native hook and command approvals use
    visible controls. This journey does not establish usage-table metadata attribution.
    """
    session = live_session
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
    approve_only_desktop_routing_hook(session, CHATGPT_CODEX_CLI)
    assert (session.home / ".codex/skills/smart-router/SKILL.md").is_file()

    def root_session():
        roots = [
            records
            for path, records in agent_sessions(session, "codex").items()
            if not is_child_session("codex", path, records)
            and any(
                row.get("type") == "session_meta"
                and row.get("payload", {}).get("originator") == "Codex Desktop"
                for row in records
            )
        ]
        assert len(roots) == 1, "Expected one native Desktop root thread"
        return roots[0]

    def toggle(app, action):
        records = root_session()
        start = len(records)
        prompt = f"$smart-router {action}"
        type_prompt(app, prompt)
        app.click("AXButton", "Send")
        wait_for_submitted_prompt(session, prompt)
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            tree = app.read_tree()
            buttons = [
                row
                for row in tree
                if row[0] == "AXButton"
                and any(label in row[1:] for label in {"Allow once", "Allow"})
            ]
            if buttons:
                session.record("smart-router-approval-tree.json", {"action": action, "tree": tree})
                session.record(
                    "smart-router-approval-sessions.json", agent_sessions(session, "codex")
                )
                text = " ".join(str(value) for row in tree for value in row[1:] if value)
                assert len(buttons) == 1 and "codex-desktop-session-routing" in text, tree
                label = next(value for value in buttons[0][1:] if value in {"Allow once", "Allow"})
                app.click("AXButton", label)
            added = root_session()[start:]
            outputs = tool_outputs("codex", added)
            completed = any(
                row.get("type") == "event_msg"
                and row.get("payload", {}).get("type") == "task_complete"
                for row in added
            )
            if completed and any(
                f"Smart Router session preference is {action}" in out for out in outputs
            ):
                assert any(
                    "codex-desktop-session-routing" in str(row.get("payload", {})) for row in added
                )
                return
            time.sleep(1)
        session.record(
            "smart-router-timeout-tree.json", {"action": action, "tree": app.read_tree()}
        )
        session.record("smart-router-timeout-sessions.json", agent_sessions(session, "codex"))
        raise AssertionError(f"Desktop did not complete the Smart Router {action} skill command")

    with MacApp(session, CHATGPT_APP, "chatgpt") as app:
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        select_engineering_onboarding(app)
        app.click("AXButton", "Continue")
        app.click("AXButton", "Skip")
        dismiss_skip_setup_dialog(app)
        marker = fresh_id()
        prompt = f"Reply with exactly {marker} and nothing else."
        type_prompt(app, prompt)
        app.click("AXButton", "Send")
        wait_for_submitted_prompt(session, prompt)
        app.wait_for("AXStaticText", marker, 300)
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", marker):
            assert time.monotonic() < deadline, "Desktop did not record the completed first turn"
            time.sleep(1)
        root_id = next(
            row["payload"]["id"] for row in root_session() if row.get("type") == "session_meta"
        )

        for action in ("on", "off", "on"):
            toggle(app, action)
            task = FileTask(session)
            before = len(routing_decisions(session))
            run_desktop_child_task(app, session, task, desktop_child_prompt(task))
            decisions = routing_decisions(session)[before:]
            if action == "off":
                assert decisions == []
                assert_child_task_model(session, task, DESKTOP_V1_PARENT_MODEL)
            else:
                assert decisions and all(row.get("session_id") == root_id for row in decisions)
                assert_subagent_routed(
                    session,
                    "codex",
                    task,
                    decision_ids={row["decision_id"] for row in decisions},
                    file_read_evidence=True,
                )
            assert_completed_task_model(session, "codex", task.value, DESKTOP_V1_PARENT_MODEL)
            assert (
                next(
                    row["payload"]["id"]
                    for row in root_session()
                    if row.get("type") == "session_meta"
                )
                == root_id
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
