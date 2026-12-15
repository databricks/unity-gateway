"""ug's one per-user background service: every always-on loopback listener ug needs, on one port.

The OS starts ``ug background-service`` at login and restarts it when it fails: a systemd user unit on
Linux, a LaunchAgent on macOS and a Task Scheduler logon task on Windows. A feature never installs
a service of its own: it registers a :class:`Listener` with :func:`enable` (a path prefix and an
entry point that builds the listener's request server) and removes it with :func:`disable`. The
service runs while any listener is registered.

All listeners share one loopback port, chosen once outside every OS's ephemeral port range and
saved. Each connection goes to the listener whose prefix its first request path starts with, and
a later request on the same connection for another listener gets 421, so the client retries it on
a new connection. Prefixes never overlap. Before any listener sees a request, the service checks
that it is addressed to ``127.0.0.1:<port>``, carries no browser ``Origin``, and comes from a
process of the user the service runs as (another local user, or a lookup that fails, gets a 400
that says so). It adds only ``/ug-background/health``, which proves to ug's own commands that the port
is held by this user's service and lists the listeners it runs.

The service files carry a marker, so ug only ever replaces or removes one it wrote.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import os
import plistlib
import random
import secrets
import socket
import socketserver
import sys
import threading
import time
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from subprocess import CalledProcessError, list2cmdline
from typing import Any, Literal, cast
from urllib.parse import parse_qs
from xml.sax.saxutils import escape

from ucode import config_io
from ucode.config_io import atomic_write_json, write_text_file
from ucode.custom_oauth import CUSTOM_OAUTH_CLI_ENV_VAR
from ucode.managed_files import OS, current_os
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)

MARKER = "# Managed by unity-gateway; do not edit."


# Settings a service started by the OS doesn't inherit from the configuring shell. The home and
# config folders keep it reading the ug state configure wrote, even from another HOME.
SERVICE_ENV = (
    "HOME",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "COPILOT_HOME",
    "DATABRICKS_CONFIG_FILE",
    "DATABRICKS_AUTH_STORAGE",
    CUSTOM_OAUTH_CLI_ENV_VAR,
    *(
        name
        for proxy in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")
        for name in (proxy, proxy.lower())
    ),
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "UG_TLS_TRUST_STORE",
)


@dataclass(frozen=True)
class BackgroundService:
    # The LaunchAgent label and Task Scheduler task name.
    label: str
    # The systemd user unit, e.g. ``ug-example.service``.
    unit: str


def service_path(service: BackgroundService) -> Path:
    if current_os() is OS.MACOS:
        return Path.home() / "Library" / "LaunchAgents" / f"{service.label}.plist"
    if current_os() is OS.WINDOWS:
        # Task Scheduler keeps its own copy; this one records ownership and changes.
        return config_io.APP_DIR / f"{service.label}.xml"
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home.expanduser() / "systemd" / "user" / service.unit


def ug_argv(subcommand: list[str]) -> list[str]:
    """How the service starts ``ug <subcommand>``."""
    if current_os() is OS.WINDOWS:
        # pythonw runs it without a console window that closing would kill. A logon task carries no
        # environment, so the profile folders configure used are set before ug's modules load.
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        folders = {
            name: os.environ[name]
            for name in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "COPILOT_HOME")
            if os.environ.get(name)
        }
        bootstrap = (
            f"import os, sys; os.environ.update({folders!r}); "
            f"sys.argv = ['ug', *{subcommand!r}]; from ucode.cli import main; main()"
        )
        return [str(pythonw if pythonw.is_file() else sys.executable), "-c", bootstrap]
    from ucode.databricks import ug_binary

    ug_path = ug_binary()
    if not os.path.isabs(ug_path):
        raise RuntimeError(
            "Could not resolve an absolute ug executable for ug's background service."
        )
    return [ug_path, *subcommand]


def service_env() -> dict[str, str]:
    """The configuring shell's settings that the service needs after login."""
    env = {}
    for name in ("PATH", *SERVICE_ENV):
        value = os.environ.get(name)
        if name == "DATABRICKS_CONFIG_FILE" and value:
            value = str(Path(value).expanduser().absolute())
        if value:
            env[name] = value
    return env


def _systemctl_env() -> dict[str, str] | None:
    """This environment, with the user manager's runtime folder when a shell without a login
    session (e.g. ``sudo -u``, a CI runner) didn't set it."""
    getuid = getattr(os, "getuid", None)
    if current_os() is not OS.LINUX or getuid is None or os.environ.get("XDG_RUNTIME_DIR"):
        return None
    runtime = Path(f"/run/user/{getuid()}")
    return {**os.environ, "XDG_RUNTIME_DIR": str(runtime)} if (runtime / "bus").exists() else None


def _run(argv: list[str], *, check: bool = True) -> bool:
    try:
        env = _systemctl_env() if argv[:1] == ["systemctl"] else None
        subprocess_cross_os.run(
            argv, check=True, capture_output=True, text=True, **({"env": env} if env else {})
        )
    except CalledProcessError as exc:
        if not check:
            return False
        raise RuntimeError(f"{' '.join(argv)} failed: {exc.stderr}") from exc
    except OSError as exc:
        raise RuntimeError(f"{' '.join(argv)} failed: {exc}") from exc
    return True


