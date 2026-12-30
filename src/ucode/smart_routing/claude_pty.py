"""PTY wrapper that routes Claude Code's first prompt with ``/model <name>``.

Claude Code has no runtime control protocol, so a per-launch UserPromptSubmit
hook captures and blocks the first prompt. While the TUI is idle, this wrapper
types a direct model command, restores the user's persisted default model, and
replays the prompt. Claude Code keeps a blocked prompt in its input box, so every
write into the box first clears it. Terminal traffic is otherwise forwarded unchanged.
"""

from __future__ import annotations

import contextlib
import contextvars
import fcntl
import json
import math
import os
import pty
import re
import select
import signal
import socket
import struct
import termios
import threading
import time
import tty
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from ucode import metrics
from ucode.launcher import EndingSignal, end_child, hold_ending_signals
from ucode.smart_routing.claude_hooks import (
    HOLD_FAILED,
    HOLD_PENDING,
    held_prompt_digest,
    held_prompt_record,
)
from ucode.smart_routing.deadline import run_with_deadline
from ucode.smart_routing.v2 import ClaudeRoutingSetupError, format_routing_notice

MAX_MODEL_NAME_LEN = 200
CONFIRM_TIMEOUT_S = 3.0
SWITCH_TIMEOUT_S = 6.0
MODEL_PERSIST_TIMEOUT_S = 2.0
READY_QUIET_S = 0.75
SELECT_TIMEOUT_S = 0.2
PASTE_SUBMIT_DELAY_S = 0.3
FIRST_PROMPT_REPLY_MARGIN_S = 0.1
# Covers the hook CLI cold start (~1.4s measured) before it reports the submit.
SUBMIT_VERIFY_S = 4.0
MAX_SUBMIT_ATTEMPTS = 3
READY_TIMEOUT_S = 10.0
ESC_GAP_S = 0.3
# Ctrl-U: Claude Code deletes back to the start of the current screen line.
CLEAR_LINE = b"\x15"
# Claude Code reads 64 or more bytes that arrive together as a paste, which drops
# Ctrl-U and keeps Enter as text, so typed keys go out in smaller writes.
KEYSTROKE_CHUNK_BYTES = 16
KEYSTROKE_GAP_S = 0.02
# A stalled Claude reads the clear's unread tail and the next keys as one burst, so the
# next keys wait until Claude's output has been quiet this long after the clear.
CLEAR_SETTLE_S = 0.25
CLEAR_SETTLE_TIMEOUT_S = 1.0
DEFAULT_COLUMNS = 80
_MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9._:/\-\[\]]+$")
_ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
# Claude Code wraps each paste in this pair, with one 4 hex id per session, and escapes
# any copy inside it; its parser requires that id shape, so other markers are not its wrapper.
_PASTED_PROMPT_RE = re.compile(
    r'\s*<pasted_content id="(?P<id>[0-9a-f]{4})">\n?(?P<body>.*?)\n?'
    r'</pasted_content id="(?P=id)">\s*',
    re.DOTALL,
)


def strip_ansi(data: bytes) -> str:
    return _ANSI_RE.sub(b"", data).decode("utf-8", "replace")


def _squash(text: str) -> str:
    return "".join(text.split())


def _match_text(data: bytes) -> str:
    return _squash(strip_ansi(data))


def valid_model_name(name: object) -> bool:
    """Return whether *name* is safe to type as one slash-command argument."""
    return (
        isinstance(name, str)
        and 0 < len(name) <= MAX_MODEL_NAME_LEN
        and bool(_MODEL_NAME_RE.fullmatch(name))
    )


@dataclass(frozen=True)
class FirstPromptRoute:
    """The model switch and user-facing label for a first-prompt route."""

    model: str
    display_model: str
    rationale: str


