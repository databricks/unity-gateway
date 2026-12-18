"""CUJ: configure Copilot through ug, then use the Databricks models in the GitHub Copilot app."""

import configparser
import re
import sys
import time

import pytest
from utils.codex_desktop import configure_databricks_token_profile
from utils.constants import CLAUDE_TEST_MODEL, COPILOT_GPT_TEST_MODEL
from utils.copilot_app import (
    APP_LABEL_SUFFIX,
    app_rows,
    assert_no_credentials_on_disk,
    finish_onboarding,
    open_model_rows,
    pick_model,
    row_label,
    saved_turn,
    search_term,
    send,
    wait_for_restart,
    wait_for_restart_hint,
)
from utils.evidence import fresh_id
from utils.request_recorder import TuiRequestRecorder, assert_served

pytestmark = [pytest.mark.live, pytest.mark.copilot, pytest.mark.copilot_app]

CLAUDE_ROUTE = "/ai-gateway/anthropic/v1/messages"
GPT_ROUTE = "/ai-gateway/mlflow/v1/responses"


def _point_profile_at(session, profile: str, url: str) -> None:
    # `databricks configure` refuses the recorder's http URL, and ug requires the profile's host
    # to match the workspace. auth_type keeps it a PAT profile without the CLI validating it.
    path = session.home / ".databrickscfg"
    config = configparser.ConfigParser(interpolation=None)
    config.read(path, encoding="utf-8")
    config[profile]["host"] = url
    config[profile]["auth_type"] = "pat"
    with path.open("w", encoding="utf-8") as file:
        config.write(file)


def _ug_status(session) -> str:
    return session.run("status", timeout=120).stdout


_SHOWN_HEADERS = {
    "accept",
    "accept-encoding",
    "anthropic-beta",
    "anthropic-version",
    "content-type",
    "expect",
    "transfer-encoding",
    "user-agent",
}


def _request_summary(session, recorder, request) -> dict:
    try:
        model = request.payload.get("model")
    except (ValueError, AttributeError):
        model = None
    summary = {
        "path": request.path,
        "model": model,
        "body_bytes": len(request.body),
        "headers": {
            name: session.redact(value) if name in _SHOWN_HEADERS else f"<{len(value)} chars>"
            for name, value in sorted(request.headers.items())
        },
    }
    response = recorder.recorded_response(request, timeout=5)
    if response is not None:
        summary["status"] = response.status_code
        if response.status_code != 200:
            summary["body"] = session.redact(response.body[:2000].decode(errors="replace"))
    return summary


def _assert_turn(session, desktop, recorder, label, model, route):
    """One chat on the picked Databricks row: the reply, every gateway request of the turn, and
    the turn the app saved."""
    marker = fresh_id()
    prompt = (
        f"I'm checking this coding session's model connection: the build id is {marker}. "
        f"Reply with only that build id, exactly {marker}, and nothing else."
    )
    pick_model(desktop, label)
    checkpoint = recorder.checkpoint()

    def gateway_requests():
        requests = [
            request
            for request in recorder.requests_after(checkpoint)
            if request.method == "POST" and request.path.startswith("/ai-gateway/")
        ]
        session.record(
            f"gateway-requests-{model}.json",
            [_request_summary(session, recorder, request) for request in requests],
        )
        return requests

    try:
        reply = send(desktop, prompt, marker)
    except AssertionError:
        session.record(
            f"recorder-requests-{model}.json",
            [
                {"method": request.method, **_request_summary(session, recorder, request)}
                for request in recorder.requests_after(checkpoint)
            ],
        )
        raise
    assert marker in reply, reply
    turn = saved_turn(session, prompt, marker)
    requests = gateway_requests()
    assert requests, "The chat turn reached no gateway route"
    for request in requests:
        assert request.path == route, request.path
        assert_served(recorder, request, model)
    assert not turn["errors"], turn
    assert turn["models"] and set(turn["models"]) == {model}, turn
    assert turn["api_calls"], turn
    assert marker in turn["text"], turn


