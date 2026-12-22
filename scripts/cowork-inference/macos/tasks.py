import html
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from controls import NEW_TASK_PAGE, claude_unavailable_details, matches_labels
from diagnostics import ProbeStopped

from ucode.os_compatibility import subprocess_cross_os as process
from ucode.smart_routing.routing import unwrap_anthropic_gateway_model

session_evidence = runpy.run_path(str(Path(__file__).parents[1] / "session-evidence.py"))
inspect_sessions = session_evidence["inspect_sessions"]
connector_readiness = runpy.run_path(str(Path(__file__).parents[1] / "connector-readiness.py"))
ConnectorTimeout = connector_readiness["ConnectorTimeout"]
wait_for_connector = connector_readiness["wait_for_connector"]
log_checkpoint = connector_readiness["log_checkpoint"]
warm_shared_backend = connector_readiness["warm_shared_backend"]
FIXTURE = json.loads((Path(__file__).parents[1] / "task-fixture.json").read_text())
PLUGIN_ID = FIXTURE["pluginId"]
# Desktop may ask before a connector tool's first use; the prompt label is not pinned.
TOOL_PERMISSION_LABELS = (
    "Allow once",
    "Allow for this task",
    "Allow for this chat",
    "Always allow",
)


def session_root():
    return Path.home() / "Library/Application Support/Claude-3p/local-agent-mode-sessions"


@contextmanager
def phase_timing(desktop, phase, capability=None, session_id=None):
    started = time.monotonic()
    metadata = None

    def record(boundary, observed_session=None):
        nonlocal session_id, metadata
        try:
            at = datetime.now(UTC).isoformat()
            elapsed = round(time.monotonic() - started, 3)
            if metadata is None:
                run_id = os.environ.get("GITHUB_RUN_ID", "")
                attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
                job = os.environ.get("GITHUB_JOB", "")
                commit = os.environ.get("GITHUB_SHA", "")
                run_id = run_id if re.fullmatch(r"[0-9]{1,20}", run_id) else None
                attempt = attempt if re.fullmatch(r"[0-9]{1,10}", attempt) else None
                job = job if job == "cowork-inference-macos" else None
                commit = commit if re.fullmatch(r"[0-9a-fA-F]{40}", commit) else None
                server = os.environ.get("GITHUB_SERVER_URL", "")
                repo = os.environ.get("GITHUB_REPOSITORY", "")
                run_url = None
                if (
                    run_id
                    and re.fullmatch(r"https://[A-Za-z0-9.-]{1,253}", server)
                    and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repo)
                ):
                    run_url = f"{server}/{repo}/actions/runs/{run_id}"
                    if attempt:
                        run_url += f"/attempts/{attempt}"
                try:
                    base = getattr(desktop, "BASE_EVIDENCE", desktop.EVIDENCE)
                    with (base / "version.txt").open(encoding="utf-8") as version_file:
                        desktop_version = version_file.read(129).strip()
                except ProbeStopped:
                    raise
                except (OSError, UnicodeError):
                    desktop_version = ""
                desktop_version = (
                    desktop_version
                    if re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){1,4}", desktop_version)
                    else None
                )
                metadata = {
                    "phase": phase,
                    "capability": capability
                    if capability in {"file", "skill", "mcp", "routing"}
                    else None,
                    "child_id": None,
                    "request_id": None,
                    "trace_id": None,
                    "python_version": ".".join(str(part) for part in sys.version_info[:3]),
                    "desktop_version": desktop_version,
                    "run_id": run_id,
                    "run_attempt": attempt,
                    "job": job,
                    "commit": commit,
                    "run_url": run_url,
                    "job_url": None,
                }
            session = Path(observed_session).stem if observed_session else session_id or ""
            session = (
                session
                if re.fullmatch(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}", session)
                else None
            )
            if session:
                session_id = session
            event = {
                **metadata,
                "boundary": boundary,
                "at": at,
                "elapsed_seconds": elapsed,
                "session_id": session,
            }
            with (desktop.EVIDENCE / "phase-timing.jsonl").open("a", encoding="utf-8") as output:
                output.write(json.dumps(event) + "\n")
        except ProbeStopped:
            raise
        except Exception:
            # Diagnostics must not change a task's outcome.
            pass

    record("start")
    try:
        yield record
    except BaseException:
        record("error")
        raise
    else:
        record("finish")


def find_plugins(payload):
    if isinstance(payload, list):
        return [plugin for item in payload for plugin in find_plugins(item)]
    if not isinstance(payload, dict):
        return []
    name, marketplace = PLUGIN_ID.split("@")
    if payload.get("pluginId", payload.get("id")) == PLUGIN_ID or (
        payload.get("name"),
        payload.get("marketplace"),
    ) == (name, marketplace):
        return [payload]
    return [plugin for item in payload.values() for plugin in find_plugins(item)]