class ConfirmationState:
    """Detect and accept Claude's optional cache-cost confirmation dialog."""

    PROMPT_MARKERS = ("Switch model?", "Yes, switch to", "No, go back")

    def __init__(self, window: int = 4096) -> None:
        self._buf = ""
        self._armed_until = 0.0
        self._window = window

    def arm(self, deadline: float) -> None:
        self._armed_until = deadline
        self._buf = ""

    def clear(self) -> None:
        self._armed_until = 0.0
        self._buf = ""

    def observe(self, chunk: bytes, now: float) -> bytes | None:
        if self._armed_until == 0.0:
            return None
        if now > self._armed_until:
            self.clear()
            return None
        self._buf = (self._buf + _match_text(chunk))[-self._window :]
        if all(_squash(marker) in self._buf for marker in self.PROMPT_MARKERS):
            self.clear()
            return b"\r"
        return None


class OutputMarkerDetector:
    """Latching ANSI-insensitive substring detector."""

    def __init__(self, markers: tuple[str, ...], window: int = 4096) -> None:
        self._markers = markers
        self._buf = ""
        self._window = window
        self.triggered = False

    def observe(self, chunk: bytes) -> bool:
        if self.triggered:
            return True
        self._buf = (self._buf + _match_text(chunk))[-self._window :]
        if any(_squash(marker) in self._buf for marker in self._markers):
            self.triggered = True
        return self.triggered


