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
from terminal import PROBE_TIMEOUT_SECONDS

from ucode.os_compatibility import subprocess_cross_os as process

session_evidence = runpy.run_path(str(Path(__file__).parents[1] / "session-evidence.py"))
inspect_sessions = session_evidence["inspect_sessions"]
connector_readiness = runpy.run_path(str(Path(__file__).parents[1] / "connector-readiness.py"))
wait_for_connector = connector_readiness["wait_for_connector"]
log_checkpoint = connector_readiness["log_checkpoint"]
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
        task["expected"] = f"{capability}-proof-{uuid.uuid4().hex[:12]}"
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


class RestartedTaskPage(RuntimeError):
    """A new restart marker accompanies a changed known task page."""


class NativeInputError(RuntimeError):
    """The native input driver failed; delivery may already have happened."""


def native_timeout(desktop, seconds):
    remaining = getattr(desktop, "ui_deadline", float("inf")) - time.monotonic()
    if remaining <= 0:
        raise RuntimeError("UI operation deadline expired")
    return min(seconds, remaining)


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
        timeout=native_timeout(desktop, 30),
    )
    if result.returncode:
        raise NativeInputError(f"Native keyboard input failed: {result.stderr.strip()}")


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
        ["/usr/bin/pbcopy"],
        input=text,
        capture_output=True,
        text=True,
        timeout=native_timeout(desktop, 30),
    )
    if result.returncode:
        raise RuntimeError("Could not copy the follow-up prompt: " + result.stderr.strip())
    keyboard(desktop, "paste")
    record("input-entered")


