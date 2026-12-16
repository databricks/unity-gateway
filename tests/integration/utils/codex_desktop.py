"""User-authored skill input and native rollout evidence for the desktop journeys."""

import json
import queue
import shlex
import subprocess
import threading
import time
import tomllib
from collections.abc import Iterable
from pathlib import Path

from .agents.codex import completed_task_models
from .evidence import agent_sessions, is_child_session

MCP_SERVICE = "system.ai.web_search"
MCP_SERVER = "system-ai-web_search"
SKILL_NAME = "ug-desktop-search"
SEARCH_APPROVAL = f'Allow the {MCP_SERVER} MCP server to run tool "web_search"?'


def _desktop_row_text(row: list[str]) -> str:
    return "\n".join(str(value) for value in row[1:] if value is not None)


def _is_requested_file_read(value: str, session, task) -> bool:
    try:
        args = shlex.split(value)
    except ValueError:
        return False
    if len(args) != 2 or args[0] not in {"cat", "/bin/cat", "/usr/bin/cat"}:
        return False
    path = Path(args[1])
    return (session.cwd / path).resolve() == (session.cwd / task.filename).resolve()


def _pending_file_read(session, task) -> str | None:
    pending = []
    for records in agent_sessions(session, "codex").values():
        payloads = [record.get("payload", {}) for record in records]
        completed = {
            item.get("call_id") for item in payloads if item.get("type") == "function_call_output"
        }
        for item in payloads:
            if (
                item.get("type") != "function_call"
                or item.get("name") != "exec_command"
                or not item.get("call_id")
                or item["call_id"] in completed
            ):
                continue
            try:
                args = json.loads(item.get("arguments", ""))
            except (TypeError, ValueError):
                continue
            if not isinstance(args, dict) or not set(args) <= {
                "cmd",
                "workdir",
                "yield_time_ms",
                "max_output_tokens",
            }:
                continue
            command = args.get("cmd")
            workdir = args.get("workdir", str(session.cwd))
            if (
                isinstance(command, str)
                and isinstance(workdir, str)
                and Path(workdir).resolve() == session.cwd.resolve()
                and _is_requested_file_read(command, session, task)
            ):
                pending.append(command)
    return pending[0] if len(pending) == 1 else None


def _file_approval_scope(tree, button_index: int, command: str):
    depth = tree[button_index][0]
    for index in range(button_index - 1, -1, -1):
        parent_depth, parent = tree[index]
        if parent_depth >= depth:
            continue
        depth = parent_depth
        if parent[0] in {"AXWebArea", "AXWindow", "AXApplication"}:
            break
        end = index + 1
        while end < len(tree) and tree[end][0] > parent_depth:
            end += 1
        rows = [row for _, row in tree[index:end]]
        content = [str(value) for row in rows if row[0] != "AXButton" for value in row[1:] if value]
        if content and all(value == command for value in content):
            return index, rows
    return None


def wait_for_desktop_file_task(app, session, task, timeout: float = 300) -> None:
    """Complete a Desktop file task, approving only its read-only tool if asked."""
    deadline = time.monotonic() + timeout
    approved = False
    while True:
        scoped = app.read_scoped_tree()
        tree = [row for _, row in scoped]
        allow_buttons = [
            (index, row)
            for index, row in enumerate(tree)
            if row[0] == "AXButton" and any(label in row[1:] for label in {"Allow once", "Allow"})
        ]
        if allow_buttons and not approved:
            assert len(allow_buttons) == 1, {
                "buttons": allow_buttons,
                "task": task.filename,
                "tree": tree,
            }
            index, button = allow_buttons[0]
            label = next(value for value in button[1:] if value in {"Allow once", "Allow"})
            command = _pending_file_read(session, task)
            assert command is not None, "Approval did not identify a pending file-read tool call"
            scope = _file_approval_scope(scoped, index, command)
            assert scope is not None, "Approval did not identify the requested file read"
            assert _pending_file_read(session, task) == command, "File-read tool call changed"
            app.click_scoped(scope[0], label, scope[1])
            approved = True
        if task.completed(session, "codex", child=True) and task.completed(
            session, "codex", child=False
        ):
            return
        if time.monotonic() >= deadline:
            app.session.record(
                f"{app.name}-tree.json", {"waiting_for": task.filename, "tree": tree}
            )
            raise AssertionError(f"The desktop app never completed {task.filename}")
        time.sleep(2)


