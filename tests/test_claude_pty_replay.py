"""Focused tests for the PTY paste/submit and fail-open fixes in claude_pty.py.

These tests cover:
- Paste and Enter are separate writes with PASTE_SUBMIT_DELAY_S gap (Bug A fix).
- Enter is retried when no submission signal arrives (Bug B fix).
- Enter stops retrying once the submission signal fires (Bug B fix).
- Switch-timeout path submits the prompt (Bug C fix).
- Persist-timeout path does not SIGTERM and submits (Bug C fix).
- waiting_to_switch timeout submits without /model (Bug D fix).
- Every write into the input box first clears the blocked prompt that Claude Code
  keeps there, so /model runs as a command and the replay is not mangled (Bug E fix).
- A prompt that was one paste is replayed without Claude Code's paste markers, so it
  is not wrapped twice.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

if sys.platform != "win32":
    from ucode.smart_routing import claude_pty

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Claude PTY routing is POSIX-only")

# ---------------------------------------------------------------------------
# Helpers shared across tests
# ---------------------------------------------------------------------------


def _route_sonnet(
    _prompt: str, _session_id: str | None = None, _deadline: float | None = None
) -> claude_pty.FirstPromptRoute:
    return claude_pty.FirstPromptRoute(model="sonnet", display_model="sonnet", rationale="")


def _write_fake_claude(path: Path, body: str) -> None:
    """Write a fake-claude script with the standard prologue."""
    path.write_text(
        """\
import json
import os
import select as sel
import socket
import sys
import time
import tty
from pathlib import Path

socket_path = sys.argv[1]
capture_path = Path(sys.argv[2])

def send_hook(sock_path, prompt):
    c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    c.connect(sock_path)
    c.sendall((json.dumps({
        "method": "route_first_prompt",
        "prompt": prompt,
        "session_id": "s1",
    }) + "\\n").encode())
    resp = json.loads(c.makefile("rb").readline())
    c.close()
    return resp

def read_until(suffix):
    data = b""
    while not data.endswith(suffix):
        data += os.read(0, 1)
    return data

"""
        + body
    )


# ---------------------------------------------------------------------------
# Test A: Paste and Enter are separate writes with the configured delay
# ---------------------------------------------------------------------------


class TestPasteAndEnterSeparate:
    def test_paste_and_enter_have_a_measurable_gap(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.12)

        socket_path = tmp_path / "first.sock"
        capture = tmp_path / "capture.json"
        fake_claude = tmp_path / "fc.py"
        _write_fake_claude(
            fake_claude,
            """\
resp = send_hook(socket_path, "hello")
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

read_until(b"\\r")                        # /model command
os.write(1, b"Set model to sonnet\\n")    # confirm switch
sys.stdout.flush()

# Read paste payload (stops at paste-close, no trailing CR)
paste = read_until(b"\\x1b[201~")
t1 = time.monotonic()

# CR arrives separately after PASTE_SUBMIT_DELAY_S
enter = os.read(0, 1)
t2 = time.monotonic()

capture_path.write_text(json.dumps({
    "paste_ends_no_cr": not paste.endswith(b"\\r"),
    "enter_is_cr": enter == b"\\r",
    "gap_s": t2 - t1,
}))
""",
        )

        result = claude_pty.run_claude_pty(
            [sys.executable, str(fake_claude), str(socket_path), str(capture)],
            route_prompt=_route_sonnet,
            socket_path=socket_path,
        )

        assert result == 0
        data = json.loads(capture.read_text())
        assert data["paste_ends_no_cr"], "paste payload must not include a trailing CR"
        assert data["enter_is_cr"], "the separate byte must be CR"
        # Gap must be at least PASTE_SUBMIT_DELAY_S minus small scheduling slack.
        assert data["gap_s"] >= 0.10, f"gap {data['gap_s']:.3f}s is less than PASTE_SUBMIT_DELAY_S"


# ---------------------------------------------------------------------------
# Test B: Enter is retried when the submission signal never arrives
# ---------------------------------------------------------------------------


class TestEnterRetry:
    def test_enter_is_retried_when_no_submission_signal(self, tmp_path, monkeypatch):
        """Without a post-claim hook call the loop resends CR up to MAX_SUBMIT_ATTEMPTS."""
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)
        monkeypatch.setattr(claude_pty, "SUBMIT_VERIFY_S", 0.15)
        monkeypatch.setattr(claude_pty, "MAX_SUBMIT_ATTEMPTS", 3)

        socket_path = tmp_path / "first.sock"
        capture = tmp_path / "capture.json"
        fake_claude = tmp_path / "fc.py"
        _write_fake_claude(
            fake_claude,
            """\
resp = send_hook(socket_path, "hello")
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

read_until(b"\\r")                        # /model command
os.write(1, b"Set model to sonnet\\n")
sys.stdout.flush()

read_until(b"\\x1b[201~")                # paste payload

# Count CR bytes arriving over a generous window; no hook call so retries happen.
cr_count = 0
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline:
    r, _, _ = sel.select([0], [], [], 0.05)
    if r:
        b = os.read(0, 1)
        if b == b"\\r":
            cr_count += 1
            # Exit after collecting MAX_SUBMIT_ATTEMPTS worth of CRs.
            if cr_count >= 3:
                break

capture_path.write_text(json.dumps({"cr_count": cr_count}))
""",
        )

        result = claude_pty.run_claude_pty(
            [sys.executable, str(fake_claude), str(socket_path), str(capture)],
            route_prompt=_route_sonnet,
            socket_path=socket_path,
        )

        assert result == 0
        data = json.loads(capture.read_text())
        assert data["cr_count"] == 3, "expected the initial Enter plus two retries"

    def test_enter_stops_retrying_on_submission_signal(self, tmp_path, monkeypatch):
        """A post-claim hook call fires submitted_event and stops further CR retries."""
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)
        monkeypatch.setattr(claude_pty, "SUBMIT_VERIFY_S", 0.4)  # long window so retries are slow
        monkeypatch.setattr(claude_pty, "MAX_SUBMIT_ATTEMPTS", 5)

        socket_path = tmp_path / "first.sock"
        capture = tmp_path / "capture.json"
        fake_claude = tmp_path / "fc.py"
        _write_fake_claude(
            fake_claude,
            """\
