"""A real PTY and terminal screen for driving installed interactive agents.

The screen implements terminal device replies; it never substitutes an agent,
gateway, application function, configuration file, or model response.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import PurePath

import pyte
from pyte.screens import wcwidth  # wcwidth is only a pyte dependency

from .agents import antigravity
from .evidence import (
    FileTask,
    agent_sessions,
    assert_no_terminal_api_error,
    fresh_id,
    read_jsonl,
)

SELECTED = "[›❯>\ufffd]"


def claude_workspace_trust_dialog_shown(screen: str, cwd: PurePath) -> bool:
    """Match the disposable project's full path even when the terminal wraps it."""
    # Claude Code 2.1.353 renamed the header from "Accessing workspace:" to
    # "Trust this folder?" (same options and default). Requiring "No, exit"
    # keeps Codex's own "Trust this folder? ..." dialog from matching.
    return (
        ("Accessing workspace:" in screen or "Trust this folder?" in screen)
        and "No, exit" in screen
        and "".join(str(cwd).split()) in "".join(screen.split())
    )


def codex_trust_dialog_shown(screen: str, cwd: PurePath) -> bool:
    """Whether Codex 0.156+ is asking to trust exactly the test project, with Trust selected."""
    return (
        bool(re.search(r"(?m)^\s*Folder access\s*$", screen))
        and bool(re.search(rf"(?m)^\s*{re.escape(str(cwd))}\s*$", screen))
        # Windows ConPTY captures the selection marker as U+FFFD.
        and bool(re.search(rf"(?m)^\s*{SELECTED}\s*1[.)]\s+Trust and continue\s*$", screen))
    )


def codex_session_footer_shown(screen: str, cwd: PurePath) -> bool:
    """Whether Codex's prompt has its model/directory footer, which its startup draft lacks."""
    return bool(
        re.search(
            r"(?m)^[ \t]*[›❯>][ \t]+(?!\d+[.)])\S[^\n]*\n"
            # Keep the footer nearby without depending on terminal border style or width.
            r"(?:[ \t\u2500-\u257f=+|_-]*\n){0,6}"
            rf"[ \t]*\S[^\n]* · (?:[^\n]*[/\\])?{re.escape(cwd.name)}(?: · [^\n]*)?"
            # Codex 0.156 appends a warning badge after the directory.
            r"(?:[ \t]+⚠[ \t]+\d+ warnings? · f2 to view)?$",
            screen,
        )
    )


def _normalize_smart_router_env_guard(command: str) -> str:
    whitespace_guard = (
        "if ([string]::IsNullOrWhiteSpace($env:UCODE_SMART_ROUTER_PYTHON) -or "
        "[string]::IsNullOrWhiteSpace($env:UCODE_SESSION_ENV_FILE)) "
    )
    if command.startswith(whitespace_guard):
        command = (
            "if (-not $env:UCODE_SMART_ROUTER_PYTHON -or -not $env:UCODE_SESSION_ENV_FILE) "
            + command.removeprefix(whitespace_guard)
        )
    return re.sub(
        r"""^(if \(-not \$env:UCODE_SMART_ROUTER_PYTHON -or -not \$env:UCODE_SESSION_ENV_FILE\) \{ )(?:Write-Output )?(?:"[A-Z_]+"|'[A-Z_]+')(; exit 2 \}; | \} else \{ )""",
        r'\1Write-Output "ENV_UNSET"\2',
        command,
        count=1,
    )