def assert_desktop_routing_hook_trusted(session, codex_binary: Path) -> None:
    """Verify the installed user handler through the real native app-server."""
    process = subprocess.Popen(
        [str(codex_binary), "app-server", "--stdio"],
        cwd=session.cwd,
        env=session.env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert process.stdin is not None and process.stdout is not None
    responses = queue.Queue()

    def read_responses():
        for line in process.stdout:
            responses.put(json.loads(line))

    reader = threading.Thread(target=read_responses, daemon=True)
    reader.start()

    def request(identifier, method, params):
        process.stdin.write(
            json.dumps({"id": identifier, "method": method, "params": params}) + "\n"
        )
        process.stdin.flush()
        deadline = time.monotonic() + 30
        while True:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"Native {method} timed out"
            try:
                response = responses.get(timeout=remaining)
            except queue.Empty:
                raise AssertionError(f"Native {method} timed out") from None
            if response.get("id") == identifier:
                assert "error" not in response, response
                return response["result"]

    try:
        request(
            1,
            "initialize",
            {
                "clientInfo": {"name": "ug_test", "version": "1"},
                "capabilities": {"experimentalApi": True},
            },
        )
        process.stdin.write('{"method":"initialized","params":{}}\n')
        process.stdin.flush()
        inventory = request(2, "hooks/list", {"cwds": [str(session.cwd)]})
        hooks = [
            hook
            for entry in inventory["data"]
            for hook in entry.get("hooks", [])
            if "--desktop-routing-v1" in hook.get("command", "")
        ]
        assert len(hooks) == 1, hooks
        hook = hooks[0]
        assert hook["source"] == "user" and hook["isManaged"] is False, hook
        assert hook["sourcePath"] == str(Path(session.env["CODEX_HOME"]) / "hooks.json"), hook
        assert hook["eventName"] == "preToolUse", hook
        assert hook["enabled"] is True and hook["trustStatus"] == "trusted", hook
        session.record(
            "codex-desktop-hook-trust.json",
            {
                "source": hook["source"],
                "enabled": hook["enabled"],
                "trustStatus": hook["trustStatus"],
            },
        )
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        reader.join(timeout=5)
        process.stdin.close()
        process.stdout.close()


def configure_databricks_token_profile(session, workspace: str) -> str:
    """Reuse the suite's credential through the saved-token path used by desktop connectors."""
    token = session.env.pop("DATABRICKS_BEARER").strip()
    assert token, "The desktop profile requires the existing integration bearer"
    # Use the default profile location so MCP startup needs no forwarded auth environment.
    for name in ("DATABRICKS_BEARER_COMMAND", "DATABRICKS_CONFIG_FILE"):
        session.env.pop(name, None)
    profile = "codex-desktop-ci"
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


def assert_desktop_gateway_origin(records: Iterable[dict]) -> None:
    origins = [
        (row["payload"].get("originator"), row["payload"].get("model_provider"))
        for row in records
        if row.get("type") == "session_meta"
    ]
    assert len(origins) == 1, origins
    originator, provider = origins[0]
    assert originator in ("Codex Desktop", "codex_work_desktop") and provider == "Databricks", (
        origins
    )


def assert_skill_mcp_turn(records: list[dict], query: str, marker: str, model: str) -> None:
    """Tie the hidden skill values and successful MCP receipts to the app's completed turn."""
    assert_desktop_gateway_origin(records)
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
