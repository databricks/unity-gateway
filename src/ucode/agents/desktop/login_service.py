"""A per-user background service that runs one ug subcommand, for desktop apps that hold only a
static credential and so need a loopback relay that outlives any ug session.

launchd (macOS), Task Scheduler (Windows) and a systemd user unit (Linux) are driven the same way
as ug's Codex login service; this module serves other desktop relays without a Codex dependency.
The unit file carries a marker, and ug refuses to replace or remove a file without it.
"""

from __future__ import annotations

import os
import plistlib
import sys
from dataclasses import dataclass
from pathlib import Path
from subprocess import CalledProcessError, list2cmdline
from xml.sax.saxutils import escape

from ucode.config_io import APP_DIR, write_text_file
from ucode.custom_oauth import CUSTOM_OAUTH_CLI_ENV_VAR
from ucode.databricks import ug_binary
from ucode.managed_files import OS, current_os
from ucode.os_compatibility import subprocess_cross_os

MARKER = "# Managed by unity-gateway; do not edit."


@dataclass(frozen=True)
class ServiceSpec:
    label: str  # launchd label and Task Scheduler name
    systemd_name: str


def unit_path(spec: ServiceSpec) -> Path:
    system = current_os()
    if system == OS.MACOS:
        return Path.home() / "Library" / "LaunchAgents" / f"{spec.label}.plist"
    if system == OS.WINDOWS:
        # Task Scheduler keeps its own copy; this one records ownership and changes.
        return APP_DIR / f"{spec.label}.xml"
    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return config_home.expanduser() / "systemd" / "user" / spec.systemd_name


def _read(path: Path) -> str:
    # UTF-16 is the encoding Task Scheduler exports and the only one schtasks documents reading.
    return path.read_text(encoding="utf-16" if current_os() == OS.WINDOWS else "utf-8")


def owned(spec: ServiceSpec) -> bool:
    path = unit_path(spec)
    return path.is_file() and MARKER in _read(path)


def _run(argv: list[str], *, check: bool = True) -> bool:
    try:
        subprocess_cross_os.run(argv, check=True, capture_output=True, text=True)
    except CalledProcessError as exc:
        if not check:
            return False
        raise RuntimeError(f"{' '.join(argv)} failed: {exc.stderr}") from exc
    except OSError as exc:
        if not check:
            return False
        raise RuntimeError(f"{' '.join(argv)} failed: {exc}") from exc
    return True


def _systemctl(args: list[str]) -> None:
    _run(["systemctl", "--user", *args])


def service_env() -> dict[str, str]:
    """The configuring shell's settings that the relay's token provider needs after login."""
    env = {}
    for name in (
        "PATH",
        "DATABRICKS_CONFIG_FILE",
        "DATABRICKS_AUTH_STORAGE",
        CUSTOM_OAUTH_CLI_ENV_VAR,
    ):
        value = os.environ.get(name)
        if name == "DATABRICKS_CONFIG_FILE" and value:
            value = str(Path(value).expanduser().absolute())
        if value:
            env[name] = value
    return env


def _systemd_quote(value: str) -> str:
    if any(char in value for char in "\r\n"):
        raise ValueError("systemd unit values cannot contain newlines")
    escaped = value.replace("%", "%%").replace("$", "$$")
    return '"' + escaped.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _launch_agent(spec: ServiceSpec, path: Path, argv: list[str]) -> None:
    plist = plistlib.dumps(
        {
            "Label": spec.label,
            "ProgramArguments": argv,
            "EnvironmentVariables": service_env(),
            "RunAtLoad": True,
            # Restart only after a failure, like the systemd unit's Restart=on-failure.
            "KeepAlive": {"SuccessfulExit": False},
        }
    ).decode("utf-8")
    text = plist.replace("<plist", f"<!-- {MARKER} -->\n<plist", 1)
    changed = not path.is_file() or path.read_text(encoding="utf-8") != text
    if changed:
        write_text_file(path, text)
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{spec.label}"
    loaded = _run(["launchctl", "print", target], check=False)
    if loaded and not changed:
        return
    if loaded:
        # A loaded agent keeps its old definition; only a reload reads the new plist.
        _run(["launchctl", "bootout", target])
    _run(["launchctl", "bootstrap", domain, str(path)])


