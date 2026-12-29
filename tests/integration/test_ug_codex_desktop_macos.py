"""CUJ: configure Codex through ug, then complete a turn in the real ChatGPT desktop app on macOS."""

import json
import os
import subprocess
import time
from contextlib import suppress
from pathlib import Path

import pytest
from utils.codex_commands import (
    completed_turn_ids,
    desktop_settings_preserved,
    latest_log_id,
    record_task_failure,
    root_id_for_answer,
    routing_decisions,
    settings_diagnostics,
    thread_records,
    utc_now,
    wait_for_command,
    wait_for_native_settings,
)
from utils.codex_desktop import (
    MCP_SERVICE,
    SKILL_NAME,
    assert_desktop_skill_mcp_session,
    assert_only_ug_hook_newly_trusted,
    assert_user_hooks_unchanged_without_ug,
    configure_databricks_token_profile,
    macos_bundled_codex,
    wait_for_skill_answer,
    wait_for_submitted_prompt,
    write_search_skill,
    write_trusted_user_hooks,
)
from utils.codex_handoff import bundled_executable_selection, macos_process_handoff
from utils.evidence import (
    SubagentCalculation,
    agent_sessions,
    assert_completed_task_model,
    assert_subagent_routed,
    assistant_answers,
    completed_task_models,
    fresh_id,
)
from utils.macos_app import OSASCRIPT, MacApp, matches
from utils.managed import use_managed_config_fixture, use_smart_routing_fixture

pytestmark = [pytest.mark.managed_fixture, pytest.mark.macos_desktop, pytest.mark.codex]

# The CI job installs this app at a pinned version and the harness launches it with its updater
# off, so every launch must run exactly that build. Harness-latest installs the newest appcast
# build instead and leaves this unset.
CHATGPT_APP = Path("/Applications/ChatGPT.app")
PINNED_APP_VERSION = os.environ.get("CHATGPT_APP_VERSION") or None
# The managed_workspace_default fixture's Codex default model.
MANAGED_CODEX_MODEL = "system.ai.gpt-5-6-sol"
SMART_ROUTING_CODEX_MODEL = "system.ai.gpt-6-sol"


def select_engineering_onboarding(app: MacApp) -> None:
    """Select Engineering in either desktop onboarding control variant.

    26.1218+ can keep launch windows ordered out, so a still-windowless app is revealed once."""
    deadline = time.monotonic() + 180
    reveal_at = time.monotonic() + 20
    while True:
        tree = app.read_tree()
        if reveal_at and time.monotonic() >= reveal_at:
            if not any(row[0] == "AXWindow" for row in tree):
                app.reveal()
            reveal_at = None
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


@pytest.mark.codex_smart_routing
def test_ug_codex_desktop_macos_usage_schema(live_session, workspace):
    """Scenario: use the CI account to resolve usage fields in its own workspace.

    Expected: the public Databricks CLI executes the known metadata-only SELECT
    successfully and returns structured results. WHERE false returns no usage
    rows; this establishes query access and field resolution, not UI acceptance
    or actual request attribution. Credentials stay in the isolated CI home.
    """
    session = live_session
    profile = configure_databricks_token_profile(session, workspace)
    query = (
        "SELECT request_id, invocation_id, unix_millis(event_time) AS event_time_epoch_ms, "
        "session_metadata.client_session_id, session_metadata.client_subagent_id, "
        "session_metadata.coding_agent, session_metadata.surface, "
        "session_metadata.default_model, session_metadata.smart_router_name, "
        "invocation_metadata.source, invocation_metadata.trace_id, "
        "COALESCE(model_metadata.destination_model, model_provider_metadata.provider_model, "
        "destination_model) AS served_model, routing_information.attempts, request_tags, "
        "status_code FROM system.ai_gateway.usage WHERE false"
    )
    result = session.run(
        "experimental",
        "aitools",
        "tools",
        "query",
        query,
        "--profile",
        profile,
        "--output",
        "json",
        binary=session.which("databricks"),
        timeout=180,
    )
    data = json.loads(result.stdout)
    assert isinstance(data, (dict, list)), "Usage metadata query returned no structured result"
    session.record(
        "smart-router-usage-schema.json", {"workspace": workspace, "query": query, "result": data}
    )


