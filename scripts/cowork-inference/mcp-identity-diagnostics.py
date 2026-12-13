"""Compare connector startup environments without saving values or hashes."""

import ctypes
import json
import os
import queue
import runpy
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from ucode.mcp_proxy_runtime import _RUNTIME_ENV_KEYS
from ucode.os_compatibility import subprocess_cross_os as process

defer_stop_signals = runpy.run_path(str(Path(__file__).parent / "signal-cleanup.py"))[
    "defer_stop_signals"
]

DEFAULT_KEYS = (
    ("APPDATA", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATH", "PROCESSOR_ARCHITECTURE")
    + ("SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "USERNAME", "USERPROFILE", "PROGRAMFILES")
    if os.name == "nt"
    else ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
)
MAX_ENV_BYTES = 1024 * 1024
MAX_SHELL_OUTPUT_BYTES = 65536
MAX_SHELL_PATH_BYTES = 16384
SHELL_PATH_MARKER = b"\x1eUG-COWORK-LOGIN-PATH\x1f"
SHELL_PATH_COMMAND = "command printf '\\036UG-COWORK-LOGIN-PATH\\037%s\\000' \"$PATH\""
REPORTABLE_KEYS = _RUNTIME_ENV_KEYS | {
    "DATABRICKS_AUTH_TYPE",
    "DATABRICKS_BEARER",
    "DATABRICKS_BEARER_COMMAND",
    "DATABRICKS_CLIENT_ID",
    "DATABRICKS_CLIENT_SECRET",
    "DATABRICKS_CONFIG_FILE",
    "DATABRICKS_CONFIG_PROFILE",
    "DATABRICKS_HOST",
    "DATABRICKS_TOKEN",
}


def _entries_to_environment(entries):
    result = {}
    for entry in entries:
        if b"=" not in entry:
            continue
        key, value = entry.split(b"=", 1)
        if key:
            result[os.fsdecode(key)] = os.fsdecode(value)
    return result


def _darwin_environment(data):
    if len(data) < 4:
        raise ValueError("short process metadata")
    argc = struct.unpack_from("=i", data)[0]
    if argc < 0 or argc > 65536:
        raise ValueError("invalid process arguments")
    end = data.find(b"\0", 4)
    if end < 0:
        raise ValueError("missing executable")
    position = end + 1
    while position < len(data) and data[position] == 0:
        position += 1
    for _ in range(argc):
        end = data.find(b"\0", position)
        if end < 0:
            raise ValueError("incomplete process arguments")
        position = end + 1
    return _entries_to_environment(data[position:].split(b"\0"))


def process_environment(pid):
    try:
        if sys.platform.startswith("linux"):
            with (Path("/proc") / str(pid) / "environ").open("rb") as file:
                data = file.read(MAX_ENV_BYTES + 1)
            if len(data) > MAX_ENV_BYTES:
                return None
            return _entries_to_environment(data.split(b"\0")) or None
        if sys.platform != "darwin":
            return None
        libc = ctypes.CDLL(None, use_errno=True)
        mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
        size = ctypes.c_size_t()
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) or size.value > MAX_ENV_BYTES:
            return None
        data = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, data, ctypes.byref(size), None, 0):
            return None
        return _darwin_environment(data.raw[: size.value]) or None
    except (OSError, ValueError, OverflowError):
        return None


def candidates(environment, configured, *, default_path=None, include_default=True):
    result = {
        "fullEnvironment": {**environment, **configured},
    }
    if include_default:
        minimal = {key: environment[key] for key in DEFAULT_KEYS if key in environment}
        if default_path is not None:
            minimal["PATH"] = default_path
        result["defaultEnvironment"] = {**minimal, **configured}
    return result


def profile_candidates(
    profile, server_name, environment, *, default_path=None, include_default=True
):
    try:
        with Path(profile).open("rb") as file:
            raw = file.read(MAX_ENV_BYTES + 1)
        if len(raw) > MAX_ENV_BYTES:
            return None
        data = json.loads(raw.decode("utf-8-sig"))
        server = next(s for s in data["managedMcpServers"] if s.get("name") == server_name)
        configured = server.get("env") or {}
        if not isinstance(configured, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in configured.items()
        ):
            return None
        return candidates(
            environment, configured, default_path=default_path, include_default=include_default
        )
    except (OSError, ValueError, KeyError, TypeError, StopIteration, AttributeError) as exc:
        if type(exc).__name__ == "ProbeStopped":
            raise
        return None