def _read(path: Path) -> str:
    # UTF-16 is the encoding Task Scheduler exports and the only one schtasks documents reading.
    return path.read_text(encoding="utf-16" if current_os() is OS.WINDOWS else "utf-8")


def _write_private(path: Path, text: str) -> None:
    write_text_file(path, text)
    # A proxy setting in the environment may carry credentials.
    path.chmod(0o600)


def installed(service: BackgroundService) -> bool:
    path = service_path(service)
    try:
        return path.is_file() and not path.is_symlink() and MARKER in _read(path)
    except (OSError, UnicodeError):
        return False


def _systemd_quote(value: str, *, exec_start: bool = False) -> str:
    if any(char in value for char in "\r\n"):
        raise ValueError("systemd unit values cannot contain newlines")
    escaped = value.replace("%", "%%")
    if exec_start:
        escaped = escaped.replace("$", "$$")
    escaped = escaped.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _unit_text(argv: list[str], env: dict[str, str]) -> str:
    lines = [
        MARKER,
        "[Unit]",
        # Keep restarting however often it fails; the app's built-in turns need it.
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        # systemd expands `$` in ExecStart arguments but never in the executable path.
        "ExecStart="
        + " ".join(
            [_systemd_quote(argv[0]), *(_systemd_quote(a, exec_start=True) for a in argv[1:])]
        ),
        "Restart=on-failure",
        "RestartSec=5s",
    ]
    lines.extend(f"Environment={_systemd_quote(f'{name}={value}')}" for name, value in env.items())
    lines.extend(["", "[Install]", "WantedBy=default.target", ""])
    return "\n".join(lines)


def _plist_text(service: BackgroundService, argv: list[str], env: dict[str, str]) -> str:
    plist = plistlib.dumps(
        {
            "Label": service.label,
            "ProgramArguments": argv,
            "EnvironmentVariables": env,
            "RunAtLoad": True,
            # Restart only after a failure; nothing left to run exits cleanly.
            "KeepAlive": {"SuccessfulExit": False},
        }
    ).decode("utf-8")
    return plist.replace("<plist", f"<!-- {MARKER} -->\n<plist", 1)


def _windows_account() -> str:
    """This process's account as ``DOMAIN\\user``: from the environment, else from Windows, so an
    environment without USERNAME (e.g. a test harness) still installs the task."""
    user = "\\".join(filter(None, (os.environ.get("USERDOMAIN"), os.environ.get("USERNAME"))))
    if sys.platform != "win32" or user:
        return user
    import ctypes

    size = ctypes.c_ulong(512)
    buffer = ctypes.create_unicode_buffer(size.value)
    name_sam_compatible = 2
    if ctypes.WinDLL("secur32").GetUserNameExW(name_sam_compatible, buffer, ctypes.byref(size)):
        return buffer.value
    return ""


def _task_text(argv: list[str]) -> str:
    # A non-admin may only register a logon trigger for their own account.
    user = _windows_account()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{MARKER}</Description></RegistrationInfo>
  <Triggers><LogonTrigger><UserId>{escape(user)}</UserId></LogonTrigger></Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(argv[0])}</Command>
      <Arguments>{escape(list2cmdline(argv[1:]))}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def _wait_unloaded(target: str, timeout: float = 5.0) -> None:
    # bootout returns before launchd has torn the agent down, and a bootstrap before then fails.
    deadline = time.monotonic() + timeout
    while _run(["launchctl", "print", target], check=False) and time.monotonic() < deadline:
        time.sleep(0.1)


def ensure(
    service: BackgroundService,
    argv: list[str],
    *,
    restart: bool = False,
    env: dict[str, str] | None = None,
) -> None:
    """Install ``service`` to run ``argv`` at login with ``env`` (default: this shell's
    :func:`service_env`) and make sure it runs now. A changed definition or ``restart`` restarts a
    running one; otherwise a running one is left alone."""
    path = service_path(service)
    if path.is_symlink():
        raise RuntimeError(f"Refusing to replace a symlinked service file: {path}")
    if path.exists() and not installed(service):
        raise RuntimeError(f"Refusing to replace an unmanaged service file: {path}")
    env = service_env() if env is None else env
    if current_os() is OS.MACOS:
        text = _plist_text(service, argv, env)
        changed = not path.is_file() or _read(path) != text
        if changed:
            _write_private(path, text)
        target = f"gui/{os.getuid()}/{service.label}"
        loaded = _run(["launchctl", "print", target], check=False)
        if loaded and (changed or restart):
            # A loaded agent keeps its old definition; only a reload reads the new plist.
            _run(["launchctl", "bootout", target])
            _wait_unloaded(target)
            loaded = False
        if not loaded:
            _run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)])
        return
    if current_os() is OS.WINDOWS:
        text = _task_text(argv)
        changed = not path.is_file() or _read(path) != text
        if changed:
            write_text_file(path, text, encoding="utf-16")
        task = ["/TN", service.label]
        if changed or not _run(["schtasks", "/Query", *task], check=False):
            # /Create /F leaves a running task on its old command line, so end it first.
            _run(["schtasks", "/End", *task], check=False)
            _run(["schtasks", "/Create", *task, "/XML", str(path), "/F"])
        elif restart:
            _run(["schtasks", "/End", *task], check=False)
        # IgnoreNew keeps this from starting a second one next to a running one.
        _run(["schtasks", "/Run", *task])
        return
    text = _unit_text(argv, env)
    if path.is_file() and _read(path) == text:
        _run(["systemctl", "--user", "enable", service.unit])
        _run(["systemctl", "--user", "restart" if restart else "start", service.unit])
        return
    _write_private(path, text)
    # A unit outside the user manager's search path (another XDG_CONFIG_HOME) needs linking in.
    _run(["systemctl", "--user", "link", str(path)], check=False)
    _run(["systemctl", "--user", "daemon-reload"])
    _run(["systemctl", "--user", "enable", service.unit])
    _run(["systemctl", "--user", "restart", service.unit])


