"""Cross-platform process replacement for launching coding agents."""

from __future__ import annotations

import errno
import functools
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from typing import Any, NoReturn

from ucode import metrics
from ucode.constants import CLAUDE_SUMMARIES_FLAG, CLAUDE_SUMMARIES_ORIGINAL
from ucode.os_compatibility import subprocess_cross_os


@contextmanager
def restore_inherited_summary_setting(
    *, retain: bool | Callable[[], bool] = False
) -> Iterator[None]:
    target = os.environ
    marker = target.get(CLAUDE_SUMMARIES_ORIGINAL)
    if marker is None or (retain() if callable(retain) else retain):
        yield
        return
    try:
        original = json.loads(marker)
    except ValueError:
        yield
        return
    if original is not None and not isinstance(original, str):
        yield
        return
    if original is not None:
        # NUL or unencodable values cannot enter a process environment; unset them.
        try:
            if b"\x00" in os.fsencode(original):
                original = None
        except UnicodeEncodeError:
            original = None
    inherited = target.get(CLAUDE_SUMMARIES_FLAG)
    try:
        target.pop(CLAUDE_SUMMARIES_ORIGINAL)
        if inherited == "1":
            if original is None:
                target.pop(CLAUDE_SUMMARIES_FLAG, None)
            else:
                target[CLAUDE_SUMMARIES_FLAG] = original
        yield
    finally:
        if inherited is None:
            target.pop(CLAUDE_SUMMARIES_FLAG, None)
        else:
            target[CLAUDE_SUMMARIES_FLAG] = inherited
        target[CLAUDE_SUMMARIES_ORIGINAL] = marker