def codex_command_approval_pending(screen: str, expected_command: str | tuple[str, ...]) -> bool:
    prompt = "Would you like to run the following command?"
    if prompt not in screen:
        return False
    dialog = screen.rsplit(prompt, 1)[1]
    if "Press enter to confirm or esc to cancel" not in dialog:
        return False
    command = re.search(
        r"(?ms)^[ \t]*\$ (.*?)\n[ \t]*[›❯>\ufffd][ \t]*1\. Yes, proceed \(y\)[ \t]*$",
        dialog,
    )
    expected_commands = (
        (expected_command,) if isinstance(expected_command, str) else expected_command
    )
    rendered_command = (
        " ".join(line.strip() for line in command.group(1).splitlines()).strip()
        if command
        else None
    )
    assert (
        re.search(r"(?m)^[ \t]*Environment: local[ \t]*$", dialog) is not None
        and command is not None
        and _normalize_smart_router_env_guard(rendered_command)
        in tuple(_normalize_smart_router_env_guard(expected) for expected in expected_commands)
    ), "Codex requested an unexpected command approval:\n" + dialog
    return True


def _claude_background_task_menu(text):
    return re.search(
        r"(?ms)^[ \t]*Background[ \t]*\n(.*?)"
        # 2.1.341 lowercases the key names in both footers.
        r"^[ \t]*↑/↓ to (?:select|navigate) · [Ee]nter to view · [Ee]sc to close[ \t]*\s*\Z",
        text,
    )


def _claude_background_task_detail(text):
    # With a single task, /tasks opens that task's detail panel instead of the list.
    return re.search(
        r"(?ms)^[ \t]*[^\s\n][^\n]* › [^\n]+\n[ \t]*(\S[^\n]*?)[ \t]*\n.*"
        r"^[ \t]*← to go back · [Ee]sc/[Ee]nter/[Ss]pace to close.*\Z",
        text,
    )


def _claude_background_tasks_complete(text):
    if re.search(r"(?m)^\s*No tasks currently running\s*$", text):
        return True
    detail = _claude_background_task_detail(text)
    if detail is not None:
        return re.match(r"✔ Completed\b", detail[1]) is not None
    menu = _claude_background_task_menu(text)
    if menu is None:
        return False
    rows = [line.strip() for line in menu[1].splitlines() if line.strip()]
    # 2.1.322 adds a collapsed history heading after the current task rows.
    # Newer versions omit the Completed count; every current row must still be done.
    if rows and re.fullmatch(r"Earlier in this session \([0-9]+\)", rows[-1]):
        rows.pop()
    if not rows:
        return False
    completed = re.fullmatch(r"Completed(?: \(([1-9][0-9]*)\))?", rows[0])
    return (
        completed is not None
        and len(rows) > 1
        and (completed[1] is None or len(rows) - 1 == int(completed[1]))
        and all(re.fullmatch(r"(?:❯\s*)?✔\s+.+\s+done\s+·\s+.+", row) for row in rows[1:])
    )


class TerminalScreen(pyte.Screen):
    def __init__(self, columns, lines, send):
        super().__init__(columns, lines)
        self.send = send

    def write_process_input(self, data):
        # Real TUIs query cursor position/device attributes during startup.
        # pyte replies according to the terminal state it has actually rendered.
        self.send(data)

    def report_device_status(self, mode, private=False, **kwargs):
        # Copilot sends the private form (`CSI ? 6 n`), which pyte's Stream passes as `private=True`
        # but Screen.report_device_status does not accept.
        super().report_device_status(mode, **kwargs)

    @property
    def display(self):
        # pyte's own display indexes char[0], which raises on the empty cell a stray zero-width
        # character can leave behind; render that cell as a space instead.
        def render(line):
            skip_stub = False
            for x in range(self.columns):
                if skip_stub:
                    skip_stub = False
                    continue
                char = line[x].data or " "
                skip_stub = wcwidth(char[0]) == 2
                yield char

        return ["".join(render(self.buffer[y])) for y in range(self.lines)]


