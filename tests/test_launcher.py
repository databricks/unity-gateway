"""Tests for the cross-platform agent launcher (issue #173)."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, Mock, patch

import pytest

from ucode import launcher
from ucode.constants import CLAUDE_SUMMARIES_FLAG, CLAUDE_SUMMARIES_ORIGINAL

# Child code that waits for the ready file named by its last argument, and exits 9 if the
# test never writes it.
WAIT_FOR_READY_FILE = (
    "deadline = time.monotonic() + 10\n"
    "while not pathlib.Path(sys.argv[-1]).exists():\n"
    "    if time.monotonic() > deadline:\n"
    "        sys.exit(9)\n"
    "    time.sleep(0.01)\n"
)


class TestExecOrSpawn:
    @pytest.mark.parametrize(
        ("marker", "expected"),
        [("null", None), (None, "1"), ("{}", "1"), ('"bad\\u0000value"', None)],
    )
    def test_summary_cleanup_preserves_user_environment(self, monkeypatch, marker, expected):
        monkeypatch.setenv(CLAUDE_SUMMARIES_FLAG, "1")
        if marker is None:
            monkeypatch.delenv(CLAUDE_SUMMARIES_ORIGINAL, raising=False)
        else:
            monkeypatch.setenv(CLAUDE_SUMMARIES_ORIGINAL, marker)
        with launcher.restore_inherited_summary_setting():
            assert os.environ.get(CLAUDE_SUMMARIES_FLAG) == expected
        assert os.environ.get(CLAUDE_SUMMARIES_FLAG) == "1"
        assert os.environ.get(CLAUDE_SUMMARIES_ORIGINAL) == marker

    def test_posix_uses_execvp(self):
        # On POSIX the agent process replaces ucode via execvp — no Popen.
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.os, "execvp") as execvp,
            patch.object(launcher.subprocess_cross_os, "popen") as popen,
        ):
            launcher.exec_or_spawn(["claude", "--settings", "x"])
        execvp.assert_called_once_with("claude", ["claude", "--settings", "x"])
        popen.assert_not_called()

    def test_quiet_startup_is_not_inherited_by_the_agent(self, monkeypatch):
        # Quiet startup hides ug's own status output only; the agent (and any ug it runs)
        # must print normally.
        monkeypatch.setenv("UCODE_QUIET_STARTUP", "1")
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.os, "execvp") as execvp,
        ):
            launcher.exec_or_spawn(["claude"])
        execvp.assert_called_once()
        assert "UCODE_QUIET_STARTUP" not in os.environ

    def test_windows_spawns_and_waits(self):
        # On Windows there is no real exec; we must spawn + wait so the parent
        # shell does not resume and corrupt the terminal (issue #173).
        proc = MagicMock()
        proc.wait.return_value = 0
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.os, "execvp") as execvp,
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["claude.exe", "--settings", "x"])
        execvp.assert_not_called()
        popen.assert_called_once_with(["claude.exe", "--settings", "x"])
        proc.wait.assert_called_once()
        assert exc.value.code == 0

    def test_windows_propagates_child_exit_code(self):
        proc = MagicMock()
        proc.wait.return_value = 42
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc),
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["claude.exe"])
        assert exc.value.code == 42

    def test_windows_passes_prompt_metacharacters_without_a_shell(self):
        proc = MagicMock()
        proc.wait.return_value = 0
        prompt = 'keep "quotes" & pipes | and %PATH% literal'
        argv = [r"C:\Program Files\Claude\claude.exe", "--print", prompt]
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(argv)

        popen.assert_called_once_with(argv)
        assert exc.value.code == 0

    def test_windows_waits_through_ctrl_c_without_resending_it(self):
        # The console already sent each Ctrl+C to the child, and Windows send_signal has no
        # SIGINT, so ug waits on until the child exits on its own.
        proc = MagicMock()
        proc.wait.side_effect = [KeyboardInterrupt(), KeyboardInterrupt(), 130]
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc),
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["claude.exe"])
        proc.send_signal.assert_not_called()
        assert proc.wait.call_count == 3
        assert exc.value.code == 130

    def test_windows_spawns_resolved_npm_shim(self):
        proc = MagicMock()
        proc.wait.return_value = 0
        shim = r"C:\Users\me\AppData\Roaming\npm\codex.CMD"
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os.shutil, "which", return_value=shim),
            patch.object(
                launcher.subprocess_cross_os.subprocess, "Popen", return_value=proc
            ) as popen,
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["codex", "--model", "m"])

        assert exc.value.code == 0
        popen.assert_called_once_with([shim, "--model", "m"])


class TestSpawnDetached:
    def test_posix_spawns_detached_without_waiting(self, monkeypatch):
        monkeypatch.setenv("UCODE_QUIET_STARTUP", "1")
        proc = MagicMock()
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
            patch.object(launcher.metrics, "agent_handoff") as handoff,
        ):
            launcher.spawn_detached(["/Applications/Cursor.app/Contents/MacOS/Cursor"])

        proc.wait.assert_not_called()
        handoff.assert_called_once()
        popen.assert_called_once()
        args, kwargs = popen.call_args
        assert args == (["/Applications/Cursor.app/Contents/MacOS/Cursor"],)
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["close_fds"] is True
        assert kwargs["start_new_session"] is True
        assert "creationflags" not in kwargs
        assert "UCODE_QUIET_STARTUP" not in kwargs["env"]
        assert os.environ.get("UCODE_QUIET_STARTUP") == "1"

    def test_windows_uses_detached_process_flags_and_passes_custom_env(self):
        proc = MagicMock()
        custom_env = {"FOO": "bar", "UCODE_QUIET_STARTUP": "1"}
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess, "DETACHED_PROCESS", 0x00000008, create=True),
            patch.object(launcher.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc) as popen,
            patch.object(launcher.metrics, "agent_handoff") as handoff,
        ):
            launcher.spawn_detached([r"C:\Cursor\Cursor.exe", "."], env=custom_env)

        proc.wait.assert_not_called()
        handoff.assert_called_once()
        args, kwargs = popen.call_args
        assert args == ([r"C:\Cursor\Cursor.exe", "."],)
        assert kwargs["stdin"] is subprocess.DEVNULL
        assert kwargs["stdout"] is subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.DEVNULL
        assert kwargs["close_fds"] is True
        assert kwargs["creationflags"] == (0x00000008 | 0x00000200)
        assert "start_new_session" not in kwargs
        assert kwargs["env"] == {"FOO": "bar"}
        assert custom_env["UCODE_QUIET_STARTUP"] == "1"

    def test_os_error_skips_handoff_metric(self):
        with (
            patch.object(launcher.os, "name", "posix"),
            patch.object(launcher.subprocess_cross_os, "popen", side_effect=OSError("bad binary")),
            patch.object(launcher.metrics, "agent_handoff") as handoff,
        ):
            with pytest.raises(OSError, match="bad binary"):
                launcher.spawn_detached(["/nonexistent/cursor"])
        handoff.assert_not_called()


class TestExitLikeChild:
    @pytest.mark.skipif(os.name == "nt", reason="POSIX signal deaths")
    @pytest.mark.parametrize("signum", ["SIGTERM", "SIGKILL"])
    def test_ug_dies_of_the_signal_that_ended_the_child(self, signum):
        # SIGKILL, as from the OOM killer, can't have its handler reset.
        number = int(getattr(signal, signum))
        child = f"from ucode import launcher\nlauncher.exit_like_child(-{number})\n"

        result = subprocess.run([sys.executable, "-c", child], timeout=60, check=False)

        assert result.returncode == -number

    @pytest.mark.skipif(os.name == "nt", reason="POSIX signal deaths")
    @pytest.mark.parametrize("signum", ["SIGQUIT", "SIGSEGV", "SIGABRT"])
    def test_a_core_dumping_signal_gives_its_shell_status_without_a_core(self, signum):
        number = int(getattr(signal, signum))
        child = f"from ucode import launcher\nlauncher.exit_like_child(-{number})\n"

        result = subprocess.run([sys.executable, "-c", child], timeout=60, check=False)

        assert result.returncode == 128 + number

    def test_ug_exits_with_the_childs_status(self):
        with pytest.raises(SystemExit) as exit_info:
            launcher.exit_like_child(3)

        assert exit_info.value.code == 3


@pytest.mark.skipif(os.name == "nt", reason="POSIX ending signals")
class TestUnwindsEndingSignals:
    @pytest.mark.parametrize("lands", ["setting", "restoring"])
    def test_a_signal_as_the_handlers_change_still_ends_ug_of_it(self, monkeypatch, lands):
        # The terminal can close just as Claude exits, while ug restores its handlers.
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))
        watched = [signum for signum in launcher.ENDING_SIGNALS if not launcher.ignored(signum)]
        if len(watched) < 2:
            pytest.skip("needs two ending signals that aren't ignored")
        originals = {signum: signal.getsignal(signum) for signum in watched}
        set_handler = signal.signal
        launched = []
        restored = set()
        sent = []

        # Whatever order ug sets and restores them in, the signal lands on one still handled.
        def signal_once(signum, handler):
            previous = set_handler(signum, handler)
            if launched:
                restored.add(signum)
            if not sent:
                if lands == "setting" and not launched and handler is not originals[signum]:
                    sent.append(signum)
                elif lands == "restoring" and launched:
                    sent.append(next(other for other in watched if other not in restored))
                if sent:
                    os.kill(os.getpid(), sent[0])
            return previous

        monkeypatch.setattr(signal, "signal", signal_once)
        try:
            with pytest.raises(SystemExit, match="died"):
                launcher.unwinds_ending_signals(lambda: launched.append(True))()
        finally:
            for signum, handler in originals.items():
                set_handler(signum, handler)

        launcher.exit_like_child.assert_called_once_with(-sent[0])
        assert launched == ([] if lands == "setting" else [True])
        assert {signum: signal.getsignal(signum) for signum in watched} == originals

    @pytest.mark.parametrize("signum", ["SIGTERM", "SIGHUP", "SIGQUIT"])
    def test_cleanup_runs_before_ug_dies_of_the_signal(self, tmp_path, signum):
        # The directory stands in for a launch's settings, which hold header values.
        child = (
            "import os, signal, sys, tempfile, time\n"
            "from ucode import launcher\n"
            "@launcher.unwinds_ending_signals\n"
            "def launch():\n"
            "    with tempfile.TemporaryDirectory(dir=sys.argv[1]) as directory:\n"
            "        print(directory, flush=True)\n"
            f"        os.kill(os.getpid(), signal.{signum})\n"
            "        time.sleep(20)\n"
            "launch()\n"
        )

        parent = tmp_path / "launches"
        parent.mkdir()

        result = subprocess.run(
            [sys.executable, "-c", child, str(parent)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

        number = int(getattr(signal, signum))
        assert result.returncode == (
            128 + number if number in launcher.CORE_DUMPING_SIGNALS else -number
        )
        assert result.stdout.strip()
        assert not list(parent.iterdir())

    def test_a_second_signal_does_not_cut_the_cleanup_short(self, monkeypatch):
        cleaned = []
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))

        @launcher.unwinds_ending_signals
        def launch():
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)
            finally:
                os.kill(os.getpid(), signal.SIGHUP)
                cleaned.append(True)

        before = signal.getsignal(signal.SIGTERM)
        with pytest.raises(SystemExit):
            launch()

        assert cleaned == [True]
        launcher.exit_like_child.assert_called_once_with(-signal.SIGTERM)
        assert signal.getsignal(signal.SIGTERM) is before

    def test_a_launch_that_ends_normally_keeps_its_result(self):
        before = signal.getsignal(signal.SIGHUP)

        assert launcher.unwinds_ending_signals(lambda: 3)() == 3
        assert signal.getsignal(signal.SIGHUP) is before

    def test_outside_the_main_thread_it_installs_nothing(self):
        results = []
        thread = threading.Thread(
            target=lambda: results.append(launcher.unwinds_ending_signals(lambda: 4)())
        )
        thread.start()
        thread.join()

        assert results == [4]

    @pytest.mark.parametrize("swallowed", [False, True], ids=["cleanup-raises", "swallowed"])
    def test_ug_dies_of_the_signal_whatever_its_cleanup_does(self, monkeypatch, swallowed):
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))

        @launcher.unwinds_ending_signals
        def launch():
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(5)
            except launcher.EndingSignal:
                if not swallowed:
                    raise
                return "kept running"
            finally:
                if not swallowed:
                    raise RuntimeError("cleanup failed")

        with pytest.raises(SystemExit):
            launch()

        launcher.exit_like_child.assert_called_once_with(-signal.SIGTERM)

    def test_an_ignored_signal_stays_ignored(self):
        # Under `nohup`, SIGHUP arrives ignored; a launch mustn't let the terminal's hangup end it.
        child = (
            "import os, signal\n"
            "from ucode import launcher\n"
            "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
            "@launcher.unwinds_ending_signals\n"
            "def launch():\n"
            "    os.kill(os.getpid(), signal.SIGHUP)\n"
            "    return signal.getsignal(signal.SIGHUP) is signal.SIG_IGN\n"
            "print(launch())\n"
        )

        result = subprocess.run(
            [sys.executable, "-c", child], capture_output=True, text=True, timeout=60, check=False
        )

        assert (result.returncode, result.stdout.strip()) == (0, "True")

    @pytest.mark.parametrize("from_terminal", [False, True], ids=["sent-to-ug", "terminal"])
    def test_ctrl_backslash_from_the_terminal_is_not_passed_on_again(
        self, monkeypatch, from_terminal
    ):
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))
        monkeypatch.setattr(launcher, "interrupt_from_terminal", lambda: from_terminal)
        caught = []

        @launcher.unwinds_ending_signals
        def launch():
            try:
                os.kill(os.getpid(), signal.SIGQUIT)
                time.sleep(5)
            except launcher.EndingSignal as ended:
                caught.append(ended.from_terminal)
                raise

        with pytest.raises(SystemExit):
            launch()

        assert caught == [from_terminal]

    def test_a_signal_while_the_child_starts_waits_until_the_launch_holds_it(self, monkeypatch):
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))
        steps = []

        @launcher.unwinds_ending_signals
        def launch():
            release = launcher.hold_ending_signals()
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.2)  # time for the handler to run
                steps.append("started")
                release()
                steps.append("not ended")
            except launcher.EndingSignal as ended:
                steps.append(ended.signum)
                raise
            finally:
                release()

        with pytest.raises(SystemExit):
            launch()

        assert steps == ["started", signal.SIGTERM]
        assert not launcher._HELD_ENDING_SIGNALS

    def test_a_launch_that_fails_to_start_its_child_still_dies_of_a_held_signal(self, monkeypatch):
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))

        @launcher.unwinds_ending_signals
        def launch():
            release = launcher.hold_ending_signals()
            try:
                os.kill(os.getpid(), signal.SIGTERM)
                time.sleep(0.2)
                raise FileNotFoundError("claude")
            finally:
                release()

        with pytest.raises(SystemExit):
            launch()

        launcher.exit_like_child.assert_called_once_with(-signal.SIGTERM)
        assert not launcher._HELD_ENDING_SIGNALS


class TestInterruptFromTerminal:
    @pytest.mark.skipif(os.name == "nt", reason="POSIX controlling terminals")
    @pytest.mark.parametrize("with_terminal", [True, False], ids=["foreground", "no-terminal"])
    def test_an_interrupt_is_from_the_terminal_only_in_its_foreground(self, with_terminal):
        import pty

        controller, terminal = pty.openpty()
        # A new session has no controlling terminal until its leader opens one.
        child = (
            "import os, sys\n"
            "from ucode import launcher\n"
            "if sys.argv[1]:\n"
            "    os.close(os.open(sys.argv[1], os.O_RDWR))\n"
            "    try:\n"
            "        import fcntl, termios\n"
            "        fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
            "    except (AttributeError, OSError):\n"
            "        pass\n"
            "print(launcher.interrupt_from_terminal())\n"
        )
        try:
            result = subprocess.run(
                [sys.executable, "-c", child, os.ttyname(terminal) if with_terminal else ""],
                stdin=terminal if with_terminal else subprocess.DEVNULL,
                capture_output=True,
                text=True,
                start_new_session=True,
                timeout=60,
                check=True,
            )
        finally:
            os.close(terminal)
            os.close(controller)

        assert result.stdout.strip() == str(with_terminal)


@pytest.mark.skipif(os.name == "nt", reason="POSIX ending signals")
class TestEndChild:
    @pytest.mark.parametrize("as_pid", [False, True], ids=["process", "pid"])
    def test_the_child_gets_the_signal_and_is_reaped(self, as_pid):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])

        launcher.end_child(proc.pid if as_pid else proc, launcher.EndingSignal(signal.SIGTERM))

        if as_pid:
            with pytest.raises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)
        else:
            assert proc.returncode == -signal.SIGTERM

    @pytest.mark.parametrize("as_pid", [False, True], ids=["process", "pid"])
    def test_a_child_that_does_not_stop_is_killed(self, monkeypatch, as_pid):
        monkeypatch.setattr(launcher, "ENDING_GRACE_SECONDS", 0.5)
        child = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE)
        assert proc.stdout is not None
        proc.stdout.readline()
        started = time.monotonic()

        launcher.end_child(proc.pid if as_pid else proc, launcher.EndingSignal(signal.SIGTERM))

        assert time.monotonic() - started < 10
        if as_pid:
            with pytest.raises(ChildProcessError):
                os.waitpid(proc.pid, os.WNOHANG)
        else:
            assert proc.returncode == -signal.SIGKILL
        proc.stdout.close()

    @pytest.mark.parametrize(
        "own_session", [False, True], ids=["shares-ugs-group", "own-pty-session"]
    )
    def test_a_terminal_signal_goes_on_only_to_a_child_outside_ugs_group(
        self, monkeypatch, own_session
    ):
        # The terminal sends Ctrl+\ to ug's group; a child in a PTY of its own never got it.
        monkeypatch.setattr(launcher, "ENDING_GRACE_SECONDS", 0.5)
        child = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGQUIT, lambda *_: sys.exit(3))\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child], stdout=subprocess.PIPE, start_new_session=own_session
        )
        assert proc.stdout is not None
        proc.stdout.readline()

        launcher.end_child(proc, launcher.EndingSignal(signal.SIGQUIT, from_terminal=True))

        # ug sends nothing to a child in its group, so that one outlasts the grace period.
        assert proc.returncode == (3 if own_session else -signal.SIGKILL)
        proc.stdout.close()

    def test_a_ctrl_c_in_the_grace_period_goes_on_to_the_child(self, monkeypatch):
        monkeypatch.setattr(launcher, "ENDING_GRACE_SECONDS", 5)
        monkeypatch.setattr(launcher, "interrupt_from_terminal", lambda: False)
        child = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "signal.signal(signal.SIGINT, lambda *_: sys.exit(4))\n"
            "print('ready', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen([sys.executable, "-c", child], stdout=subprocess.PIPE)
        assert proc.stdout is not None
        proc.stdout.readline()
        interrupt = threading.Timer(0.3, os.kill, (os.getpid(), signal.SIGINT))
        interrupt.start()

        try:
            launcher.end_child(proc, launcher.EndingSignal(signal.SIGTERM))
        except KeyboardInterrupt:
            pytest.fail("the Ctrl+C ended ug without reaching the child")

        interrupt.join()
        assert proc.returncode == 4
        proc.stdout.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX signals and process groups")
class TestSpawnAndWait:
    def test_the_child_gets_its_stdin_and_ug_its_status(self):
        child = "import sys; sys.exit(len(sys.stdin.read()))"

        assert launcher.spawn_and_wait([sys.executable, "-c", child], stdin=b"hello") == 5

    def test_an_ending_signal_reaches_the_child_before_it_unwinds_ug(self, monkeypatch, tmp_path):
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))
        marker = tmp_path / "ended"
        # The child asks for ug's SIGTERM, which only a launch that ends it hands back.
        child = (
            "import os, pathlib, signal, sys, time\n"
            "def ended(*_):\n"
            "    pathlib.Path(sys.argv[1]).touch()\n"
            "    sys.exit(7)\n"
            "signal.signal(signal.SIGTERM, ended)\n"
            "os.kill(os.getppid(), signal.SIGTERM)\n"
            "time.sleep(20)\n"
        )

        with pytest.raises(SystemExit):
            launcher.unwinds_ending_signals(launcher.spawn_and_wait)(
                [sys.executable, "-c", child, str(marker)]
            )

        assert marker.exists()
        launcher.exit_like_child.assert_called_once_with(-signal.SIGTERM)

    def test_a_signal_as_the_child_starts_still_ends_it(self, monkeypatch, tmp_path):
        monkeypatch.setattr(launcher, "exit_like_child", Mock(side_effect=SystemExit("died")))
        marker = tmp_path / "ended"
        child = (
            "import pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *_: pathlib.Path(sys.argv[1]).touch())\n"
            "print('ready', flush=True)\n"
            "time.sleep(1)\n"
        )
        popen = launcher.subprocess_cross_os.popen
        started = []

        def popen_then_signal(argv, **kwargs):
            proc = popen(argv, stdout=subprocess.PIPE, **kwargs)
            started.append(proc)
            proc.stdout.readline()
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.2)  # ug gets it before the launch holds the child
            return proc

        monkeypatch.setattr(launcher.subprocess_cross_os, "popen", popen_then_signal)

        with pytest.raises(SystemExit):
            launcher.unwinds_ending_signals(launcher.spawn_and_wait)(
                [sys.executable, "-c", child, str(marker)]
            )

        assert marker.exists()
        started[0].stdout.close()

    def test_an_ignored_hangup_stays_ignored_for_the_child(self):
        # Under `nohup`, closing the terminal must end neither ug nor Claude.
        child = "import signal, sys\nsys.exit(signal.getsignal(signal.SIGHUP) is signal.SIG_IGN)\n"
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            returncode = launcher.unwinds_ending_signals(launcher.spawn_and_wait)(
                [sys.executable, "-c", child]
            )
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        finally:
            signal.signal(signal.SIGHUP, previous)

        assert returncode == 1

    @pytest.mark.parametrize(
        ("from_terminal", "own_session", "resent"),
        [(True, False, 0), (False, False, 1), (True, True, 1)],
        ids=["terminal-ctrl-c", "sigint-to-ug-alone", "own-pty-session"],
    )
    def test_an_interrupt_reaches_the_child_once(
        self, monkeypatch, tmp_path, from_terminal, own_session, resent
    ):
        # The child stands in for whoever interrupts ug and counts what ug sends on; a
        # terminal's Ctrl+C would have reached a child in ug's group directly.
        monkeypatch.setattr(launcher, "interrupt_from_terminal", lambda: from_terminal)
        # It interrupts ug only once ug passes interrupts on, then stops as soon as the
        # expected signal arrives, or waits a while to see none does.
        ready = tmp_path / "ready"
        child = (
            "import os, pathlib, signal, sys, time\n"
            "received = []\n"
            "signal.signal(signal.SIGINT, lambda *_: received.append(1))\n"
            f"{WAIT_FOR_READY_FILE}"
            "os.kill(int(sys.argv[1]), signal.SIGINT)\n"
            f"deadline = time.monotonic() + {5 if resent else 0.5}\n"
            f"while time.monotonic() < deadline and len(received) < {resent or 2}:\n"
            "    time.sleep(0.02)\n"
            "time.sleep(0.2)  # a second one would arrive by now\n"
            "sys.exit(len(received))\n"
        )
        before = signal.getsignal(signal.SIGINT)
        proc = subprocess.Popen(
            [sys.executable, "-c", child, str(os.getpid()), str(ready)],
            start_new_session=own_session,
        )

        with launcher.passing_on_interrupts(proc):
            ready.touch()
            returncode = proc.wait()

        assert returncode == resent
        assert signal.getsignal(signal.SIGINT) is before

    def test_a_ctrl_c_before_ug_passes_interrupts_on_still_reaches_the_child(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(launcher, "interrupt_from_terminal", lambda: False)
        ready = tmp_path / "ready"
        child = (
            "import pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGINT, lambda *_: sys.exit(4))\n"
            "pathlib.Path(sys.argv[1]).touch()\n"
            "time.sleep(20)\n"
        )
        passing_on_interrupts = launcher.passing_on_interrupts
        interrupted = []

        # The Ctrl+C lands once the child runs, before ug's handler is in place.
        def interrupted_first(proc):
            if not interrupted:
                interrupted.append(True)
                deadline = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(5)
            return passing_on_interrupts(proc)

        monkeypatch.setattr(launcher, "passing_on_interrupts", interrupted_first)

        assert launcher.spawn_and_wait([sys.executable, "-c", child, str(ready)]) == 4

    def test_spawn_and_wait_passes_interrupts_on(self, monkeypatch, tmp_path):
        monkeypatch.setattr(launcher, "interrupt_from_terminal", lambda: False)
        ready = tmp_path / "ready"
        child = (
            "import os, pathlib, signal, sys, time\n"
            "signal.signal(signal.SIGINT, lambda *_: sys.exit(4))\n"
            f"{WAIT_FOR_READY_FILE}"
            "os.kill(os.getppid(), signal.SIGINT)\n"
            "time.sleep(20)\n"
        )
        passing_on_interrupts = launcher.passing_on_interrupts

        @contextlib.contextmanager
        def then_ready(proc):
            with passing_on_interrupts(proc):
                ready.touch()
                yield

        monkeypatch.setattr(launcher, "passing_on_interrupts", then_ready)

        assert launcher.spawn_and_wait([sys.executable, "-c", child, str(ready)]) == 4
