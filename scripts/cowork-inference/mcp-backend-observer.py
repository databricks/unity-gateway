"""Identify local MCP backends connected to a process tree without copying credentials."""

import itertools
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ucode.os_compatibility import subprocess_cross_os as process

MAX_PROCESSES = 256
MAX_ENDPOINTS = 256
REMOTE_LOOPBACK = re.compile(r"->(?:127\.0\.0\.1|\[::1\]):(\d+)(?:\s|$)")


def connected_backends(root_pid, home):
    lsof = shutil.which("lsof")
    ps = shutil.which("ps")
    if os.name != "posix" or not lsof or not ps or not home or type(root_pid) is not int:
        return {"status": "unavailable", "backends": []}
    try:
        result = process.run([ps, "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=2)
        if result.returncode:
            return {"status": "unavailable", "backends": []}
        children = {}
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and all(value.isdecimal() for value in fields):
                pid, parent = map(int, fields)
                children.setdefault(parent, []).append(pid)
        pending = [root_pid]
        pids = set()
        while pending:
            pid = pending.pop()
            if pid in pids:
                continue
            pids.add(pid)
            if len(pids) > MAX_PROCESSES:
                return {"status": "incomplete", "backends": []}
            pending.extend(children.get(pid, []))
        result = process.run(
            [
                lsof,
                "-nP",
                "-a",
                "-p",
                ",".join(map(str, sorted(pids))),
                "-iTCP",
                "-sTCP:ESTABLISHED",
                "-Fn",
            ],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode not in (0, 1):
            return {"status": "unavailable", "backends": []}
        clients_by_port = {}
        current_pid = None
        for line in result.stdout.splitlines():
            if line.startswith("p") and line[1:].isdecimal():
                current_pid = int(line[1:])
            elif line.startswith("n") and (match := REMOTE_LOOPBACK.search(line)):
                clients_by_port.setdefault(int(match.group(1)), set()).add(current_pid)
        ports = set(clients_by_port)
        root = Path(home) / ".ucode/mcp-proxy"
        endpoints = list(itertools.islice(root.glob("*/endpoint.json"), MAX_ENDPOINTS + 1))
        if len(endpoints) > MAX_ENDPOINTS:
            return {"status": "incomplete", "backends": []}
        backends = []
        for endpoint in endpoints:
            try:
                with endpoint.open("rb") as file:
                    metadata = json.loads(file.read(4096))
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(metadata, dict):
                continue
            pid, port = metadata.get("pid"), metadata.get("port")
            if type(pid) is int and pid > 1 and type(port) is int and port in ports:
                backends.append({"pid": pid, "port": port})
        observation = {"status": "observed", "backends": sorted(backends, key=lambda x: x["pid"])}
        return observation
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if type(exc).__name__ == "ProbeStopped":
            raise
        return {"status": "unavailable", "backends": []}


def compare_backends(warmups, desktop):
    if not isinstance(warmups, dict) or not isinstance(desktop, dict):
        return {"status": "unavailable"}
    if desktop.get("status") != "observed" or not isinstance(desktop.get("backends"), list):
        return {"status": "unavailable"}
    warmed = {
        (backend["pid"], backend["port"]): environment
        for environment, observation in warmups.items()
        if isinstance(observation, dict)
        and observation.get("status") == "observed"
        and isinstance(observation.get("backends"), list)
        for backend in observation.get("backends", [])
        if isinstance(backend, dict)
        and type(backend.get("pid")) is int
        and type(backend.get("port")) is int
    }
    if not warmed:
        return {"status": "unavailable"}
    observed = []
    for backend in desktop.get("backends", []):
        if not isinstance(backend, dict):
            continue
        if type(backend.get("pid")) is not int or type(backend.get("port")) is not int:
            continue
        observed.append({"pid": backend["pid"], "port": backend["port"]})
        if environment := warmed.get((backend["pid"], backend["port"])):
            return {"status": "matched", "warmEnvironment": environment, "backend": backend}
    return {"status": "not_observed", "desktopBackends": observed}


class StartupBackendSampler:
    def __init__(self, root_pid, home, warmups, *, timeout=60, interval=1):
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._result = {"status": "unavailable", "desktopPid": root_pid, "samples": 0}

        def sample():
            started = time.monotonic()
            samples = 0
            while not self._stop.is_set() and time.monotonic() - started < timeout:
                try:
                    observation = connected_backends(root_pid, home)
                    result = compare_backends(warmups, observation)
                except Exception:
                    observation = {}
                    result = {"status": "unavailable"}
                with self._lock:
                    if self._stop.is_set():
                        return
                    samples += 1
                    if (
                        result.get("status") == "matched"
                        or result.get("desktopBackends")
                        or not self._result.get("desktopBackends")
                    ):
                        self._result = {
                            **result,
                            "desktopPid": root_pid,
                            "samples": samples,
                            "elapsedSeconds": round(time.monotonic() - started, 3),
                        }
                    else:
                        self._result["samples"] = samples
                if (
                    result.get("status") in {"matched", "unavailable"}
                    or observation.get("status") == "incomplete"
                ):
                    return
                self._stop.wait(interval)

        threading.Thread(target=sample, daemon=True).start()

    def snapshot(self):
        with self._lock:
            return dict(self._result)

    def stop(self):
        with self._lock:
            self._stop.set()
            return dict(self._result)
