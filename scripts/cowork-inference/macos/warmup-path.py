"""Build the observed Desktop-like PATH without recording its contents."""

import os
import queue
import runpy
import signal
import subprocess
import threading
import time
from pathlib import Path

from ucode.os_compatibility import subprocess_cross_os as process

defer_stop_signals = runpy.run_path(str(Path(__file__).parents[1] / "signal-cleanup.py"))[
    "defer_stop_signals"
]
MARKER = b"\x1eUG-COWORK-PATH\x1f"
COMMAND = "command printf '\\036UG-COWORK-PATH\\037%s\\000' \"$PATH\""


def desktop_warmup_path(environment, *, timeout=5):
    try:
        import pwd

        shell = pwd.getpwuid(os.getuid()).pw_shell
        caller_path = environment.get("PATH")
        if not shell or not os.path.isabs(shell) or not caller_path:
            return None, "unavailable"
    except (ImportError, KeyError, OSError, ValueError):
        return None, "unavailable"
    child = None
    result = queue.Queue(maxsize=1)

    def read_output(stream):
        output = bytearray()
        try:
            while chunk := os.read(stream.fileno(), 4096):
                output.extend(chunk)
                if len(output) > 65536:
                    result.put(None)
                    return
            result.put(bytes(output))
        except OSError:
            result.put(None)

    try:
        try:
            with defer_stop_signals():
                child = process.popen(
                    [shell, "-lc", COMMAND],
                    env=dict(environment),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except (OSError, ValueError):
            return None, "unavailable"
        stream = child.stdout
        assert stream is not None
        threading.Thread(target=read_output, args=(stream,), daemon=True).start()
        deadline = time.monotonic() + timeout
        try:
            output = result.get(timeout=timeout)
            child.wait(timeout=max(0, deadline - time.monotonic()))
        except (queue.Empty, subprocess.TimeoutExpired):
            return None, "timeout"
        if child.returncode or output is None or output.count(MARKER) != 1:
            return None, "unavailable"
        raw, separator, _ = output.split(MARKER, 1)[1].partition(b"\0")
        if not separator or not raw or len(raw) > 16384:
            return None, "unavailable"
        parts = os.fsdecode(raw).split(os.pathsep) + caller_path.split(os.pathsep)
        if len(parts) > 256 or any(not os.path.isabs(part) for part in parts):
            return None, "unavailable"
        return os.pathsep.join(dict.fromkeys(parts)), "available"
    finally:
        if child is not None:
            with defer_stop_signals():
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait(timeout=2)
                if child.stdout is not None:
                    child.stdout.close()
