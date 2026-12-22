"""Cross-platform process replacement for launching coding agents."""

from __future__ import annotations

import os
import signal
import subprocess
import sys

from ucode import metrics
from ucode.os_compatibility import subprocess_cross_os

_CHILD_SHUTDOWN_TIMEOUT_S = 5


def _stop_child(proc) -> None:
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=_CHILD_SHUTDOWN_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait()


def exec_or_spawn(argv: list[str], *, wait_for_exit: bool = False) -> None:
    """Hand the terminal to ``argv``, then exit with its status.

    On POSIX we normally ``os.execvp`` — the agent process *replaces* ucode,
    inheriting the controlling terminal cleanly. A caller with a scoped service
    that must stop when the agent exits can request a waited child instead.

    On Windows there is no real ``exec``: ``os.execvp`` spawns a *new* process
    and immediately terminates the parent, so the launching shell resumes its
    prompt and fights the agent for the console. That produces the garbled,
    split-screen input reported in issue #173. Instead we spawn a child, wait
    for it, and propagate its exit code — the same pattern the token-refreshing
    agents (gemini/opencode/copilot/pi) already use.
    """
    metrics.agent_handoff()
    # Quiet startup applies to ug's own status output only. The exec'd agent — and any ug the
    # agent later runs — must print normally, so it is removed from the inherited environment.
    from ucode.ui import QUIET_STARTUP_ENV

    os.environ.pop(QUIET_STARTUP_ENV, None)
    if os.name != "nt" and not wait_for_exit:
        os.execvp(argv[0], argv)
        return  # unreachable on POSIX; keeps type-checkers happy

    proc = None
    previous_sigterm_handler = None
    termination_requested = False
    supervise_posix_child = wait_for_exit and os.name != "nt"
    if supervise_posix_child:
        previous_sigterm_handler = signal.getsignal(signal.SIGTERM)

        def handle_sigterm(signum, _frame):
            nonlocal termination_requested
            termination_requested = True
            if proc is not None:
                raise SystemExit(128 + signum)

        signal.signal(signal.SIGTERM, handle_sigterm)
    try:
        proc = subprocess_cross_os.popen(argv)
        if termination_requested:
            raise SystemExit(128 + signal.SIGTERM)
        try:
            returncode = proc.wait()
        except KeyboardInterrupt:
            if not supervise_posix_child:
                # Windows does not share POSIX terminal signal delivery with its child.
                try:
                    proc.send_signal(signal.SIGINT)
                except OSError:
                    pass
            returncode = proc.wait()
    except BaseException:
        if proc is not None:
            if supervise_posix_child:
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                signal.signal(signal.SIGINT, signal.SIG_IGN)
            _stop_child(proc)
        raise
    finally:
        if supervise_posix_child:
            signal.signal(signal.SIGTERM, previous_sigterm_handler)
    if os.name != "nt" and returncode < 0:
        returncode = 128 - returncode
    sys.exit(returncode)
