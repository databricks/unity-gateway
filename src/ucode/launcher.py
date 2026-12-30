"""Cross-platform process replacement for launching coding agents."""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
from collections.abc import Mapping
from typing import Any

from ucode import metrics
from ucode.os_compatibility import subprocess_cross_os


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

    standard_streams: dict[str, int] = {}
    for name, descriptor in (("stdin", 0), ("stdout", 1), ("stderr", 2)):
        try:
            os.fstat(descriptor)
        except OSError as error:
            if error.errno != errno.EBADF:
                raise
            standard_streams[name] = subprocess.DEVNULL
        else:
            standard_streams[name] = descriptor
    if all(descriptor == subprocess.DEVNULL for descriptor in standard_streams.values()):
        standard_streams.clear()
    proc = subprocess_cross_os.popen(argv, **standard_streams)
    try:
        returncode = proc.wait()
    except KeyboardInterrupt:
        # Ctrl-C is delivered to the whole console group; let the child handle
        # it and report its own exit code rather than racing it.
        proc.send_signal(signal.SIGINT)
        returncode = proc.wait()
    sys.exit(returncode)


def spawn_detached(argv: list[str], *, env: Mapping[str, str] | None = None) -> None:
    """Spawn a GUI/desktop process detached from the terminal and return immediately.

    Redirects stdin/stdout/stderr to ``DEVNULL`` so desktop app logs do not flood the
    launching shell, and starts a new session/process group so closing the terminal or
    pressing Ctrl-C does not terminate the desktop app.
    """
    from ucode.ui import QUIET_STARTUP_ENV

    child_env = dict(os.environ if env is None else env)
    child_env.pop(QUIET_STARTUP_ENV, None)
    options: dict[str, Any] = (
        {
            "creationflags": getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        }
        if os.name == "nt"
        else {"start_new_session": True}
    )
    subprocess_cross_os.popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        env=child_env,
        **options,
    )
    metrics.agent_handoff()
