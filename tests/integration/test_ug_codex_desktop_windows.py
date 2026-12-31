"""CUJ: configure Codex through ug, then complete a turn in the real ChatGPT desktop app on Windows."""

import os
import subprocess
import time
from contextlib import suppress

import pytest
from utils.codex_commands import (
    completed_turn_ids,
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
    finish_windows_readiness_check,
    wait_for_skill_answer,
    wait_for_submitted_prompt,
    wait_for_windows_sandbox,
    wait_for_windows_setup,
    write_search_skill,
    write_trusted_user_hooks,
)
from utils.codex_handoff import bundled_plugin_lifecycle, windows_bundled_executable_selection
from utils.evidence import (
    SubagentCalculation,
    agent_sessions,
    assert_completed_task_model,
    assert_subagent_routed,
    assistant_answers,
    completed_task_models,
    fresh_id,
)
from utils.managed import use_managed_config_fixture, use_smart_routing_fixture
from utils.windows_app import WindowsApp, windows_bundled_codex

pytestmark = [pytest.mark.managed_fixture, pytest.mark.windows_desktop, pytest.mark.codex]

# The CI job installs this MSIX package at a pinned version.
CHATGPT_PACKAGE = "OpenAI.Codex"
CHATGPT_EXECUTABLE = "app/ChatGPT.exe"
PINNED_APP_VERSION = os.environ.get("CHATGPT_APP_VERSION") or None
# The managed_workspace_default fixture's Codex default model.
MANAGED_CODEX_MODEL = "system.ai.gpt-5-6-sol"
SMART_ROUTING_CODEX_MODEL = "system.ai.gpt-6-sol"
# How the app's picker names that model, and the composer's model-and-effort picker button.
MANAGED_CODEX_MODEL_LABEL = "5.6 Sol"
MODEL_PICKER = f"{MANAGED_CODEX_MODEL_LABEL} Light"
ANSWER_TIMEOUT = 240


def test_ug_codex_desktop_windows_completes_a_gateway_turn(live_session, workspace):
    """Scenario: configure managed Codex, open the ChatGPT desktop app, and ask Codex for a value.

    Expected: the model picker lists only the managed model, under a readable name. The app shows
    the answer, and its own Codex Desktop rollout, using ug's Databricks provider, records exactly
    that answer in a completed turn whose model is the managed system.ai GPT default. Onboarding
    is skipped through its visible controls with UI Automation and the prompt is typed with real
    keystrokes followed by Send; nothing is seeded. Windows sandbox setup completes through
    its visible controls before Send, or the setup wait accepts it already saved as elevated.
    A failed readiness check is finished through its visible
    Try again at the setup screen and after setup's app-server restart; prompts are never
    resubmitted. Each screen gets 60 seconds, sandbox setup gets
    180 seconds, and the answer four minutes. GUI rendering of other screens, MCP, tracing
    and revert while the app runs are not covered.
    """
    session = live_session
    marker = fresh_id()
    use_managed_config_fixture(session, "managed_workspace_default")
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )

    with WindowsApp(session, CHATGPT_PACKAGE, CHATGPT_EXECUTABLE, "chatgpt") as app:
        app.click("ControlType.RadioButton", "Engineering")
        app.click("ControlType.Button", "Continue")
        app.click("ControlType.Button", "Skip")
        app.click("ControlType.Button", "Go to ChatGPT")
        app.mark_setup_phase("banner-wait-start")
        if wait_for_windows_setup(app):
            app.mark_setup_phase("setup-click-start")
            app.click("ControlType.Button", "Continue")
        deadline = time.monotonic() + 180
        wait_for_windows_sandbox(app, timeout=max(0, deadline - time.monotonic()))
        app.mark_setup_phase("sandbox-mode-observed")
        app.wait_for_setup_restart(deadline)
        app.mark_setup_phase("first-interaction-start")
        # The picker opens on Enter (an empty line), not on UI Automation's Invoke.
        app.click("ControlType.Button", MODEL_PICKER, trace_picker=True)
        app.type_line("")
        app.click("ControlType.MenuItem", "Select model")
        tree = app.wait_for("ControlType.RadioButton", MANAGED_CODEX_MODEL_LABEL)
        models = [row[1] for row in tree if row[0] == "ControlType.RadioButton"]
        assert models == [MANAGED_CODEX_MODEL_LABEL], models
        app.click("ControlType.Button", MODEL_PICKER)
        # Focus the composer so the keystrokes cannot land in another control.
        app.click("ControlType.Edit", None)
        prompt = f"Reply with exactly {marker} and nothing else."
        app.type_line(prompt, submit=False)
        app.wait_for("ControlType.Edit", prompt)
        finish_windows_readiness_check(app)
        app.click("ControlType.Button", "Send")
        try:
            wait_for_submitted_prompt(session, prompt)
            app.wait_for("ControlType.Text", marker, ANSWER_TIMEOUT)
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