resp = send_hook(socket_path, "hello")
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

read_until(b"\\r")                        # /model command
os.write(1, b"Set model to sonnet\\n")
sys.stdout.flush()

read_until(b"\\x1b[201~")                # paste payload

# Read exactly one CR (the initial Enter).
cr1 = os.read(0, 1)

# Immediately signal submission so no retries happen.
resp2 = send_hook(socket_path, "hello")

# Wait a moment; no more CRs should arrive with SUBMIT_VERIFY_S=0.4.
extra_cr = 0
deadline = time.monotonic() + 0.3
while time.monotonic() < deadline:
    r, _, _ = sel.select([0], [], [], 0.05)
    if r:
        b = os.read(0, 1)
        if b == b"\\r":
            extra_cr += 1

capture_path.write_text(json.dumps({
    "first_cr": cr1 == b"\\r",
    "second_action": resp2.get("action"),
    "extra_cr": extra_cr,
}))
""",
        )

        result = claude_pty.run_claude_pty(
            [sys.executable, str(fake_claude), str(socket_path), str(capture)],
            route_prompt=_route_sonnet,
            socket_path=socket_path,
        )

        assert result == 0
        data = json.loads(capture.read_text())
        assert data["first_cr"], "initial Enter must be CR"
        assert data["second_action"] == "allow", "post-claim hook must be allowed"
        assert data["extra_cr"] == 0, "no retry CRs expected after submission signal"


# ---------------------------------------------------------------------------
# Test C: Switch-timeout path submits the prompt (fail-open, Bug C)
# ---------------------------------------------------------------------------


class TestSwitchTimeoutFailOpen:
    def test_switch_timeout_sends_esc_then_pastes_and_submits(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "SWITCH_TIMEOUT_S", 0.25)
        monkeypatch.setattr(claude_pty, "ESC_GAP_S", 0.05)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)

        socket_path = tmp_path / "first.sock"
        capture = tmp_path / "capture.json"
        restore_called: list[bool] = []
        fake_claude = tmp_path / "fc.py"
        _write_fake_claude(
            fake_claude,
            """\
resp = send_hook(socket_path, "hello")
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

read_until(b"\\r")    # /model command — but we never confirm the switch

# After SWITCH_TIMEOUT_S: ESC is sent (to cancel /model), then paste, then CR.
esc_byte = os.read(0, 1)
paste = read_until(b"\\x1b[201~")
enter = os.read(0, 1)

capture_path.write_text(json.dumps({
    "esc_received": esc_byte == b"\\x1b",
    "paste_has_payload": b"\\x1b[200~" in paste,
    "enter_is_cr": enter == b"\\r",
}))
""",
        )

        result = claude_pty.run_claude_pty(
            [sys.executable, str(fake_claude), str(socket_path), str(capture)],
            route_prompt=_route_sonnet,
            socket_path=socket_path,
            restore_model_setting=lambda: restore_called.append(True),
        )

        assert result == 0
        assert len(restore_called) == 1, (
            "restore_model_setting must be called once on switch timeout"
        )
        data = json.loads(capture.read_text())
        assert data["esc_received"], "ESC must be sent to cancel /model"
        assert data["paste_has_payload"], "prompt must be pasted after switch timeout"
        assert data["enter_is_cr"], "CR (Enter) must follow the paste"


# ---------------------------------------------------------------------------
# Test D: Persist-timeout path does not SIGTERM and submits (Bug C)
# ---------------------------------------------------------------------------


class TestPersistTimeoutFailOpen:
    def test_persist_timeout_does_not_sigterm_and_submits(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "MODEL_PERSIST_TIMEOUT_S", 0.25)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)

        socket_path = tmp_path / "first.sock"
        capture = tmp_path / "capture.json"
        restore_called: list[bool] = []
        fake_claude = tmp_path / "fc.py"
        _write_fake_claude(
            fake_claude,
            """\
resp = send_hook(socket_path, "hello")
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

read_until(b"\\r")                        # /model command
os.write(1, b"Set model to sonnet\\n")    # switch confirmed
sys.stdout.flush()

# model_switch_persisted() always returns False in this test,
# so after MODEL_PERSIST_TIMEOUT_S the loop must paste without SIGTERMing us.
paste = read_until(b"\\x1b[201~")
enter = os.read(0, 1)

capture_path.write_text(json.dumps({
    "paste_received": b"\\x1b[200~" in paste,
    "enter_is_cr": enter == b"\\r",
}))
""",
        )

        result = claude_pty.run_claude_pty(
            [sys.executable, str(fake_claude), str(socket_path), str(capture)],
            route_prompt=_route_sonnet,
            socket_path=socket_path,
            model_switch_persisted=lambda: False,  # persist check always fails
            restore_model_setting=lambda: restore_called.append(True),
        )

        # SIGTERM would yield exit code 128+15=143; clean exit must be 0.
        assert result == 0, f"process should not be SIGTERMed; got exit code {result}"
        assert len(restore_called) == 1, (
            "restore_model_setting must be called once on persist timeout"
        )
        data = json.loads(capture.read_text())
        assert data["paste_received"], "prompt must be pasted after persist timeout"
        assert data["enter_is_cr"], "CR (Enter) must follow the paste"


# ---------------------------------------------------------------------------
# Test E: waiting_to_switch timeout submits without /model (Bug D)
# ---------------------------------------------------------------------------


class TestWaitingToSwitchTimeout:
    def test_ready_timeout_submits_without_model_switch(self, tmp_path, monkeypatch):
        # READY_QUIET_S >> READY_TIMEOUT_S so the quiet check never fires first.
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 100.0)
        monkeypatch.setattr(claude_pty, "READY_TIMEOUT_S", 0.3)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)

        socket_path = tmp_path / "first.sock"
        capture = tmp_path / "capture.json"
        fake_claude = tmp_path / "fc.py"
        _write_fake_claude(
            fake_claude,
            """\