def _scheduled_task(spec: ServiceSpec, path: Path, argv: list[str]) -> None:
    # A non-admin may only register a logon trigger for their own account.
    user = "\\".join(filter(None, (os.environ.get("USERDOMAIN"), os.environ.get("USERNAME"))))
    text = f"""<?xml version="1.0" encoding="UTF-16"?>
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
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(argv[0])}</Command>
      <Arguments>{escape(list2cmdline(argv[1:]))}</Arguments>
    </Exec>
  </Actions>
</Task>
"""
    changed = not path.is_file() or _read(path) != text
    if changed:
        write_text_file(path, text, encoding="utf-16")
    task = ["/TN", spec.label]
    if changed or not _run(["schtasks", "/Query", *task], check=False):
        # /Create /F leaves a running relay on its old command line, so end it first.
        _run(["schtasks", "/End", *task], check=False)
        _run(["schtasks", "/Create", *task, "/XML", str(path), "/F"])
    # IgnoreNew keeps this from starting a second relay next to a running one.
    _run(["schtasks", "/Run", *task])


def ensure(spec: ServiceSpec, subcommand: list[str]) -> None:
    """Install (or update) the service so it runs ``ug <subcommand>`` and start it if stopped."""
    path = unit_path(spec)
    if path.is_symlink():
        raise RuntimeError(f"Refusing to replace a symlinked service file: {path}")
    if path.exists() and not owned(spec):
        raise RuntimeError(f"Refusing to replace an unmanaged service file: {path}")
    system = current_os()
    if system == OS.WINDOWS:
        # pythonw runs the relay without a console window that closing would kill.
        pythonw = Path(sys.executable).with_name("pythonw.exe")
        python = str(pythonw if pythonw.is_file() else sys.executable)
        _scheduled_task(spec, path, [python, "-m", "ucode.cli", *subcommand])
        return
    ug_path = ug_binary()
    if not os.path.isabs(ug_path):
        raise RuntimeError("Could not resolve an absolute ug executable for the relay service.")
    if system == OS.MACOS:
        _launch_agent(spec, path, [ug_path, *subcommand])
        return
    lines = [
        MARKER,
        "[Service]",
        "ExecStart=" + " ".join(_systemd_quote(arg) for arg in [ug_path, *subcommand]),
        "Restart=on-failure",
        "RestartSec=1s",
    ]
    for name, value in service_env().items():
        lines.append(f"Environment={_systemd_quote(f'{name}={value}')}")
    lines.extend(["", "[Install]", "WantedBy=default.target", ""])
    text = "\n".join(lines)
    if path.is_file() and path.read_text(encoding="utf-8") == text:
        # Start a stopped relay without restarting a running one mid-request.
        _systemctl(["enable", "--now", spec.systemd_name])
        return
    write_text_file(path, text)
    _systemctl(["daemon-reload"])
    _systemctl(["enable", spec.systemd_name])
    _systemctl(["restart", spec.systemd_name])


def remove(spec: ServiceSpec) -> bool:
    """Stop and delete the service. Returns whether a ug-owned service existed.

    A Windows task or systemd unit that can't be stopped raises before the unit file is deleted,
    so the next revert still finds it."""
    path = unit_path(spec)
    if path.is_symlink() or not owned(spec):
        return False
    system = current_os()
    if system == OS.MACOS:
        _run(["launchctl", "bootout", f"gui/{os.getuid()}/{spec.label}"], check=False)
    elif system == OS.WINDOWS:
        task = ["/TN", spec.label]
        _run(["schtasks", "/End", *task], check=False)
        _run(["schtasks", "/Delete", *task, "/F"])
    else:
        _run(["systemctl", "--user", "disable", "--now", spec.systemd_name])
    path.unlink(missing_ok=True)
    if system == OS.LINUX:
        _run(["systemctl", "--user", "daemon-reload"], check=False)
    return True