def pointer_click(
    desktop, role, label, *, task_page=None, prepared_pid=None, record=lambda boundary: None
):
    if prepared_pid is None:
        record("readiness-start")
        if role == "AXTextArea" and label == "Write your prompt to Claude":
            desktop.wait_for_followup_prompt(task_page=task_page)
        else:
            desktop.wait_for(label, enabled=True)
        prepared_pid = desktop.ui("pid").strip()
        record("composer-ready")
    result = process.run(
        [
            str(desktop.TEMP / "desktop-pointer"),
            "click",
            prepared_pid,
            role,
            label,
            "15",
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=native_timeout(desktop, 30),
    )
    if result.returncode:
        raise NativeInputError("Native mouse click failed: " + result.stderr.strip())
    record("composer-focused")


def select_folder(desktop, task, recovery=None):
    folder_name = Path(task["folder"]).name
    initial = desktop.wait_for(
        (folder_name, "Project or folder", "Work in a folder", "Choose a folder", "Add folder"),
        enabled=True,
    )
    if matches_labels(initial, folder_name, enabled=True, role="AXPopUpButton"):
        pointer_click(desktop, "AXPopUpButton", folder_name)
    else:
        click_first(
            desktop, ("Project or folder", "Work in a folder", "Choose a folder", "Add folder")
        )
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
    permission_labels = (
        "Allow Claude to change files in “CoworkProbe”?",
        "Allow Claude to access “CoworkProbe”?",
        "Allow Claude to work in “CoworkProbe”?",
    )
    confirmed_grant = recovery and recovery.folder_grant == task["folder"]
    prompt_clicked = False
    deadline = min(time.monotonic() + 60, getattr(desktop, "ui_deadline", float("inf")))
    while (remaining := deadline - time.monotonic()) > 0:
        selected = desktop.wait_for(
            (*permission_labels, "Write your prompt to Claude")
            if confirmed_grant
            else permission_labels,
            enabled=True,
            timeout=remaining,
        )
        if time.monotonic() >= deadline:
            break
        if matches_labels(selected, permission_labels):
            if not prompt_clicked:
                try:
                    desktop.ui("click", "Allow")
                except (RuntimeError, subprocess.TimeoutExpired) as error:
                    raise RuntimeError("Folder Allow delivery could not be verified") from error
                prompt_clicked = True
                confirmed_grant = True
                if recovery:
                    recovery.folder_grant = task["folder"]
        elif matches_labels(
            selected, "Write your prompt to Claude", enabled=True, role="AXTextArea"
        ) and matches_labels(selected, folder_name, enabled=True, role="AXPopUpButton"):
            desktop.save("folder-selected.json", selected)
            return
        time.sleep(min(0.25, max(0, deadline - time.monotonic())))
    raise RuntimeError("Folder permission did not reach a usable composer before the deadline")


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


def approve_tool_permission(desktop, report, recovery=None):
    try:
        snapshot = desktop.ui("snapshot")
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        if not recovery or not recovery.transient(error):
            return  # Only this read failed; the task's next bounded poll observes again.
        snapshot = recovery.reopen(error)
    if recovery and recovery.context_changed(snapshot):
        snapshot = recovery.reopen(
            RestartedTaskPage("MCP permission page changed after a VM restart")
        )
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


def capture_task_page(desktop, report, *, snapshot=None, recovery=None, checkpoint=None):
    if "taskPage" in report and snapshot is None:
        return
    if recovery:
        checkpoint = recovery.restart_state() if checkpoint is None else checkpoint
        if recovery.new_restart(checkpoint):
            raise RestartedTaskPage("Original task page was not identified before the restart")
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
    if recovery and recovery.restart_state() != checkpoint:
        raise RestartedTaskPage("Original task page was not identified before the restart")
    if len(pages) == 1:
        report["taskPage"] = pages.pop()
        desktop.save("task-page-ui.json", snapshot)


class VmRestartRecovery:
    def __init__(self, desktop, deadline=None, page=None):
        self.desktop = desktop
        self.deadline = min(
            deadline if deadline is not None else time.monotonic() + PROBE_TIMEOUT_SECONDS,
            getattr(desktop, "probe_deadline", float("inf")),
        )
        self.page = page
        self.ledger = getattr(desktop, "vm_recovery_ledger", None)
        self.markers = (
            self.ledger["markers"]
            if self.ledger is not None
            else getattr(desktop, "vm_restarts", lambda: 0)()
        )
        self.marker_checkpoint = (
            self.ledger["checkpoint"]
            if self.ledger is not None
            else getattr(desktop, "vm_restart_checkpoint", lambda: None)()
        )
        self.recoveries = 0
        self.folder_grant = None

    @contextmanager
    def budget(self, deadline=None):
        previous = getattr(self.desktop, "ui_deadline", None)
        previous_recovery = getattr(self.desktop, "ui_recovery", None)
        self.desktop.ui_recovery = self
        self.desktop.ui_deadline = min(
            previous if previous is not None else self.deadline,
            self.deadline,
            deadline if deadline is not None else self.deadline,
        )
        try:
            yield
        finally:
            if previous is None:
                del self.desktop.ui_deadline
            else:
                self.desktop.ui_deadline = previous
            if previous_recovery is None:
                del self.desktop.ui_recovery
            else:
                self.desktop.ui_recovery = previous_recovery

    def restart_state(self):
        return (
            getattr(self.desktop, "vm_restarts", lambda: 0)(),
            getattr(self.desktop, "vm_restart_checkpoint", lambda: None)(),
        )

    def new_restart(self, state=None):
        markers, checkpoint = state if state is not None else self.restart_state()
        return (
            markers > self.markers
            or checkpoint is not None
            and checkpoint != self.marker_checkpoint
        )

    def acknowledge_restart(self, state):
        self.markers, self.marker_checkpoint = state
        if self.ledger is not None:
            self.ledger.update(markers=self.markers, checkpoint=self.marker_checkpoint)

    def context_changed(self, snapshot):
        return (
            self.page
            and self.new_restart()
            and not matches_labels(snapshot, self.page, role="AXWebArea")
        )

    def check_snapshot_context(self, snapshot):
        if self.context_changed(snapshot):
            raise RestartedTaskPage("Known task page changed after a VM restart")

    def readiness_interrupted(self):
        if self.new_restart():
            raise RestartedTaskPage("UI readiness changed during a VM restart")

    def navigation_transient(self, error):
        return claude_unavailable_details(str(error)) is not None or isinstance(
            error, (subprocess.TimeoutExpired, NativeInputError, RestartedTaskPage)
        )

    def transient(self, error):
        return self.navigation_transient(error) and self.new_restart()

    def consume_restart(self, error):
        if not self.transient(error):
            raise error
        if time.monotonic() >= self.deadline:
            raise RuntimeError("VM restart recovery exceeded the operation deadline") from error
        self.acknowledge_restart(self.restart_state())

    def reopen(self, error):
        if not self.page:
            raise error
        self.consume_restart(error)
        episode_deadline = min(
            self.deadline,
            time.monotonic() + getattr(self.desktop, "VM_RESTART_GRACE_SECONDS", 120),
        )
        while True:
            if time.monotonic() >= episode_deadline:
                raise RuntimeError("VM restart recovery exceeded the operation deadline") from error
            try:
                with phase_timing(self.desktop, "vm-recovery"), self.budget(episode_deadline):
                    snapshot = open_task_page(self.desktop, self.page)
                    if time.monotonic() >= episode_deadline:
                        raise RuntimeError(
                            "VM restart recovery exceeded the operation deadline"
                        ) from error
            except (RuntimeError, subprocess.TimeoutExpired) as nested:
                if not self.navigation_transient(nested):
                    raise
                error = nested
                remaining = episode_deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        "VM restart recovery exceeded the operation deadline"
                    ) from nested
                if self.new_restart():
                    self.consume_restart(nested)
                # Only safe navigation remains in this evidenced restart episode.
                time.sleep(min(0.25, remaining))
                continue
            self.recoveries += 1
            return snapshot

    def snapshot(self, *, retry_unmarked_reads=False):
        try:
            with self.budget():
                try:
                    snapshot = self.desktop.ui("snapshot")
                except (RuntimeError, subprocess.TimeoutExpired):
                    if retry_unmarked_reads and not self.new_restart():
                        return None
                    raise
                if time.monotonic() >= self.deadline:
                    raise RuntimeError("UI observation deadline expired")
                if self.page and not matches_labels(snapshot, self.page, role="AXWebArea"):
                    error = RestartedTaskPage("Known task page changed after a VM restart")
                    if self.transient(error):
                        raise error
                    if self.recoveries:
                        raise RuntimeError("Recovered UI is not on the original task page")
                return snapshot
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            return self.reopen(error)