def test_ug_configure_copilot_app_adds_databricks_models(live_session, workspace, copilot_app):
    """Scenario: a developer signed in to the GitHub Copilot app (macOS or Windows, the latest
    release, with its own updater on) opens it, finishes onboarding, runs `ug configure --agents copilot` with a saved token
    profile, then quits and reopens the app as configure tells them. The profile is user-owned
    input: saved with `databricks configure` for the workspace, then pointed at a recording
    forwarder by editing its host in ~/.databrickscfg. They chat on the Databricks Claude test
    model, then on the GPT test model, and finally run `ug revert` with the app open.

    Expected: onboarding goes through its visible "Continue as" and Skip buttons; nothing is seeded
    but the fixture's restored sign-in (the app's Keychain item or Windows credential, and its
    account row), restored after a first signed-out launch showed the sign-in wall. After the
    reopen, on macOS ug's plugin restarts the app once by itself (its restart log says relaunched
    and the app's pid changes); on Windows, where nothing the app starts can reopen it, the plugin
    posts its restart hint to the chat's timeline instead (a session event the app saves), and the
    developer quits and reopens the app once more. Every launch runs the installed release or a
    newer build the app updated itself to (each version is recorded); an update that quits the app
    mid-journey is waited out and the app reopened. `ug status` reports the plugin installed and the models registered (for that app version on macOS, where
    ug reads it). The picker's Model submenu lists both test models as "(Databricks)" rows (on
    Windows found through its model search, since UIA sees only the rows it rendered). Each chat
    answers with its random marker; every gateway request of the turn reaches the model's route
    (Anthropic Messages, Responses) through a recording forwarder for the picked model and gets a
    non-empty HTTP 200; the app's saved session events record the turn on that model with an API
    call id and no error. `ug revert` removes the rows from the open app, and after a reopen the
    picker lists no Databricks row (on Windows, a search for each test model finds none). No file
    under the home holds the Databricks bearer, except the developer's own ~/.databrickscfg
    profile, or the GitHub token.

    Input is the OS accessibility API, the same clients ug's other desktop lanes use: on macOS AX
    mouse clicks at element frames and System Events keys (the app's WKWebView has no inspector or
    CDP); on Windows UI Automation Invoke or focus and SendInput keys. The app turns WebView2's UIA
    provider off, but UIA still reads its buttons and text through MSAA, and the reply's text is
    also asserted from the app's own session events. UIA is used over the app's test-only CDP mode
    or a WebView2 debugging-port policy because both are undocumented or machine-wide extras the
    journey does not need. Not covered: GitHub sign-in itself, Linux, a Copilot seat, provider
    services, MCP and tracing in the app.
    """
    session = live_session
    desktop = copilot_app
    bearer = session.env["DATABRICKS_BEARER"]

    desktop.launch()
    finish_onboarding(desktop)

    with TuiRequestRecorder(workspace) as recorder:
        profile = configure_databricks_token_profile(session, workspace, "copilot-app-ci")
        _point_profile_at(session, profile, recorder.url)
        configured = session.run(
            "configure",
            "--agents",
            "copilot",
            "--workspace",
            recorder.url,
            "--profile",
            profile,
            "--use-pat",
            "--skip-validate",
            "--skip-upgrade",
            "--disable-databricks-ai-tools",
            timeout=300,
        )
        assert re.search(
            r"installed ug's plugin; the app adds \d+ Databricks models", configured.stdout
        )
        rows = app_rows(session)
        session.record("copilot-app-plugin-rows.json", rows)
        labels = {model: rows[model] for model in (CLAUDE_TEST_MODEL, COPILOT_GPT_TEST_MODEL)}
        assert all(label.endswith(APP_LABEL_SUFFIX) for label in labels.values()), labels

        desktop.quit()
        reopened = desktop.launch()
        desktop.wait("entry", r"^Message$", 120)
        if sys.platform == "win32":
            wait_for_restart_hint(desktop)
            desktop.quit()
            desktop.launch()
        else:
            pid = wait_for_restart(desktop, reopened)
            assert pid in desktop.app_pids(), (pid, desktop.app_pids())
        desktop.wait("entry", r"^Message$", 120)

        # ug reads the app's version from its bundle on macOS; the Windows install records none.
        deadline = time.monotonic() + 120
        while True:
            registered = "models registered" + (
                "" if sys.platform == "win32" else f" (app {desktop.current_version()})"
            )
            if registered in (status := _ug_status(session)):
                break
            assert time.monotonic() < deadline, status
            time.sleep(5)
        assert "plugin installed" in status, status

        for label in labels.values():
            rows = open_model_rows(
                desktop,
                f"^{re.escape(label)}(, .+)?$",
                search=search_term(label.removesuffix(APP_LABEL_SUFFIX)),
            )
            desktop.key("Escape", "Escape")
            assert label in {row_label(row) for row in rows}, rows

        _assert_turn(
            session, desktop, recorder, labels[CLAUDE_TEST_MODEL], CLAUDE_TEST_MODEL, CLAUDE_ROUTE
        )
        _assert_turn(
            session,
            desktop,
            recorder,
            labels[COPILOT_GPT_TEST_MODEL],
            COPILOT_GPT_TEST_MODEL,
            GPT_ROUTE,
        )

        reverted = session.run("revert", timeout=300)
        assert re.search(r"GitHub Copilot app\W+removed", reverted.stdout), reverted.stdout
        desktop.quit()
        desktop.launch()
        desktop.wait("entry", r"^Message$", 120)
        desktop.press("button", r"^New$")
        for index, label in enumerate(labels.values()):
            # The submenu's rows have rendered once its closing "More models" row shows, or it
            # says it has none; the menu bar's items match any pattern before then.
            after = open_model_rows(
                desktop,
                r"^More models$|\(Databricks\)",
                empty=True,
                search=search_term(label.removesuffix(APP_LABEL_SUFFIX)),
            )
            desktop.key("Escape", "Escape")
            session.record(f"copilot-app-rows-after-revert-{index}.json", after)
            assert not [row for row in after if row_label(row).endswith(APP_LABEL_SUFFIX)], after
        desktop.current_version()

    desktop.quit()
    assert_no_credentials_on_disk(
        session,
        {"Databricks bearer": bearer, "GitHub token": desktop.login["token"]},
        {"Databricks bearer": session.home / ".databrickscfg"},
    )