def test_ug_codex_desktop_macos_completes_a_gateway_turn(live_session, workspace):
    """Scenario: configure managed Codex, open the ChatGPT desktop app, and ask Codex for a value.

    Expected: the app shows the answer, and its own Codex Desktop rollout, using ug's Databricks
    provider, records exactly that answer in a completed turn whose model is the managed system.ai
    GPT default. Onboarding is skipped through its visible buttons with one native click at each
    button's current frame, repeated on the Skip setup? confirmation while it stays, and the prompt
    is typed with real keystrokes, then submitted with Send; nothing is seeded. GUI rendering of other screens, MCP, tracing
    and revert while the app runs are not covered. A subsequent click on an absent label fails
    with the native accessibility tree before the fatal error, captured in command evidence.
    """
    session = live_session
    marker = fresh_id()
    use_managed_config_fixture(session, "managed_workspace_default")
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )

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
        assert_completed_task_model(session, "codex", marker, MANAGED_CODEX_MODEL)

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


@pytest.mark.codex_smart_routing
def test_ug_codex_desktop_macos_routes_a_completed_subagent(live_session, workspace):
    """Scenario: configure routing-enabled Codex and delegate a calculation in Desktop.

    Expected: the registered Desktop hook records a real router decision, a native child completes
    the tagged calculation on that selected model, and the parent completes on its configured
    model. The Codex UI is driven through visible onboarding controls and real keystrokes. Disabled
    routing and explicit child-model choices are covered by component and CLI hook tests.
    """
    session = live_session
    task = SubagentCalculation("41 + 44", "85")
    use_smart_routing_fixture(session, "codex", workspace)
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )

    with MacApp(session, CHATGPT_APP, "chatgpt") as app:
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        select_engineering_onboarding(app)
        app.click("AXButton", "Continue")
        app.click("AXButton", "Skip")
        dismiss_skip_setup_dialog(app)
        type_prompt(app, task.prompt)
        app.click("AXButton", "Send")
        try:
            wait_for_submitted_prompt(session, task.prompt)
            app.wait_for("AXStaticText", task.value, 300)
        finally:
            session.record("agent-sessions.json", agent_sessions(session, "codex"))
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", task.value):
            assert time.monotonic() < deadline, "The parent never recorded the completed turn"
            time.sleep(1)

    task.assert_completed(session, "codex", child=True)
    assert_subagent_routed(session, "codex", task)
    assert_completed_task_model(session, "codex", task.value, SMART_ROUTING_CODEX_MODEL)


@pytest.mark.codex_smart_routing
def test_ug_codex_desktop_macos_personal_opt_in_routes_a_completed_subagent(
    live_session, workspace
):
    """Scenario: on a workspace that does not turn Smart Routing on, a user with their own trusted
    Codex hook configures Codex, runs `ug chatgpt-desktop-smart-routing on`, starts Desktop and
    delegates a calculation, then quits Desktop and runs `off`.

    Expected: `on` leaves exactly one newly trusted hook, ug's, in the pinned Codex's own listing.
    The Desktop session started after `on` records a real router decision, a native child
    completes the tagged calculation on that selected model, and the parent completes on the
    workspace default. After `off`, ug's hook and trust record are gone and the user's hooks and
    trust are unchanged. Desktop launches once, after `on`, which stands in for the restart ug
    asks for; reloading the hook inside an already-running app is not covered.
    """
    session = live_session
    task = SubagentCalculation("37 + 46", "83")
    user_trust = write_trusted_user_hooks(session)
    use_smart_routing_fixture(session, "codex", workspace, smart_routing=False)
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )
    session.run("chatgpt-desktop-smart-routing", "on", timeout=120)
    assert_only_ug_hook_newly_trusted(session, user_trust)

    with MacApp(session, CHATGPT_APP, "chatgpt") as app:
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        select_engineering_onboarding(app)
        app.click("AXButton", "Continue")
        app.click("AXButton", "Skip")
        dismiss_skip_setup_dialog(app)
        type_prompt(app, task.prompt)
        app.click("AXButton", "Send")
        try:
            wait_for_submitted_prompt(session, task.prompt)
            app.wait_for("AXStaticText", task.value, 300)
        finally:
            session.record("agent-sessions.json", agent_sessions(session, "codex"))
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", task.value):
            assert time.monotonic() < deadline, "The parent never recorded the completed turn"
            time.sleep(1)

    task.assert_completed(session, "codex", child=True)
    assert_subagent_routed(session, "codex", task)
    assert_completed_task_model(session, "codex", task.value, SMART_ROUTING_CODEX_MODEL)

    session.run("chatgpt-desktop-smart-routing", "off", timeout=120)
    assert_user_hooks_unchanged_without_ug(session, user_trust)