def _service_probe_status() -> ProbeResult:
    return probe()[0]


def _raise_if_service_still_running() -> None:
    if _service_probe_status() in ("ours", "stale"):
        raise RuntimeError("ug's background service is still running after the stop request.")


def _launchd_job_loaded(target: str) -> bool:
    try:
        return _run(["launchctl", "print", target])
    except RuntimeError as exc:
        if "could not find service" in str(exc).casefold():
            return False
        raise


def _windows_task_missing(error: RuntimeError) -> bool:
    message = str(error).casefold()
    return "cannot find the file specified" in message or "cannot find the task" in message


def remove(service: BackgroundService, *, require_stopped: bool = False) -> bool:
    """Stop and remove ``service`` if ug installed it; returns whether it did."""
    path = service_path(service)
    if path.is_symlink():
        raise RuntimeError(f"Refusing to remove a symlinked service file: {path}")
    if not installed(service):
        if require_stopped:
            _raise_if_service_still_running()
        return False
    if current_os() is OS.MACOS:
        target = f"gui/{os.getuid()}/{service.label}"
        if require_stopped:
            if _launchd_job_loaded(target):
                _run(["launchctl", "bootout", target])
                _wait_unloaded(target)
                if _launchd_job_loaded(target):
                    raise RuntimeError(f"launchd service {service.label} is still loaded.")
            _raise_if_service_still_running()
        else:
            _run(["launchctl", "bootout", target], check=False)
        path.unlink(missing_ok=True)
        return True
    if current_os() is OS.WINDOWS:
        task = ["/TN", service.label]
        if require_stopped:
            try:
                _run(["schtasks", "/Query", *task])
            except RuntimeError as exc:
                if not _windows_task_missing(exc):
                    raise
                _raise_if_service_still_running()
                path.unlink(missing_ok=True)
                return True
            stopped = _run(["schtasks", "/End", *task], check=False)
            status = _service_probe_status()
            if status in ("ours", "stale") or (not stopped and status != "down"):
                raise RuntimeError(f"Could not verify that scheduled task {service.label} stopped.")
            _run(["schtasks", "/Delete", *task, "/F"])
        else:
            _run(["schtasks", "/End", *task], check=False)
            _run(["schtasks", "/Delete", *task, "/F"], check=False)
        path.unlink(missing_ok=True)
        return True
    if require_stopped:
        _run(["systemctl", "--user", "disable", "--now", service.unit])
        _raise_if_service_still_running()
        unit_text = _read(path)
        path.unlink(missing_ok=True)
        try:
            _run(["systemctl", "--user", "daemon-reload"])
        except Exception:  # noqa: BLE001 -- restore the retryable service definition on failure.
            _write_private(path, unit_text)
            raise
        return True
    _run(["systemctl", "--user", "disable", "--now", service.unit], check=False)
    path.unlink(missing_ok=True)
    _run(["systemctl", "--user", "daemon-reload"], check=False)
    return True


SERVICE = BackgroundService(label="com.databricks.ug-background", unit="ug-background.service")
# Services earlier ug versions installed for one feature each; their features migrate off them.
LEGACY_SERVICES = (
    BackgroundService(label="com.databricks.ug-codex-otel", unit="ug-codex-otel.service"),
)
# The service under its earlier name. It is moved to SERVICE on the same port, so the URLs the
# agents were given stay valid.
RENAMED_SERVICE = BackgroundService(label="com.databricks.ug-login", unit="ug-login.service")
PORT_ENV = "UG_BACKGROUND_SERVICE_PORT"
_RENAMED_PORT_ENV = "UG_LOGIN_SERVICE_PORT"
# Claude's MDM relay uses a stable endpoint while other listeners keep the service's saved port.
CLAUDE_RELAY_FIXED_PORT = 24863
# Below every OS's ephemeral range (Linux 32768-60999, macOS and Windows 49152-65535).
PORT_RANGE = range(20000, 32768)
_RESERVED_PREFIX = "/ug-background/"
_HEALTH_PATH = "/ug-background/health"
_RENAMED_HEALTH_PATH = "/ug-login/health"
_PEEK_LIMIT = 8192
_OTHER_USER_MESSAGE = (
    "This port is Unity Gateway's background service for another user of this machine, and it serves "
    "only that user. If GitHub Copilot sends you here, ask your administrator to remove "
    "copilotInferenceUrl from GitHub Copilot's managed settings, or use this machine with that "
    "user's account."
)
_PEEK_TIMEOUT_S = 10.0

ProbeResult = Literal["ours", "stale", "other", "down"]