class PosixPty:
    """pexpect-backed PTY; `read` returns None on timeout and raises EOFError at end."""

    def __init__(self, command, cwd, env, dimensions):
        import pexpect

        self._pexpect = pexpect
        self.child = pexpect.spawn(
            command[0],
            command[1:],
            cwd=cwd,
            env=env,
            encoding="utf-8",
            codec_errors="replace",
            dimensions=dimensions,
            timeout=120,
        )

    def read(self, timeout):
        try:
            return self.child.read_nonblocking(size=65536, timeout=timeout)
        except self._pexpect.TIMEOUT:
            return None
        except self._pexpect.EOF:
            raise EOFError from None

    def send(self, keys):
        self.child.send(keys)

    def kill(self):
        # pexpect creates a new session with a controlling terminal. Clean up
        # its process group even if the ug leader exited before its children.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.child.pid, signal.SIGTERM)
        # close() gives up if the child outlives its kill delay; the SIGKILL below still kills it.
        with contextlib.suppress(self._pexpect.ExceptionPexpect):
            self.child.close(force=True)
        with contextlib.suppress(ProcessLookupError):
            os.killpg(self.child.pid, signal.SIGKILL)

    def close(self):
        self.child.close(force=False)

    @property
    def exitstatus(self):
        return self.child.exitstatus

    @property
    def signalstatus(self):
        return self.child.signalstatus


class ConPty:
    """pywinpty (ConPTY) backend; a daemon thread feeds the blocking `read` into a queue."""

    def __init__(self, command, cwd, env, dimensions):
        import winpty  # ty: ignore[unresolved-import]

        # ConPTY launches executables only; batch wrappers need cmd.exe.
        argv = [shutil.which(command[0]) or command[0], *command[1:]]
        if argv[0].lower().endswith((".cmd", ".bat")):
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/c", *argv]
        self.child = winpty.PtyProcess.spawn(argv, cwd=cwd, env=env, dimensions=dimensions)
        self._chunks = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            while chunk := self.child.read(65536):
                self._chunks.put(chunk)
        except Exception:  # noqa: BLE001 - EOFError or a closed pty both mean the stream ended
            pass
        self._chunks.put(None)

    def read(self, timeout):
        try:
            chunk = self._chunks.get(timeout=timeout)
        except queue.Empty:
            return None
        if chunk is None:
            self._chunks.put(None)
            raise EOFError
        return chunk

    def send(self, keys):
        self.child.write(keys)

    def kill(self):
        # terminate() ends only the leader; taskkill /T takes its descendants too.
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(self.child.pid)],
            capture_output=True,
            check=False,
        )
        with contextlib.suppress(Exception):
            self.child.terminate(force=True)

    def close(self):
        with contextlib.suppress(Exception):
            self.child.wait()

    @property
    def exitstatus(self):
        return self.child.exitstatus

    signalstatus = None


def spawn_pty(command, cwd, env, dimensions):
    backend = ConPty if os.name == "nt" else PosixPty
    return backend(command, cwd, env, dimensions)