@pytest.mark.codex_smart_routing
def test_ug_codex_desktop_macos_session_commands(live_session, workspace):
    """Scenario: launch the pinned Desktop through ug, then use its installed Smart Router skill.

    Expected: real composer sends complete status/logs/on/off/on turns in one native thread.
    Routed children complete before and after off, an explicitly requested child completes
    without a decision while off, and logs retain history and exact native reports. Repeated
    toggles preserve settings and parent model. Another native thread starts on and stays on
    while switching back confirms the first remains off. Local collection is not a GUI pass.
    """
    session = live_session
    use_smart_routing_fixture(session, "codex", workspace)
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )
    native_cli = macos_bundled_codex(CHATGPT_APP)
    session.record("bundled-codex-runtime.json", {"path": str(native_cli.relative_to(CHATGPT_APP))})
    session.run("--version", binary=native_cli, timeout=30)
    session.record("bundled-executable-selection.json", bundled_executable_selection(CHATGPT_APP))
    launcher = [str(session.binary), "chatgpt-desktop", "--native-cli", str(native_cli), "--app"]
    journey = []
    baseline = fresh_id()

    with MacApp(session, CHATGPT_APP, "chatgpt-commands", launcher=launcher) as app:
        session.record(
            "desktop-process-handoff-before-baseline.json",
            macos_process_handoff(app.proc.pid, CHATGPT_APP),
        )
        assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
        select_engineering_onboarding(app)
        app.click("AXButton", "Continue")
        app.click("AXButton", "Skip")
        dismiss_skip_setup_dialog(app)
        baseline_completed = False
        handoff = {}
        try:
            prompt = f"Reply with exactly {baseline} and nothing else."
            type_prompt(app, prompt)
            app.click("AXButton", "Send")
            wait_for_submitted_prompt(session, prompt)
            app.wait_for("AXStaticText", baseline, 300)
            deadline = time.monotonic() + 60
            while not completed_task_models(session, "codex", baseline):
                assert time.monotonic() < deadline, "Desktop never completed the baseline task"
                time.sleep(1)
            root = root_id_for_answer(session, baseline)
            assert_completed_task_model(session, "codex", baseline, SMART_ROUTING_CODEX_MODEL)
            baseline_completed = True
        finally:
            with suppress(OSError, ValueError, AssertionError, subprocess.SubprocessError):
                handoff = macos_process_handoff(app.proc.pid, CHATGPT_APP)
                session.record(
                    "desktop-process-handoff.json",
                    {"baseline_completed": baseline_completed, **handoff},
                )
            if not baseline_completed:
                with suppress(OSError, ValueError, AssertionError, subprocess.SubprocessError):
                    session.record("desktop-baseline-failure-ui.json", {"tree": app.read_tree()})
        assert handoff.get("available") and not handoff.get("truncated"), (
            "Desktop adapter processes could not be verified"
        )
        adapter_pids = {
            row["pid"]
            for row in handoff["processes"]
            if row["kind"] == "adapter" or row.get("adapter_argument_present") is True
        }
        wait_for_native_settings(session, adapter_pids)
        config_paths = [session.home / ".codex/config.toml", session.home / ".codex/hooks.json"]
        settings = {path: path.read_bytes() for path in config_paths if path.is_file()}
        settings_timeline = []
        previous_settings = settings

        def record_settings(phase, action):
            nonlocal previous_settings
            current = {path: path.read_bytes() for path in settings}
            settings_timeline.append(
                {
                    "at": utc_now(),
                    "phase": phase,
                    "action": action,
                    "since_baseline": settings_diagnostics(settings, current),
                    "since_previous": settings_diagnostics(previous_settings, current),
                }
            )
            previous_settings = current
            session.record("smart-router-settings-timeline.json", settings_timeline)

        record_settings("baseline", "none")

        def command(text, *, thread_id=root, state=None):
            action = (
                "logs-detail"
                if text.startswith("$smart-router logs --id ")
                else text.rsplit(" ", 1)[-1]
            )
            record_settings("command_before", action)
            previous = completed_turn_ids(thread_records(session, thread_id))
            started = utc_now()
            type_prompt(app, text)
            app.click("AXButton", "Send")
            wait_for_submitted_prompt(session, text)
            try:
                evidence = wait_for_command(session, thread_id, text, previous)
            except AssertionError:
                with suppress(OSError, ValueError, AssertionError, subprocess.SubprocessError):
                    session.record(
                        "smart-router-command-failure-ui.json",
                        {"thread_id": thread_id, "prompt": text, "tree": app.read_tree()},
                    )
                    session.record(
                        "desktop-process-handoff-failure.json",
                        macos_process_handoff(app.proc.pid, CHATGPT_APP),
                    )
                raise
            record_settings("command_after", action)
            assert evidence["models"] == [SMART_ROUTING_CODEX_MODEL], evidence
            if state is not None:
                assert all(result.get("enabled") is state for result in evidence["results"]), (
                    evidence
                )
            journey.append({"submitted_at": started, **evidence})
            session.record("smart-router-journey.json", journey)
            session.record(f"smart-router-ui-{len(journey)}.json", {"tree": app.read_tree()})
            return evidence["results"][-1]

        command("$smart-router status", state=True)
        assert not routing_decisions(session, root), "Startup unexpectedly routed a child"
        command("$smart-router logs")
        command("$smart-router on")
        command("$smart-router status", state=True)

        for phase, task in (
            ("on", SubagentCalculation("31 + 44", "75")),
            ("off", SubagentCalculation("32 + 44", "76")),
            ("on-again", SubagentCalculation("33 + 44", "77")),
        ):
            record_settings("task_before", phase)
            before = routing_decisions(session, root)
            started = utc_now()
            prompt = task.prompt
            type_prompt(app, prompt)
            app.click("AXButton", "Send")
            wait_for_submitted_prompt(session, prompt)
            try:
                app.wait_for("AXStaticText", task.value, 300, scroll_to_bottom=True)
                deadline = time.monotonic() + 90
                while not task.completed(session, "codex", child=True) or not completed_task_models(
                    session, "codex", task.value
                ):
                    assert time.monotonic() < deadline, (
                        f"Desktop never completed both {phase} tasks"
                    )
                    time.sleep(1)
            except AssertionError:
                with suppress(OSError, ValueError):
                    record_task_failure(session, root, prompt, task.value, phase)
                raise
            record_settings("task_after", phase)
            task.assert_completed(session, "codex", child=True)
            expected_child_model = (
                MANAGED_CODEX_MODEL if phase == "off" else SMART_ROUTING_CODEX_MODEL
            )
            assert_completed_task_model(session, "codex", task.value, expected_child_model)
            after = routing_decisions(session, root)
            if phase == "off":
                assert after == before, "Off-phase child created a new router decision"
            else:
                assert_subagent_routed(session, "codex", task)
                assert len(after) > len(before), f"No new decision in {phase} phase"
            journey.append(
                {
                    "phase": phase,
                    "submitted_at": started,
                    "completed_at": utc_now(),
                    "thread_id": root,
                    "marker": task.marker,
                    "decisions": after[len(before) :],
                }
            )
            session.record("smart-router-journey.json", journey)
            log_result = command("$smart-router logs")
            if phase == "on":
                decision_id = latest_log_id(log_result["report"])
                command(f"$smart-router logs --id {decision_id}")
                command("$smart-router off")
                command("$smart-router status", state=False)
                command("$smart-router off")
                command("$smart-router logs")
            elif phase == "off":
                command("$smart-router on")
                command("$smart-router status", state=True)
                command("$smart-router on")

        command("$smart-router off")
        command("$smart-router status", state=False)
        command("$smart-router logs")
        current_settings = {path: path.read_bytes() for path in settings}
        settings_match = desktop_settings_preserved(settings, current_settings)
        if not settings_match:
            session.record(
                "smart-router-settings-failure.json",
                {"files": settings_diagnostics(settings, current_settings)},
            )
        assert settings_match, (
            "Codex settings changed outside Desktop-owned marketplace/plugin roots"
        )

        def shortcut(key, modifiers):
            script = (
                'on run argv\ntell application "System Events"\n'
                "set frontmost of (first process whose unix id is (item 1 of argv as integer)) to true\n"
                f"keystroke {key} using {{{modifiers}}}\nend tell\nend run"
            )
            session.run("-e", script, str(app.proc.pid), binary=OSASCRIPT, timeout=60)

        shortcut('"n"', "command down")
        other_answer = fresh_id()
        prompt = f"Reply with exactly {other_answer} and nothing else."
        type_prompt(app, prompt)
        app.click("AXButton", "Send")
        wait_for_submitted_prompt(session, prompt)
        app.wait_for("AXStaticText", other_answer, 300)
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", other_answer):
            assert time.monotonic() < deadline, "Second Desktop thread did not complete"
            time.sleep(1)
        other_root = root_id_for_answer(session, other_answer)
        assert other_root != root
        command("$smart-router status", thread_id=other_root, state=True)
        shortcut("tab", "control down, shift down")
        command("$smart-router status", state=False)
        shortcut("tab", "control down")
        command("$smart-router status", thread_id=other_root, state=True)
        session.record("agent-sessions.json", agent_sessions(session, "codex"))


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