@dataclass(frozen=True)
class Listener:
    """One always-on loopback listener in ug's background service.

    ``entrypoint`` (``"ucode.<module>:<function>"``) is called as ``function(args, port)`` in the
    service and returns an unbound request server (``socketserver.BaseServer``) whose handler
    serves the listener's requests. With ``strip_prefix``, the handler sees paths without the
    prefix."""

    name: str
    prefix: str
    entrypoint: str
    args: dict[str, Any] = field(default_factory=dict)
    strip_prefix: bool = False
    # The workspace the listener selects: one process holds one selection per host.
    host: str | None = None
    workspace_id: str | None = None
    # Paths outside the prefix that the listener also serves, matched exactly and never stripped.
    exact_paths: list[str] = field(default_factory=list)
    # How `ug status` and `ug doctor` name it.
    display: str = ""
    # A listener can share the service process while exposing a stable machine-managed endpoint.
    fixed_port: int | None = None

    def serves(self, path: str) -> bool:
        return path.startswith(self.prefix) or path in self.exact_paths


def config_path() -> Path:
    return config_io.APP_DIR / "background-service.json"


@contextmanager
def _configuration_lock():
    config_io.APP_DIR.mkdir(parents=True, exist_ok=True)
    with (config_io.APP_DIR / "background-service.lock").open("a+b") as lock_file:
        acquire_exclusive_file_lock(lock_file)
        try:
            yield
        finally:
            release_file_lock(lock_file)


def _renamed_config_path() -> Path:
    return config_io.APP_DIR / "login-service.json"


def log_path() -> Path:
    """Where the service's output goes when the OS gives it none (Windows)."""
    return config_io.APP_DIR / "background-service.log"


def _load() -> dict[str, Any]:
    path = config_path()
    if not path.exists() and _renamed_config_path().exists():
        path = _renamed_config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(config: dict[str, Any]) -> None:
    path = config_path()
    atomic_write_json(path, config)
    if os.name != "nt":
        path.chmod(0o600)
    _renamed_config_path().unlink(missing_ok=True)


def _move_renamed_config() -> None:
    renamed = _renamed_config_path()
    if not renamed.exists():
        return
    if config_path().exists():
        renamed.unlink()
    else:
        os.replace(renamed, config_path())


def _stop(service: BackgroundService) -> None:
    """Stop ``service`` and keep its definition, so :func:`_start` can bring it back."""
    if current_os() is OS.MACOS:
        target = f"gui/{os.getuid()}/{service.label}"
        _run(["launchctl", "bootout", target], check=False)
        _wait_unloaded(target)
    elif current_os() is OS.WINDOWS:
        _run(["schtasks", "/End", "/TN", service.label], check=False)
    else:
        _run(["systemctl", "--user", "stop", service.unit], check=False)


def _start(service: BackgroundService) -> None:
    if current_os() is OS.MACOS:
        _run(
            ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(service_path(service))],
            check=False,
        )
    elif current_os() is OS.WINDOWS:
        _run(["schtasks", "/Run", "/TN", service.label], check=False)
    else:
        _run(["systemctl", "--user", "start", service.unit], check=False)


def migrate_renamed() -> None:
    """Move a service an earlier ug installed as ``ug-login`` to :data:`SERVICE`, keeping its
    config and port. The old one is removed only once the new one answers; if it doesn't, the old
    one is started again and this raises RuntimeError."""
    _move_renamed_config()
    if not installed(RENAMED_SERVICE):
        return
    registered = listeners()
    if not registered or port() is None:
        remove(RENAMED_SERVICE)
        return
    # Both would bind the same port.
    _stop(RENAMED_SERVICE)
    try:
        ensure(SERVICE, _service_argv(), restart=True, env=_saved_env())
        state = wait_until_up(next(iter(registered)), timeout=15.0)
    except (OSError, RuntimeError, ValueError):
        state = "down"
    if state in ("ours", "stale"):
        remove(RENAMED_SERVICE)
        return
    try:
        remove(SERVICE)
    except (OSError, RuntimeError):
        pass
    _start(RENAMED_SERVICE)
    raise RuntimeError(
        f"ug couldn't move its service to {SERVICE.unit if current_os() is OS.LINUX else SERVICE.label}; "
        "the earlier one keeps running. Run `ug doctor`, then `ug configure` again."
    )


def _listener(data: object) -> Listener | None:
    try:
        return Listener(**data) if isinstance(data, dict) else None
    except TypeError:
        return None


def listeners() -> dict[str, Listener]:
    """The listeners registered with the background service, by name."""
    raw = _load().get("listeners")
    found = {}
    for name, data in (raw if isinstance(raw, dict) else {}).items():
        if (entry := _listener(data)) is not None and entry.name == name:
            found[name] = entry
    return found


def listener(name: str) -> Listener | None:
    return listeners().get(name)


def port() -> int | None:
    """The background service's port, once one is chosen."""
    value = _load().get("port")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def url(path: str, *, port_number: int | None = None) -> str:
    """Build a listener URL from its explicit port or the service's saved port."""
    chosen = port_number if port_number is not None else port()
    if chosen is None:
        raise RuntimeError("ug's background service has no port yet.")
    return f"http://127.0.0.1:{chosen}{path}"