def verify_prepared_input(snapshot, page, text):
    rows = json.loads(snapshot)
    editors = [
        row
        for row in rows
        if len(row) == 7
        and row[0] == "AXTextArea"
        and "Write your prompt to Claude" in row[1:5]
        and row[-2] == "1"
    ]
    if (
        not matches_labels(snapshot, page, role="AXWebArea")
        or len(editors) != 1
        or editors[0][3] != text
    ):
        raise RuntimeError(
            "Recovered composer does not contain the complete input on the original page"
        )


def prepare_desktop(desktop, report, model_label, inference):
    recovery = VmRestartRecovery(desktop)
    onboarding_accepted = False
    while True:
        try:
            with recovery.budget():
                if inference:
                    labels = ("Get started", "Continue")
                    if onboarding_accepted:
                        labels += (NEW_TASK_PAGE, "Cowork", "Show sidebar")
                    snapshot = desktop.wait_for(labels)
                    desktop.save("initial-ui.json", snapshot)
                    if matches_labels(snapshot, "Get started"):
                        desktop.ui("click", "Get started")
                        snapshot = desktop.wait_for("Continue")
                    if matches_labels(snapshot, "Continue"):
                        desktop.ui("click", "Continue")
                        onboarding_accepted = True
                    snapshot = desktop.open_cowork()
                else:
                    snapshot = new_task(desktop)
                desktop.save("cowork-ui.json", snapshot)
                report["initialModel"] = desktop.select_model(snapshot, model_label)
                return
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            recovery.consume_restart(error)
            with phase_timing(desktop, "vm-navigation-restart"):
                # No execution is replayed; the next iteration rebuilds pre-task UI state.
                pass


