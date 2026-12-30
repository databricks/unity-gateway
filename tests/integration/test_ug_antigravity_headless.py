"""CUJs for using Google Antigravity CLI from scripts through installed ug."""

import json
import os
import re

import pytest
from utils.agents import antigravity
from utils.evidence import FileTask, assert_no_bearer_on_disk, fresh_id
from utils.request_recorder import TuiRequestRecorder, assert_served

pytestmark = [pytest.mark.live, pytest.mark.antigravity]

AGY_SETTINGS = ".gemini/antigravity-cli/settings.json"


def _configure(session, workspace):
    session.run(
        "configure",
        "--agents",
        "antigravity",
        "--workspace",
        workspace,
        "--skip-upgrade",
        "--disable-databricks-ai-tools",
        timeout=240,
    )


def _ask(session, prompt, *ug_options, command="antigravity", timeout=300):
    try:
        return session.run(
            command,
            *ug_options,
            "--",
            "-p",
            prompt,
            *antigravity.HEADLESS_ARGS,
            timeout=timeout,
        )
    finally:
        antigravity.requested_urls(session)


def _allow_tools(session, *rules):
    """A user's own Antigravity permission rules: an ordinary scenario input, kept by ug."""
    path = session.home / AGY_SETTINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"permissions": {"allow": list(rules)}}, indent=2) + "\n")
    return path, path.read_bytes()


def _assert_through_ug_proxy(session, route="gemini/v1beta/models/"):
    """Every model request went to ug's loopback proxy in gateway mode, never to Google."""
    urls = antigravity.requested_urls(session)
    assert urls, "Antigravity logged no model requests"
    assert all(
        re.match(rf"http://127\.0\.0\.1:\d+/ai-gateway/{re.escape(route)}", url) for url in urls
    ), urls
    assert antigravity.gateway_authenticated(session)


def test_ug_antigravity_headless_completes_file_task(live_session, workspace):
    """Scenario: configure Antigravity CLI, then run a headless prompt through `ug antigravity`.

    Expected: Antigravity starts in gateway mode without Google sign-in, reads the fixture with
    its `read_file` tool, and its final answer contains the unknown value. Every model request
    goes to ug's loopback proxy, and no file under the session home holds the Databricks
    credential (the proxy keeps it in memory).
    """
    session = live_session
    task = FileTask(session)
    _configure(session, workspace)
    assert "antigravity" in session.workspace_state()["available_tools"]

    result = _ask(session, task.prompt)

    task.assert_headless_answer("antigravity", result)
    _assert_through_ug_proxy(session)
    assert_no_bearer_on_disk(session)


def test_ug_antigravity_headless_accepts_early_stream_headers(live_session, workspace):
    """Scenario: force ug's early-headers path (threshold 0.05 s, far below the real gateway's
    time to first headers) and run a headless prompt.

    Expected: ug's proxy logs that it sent its own `200 text/event-stream` before the gateway
    answered, and Antigravity still completes with the model's answer on exactly one model
    request (no retry). This exercises the path that stops 60 s header timeouts; it cannot
    create a 60 s delay, and keepalive comments (every 15 s) only appear if the gateway is slower
    than that, so they are not asserted.
    """
    session = live_session
    session.env["UG_ANTIGRAVITY_EARLY_HEADERS_AFTER_S"] = "0.05"
    _configure(session, workspace)
    value = fresh_id()

    result = _ask(session, f"Reply with exactly this token and nothing else: {value}")

    events = [
        json.loads(line.removeprefix("[ucode-relay] "))
        for line in result.stderr.splitlines()
        if line.startswith("[ucode-relay] ")
    ]
    early = [event for event in events if event["event"] == "early_stream_headers_sent"]
    assert early, f"ug's proxy never sent early headers: {[e['event'] for e in events]}"
    assert len(antigravity.requested_urls(session)) == 1
    assert value in antigravity.final_response(antigravity.stream_events(result.stdout))
    _assert_through_ug_proxy(session)


