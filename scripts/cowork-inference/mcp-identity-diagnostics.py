"""Compare connector startup environments without saving values or hashes."""

import ctypes
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

from ucode.mcp_proxy_runtime import _RUNTIME_ENV_KEYS
from ucode.os_compatibility import subprocess_cross_os as process

DEFAULT_KEYS = (
    ("APPDATA", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA", "PATH", "PROCESSOR_ARCHITECTURE")
    + ("SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "USERNAME", "USERPROFILE", "PROGRAMFILES")
    if os.name == "nt"
    else ("HOME", "LOGNAME", "PATH", "SHELL", "TERM", "USER")
)
MAX_ENV_BYTES = 1024 * 1024
MAX_PATH_COMPONENTS = 256
PUBLIC_PATH_COMPONENTS = {
    "/usr/local/bin": "usr_local_bin",
    "/usr/local/sbin": "usr_local_sbin",
    "/usr/bin": "usr_bin",
    "/bin": "bin",
    "/usr/sbin": "usr_sbin",
    "/sbin": "sbin",
    "/opt/homebrew/bin": "homebrew_bin",
    "/opt/homebrew/sbin": "homebrew_sbin",
    "/opt/local/bin": "macports_bin",
    "/opt/local/sbin": "macports_sbin",
}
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


def candidates(environment, configured):
    return {
        "fullEnvironment": {**environment, **configured},
        "defaultEnvironment": {
            **{key: environment[key] for key in DEFAULT_KEYS if key in environment},
            **configured,
        },
    }


def profile_candidates(profile, server_name, environment):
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
        return candidates(environment, configured)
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


def path_shape(path, caller_path):
    if not isinstance(path, str):
        return {"status": "unavailable", "components": [], "unknownCount": None}
    try:
        if len(os.fsencode(path)) > MAX_ENV_BYTES or (
            isinstance(caller_path, str) and len(os.fsencode(caller_path)) > MAX_ENV_BYTES
        ):
            return {"status": "unavailable", "components": [], "unknownCount": None}
    except UnicodeError:
        return {"status": "unavailable", "components": [], "unknownCount": None}
    parts = path.split(os.pathsep)
    caller = caller_path.split(os.pathsep) if isinstance(caller_path, str) else []
    if len(parts) > MAX_PATH_COMPONENTS or len(caller) > MAX_PATH_COMPONENTS:
        return {"status": "unavailable", "components": [], "unknownCount": None}
    components = []
    unknown = 0
    for part in parts:
        if part in PUBLIC_PATH_COMPONENTS:
            components.append({"system": PUBLIC_PATH_COMPONENTS[part]})
        elif not part:
            components.append({"empty": True})
        elif part in caller:
            components.append({"callerIndex": caller.index(part)})
        else:
            components.append({"unknown": True})
            unknown += 1
    return {"status": "available", "components": components, "unknownCount": unknown}


def process_start_path_matches(root_pid, actual):
    parent = process_environment(root_pid)
    if parent is None or "PATH" not in parent or "PATH" not in actual:
        return None
    return parent["PATH"] == actual["PATH"]


def shell_matches_account(actual, pid=None):
    if not actual.get("SHELL") or os.name != "posix":
        return None
    try:
        import pwd

        uid = os.getuid()
        if pid is not None:
            ps = shutil.which("ps")
            if not ps:
                return None
            result = process.run(
                [ps, "-p", str(pid), "-o", "uid="],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
            )
            if result.returncode or not result.stdout.strip().isdecimal():
                return None
            uid = int(result.stdout.strip())
        return actual["SHELL"] == pwd.getpwuid(uid).pw_shell
    except (ImportError, KeyError, OSError, subprocess.SubprocessError):
        return None


def path_matches_launchd(actual):
    if sys.platform != "darwin" or "PATH" not in actual:
        return None
    try:
        result = process.run(
            ["/bin/launchctl", "getenv", "PATH"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        if result.returncode or not result.stdout or len(result.stdout) > MAX_ENV_BYTES:
            return None
        return result.stdout.removesuffix("\n") == actual["PATH"]
    except (OSError, subprocess.SubprocessError):
        return None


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
        }
    return result