def run_inference(desktop, report, model_label):
    recovery = VmRestartRecovery(desktop, page=NEW_TASK_PAGE)
    task = {"capability": "inference", "prompt": desktop.PROMPT, "modelLabel": model_label}
    prepare_task_input(desktop, task, report, recovery)
    recovery.deadline = min(recovery.deadline, time.monotonic() + 240)
    # Initial inference has no saved session checkpoint until its task page is observed.
    try:
        with recovery.budget():
            desktop.ui("click", "Start task", wait_until_enabled=False)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        if not recovery.transient(error):
            raise
        with phase_timing(desktop, "inference") as record:
            record("submission-uncertain")
        raise RuntimeError(
            "Original inference task page was not identified before uncertain Start delivery"
        ) from error
    print("Start task requested", flush=True)
    recovery.page = None
    return wait_for_inference(desktop, report, recovery)


def wait_for_inference(desktop, report, recovery):
    while time.monotonic() < recovery.deadline:
        checkpoint = recovery.restart_state() if recovery.page is None else None
        if not recovery.page and recovery.new_restart(checkpoint):
            raise RuntimeError("Original inference task page was not identified before the restart")
        snapshot = recovery.snapshot(retry_unmarked_reads=True)
        if snapshot is None:
            # Only a direct read failed; context/navigation failures still propagate.
            time.sleep(min(2, max(0, recovery.deadline - time.monotonic())))
            continue
        if recovery.page is None:
            capture_task_page(
                desktop, report, snapshot=snapshot, recovery=recovery, checkpoint=checkpoint
            )
            recovery.page = report.get("taskPage")
        if matches_labels(
            snapshot, ("Claude responded: 48213", "Claude finished the response"), require_all=True
        ):
            report["vmRecoveries"] = recovery.recoveries
            return snapshot
        time.sleep(min(2, max(0, recovery.deadline - time.monotonic())))
    raise RuntimeError("Timed out waiting for the completed Cowork inference response")


def finish_input_preparation(
    desktop,
    recovery,
    text,
    *,
    followup,
    recovered,
    capture,
    snapshot_name,
    restore_model=False,
    record=lambda boundary: None,
):
    if time.monotonic() >= recovery.deadline:
        raise RuntimeError("Cowork task deadline expired before submission")
    desktop.wait_for("Send message" if followup else "Start task", enabled=True)
    state = recovery.restart_state()
    initial_pid = desktop.ui("pid").strip() if followup else None
    restarted = recovery.new_restart(state)
    if capture or recovered or restarted:
        record("snapshot-start")
        snapshot = desktop.ui("snapshot")
        desktop.save(snapshot_name, snapshot)
        record("snapshot-finish")
        if recovery.restart_state() != state:
            raise RestartedTaskPage("VM restarted during input verification")
        if recovered or restarted:
            try:
                verify_prepared_input(snapshot, recovery.page, text)
            except RuntimeError:
                if recovery.new_restart():
                    raise RestartedTaskPage("Prepared input changed after a VM restart") from None
                raise
    prepared_pid = desktop.ui("pid").strip() if followup else None
    if recovery.restart_state() != state:
        raise RestartedTaskPage("VM restarted while binding the prepared input process")
    if initial_pid != prepared_pid:
        raise RuntimeError("Desktop process changed while verifying prepared input")
    if restarted and restore_model:
        raise RestartedTaskPage("VM restart requires restoring the selected task model")
    if restarted:
        # Bind the verified draft and native PID to the same observed restart checkpoint.
        recovery.acknowledge_restart(state)
    if time.monotonic() >= recovery.deadline:
        raise RuntimeError("Cowork task deadline expired before submission")
    return prepared_pid


