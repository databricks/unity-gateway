"""Cross-platform process replacement for launching coding agents."""

from __future__ import annotations

import os
import signal
import sys

from ucode import metrics
from ucode.os_compatibility import subprocess_cross_os


def run_child(argv: list[str], *, env: dict[str, str] | None = None) -> int:
    """Wait for a terminal child while its parent keeps session resources alive."""
    proc = subprocess_cross_os.popen(argv, **({"env": env} if env is not None else {}))
    try:
        return proc.wait()
    except KeyboardInterrupt:
        proc.send_signal(signal.SIGINT)
        return proc.wait()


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
    # Quiet startup applies to ug's own status output only. The exec'd agent — and any ug the
    # agent later runs — must print normally, so it is removed from the inherited environment.
    from ucode.ui import QUIET_STARTUP_ENV

    os.environ.pop(QUIET_STARTUP_ENV, None)
    if os.name != "nt":
        os.execvp(argv[0], argv)
        return  # unreachable on POSIX; keeps type-checkers happy

    sys.exit(run_child(argv))
