"""Own one Desktop process across the sequential checks of a disposable CI job."""

import json
import os
import signal
import subprocess
import time

from ucode.os_compatibility import subprocess_cross_os as process

DESKTOP_EXECUTABLE = "/Applications/Claude.app/Contents/MacOS/Claude"


class DesktopExited(RuntimeError):
    pass


class RunningDesktop:
    def __init__(self, pid):
        if not isinstance(pid, int) or pid <= 1:
            raise ValueError("Invalid saved Desktop process")
        self.pid = pid

    def poll(self):
        result = process.run(
            ["/bin/ps", "-ww", "-p", str(self.pid), "-o", "command="],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 1:
            return 1
        if result.returncode:
            raise RuntimeError("Cannot inspect saved Desktop process")
        executable = result.stdout.strip().partition(" ")[0]
        return None if executable == DESKTOP_EXECUTABLE else 1

    def terminate(self):
        self._signal(signal.SIGTERM)

    def kill(self):
        self._signal(signal.SIGKILL)

    def _signal(self, sig):
        if self.poll() is None:
            try:
                os.kill(self.pid, sig)
            except ProcessLookupError:
                pass

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while self.poll() is None:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(DESKTOP_EXECUTABLE, timeout)
            time.sleep(0.2)
        return 1


class DesktopSession:
    def __init__(self, root):
        self.directory = root / "cowork-desktop-session"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.state_path = self.directory / "state.json"
        self.log_path = self.directory / "native.log"
        self.last_check = None
        self.vm_checkpoint = None

    def load(self):
        if not self.state_path.exists():
            return None
        state = json.loads(self.state_path.read_text())
        if not isinstance(state, dict):
            raise RuntimeError("Invalid saved Desktop session state")
        checkpoint = state.get("vmCheckpoint")
        if (
            not isinstance(checkpoint, dict)
            or checkpoint.get("status") not in {"checkpointed", "missing_at_checkpoint"}
            or type(checkpoint.get("offset")) is not int
            or checkpoint["offset"] < 0
            or not isinstance(checkpoint.get("prefixHash"), str)
        ):
            raise RuntimeError("Invalid saved Desktop VM checkpoint")
        self.vm_checkpoint = checkpoint
        self.last_check = state.get("lastCheck")
        if self.last_check is not None and (
            not isinstance(self.last_check, dict)
            or self.last_check.get("capability")
            not in {
                "inference",
                "file",
                "skill",
                "mcp",
                "routing-on",
                "routing-off",
            }
            or type(self.last_check.get("failed")) is not bool
            or type(self.last_check.get("idle")) is not bool
            or not isinstance(self.last_check.get("handoffId"), str)
            or len(self.last_check["handoffId"]) != 32
            or any(c not in "0123456789abcdef" for c in self.last_check["handoffId"])
        ):
            raise RuntimeError("Invalid saved Desktop handoff provenance")
        app = RunningDesktop(state["pid"])
        if app.poll() is not None:
            raise DesktopExited("Shared Desktop exited between checks")
        return app, checkpoint, state.get("mcpState")

    def save(self, app, checkpoint, mcp_state):
        state = {
            "pid": app.pid,
            "vmCheckpoint": checkpoint,
            "mcpState": mcp_state,
            "lastCheck": self.last_check,
        }
        temporary = self.state_path.with_suffix(".tmp")
        with os.fdopen(
            os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"
        ) as file:
            json.dump(state, file)
        temporary.replace(self.state_path)

    def clear(self):
        self.state_path.unlink(missing_ok=True)