def prepare_task_input(desktop, task, report, recovery, record=lambda boundary: None):
    recovered = False
    while True:
        try:
            with recovery.budget():
                if recovered and not task.get("followup") and task.get("modelLabel"):
                    desktop.select_model(desktop.ui("snapshot"), task["modelLabel"])
                if task["capability"] == "file" and not task.get("followup"):
                    select_folder(desktop, task, recovery)
                    report["folderSelected"] = True
                if task.get("followup"):
                    type_followup(
                        desktop, task["prompt"], task_page=task["taskPage"], record=record
                    )
                else:
                    desktop.wait_for(NEW_TASK_PAGE, role="AXWebArea")
                    desktop.ui("type", "Write your prompt to Claude", task["prompt"])
                prepared_pid = finish_input_preparation(
                    desktop,
                    recovery,
                    task["prompt"],
                    followup=task.get("followup", False),
                    recovered=recovered,
                    capture=task.get("followup", False),
                    snapshot_name="prompt-before-send-ui.json",
                    restore_model=not task.get("followup") and bool(task.get("modelLabel")),
                )
            return prepared_pid
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            recovery.reopen(error)
            recovered = True


def prepare_command_input(desktop, action, name, task_page, recovery, record=lambda boundary: None):
    recovered = False
    while True:
        try:
            with recovery.budget():
                type_followup(
                    desktop, f"/smart-router {action}", task_page=task_page, record=record
                )
                prepared_pid = finish_input_preparation(
                    desktop,
                    recovery,
                    f"/smart-router {action}",
                    followup=True,
                    recovered=recovered,
                    capture=True,
                    snapshot_name=f"{name}-before-ui.json",
                    record=record,
                )
            return prepared_pid
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            recovery.reopen(error)
            recovered = True


def run_task(desktop, task, report, deadline=None):
    with phase_timing(desktop, "task", task.get("capability"), task.get("sessionId")) as record:
        return _run_task(desktop, task, report, deadline, record)