resp = send_hook(socket_path, "hello")
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

# Read all bytes until paste-open, recording them as pre-paste content.
pre = b""
while True:
    b = os.read(0, 1)
    pre += b
    if pre.endswith(b"\\x1b[200~"):
        pre = pre[:-6]  # strip the paste-open itself
        break

# Read paste payload and Enter.
prompt_bytes = b""
while not prompt_bytes.endswith(b"\\x1b[201~"):
    prompt_bytes += os.read(0, 1)
enter = os.read(0, 1)

capture_path.write_text(json.dumps({
    "no_model_cmd_before_paste": b"/model" not in pre,
    "paste_received": True,
    "enter_is_cr": enter == b"\\r",
}))
""",
        )

        result = claude_pty.run_claude_pty(
            [sys.executable, str(fake_claude), str(socket_path), str(capture)],
            route_prompt=_route_sonnet,
            socket_path=socket_path,
        )

        assert result == 0
        data = json.loads(capture.read_text())
        assert data["no_model_cmd_before_paste"], (
            "no /model command should be sent when the quiet window times out"
        )
        assert data["paste_received"]
        assert data["enter_is_cr"]


# ---------------------------------------------------------------------------
# Test E: the blocked prompt left in Claude Code's input box is cleared (Bug E)
# ---------------------------------------------------------------------------

# A fake TUI with Claude Code 2.1.296's input-box behaviour: a hook-blocked prompt
# stays in the box, Ctrl-U deletes back to the start of the current line (or the
# line break before it), and CR submits the box contents. ESC does not clear the
# box, and ESC while a submitted prompt's UserPromptSubmit hook runs puts that
# prompt back in the box.
_INPUT_BOX_TUI = """\
blocked_prompt = "fix the parser\\nthen run the tests"
resp = send_hook(socket_path, blocked_prompt)
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

box = blocked_prompt
submitted = []
pasting = False
pending = b""
in_hook = None
while len(submitted) < EXPECTED_SUBMITS:
    pending += os.read(0, 1)
    if pending in (b"\\x1b", b"\\x1b[", b"\\x1b[2", b"\\x1b[20", b"\\x1b[200", b"\\x1b[201"):
        continue
    if pending == b"\\x1b[200~":
        pasting, pending = True, b""
        continue
    if pending == b"\\x1b[201~":
        pasting, pending = False, b""
        continue
    if pending.startswith(b"\\x1b"):
        pending = b""
        if in_hook is not None:  # ESC during the hook restores the typed prompt
            box, in_hook = in_hook, None
        continue
    char, pending = pending.decode(), b""
    if char == "\\r" and not pasting:
        submitted.append(box)
        if box.startswith("/model ") and CONFIRM_SWITCH:
            os.write(1, b"Set model to sonnet\\n")
        in_hook = None if box.startswith("/") else box
        box = ""
    elif char == "\\x15":
        if box.endswith("\\n"):
            box = box[:-1]
        else:
            box = box[: box.rfind("\\n") + 1]
    else:
        box += char

capture_path.write_text(json.dumps({"submitted": submitted}))
"""


def _run_input_box_tui(tmp_path: Path, *, confirm_switch: bool, expected_submits: int) -> list:
    socket_path = tmp_path / "first.sock"
    capture = tmp_path / "capture.json"
    fake_claude = tmp_path / "fc.py"
    _write_fake_claude(
        fake_claude,
        f"CONFIRM_SWITCH = {confirm_switch}\nEXPECTED_SUBMITS = {expected_submits}\n"
        + _INPUT_BOX_TUI,
    )
    result = claude_pty.run_claude_pty(
        [sys.executable, str(fake_claude), str(socket_path), str(capture)],
        route_prompt=_route_sonnet,
        socket_path=socket_path,
    )
    assert result == 0
    return json.loads(capture.read_text())["submitted"]


class TestClearInputKeys:
    def test_covers_each_line_and_line_break(self):
        # Claude Code 2.1.296 needs 2 * lines - 1 presses for a multi-line prompt.
        assert len(claude_pty.clear_input_keys("one\ntwo\nthree", 140)) >= 5

    def test_covers_soft_wrapped_lines(self):
        # A 343-character prompt in 140 columns needed 4 presses on Claude Code 2.1.296.
        prompt = "ROUTEME " + " ".join(f"word{i:03d}" for i in range(42))
        assert len(prompt) == 343
        assert len(claude_pty.clear_input_keys(prompt, 140)) >= 4


class TestBlockedPromptLeftInInputBox:
    def test_model_switch_runs_as_a_command_and_replay_is_exact(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)

        submitted = _run_input_box_tui(tmp_path, confirm_switch=True, expected_submits=2)

        assert submitted == ["/model sonnet", "fix the parser\nthen run the tests"]

    def test_switch_timeout_replay_is_not_mangled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "SWITCH_TIMEOUT_S", 0.25)
        monkeypatch.setattr(claude_pty, "ESC_GAP_S", 0.05)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)

        submitted = _run_input_box_tui(tmp_path, confirm_switch=False, expected_submits=2)

        assert submitted[-1] == "fix the parser\nthen run the tests"

    def test_ready_timeout_replay_is_not_duplicated(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 100.0)
        monkeypatch.setattr(claude_pty, "READY_TIMEOUT_S", 0.3)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)

        submitted = _run_input_box_tui(tmp_path, confirm_switch=False, expected_submits=1)

        assert submitted == ["fix the parser\nthen run the tests"]


# A fake TUI with Claude Code 2.1.325's burst handling: it reads 64 or more bytes that
# arrive together outside a bracketed paste as pasted text, so Ctrl-U and Enter in the
# burst do nothing. After its first Ctrl-U read it stops reading for STALL_S, like a
# garbage collection pause.
_BURST_AS_PASTE_TUI = """\
resp = send_hook(socket_path, BLOCKED_PROMPT)
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