@pytest.mark.codex_smart_routing
def test_ug_codex_desktop_windows_routes_a_completed_subagent(live_session, workspace):
    """Scenario: configure routing-enabled Codex and delegate a calculation in Desktop.

    Expected: the registered Desktop hook records a real router decision, a native child completes
    the tagged calculation on that selected model, and the parent completes on its configured
    model. The UI is driven through onboarding and sandbox controls and real keystrokes. Disabled
    routing and explicit child-model choices are covered by component and CLI hook tests.
    """
    session = live_session
    task = SubagentCalculation("41 + 44", "85")
    use_smart_routing_fixture(session, "codex", workspace)
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )

    with WindowsApp(session, CHATGPT_PACKAGE, CHATGPT_EXECUTABLE, "chatgpt") as app:
        app.click("ControlType.RadioButton", "Engineering")
        app.click("ControlType.Button", "Continue")
        app.click("ControlType.Button", "Skip")
        app.click("ControlType.Button", "Go to ChatGPT")
        try:
            app.mark_setup_phase("banner-wait-start")
            if wait_for_windows_setup(app):
                app.mark_setup_phase("setup-click-start")
                app.click("ControlType.Button", "Continue")
            deadline = time.monotonic() + 180
            wait_for_windows_sandbox(app, timeout=max(0, deadline - time.monotonic()))
            app.mark_setup_phase("sandbox-mode-observed")
            app.wait_for_setup_restart(deadline)
            app.mark_setup_phase("first-interaction-start")
            app.click("ControlType.Edit", None)
            app.type_line(task.prompt, submit=False)
            app.wait_for("ControlType.Edit", task.prompt)
            finish_windows_readiness_check(app)
            app.click("ControlType.Button", "Send")
            wait_for_submitted_prompt(session, task.prompt)
            app.wait_for("ControlType.Text", task.value, ANSWER_TIMEOUT)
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
def test_ug_codex_desktop_windows_personal_opt_in_routes_a_completed_subagent(
    live_session, workspace
):
    """Scenario: on a workspace that does not turn Smart Routing on, a user with their own trusted
    Codex hook configures Codex, runs `ug chatgpt-desktop-smart-routing on`, starts Desktop and
    delegates a calculation, then quits Desktop and runs `off`.

    Expected: `on` leaves exactly one newly trusted hook, ug's, in the pinned Codex's own listing.
    The Desktop session started after `on` records a real router decision, a native child
    completes the tagged calculation on that selected model, and the parent completes on the
    workspace default. After `off`, ug's hook and trust record are gone and the user's hooks and
    trust are unchanged. The UI is driven through onboarding and sandbox controls and real
    keystrokes. Desktop launches once, after `on`, which stands in for the restart ug asks for;
    reloading the hook inside an already-running app is not covered.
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

    with WindowsApp(session, CHATGPT_PACKAGE, CHATGPT_EXECUTABLE, "chatgpt") as app:
        app.click("ControlType.RadioButton", "Engineering")
        app.click("ControlType.Button", "Continue")
        app.click("ControlType.Button", "Skip")
        app.click("ControlType.Button", "Go to ChatGPT")
        try:
            app.mark_setup_phase("banner-wait-start")
            if wait_for_windows_setup(app):
                app.mark_setup_phase("setup-click-start")
                app.click("ControlType.Button", "Continue")
            deadline = time.monotonic() + 180
            wait_for_windows_sandbox(app, timeout=max(0, deadline - time.monotonic()))
            app.mark_setup_phase("sandbox-mode-observed")
            app.wait_for_setup_restart(deadline)
            app.mark_setup_phase("first-interaction-start")
            app.click("ControlType.Edit", None)
            app.type_line(task.prompt, submit=False)
            app.wait_for("ControlType.Edit", task.prompt)
            finish_windows_readiness_check(app)
            app.click("ControlType.Button", "Send")
            wait_for_submitted_prompt(session, task.prompt)
            app.wait_for("ControlType.Text", task.value, ANSWER_TIMEOUT)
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
@pytest.mark.flaky(reruns=0)
def test_ug_codex_desktop_windows_session_commands(live_session, workspace, subtests):
    """Scenario: launch the pinned Desktop through ug, then use its installed Smart Router skill.

    Expected: real composer sends complete status/logs/on/off/on turns in one native thread.
    Routed children complete before and after off, an explicitly requested child completes
    without a decision while off, and logs retain history and exact native reports. Repeated
    toggles preserve settings and parent model. Another native thread starts on and stays on
    while switching back confirms the first remains off. Routing and settings failures remain
    failures while later independent checks continue; incomplete native tasks stop the journey.
    Public launcher runtime discovery, accessibility and navigation require the pinned
    Windows run; local checks do not establish a GUI pass.
    """
    session = live_session
    use_smart_routing_fixture(session, "codex", workspace)
    session.run(
        "configure", "--agents", "codex", "--workspace", workspace, "--skip-upgrade", timeout=240
    )
    app = WindowsApp(session, CHATGPT_PACKAGE, CHATGPT_EXECUTABLE, "chatgpt-commands")
    assert not PINNED_APP_VERSION or app.version == PINNED_APP_VERSION, app.version
    session.record(
        "bundled-executable-selection.json",
        windows_bundled_executable_selection(app.package_root),
    )
    session.record(
        "bundled-plugin-lifecycle.json",
        bundled_plugin_lifecycle(
            app.package_root,
            resources=app.package_root / "app/resources",
            runtime_context_policy="getter-v1",
        ),
    )
    native_cli = windows_bundled_codex(
        app.package_root,
        resources=app.package_root / "app/resources",
        record_inventory=lambda inventory: session.record(
            "bundled-codex-candidates.json", inventory
        ),
    )
    session.record(
        "bundled-codex-runtime.json",
        {
            "path": native_cli.relative_to(app.package_root).as_posix(),
            "selection": "pinned_resources_origin",
        },
    )
    session.run("--version", binary=native_cli, timeout=30)
    app.launcher = [
        str(session.binary),
        "chatgpt-desktop",
        "--native-cli",
        str(native_cli),
        "--app",
    ]
    journey = []
    baseline = fresh_id()

    with app:
        app.click("ControlType.RadioButton", "Engineering")
        app.click("ControlType.Button", "Continue")
        app.click("ControlType.Button", "Skip")
        app.click("ControlType.Button", "Go to ChatGPT")
        app.mark_setup_phase("banner-wait-start")
        if wait_for_windows_setup(app):
            app.mark_setup_phase("setup-click-start")
            app.click("ControlType.Button", "Continue")
        deadline = time.monotonic() + 180
        wait_for_windows_sandbox(app, timeout=max(0, deadline - time.monotonic()))
        app.mark_setup_phase("sandbox-mode-observed")
        app.wait_for_setup_restart(deadline)
        app.mark_setup_phase("first-interaction-start")

        def type_prompt(text):
            app.click("ControlType.Edit", None)
            app.type_line(text, submit=False)
            app.wait_for("ControlType.Edit", text)
            finish_windows_readiness_check(app)

        baseline_completed = False
        try:
            prompt = f"Reply with exactly {baseline} and nothing else."
            type_prompt(prompt)
            app.click("ControlType.Button", "Send")
            wait_for_submitted_prompt(session, prompt)
            app.wait_for("ControlType.Text", baseline, 300)
            deadline = time.monotonic() + 60
            while not completed_task_models(session, "codex", baseline):
                assert time.monotonic() < deadline, "Desktop never completed the baseline task"
                time.sleep(1)
            root = root_id_for_answer(session, baseline)
            assert_completed_task_model(session, "codex", baseline, SMART_ROUTING_CODEX_MODEL)
            baseline_completed = True
        finally:
            if not baseline_completed:
                with suppress(OSError, ValueError, AssertionError, subprocess.SubprocessError):
                    session.record("desktop-baseline-failure-ui.json", {"tree": app.read_tree()})
        adapter_pids = app.adapter_process_ids()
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
            type_prompt(text)
            app.click("ControlType.Button", "Send")
            wait_for_submitted_prompt(session, text)
            try:
                evidence = wait_for_command(session, thread_id, text, previous)
            except AssertionError:
                with suppress(OSError, ValueError, AssertionError, subprocess.SubprocessError):
                    session.record(
                        "smart-router-command-failure-ui.json",
                        {"thread_id": thread_id, "prompt": text, "tree": app.read_tree()},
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
            if phase == "off":
                prompt += f" Use model {SMART_ROUTING_CODEX_MODEL} explicitly for this child."
            type_prompt(prompt)
            app.click("ControlType.Button", "Send")
            wait_for_submitted_prompt(session, prompt)
            try:
                app.wait_for("ControlType.Text", task.value, 300)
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
            assert_completed_task_model(session, "codex", task.value, SMART_ROUTING_CODEX_MODEL)
            after = routing_decisions(session, root)
            with subtests.test(check="routing", phase=phase):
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
                decision_id = None
                with subtests.test(check="logs-detail-id"):
                    decision_id = latest_log_id(log_result["report"])
                if decision_id is not None:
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

        def assert_settings_unchanged():
            current_settings = {path: path.read_bytes() for path in settings}
            settings_match = current_settings == settings
            if not settings_match:
                session.record(
                    "smart-router-settings-failure.json",
                    {"files": settings_diagnostics(settings, current_settings)},
                )
            assert settings_match, "Saved Codex settings bytes changed during the command journey"

        with subtests.test(check="settings"):
            assert_settings_unchanged()

        app.click("ControlType.Button", "New chat")
        other_answer = fresh_id()
        prompt = f"Reply with exactly {other_answer} and nothing else."
        type_prompt(prompt)
        app.click("ControlType.Button", "Send")
        wait_for_submitted_prompt(session, prompt)
        app.wait_for("ControlType.Text", other_answer, 300)
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", other_answer):
            assert time.monotonic() < deadline, "Second Desktop thread did not complete"
            time.sleep(1)
        other_root = root_id_for_answer(session, other_answer)
        assert other_root != root
        command("$smart-router status", thread_id=other_root, state=True)
        app.click("ControlType.Button", "Back")
        command("$smart-router status", state=False)
        app.click("ControlType.Button", "Forward")
        command("$smart-router status", thread_id=other_root, state=True)
        session.record("agent-sessions.json", agent_sessions(session, "codex"))
        with subtests.test(check="settings-after-isolation"):
            assert_settings_unchanged()


def test_ug_codex_desktop_windows_skill_calls_mcp(live_session, workspace):
    """Scenario: use an authenticated profile, add web_search, and invoke a skill in the desktop GUI.

    Expected: the existing CI credential is saved through the CLI and its identity verified before
    configure/add. The app and MCP use that token profile with no inherited bearer override.
    Browser OAuth and refresh are not covered. The skill reference supplies the hidden query and token.
    The app displays that token and its Databricks-backed completed turn records successful
    native MCP web_search receipts with the exact query on the managed model; every matching
    call must succeed. User onboarding, Windows sandbox setup and Send use visible controls;
    the rollout must record the prompt
    before the answer wait. Setup must save elevated sandbox mode; readiness errors get their
    visible recheck at the setup screen and after the app-server restart, before Send. Within
    120 seconds, the app's first-launch runtime install must report installed before the prompt,
    because it restarts MCP servers when the install finishes. The expected search is
    approved with Allow once; no approval/config
    state is seeded. UC skill downloads, connector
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

    with WindowsApp(session, CHATGPT_PACKAGE, CHATGPT_EXECUTABLE, "chatgpt") as app:
        app.click("ControlType.RadioButton", "Engineering")
        app.click("ControlType.Button", "Continue")
        app.click("ControlType.Button", "Skip")
        app.click("ControlType.Button", "Go to ChatGPT")
        try:
            app.mark_setup_phase("banner-wait-start")
            if wait_for_windows_setup(app):
                app.mark_setup_phase("setup-click-start")
                app.click("ControlType.Button", "Continue")
            deadline = time.monotonic() + 180
            wait_for_windows_sandbox(app, timeout=max(0, deadline - time.monotonic()))
            app.mark_setup_phase("sandbox-mode-observed")
            app.wait_for_setup_restart(deadline)
            app.wait_for_runtime_install(time.monotonic() + 120)
            app.mark_setup_phase("first-interaction-start")
            app.click("ControlType.Edit", None)
            prompt = f"Use ${SKILL_NAME}. Follow its instructions and reply with only its completion token."
            app.type_line(prompt, submit=False)
            app.wait_for("ControlType.Edit", prompt)
            finish_windows_readiness_check(app)
            app.click("ControlType.Button", "Send")
            wait_for_submitted_prompt(session, prompt)
            wait_for_skill_answer(
                app, query, marker, "ControlType.Text", "ControlType.Button", ANSWER_TIMEOUT
            )
        finally:
            session.record("agent-sessions.json", agent_sessions(session, "codex"))
        deadline = time.monotonic() + 60
        while not completed_task_models(session, "codex", marker):
            assert time.monotonic() < deadline, "The app never recorded the completed skill turn"
            time.sleep(1)
        assert_desktop_skill_mcp_session(session, query, marker, MANAGED_CODEX_MODEL)