def _run_task(desktop, task, report, deadline, record):
    recovery = VmRestartRecovery(desktop, deadline, task.get("taskPage") or NEW_TASK_PAGE)
    prepared_pid = prepare_task_input(desktop, task, report, recovery, record=record)
    if time.monotonic() >= recovery.deadline:
        raise RuntimeError("Cowork task deadline expired before submission")
    started = time.monotonic()
    if deadline is None:
        deadline = started + 300
    deadline = min(recovery.deadline, deadline)
    recovery.deadline = deadline
    # A transport failure can follow delivery. Observe the original execution; never press Send twice.
    try:
        with recovery.budget():
            if task.get("followup"):
                pointer_click(desktop, "AXButton", "Send message", prepared_pid=prepared_pid)
            else:
                desktop.ui("click", "Start task", wait_until_enabled=False)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        if not recovery.transient(error):
            raise
        record("submission-uncertain")
    recovery.page = task.get("taskPage") or report.get("taskPage")
    report["submitted"] = True
    record("submitted")
    next_log = started + 30
    condition = {
        "capability": task["capability"],
        "followup": task.get("followup", False),
        "routingEnabled": task.get("routingEnabled"),
        "waitingFor": "completed native task with successful tool evidence",
    }
    result = {"status": "pending"}
    capture_page = (
        task["capability"] == "routing" and task["routingEnabled"] and not task.get("followup")
    )
    captured_decisions = set()
    while time.monotonic() < deadline:
        context_unidentified = not recovery.page and recovery.new_restart()
        with recovery.budget():
            if not context_unidentified and (
                capture_page or (not task.get("followup") and not recovery.page)
            ):
                try:
                    capture_task_page(
                        desktop, report, recovery=recovery if not recovery.page else None
                    )
                except RestartedTaskPage as error:
                    report["taskPageCaptureError"] = str(error)
                    context_unidentified = True
                recovery.page = report.get("taskPage") or recovery.page
            context_unidentified |= not recovery.page and recovery.new_restart()
            if task["capability"] == "mcp" and not context_unidentified:
                approve_tool_permission(desktop, report, recovery)
        runtime = runtime_task(task, Path(tempfile.gettempdir()) / "claude-hostloop-plugins")
        if task["capability"] == "skill":
            report["runtimeSkillCopyFound"] = runtime is not None
        result = inspect_sessions(session_root(), runtime) if runtime else {"status": "pending"}
        report["session"] = result
        if time.monotonic() >= next_log:
            desktop.record_wait(condition, started, result)
            next_log = time.monotonic() + 30
        if not context_unidentified and task["capability"] == "routing" and task["routingEnabled"]:
            for path in Path(task["routerLogDirectory"]).glob("cowork-*.jsonl"):
                if path.name not in captured_decisions:
                    captured_decisions.add(path.name)
                    desktop.save(
                        f"routing-live-{len(captured_decisions)}-ui.json", recovery.snapshot()
                    )
        if context_unidentified:
            if result.get("transcript"):
                try:
                    desktop.save(
                        "session.jsonl",
                        Path(result["transcript"]).read_text(encoding="utf-8", errors="replace"),
                    )
                except ProbeStopped:
                    raise
                except OSError as error:
                    report["sessionCaptureError"] = str(error)
            raise RuntimeError("Original task page was not identified before the restart")
        if result["status"] == "pending":
            time.sleep(min(3, max(0, deadline - time.monotonic())))
            continue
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
        checkpoint = recovery.restart_state()
        snapshot = recovery.snapshot()
        desktop.save("response-ui.json", snapshot)
        if not recovery.page or (
            capture_page and not recovery.new_restart() and recovery.restart_state() == checkpoint
        ):
            capture_task_page(
                desktop, report, snapshot=snapshot, recovery=recovery, checkpoint=checkpoint
            )
            recovery.page = report.get("taskPage")
        if task["capability"] == "routing" and task["routingEnabled"]:
            capture_routing_activity(desktop, result, recovery)
            assert_routing_display(desktop, result, recovery)
            report["routingDisplayVerified"] = True
        report.update(passed=True, responseAsserted=True, vmRecoveries=recovery.recoveries)
        return
    desktop.record_wait(condition, started, result)
    raise RuntimeError(
        f"No completed native task with successful tool evidence after "
        f"{time.monotonic() - started:.1f} seconds; see wait-state.json"
    )


def run_session_command(desktop, transcript, action, expected, name="command", *, task_page):
    phase = (
        action
        if action in {"off", "on", "logs"}
        else "logs-detail"
        if name == "logs-detail"
        else "other"
    )
    with phase_timing(desktop, phase, "routing", Path(transcript).stem) as record:
        return _run_session_command(desktop, transcript, action, expected, name, task_page, record)


def _run_session_command(desktop, transcript, action, expected, name, task_page, record):
    before = session_evidence["read_records"](transcript)
    recovery = VmRestartRecovery(desktop, page=task_page)
    operation_deadline = recovery.deadline
    prepared_pid = prepare_command_input(desktop, action, name, task_page, recovery, record=record)
    if time.monotonic() >= operation_deadline:
        raise RuntimeError("Command deadline expired before submission")
    record("send-start")
    submission_uncertain = False
    try:
        with recovery.budget():
            pointer_click(desktop, "AXButton", "Send message", prepared_pid=prepared_pid)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        if not recovery.transient(error):
            raise
        submission_uncertain = True
    deadline = min(time.monotonic() + 60, operation_deadline)
    recovery.deadline = deadline
    if submission_uncertain:
        record("submission-uncertain")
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
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    output = session_evidence["command_output"](command, action) if command else ""
    output = html.unescape(output)
    if command is None or any(value not in output for value in expected):
        raise RuntimeError(f"Native /smart-router {action} did not complete locally")
    if any(row.get("message", {}).get("model") not in (None, "<synthetic>") for row in rows):
        raise RuntimeError("Smart Router command unexpectedly invoked inference")
    recovery.deadline = operation_deadline
    snapshot = recovery.snapshot()
    desktop.save(f"{name}-ui.json", snapshot)
    visibility_deadline = min(operation_deadline, time.monotonic() + 15)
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
        time.sleep(min(1, max(0, visibility_deadline - time.monotonic())))
        snapshot = recovery.snapshot()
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
        phases.append(phase_report)
        try:
            run_session_command(
                desktop, transcript, action, [f"Smart Router is {action}"], task_page=task_page
            )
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
            run_task(desktop, phase, phase_report)
            capture_sessions(desktop, phase)
            decision = session["routingDecisions"][0]
            prefix = decision["decision_id"][:8]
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
                    decision["selected_model"].removeprefix("system.ai."),
                ],
                "logs-detail",
                task_page=task_page,
            )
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
            if path.stat().st_mtime < started:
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