box = BLOCKED_PROMPT
submitted = []
pasting = False
stalled = False
deadline = time.monotonic() + 10
while len(submitted) < 2 and time.monotonic() < deadline:
    if not sel.select([0], [], [], 0.1)[0]:
        continue
    data = os.read(0, 4096)
    if not stalled and data.startswith(b"\\x15"):
        stalled = True
        time.sleep(STALL_S)
    if not pasting and len(data) >= 64 and not data.startswith(b"\\x1b[200~"):
        box += "".join(char for char in data.decode() if char.isprintable())
        continue
    while data:
        if data.startswith((b"\\x1b[200~", b"\\x1b[201~")):
            pasting, data = data.startswith(b"\\x1b[200~"), data[6:]
            continue
        char, data = data[:1].decode(), data[1:]
        if char == "\\r" and not pasting:
            submitted.append(box)
            if box.startswith("/model "):
                os.write(1, b"Set model to sonnet\\n")
            box = ""
        elif char == "\\x15" and not pasting:
            box = box[:-1] if box.endswith("\\n") else box[: box.rfind("\\n") + 1]
        elif char.isprintable() or char == "\\n":
            box += char

capture_path.write_text(json.dumps({"submitted": submitted}))
"""


_LONG_PROMPT = "ROUTEME " + " ".join(f"word{i:03d}" for i in range(300))


def _submitted_to_burst_tui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stall_s: float
) -> list[str]:
    monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
    monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)
    monkeypatch.setattr(claude_pty, "SWITCH_TIMEOUT_S", 0.5)
    monkeypatch.setattr(claude_pty, "ESC_GAP_S", 0.05)
    assert len(claude_pty.clear_input_keys(_LONG_PROMPT, claude_pty.DEFAULT_COLUMNS)) > 64
    socket_path = tmp_path / "first.sock"
    capture = tmp_path / "capture.json"
    fake_claude = tmp_path / "fc.py"
    _write_fake_claude(
        fake_claude,
        f"BLOCKED_PROMPT = {_LONG_PROMPT!r}\nSTALL_S = {stall_s!r}\n" + _BURST_AS_PASTE_TUI,
    )

    result = claude_pty.run_claude_pty(
        [sys.executable, str(fake_claude), str(socket_path), str(capture)],
        route_prompt=_route_sonnet,
        socket_path=socket_path,
    )

    assert result == 0
    return json.loads(capture.read_text())["submitted"]


class TestLongBlockedPrompt:
    def test_clear_and_model_switch_are_typed_as_keys(self, tmp_path, monkeypatch):
        submitted = _submitted_to_burst_tui(tmp_path, monkeypatch, stall_s=0.0)

        assert submitted == ["/model sonnet", _LONG_PROMPT]

    def test_model_switch_waits_for_a_stalled_claude_to_read_the_clear(self, tmp_path, monkeypatch):
        # The stall outlasts typing the clear, so only the settle keeps /model out of the
        # clear's unread tail.
        monkeypatch.setattr(claude_pty, "CLEAR_SETTLE_S", 0.8)

        submitted = _submitted_to_burst_tui(tmp_path, monkeypatch, stall_s=0.4)

        assert submitted == ["/model sonnet", _LONG_PROMPT]


# ---------------------------------------------------------------------------
# Test F: serve_first_prompt_socket calls on_submitted_prompt after claim
# ---------------------------------------------------------------------------


class TestFirstPromptHoldOwnership:
    @pytest.fixture
    def live_hold(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            yield socket_path
        finally:
            stop.set()
            server.join(5)
            assert not server.is_alive()

    def test_enabled_hold_owns_eligible_prompt(self, live_hold):
        from ucode.smart_routing import claude_hooks

        assert claude_hooks.first_prompt_hold_owns("private task")

    def test_disabled_hold_does_not_own_prompt(self, live_hold, monkeypatch):
        from ucode.smart_routing import claude_hooks

        monkeypatch.delenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV)
        assert not claude_hooks.first_prompt_hold_owns("private task")

    def test_failed_hold_record_lookup_does_not_claim_prompt(self, live_hold, monkeypatch):
        from ucode.smart_routing import claude_hooks

        record = claude_hooks.held_prompt_record(live_hold)
        read_text = Path.read_text

        def unreadable(path, *args, **kwargs):
            if path == record:
                raise PermissionError("hold record unavailable")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unreadable)
        assert not claude_hooks.first_prompt_hold_owns("private task")


class TestOnSubmittedPromptCallback:
    def test_hold_record_is_private_and_removed_at_shutdown(self, tmp_path):
        from ucode.smart_routing.claude_hooks import held_prompt_record

        socket_path = tmp_path / "first.sock"
        held = held_prompt_record(socket_path)
        held.write_text("stale private task", encoding="utf-8")
        stop, ready = threading.Event(), threading.Event()
        thread = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            assert held.read_text(encoding="utf-8") == "pending"
            assert (
                claude_pty.request_first_prompt_route(
                    socket_path, {"session_id": "s1", "prompt": "private task"}
                )["action"]
                == "block"
            )
            assert held.read_text(encoding="utf-8") == hashlib.sha256(b"private task").hexdigest()
            assert held.stat().st_mode & 0o077 == 0
        finally:
            stop.set()
            thread.join()
        assert not held.exists()

    def test_hold_owns_first_prompt_before_request_arrives(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        decisions = []

        def route(prompt, _session_id=None, _deadline=None):
            decisions.append(prompt)
            return _route_sonnet(prompt)

        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            route,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            assert claude_hooks.first_prompt_hold_owns("private task")
            response = claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "private task"}
            )
            assert response["action"] == "block"
            assert decisions == ["private task"]
        finally:
            stop.set()
            server.join(5)
            assert not server.is_alive()

    def test_hold_routes_with_the_requests_session_id(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        sessions = []

        def route(prompt, session_id=None, _deadline=None):
            sessions.append(session_id)
            return _route_sonnet(prompt)

        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            route,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "private task", "session_id": "sess-9"}
            )
            assert sessions == ["sess-9"]
        finally:
            stop.set()
            server.join(5)
            assert not server.is_alive()

    @pytest.mark.parametrize("phase", ["pending", "after_request"])
    def test_invalid_unicode_never_leaves_a_claimed_hold(self, tmp_path, monkeypatch, phase):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            if phase == "pending":
                assert not claude_hooks.first_prompt_hold_owns("\ud800")
            else:
                response = claude_pty.request_first_prompt_route(socket_path, {"prompt": "\ud800"})
                assert response["action"] == "allow"
                assert not claude_hooks.first_prompt_hold_owns("later prompt")
        finally:
            stop.set()
            server.join(5)
            assert not server.is_alive()

    def test_inflight_hold_owns_prompt_until_the_routing_decision(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready, entered, release = (threading.Event() for _ in range(4))
        decisions = []
        responses = []

        def route(prompt, _session_id=None, _deadline=None):
            decisions.append(prompt)
            entered.set()
            assert release.wait(5)
            return _route_sonnet(prompt)

        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            route,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        client = None
        try:
            assert ready.wait(5)
            client = threading.Thread(
                target=lambda: responses.append(
                    claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})
                )
            )
            client.start()
            assert entered.wait(5)
            assert claude_hooks.first_prompt_hold_owns("private task")
            release.set()
            client.join(5)
            assert not client.is_alive()
            assert responses[0]["action"] == "block"
            assert decisions == ["private task"]
        finally:
            release.set()
            if client is not None:
                client.join(5)
            stop.set()
            server.join(5)

    def test_orphaned_socket_without_record_does_not_own_prompts(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(socket_path))
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        assert socket_path.is_socket()
        assert not claude_hooks.first_prompt_hold_owns("private task")

    @pytest.mark.parametrize("failure", ["pending", "claim", "all"])
    def test_record_write_failure_still_routes_and_replays(self, tmp_path, monkeypatch, failure):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        held = claude_hooks.held_prompt_record(socket_path)
        digest = claude_hooks.held_prompt_digest("private task")
        replace = os.replace
        attempts = []
        lifecycle = threading.Event()
        messages = []
        submitted = threading.Event()

        def fail_record(src, dst):
            if Path(dst) == held:
                text = Path(src).read_text(encoding="utf-8")
                if (
                    failure == "all"
                    or (failure == "pending" and text == "pending")
                    or (failure == "claim" and text == digest)
                ):
                    raise PermissionError("hold record unavailable")
            return replace(src, dst)

        def route(prompt, _session_id=None, _deadline=None):
            attempts.append(prompt)
            return _route_sonnet(prompt)

        def log(message):
            messages.append(message)
            if message.startswith(("[READY]", "[ERR] first-prompt socket bind failed")):
                lifecycle.set()

        monkeypatch.setattr(os, "replace", fail_record)
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop = threading.Event()
        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            route,
            lambda *_args: None,
            stop,
            on_submitted_prompt=lambda _: submitted.set(),
            log=log,
        )
        try:
            assert lifecycle.wait(5)
            assert any(message.startswith("[READY]") for message in messages)
            assert claude_hooks.first_prompt_hold_owns("private task")
            assert not claude_hooks.first_prompt_hold_owns("/compact")
            first = claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})
            assert first["action"] == "block"
            assert attempts == ["private task"]
            assert claude_hooks.first_prompt_hold_owns("private task")
            replay = claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})
            assert replay["action"] == "allow"
            assert submitted.wait(5)
            assert not claude_hooks.first_prompt_hold_owns("private task")
        finally:
            stop.set()
            server.join(5)
            assert not server.is_alive()

    def test_missing_record_still_owns_prompt_while_route_is_in_flight(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        held = claude_hooks.held_prompt_record(socket_path)
        replace = os.replace
        stop, ready, entered, release = (threading.Event() for _ in range(4))
        responses = []

        def fail_record(src, dst):
            if Path(dst) == held:
                raise PermissionError("hold record unavailable")
            return replace(src, dst)

        def route(prompt, _session_id=None, _deadline=None):
            entered.set()
            assert release.wait(5)
            return _route_sonnet(prompt)

        monkeypatch.setattr(os, "replace", fail_record)
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            route,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        client = None
        try:
            assert ready.wait(5)
            client = threading.Thread(
                target=lambda: responses.append(
                    claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})
                )
            )
            client.start()
            assert entered.wait(5)
            assert claude_hooks.first_prompt_hold_owns("private task")
            release.set()
            client.join(5)
            assert not client.is_alive()
            assert responses[0]["action"] == "block"
        finally:
            release.set()
            if client is not None:
                client.join(5)
            stop.set()
            server.join(5)
            assert not server.is_alive()

    @pytest.mark.parametrize("unlink_denied", [False, True])
    def test_failed_route_retires_hold_when_record_is_unavailable(
        self, tmp_path, monkeypatch, unlink_denied
    ):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        held = claude_hooks.held_prompt_record(socket_path)
        replace = os.replace
        unlink = Path.unlink
        ready = threading.Event()
        stop = threading.Event()

        def fail_record(src, dst):
            if Path(dst) == held:
                raise PermissionError("hold record unavailable")
            return replace(src, dst)

        def maybe_fail_unlink(path, *args, **kwargs):
            if unlink_denied and path == socket_path and ready.is_set():
                raise PermissionError("socket directory is read-only")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "replace", fail_record)
        monkeypatch.setattr(Path, "unlink", maybe_fail_unlink)
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            lambda _, _session_id=None, _deadline=None: claude_pty.FirstPromptRoute(
                model="", display_model="", rationale=""
            ),
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            assert claude_hooks.first_prompt_hold_owns("private task")
            response = claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "private task"}
            )
            assert response["action"] == "allow"
            assert socket_path.exists() is unlink_denied
            assert not claude_hooks.first_prompt_hold_owns("private task")
        finally:
            stop.set()
            server.join(5)
            assert not server.is_alive()

    def test_valid_route_does_not_republish_its_claim(self, tmp_path, monkeypatch):
        socket_path = tmp_path / "first.sock"
        held = claude_pty.held_prompt_record(socket_path)
        digest = hashlib.sha256(b"private task").hexdigest()
        replace = os.replace
        writes = []

        def fail_repeated_digest(src, dst):
            if Path(dst) == held and Path(src).read_text(encoding="utf-8") == digest:
                writes.append(digest)
                if len(writes) > 1:
                    raise PermissionError("second claim publication failed")
            return replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_repeated_digest)
        stop, ready = threading.Event(), threading.Event()
        server = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            response = claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "private task"}
            )
            assert response["action"] == "block"
            assert writes == [digest]
        finally:
            stop.set()
            server.join(5)

    def test_failed_claim_write_keeps_the_first_prompt_route(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks
        from ucode.smart_routing.claude_hooks import held_prompt_record

        socket_path = tmp_path / "first.sock"
        held = held_prompt_record(socket_path)
        replace = os.replace
        calls = []

        def fail_once(src, dst):
            if Path(dst) == held and Path(src).read_text(encoding="utf-8") not in {
                "pending",
                "failed",
            }:
                calls.append(src)
                if len(calls) == 1:
                    raise PermissionError("read-only hold record")
            return replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_once)
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        thread = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            first = claude_pty.request_first_prompt_route(socket_path, {"prompt": "first"})
            assert first["action"] == "block"
            assert calls and not Path(calls[0]).exists()
            assert claude_hooks.first_prompt_hold_owns("first")
            second = claude_pty.request_first_prompt_route(socket_path, {"prompt": "first"})
            assert second["action"] == "allow"
            assert not claude_hooks.first_prompt_hold_owns("first")
        finally:
            stop.set()
            thread.join()

    @pytest.mark.parametrize("raises", [False, True])
    def test_unroutable_first_prompt_is_allowed_and_unowned(self, tmp_path, monkeypatch, raises):
        from ucode.smart_routing import claude_hooks

        attempts = []

        def unroutable(
            prompt: str, _session_id: str | None = None, _deadline: float | None = None
        ) -> claude_pty.FirstPromptRoute:
            attempts.append(prompt)
            if raises:
                raise RuntimeError("router failed")
            return claude_pty.FirstPromptRoute(model="", display_model="", rationale="")

        socket_path = tmp_path / "first.sock"
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        thread = claude_pty.serve_first_prompt_socket(
            socket_path,
            unroutable,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            assert (
                claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})[
                    "action"
                ]
                == "allow"
            )
            # A failed first attempt ends the hold, even for an identical later prompt.
            assert not claude_hooks.first_prompt_hold_owns("private task")
            assert (
                claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})[
                    "action"
                ]
                == "allow"
            )
            assert not claude_hooks.first_prompt_hold_owns("private task")
            assert attempts == ["private task"]
        finally:
            stop.set()
            thread.join()

    def test_worker_exit_retires_the_socket_so_no_hold_owns_later_prompts(
        self, tmp_path, monkeypatch
    ):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        real_dumps = json.dumps

        def unwritable_block(obj, *args, **kwargs):
            if isinstance(obj, dict) and obj.get("action") == "block":
                raise BrokenPipeError("hook client disconnected")
            return real_dumps(obj, *args, **kwargs)

        monkeypatch.setattr(claude_pty.json, "dumps", unwritable_block)
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        thread = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            assert (
                claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})
                is None
            )
            thread.join(5)
            assert not thread.is_alive()
            assert not socket_path.exists()
            assert not claude_hooks.first_prompt_hold_owns("private task")
        finally:
            stop.set()
            thread.join()

    @pytest.mark.parametrize("unlink_denied", [False, True])
    def test_failed_release_retires_the_hold_so_the_replay_is_not_owned(
        self, tmp_path, monkeypatch, unlink_denied
    ):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        held = claude_hooks.held_prompt_record(socket_path)
        replace = os.replace
        unlink = Path.unlink
        submitted: list[str] = []
        submitted_event = threading.Event()
        stop, ready = threading.Event(), threading.Event()

        def record_submitted(prompt: str) -> None:
            submitted.append(prompt)
            submitted_event.set()

        def fail_release(src, dst):
            if Path(dst) == held and Path(src).read_text(encoding="utf-8") == "":
                raise PermissionError("read-only hold record")
            return replace(src, dst)

        def maybe_fail_unlink(path, *args, **kwargs):
            if unlink_denied and path == socket_path and ready.is_set():
                raise PermissionError("socket directory is read-only")
            return unlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "replace", fail_release)
        monkeypatch.setattr(Path, "unlink", maybe_fail_unlink)
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        thread = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            on_submitted_prompt=record_submitted,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            blocked = claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})
            assert blocked["action"] == "block"
            assert claude_hooks.first_prompt_hold_owns("private task")
            replayed = claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "private task"}
            )
            assert replayed["action"] == "allow"
            # The response is flushed before the callback runs, so wait for the callback.
            assert submitted_event.wait(5)
            assert submitted == ["private task"]
            assert not claude_hooks.first_prompt_hold_owns("private task")
        finally:
            stop.set()
            thread.join()

    def test_hold_record_is_published_as_a_complete_digest_by_replace(self, tmp_path, monkeypatch):
        from ucode.smart_routing import claude_hooks

        socket_path = tmp_path / "first.sock"
        held = claude_hooks.held_prompt_record(socket_path)
        real_replace = os.replace
        publications = []

        def observed_replace(src, dst):
            if Path(dst) == held:
                staged = Path(src).read_text(encoding="utf-8")
                publications.append((staged, claude_hooks.first_prompt_hold_owns("private task")))
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", observed_replace)
        monkeypatch.setenv(claude_hooks.FIRST_PROMPT_SOCKET_ENV, str(socket_path))
        stop, ready = threading.Event(), threading.Event()
        thread = claude_pty.serve_first_prompt_socket(
            socket_path,
            _route_sonnet,
            lambda *_args: None,
            stop,
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)
            assert (
                claude_pty.request_first_prompt_route(socket_path, {"prompt": "private task"})[
                    "action"
                ]
                == "block"
            )
            digest = hashlib.sha256(b"private task").hexdigest()
            # Every published value is whole; the claim is owned before replacement.
            assert {value for value, _ in publications} == {"pending", digest}
            assert all(owned for value, owned in publications if value == digest)
            assert held.read_text(encoding="utf-8") == digest
            assert claude_hooks.first_prompt_hold_owns("private task")
        finally:
            stop.set()
            thread.join()

    def test_callback_fires_on_post_claim_route_request(self, tmp_path):
        socket_path = tmp_path / "first.sock"
        submitted: list[str] = []
        stop = threading.Event()
        ready = threading.Event()

        claude_pty.serve_first_prompt_socket(
            socket_path,
            lambda _p, _session_id=None, _deadline=None: claude_pty.FirstPromptRoute(
                model="sonnet", display_model="sonnet", rationale=""
            ),
            lambda _prompt, _model: None,
            stop,
            on_submitted_prompt=lambda prompt: submitted.append(prompt),
            # Wait on [READY], logged after listen(); the socket file exists from bind().
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)

            # First request: blocked (claimed).
            r1 = claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "fix the parser", "session_id": "s1"}
            )
            # Second request: allowed; on_submitted_prompt must be called.
            r2 = claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "fix the parser", "session_id": "s1"}
            )
            # Give the server thread a moment to call the callback.
            deadline2 = time.monotonic() + 1.0
            while not submitted and time.monotonic() < deadline2:
                time.sleep(0.01)
        finally:
            stop.set()

        assert r1 is not None and r1["action"] == "block"
        assert r2 is not None and r2["action"] == "allow"
        assert submitted == ["fix the parser"], "on_submitted_prompt must fire once after claim"

    def test_callback_not_fired_for_initial_block(self, tmp_path):
        socket_path = tmp_path / "first.sock"
        submitted: list[str] = []
        stop = threading.Event()
        ready = threading.Event()

        claude_pty.serve_first_prompt_socket(
            socket_path,
            lambda _p, _session_id=None, _deadline=None: claude_pty.FirstPromptRoute(
                model="sonnet", display_model="sonnet", rationale=""
            ),
            lambda _prompt, _model: None,
            stop,
            on_submitted_prompt=lambda prompt: submitted.append(prompt),
            log=lambda message: ready.set() if message.startswith("[READY]") else None,
        )
        try:
            assert ready.wait(5)

            claude_pty.request_first_prompt_route(
                socket_path, {"prompt": "fix the parser", "session_id": "s1"}
            )
            time.sleep(0.05)  # small pause so any spurious callback could fire
        finally:
            stop.set()

        assert submitted == [], "on_submitted_prompt must not fire for the initial block"


# ---------------------------------------------------------------------------
# Paste markers: a prompt that was one paste is replayed without them
# ---------------------------------------------------------------------------

_PASTE_BODY = "Review this diff:\n+ x = 1"
_ESCAPED_MARKERS = 'quote <\\pasted_content id="a6aa">x<\\/pasted_content id="a6aa">'


def _as_claude_paste(body: str, paste_id: str = "a6aa") -> str:
    return f'\n\n<pasted_content id="{paste_id}">\n{body}\n</pasted_content id="{paste_id}">\n'


class TestPasteMarkersOnReplay:
    @pytest.mark.parametrize(
        ("prompt", "replayed"),
        [
            (_as_claude_paste(_PASTE_BODY), _PASTE_BODY),
            (_as_claude_paste(_ESCAPED_MARKERS), _ESCAPED_MARKERS),
        ],
        ids=["claude_paste", "escaped_copy_kept"],
    )
    def test_one_paste_is_unwrapped(self, prompt, replayed):
        assert claude_pty.unwrap_pasted_prompt(prompt) == replayed

    @pytest.mark.parametrize(
        "prompt",
        [
            _PASTE_BODY,
            "fix this:" + _as_claude_paste(_PASTE_BODY),
            _as_claude_paste("A") + _as_claude_paste("B"),
            _as_claude_paste(_PASTE_BODY, "a6aa0"),
            _as_claude_paste(_PASTE_BODY, "zzzz"),
        ],
        ids=["no_markers", "typed_and_pasted", "two_pastes", "long_id", "non_hex_id"],
    )
    def test_anything_else_is_replayed_unchanged(self, prompt):
        assert claude_pty.unwrap_pasted_prompt(prompt) == prompt

    def test_held_paste_is_replayed_without_its_markers(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_pty, "READY_QUIET_S", 0.05)
        monkeypatch.setattr(claude_pty, "PASTE_SUBMIT_DELAY_S", 0.05)

        socket_path = tmp_path / "first.sock"
        capture = tmp_path / "capture.json"
        fake_claude = tmp_path / "fc.py"
        held = _as_claude_paste(_PASTE_BODY)
        _write_fake_claude(
            fake_claude,
            f"""\