# Sent to ug when its terminal closes, when it's asked to stop, or on Ctrl+\ (SIGQUIT).
ENDING_SIGNALS = () if os.name == "nt" else (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
# Ctrl+C and Ctrl+\ reach a launched child from the terminal itself; ug passes on only the
# ones that don't.
INTERRUPT_SIGNALS = () if os.name == "nt" else (signal.SIGINT, signal.SIGQUIT)
# How long a launch waits for its child to stop after an ending signal before killing it.
ENDING_GRACE_SECONDS = 10.0


def interrupt_from_terminal() -> bool:
    """Whether ug's terminal may have sent ug this SIGINT or SIGQUIT: ug is in the terminal's
    foreground group, so a child that shares ug's process group got the same Ctrl+C or Ctrl+\\.

    A signal handler can't see who sent its signal, so a ``kill -INT`` sent to ug alone while
    it's in the foreground looks the same and isn't passed on. Passing every one on instead
    would give Claude two of each Ctrl+C, and two end an interactive session."""
    try:
        terminal = os.open("/dev/tty", os.O_RDONLY | os.O_NOCTTY)
    except OSError:  # no controlling terminal
        return False
    try:
        return os.tcgetpgrp(terminal) == os.getpgrp()
    except OSError:
        return False
    finally:
        os.close(terminal)


def shares_process_group(pid: int) -> bool:
    """Whether child ``pid`` is in ug's process group, and so gets what the terminal sends ug.
    A child in a PTY of its own is not."""
    try:
        return os.getpgid(pid) == os.getpgrp()
    except OSError:
        return False


class EndingSignal(BaseException):
    """One of ``ENDING_SIGNALS`` reached ug while :func:`unwinds_ending_signals` ran a launch.

    A launch holding its child's process catches it, ends the child with :func:`end_child`, and
    re-raises it. ``from_terminal`` is :func:`interrupt_from_terminal` for a Ctrl+\\."""

    def __init__(self, signum: int, *, from_terminal: bool = False) -> None:
        super().__init__(signum)
        self.signum = signum
        self.from_terminal = from_terminal


def end_child(child: subprocess_cross_os.Process | int, ended: EndingSignal) -> None:
    """Pass ``ended`` on to a launched child, given as a process or a pid, and reap it, killing
    it if it hasn't stopped within ``ENDING_GRACE_SECONDS``."""

    def reaped() -> bool:
        if not isinstance(child, int):
            return child.poll() is not None
        try:
            return os.waitpid(child, os.WNOHANG)[0] != 0
        except ChildProcessError:
            return True

    if not (ended.from_terminal and shares_process_group(_child_pid(child))):
        _send(child, ended.signum)
    # A Ctrl+C in the grace period goes on to the child rather than ending ug without it.
    with passing_on_interrupts(child):
        deadline = time.monotonic() + ENDING_GRACE_SECONDS
        while not reaped():
            if time.monotonic() >= deadline:
                with suppress(OSError):
                    if isinstance(child, int):
                        subprocess_cross_os.kill_pid(child)
                    else:
                        child.kill()
                if isinstance(child, int):
                    with suppress(ChildProcessError):
                        os.waitpid(child, 0)
                else:
                    child.wait()
                return
            time.sleep(0.05)


# Their default action dumps core, and a core of ug would hold the workspace token.
CORE_DUMPING_SIGNALS = frozenset(
    getattr(signal, name)
    for name in (
        "SIGQUIT",
        "SIGILL",
        "SIGTRAP",
        "SIGABRT",
        "SIGBUS",
        "SIGFPE",
        "SIGSEGV",
        "SIGSYS",
        "SIGXCPU",
        "SIGXFSZ",
    )
    if hasattr(signal, name)
)


def exit_like_child(returncode: int) -> NoReturn:
    """Exit with a child's status, and die of the signal that ended it, as an exec'd child
    would have, so callers see the same status. A signal that dumps core gives the status a
    shell reports for it, ``128 + signum``, instead, so ug never dumps core."""
    if returncode < 0 and os.name != "nt":
        signum = -returncode
        if signum not in CORE_DUMPING_SIGNALS:
            # SIGKILL and SIGSTOP can't be reset, and end or stop ug as they did the child.
            with suppress(OSError, ValueError):
                signal.signal(signum, signal.SIG_DFL)
            # Dying of the signal skips interpreter shutdown, which would flush these.
            for stream in (sys.stdout, sys.stderr):
                with suppress(Exception):
                    stream.flush()
            os.kill(os.getpid(), signum)
        # Also for a signal that doesn't end a process by default.
        returncode = 128 + signum
    raise SystemExit(returncode)


def unwinds_ending_signals[**Params, Result](
    function: Callable[Params, Result],
) -> Callable[Params, Result]:
    """Run ``function`` so an ending signal unwinds it, and its cleanup, such as deleting a
    launch's settings, runs before ug dies of the signal."""

    @functools.wraps(function)
    def run(*args: Params.args, **kwargs: Params.kwargs) -> Result:
        if not ENDING_SIGNALS or threading.current_thread() is not threading.main_thread():
            return function(*args, **kwargs)
        ended: list[int] = []

        def unwind(signum: int, _frame: object) -> None:
            # A second signal mustn't cut short the cleanup the first one started; the child
            # is killed if it doesn't stop in time.
            if ended:
                return
            ended.append(signum)
            from_terminal = signum in INTERRUPT_SIGNALS and interrupt_from_terminal()
            unwinding = EndingSignal(signum, from_terminal=from_terminal)
            if _HELD_ENDING_SIGNALS:
                _HELD_ENDING_SIGNALS[-1].append(unwinding)
                return
            raise unwinding

        def restore() -> None:
            for signum, handler in previous.items():
                # None: a handler set outside Python, which can't be restored from here.
                signal.signal(signum, signal.SIG_DFL if handler is None else handler)

        # An ignored signal, as under `nohup`, stays ignored, and the child inherits that.
        watched = [signum for signum in ENDING_SIGNALS if not ignored(signum)]
        previous: dict[int, signal._HANDLER] = {}
        try:
            try:
                for signum in watched:
                    # Saved first, as the signal can land once ``unwind`` handles it.
                    previous[signum] = signal.getsignal(signum)
                    signal.signal(signum, unwind)
                result = function(*args, **kwargs)
            finally:
                restore()
        except BaseException:
            # Once a signal ended the launch, ug dies of it, whatever its cleanup raised, and
            # also when it landed as the handlers were set or restored.
            if not ended:
                raise
            restore()  # again, if the signal cut the first pass short
        if not ended:
            return result
        exit_like_child(-ended[0])

    return run


def ignored(signum: int) -> bool:
    """Whether ug ignores ``signum``, as it inherits SIGHUP under ``nohup``."""
    return signal.getsignal(signum) is signal.SIG_IGN


# The ending signals each starting launch holds back, innermost last.
_HELD_ENDING_SIGNALS: list[list[EndingSignal]] = []


def hold_ending_signals() -> Callable[[], None]:
    """Hold back an ending signal while a launch starts its child, so it can't unwind ug before
    the launch holds the child to end it.

    Call the result once the child is held, inside the ``try`` that ends it on
    :class:`EndingSignal`, and again in that ``try``'s ``finally``, for a launch that failed to
    start its child: each call stops holding and raises a signal held until then."""
    held: list[EndingSignal] = []
    _HELD_ENDING_SIGNALS.append(held)

    def release() -> None:
        _HELD_ENDING_SIGNALS[:] = [other for other in _HELD_ENDING_SIGNALS if other is not held]
        if held:
            raise held.pop()

    return release


def _child_pid(child: subprocess_cross_os.Process | int) -> int:
    return child if isinstance(child, int) else child.pid


def _send(child: subprocess_cross_os.Process | int, signum: int) -> None:
    with suppress(OSError):
        if isinstance(child, int):
            os.kill(child, signum)
        else:
            child.send_signal(signum)


def pass_on_interrupt(child: subprocess_cross_os.Process | int) -> None:
    """Pass a Ctrl+C that reached ug on to ``child``, unless the child got the same one: a
    Windows console sends it to every process attached, and a POSIX terminal to its foreground
    group. Windows ``send_signal`` has no SIGINT to send anyway."""
    if os.name == "nt" or (interrupt_from_terminal() and shares_process_group(_child_pid(child))):
        return
    _send(child, signal.SIGINT)


@contextmanager
def passing_on_interrupts(child: subprocess_cross_os.Process | int) -> Iterator[None]:
    """Pass a SIGINT on to ``child`` as :func:`pass_on_interrupt` says, instead of interrupting
    ug. On Windows, where only the console sends Ctrl+C, a launch waits through it instead."""
    if (
        os.name == "nt"
        or threading.current_thread() is not threading.main_thread()
        or ignored(signal.SIGINT)
    ):
        yield
        return

    # A Python handler, unlike SIG_IGN, isn't inherited, so the child keeps its own.
    previous = signal.signal(signal.SIGINT, lambda _signum, _frame: pass_on_interrupt(child))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.SIG_DFL if previous is None else previous)