def _identity_environment(environment):
    external = bool(environment.get("DATABRICKS_BEARER_COMMAND", "").strip())
    return {
        key: value
        for key, value in environment.items()
        if not key.startswith(("OTEL_", "COPILOT_OTEL_"))
        and (key != "UG_HEADERS" or external)
        and (external or key in _RUNTIME_ENV_KEYS or key.startswith(("DATABRICKS_", "XDG_")))
    }


def external_bearer_command(environment):
    return bool(environment.get("DATABRICKS_BEARER_COMMAND", "").strip())


def configured_login_shell():
    import pwd

    return pwd.getpwuid(os.getuid()).pw_shell


def login_shell_path(environment, *, timeout=5):
    if os.name != "posix":
        return None, {"status": "unavailable", "reason": "unsupported"}
    try:
        shell = configured_login_shell()
        if not shell or not os.path.isabs(shell):
            return None, {"status": "unavailable", "reason": "invalid_shell"}
        child = process.popen(
            [shell, "-ilc", SHELL_PATH_COMMAND],
            env=dict(environment),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, KeyError, ImportError, ValueError) as exc:
        if type(exc).__name__ == "ProbeStopped":
            raise
        return None, {"status": "unavailable", "reason": "launch_failed"}
    output_stream = child.stdout
    assert output_stream is not None
    outcome = queue.Queue(maxsize=1)

    def read_output():
        output = bytearray()
        try:
            while chunk := os.read(output_stream.fileno(), 4096):
                output.extend(chunk)
                if len(output) > MAX_SHELL_OUTPUT_BYTES:
                    outcome.put(("output_limit", None))
                    return
            outcome.put(("read", bytes(output)))
        except OSError:
            outcome.put(("read_error", None))

    threading.Thread(target=read_output, daemon=True).start()
    started = time.monotonic()
    completed = False
    try:
        try:
            status, output = outcome.get(timeout=timeout)
            if status != "read":
                return None, {"status": "unavailable", "reason": status}
            child.wait(timeout=max(0, timeout - (time.monotonic() - started)))
            completed = True
        except (queue.Empty, subprocess.TimeoutExpired):
            return None, {"status": "unavailable", "reason": "timeout"}
        if child.returncode:
            return None, {"status": "unavailable", "reason": "shell_failed"}
        if output is None or output.count(SHELL_PATH_MARKER) != 1:
            return None, {"status": "unavailable", "reason": "invalid_output"}
        candidate, separator, _ = output.split(SHELL_PATH_MARKER, 1)[1].partition(b"\0")
        if not separator or not candidate or len(candidate) > MAX_SHELL_PATH_BYTES:
            return None, {"status": "unavailable", "reason": "invalid_output"}
        return os.fsdecode(candidate), {"status": "available", "source": "configured_login_shell"}
    finally:
        with defer_stop_signals():
            if not completed:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if child.poll() is None:
                child.wait(timeout=2)
            output_stream.close()


def cwd_in_identity(environment):
    environment = _identity_environment(environment)
    relative_configuration = any(
        environment.get(name) and not os.path.isabs(environment[name])
        for name in (
            "DATABRICKS_CONFIG_FILE",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
        )
    ) or any(not os.path.isabs(part) for part in environment.get("PATH", "").split(os.pathsep))
    return bool(environment.get("DATABRICKS_BEARER_COMMAND") or relative_configuration)


def cwd_matches(pid, expected):
    try:
        if sys.platform.startswith("linux"):
            return os.readlink(Path("/proc") / str(pid) / "cwd") == expected
        lsof = shutil.which("lsof")
        if sys.platform != "darwin" or not lsof:
            return None
        result = process.run(
            [lsof, "-nP", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode:
            return None
        paths = [line[1:] for line in result.stdout.splitlines() if line.startswith("n")]
        return paths[0] == expected if len(paths) == 1 else None
    except (OSError, subprocess.SubprocessError):
        return None


def current_cwd():
    try:
        return os.getcwd()
    except OSError as exc:
        if type(exc).__name__ == "ProbeStopped":
            raise
        return None


def compare_start_environments(actual, references):
    actual = _identity_environment(actual)
    result = {}
    for name, reference in references.items():
        expected = _identity_environment(reference)
        differing = {
            key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key)
        }
        result[name] = {
            "differentKeys": sorted(differing & REPORTABLE_KEYS),
            "otherDifferenceCount": len(differing - REPORTABLE_KEYS),
            "externalBearerCommand": external_bearer_command(reference),
            "cwdInIdentity": cwd_in_identity(reference),
            "pathMatches": actual.get("PATH") == expected.get("PATH")
            if "PATH" in actual and "PATH" in expected
            else None,
        }
    return result