resp = send_hook(socket_path, {held!r})
assert resp["action"] == "block"
print("blocked", flush=True)
tty.setraw(0)

read_until(b"\\r")                        # /model command
os.write(1, b"Set model to sonnet\\n")    # confirm switch
sys.stdout.flush()
paste = read_until(b"\\x1b[201~")
os.read(0, 1)                             # Enter
capture_path.write_text(json.dumps({{"paste": paste.decode()}}))
""",
        )

        result = claude_pty.run_claude_pty(
            [sys.executable, str(fake_claude), str(socket_path), str(capture)],
            route_prompt=_route_sonnet,
            socket_path=socket_path,
        )

        assert result == 0
        paste = json.loads(capture.read_text())["paste"]
        assert paste.endswith(f"\x1b[200~{_PASTE_BODY}\x1b[201~")


# A ug that runs Claude in a PTY under ``unwinds_ending_signals``; the directory stands in for
# the launch's private settings.
_PTY_LAUNCH = """\
import sys, tempfile
from pathlib import Path
from ucode import launcher
from ucode.smart_routing import claude_pty
launcher.ENDING_GRACE_SECONDS = 2
def route(*_args):
    return claude_pty.FirstPromptRoute(model="sonnet", display_model="sonnet", rationale="")
@launcher.unwinds_ending_signals
def launch():
    with tempfile.TemporaryDirectory(dir=sys.argv[1]) as directory:
        Path(sys.argv[1], "settings-dir").write_text(directory)
        socket_path = Path(directory) / "first.sock"
        claude = [sys.executable, sys.argv[2], str(socket_path), sys.argv[3]]
        claude_pty.run_claude_pty(claude, route_prompt=route, socket_path=socket_path)
