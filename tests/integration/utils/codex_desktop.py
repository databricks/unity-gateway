"""User-authored skill input and native rollout evidence for the desktop journeys."""

import itertools
import json
import re
import time
import tomllib
from pathlib import Path

from .agents.codex import completed_task_models
from .evidence import agent_sessions, is_child_session

MCP_SERVICE = "system.ai.web_search"
MCP_SERVER = "system-ai-web_search"
SKILL_NAME = "ug-desktop-search"
SEARCH_APPROVAL = f'Allow the {MCP_SERVER} MCP server to run tool "web_search"?'
_HOOK_LISTINGS = itertools.count(1)
DESKTOP_ROUTING_MODULE = "ucode.agents.desktop.codex_routing"
# ug writes this for its personal routing group; test_integration_contract pins it to the source.
UG_SPAWN_HOOK_MATCHER = "Agent|.*spawn_agent$"
# Pre-existing user hooks: one the user already trusted in Desktop Settings, one never reviewed.
USER_HOOK_GROUPS = [
    {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo trusted"}]},
    {"matcher": "Read", "hooks": [{"type": "command", "command": "echo unknown"}]},
]


def configure_databricks_token_profile(
    session, workspace: str, profile: str = "codex-desktop-ci"
) -> str:
    """Reuse the suite's credential through the saved-token path used by desktop connectors."""
    token = session.env.pop("DATABRICKS_BEARER").strip()
    assert token, "The desktop profile requires the existing integration bearer"
    # Use the default profile location so MCP startup needs no forwarded auth environment.
    for name in ("DATABRICKS_BEARER_COMMAND", "DATABRICKS_CONFIG_FILE"):
        session.env.pop(name, None)
    cli = session.which("databricks")
    session.run(
        "configure",
        "--host",
        workspace,
        "--profile",
        profile,
        binary=cli,
        input_text=token + "\n",
        timeout=30,
    )
    session.run("current-user", "me", "--profile", profile, binary=cli, timeout=30)
    return profile


def finish_windows_readiness_check(app, timeout: float = 60) -> bool:
    """Setup restarts the app-server; finish a failed readiness check before sending any task.

    Returns whether it pressed Try again.
    """
    error = "Couldn’t check Windows setup"
    tree = app.read_tree()
    if not any(row[0] == "ControlType.Text" and error in row[1:] for row in tree):
        return False
    app.session.record("windows-readiness-recheck.json", {"tree": tree})
    app.click("ControlType.Button", "Try again")
    deadline = time.monotonic() + timeout
    while True:
        tree = app.read_tree()
        if not any(row[0] == "ControlType.Text" and error in row[1:] for row in tree):
            return True
        if time.monotonic() >= deadline:
            app.session.record(
                "chatgpt-tree.json", {"waiting_for": "Sandbox readiness", "tree": tree}
            )
            raise AssertionError("Windows sandbox readiness still failed after its visible recheck")
        time.sleep(2)


def _windows_sandbox_mode(home: Path) -> str | None:
    try:
        text = (home / ".codex/config.toml").read_text(encoding="utf-8")
        return tomllib.loads(text).get("windows", {}).get("sandbox")
    except (FileNotFoundError, tomllib.TOMLDecodeError):
        return None


def wait_for_windows_setup(app, timeout: float = 60) -> bool:
    """The setup banner follows a readiness check that can transiently fail; finish one retry.

    Returns whether the banner is showing; setup already saved as elevated is accepted without it.
    """
    banner = "Finish Windows setup to continue"
    deadline = time.monotonic() + timeout
    rechecked = False
    while True:
        # One Try again per screen: an error that returns must fail, not be clicked away.
        rechecked = rechecked or finish_windows_readiness_check(
            app, max(0, deadline - time.monotonic())
        )
        tree = app.read_tree()
        if any(row[0] == "ControlType.Text" and banner in row[1:] for row in tree):
            return True
        if _windows_sandbox_mode(app.session.home) == "elevated":
            return False
        if time.monotonic() >= deadline:
            app.session.record(
                f"{app.name}-tree.json", {"waiting_for": ["ControlType.Text", banner], "tree": tree}
            )
            raise AssertionError(f"{app.name} never showed ControlType.Text {banner!r}")
        time.sleep(2)


def wait_for_windows_sandbox(app, timeout: float = 180) -> None:
    """The app saves this mode after successful setup; its success banner is transient."""
    deadline = time.monotonic() + timeout
    while True:
        mode = _windows_sandbox_mode(app.session.home)
        if mode == "elevated":
            app.session.record("windows-sandbox.json", {"mode": mode})
            return
        if time.monotonic() >= deadline:
            app.session.record(
                "chatgpt-tree.json",
                {"waiting_for": "Windows sandbox setup", "tree": app.read_tree()},
            )
            raise AssertionError(f"The app never completed elevated Windows sandbox setup: {mode}")
        time.sleep(1)


def wait_for_skill_answer(
    app, query: str, marker: str, text_role: str, button_role: str, timeout: float
) -> None:
    """Approve only the requested search through the GUI, then await its hidden answer."""
    deadline = time.monotonic() + timeout
    while True:
        tree = app.read_tree()
        # The app can title the chat with the token; only the conversation shows the answer.
        start = next((i for i, row in enumerate(tree) if "Conversation" in row[1:]), len(tree))
        labels = [label for row in tree[start:] if row[0] == text_role for label in row[1:]]
        approvals = [
            index
            for index, row in enumerate(tree)
            if row[0] == button_role and "Allow once" in row[1:]
        ]
        if approvals:
            app.session.record("mcp-approval-tree.json", {"tree": tree})
            titles = [
                index
                for index, row in enumerate(tree)
                if row[0] == text_role and SEARCH_APPROVAL in row[1:]
            ]
            assert len(approvals) == len(titles) == 1 and any(
                row[0] == text_role and query in row[1:] for row in tree[titles[0] : approvals[0]]
            ), "Unexpected tool approval; expected only web_search with the skill's query"
            app.click(button_role, "Allow once")
        elif marker in labels:
            return
        if time.monotonic() >= deadline:
            app.session.record("chatgpt-tree.json", {"waiting_for": marker, "tree": tree})
            raise AssertionError("The desktop app never displayed the completed skill answer")
        time.sleep(2)


def wait_for_submitted_prompt(session, prompt: str, timeout: float = 60) -> None:
    """Require the prompt in the native rollout before waiting for its answer."""
    deadline = time.monotonic() + timeout
    while True:
        sessions = agent_sessions(session, "codex")
        if any(
            row.get("type") == "response_item"
            and (payload := row.get("payload", {})).get("type") == "message"
            and payload.get("role") == "user"
            and any(
                part.get("type") == "input_text" and part.get("text", "").strip() == prompt
                for part in payload.get("content", [])
            )
            for records in sessions.values()
            for row in records
        ):
            return
        if time.monotonic() >= deadline:
            session.record("agent-sessions.json", sessions)
            raise AssertionError("The desktop app never recorded the submitted prompt")
        time.sleep(1)


def usage_checkpoint(session, task_value: str) -> tuple[dict[str, int], set[str]]:
    sessions = agent_sessions(session, "codex")
    parents, children = set(), set()
    for path, records in sessions.items():
        target = children if is_child_session("codex", path, records) else parents
        target.update(completed_task_models(records, task_value))
    assert parents and children, "The routed task needs completed parent and child models"
    return {path: len(records) for path, records in sessions.items()}, parents | children


def assert_priced_usage(report: str, answer: str, models: set[str]) -> None:
    assert [line.rstrip() for line in answer.strip().splitlines()] == [
        "```text",
        *[line.rstrip() for line in report.splitlines()],
        "```",
    ], answer
    for label in ("Actual estimated cost", "Baseline estimated cost"):
        assert re.search(rf"{label}:\s+<?\$[\d,]+\.\d{{4,6}}", report), report
    assert re.search(r"Est\. (?:saved|extra cost): <?\$[\d,]+\.\d{2} \(\d+%\)", report), report
    assert "Requests (newest last)" in report and "Usage by model" in report
    usage = report.split("Usage by model", 1)[1]
    assert all(model.removeprefix("system.ai.") in usage for model in models), report
    assert not any(
        warning in report.lower()
        for warning in (
            "unavailable",
            "no completed requests",
            "undercount",
            "may be missing",
            "omitted",
        )
    ), report


def wait_for_priced_usage(
    session, app, checkpoint: dict[str, int], models: set[str], role: str
) -> None:
    """Require the hook report, its completed answer, and its visible Desktop rendering."""
    deadline = time.monotonic() + 300
    prefix = "The user requested Smart Router usage."
    while True:
        sessions = agent_sessions(session, "codex")
        for path, records in sessions.items():
            if is_child_session("codex", path, records):
                continue
            new = records[checkpoint.get(path, 0) :]
            contexts = [
                part["text"]
                for row in new
                if row.get("type") == "response_item"
                and (payload := row.get("payload", {})).get("type") == "message"
                and payload.get("role") == "developer"
                for part in payload.get("content", [])
                if isinstance(part.get("text"), str) and part["text"].startswith(prefix)
            ]
            answers = [
                row["payload"].get("last_agent_message")
                for row in new
                if row.get("type") == "event_msg"
                and row.get("payload", {}).get("type") == "task_complete"
            ]
            if contexts and answers:
                report = contexts[-1].split("\n\n", 1)[1]
                answer = answers[-1]
                assert isinstance(answer, str)
                assert_priced_usage(report, answer, models)
                tree = app.read_tree()
                start = next(
                    (i for i, row in enumerate(tree) if "Conversation" in row[1:]), len(tree)
                )
                if any(
                    row[0] == role and any("Actual estimated cost:" in label for label in row[1:])
                    for row in tree[start:]
                ):
                    session.record(
                        "smart-router-usage.json", {"report": report, "models": sorted(models)}
                    )
                    return
        if time.monotonic() >= deadline:
            session.record("agent-sessions.json", sessions)
            session.record("chatgpt-tree.json", {"tree": app.read_tree()})
            raise AssertionError("Desktop did not complete the priced Smart Router usage report")
        time.sleep(1)


def write_search_skill(home: Path, query: str, marker: str) -> Path:
    """An ordinary user skill, not generated ug state or a substitute MCP server."""
    # CODEX_HOME is explicit in the isolated session, including on native Windows.
    skill = home / ".codex/skills" / SKILL_NAME
    reference = skill / "references/task.md"
    reference.parent.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        f"---\nname: {SKILL_NAME}\n"
        "description: Search with the configured Unity Gateway MCP service.\n---\n"
        "Read references/task.md beside this skill. It contains the search query and completion "
        f"token. Call the {MCP_SERVER} MCP server's web_search tool with that exact query. "
        "After the tool succeeds, reply with only the completion token. "
        "Do not use built-in web search or subagents.\n",
        encoding="utf-8",
    )
    reference.write_text(f"Query: {query}\nCompletion token: {marker}\n", encoding="utf-8")
    return skill