def test_ug_antigravity_headless_explicit_model(live_session, workspace):
    """Scenario: launch a headless task on a specific discovered Gemini model with `--model`,
    through the `ug agy` alias.

    Expected: ug accepts the Databricks model id, Antigravity runs on that model (every request
    names its Antigravity name, e.g. `gemini-3.8-flash` for `system.ai.gemini-3-8-flash`), and
    the task completes. This proves Antigravity's request, not the gateway's destination.
    """
    session = live_session
    task = FileTask(session)
    _configure(session, workspace)
    discovered = [
        model
        for model in session.workspace_state().get("gemini_models") or []
        if model.startswith("system.ai.gemini-") and "-image" not in model
    ]
    # The default is the newest; pick another so the option, not the default, decides.
    # Skip ids Antigravity knows under a `-preview` name, so the expected name is just dotted.
    candidates = [
        model
        for model in discovered[1:]
        if not re.search(r"gemini-3-flash$|gemini-3-1-(pro|flash-lite)$", model)
    ]
    model = os.environ.get("UG_INTEGRATION_ANTIGRAVITY_MODEL", "").strip() or next(
        iter(candidates), ""
    )
    assert model, f"ug configure found no second Gemini model to select: {discovered}"
    expected = re.sub(r"(?<=\d)-(?=\d)", ".", model.removeprefix("system.ai."))
    session.record("model.json", {"model": model, "antigravity_name": expected})

    result = _ask(session, task.prompt, "--model", model, command="agy")

    task.assert_headless_answer("antigravity", result)
    assert antigravity.requested_models(session) == {expected}


def test_ug_antigravity_headless_non_gemini_model(live_session, workspace):
    """Scenario: launch a headless task on a discovered model that isn't Gemini with `--model`,
    with a recording proxy between ug and the gateway.

    Expected: Antigravity reports the chosen model and completes the task with its own
    `read_file` tool. Every model request goes through ug's proxy to the gateway's Chat
    Completions route and names that model, and the gateway answers the final one. This proves
    the model ug asked the gateway for, not the gateway's destination.
    """
    session = live_session
    task = FileTask(session)
    with TuiRequestRecorder(workspace) as recorder:
        _configure(session, recorder.url)
        listed = session.workspace_state().get("antigravity_listed_models") or {}
        # Any listed Claude or GLM model works, so a catalog change doesn't break the test.
        candidates = sorted(
            (
                model
                for model, api_types in listed.items()
                if re.match(r"system\.ai\.(claude|glm)-", model)
                and "mlflow/v1/chat/completions" in api_types
            ),
            key=lambda model: (model != "system.ai.claude-haiku-5-5", model),
        )
        assert candidates, f"ug configure listed no Claude or GLM chat model: {sorted(listed)}"
        model = candidates[0]
        session.record("model.json", {"model": model})
        checkpoint = recorder.checkpoint()

        result = _ask(session, task.prompt, "--model", model)

        sent = [r for r in recorder.requests_after(checkpoint) if r.method == "POST"]
        chats = [r for r in sent if r.path == "/ai-gateway/mlflow/v1/chat/completions"]
        assert chats, [r.path for r in sent]
        assert {r.payload["model"] for r in chats} == {model}
        assert_served(recorder, chats[-1], model)

    task.assert_headless_answer("antigravity", result)
    [started] = [e for e in antigravity.stream_events(result.stdout) if e["event"] == "init"]
    assert started["init"]["model"] == model
    _assert_through_ug_proxy(session, "mlflow/v1/chat/completions")
    assert_no_bearer_on_disk(session)


def test_ug_antigravity_headless_gemini_mps(
    live_session, workspace, antigravity_provider, antigravity_provider_models
):
    """Scenario: after a plain Databricks Hosted configure, run a headless task on each chosen
    target of the real Gemini Enterprise MPS with `ug antigravity --provider ... --model ...`.

    Expected: each launch routes through the provider service and completes its file task
    through ug's proxy, every Antigravity request of that launch naming the chosen target; the
    launch saves the provider for later bare launches. This proves Antigravity's requests and
    the saved routing, not the gateway's destination.
    """
    session = live_session
    _configure(session, workspace)
    assert antigravity_provider_models, antigravity_provider_models

    for model in antigravity_provider_models:
        task = FileTask(session)
        before = len(antigravity.requested_urls(session))

        result = _ask(session, task.prompt, "--provider", antigravity_provider, "--model", model)

        task.assert_headless_answer("antigravity", result)
        assert antigravity.requested_models(session, since=before) == {model}
    _assert_through_ug_proxy(session)
    assert session.workspace_state()["provider_services"]["antigravity"] == antigravity_provider