def _services_ports() -> set[int]:
    """Ports the OS's services file names, which other programs may expect to use."""
    if current_os() is OS.WINDOWS:
        from ucode.os_compatibility.system_cross_os import windows_system32_dir

        path = windows_system32_dir() / "drivers" / "etc" / "services"
    else:
        path = Path("/etc/services")
    ports = set()
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ports
    for line in lines:
        fields = line.split("#", 1)[0].split()
        if len(fields) >= 2 and "/" in fields[1]:
            number = fields[1].split("/", 1)[0]
            if number.isdigit():
                ports.add(int(number))
    return ports


def _bindable(candidate: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", candidate))
        except OSError:
            return False
    return True


def _configured_port() -> int | None:
    value = (os.environ.get(PORT_ENV) or os.environ.get(_RENAMED_PORT_ENV) or "").strip()
    if not value:
        return None
    if not value.isdigit() or not 1024 <= int(value) <= 65535:
        raise RuntimeError(f"{PORT_ENV} must be a port from 1024 to 65535, not {value!r}.")
    return int(value)


def _choose_port(saved: int | None) -> int:
    if (configured := _configured_port()) is not None:
        return configured
    if saved is not None:
        return saved
    taken = _services_ports()
    candidates = [
        candidate
        for candidate in PORT_RANGE
        if candidate not in taken and candidate != CLAUDE_RELAY_FIXED_PORT
    ]
    random.shuffle(candidates)
    for candidate in candidates[:200]:
        if _bindable(candidate):
            return candidate
    raise RuntimeError(f"No free port for ug's background service. Set {PORT_ENV} to a free port.")


def _overlaps(prefix: str, other: str) -> bool:
    return prefix.startswith(other) or other.startswith(prefix)


def _check(entry: Listener, others: Iterable[Listener]) -> None:
    if not (entry.prefix.startswith("/") and entry.prefix.endswith("/") and len(entry.prefix) > 2):
        raise ValueError(f"Listener {entry.name} needs a path prefix like /name/.")
    if _overlaps(entry.prefix, _RESERVED_PREFIX):
        raise ValueError(f"Listener {entry.name} can't serve below {_RESERVED_PREFIX}.")
    if not entry.entrypoint.startswith("ucode.") or entry.entrypoint.count(":") != 1:
        raise ValueError(f"Listener {entry.name} needs a ucode entry point.")
    if entry.fixed_port is not None and not 1024 <= entry.fixed_port <= 65535:
        raise ValueError(f"Listener {entry.name} needs a fixed port from 1024 to 65535.")
    for path in entry.exact_paths:
        if not path.startswith("/") or path.startswith(_RESERVED_PREFIX) or path == _HEALTH_PATH:
            raise ValueError(f"Listener {entry.name} can't serve the path {path}.")
    for other in others:
        if other.name == entry.name:
            continue
        if (
            _overlaps(entry.prefix, other.prefix)
            or any(other.serves(path) for path in entry.exact_paths)
            or any(entry.serves(path) for path in other.exact_paths)
        ):
            raise ValueError(
                f"Listeners {entry.name} and {other.name} serve overlapping paths "
                f"({entry.prefix}, {other.prefix})."
            )


def _service_argv() -> list[str]:
    return ug_argv(["background-service"])


def enable(entry: Listener, *, replaces: Iterable[str] = ()) -> int:
    """Register ``entry`` (replacing a listener of the same name, and the listeners named in
    ``replaces``, e.g. its earlier names) and make sure the service runs it. Returns the service's
    port. Raises RuntimeError when the service can't be set up."""
    with _configuration_lock():
        migrate_renamed()
        config = _load()
        replacing = set(replaces)
        current = {
            name: data
            for name, data in (config.get("listeners") or {}).items()
            if name not in replacing
        }
        others = [found for data in current.values() if (found := _listener(data)) is not None]
        try:
            _check(entry, others)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from None
        registered = next((other for other in others if other.name == entry.name), None)
        if (
            registered is not None
            and registered.fixed_port is not None
            and entry.fixed_port is not None
            and (
                (registered.host or "").rstrip("/") != (entry.host or "").rstrip("/")
                or registered.workspace_id != entry.workspace_id
            )
        ):
            raise RuntimeError(
                f"ug's background service already serves {entry.name} for another workspace. "
                "Refusing to retarget a relay that may still serve existing Claude sessions."
            )
        for other in others:
            if (
                other.name != entry.name
                and entry.host
                and other.host
                and entry.host.rstrip("/") == other.host.rstrip("/")
                and entry.workspace_id
                and other.workspace_id
                and entry.workspace_id != other.workspace_id
            ):
                raise RuntimeError(
                    f"ug's background service already serves {other.name} for another workspace on "
                    f"{other.host}, and one process can select only one workspace per host. "
                    "Configure both for the same workspace."
                )
        chosen = _choose_port(port())
        key = config.get("key")
        main_state, main_served = probe_port(chosen)
        if main_state == "other":
            raise RuntimeError(
                f"Another program holds 127.0.0.1:{chosen}, the port of ug's background service. "
                f"Stop it, or set {PORT_ENV} to a free port."
            )
        listener_port = entry.fixed_port if entry.fixed_port is not None else chosen
        if listener_port == chosen:
            state, served = main_state, main_served
        else:
            state, served = probe_port(listener_port)
            if state == "other":
                raise RuntimeError(
                    f"Another program holds 127.0.0.1:{listener_port}, the fixed endpoint for "
                    f"{entry.name}. Stop it before starting the Claude subscription relay."
                )
        from ucode.managed_files import explicit_managed_writes

        # Only `ug configure` records the shell's settings; a launch from another shell must not
        # rewrite the service and restart every listener.
        saved_env = config.get("env")
        env = (
            service_env()
            if explicit_managed_writes() or not isinstance(saved_env, dict)
            else saved_env
        )
        updated = {
            **config,
            "port": chosen,
            "key": key if isinstance(key, str) else secrets.token_urlsafe(32),
            "env": env,
            "listeners": {**current, entry.name: asdict(entry)},
        }
        changed = updated != config
        if changed:
            _save(updated)
        service_ready = main_state == "ours" and state == "ours" and entry.name in served
        if changed or not service_ready or entry.fixed_port is None:
            ensure(
                SERVICE,
                _service_argv(),
                restart=changed
                or main_state != "ours"
                or state != "ours"
                or entry.name not in served,
                env=env,
            )
        if entry.fixed_port is not None:
            result = wait_until_up(entry.name, port_number=entry.fixed_port)
            if result not in ("ours", "stale"):
                raise RuntimeError(
                    f"ug's background service didn't start {entry.name} on fixed port "
                    f"{entry.fixed_port}."
                )
        return chosen


def _saved_env() -> dict[str, str] | None:
    env = _load().get("env")
    return {str(k): str(v) for k, v in env.items()} if isinstance(env, dict) else None


def move_to(chosen: int) -> None:
    """Serve every listener on ``chosen`` from now on, e.g. back on the port a URL still names."""
    migrate_renamed()
    config = _load()
    if not config.get("listeners") or config.get("port") == chosen:
        return
    _save({**config, "port": chosen})
    ensure(SERVICE, _service_argv(), restart=True, env=_saved_env())


def disable(name: str) -> bool:
    """Remove listener ``name``; the service stops once no listener is left. Returns whether it
    was registered."""
    with _configuration_lock():
        config = _load()
        current = dict(config.get("listeners") or {})
        if name not in current:
            return False
        del current[name]
        if not current:
            for service in (SERVICE, RENAMED_SERVICE):
                if installed(service):
                    remove(service, require_stopped=True)
            if not installed(SERVICE) and not installed(RENAMED_SERVICE):
                _raise_if_service_still_running()
            config_path().unlink(missing_ok=True)
            _renamed_config_path().unlink(missing_ok=True)
            return True
        migrate_renamed()
        _save({**config, "listeners": current})
        if installed(SERVICE):
            try:
                ensure(SERVICE, _service_argv(), restart=True, env=_saved_env())
            except Exception:  # noqa: BLE001 -- restore listener state before propagating restart errors.
                _save(config)
                raise
        return True


def listener_token(state: dict[str, Any], provider: Callable[[bool], str]) -> Callable[[bool], str]:
    """A listener's Databricks token source. Every listener runs in this one process, so a PAT is
    read for each listener instead of exported as ``DATABRICKS_BEARER``, which every other
    listener's token fetch would pick up."""
    if not state.get("use_pat"):
        return provider
    from ucode.databricks import resolve_pat_token

    profile = state.get("profile")

    def pat(force: bool) -> str:
        token = resolve_pat_token(profile if isinstance(profile, str) else None)
        if not token:
            raise RuntimeError(
                f"No personal access token for profile {profile} in ~/.databrickscfg."
            )
        return token

    return pat


def _answer(key: str, nonce: str) -> str:
    return hmac.new(key.encode(), nonce.encode(), hashlib.sha256).hexdigest()


def _ug_version() -> str:
    from ucode.telemetry import ug_version

    return ug_version()


def probe_port(chosen: int, *, timeout: float = 2.0) -> tuple[ProbeResult, frozenset[str]]:
    """Check whether ``chosen`` is this user's background service and which routes it serves."""
    import httpx

    config = _load()
    key = config.get("key")
    nonce = secrets.token_hex(16)
    try:
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            response = client.get(
                f"http://127.0.0.1:{chosen}{_HEALTH_PATH}", params={"nonce": nonce}
            )
            if response.status_code == 404:
                # A service an earlier ug started answers on its old path until it is moved.
                renamed = client.get(
                    f"http://127.0.0.1:{chosen}{_RENAMED_HEALTH_PATH}", params={"nonce": nonce}
                )
                if isinstance(key, str) and _answered(renamed, key, nonce):
                    return "stale", _served(renamed)
    except (httpx.ConnectError, httpx.ConnectTimeout):
        # Windows retries a refused connection until the connect timeout.
        return "down", frozenset()
    except httpx.HTTPError:
        return "other", frozenset()
    if not isinstance(key, str) or not _answered(response, key, nonce):
        return "other", frozenset()
    return ("ours" if response.json().get("version") == _ug_version() else "stale"), _served(
        response
    )


def probe(*, timeout: float = 2.0) -> tuple[ProbeResult, frozenset[str]]:
    """Whether this user's background service holds its main port and the listeners it serves."""
    chosen = port()
    return probe_port(chosen, timeout=timeout) if chosen is not None else ("down", frozenset())


def _answered(response: Any, key: str, nonce: str) -> bool:
    """Whether ``response`` proves it came from a service holding ``key``."""
    try:
        payload = response.json()
    except ValueError:
        return False
    answer = payload.get("answer") if isinstance(payload, dict) else None
    if response.status_code != 200 or not isinstance(answer, str):
        return False
    return hmac.compare_digest(answer, _answer(key, nonce))


def _served(response: Any) -> frozenset[str]:
    served = response.json().get("listeners")
    if not isinstance(served, list):
        return frozenset()
    return frozenset(n for n in served if isinstance(n, str))


def wait_until_up(
    name: str, *, timeout: float = 8.0, port_number: int | None = None
) -> ProbeResult:
    """Probe until the service answers and serves ``name``, or ``timeout`` passes; the last
    result ("down" while it doesn't serve ``name`` yet)."""
    deadline = time.monotonic() + timeout
    while True:
        state, served = (
            probe_port(port_number, timeout=min(2.0, timeout)) if port_number else probe()
        )
        if state == "other" or (state != "down" and name in served):
            return state
        if time.monotonic() >= deadline:
            return "down" if state != "other" else state
        time.sleep(0.25)


def ensure_running(name: str) -> ProbeResult:
    """Start the service if ``name`` is registered but the service doesn't answer, then wait for
    it. Returns the last probe result."""
    try:
        migrate_renamed()
    except (OSError, RuntimeError):
        pass
    entry = listener(name)
    fixed_port = entry.fixed_port if entry is not None else None
    state, served = probe_port(fixed_port) if fixed_port is not None else probe()
    if state == "other" or (state == "ours" and name in served):
        return state
    if listener(name) is None:
        return "down"
    try:
        ensure(SERVICE, _service_argv(), restart=state != "down", env=_saved_env())
    except (OSError, RuntimeError, ValueError):
        return "down"
    return wait_until_up(name, port_number=fixed_port)


def describe() -> list[tuple[str, str]]:
    """Each registered listener and whether the service serves it, for ``ug status``."""
    registered = listeners()
    if not registered:
        return []
    rows = []
    for name in sorted(registered):
        entry = registered[name]
        chosen = entry.fixed_port if entry.fixed_port is not None else port()
        state, served = probe_port(chosen) if chosen is not None else ("down", frozenset())
        where = f"127.0.0.1:{chosen}"
        label = registered[name].display or name
        if state == "other":
            rows.append((label, f"not served: another program holds {where}"))
        elif state == "down" or name not in served:
            rows.append((label, f"not running ({where})"))
        else:
            rows.append(
                (
                    label,
                    f"running on {where}" + (", from an earlier ug" if state == "stale" else ""),
                )
            )
    return rows


class _Route:
    def __init__(self, entry: Listener, server: socketserver.BaseServer) -> None:
        self.entry = entry
        self.server = server
        handler = cast("type[BaseHTTPRequestHandler]", server.RequestHandlerClass)
        server.RequestHandlerClass = _routed(handler, entry)


def _addressed_to_us(request: BaseHTTPRequestHandler) -> bool:
    port = cast("tuple[str, int]", request.server.server_address)[1]
    return (
        request.headers.get_all("Host") == [f"127.0.0.1:{port}"]
        and request.headers.get("Origin") is None
    )


def _routed(handler: type[BaseHTTPRequestHandler], entry: Listener) -> type[BaseHTTPRequestHandler]:
    def parse_request(self: BaseHTTPRequestHandler) -> bool:
        if not handler.parse_request(self):
            return False
        if not _addressed_to_us(self):
            # A browser page or a DNS-rebinding host name, never a local Copilot or Codex client.
            self.close_connection = True
            self.send_error(403, "Not served by Unity Gateway's background service")
            return False
        if self.path.partition("?")[0] in entry.exact_paths:
            return True
        if not self.path.startswith(entry.prefix):
            # Another listener's request on this connection: the client retries it on a new one.
            self.close_connection = True
            self.send_error(421, "Misdirected request")
            return False
        if entry.strip_prefix:
            self.path = self.path[len(entry.prefix) - 1 :]
        return True

    return type(f"Routed{handler.__name__}", (handler,), {"parse_request": parse_request})


class _HealthHandler(BaseHTTPRequestHandler):
    server: _Host

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        port_ = self.server.server_address[1]
        if (
            self.path.partition("?")[0] != _HEALTH_PATH
            or self.headers.get_all("Host") != [f"127.0.0.1:{port_}"]
            or self.headers.get("Origin") is not None
        ):
            self.send_error(404)
            return
        nonce = parse_qs(self.path.partition("?")[2]).get("nonce", [""])[0]
        if not nonce:
            self.send_error(400)
            return
        body = json.dumps(
            {
                "answer": _answer(self.server.key, nonce),
                "version": _ug_version(),
                "listeners": sorted(self.server.routes),
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _NotFoundHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def handle_one_request(self) -> None:
        self.raw_requestline = self.rfile.readline(65537)
        if not self.raw_requestline or not self.parse_request():
            self.close_connection = True
            return
        self.close_connection = True
        self.send_error(404, "Not served by ug's background service")


def _peek_path(request: socket.socket) -> str | None:
    """The path of the connection's first request, read without consuming it."""
    request.settimeout(_PEEK_TIMEOUT_S)
    deadline = time.monotonic() + _PEEK_TIMEOUT_S
    try:
        while True:
            data = request.recv(_PEEK_LIMIT, socket.MSG_PEEK)
            if not data:
                return None
            if b"\r\n" in data or len(data) >= _PEEK_LIMIT:
                break
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.005)
    except OSError:
        return None
    finally:
        try:
            request.settimeout(None)
        except OSError:
            pass
    parts = data.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
    return parts[1].partition("?")[0] if len(parts) == 3 else None


class _Host(socketserver.ThreadingTCPServer):
    daemon_threads = True
    # Windows lets a second process share a port bound with SO_REUSEADDR.
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        address: tuple[str, int],
        routes: dict[str, _Route],
        key: str,
        caller_allowed: Callable[[int, int], bool] | None = None,
    ) -> None:
        super().__init__(address, _NotFoundHandler)
        self.routes = routes
        self.key = key
        self.server_port = self.server_address[1]
        if caller_allowed is None:
            from ucode.os_compatibility.loopback_peer_cross_os import same_user

            caller_allowed = same_user
        self.caller_allowed = caller_allowed

    def finish_request(self, request: Any, client_address: Any) -> None:
        if not self.caller_allowed(client_address[1], self.server_port):
            _refuse(request, 400, _OTHER_USER_MESSAGE)
            return
        path = _peek_path(request)
        if path is None:
            return
        if path == _HEALTH_PATH:
            _HealthHandler(request, client_address, self)
            return
        for route in self.routes.values():
            if route.entry.serves(path):
                route.server.finish_request(request, client_address)
                return
        _NotFoundHandler(request, client_address, self)


def _refuse(request: socket.socket, status: int, message: str) -> None:
    """Answer the connection's first request with an error readable as an OpenAI or Anthropic one,
    then close it."""
    body = json.dumps(
        {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    )
    head = (
        f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body.encode())}\r\nConnection: close\r\n\r\n"
    )
    try:
        request.settimeout(_PEEK_TIMEOUT_S)
        request.sendall(head.encode() + body.encode())
        # Closing with the request unread would reset the connection before the client reads the
        # answer; drain a bounded amount first.
        request.shutdown(socket.SHUT_WR)
        deadline = time.monotonic() + 1.0
        remaining = 256 * 1024
        while remaining and (wait := deadline - time.monotonic()) > 0:
            request.settimeout(wait)
            data = request.recv(min(65536, remaining))
            if not data:
                break
            remaining -= len(data)
    except OSError:
        pass