def assert_skill_mcp_turn(records: list[dict], query: str, marker: str, model: str) -> None:
    """Tie the hidden skill values and successful MCP receipts to the app's completed turn."""
    origins = [
        (row["payload"].get("originator"), row["payload"].get("model_provider"))
        for row in records
        if row.get("type") == "session_meta"
    ]
    assert origins == [("Codex Desktop", "Databricks")], origins
    assert completed_task_models(records, marker) == {model}
    turns = [
        row["payload"]["turn_id"]
        for row in records
        if row.get("type") == "event_msg"
        and row.get("payload", {}).get("type") == "task_complete"
        and row["payload"].get("last_agent_message", "").strip() == marker
    ]
    assert len(turns) == 1, f"Expected one completed desktop answer with the skill token: {turns}"
    calls = [
        item
        for row in records
        if row.get("type") == "event_msg"
        and (payload := row.get("payload", {})).get("type") == "item_completed"
        and payload.get("turn_id") == turns[0]
        and (item := payload.get("item", {})).get("type") == "McpToolCall"
        and item.get("server") == MCP_SERVER
        and item.get("tool") == "web_search"
    ]
    assert calls, "No native web_search receipt in the desktop's completed skill turn"
    for call in calls:
        assert call.get("arguments", {}).get("query") == query, call
        assert call.get("status") == "completed" and not call.get("error"), call
        result = call.get("result")
        assert isinstance(result, dict) and not result.get("isError"), call
        assert any(
            part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and part["text"].strip()
            for part in result.get("content", [])
        ), call


