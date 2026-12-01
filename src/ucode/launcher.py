"""Cross-platform process replacement for launching coding agents."""

from __future__ import annotations

import os
import signal
import sys

from ucode import metrics
from ucode.os_compatibility import subprocess_cross_os
from ucode.startup_timing import startup_phase


def exec_or_spawn(argv: list[str]) -> None:
    """Hand the terminal to ``argv``, then exit with its status.

    On POSIX we ``os.execvp`` — the agent process *replaces* ucode, inheriting
    the controlling terminal cleanly.

    On Windows there is no real ``exec``: ``os.execvp`` spawns a *new* process
    and immediately terminates the parent, so the launching shell resumes its
    prompt and fights the agent for the console. That produces the garbled,
    split-screen input reported in issue #173. Instead we spawn a child, wait
    for it, and propagate its exit code — the same pattern the token-refreshing
    agents (gemini/opencode/copilot/pi) already use.
    """
    metrics.agent_handoff()
    if os.name != "nt":
        with startup_phase("harness_handoff"):
            os.execvp(argv[0], argv)
        return  # unreachable on POSIX; keeps type-checkers happy

    with startup_phase("harness_handoff"):
        proc = subprocess_cross_os.popen(argv)
    try:
        returncode = proc.wait()
    except KeyboardInterrupt:
        # Ctrl-C is delivered to the whole console group; let the child handle
        # it and report its own exit code rather than racing it.
        proc.send_signal(signal.SIGINT)
        returncode = proc.wait()
    sys.exit(returncode)