def capture_routing_activity(desktop, result, recovery=None):
    while True:
        try:
            if recovery:
                with recovery.budget():
                    return _capture_routing_activity(desktop, result, recovery)
            return _capture_routing_activity(desktop, result)
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            if recovery is None:
                raise
            recovery.reopen(error)


def _capture_routing_activity(desktop, result, recovery=None):
    def snapshot_activity():
        snapshot = desktop.ui("snapshot")
        if recovery and recovery.context_changed(snapshot):
            raise RestartedTaskPage("Activity page changed after a VM restart")
        return snapshot

    labels = []
    for row in session_evidence["read_records"](Path(result["transcript"])):
        for block in (row.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("name") in ("Agent", "Task"):
                label = (block.get("input") or {}).get("description")
                if isinstance(label, str):
                    labels.append(label)
    labels = list(dict.fromkeys(labels))
    snapshot = snapshot_activity()
    groups = [
        row[1]
        for row in json.loads(snapshot)
        if row[0] == "AXButton" and row[1].startswith("Ran ") and "agent" in row[1]
    ]
    activity_visible = any(
        row[0] == "AXButton"
        and any(
            field.rstrip(" .!?") == label.rstrip(" .!?") for field in row[1:5] for label in labels
        )
        for row in json.loads(snapshot)
    )
    if groups and not activity_visible:
        desktop.ui("click", groups[0])
        snapshot = snapshot_activity()
    desktop.save("agent-activity-ui.json", snapshot)
    if not labels:
        raise RuntimeError("No native agent activity labels in completed transcript")
    for index, label in enumerate(labels):
        try:
            snapshot = snapshot_activity()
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
            desktop.save(f"agent-detail-{index}-ui.json", snapshot_activity())
            desktop.ui("click-last", label, wait_until_enabled=False)
            desktop.save(f"agent-inner-detail-{index}-ui.json", snapshot_activity())
            process.run(
                ["/usr/bin/caffeinate", "-u", "-t", "2"], timeout=native_timeout(desktop, 5)
            )
            process.run(
                [
                    "/usr/sbin/screencapture",
                    "-x",
                    str(desktop.EVIDENCE / f"agent-detail-{index}.png"),
                ],
                timeout=native_timeout(desktop, 15),
            )
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if recovery and recovery.transient(exc):
                raise
            desktop.save(f"agent-detail-{index}-error.txt", str(exc))


def assert_routing_display(desktop, result, recovery=None, *, timeout=30):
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
    deadline = min(time.monotonic() + timeout, recovery.deadline if recovery else float("inf"))
    while True:
        if recovery and time.monotonic() >= deadline:
            raise RuntimeError("Routing display deadline expired")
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
            if recovery and recovery.context_changed(snapshot):
                raise RestartedTaskPage("Routing display page changed after a VM restart")
            desktop.save("agent-display-ui.json", snapshot)
            observe(snapshot)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            if recovery and recovery.transient(exc):
                recovery.deadline = min(recovery.deadline, deadline)
                recovery.reopen(exc)
                capture_routing_activity(desktop, result, recovery)
                for path in snapshots:
                    if path.exists():
                        observe(path.read_text())
            else:
                desktop.save("agent-display-error.txt", str(exc))
        time.sleep(min(1, max(0, deadline - time.monotonic())))