def assert_desktop_skill_mcp_session(session, query: str, marker: str, model: str) -> None:
    sessions = agent_sessions(session, "codex")
    session.record("agent-sessions.json", sessions)
    roots = {
        path: records
        for path, records in sessions.items()
        if not is_child_session("codex", path, records)
    }
    assert len(roots) == 1, f"Expected one desktop root session, got {list(roots)}"
    assert_skill_mcp_turn(next(iter(roots.values())), query, marker, model)


def native_user_hooks(session) -> dict[str, dict]:
    """Ask the pinned Codex app-server, not ug, which user hooks exist and which it trusts."""
    listed = session.app_server_handshake(
        ["app-server", "--listen", "stdio://"],
        request=("hooks/list", {"cwds": [str(session.cwd)]}),
        binary=session.which("codex"),
        name="codex-hooks-list",
    )
    hooks = [hook for entry in listed["result"]["data"] for hook in entry["hooks"]]
    session.record(f"codex-hooks-list-{next(_HOOK_LISTINGS)}.json", hooks)
    user_hooks = [hook for hook in hooks if hook["source"] == "user"]
    by_command = {hook["command"]: hook for hook in user_hooks}
    assert len(by_command) == len(user_hooks), user_hooks
    return by_command


def hook_trust_records(session) -> dict:
    config = tomllib.loads((session.home / ".codex" / "config.toml").read_text())
    return config.get("hooks", {}).get("state", {})