def wait_through_interrupts(proc: subprocess_cross_os.Process) -> int:
    """Wait for ``proc``, passing on each Ctrl+C that interrupts the wait, and return its status.

    A Ctrl+C interrupts the wait only where :func:`passing_on_interrupts` doesn't run, as on
    Windows, so the child decides whether it ends, as an exec'd child would."""
    while True:
        try:
            return proc.wait()
        except KeyboardInterrupt:
            pass_on_interrupt(proc)


def spawn_and_wait(argv: list[str], *, stdin: bytes | None = None) -> int:
    """Run ``argv`` as ug's child, hand it ``stdin`` if given, and return its status.

    Under :func:`unwinds_ending_signals`, an ending signal ends the child before it unwinds ug,
    and a SIGINT goes on to it as :func:`passing_on_interrupts` says."""
    metrics.agent_handoff()
    proc: subprocess_cross_os.Process | None = None
    release = hold_ending_signals()
    try:
        proc = subprocess_cross_os.popen(
            argv, **({} if stdin is None else {"stdin": subprocess.PIPE})
        )
        release()
        try:
            with passing_on_interrupts(proc):
                if stdin is not None and proc.stdin is not None:
                    with suppress(BrokenPipeError):
                        proc.stdin.write(stdin)
                        proc.stdin.close()
                return wait_through_interrupts(proc)
        except KeyboardInterrupt:
            # It landed before ug passed interrupts on, so the child still decides whether it
            # ends, and ug doesn't leave it running.
            if proc.stdin is not None:
                with suppress(OSError):
                    proc.stdin.close()
            pass_on_interrupt(proc)
            with passing_on_interrupts(proc):
                return wait_through_interrupts(proc)
    except EndingSignal as ended:
        if proc is not None:
            end_child(proc, ended)
        raise
    finally:
        release()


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
    # Ctrl-C is delivered to the whole console group; let the child handle
    # it and report its own exit code rather than racing it.
    sys.exit(wait_through_interrupts(proc))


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