def terminal_columns(fd: int) -> int:
    """Return the terminal width of *fd*, or DEFAULT_COLUMNS when it is unknown."""
    try:
        packed = fcntl.ioctl(fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
    except OSError:
        return DEFAULT_COLUMNS
    columns = struct.unpack("HHHH", packed)[1]
    return columns or DEFAULT_COLUMNS


def clear_input_keys(text: str, columns: int) -> bytes:
    """Return enough Ctrl-U presses to empty Claude Code's input box holding *text*.

    Claude Code keeps a hook-blocked prompt in the input box. Each Ctrl-U deletes
    one screen line, and one more press joins each line break, so the count covers
    every wrapped line twice. Wide characters are counted as two columns. Extra
    presses on an empty box are no-ops.
    """
    width = max(columns - 4, 20)
    rows = sum(max(1, -(-(2 * len(line) + 2) // width)) for line in text.split("\n"))
    return CLEAR_LINE * (2 * rows + 1)


def model_switch_keys(model: str) -> bytes:
    """Return the keys of Claude Code's direct, persistent model command."""
    if not valid_model_name(model):
        raise ValueError(f"Unsafe Claude model name: {model!r}")
    return f"/model {model}\r".encode()


def unwrap_pasted_prompt(prompt: str) -> str:
    """Return the body of a prompt that is exactly one paste marker pair, else the prompt.

    Claude Code wraps the replay paste again, so a replayed wrapper would nest.
    """
    match = _PASTED_PROMPT_RE.fullmatch(prompt)
    if match is None or "<pasted_content" in match["body"] or "</pasted_content" in match["body"]:
        return prompt
    return match["body"]


def inject_prompt(master_fd: int, prompt: str, *, submit: bool = True) -> None:
    """Replay a captured prompt as one bracketed paste.

    The replay loop pastes with ``submit=False`` and sends Enter after
    PASTE_SUBMIT_DELAY_S: a CR bundled with the paste close can be absorbed.
    """
    clean = prompt.replace("\r\n", "\n").replace("\r", "\n")
    clean = clean.replace("\x00", "").replace("\x1b", "")
    suffix = b"\r" if submit else b""
    os.write(master_fd, b"\x1b[200~" + clean.encode() + b"\x1b[201~" + suffix)


def inject_note(out_fd: int, message: str) -> None:
    os.write(out_fd, ("\r\n\x1b[36m" + message + "\x1b[0m\r\n").encode())


def request_first_prompt_route(path: Path, payload: dict, *, timeout: float = 5.0) -> dict | None:
    """Send a UserPromptSubmit payload to the owning PTY wrapper."""
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None
    from ucode.smart_routing.prompt_route import CLAUDE_PROMPT_ROUTE_BUDGET_S

    timeout = min(timeout, CLAUDE_PROMPT_ROUTE_BUDGET_S)
    deadline = time.monotonic() + timeout
    request = {
        "method": "route_first_prompt",
        "prompt": prompt,
        "session_id": payload.get("session_id"),
        "deadline": deadline,
    }
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(timeout)
        with client:
            client.connect(str(path))
            client.settimeout(max(0, deadline - time.monotonic()))
            client.sendall((json.dumps(request) + "\n").encode())
            with client.makefile("rb") as stream:
                client.settimeout(max(0, deadline - time.monotonic()))
                raw = stream.readline()
        response = json.loads(raw) if raw else None
    except (OSError, ValueError):
        return None
    return response if isinstance(response, dict) else None


def first_prompt_hook_output(response: dict | None) -> dict | None:
    """Translate the wrapper response into Claude hook output."""
    if not isinstance(response, dict) or response.get("action") != "block":
        return None
    model = response.get("model")
    if not valid_model_name(model):
        return None
    assert isinstance(model, str)
    display_model = response.get("display_model", model)
    if not isinstance(display_model, str) or not display_model:
        display_model = model
    rationale = response.get("rationale")
    return {
        "decision": "block",
        "reason": format_routing_notice(
            display_model, rationale if isinstance(rationale, str) else None
        ),
    }


def _publish_hold_record(path: Path, text: str) -> None:
    from ucode.smart_routing.orchestrator import _write_private_text

    _write_private_text(held_prompt_record(path), text)


def _retire_hold(path: Path) -> None:
    # Both halves of the hold go together; a missing record never reads as a claim.
    path.unlink(missing_ok=True)
    held_prompt_record(path).unlink(missing_ok=True)


def serve_first_prompt_socket(
    path: Path,
    route_prompt: Callable[[str, str | None, float | None], FirstPromptRoute],
    on_blocked_prompt: Callable[[str, str], None],
    stop: threading.Event,
    *,
    on_submitted_prompt: Callable[[str], None] = lambda _prompt: None,
    ready: threading.Event | None = None,
    log: Callable[[str], None] = lambda _message: None,
) -> threading.Thread:
    """Serve the hook protocol, blocking exactly one non-command prompt."""

    def serve() -> None:
        attempted = False
        claimed = False
        server = None
        bound = False
        try:
            _retire_hold(path)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(str(path))
            bound = True
            os.chmod(path, 0o600)
            try:
                _publish_hold_record(path, HOLD_PENDING)
            except OSError as exc:
                log(f"[ERR] first-prompt pending record: {exc!r}")
            server.listen(4)
            server.settimeout(0.5)
        except OSError as exc:
            if server is not None:
                server.close()
            if bound:
                with contextlib.suppress(OSError):
                    _retire_hold(path)
            log(f"[ERR] first-prompt socket bind failed: {exc!r}")
            return
        if ready is not None:
            ready.set()
        log(f"[READY] first-prompt socket {path}")
        try:
            while not stop.is_set():
                try:
                    conn, _ = server.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with conn, conn.makefile("rwb") as stream:
                    response: dict = {"action": "allow"}
                    blocked: tuple[str, str] | None = None
                    submitted: str | None = None
                    try:
                        line = stream.readline()
                        if not line:
                            continue
                        request = json.loads(line)
                        prompt = request.get("prompt") if isinstance(request, dict) else None
                        is_route = (
                            isinstance(request, dict)
                            and request.get("method") == "route_first_prompt"
                        )
                        deadline = request.get("deadline") if is_route else None
                        valid_deadline = deadline is None or (
                            type(deadline) in (int, float) and math.isfinite(deadline)
                        )
                        expired = not valid_deadline or (
                            deadline is not None and time.monotonic() >= deadline
                        )
                        is_command = isinstance(prompt, str) and prompt.lstrip().startswith("/")
                        routable = (
                            isinstance(prompt, str) and bool(prompt.strip()) and not is_command
                        )
                        if is_route and routable and expired and not attempted:
                            attempted = True
                            _publish_hold_record(path, HOLD_FAILED)
                        if (
                            is_route
                            and not attempted
                            and not expired
                            and routable
                            and isinstance(prompt, str)
                        ):
                            attempted = True
                            try:
                                digest = held_prompt_digest(prompt)
                                try:
                                    _publish_hold_record(path, digest)
                                except OSError as exc:
                                    log(f"[ERR] first-prompt claim record: {exc!r}")
                                session_id = request.get("session_id")
                                cutoff = (
                                    deadline - FIRST_PROMPT_REPLY_MARGIN_S
                                    if deadline is not None
                                    else None
                                )
                                routed = run_with_deadline(
                                    partial(
                                        route_prompt,
                                        prompt,
                                        session_id if isinstance(session_id, str) else None,
                                        cutoff,
                                    ),
                                    cutoff,
                                    message="first-prompt routing timed out before the hook deadline",
                                    clock=time.monotonic,
                                )
                                if routed is not None and valid_model_name(routed.model):
                                    claimed = True
                                    response = {
                                        "action": "block",
                                        "model": routed.model,
                                        "rationale": routed.rationale,
                                        "display_model": routed.display_model,
                                    }
                                    blocked = (prompt, routed.model)
                            finally:
                                if not claimed:
                                    try:
                                        _publish_hold_record(path, HOLD_FAILED)
                                    except OSError:
                                        try:
                                            _retire_hold(path)
                                        finally:
                                            server.close()
                        elif (
                            is_route
                            and claimed
                            and not is_command
                            and isinstance(prompt, str)
                            and prompt.strip()
                        ):
                            # Replayed prompt was submitted; UserPromptSubmit hook fires again.
                            submitted = prompt
                            try:
                                _publish_hold_record(path, "")
                            except OSError:
                                # The replay is submitted; an unreleased digest must not keep claiming.
                                try:
                                    _retire_hold(path)
                                finally:
                                    server.close()
                    except Exception as exc:  # noqa: BLE001 - hooks must fail open
                        log(f"[ERR] first-prompt request: {exc!r}")
                    try:
                        stream.write((json.dumps(response) + "\n").encode())
                        stream.flush()
                    except OSError:
                        with contextlib.suppress(OSError):
                            stream.close()
                        break
                    if blocked is not None:
                        on_blocked_prompt(*blocked)
                    if submitted is not None:
                        on_submitted_prompt(submitted)
        finally:
            server.close()
            with contextlib.suppress(OSError):
                _retire_hold(path)

    # Run in the launch's context so a scoped selector (smart_routing.config.version_scope)
    # still reads on this thread after the launch consumed the environment's selector.
    thread = threading.Thread(
        target=contextvars.copy_context().run,
        args=(serve,),
        name="claude-first-prompt",
        daemon=True,
    )
    thread.start()
    return thread


class TerminalModeGuard:
    """Put stdin in raw mode for the PTY session and restore it on exit."""

    def __init__(self, fd: int = 0) -> None:
        self.fd = fd
        self._saved: list | None = None

    def __enter__(self) -> TerminalModeGuard:
        if os.isatty(self.fd):
            self._saved = termios.tcgetattr(self.fd)
            tty.setraw(self.fd)
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._saved is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self._saved)
            self._saved = None


def sync_winsize(master_fd: int, stdin_fd: int = 0) -> None:
    if not os.isatty(stdin_fd):
        return
    try:
        packed = fcntl.ioctl(stdin_fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0))
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ, packed)
    except OSError:
        pass


# How long ug waits on Claude's shutdown output: a process Claude started can keep the PTY
# writing after Claude is reaped, and a stalled stdout can block the copy outright.
RELAY_AFTER_CHILD_ENDED_S = 1.0


def _relay_until_closed(relay_fd: int, ended_child: threading.Event) -> None:
    """Copy Claude's output to ug's stdout until the PTY closes, or it goes quiet once
    ``ended_child`` is set, then close ``relay_fd``, a descriptor of the PTY only this owns."""
    try:
        while True:
            try:
                ready_fds, _, _ = select.select([relay_fd], [], [], SELECT_TIMEOUT_S)
            except InterruptedError:
                continue
            except (OSError, ValueError):
                return
            if not ready_fds:
                if ended_child.is_set():
                    return
                continue
            try:
                chunk = os.read(relay_fd, 8192)
            except OSError:
                return
            if not chunk:
                return
            with contextlib.suppress(OSError):
                os.write(1, chunk)
    finally:
        with contextlib.suppress(OSError):
            os.close(relay_fd)


def run_claude_pty(
    argv: list[str],
    *,
    route_prompt: Callable[[str, str | None, float | None], FirstPromptRoute],
    socket_path: Path,
    prepare_model_switch: Callable[[str], None] = lambda _model: None,
    model_switch_persisted: Callable[[], bool] = lambda: True,
    restore_model_setting: Callable[[], None] = lambda: None,
    log_path: Path | None = None,
) -> int:
    """Run Claude in a PTY, switch its model, and replay the first prompt."""

    def log(message: str) -> None:
        if log_path is None:
            return
        try:
            with open(log_path, "a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%H:%M:%S')} {message}\n")
        except OSError:
            pass

    debug = os.environ.get("UCODE_CLAUDE_PTY_DEBUG") == "1"
    confirm = ConfirmationState()
    stop = threading.Event()
    pending_lock = threading.Lock()
    pending: dict[str, tuple[str, str] | None] = {"value": None}
    # Set when the UserPromptSubmit hook fires after the claim, confirming submission.
    submitted_event = threading.Event()
    socket_ready = threading.Event()

    def on_blocked_prompt(prompt: str, model: str) -> None:
        with pending_lock:
            pending["value"] = (prompt, model)
        log(f"[ROUTE] first prompt -> {model!r}")

    def on_submitted_prompt(_prompt: str) -> None:
        submitted_event.set()

    server_thread = serve_first_prompt_socket(
        socket_path,
        route_prompt,
        on_blocked_prompt,
        stop,
        on_submitted_prompt=on_submitted_prompt,
        ready=socket_ready,
        log=log,
    )
    socket_deadline = time.monotonic() + 2.0
    while (
        not socket_ready.is_set()
        and server_thread.is_alive()
        and time.monotonic() < socket_deadline
    ):
        time.sleep(0.01)
    if not socket_ready.is_set():
        log("[ERR] first-prompt socket was not ready before Claude launch")
        stop.set()
        raise ClaudeRoutingSetupError(
            "Smart routing could not start its local prompt-routing socket"
        )

    previous_winch = signal.getsignal(signal.SIGWINCH)
    pid: int | None = None
    master_fd = -1

    def on_winch(_signum: int, _frame: object) -> None:
        sync_winsize(master_fd)

    metrics.agent_handoff()
    release = hold_ending_signals()
    try:
        pid, master_fd = pty.fork()
        if pid == 0:
            os.execvp(argv[0], argv)
            os._exit(127)
        release()
        with TerminalModeGuard(0):
            signal.signal(signal.SIGWINCH, on_winch)
            sync_winsize(master_fd)
            stdin_open = True
            last_output = 0.0
            phase = "waiting_prompt"
            routed_prompt = ""
            routed_model = ""
            switch_started = 0.0
            ready_capture = 0.0
            paste_deadline = 0.0
            verify_deadline = 0.0
            esc_deadline = 0.0
            submit_attempts = 0
            switch_complete: OutputMarkerDetector | None = None

            def forward_output(chunk: bytes) -> None:
                nonlocal last_output
                os.write(1, chunk)
                last_output = time.monotonic()
                if debug:
                    log(f"[OUT] {strip_ansi(chunk)[:400]!r}")
                keystroke = confirm.observe(chunk, last_output)
                if keystroke is not None:
                    os.write(master_fd, keystroke)
                if phase == "switching" and switch_complete is not None:
                    switch_complete.observe(chunk)

            def forward_output_until(deadline: float) -> bool:
                """Forward Claude's output until *deadline*; return False once Claude exits."""
                while (remaining := deadline - time.monotonic()) > 0:
                    try:
                        ready_fds, _, _ = select.select([master_fd], [], [], remaining)
                    except InterruptedError:
                        continue
                    if not ready_fds:
                        break
                    try:
                        chunk = os.read(master_fd, 8192)
                    except OSError:
                        return False
                    if not chunk:
                        return False
                    forward_output(chunk)
                return True

            def type_keys(keys: bytes) -> None:
                # Forwarding output between writes keeps Claude's redraws from stalling it,
                # which would merge the writes back into one paste.
                for start in range(0, len(keys), KEYSTROKE_CHUNK_BYTES):
                    os.write(master_fd, keys[start : start + KEYSTROKE_CHUNK_BYTES])
                    if not forward_output_until(time.monotonic() + KEYSTROKE_GAP_S):
                        return

            def clear_input() -> None:
                # The box can still hold the blocked prompt and an unrun /model command.
                type_keys(
                    clear_input_keys(
                        f"{routed_prompt}/model {routed_model}", terminal_columns(master_fd)
                    )
                )
                cleared = time.monotonic()
                settle_deadline = cleared + CLEAR_SETTLE_TIMEOUT_S
                while True:
                    quiet_at = min(max(cleared, last_output) + CLEAR_SETTLE_S, settle_deadline)
                    if quiet_at <= time.monotonic() or not forward_output_until(quiet_at):
                        return

            def paste_prompt() -> None:
                clear_input()
                replay = unwrap_pasted_prompt(routed_prompt)
                if replay != routed_prompt:
                    log("[PASTE] held prompt was one paste; replaying its body")
                inject_prompt(master_fd, replay, submit=False)

            while True:
                readable = [master_fd, 0] if stdin_open else [master_fd]
                try:
                    ready_fds, _, _ = select.select(readable, [], [], SELECT_TIMEOUT_S)
                except InterruptedError:
                    continue

                if 0 in ready_fds:
                    try:
                        data = os.read(0, 4096)
                    except OSError:
                        data = b""
                    if not data:
                        stdin_open = False
                    else:
                        os.write(master_fd, data)

                if master_fd in ready_fds:
                    try:
                        chunk = os.read(master_fd, 8192)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    forward_output(chunk)

                if phase == "waiting_prompt":
                    with pending_lock:
                        captured = pending["value"]
                    if captured is not None:
                        routed_prompt, routed_model = captured
                        phase = "waiting_to_switch"
                        ready_capture = time.monotonic()

                now = time.monotonic()
                idle = last_output > 0.0 and now - last_output >= READY_QUIET_S
                if phase == "waiting_to_switch" and idle:
                    prepare_model_switch(routed_model)
                    clear_input()
                    confirm.arm(time.monotonic() + CONFIRM_TIMEOUT_S)
                    switch_complete = OutputMarkerDetector(("Set model to", "Model set to"))
                    phase = "switching"
                    type_keys(model_switch_keys(routed_model))
                    switch_started = time.monotonic()
                    log(f"[SWITCH] /model {routed_model}")
                elif phase == "waiting_to_switch" and now - ready_capture >= READY_TIMEOUT_S:
                    # Output never went quiet; skip the switch and submit on the default model.
                    inject_note(
                        1,
                        "Smart Routing could not find a quiet window to switch models; "
                        "submitting your prompt on the default model.",
                    )
                    paste_prompt()
                    paste_deadline = time.monotonic() + PASTE_SUBMIT_DELAY_S
                    phase = "pasting"
                    log("[WARN] waiting_to_switch timed out; skipping /model, pasting prompt")
                elif (
                    phase == "switching"
                    and switch_complete is not None
                    and switch_complete.triggered
                ):
                    phase = "waiting_persist"
                    switch_started = now
                elif phase == "switching" and now - switch_started >= SWITCH_TIMEOUT_S:
                    # ESC cancels the /model command; gap prevents ESC+\x1b[200~ being an Alt-seq.
                    os.write(master_fd, b"\x1b")
                    restore_model_setting()
                    inject_note(
                        1,
                        "Smart Routing could not confirm the model switch; "
                        "submitting your prompt on the default model.",
                    )
                    esc_deadline = now + ESC_GAP_S
                    phase = "esc_gap"
                    log(f"[ERR] direct model switch timed out for {routed_model!r}")
                elif phase == "esc_gap" and now >= esc_deadline:
                    paste_prompt()
                    paste_deadline = time.monotonic() + PASTE_SUBMIT_DELAY_S
                    phase = "pasting"
                elif phase == "waiting_persist" and model_switch_persisted():
                    restore_model_setting()
                    paste_prompt()
                    paste_deadline = time.monotonic() + PASTE_SUBMIT_DELAY_S
                    phase = "pasting"
                    log("[PASTE] first prompt pasted; waiting for submit delay")
                elif phase == "waiting_persist" and now - switch_started >= MODEL_PERSIST_TIMEOUT_S:
                    # Fail-open: don't kill claude; submit on whatever model is active.
                    restore_model_setting()
                    inject_note(
                        1,
                        "Smart Routing could not confirm the default model was preserved. "
                        "Check /model if needed.",
                    )
                    paste_prompt()
                    paste_deadline = time.monotonic() + PASTE_SUBMIT_DELAY_S
                    phase = "pasting"
                    log("[ERR] routed model was not persisted before timeout; submitting anyway")
                elif phase == "pasting" and now >= paste_deadline:
                    os.write(master_fd, b"\r")
                    verify_deadline = now + SUBMIT_VERIFY_S
                    submit_attempts = 1
                    phase = "verifying"
                    log("[SUBMIT] Enter sent; verifying submission")
                elif phase == "verifying":
                    if submitted_event.is_set():
                        phase = "done"
                        log("[DONE] first prompt confirmed submitted")
                    elif now >= verify_deadline:
                        if submit_attempts >= MAX_SUBMIT_ATTEMPTS:
                            inject_note(
                                1,
                                "Smart Routing could not confirm your prompt was submitted. "
                                "Check that it was sent.",
                            )
                            phase = "done"
                            log("[WARN] prompt submit unconfirmed after max attempts")
                        else:
                            os.write(master_fd, b"\r")
                            submit_attempts += 1
                            verify_deadline = now + SUBMIT_VERIFY_S
                            log(f"[RETRY] resending Enter (attempt {submit_attempts})")
    except EndingSignal as ended:
        if pid is not None:
            # Claude's shutdown output, such as its terminal restore and resume hint, still
            # reaches the user while ug waits for it.
            ended_child = threading.Event()
            relay = threading.Thread(
                target=_relay_until_closed, args=(os.dup(master_fd), ended_child), daemon=True
            )
            relay.start()
            try:
                end_child(pid, ended)
            finally:
                ended_child.set()
                # Bounded, so the private settings are still deleted; a relay still copying
                # then ends with ug.
                relay.join(timeout=RELAY_AFTER_CHILD_ENDED_S)
        raise
    finally:
        signal.signal(signal.SIGWINCH, previous_winch)
        stop.set()
        with contextlib.suppress(OSError):
            os.close(master_fd)
        socket_path.unlink(missing_ok=True)
        release()

    _waited_pid, status = os.waitpid(pid, 0)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return 1