def _start_route(entry: Listener, chosen: int) -> socketserver.BaseServer:
    module_name, _, function_name = entry.entrypoint.partition(":")
    function = getattr(importlib.import_module(module_name), function_name)
    return function(dict(entry.args), chosen)


def start(
    entries: Iterable[Listener],
    chosen: int,
    key: str,
    *,
    log: Callable[[str], None] = print,
    caller_allowed: Callable[[int, int], bool] | None = None,
) -> _Host:
    """Bind ``chosen`` and serve ``entries`` on it; a listener that fails to start is logged and
    skipped, so the others still run. Listeners with a different ``fixed_port`` are hosted by a
    second socket in the same service process. Raises OSError when the port is taken."""
    # Bind first: with the port taken, no listener starts its token refreshers.
    host = _Host(("127.0.0.1", chosen), {}, key, caller_allowed)
    for entry in entries:
        if entry.fixed_port is not None and entry.fixed_port != chosen:
            continue
        try:
            host.routes[entry.name] = _Route(entry, _start_route(entry, chosen))
        except Exception as exc:  # noqa: BLE001 - one broken listener must not stop the others
            log(f"ug's background service couldn't start {entry.name}: {type(exc).__name__}: {exc}")
    return host


def _keep_output() -> None:
    """Under pythonw (the Windows logon task) ``sys.stdout`` and ``sys.stderr`` are None, and the
    relays' diagnostics written there would raise inside a request and drop its connection."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    config_io.APP_DIR.mkdir(parents=True, exist_ok=True)
    log = open(log_path(), "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or log
    sys.stderr = sys.stderr or log


def serve() -> None:
    """Run every registered listener until the service manager stops this process."""
    _keep_output()
    config = _load()
    chosen, key = port(), config.get("key")
    registered = listeners()
    if chosen is None or not isinstance(key, str) or not registered:
        print("ug's background service has nothing to run.", file=sys.stderr)
        return
    env = config.get("env")
    if isinstance(env, dict):
        os.environ.update({str(name): str(value) for name, value in env.items()})
    host = start(registered.values(), chosen, key, log=lambda line: print(line, file=sys.stderr))
    additional_ports = {
        entry.fixed_port
        for entry in registered.values()
        if entry.fixed_port is not None and entry.fixed_port != chosen
    }
    for fixed_port in sorted(additional_ports):
        fixed_entries = [entry for entry in registered.values() if entry.fixed_port == fixed_port]
        try:
            fixed_host = start(
                fixed_entries,
                fixed_port,
                key,
                log=lambda line: print(line, file=sys.stderr),
            )
        except OSError as exc:
            print(
                f"ug's background service couldn't bind fixed port {fixed_port}: "
                f"{type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            continue
        threading.Thread(target=fixed_host.serve_forever, daemon=True).start()
    threading.current_thread().name = "ug-background-service"
    # The service manager stops this with SIGTERM, which exits without cleanup, and nothing needs it.
    host.serve_forever()