class TerminalProcess:
    def __init__(self, session, agent, command, name):
        self.session = session
        self.agent = agent
        self.name = name
        self.command = command
        self.proxy_diagnostics = session.home / f"proxy-{fresh_id()}.log"
        # Background proxy output can overwrite the native agent's prompt and footer.
        env = {
            **session.env,
            "TERM": "xterm-256color",
            "UCODE_RELAYED_PROXY_DIAGNOSTICS_FILE": str(self.proxy_diagnostics),
        }
        if agent == "codex":
            # Seed the sandbox choice so the Codex TUI skips its arrow-key picker.
            session.choose_codex_windows_sandbox()
        self.child = spawn_pty(self.command, str(session.cwd), env, (60, 140))
        self.screen = TerminalScreen(140, 60, self.child.send)
        self.stream = pyte.Stream(self.screen)
        self.output = []
        self.actions = []
        self.ended = False
        self.approving = False

    @property
    def visible(self):
        return "\n".join(line.rstrip() for line in self.screen.display)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.child.kill()
        if self.agent == "antigravity":
            # Optional evidence must not replace the test's original failure.
            with contextlib.suppress(OSError):
                antigravity.requested_urls(self.session)
        routing_log = (
            self.session.home
            / ".ucode"
            / ("claude-v2-pty.log" if self.agent == "claude" else "codex-v2-interposer.log")
        )
        route_validations = []
        # A spawn the price gate declined leaves only its "(declined)" pick here; keep the
        # picked model so a CI failure shows what the gate compared against the session.
        routing_decisions = []
        validation_dir = self.session.home / ".ucode/smart-router/sessions"
        for path in sorted(validation_dir.glob("*.jsonl")):
            try:
                records = read_jsonl(path)
            except (OSError, ValueError) as error:
                route_validations.append({"read_error": type(error).__name__})
                continue
            for record in records:
                if record.get("type") == "decision":
                    routing_decisions.append(
                        {
                            key: record[key]
                            for key in (
                                "decision_id",
                                "at",
                                "harness",
                                "kind",
                                "tool_use_id",
                                "selected_model",
                                "requested_model",
                                "unselected",
                                "router_name",
                                "routing_ms",
                            )
                            if key in record
                        }
                        | {
                            # Redact first: a credential cut at the limit escapes exact-match redaction.
                            "rationale": self.session.redact(str(record.get("rationale") or ""))[
                                :200
                            ]
                        }
                    )
                elif record.get("type") == "route_validation":
                    route_validations.append(
                        {
                            key: record[key]
                            for key in (
                                "validation_id",
                                "at",
                                "harness",
                                "validation_failed",
                                "validation_failure_reason",
                                "validation_diagnostics",
                                "validation_ms",
                            )
                            if key in record
                        }
                    )
        mcp_diagnostics = []
        mcp_root = self.session.home / ".ucode/mcp-proxy"
        paths = [
            *mcp_root.glob("*/backend.log"),
            *mcp_root.glob("*/transport.log"),
            *mcp_root.glob("*/transport.log.1"),
        ]
        for path in sorted(paths):
            try:
                lines = self.session.redact(path.read_text(encoding="utf-8", errors="replace"))
            except OSError as error:
                mcp_diagnostics.append(
                    {
                        "backend": path.parent.name,
                        "file": path.name,
                        "read_error": type(error).__name__,
                    }
                )
                continue
            events = []
            for line in lines.splitlines():
                if not line.startswith("mcp-diagnostic "):
                    continue
                try:
                    record = json.loads(line.removeprefix("mcp-diagnostic "))
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict):
                    events.append(
                        {
                            key: record[key]
                            for key in (
                                "timestamp_ms",
                                "session_id",
                                "event",
                                "request_id",
                                "method",
                                "phase",
                                "elapsed_ms",
                                "status",
                                "error_type",
                                "dropped_count",
                            )
                            if key in record
                        }
                    )
            mcp_diagnostics.append(
                {"backend": path.parent.name, "file": path.name, "events": events}
            )
        self.session.record(
            f"{self.name}.json",
            {
                "argv": self.command,
                "terminal": {"rows": 60, "columns": 140, "term": "xterm-256color"},
                "actions": self.actions,
                "transcript": "".join(self.output),
                "screen": self.visible,
                "exitstatus": self.child.exitstatus,
                "signalstatus": self.child.signalstatus,
                "normal_exit_observed": self.ended and self.child.exitstatus == 0,
                "routing_log": routing_log.read_text() if routing_log.is_file() else None,
                "route_validations": route_validations,
                "routing_decisions": routing_decisions,
                "mcp_transport_diagnostics": mcp_diagnostics,
                "proxy_diagnostics": self.proxy_diagnostics.read_text(encoding="utf-8")
                if self.proxy_diagnostics.is_file()
                else None,
                "agent_sessions": agent_sessions(self.session, self.agent)
                if self.agent in ("claude", "codex", "copilot")
                else {},
            },
        )

    def read(self):
        try:
            chunk = self.child.read(timeout=0.2)
        except EOFError:
            self.ended = True
            return
        if chunk is None:
            return
        self.output.append(chunk)
        self.stream.feed(chunk)

    def send(self, keys, reason):
        self.actions.append({"reason": reason, "keys": keys, "screen_before": self.visible})
        self.child.send(keys)

    def wait_for(self, predicate, description, timeout=30, stable_for=0.3):
        deadline = time.monotonic() + timeout
        since = None
        while time.monotonic() < deadline:
            self.read()
            if predicate(self.visible):
                # If the process has also finished (e.g. `ug configure` exits
                # right after the final pick), the screen is final and stable —
                # accept it instead of racing the exit.
                if self.ended:
                    return
                since = since or time.monotonic()
                if time.monotonic() - since >= stable_for:
                    return
            else:
                assert not self.ended, (
                    f"TUI exited while waiting for {description}:\n{self.visible}"
                )
                since = None
        raise AssertionError(f"TUI did not show {description} within {timeout}s:\n{self.visible}")

    def selected_line(self, *, after=None):
        # Prior submitted prompts also begin with ❯. Once a menu is open, only
        # its rows can identify the current selection.
        text = self.visible if after is None else self.visible.rpartition(after)[2]
        return next(
            (line.strip() for line in text.splitlines() if re.match(rf"^\s*{SELECTED}", line)),
            "",
        )

    def choose_catalog_label(self, prompt, label):
        """Choose the row for a catalog label; native pickers may reformat its separators."""

        def key(text):
            return re.sub(r"[\s_-]+", " ", text.lower()).strip()

        # "." stays significant and bounds the match, so GPT-5 never selects a GPT-5.1 row.
        row = re.compile(rf"(?<![\w.]){re.escape(key(label))}(?![\w.])")
        self.choose(prompt, label, match=lambda line: row.search(key(line)) is not None)

    def choose(self, prompt, label, match=None):
        """Navigate the visible menu with arrow keys; never write its saved state.

        `match(selected_line)` replaces the default `label in selected_line` check.
        """
        match = match or (lambda line: label in line)
        self.wait_for(
            lambda text: prompt in text and self.selected_line(after=prompt), prompt, timeout=120
        )
        visited = set()
        for _ in range(100):
            current = self.selected_line(after=prompt)
            if match(current):
                self.send("\r", f"choose {label}")
                self.wait_for(
                    lambda text, before=current: (
                        prompt not in text or self.selected_line(after=prompt) != before
                    ),
                    f"confirmation of {label}",
                )
                return
            assert current not in visited, f"Menu does not offer {label}:\n{self.visible}"
            visited.add(current)
            self.send("\x1b[B", f"move towards {label}")
            self.wait_for(
                lambda text, before=current: self.selected_line(after=prompt) != before,
                "next menu option",
            )
        raise AssertionError(f"Could not select {label}")

    def submit(self, text):
        self.send(text, "type text before pressing Enter")
        compact = "".join(text.split())
        self.wait_for(
            lambda screen: compact in "".join(screen.split()), "typed input", stable_for=0.5
        )
        self.send("\r", "press Enter after the input has rendered")

    def finish(self, timeout=120):
        deadline = time.monotonic() + timeout
        while not self.ended and time.monotonic() < deadline:
            self.read()
        assert self.ended, f"Process did not exit within {timeout}s:\n{self.visible}"
        self.child.close()
        assert self.child.exitstatus == 0, (
            f"exit={self.child.exitstatus}, signal={self.child.signalstatus}:\n{self.visible}"
        )