launch()
"""


def _end_pty_launch(tmp_path: Path, fake_claude: Path, *, read_output: bool) -> bytes:
    """Run ``_PTY_LAUNCH`` with ``fake_claude``, which sends ug a SIGTERM, and check that ug
    dies of it within the deadline after deleting its settings. Return ug's output."""
    parent = tmp_path / "launches"
    parent.mkdir()
    ug = subprocess.Popen(
        [sys.executable, "-c", _PTY_LAUNCH, str(parent), str(fake_claude), str(tmp_path / "x")],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    output = b""
    try:
        if read_output:
            output, _ = ug.communicate(timeout=30)
        else:
            # Nothing reads ug's output, so its copy of Claude's output stalls.
            ug.wait(timeout=30)
    finally:
        if ug.poll() is None:
            ug.kill()
        ug.stdout.close()
        ug.wait()

    assert ug.returncode == -signal.SIGTERM
    assert not Path((parent / "settings-dir").read_text()).exists()
    return output


class TestEndingSignal:
    @pytest.mark.parametrize("stdout", ["read", "stalled"])
    def test_claudes_shutdown_output_reaches_the_user(self, tmp_path, stdout):
        fake_claude = tmp_path / "fc.py"
        # Claude restores the terminal and prints its resume hint as it stops, here with more
        # than a stalled pipe holds.
        _write_fake_claude(
            fake_claude,
            """\
import signal
def stop(*_):
    time.sleep(0.3)
    os.write(1, b"resume-hint-after-signal")
    os.write(1, b"x" * (1 << 18))
    os._exit(0)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, stop)
os.kill(os.getppid(), signal.SIGTERM)
time.sleep(20)
""",
        )

        output = _end_pty_launch(tmp_path, fake_claude, read_output=stdout == "read")

        if stdout == "read":
            assert b"resume-hint-after-signal" in output

    def test_a_process_that_keeps_writing_after_claude_ends_does_not_hold_ug(self, tmp_path):
        writer_pid = tmp_path / "writer.pid"
        fake_claude = tmp_path / "fc.py"
        # A process Claude started keeps the PTY open and busy after Claude exits.
        _write_fake_claude(
            fake_claude,
            f"""\
import signal
if os.fork() == 0:
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    with open({str(writer_pid)!r}, "w") as pid_file:
        pid_file.write(str(os.getpid()))
    while True:
        try:
            os.write(1, b"x" * 64)
        except OSError:
            pass
        time.sleep(0.01)
while not os.path.exists({str(writer_pid)!r}):
    time.sleep(0.01)
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
os.kill(os.getppid(), signal.SIGTERM)
time.sleep(20)
""",
        )
        try:
            _end_pty_launch(tmp_path, fake_claude, read_output=True)
        finally:
            with contextlib.suppress(OSError, ValueError):
                os.kill(int(writer_pid.read_text()), signal.SIGKILL)

    def test_an_ending_signal_reaches_claude_before_ug_dies(self, tmp_path, monkeypatch):
        from ucode import launcher

        socket_path = tmp_path / "first.sock"
        ended = tmp_path / "ended"
        fake_claude = tmp_path / "fc.py"
        # Claude asks for the SIGTERM that ug, its parent, then passes back to it, and takes a
        # moment to stop. It ignores the hangup from ug closing the terminal, which would
        # otherwise end it first.
        _write_fake_claude(
            fake_claude,
            """\
import signal
signal.signal(signal.SIGHUP, signal.SIG_IGN)
signal.signal(signal.SIGTERM, lambda *_: (time.sleep(0.5), capture_path.touch(), os._exit(0)))
os.kill(os.getppid(), signal.SIGTERM)
time.sleep(20)
""",
        )
        # Dying of the signal would end the test run, so ug's death is recorded instead.
        monkeypatch.setattr(launcher, "exit_like_child", lambda code: sys.exit(f"died {code}"))
        run = launcher.unwinds_ending_signals(claude_pty.run_claude_pty)

        with pytest.raises(SystemExit, match="died -15"):
            run(
                [sys.executable, str(fake_claude), str(socket_path), str(ended)],
                route_prompt=_route_sonnet,
                socket_path=socket_path,
            )

        # ug reaped Claude before dying, so Claude had already handled the signal.
        assert ended.exists()
        assert not socket_path.exists()
