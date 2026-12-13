"""Identify local MCP backends connected to a process tree without copying credentials."""

import itertools
import json
import os
import re
import runpy
import shutil
import subprocess
import threading
import time
from pathlib import Path

from ucode.os_compatibility import subprocess_cross_os as process

MAX_PROCESSES = 256
MAX_ENDPOINTS = 256
REMOTE_LOOPBACK = re.compile(r"->(?:127\.0\.0\.1|\[::1\]):(\d+)(?:\s|$)")
identity = runpy.run_path(str(Path(__file__).parent / "mcp-identity-diagnostics.py"))


def connected_backends(root_pid, home, *, include_clients=False):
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
        if include_clients:
            observation["clients"] = [
                {"pid": pid, "backend": backend}
                for backend in backends
                for pid in sorted(p for p in clients_by_port[backend["port"]] if p is not None)
            ]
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
    def __init__(
        self,
        root_pid,
        home,
        warmups,
        *,
        references=None,
        warmup_cwd=None,
        caller_path=None,
        caller_environment=None,
        timeout=60,
        interval=1,
    ):
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._samples = 0
        self._result = {"status": "unavailable", "desktopPid": root_pid, "samples": 0}

        def sample():
            started = time.monotonic()
            diagnostics = None
            diagnostic_attempts = 0
            diagnostic_client = None
            while not self._stop.is_set() and time.monotonic() - started < timeout:
                observation = {}
                try:
                    observation = connected_backends(
                        root_pid, home, include_clients=references is not None
                    )
                    result = compare_backends(warmups, observation)
                except Exception:
                    result = {"status": "unavailable"}
                clients = observation.get("clients", [])
                client = next(
                    (
                        item
                        for item in clients
                        if result.get("status") != "matched"
                        or item["backend"] == result.get("backend")
                    ),
                    None,
                )
                if client is not None and client != diagnostic_client:
                    diagnostics, diagnostic_attempts, diagnostic_client = None, 0, client
                elif client is None and result.get("status") == "matched":
                    diagnostics, diagnostic_attempts, diagnostic_client = None, 0, None
                with self._lock:
                    if self._stop.is_set():
                        return
                    self._samples += 1
                    if (
                        result.get("status") == "matched"
                        or result.get("desktopBackends")
                        or not self._result.get("desktopBackends")
                    ):
                        self._result = {
                            **result,
                            "desktopPid": root_pid,
                            "samples": self._samples,
                            "elapsedSeconds": round(time.monotonic() - started, 3),
                            "identityDiagnostics": diagnostics
                            or {
                                "status": "unavailable",
                                "reason": "process_inspection"
                                if diagnostic_attempts
                                else "pending"
                                if references is not None and client is not None
                                else "matching_client_not_observed"
                                if references is not None and result.get("status") == "matched"
                                else "client_not_observed"
                                if references is not None
                                else "reference_unavailable",
                            },
                        }
                    else:
                        self._result["samples"] = self._samples
                if references is not None and diagnostics is None and client is not None:
                    try:
                        diagnostic_attempts += 1
                        actual = identity["process_environment"](client["pid"])
                        if actual is not None:
                            shell_matches = identity["shell_matches_account"](actual, client["pid"])
                            diagnostics = {
                                "status": "available",
                                "clientPid": client["pid"],
                                "backend": client["backend"],
                                "elapsedSeconds": round(time.monotonic() - started, 3),
                                "externalBearerCommand": identity["external_bearer_command"](
                                    actual
                                ),
                                "cwdInIdentity": identity["cwd_in_identity"](actual),
                                "cwdMatchesWarmup": identity["cwd_matches"](
                                    client["pid"], warmup_cwd
                                )
                                if warmup_cwd is not None
                                else None,
                                "relayPathShape": identity["path_shape"](
                                    actual.get("PATH"), caller_path
                                ),
                                "desktopStartPathMatchesRelay": identity[
                                    "process_start_path_matches"
                                ](root_pid, actual),
                                "relayShellMatchesAccount": shell_matches,
                                "unknownPathSources": identity["unknown_path_sources"](
                                    actual.get("PATH"), caller_path
                                ),
                                "relayPathMatchesLaunchd": identity["path_matches_launchd"](actual),
                                "processStartEnvironment": identity["compare_start_environments"](
                                    actual, references
                                ),
                            }
                            with self._lock:
                                if self._stop.is_set():
                                    return
                                self._result["identityDiagnostics"] = dict(diagnostics)
                            try:
                                diagnostics["shellPathCandidates"] = identity[
                                    "compare_shell_paths"
                                ](
                                    actual.get("PATH"),
                                    caller_environment,
                                    shell_matches is True
                                    and identity["shell_matches_account"](actual) is True,
                                    self._stop,
                                )
                            except Exception:
                                diagnostics["shellPathCandidates"] = {
                                    "status": "unavailable",
                                    "candidates": {},
                                }
                        elif diagnostic_attempts >= 3 or result.get("status") == "matched":
                            diagnostics = {"status": "unavailable", "reason": "process_inspection"}
                    except Exception:
                        diagnostics = {"status": "unavailable", "reason": "process_inspection"}
                    with self._lock:
                        if self._stop.is_set():
                            return
                        if diagnostics is not None:
                            self._result["identityDiagnostics"] = diagnostics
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