class ConfigureTerminal(TerminalProcess):
    def select_agent(self, display):
        prompt = "Select coding agents to configure:"
        self.wait_for(lambda text: prompt in text and self.selected_line(), prompt, timeout=120)
        visited = set()
        selected = False
        while True:
            current = self.selected_line()
            # Retain legacy marker support for runs against older pinned ug releases.
            match = re.search(r"[›❯>]\s*(\[✓\]|\[ \]|☑|✗|●|○)\s*(.+)", current)
            assert match, f"Unrecognized agent checkbox: {current}"
            checked, name = match.groups()
            if name in visited:
                break
            visited.add(name)
            wanted = name.strip() == display
            selected = selected or wanted
            if (checked in {"[✓]", "☑", "●"}) != wanted:
                self.send(" ", f"{'select' if wanted else 'deselect'} {name}")
                self.wait_for(
                    lambda text, before=current: self.selected_line() != before, "checkbox change"
                )
            current = self.selected_line()
            self.send("\x1b[B", "next agent checkbox")
            self.wait_for(lambda text, before=current: self.selected_line() != before, "next agent")
        assert selected, f"{display} was not available in the real agent picker"
        self.send("\r", f"configure only {display}")


class AgentTerminal(TerminalProcess):
    def boot(self, timeout=120):
        """Handle only recognized visible onboarding; unknown screens fail."""
        handled = set()
        answered = {}
        ready_since = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.read()
            assert not self.ended, f"TUI exited before its prompt:\n{self.visible}"
            text = self.visible
            if self.agent == "antigravity":
                # Antigravity redraws without clearing finished onboarding screens, so their text
                # can linger; its gateway banner and idle prompt hint mean the prompt is ready.
                if "Enterprise Gateway" in text and "? for shortcuts" in text:
                    ready_since = ready_since or time.monotonic()
                    if time.monotonic() - ready_since >= 1:
                        self.actions.append({"reason": "prompt-ready", "screen": text})
                        return
                    continue
                ready_since = None
            if self.agent != "antigravity" and claude_workspace_trust_dialog_shown(
                text, self.session.cwd
            ):
                ready_since = None
                self.choose(
                    "Accessing workspace:"
                    if "Accessing workspace:" in text
                    else "Trust this folder?",
                    "Yes, I trust this folder",
                )
                continue
            if "Hooks need review" in text:
                ready_since = None
                self.choose("Hooks need review", "Trust all and continue")
                continue
            if (
                "Update available" in text
                and ("Press enter to continue" in text or "enter continue" in text)
                and "update-notice" not in handled
            ):
                ready_since = None
                self.send("\x1b[B", "move selection off Update now to Skip")
                self.send("\r", "continue with Skip selected")
                handled.add("update-notice")
                continue
            # These are interactions with ordinary UI choices, not pre-written
            # onboarding state. Only the test's disposable project is trusted.
            dialogs = [
                (
                    "external-imports",
                    "Allow external CLAUDE.md file imports?" in text
                    and "No, disable external imports" in text
                    and "Yes, allow external imports" in text,
                    "\r",
                ),
                (
                    "theme",
                    "Choose the text style" in text and "Dark mode" in text,
                    "\r",
                ),
                (
                    "security-notes",
                    "Security notes" in text and "Enter to continue" in text,
                    "\r",
                ),
                (
                    "antigravity-color-scheme",
                    self.agent == "antigravity"
                    and "Choose your color scheme:" in text
                    and "[Next]" in text,
                    "\r",
                ),
                (
                    "antigravity-trust-folder",
                    self.agent == "antigravity"
                    and "Do you trust the contents of this project?" in text
                    and self.session.cwd.name in text
                    and bool(re.search(r">\s*Yes, I trust this folder", text)),
                    "\r",
                ),
                (
                    "antigravity-terms",
                    self.agent == "antigravity"
                    and "Terms of Service & Data Use" in text
                    and bool(re.search(r">\s*Done", text)),
                    "\r",
                ),
                (
                    "trust-folder",
                    self.session.cwd.name in text
                    and bool(re.search(r"1[.)]\s+Yes, I trust (?:this|the) folder", text)),
                    "\r",
                ),
                (
                    "copilot-folder-trust",
                    self.agent == "copilot"
                    and "Confirm folder trust" in text
                    and self.session.cwd.name in text
                    and bool(re.search(r"❯\s*1[.)]\s+Yes\b", text)),
                    "\r",
                ),
                (
                    "trust-directory",
                    self.agent == "codex" and codex_trust_dialog_shown(text, self.session.cwd),
                    "\r",
                ),
            ]
            matched = False
            for label, shown, keys in dialogs:
                if shown:
                    matched = True
                    # Startup can drop the first keypress; answer again if the dialog stays up.
                    if time.monotonic() - answered.get(label, float("-inf")) > 10:
                        self.send(keys, label)
                        answered[label] = time.monotonic()
                    break
            if matched:
                ready_since = None
                continue
            assert "Select login method:" not in text, (
                "Configured ug launched Claude's account-login flow instead of its gateway session:\n"
                + text
            )
            assert not (self.agent == "antigravity" and "accounts.google.com" in text), (
                "Configured ug launched Antigravity's Google sign-in instead of gateway mode:\n"
                + text
            )
            assert not ("Sign in with ChatGPT" in text and "Provide your own API key" in text), (
                "Configured ug launched Codex's account-login flow instead of its gateway session:\n"
                + text
            )
            # Codex's startup draft precedes hook review and lacks the model/directory footer.
            if self.agent == "codex" and not codex_session_footer_shown(text, self.session.cwd):
                ready_since = None
                continue
            title = {
                "claude": "Claude Code",
                "copilot": "Copilot v",
                # Antigravity's idle prompt shows its shortcut hint under the input box.
                "antigravity": "? for shortcuts",
            }.get(self.agent, "Codex")
            if (
                title in text
                and "Accessing workspace:" not in text
                and "Trust this folder?" not in text
                and "Confirm folder trust" not in text
                and "loading" not in text.lower()
                and not re.search(r"(?m)^\s*>\s+You are in\b", text)
                and re.search(r"(?m)^\s*[❯›>]\s*(?!\d+[.)])", text)
            ):
                ready_since = ready_since or time.monotonic()
                if time.monotonic() - ready_since >= 1:
                    self.actions.append({"reason": "prompt-ready", "screen": text})
                    return
            else:
                ready_since = None
        raise AssertionError(
            f"TUI did not reach a usable prompt within {timeout}s:\n{self.visible}"
        )

    def check_input_and_exit(self):
        marker = "ug-boot-" + fresh_id()
        self.send(marker, "type into the prompt without submitting a model request")
        self.wait_for(lambda text: marker in text, "typed text in the prompt")
        self.send("\x15", "Ctrl-U clears the prompt")
        self.wait_for(lambda text: marker not in text, "cleared prompt")
        self.exit_normally()

    def open_model_picker(self, *, model_visible=None):
        """Open Claude's real model picker, record it, then return to the prompt."""
        self.submit("/model")
        self.wait_for(
            lambda text: "Select model" in text and "Switch between Claude models." in text,
            "the model picker",
            timeout=60,
        )
        if model_visible is not None:
            self.wait_for(model_visible, "a discovered model in the picker", timeout=60)
        screen = self.visible
        self.actions.append({"reason": "model-picker-visible", "screen": screen})
        self.send("\x1b", "close the model picker")
        self.wait_for(
            lambda text: "Select model" not in text,
            "the prompt after closing the model picker",
        )
        return screen

    def open_codex_model_picker(self, *, model_visible):
        """Capture Codex's native numbered /model menu, then dismiss it with Escape."""
        assert self.agent == "codex", self.agent
        self.submit("/model")
        self.wait_for(
            lambda text: (
                "select model" in text.lower()
                and re.search(r"(?m)^[ \t]*(?:[❯›>][ \t]*)?\d+[.)][ \t]+\S", text)
            ),
            "Codex's numbered model picker",
            timeout=60,
        )
        self.wait_for(model_visible, "all scoped models in Codex's picker", timeout=60)
        screen = self.visible
        self.actions.append({"reason": "codex-model-picker-visible", "screen": screen})
        self.send("\x1b", "close Codex's model picker without changing its default")
        self.wait_for(
            lambda text: (
                "select model" not in text.lower()
                and re.search(r"(?m)^\s*[❯›>]\s*(?!\d+[.)])", text)
            ),
            "the Codex prompt after closing the model picker",
        )
        return screen

    def approve_windows_command(self, screen):
        """Approve a Codex-on-Windows command prompt once; return whether one is showing."""
        if "Would you like to run the following command?" not in screen:
            self.approving = False
            return False
        assert self.agent == "codex" and os.name == "nt", (
            "Agent requested an unrecognized command approval:\n" + screen
        )
        # Codex on Windows asks before every shell command. Approve so these tests
        # exercise ug instead of the model's choice of command; wait until the options render.
        if not self.approving and re.search(rf"(?m)^\s*{SELECTED}\s*1\.\s*Yes, proceed", screen):
            self.send("\r", "approve the Codex command prompt")
            self.approving = True
        return True

    def wait_for_task(self, task, timeout=180, *, completion=None, description=None):
        """Wait for task evidence while handling the usual permissions and API errors.

        A caller may supply a different evidence predicate for a specific journey;
        the default still requires and asserts the parent's completed answer.
        """
        permission_in_progress = False

        def completed(screen):
            nonlocal permission_in_progress
            assert_no_terminal_api_error(screen)
            if "Do you want to proceed?" in screen:
                if permission_in_progress:
                    return False
                # A routed Claude child may locate the fixture from the
                # disposable project root before reading it. Interact with
                # that real permission dialog, but never approve a broader or
                # mutating command just because a model requested it.
                project_root = re.escape(str(self.session.cwd.parent))
                filename = re.escape(task.filename)
                safe_find = re.search(
                    rf'(?m)^\s*find {project_root} -name ["\']{filename}["\'] 2>/dev/null\s*$',
                    screen,
                )
                first_yes = re.search(rf"(?m)^\s*{SELECTED}\s*1\.\s*Yes\s*$", screen)
                assert self.agent == "claude" and safe_find and first_yes, (
                    "Agent requested an unrecognized tool permission:\n" + screen
                )
                self.send("\r", f"allow read-only search for {task.filename}")
                permission_in_progress = True
                return False
            if self.approve_windows_command(screen):
                return False
            permission_in_progress = False
            if completion is not None:
                return completion()
            if task.completed(self.session, self.agent):
                return True
            # Other task kinds (subagent calculations, MCP fixtures) judge their own answers.
            wrong = (
                task.wrong_final_answer(self.session, self.agent)
                if isinstance(task, FileTask)
                else None
            )
            assert wrong is None, (
                f"The turn finished with {wrong!r}, not the file's value {task.value!r}."
            )
            return False

        self.wait_for(
            completed,
            description or "a completed assistant answer with the file's value",
            timeout=timeout,
        )
        if completion is None:
            task.assert_completed(self.session, self.agent)

    def wait_for_background_tasks(self, timeout=180):
        """Wait in Claude's native task view without stopping or detaching work."""
        assert self.agent == "claude", self.agent
        self.submit("/tasks")
        self.wait_for(
            _claude_background_tasks_complete,
            "Claude's task view reporting no running tasks",
            timeout=timeout,
        )
        self.send("\x1b", "close the completed background-task view")
        self.wait_for(
            lambda text: (
                "No tasks currently running" not in text
                and _claude_background_task_menu(text) is None
                and _claude_background_task_detail(text) is None
            ),
            "the prompt after closing the background-task view",
        )

    def exit_normally(self):
        self.submit("/exit")
        self.finish(timeout=30)