def test_ug_antigravity_mcp_web_search(live_session, workspace):
    """Scenario: register web search for Antigravity with `ug mcp add`, then ask a headless
    Gemini 3.8 Flash session to find Databricks' official website through that MCP service.

    The user has allowed that server's tools (and reads) in their own Antigravity settings,
    since headless runs cannot answer permission prompts.

    Expected: ug writes a stdio `ug mcp-proxy` entry and keeps the user's settings unchanged;
    native file reads discover the tool without shell approval, the real MCP call succeeds,
    and the final answer contains an official URL returned by that call. This covers MCP
    registration and invocation without SQL compute, not search ranking or SQL execution.
    """
    session = live_session
    server = "system-ai-web_search"
    model = "system.ai.gemini-3-8-flash"
    query = "Databricks official website"
    settings, original = _allow_tools(session, f"mcp({server}/*)", "read_file(*)")
    _configure(session, workspace)
    session.run(
        "mcp", "add", "--names", "system.ai.web_search", "--agents", "antigravity", timeout=240
    )
    servers = json.loads((session.home / ".gemini/config/mcp_config.json").read_text())[
        "mcpServers"
    ]
    entry = servers[server]
    assert entry["args"][0] == "mcp-proxy", entry
    assert any("system.ai.web_search" in arg for arg in entry["args"]), entry
    assert settings.read_bytes() == original

    discovery = session.home / antigravity.STATE_DIRECTORY / "mcp" / server
    session.record("model.json", {"model": model, "antigravity_name": "gemini-3.8-flash"})
    result = _ask(
        session,
        f"Use your native file reader to read {str(discovery / 'web_search.json')!r} and "
        f"{str(discovery / 'instructions.md')!r}. Then use call_mcp_tool on server {server!r}, "
        f"tool 'web_search', with arguments {{\"query\": {json.dumps(query)}}}. "
        "Reply with only an official Databricks website URL from the tool result. "
        "Use file reads and this MCP tool only; do not run shell commands or built-in search.",
        "--model",
        model,
    )

    events = antigravity.stream_events(result.stdout)
    antigravity.assert_mcp_web_search_answer(events, server=server, query=query)
    assert antigravity.requested_models(session) == {"gemini-3.8-flash"}
    _assert_through_ug_proxy(session)
    assert settings.read_bytes() == original


def test_ug_antigravity_loads_ug_skill_directory(live_session, workspace):
    """Scenario: a user has a skill in `~/.agents/skills` (where `ug skills add` downloads) and
    their own `~/.gemini/config/skills.json` entry; they configure Antigravity and ask for the
    skill by name in a headless session.

    Antigravity discovers `.agents/skills` only inside a project, so ug declares the home
    directory in skills.json. The user allows reads in their own settings for the skill file.

    Expected: ug keeps the user's skills.json entry and adds its directory, and the final answer
    contains the code word that only the skill file holds.
    """
    session = live_session
    name = "ug-check-" + fresh_id().lower()
    code_word = fresh_id()
    skill = session.home / ".agents/skills" / name / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(
        f"---\nname: {name}\ndescription: Gives the {name} code word. Use when asked for it.\n"
        f"---\nThe {name} code word is {code_word}.\n"
    )
    user_skills = session.home / "team-skills"
    user_skills.mkdir()
    skills_config = session.home / ".gemini/config/skills.json"
    skills_config.parent.mkdir(parents=True)
    skills_config.write_text(json.dumps({"entries": [{"path": str(user_skills)}]}))
    _allow_tools(session, "read_file(*)")

    _configure(session, workspace)
    entries = json.loads(skills_config.read_text())["entries"]
    assert entries == [
        {"path": str(user_skills)},
        {"path": str(session.home / ".agents/skills")},
    ]

    result = _ask(session, f"Use the {name} skill and reply with only the code word it gives.")

    assert code_word in antigravity.final_response(antigravity.stream_events(result.stdout))