def write_trusted_user_hooks(session) -> dict:
    """Write USER_HOOK_GROUPS and the user's earlier Desktop approval of the first one.

    The trust record uses the key and hash the pinned Codex reports, as Desktop Settings would.
    Returns that record.
    """
    codex_home = session.home / ".codex"
    codex_home.mkdir(parents=True, exist_ok=True)
    (codex_home / "hooks.json").write_text(json.dumps({"hooks": {"PreToolUse": USER_HOOK_GROUPS}}))
    trusted = native_user_hooks(session)["echo trusted"]
    # JSON quoting keeps Windows paths in the key valid TOML.
    (codex_home / "config.toml").write_text(
        f"[hooks.state.{json.dumps(trusted['key'])}]\n"
        f"trusted_hash = {json.dumps(trusted['currentHash'])}\n"
    )
    assert native_user_hooks(session)["echo trusted"]["trustStatus"] == "trusted"
    return {trusted["key"]: {"trusted_hash": trusted["currentHash"]}}


def assert_only_ug_hook_newly_trusted(session, user_trust: dict) -> None:
    """Codex trusts both UG handlers without changing the user's decisions."""
    hooks = native_user_hooks(session)
    ug_hooks = [hook for command, hook in hooks.items() if DESKTOP_ROUTING_MODULE in command]
    assert len(ug_hooks) == 2, hooks
    assert {(hook["eventName"], hook["matcher"], hook["trustStatus"]) for hook in ug_hooks} == {
        ("preToolUse", UG_SPAWN_HOOK_MATCHER, "trusted"),
        ("userPromptSubmit", None, "trusted"),
    }
    assert hooks["echo trusted"]["trustStatus"] == "trusted", hooks
    assert hooks["echo unknown"]["trustStatus"] == "untrusted", hooks
    assert hook_trust_records(session) == {
        **user_trust,
        **{hook["key"]: {"trusted_hash": hook["currentHash"]} for hook in ug_hooks},
    }


def assert_user_hooks_unchanged_without_ug(session, user_trust: dict) -> None:
    """After opting out, the user's hooks and trust are exactly as they wrote them."""
    hooks_path = session.home / ".codex" / "hooks.json"
    assert json.loads(hooks_path.read_text())["hooks"]["PreToolUse"] == USER_HOOK_GROUPS
    hooks = native_user_hooks(session)
    assert not [command for command in hooks if DESKTOP_ROUTING_MODULE in command], hooks
    assert hooks["echo trusted"]["trustStatus"] == "trusted", hooks
    assert hooks["echo unknown"]["trustStatus"] == "untrusted", hooks
    assert hook_trust_records(session) == user_trust
