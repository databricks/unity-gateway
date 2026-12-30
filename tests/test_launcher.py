"""Tests for the cross-platform agent launcher (issue #173)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tests.integration.utils.harness import WindowsJob, process_group_options, stop_process
from ucode import launcher

_HANDOFF_RUNTIMES = ("console", "gui") if os.name == "nt" else ("console",)
_HANDOFF_INPUT = b"\x00synthetic-input\xff"
_HANDOFF_STDOUT = b"\x00synthetic-stdout\xfe"
_HANDOFF_STDERR = b"\xffsynthetic-stderr\x00"


def _bytes_summary(data):
    return {"count": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _real_handoff_summary(
    tmp_path,
    runtime,
    exit_code,
    *,
    merged=False,
    closed=False,
    through_launcher=True,
    absent=(),
):
    child_runtime = Path(sys.executable)
    if runtime == "gui":
        child_runtime = child_runtime.with_name("pythonw.exe")
    summary = {
        "prerequisite_present": child_runtime.is_file(),
        "timed_out": False,
        "cleanup_complete": True,
        "returncode": None,
        "stdout": _bytes_summary(b""),
        "stderr": _bytes_summary(b""),
        "stdout_exact": False,
        "stderr_exact": False,
        "child_receipt": {},
        "closed_descriptor_count": 0,
        "launcher_sha256": None,
    }
    if not summary["prerequisite_present"]:
        return summary
    child = tmp_path / "child.py"
    parent = tmp_path / "handoff.py"
    child_receipt = tmp_path / "child-receipt.json"
    parent_receipt = tmp_path / "parent-receipt.json"
    child.write_text(
        textwrap.dedent(f"""\
        import errno, hashlib, json, os, sys
        from pathlib import Path
        code = int(sys.argv[1])
        receipt = Path(sys.argv[2])
        closed = sys.argv[3] == "closed"
        absent = tuple(map(int, sys.argv[3].split(":")[1:]))
        if closed:
            receipt.write_text(json.dumps({{"exit_requested": code}}))
            os._exit(code)
        if os.name == "nt":
            import msvcrt
            for fd in (0, 1, 2):
                if fd not in absent:
                    msvcrt.setmode(fd, os.O_BINARY)
        eof = True
        if 0 in absent:
            try:
                data = os.read(0, 1)
            except OSError as error:
                if error.errno != errno.EBADF:
                    raise
                data = b""
                eof = False
        else:
            data = sys.stdin.buffer.read()
        receipt.write_text(json.dumps({{"input_count": len(data), "input_sha256": hashlib.sha256(data).hexdigest(), "eof": eof}}))
        if data != (b"" if 0 in absent else {_HANDOFF_INPUT!r}):
            os._exit(91)
        for fd, output in ((1, {_HANDOFF_STDOUT!r}), (2, {_HANDOFF_STDERR!r})):
            try:
                os.write(fd, output)
            except OSError as error:
                if os.name == "nt" or fd not in absent or error.errno != errno.EBADF:
                    raise
        os._exit(code)
        """)
    )
    parent.write_text(
        textwrap.dedent("""\
        import errno, hashlib, json, os, sys
        from pathlib import Path
        from ucode import launcher
        mode, receipt = sys.argv[1:3]
        source_hash = hashlib.sha256(Path(launcher.__file__).read_bytes()).hexdigest()
        count = 0
        absent = (0, 1, 2) if mode == "closed" else tuple(map(int, mode.split(":")[1:]))
        if absent:
            for fd in absent:
                stream = (sys.stdin, sys.stdout, sys.stderr)[fd]
                if stream is not None:
                    stream.close()
            for fd in absent:
                try:
                    os.close(fd)
                except OSError as error:
                    if error.errno != errno.EBADF:
                        raise
            for fd in absent:
                try:
                    os.fstat(fd)
                except OSError as error:
                    if error.errno != errno.EBADF:
                        raise
                    count += 1
        Path(receipt).write_text(json.dumps({"closed_descriptor_count": count, "launcher_sha256": source_hash}))
        launcher.exec_or_spawn(sys.argv[3:])
        """)
    )
    mode = "closed" if closed else ":".join(("streams", *(str(fd) for fd in absent)))
    argv = [
        str(child_runtime if closed else Path(sys.executable)),
        str(parent),
        mode,
        str(parent_receipt),
        str(child_runtime),
        str(child),
        str(exit_code),
        str(child_receipt),
        mode,
    ]
    if not through_launcher:
        argv = argv[4:]
    job = WindowsJob() if os.name == "nt" else None
    proc = None
    completed = False
    output, error_output = b"", b""
    try:
        start = job.popen if job else subprocess.Popen
        proc = start(
            argv,
            stdin=subprocess.DEVNULL if closed else subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
            **process_group_options(),
        )
        try:
            output, error_output = proc.communicate(None if closed else _HANDOFF_INPUT, timeout=15)
            completed = True
        except subprocess.TimeoutExpired:
            summary["timed_out"] = True
    finally:
        if job:
            try:
                job.close()
            except (OSError, subprocess.TimeoutExpired):
                summary["cleanup_complete"] = False
        if proc is not None:
            try:
                stop_process(proc)
                if not completed:
                    output, error_output = proc.communicate(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                summary["cleanup_complete"] = False
            summary["returncode"] = proc.returncode
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        summary["cleanup_complete"] = False
    summary["stdout"] = _bytes_summary(output or b"")
    summary["stderr"] = _bytes_summary(error_output or b"")
    expected_output = b"" if closed or 1 in absent else _HANDOFF_STDOUT
    if merged and not closed and 2 not in absent:
        expected_output += _HANDOFF_STDERR
    expected_error = b"" if closed or merged or 2 in absent else _HANDOFF_STDERR
    summary["stdout_exact"] = (output or b"") == expected_output
    summary["stderr_exact"] = (error_output or b"") == expected_error
    for path, target in ((child_receipt, "child_receipt"), (parent_receipt, "parent")):
        try:
            with path.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                continue
            value = json.loads(raw)
        except (OSError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        if target == "parent":
            count = value.get("closed_descriptor_count")
            if type(count) is int and 0 <= count <= 3:
                summary["closed_descriptor_count"] = count
            digest = value.get("launcher_sha256")
            if (
                isinstance(digest, str)
                and len(digest) == 64
                and all(character in "0123456789abcdef" for character in digest)
            ):
                summary["launcher_sha256"] = digest
        elif closed:
            code = value.get("exit_requested")
            if type(code) is int and code in {0, 7}:
                summary[target] = {"exit_requested": code}
        else:
            count, digest, eof = (
                value.get("input_count"),
                value.get("input_sha256"),
                value.get("eof"),
            )
            if (
                type(count) is int
                and 0 <= count <= 4096
                and isinstance(digest, str)
                and len(digest) == 64
                and all(character in "0123456789abcdef" for character in digest)
                and type(eof) is bool
            ):
                summary[target] = {"input_count": count, "input_sha256": digest, "eof": eof}
    return summary


@pytest.mark.flaky(reruns=0)
@pytest.mark.parametrize("runtime", _HANDOFF_RUNTIMES)
def test_standard_runtime_stdio_fixture_with_explicit_pipes(tmp_path, runtime):
    summary = _real_handoff_summary(tmp_path, runtime, 0, through_launcher=False)
    assert summary["prerequisite_present"], (
        "Standard Windows pythonw.exe is required for GUI handoff"
    )
    assert summary == {
        "prerequisite_present": True,
        "timed_out": False,
        "cleanup_complete": True,
        "returncode": 0,
        "stdout": _bytes_summary(_HANDOFF_STDOUT),
        "stderr": _bytes_summary(_HANDOFF_STDERR),
        "stdout_exact": True,
        "stderr_exact": True,
        "child_receipt": {
            "input_count": len(_HANDOFF_INPUT),
            "input_sha256": hashlib.sha256(_HANDOFF_INPUT).hexdigest(),
            "eof": True,
        },
        "closed_descriptor_count": 0,
        "launcher_sha256": None,
    }


@pytest.mark.flaky(reruns=0)
@pytest.mark.parametrize("runtime", _HANDOFF_RUNTIMES)
@pytest.mark.parametrize("exit_code", [0, 7], ids=["exit0", "exit7"])
@pytest.mark.parametrize("merged", [False, True], ids=["separate", "merged"])
def test_real_process_handoff_preserves_binary_stdio(tmp_path, runtime, exit_code, merged):
    summary = _real_handoff_summary(tmp_path, runtime, exit_code, merged=merged)
    assert summary["prerequisite_present"], (
        "Standard Windows pythonw.exe is required for GUI handoff"
    )
    assert summary == {
        "prerequisite_present": True,
        "timed_out": False,
        "cleanup_complete": True,
        "returncode": exit_code,
        "stdout": _bytes_summary(_HANDOFF_STDOUT + _HANDOFF_STDERR if merged else _HANDOFF_STDOUT),
        "stderr": _bytes_summary(b"" if merged else _HANDOFF_STDERR),
        "stdout_exact": True,
        "stderr_exact": True,
        "child_receipt": {
            "input_count": len(_HANDOFF_INPUT),
            "input_sha256": hashlib.sha256(_HANDOFF_INPUT).hexdigest(),
            "eof": True,
        },
        "closed_descriptor_count": 0,
        "launcher_sha256": hashlib.sha256(Path(launcher.__file__).read_bytes()).hexdigest(),
    }


@pytest.mark.flaky(reruns=0)
@pytest.mark.parametrize("runtime", _HANDOFF_RUNTIMES)
@pytest.mark.parametrize("exit_code", [0, 7], ids=["exit0", "exit7"])
def test_real_process_handoff_preserves_status_with_closed_standard_streams(
    tmp_path, runtime, exit_code
):
    summary = _real_handoff_summary(tmp_path, runtime, exit_code, closed=True)
    assert summary["prerequisite_present"], (
        "Standard Windows pythonw.exe is required for GUI handoff"
    )
    assert summary == {
        "prerequisite_present": True,
        "timed_out": False,
        "cleanup_complete": True,
        "returncode": exit_code,
        "stdout": _bytes_summary(b""),
        "stderr": _bytes_summary(b""),
        "stdout_exact": True,
        "stderr_exact": True,
        "child_receipt": {"exit_requested": exit_code},
        "closed_descriptor_count": 3,
        "launcher_sha256": hashlib.sha256(Path(launcher.__file__).read_bytes()).hexdigest(),
    }


@pytest.mark.flaky(reruns=0)
@pytest.mark.parametrize("runtime", _HANDOFF_RUNTIMES)
@pytest.mark.parametrize("exit_code", [0, 7], ids=["exit0", "exit7"])
@pytest.mark.parametrize(
    "absent",
    [(0,), (1,), (2,), (0, 1), (0, 2), (1, 2)],
    ids=["stdin", "stdout", "stderr", "stdin-stdout", "stdin-stderr", "stdout-stderr"],
)
def test_real_process_handoff_preserves_available_standard_streams(
    tmp_path, runtime, exit_code, absent
):
    summary = _real_handoff_summary(tmp_path, runtime, exit_code, absent=absent)
    assert summary["prerequisite_present"], (
        "Standard Windows pythonw.exe is required for GUI handoff"
    )
    expected_input = b"" if 0 in absent else _HANDOFF_INPUT
    expected_stdout = b"" if 1 in absent else _HANDOFF_STDOUT
    expected_stderr = b"" if 2 in absent else _HANDOFF_STDERR
    assert summary == {
        "prerequisite_present": True,
        "timed_out": False,
        "cleanup_complete": True,
        "returncode": exit_code,
        "stdout": _bytes_summary(expected_stdout),
        "stderr": _bytes_summary(expected_stderr),
        "stdout_exact": True,
        "stderr_exact": True,
        "child_receipt": {
            "input_count": len(expected_input),
            "input_sha256": hashlib.sha256(expected_input).hexdigest(),
            "eof": 0 not in absent or os.name == "nt",
        },
        "closed_descriptor_count": len(absent),
        "launcher_sha256": hashlib.sha256(Path(launcher.__file__).read_bytes()).hexdigest(),
    }


@pytest.mark.flaky(reruns=0)
@pytest.mark.parametrize("descriptor", [0, 1, 2], ids=["stdin", "stdout", "stderr"])
@pytest.mark.parametrize("error_number", [errno.EIO, errno.EACCES], ids=["io", "access"])
def test_windows_handoff_propagates_standard_descriptor_query_errors(descriptor, error_number):
    error = OSError(error_number, "synthetic descriptor query failure")

    def query(fd):
        if fd == descriptor:
            raise error

    # The native fstat error boundary needs deterministic faults; the launcher stays real.
    with (
        patch.object(launcher.os, "name", "nt"),
        patch.object(launcher.os, "fstat", side_effect=query),
        patch.object(launcher.subprocess_cross_os, "popen") as popen,
        pytest.raises(OSError) as caught,
    ):
        launcher.exec_or_spawn([sys.executable, "-c", "raise SystemExit(0)"])
    assert caught.value is error
    popen.assert_not_called()


class TestExecOrSpawn:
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
        popen.assert_called_once_with(
            ["claude.exe", "--settings", "x"], stdin=0, stdout=1, stderr=2
        )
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

        popen.assert_called_once_with(argv, stdin=0, stdout=1, stderr=2)
        assert exc.value.code == 0

    def test_windows_keyboard_interrupt_forwards_sigint(self):
        proc = MagicMock()
        # First wait() is interrupted; after forwarding SIGINT the child exits 130.
        proc.wait.side_effect = [KeyboardInterrupt(), 130]
        with (
            patch.object(launcher.os, "name", "nt"),
            patch.object(launcher.subprocess_cross_os, "popen", return_value=proc),
        ):
            with pytest.raises(SystemExit) as exc:
                launcher.exec_or_spawn(["claude.exe"])
        proc.send_signal.assert_called_once_with(launcher.signal.SIGINT)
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
        popen.assert_called_once_with([shim, "--model", "m"], stdin=0, stdout=1, stderr=2)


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