def prepare_task(capability, desktop):
    prompt = FIXTURE["prompts"]["routing" if capability.startswith("routing-") else capability]
    task = {
        "capability": capability,
        "platform": "macos",
        "startedAfter": datetime.now(UTC).isoformat(),
        "prompt": f"Task {uuid.uuid4().hex[:8]}. {prompt}",
    }
    if not capability.startswith("routing-"):
        # Hyphen-separated groups keep the copied token sequence short; one model repeated part of an
        # unbroken hex run.
        nonce = uuid.uuid4().hex
        task["expected"] = f"{capability}-proof-{nonce[:4]}-{nonce[4:8]}-{nonce[8:12]}"
    if expected_model := os.environ.get("UG_COWORK_VERIFY_MODEL"):
        task["expectedModel"] = expected_model
    if capability in {"file", "routing-on", "routing-off"}:
        if capability == "file":
            folder = Path.home() / "Documents/CoworkProbe"
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / "input.txt"
            path.write_text(task["expected"])
            task.update(
                folder=str(folder),
                expectedFile=str(path),
                prompt=task["prompt"].replace("{file}", str(path)),
            )
        else:
            enabled = capability == "routing-on"
            result = process.run(
                [
                    str(Path(sys.executable).parent / "ug"),
                    "cowork-smart-routing",
                    "on" if enabled else "off",
                ],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=180,
            )
            desktop.save("routing-configure.txt", result.stdout + result.stderr)
            if result.returncode:
                raise RuntimeError("Could not configure Cowork Smart Routing")
            profile = json.loads((Path.home() / desktop.DESKTOP_PROFILE).read_text())
            task.update(
                capability="routing",
                parentModel=desktop.MODEL,
                routingEnabled=enabled,
                routerLogDirectory=str(Path.home() / ".ucode/smart-router/sessions"),
                candidates=[entry["name"] for entry in profile["inferenceModels"]],
            )
        return task
    if capability == "mcp":
        return prepare_mcp_task(task, desktop)

    marketplace = desktop.TEMP / FIXTURE["marketplace"]["name"]
    skill = marketplace / FIXTURE["skillDirectory"]
    plugin = skill.parents[1]
    for directory in (
        marketplace / ".claude-plugin",
        plugin / ".claude-plugin",
        skill / "references",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    (marketplace / ".claude-plugin/marketplace.json").write_text(json.dumps(FIXTURE["marketplace"]))
    (plugin / ".claude-plugin/plugin.json").write_text(json.dumps(FIXTURE["plugin"]))
    (skill / "SKILL.md").write_text(FIXTURE["skillInstructions"])
    (skill / "references/facts.txt").write_text(task["expected"])
    accounts = list(session_root().glob("*/*/cowork_account_settings.json"))
    if len(accounts) != 1:
        raise RuntimeError("Expected one native Cowork account after baseline inference")
    claude = shutil.which("claude")
    if not claude:
        raise RuntimeError("Pinned Claude CLI is missing")
    env = {**os.environ, "CLAUDE_CONFIG_DIR": str(accounts[0].parent)}
    commands = (
        ["plugin", "validate", str(marketplace)],
        ["plugin", "marketplace", "add", str(marketplace), "--cowork", "--json"],
        ["plugin", "install", PLUGIN_ID, "--cowork", "--json"],
        ["plugin", "list", "--cowork", "--json"],
    )
    for index, args in enumerate(commands):
        result = process.run(
            [claude, *args],
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
        )
        desktop.save(f"skill-install-{index}.txt", result.stdout + "\n" + result.stderr)
        if result.returncode:
            raise RuntimeError("Native Cowork plugin command failed; see skill-install logs")
        if "--json" in args:
            payload = json.loads(result.stdout)
            if isinstance(payload, dict) and payload.get("outcome") not in (None, "ok", "success"):
                raise RuntimeError("Native Cowork plugin command reported failure")
    installed = [
        entry
        for entry in find_plugins(payload)
        if entry.get("enabled") is True and entry.get("installPath")
    ]
    if len(installed) != 1:
        raise RuntimeError("Expected one enabled native skill plugin")
    task.update(
        expectedFile=str(
            Path(installed[0]["installPath"]) / "skills/probe-summary/references/facts.txt"
        ),
        skill=FIXTURE["skill"],
    )
    return task


def click_first(desktop, labels):
    snapshot = desktop.wait_for(labels, enabled=True)
    label = next(label for label in labels if matches_labels(snapshot, label, enabled=True))
    desktop.ui("click", label)


def new_task(desktop):
    labels = ("New", "New task", "New Task")
    snapshot = desktop.wait_for((*labels, "Show sidebar"), enabled=True)
    if not matches_labels(snapshot, labels, enabled=True):
        desktop.ui("click", "Show sidebar")
    click_first(desktop, labels)
    return desktop.open_cowork()


def keyboard(desktop, action, text=""):
    script = """on run argv
    tell application "System Events"
        set frontmost of (first process whose unix id is (item 1 of argv as integer)) to true
        if item 2 of argv is "text" or item 2 of argv is "paste" then
            keystroke "a" using {command down}
            key code 51
        end if
        if item 2 of argv is "go-to-folder" then
            keystroke "g" using {command down, shift down}
        else if item 2 of argv is "path" or item 2 of argv is "text" then
            keystroke (item 3 of argv)
        else if item 2 of argv is "paste" then
            keystroke "v" using {command down}
        else if item 2 of argv is "return" then
            key code 36
        end if
    end tell
end run"""
    result = process.run(
        ["/usr/bin/osascript", "-e", script, desktop.ui("pid").strip(), action, text],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError(f"Native keyboard input failed: {result.stderr.strip()}")


def submit_followup(desktop):
    desktop.wait_for("Send message", enabled=True, role="AXButton")
    keyboard(desktop, "return")


def open_task_page(desktop, task_page):
    task_label = task_page.removesuffix(" - Claude")
    snapshot = desktop.wait_for((task_page, task_label, NEW_TASK_PAGE, "Show sidebar"))
    if matches_labels(snapshot, task_page, role="AXWebArea"):
        return snapshot
    if matches_labels(snapshot, "Show sidebar", enabled=True, role="AXButton"):
        pointer_click(desktop, "AXButton", "Show sidebar")
    snapshot = desktop.wait_for(task_label, enabled=True, role="AXButton")
    candidates = [
        row
        for row in json.loads(snapshot)
        if len(row) == 7 and row[0] == "AXButton" and row[-2] == "1" and task_label in row[1:5]
    ]
    if len(candidates) != 1:
        raise RuntimeError("Could not uniquely identify the original Cowork task")
    pointer_click(desktop, "AXButton", task_label)
    return desktop.wait_for(task_page, role="AXWebArea")


def type_followup(desktop, text, *, task_page, record=lambda boundary: None):
    record("navigation-start")
    open_task_page(desktop, task_page)
    record("navigation-ready")
    pointer_click(
        desktop, "AXTextArea", "Write your prompt to Claude", task_page=task_page, record=record
    )
    record("input-start")
    if text.startswith("/"):
        keyboard(desktop, "text", text)
        record("input-entered")
        return
    result = process.run(
        ["/usr/bin/pbcopy"], input=text, capture_output=True, text=True, timeout=30
    )
    if result.returncode:
        raise RuntimeError("Could not copy the follow-up prompt: " + result.stderr.strip())
    keyboard(desktop, "paste")
    record("input-entered")


def pointer_click(desktop, role, label, *, task_page=None, record=lambda boundary: None):
    record("readiness-start")
    if role == "AXTextArea" and label == "Write your prompt to Claude":
        desktop.wait_for_followup_prompt(task_page=task_page)
    else:
        desktop.wait_for(label, enabled=True)
    record("composer-ready")
    result = process.run(
        [
            str(desktop.TEMP / "desktop-pointer"),
            "click",
            desktop.ui("pid").strip(),
            role,
            label,
            "15",
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError("Native mouse click failed: " + result.stderr.strip())
    record("composer-focused")


def select_folder(desktop, task):
    click_first(desktop, ("Project or folder", "Work in a folder", "Choose a folder", "Add folder"))
    picker = desktop.wait_for(("Add folders to this session", "Add folder"))
    selected_recent_folder = False
    if not matches_labels(picker, "Add folders to this session"):
        desktop.save("folder-menu.json", picker)
        selected_recent_folder = matches_labels(picker, task["folder"], enabled=True)
        pointer_click(
            desktop, "AXStaticText", task["folder"] if selected_recent_folder else "Add folder"
        )
    if not selected_recent_folder:
        picker = desktop.wait_for("Add folders to this session")
        desktop.save("folder-picker.json", picker)
        keyboard(desktop, "go-to-folder")
        desktop.wait_for(("Go to the folder:", "Go to Folder", "Go to folder:"))
        keyboard(desktop, "path", task["folder"])
        desktop.wait_for((task["folder"], "Go to:"), require_all=True)
        keyboard(desktop, "return")
        click_first(desktop, ("Select Folder", "Choose", "Open"))
    desktop.save("folder-permission.json", desktop.ui("snapshot"))
    desktop.wait_for(
        (
            "Allow Claude to change files in “CoworkProbe”?",
            "Allow Claude to access “CoworkProbe”?",
            "Allow Claude to work in “CoworkProbe”?",
        )
    )
    desktop.ui("click", "Allow")
    desktop.save("folder-selected.json", desktop.ui("snapshot"))


def matches_installed_skill(copy, source):
    try:
        return (
            copy.read_bytes() == source.read_bytes()
            and (copy.parents[1] / "SKILL.md").read_bytes()
            == (source.parents[1] / "SKILL.md").read_bytes()
        )
    except FileNotFoundError:  # Desktop may still be copying the plugin.
        return False


def prepare_mcp_task(task, desktop):
    profile_path = (
        Path.home() / "Library/Application Support/Claude-3p/configLibrary/"
        "5b36a0b9-b56d-47cf-b6a4-0904e0bc14f6.json"
    )
    profile = json.loads(profile_path.read_text())
    servers = [
        server
        for server in profile.get("managedMcpServers", [])
        if server.get("name") == FIXTURE["mcpServer"]
    ]
    if len(servers) != 1:
        raise RuntimeError(f"Desktop profile is missing the {FIXTURE['mcpServer']} connector")
    arguments = servers[0].get("args", [])
    expected_url = (
        os.environ["UCODE_TEST_WORKSPACE"].rstrip("/")
        + "/ai-gateway/mcp-services/"
        + FIXTURE["mcpService"]
    )
    if (
        servers[0].get("transport") != "stdio"
        or "--url" not in arguments
        or arguments[arguments.index("--url") + 1] != expected_url
    ):
        raise RuntimeError(
            f"The {FIXTURE['mcpServer']} connector does not proxy {FIXTURE['mcpService']}"
        )
    # Diagnostic only: shows whether the connector starts outside Desktop and with Desktop's reduced env.
    check = process.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "mcp-connect-check.py"),
            "--profile",
            str(profile_path),
            "--server",
            FIXTURE["mcpServer"],
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
    )
    desktop.save("mcp-connect.json", check.stdout + check.stderr)
    task.update(
        mcpServer=FIXTURE["mcpServer"],
        mcpTool=FIXTURE["mcpTool"],
    )
    return task


def approve_tool_permission(desktop, report):
    try:
        snapshot = desktop.ui("snapshot")
    except (RuntimeError, subprocess.TimeoutExpired):
        return  # Accessibility snapshots can time out; the next poll retries.
    for label in TOOL_PERMISSION_LABELS:
        if matches_labels(snapshot, label, enabled=True):
            try:
                desktop.ui("click", label, wait_until_enabled=False)
            except (RuntimeError, subprocess.TimeoutExpired):
                return  # The prompt can close before the click; the next poll retries.
            report["toolPermission"] = label
            return


def runtime_task(task, root):
    """Return the task bound to Desktop's runtime skill copy, or None until it exists."""
    if task["capability"] != "skill":
        return task
    source = Path(task["expectedFile"])
    references = root.glob("*/*/skills/probe-summary/references/facts.txt")
    copies = [path for path in references if matches_installed_skill(path, source)]
    if len(copies) > 1:
        raise RuntimeError("Ambiguous native runtime copy of the test skill")
    return {**task, "expectedFile": str(copies[0])} if copies else None


def capture_task_page(desktop, report, *, snapshot=None):
    if "taskPage" in report and snapshot is None:
        return
    try:
        if snapshot is None:
            snapshot = desktop.ui("snapshot")
        rows = json.loads(snapshot)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        report["taskPageCaptureError"] = str(exc)
        return
    pages = {
        row[1]
        for row in rows
        if len(row) == 7
        and row[0] == "AXWebArea"
        and row[1].endswith(" - Claude")
        and row[1] != NEW_TASK_PAGE
    }
    if len(pages) == 1:
        report["taskPage"] = pages.pop()
        desktop.save("task-page-ui.json", snapshot)


def run_task(desktop, task, report, deadline=None):
    with phase_timing(desktop, "task", task.get("capability"), task.get("sessionId")) as record:
        return _run_task(desktop, task, report, deadline, record)


def _run_task(desktop, task, report, deadline, record):
    report["taskFinished"] = False
    if task["capability"] == "file" and not task.get("followup"):
        select_folder(desktop, task)
        report["folderSelected"] = True
    if task.get("followup"):
        type_followup(desktop, task["prompt"], task_page=task["taskPage"], record=record)
    else:
        desktop.wait_for(NEW_TASK_PAGE, role="AXWebArea")
        desktop.ui("type", "Write your prompt to Claude", task["prompt"])
    if deadline is not None and time.monotonic() >= deadline:
        raise RuntimeError("Cowork task deadline expired before submission")
    if task.get("followup"):
        desktop.save("prompt-before-send-ui.json", desktop.ui("snapshot"))
    vm_restarts = getattr(desktop, "vm_restarts", lambda: 0)
    restart_count = vm_restarts()
    if deadline is not None and time.monotonic() >= deadline:
        raise RuntimeError("Cowork task deadline expired before submission")
    if task.get("followup"):
        submit_followup(desktop)
    else:
        desktop.ui("click", "Start task")
    report["submitted"] = True
    started = time.monotonic()
    if deadline is None:
        deadline = started + 300
    record("submitted")
    next_log = started + 30
    condition = {
        "capability": task["capability"],
        "followup": task.get("followup", False),
        "routingEnabled": task.get("routingEnabled"),
        "waitingFor": "completed native task with successful tool evidence",
    }
    result = {"status": "pending"}
    recovered_window = False

    def snapshot_task():
        nonlocal recovered_window
        try:
            return desktop.ui("snapshot")
        except RuntimeError as exc:
            task_page = task.get("taskPage") or report.get("taskPage")
            if (
                claude_unavailable_details(str(exc)) is None
                or result["status"] != "passed"
                or not task_page
                or recovered_window
                or vm_restarts() <= restart_count
            ):
                raise
            recovered_window = True
            return open_task_page(desktop, task_page)

    capture_page = (
        task["capability"] == "routing" and task["routingEnabled"] and not task.get("followup")
    )
    captured_decisions = set()
    while time.monotonic() < deadline:
        if capture_page:
            capture_task_page(desktop, report)
        if task["capability"] == "mcp":
            approve_tool_permission(desktop, report)
        runtime = runtime_task(task, Path(tempfile.gettempdir()) / "claude-hostloop-plugins")
        if task["capability"] == "skill":
            report["runtimeSkillCopyFound"] = runtime is not None
        result = inspect_sessions(session_root(), runtime) if runtime else {"status": "pending"}
        report["session"] = result
        if time.monotonic() >= next_log:
            desktop.record_wait(condition, started, result)
            next_log = time.monotonic() + 30
        if task["capability"] == "routing" and task["routingEnabled"]:
            for path in Path(task["routerLogDirectory"]).glob("cowork-*.jsonl"):
                if path.name not in captured_decisions:
                    captured_decisions.add(path.name)
                    desktop.save(f"routing-live-{len(captured_decisions)}-ui.json", snapshot_task())
        if result["status"] == "pending":
            time.sleep(3)
            continue
        report["taskFinished"] = result.get("workComplete") is True
        record("observed", result.get("transcript"))
        desktop.save(
            "session.jsonl",
            Path(result["transcript"]).read_text(encoding="utf-8", errors="replace"),
        )
        if result["status"] != "passed":
            if task["capability"] == "routing" and task["routingEnabled"]:
                try:
                    capture_routing_activity(desktop, result)
                except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                    desktop.save("agent-activity-error.txt", str(exc))
            raise RuntimeError(result["error"])
        snapshot = snapshot_task()
        desktop.save("response-ui.json", snapshot)
        if capture_page:
            capture_task_page(desktop, report, snapshot=snapshot)
        if task["capability"] == "routing" and task["routingEnabled"]:
            capture_routing_activity(desktop, result)
            assert_routing_display(desktop, result)
            report["routingDisplayVerified"] = True
        report.update(passed=True, responseAsserted=True)
        return
    desktop.record_wait(condition, started, result)
    raise RuntimeError(
        f"No completed native task with successful tool evidence after "
        f"{time.monotonic() - started:.1f} seconds; see wait-state.json"
    )


def priced_usage_report(output):
    """Require the complete Markdown report, not a readable fallback message."""
    text = html.unescape(output)
    if re.search(r"not\s+available|no\s+completed\s+requests|usage_unavailable", text, re.I):
        return False
    money = r"<?\$[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?"
    required = (
        r"Smart Routing usage",
        rf"(?m)^\*\*Est\. (?:saved|extra cost):[ \t]*{money} \([0-9]+(?:\.[0-9]+)?%\)\*\*[ \t]*$",
        rf"(?m)^Actual estimated cost:[ \t]*{money}[ \t]*$",
        rf"(?m)^Baseline estimated cost:[ \t]*{money}[ \t]*$",
    )
    if not all(re.search(pattern, text) for pattern in required):
        return False
    if "**Requests**" not in output or "**Usage by model**" not in output:
        return False
    requests, separator, models = output.split("**Requests**", 1)[1].partition("**Usage by model**")
    if not separator:
        return False

    def has_row(section, headers):
        rows = [
            line.strip().strip("|").split("|")
            for line in section.splitlines()
            if line.strip().startswith("|")
        ]
        rows = [[cell.strip() for cell in row] for row in rows]
        return (
            len(rows) >= 3
            and rows[0] == headers
            and len(rows[1]) == len(headers)
            and all(re.fullmatch(r":?-{3,}:?", cell) for cell in rows[1])
            and any(
                len(row) == len(headers)
                and all(row)
                and not all(re.fullmatch(r":?-{3,}:?", cell) for cell in row)
                for row in rows[2:]
            )
        )

    return has_row(
        requests, ["WHEN", "MODEL", "BASELINE", "WOULD COST", "ACTUAL", "SAVED"]
    ) and has_row(models, ["MODEL", "COST", "INPUT", "OUTPUT", "CACHE READ", "CACHE WRITE"])


def run_session_command(desktop, transcript, action, expected, name="command", *, task_page):
    phase = (
        action
        if action in {"off", "on", "logs", "usage"}
        else "logs-detail"
        if name == "logs-detail"
        else "other"
    )
    with phase_timing(desktop, phase, "routing", Path(transcript).stem) as record:
        return _run_session_command(desktop, transcript, action, expected, name, task_page, record)


def _run_session_command(desktop, transcript, action, expected, name, task_page, record):
    before = session_evidence["read_records"](transcript)
    type_followup(desktop, f"/smart-router {action}", task_page=task_page, record=record)
    record("snapshot-start")
    desktop.save(f"{name}-before-ui.json", desktop.ui("snapshot"))
    record("snapshot-finish")
    vm_restarts = getattr(desktop, "vm_restarts", lambda: 0)
    restart_count = vm_restarts()
    record("send-start")
    submit_followup(desktop)
    deadline = time.monotonic() + 60
    record("submitted")
    command = None
    while time.monotonic() < deadline:
        rows = session_evidence["read_records"](transcript)[len(before) :]
        command = next(
            (row for row in rows if session_evidence["command_output"](row, action) is not None),
            None,
        )
        if command is not None:
            record("observed")
            break
        time.sleep(1)
    raw_output = session_evidence["command_output"](command, action) if command else ""
    output = html.unescape(raw_output)
    if action == "usage" and command is not None:
        desktop.save("usage-report.txt", output)
    if (
        command is None
        or any(value not in output for value in expected)
        or (action == "usage" and not priced_usage_report(raw_output))
    ):
        raise RuntimeError(f"Native /smart-router {action} did not complete locally")
    if any(row.get("message", {}).get("model") not in (None, "<synthetic>") for row in rows):
        raise RuntimeError("Smart Router command unexpectedly invoked inference")
    recovered_window = False

    def snapshot_command():
        nonlocal recovered_window
        try:
            return desktop.ui("snapshot")
        except RuntimeError as exc:
            if (
                claude_unavailable_details(str(exc)) is None
                or not task_page
                or recovered_window
                or vm_restarts() <= restart_count
            ):
                raise
            recovered_window = True
            return open_task_page(desktop, task_page)

    snapshot = snapshot_command()
    desktop.save(f"{name}-ui.json", snapshot)
    visibility_deadline = time.monotonic() + 15
    while True:
        visible = "\n".join(
            field
            for row in json.loads(snapshot)
            if row[0] in {"AXStaticText", "AXHeading"}
            for field in row[1:5]
        )
        if all(value in visible for value in expected):
            break
        if time.monotonic() >= visibility_deadline:
            raise RuntimeError(f"Desktop did not display /smart-router {action} output")
        time.sleep(1)
        snapshot = snapshot_command()
        desktop.save(f"{name}-ui.json", snapshot)


def run_session_toggles(desktop, task, report):
    session = report["session"]
    transcript = Path(session["transcript"])
    history = Path(task["routerLogDirectory"]) / f"cowork-{transcript.stem}.jsonl"
    phases = []
    report["togglePhases"] = phases
    original_evidence = desktop.EVIDENCE
    task_page = report.get("taskPage")
    if not task_page:
        raise RuntimeError("Could not identify the original Cowork task's page while it was open")
    for action in ("off", "on"):
        phase_dir = original_evidence / f"session-{action}"
        phase_dir.mkdir()
        desktop.EVIDENCE = phase_dir
        phase_report = {"action": action, "nativeCommandVerified": False, "passed": False}
        phase_report["pendingWork"] = "command"
        phases.append(phase_report)
        try:
            run_session_command(
                desktop, transcript, action, [f"Smart Router is {action}"], task_page=task_page
            )
            phase_report["pendingWork"] = None
            phase_report["nativeCommandVerified"] = True
            checkpoint = session_evidence["transcript_checkpoint"](transcript)
            phase = {
                **task,
                "followup": True,
                "taskPage": task_page,
                "routingEnabled": action == "on",
                "prompt": f"Next task {uuid.uuid4().hex[:8]}. {task['prompt']}",
                "sessionId": transcript.stem,
                "afterParentUuid": checkpoint,
                "routingHistoryOffset": len(session_evidence["read_records"](history))
                if history.exists()
                else 0,
            }
            desktop.save("task.json", json.dumps(phase, indent=2))
            phase_report["pendingWork"] = "task"
            try:
                run_task(desktop, phase, phase_report)
            except Exception:
                if phase_report.get("taskFinished") is True:
                    phase_report["pendingWork"] = None
                raise
            phase_report["pendingWork"] = None
            capture_sessions(desktop, phase)
            decision = session["routingDecisions"][0]
            prefix = decision["decision_id"][:8]
            model = decision.get("display_model")
            if not model:
                model = unwrap_anthropic_gateway_model(
                    decision["selected_model"], hosted_only=False
                )
                for model_prefix in ("system.ai.", "databricks-"):
                    model = model.removeprefix(model_prefix)
            phase_report["pendingWork"] = "command"
            run_session_command(
                desktop,
                transcript,
                "logs",
                ["routed subagents this session", prefix],
                "logs",
                task_page=task_page,
            )
            run_session_command(
                desktop,
                transcript,
                f"logs --id {prefix}",
                [
                    f"Routing decision {prefix}",
                    model.removeprefix("system.ai."),
                ],
                "logs-detail",
                task_page=task_page,
            )
            if action == "on":
                if phase_report.get("taskFinished") is not True:
                    raise RuntimeError("Routed follow-up did not complete before usage")
                run_session_command(
                    desktop,
                    transcript,
                    "usage",
                    [
                        "Smart Routing usage",
                        "Est.",
                        "Actual estimated cost:",
                        "Baseline estimated cost:",
                        "Requests",
                        "Usage by model",
                    ],
                    "usage",
                    task_page=task_page,
                )
                phase_report["usageVerified"] = True
            phase_report["pendingWork"] = None
            phase_report["passed"] = True
            phase_report["logsDisplayVerified"] = True
            desktop.save("result.json", json.dumps(phase_report, indent=2))
        except Exception as exc:
            phase_report.update(passed=False, error=str(exc))
            desktop.save("result.json", json.dumps(phase_report, indent=2))
            raise
        finally:
            desktop.EVIDENCE = original_evidence


def capture_sessions(desktop, task):
    with phase_timing(desktop, "capture", task.get("capability"), task.get("sessionId")):
        return _capture_sessions(desktop, task)


def _capture_sessions(desktop, task):
    started = datetime.fromisoformat(task["startedAfter"]).timestamp()
    for index, path in enumerate(session_root().glob("**/*.jsonl")):
        try:
            if not session_evidence["mtime_is_current"](path.stat().st_mtime, started):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        if task["prompt"] in text:
            desktop.save(f"native-session-{index}.jsonl", text)
            if task["capability"] == "routing":
                for child in (path.parent / path.stem).glob("subagents/*.jsonl"):
                    desktop.save(
                        f"{path.stem}-{child.name}",
                        child.read_text(encoding="utf-8", errors="replace"),
                    )
                history = Path(task["routerLogDirectory"]) / f"cowork-{path.stem}.jsonl"
                if history.exists():
                    desktop.save(history.name, history.read_text(encoding="utf-8"))
    capture_desktop_logs(desktop, started)
    if task["capability"] == "routing":
        roots = [
            session_root(),
            Path(tempfile.gettempdir()) / "claude-hostloop-plugins",
            Path.home() / ".ucode/claude-cowork-marketplace",
        ]
        for index, root in enumerate(roots):
            for number, path in enumerate(root.glob("**/cowork-display.*")):
                if path.is_file():
                    desktop.save(
                        f"display-extension-{index}-{number}-{path.name}", path.read_text()
                    )


DESKTOP_LOG_TAIL_BYTES = 200_000


def capture_desktop_logs(desktop, started):
    """Save Desktop and MCP proxy logs that explain a closed connector."""
    paths = sorted((Path.home() / "Library/Logs").glob("Claude*/**/*.log"))
    proxy = Path.home() / ".ucode/mcp-proxy"
    paths += sorted(
        [
            *proxy.glob("*/backend.log"),
            *proxy.glob("*/transport.log"),
            *proxy.glob("*/transport.log.1"),
        ]
    )
    for path in paths:
        # Optional logs may vanish or be unreadable; evidence write failures must still surface.
        try:
            if path.stat().st_mtime < started:
                continue
            data = path.read_bytes()[-DESKTOP_LOG_TAIL_BYTES:]
        except OSError:
            continue
        name = "-".join(path.relative_to(Path.home()).parts)
        desktop.save(f"desktop-log-{name}", data.decode("utf-8", errors="replace"))


def capture_routing_activity(desktop, result):
    snapshot = desktop.ui("snapshot")
    groups = [
        row[1]
        for row in json.loads(snapshot)
        if row[0] == "AXButton" and row[1].startswith("Ran ") and "agent" in row[1]
    ]
    if groups:
        desktop.ui("click", groups[0])
        snapshot = desktop.ui("snapshot")
    desktop.save("agent-activity-ui.json", snapshot)
    labels = []
    for row in session_evidence["read_records"](Path(result["transcript"])):
        for block in (row.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("name") in ("Agent", "Task"):
                label = (block.get("input") or {}).get("description")
                if isinstance(label, str):
                    labels.append(label)
    labels = list(dict.fromkeys(labels))
    if not labels:
        raise RuntimeError("No native agent activity labels in completed transcript")
    for index, label in enumerate(labels):
        try:
            snapshot = desktop.ui("snapshot")
            label = next(
                (
                    field
                    for row in json.loads(snapshot)
                    if row[0] == "AXButton"
                    for field in row[1:5]
                    if field.rstrip(" .!?") == label.rstrip(" .!?")
                ),
                label,
            )
            desktop.ui("click", label, wait_until_enabled=False)
            desktop.save(f"agent-detail-{index}-ui.json", desktop.ui("snapshot"))
            desktop.ui("click-last", label, wait_until_enabled=False)
            desktop.save(f"agent-inner-detail-{index}-ui.json", desktop.ui("snapshot"))
            process.run(["/usr/bin/caffeinate", "-u", "-t", "2"], timeout=5)
            process.run(
                [
                    "/usr/sbin/screencapture",
                    "-x",
                    str(desktop.EVIDENCE / f"agent-detail-{index}.png"),
                ],
                timeout=15,
            )
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            desktop.save(f"agent-detail-{index}-error.txt", str(exc))


def assert_routing_display(desktop, result, *, timeout=30):
    descriptions = {
        block["id"]: (block.get("input") or {}).get("description")
        for row in session_evidence["read_records"](Path(result["transcript"]))
        for block in (row.get("message") or {}).get("content") or []
        if isinstance(block, dict) and block.get("name") in {"Agent", "Task"}
    }
    required = {}
    labels = {}
    for decision in result["routingDecisions"]:
        description = descriptions.get(decision["tool_use_id"])
        model = (decision.get("display_model") or decision["selected_model"]).removeprefix(
            "system.ai."
        )
        if (
            not isinstance(description, str)
            or " · " not in description
            or not re.search(
                rf"(?<![\w.-])(?:system\.ai\.)?{re.escape(model)}(?![\w.-])", description
            )
        ):
            raise RuntimeError(
                f"Native activity did not display selected model for {decision['tool_use_id']}"
            )
        label = description.rstrip(" .!?")
        labels[decision["tool_use_id"]] = label
        required[label] = required.get(label, 0) + 1
    snapshots = [
        desktop.EVIDENCE / "response-ui.json",
        desktop.EVIDENCE / "agent-activity-ui.json",
        *desktop.EVIDENCE.glob("agent*-ui.json"),
    ]
    visible = {}

    def observe(snapshot):
        counts = {}
        for row in json.loads(snapshot):
            if row[0] != "AXButton":
                continue
            label = next(
                (field.rstrip(" .!?") for field in row[1:5] if field.rstrip(" .!?") in required),
                None,
            )
            if label is not None:
                counts[label] = counts.get(label, 0) + 1
        for label, count in counts.items():
            visible[label] = max(visible.get(label, 0), count)

    for path in snapshots:
        if path.exists():
            observe(path.read_text())
    deadline = time.monotonic() + timeout
    while True:
        missing = next(
            (tool for tool, label in labels.items() if visible.get(label, 0) < required[label]),
            None,
        )
        if missing is None:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(f"Native activity did not display selected model for {missing}")
        try:
            snapshot = desktop.ui("snapshot", timeout=min(10, remaining))
            desktop.save("agent-display-ui.json", snapshot)
            observe(snapshot)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            desktop.save("agent-display-error.txt", str(exc))
        time.sleep(min(1, max(0, deadline - time.monotonic())))
