"""Cursor IDE (desktop app) launcher with Unity Gateway LLM Gateway key-helper wiring.

Cursor IDE 3.34+ reads ``CURSOR_LLM_GATEWAY_API_KEY_HELPER`` and
``CURSOR_LLM_GATEWAY_API_KEY_HELPER_TTL_MS`` from its startup environment to
authenticate LLM Gateway requests with each user's Databricks token.

Because Cursor has no settings/policy file for the helper path yet, ``ug cursor-ide``:
1. Verifies Cursor IDE is installed and at least version 3.34.
2. Checks that no existing Cursor IDE instance or stale ``grok-agents`` /
   ``agent-harness`` daemon is running (which would keep an old environment
   across Cmd+Q and cause ``LLM gateway credential missing`` in chat).
3. Generates ``~/.ucode/cursor-gateway-helper.{sh,cmd}`` pinning the current
   ``sys.executable -m ucode.cli auth-token`` command and preflights workspace auth.
4. On macOS, also applies ``launchctl setenv`` (best-effort) so Dock/Spotlight
   launches and detached ``grok-agents`` workers in the same session inherit it.
5. Launches the Cursor IDE binary with the helper environment variables set.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from ucode.agents import cursor
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import get_databricks_token, resolve_pat_token
from ucode.launcher import exec_or_spawn
from ucode.os_compatibility import subprocess_cross_os
from ucode.os_compatibility.system_cross_os import windows_program_files_dir
from ucode.ui import print_success, print_warning

MINIMUM_GATEWAY_IDE_VERSION = (3, 34)
MINIMUM_GATEWAY_IDE_VERSION_STR = ".".join(str(part) for part in MINIMUM_GATEWAY_IDE_VERSION)
CURSOR_IDE_BIN_ENV = "UG_CURSOR_IDE_BIN"

_IDE_VERSION_RE = re.compile(r"\b(\d+)\.(\d+)(?:\.(\d+))?\b")


def parse_ide_version(raw: str) -> tuple[int, ...] | None:
    """Parse a semver-like Cursor IDE version string (e.g. ``3.35.11``)."""
    match = _IDE_VERSION_RE.search(raw or "")
    if not match:
        return None
    parts = [int(match.group(1)), int(match.group(2))]
    if match.group(3) is not None:
        parts.append(int(match.group(3)))
    return tuple(parts)


def format_ide_version(version: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in version)


def find_cursor_ide_binary(*, home: Path | None = None) -> Path | None:
    """Locate the installed Cursor desktop application binary, or ``None`` if absent."""
    override = os.environ.get(CURSOR_IDE_BIN_ENV, "").strip()
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.is_file() else None

    home_dir = home if home is not None else Path.home()
    candidates: list[Path] = []
    if sys.platform == "darwin":
        candidates = [
            Path("/Applications/Cursor.app/Contents/MacOS/Cursor"),
            home_dir / "Applications" / "Cursor.app" / "Contents" / "MacOS" / "Cursor",
        ]
    elif sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            candidates.append(Path(local_app_data) / "Programs" / "cursor" / "Cursor.exe")
        candidates.append(windows_program_files_dir() / "cursor" / "Cursor.exe")
        if found := shutil.which("cursor"):
            candidates.append(Path(found))
    else:
        if found := shutil.which("cursor"):
            candidates.append(Path(found))
        candidates.extend(
            [
                Path("/usr/share/cursor/cursor"),
                Path("/opt/Cursor/cursor"),
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _version_from_package_json(path: Path) -> tuple[int, ...] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    version = data.get("version") if isinstance(data, dict) else None
    return parse_ide_version(version) if isinstance(version, str) else None


def _version_from_macos_plist(binary: Path) -> tuple[int, ...] | None:
    # Typical layout: <App>.app/Contents/MacOS/Cursor -> <App>.app/Contents/Info.plist
    contents_dir = binary.parent.parent
    plist_path = contents_dir / "Info.plist"
    try:
        with plist_path.open("rb") as handle:
            plist = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        plist = None
    if isinstance(plist, dict):
        for key in ("CFBundleShortVersionString", "CFBundleVersion"):
            raw = plist.get(key)
            if isinstance(raw, str) and (parsed := parse_ide_version(raw)) is not None:
                return parsed
    return _version_from_package_json(contents_dir / "Resources" / "app" / "package.json")


def cursor_ide_version(binary: Path) -> tuple[int, ...] | None:
    """Detect the installed Cursor IDE version without launching the GUI when possible."""
    if sys.platform == "darwin":
        if parsed := _version_from_macos_plist(binary):
            return parsed

    for pkg in (
        binary.parent / "resources" / "app" / "package.json",
        binary.parent.parent / "resources" / "app" / "package.json",
        binary.parent.parent / "Resources" / "app" / "package.json",
    ):
        if parsed := _version_from_package_json(pkg):
            return parsed

    try:
        result = subprocess_cross_os.run(
            [os.fspath(binary), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    first_line = (result.stdout or "").splitlines()[0] if (result.stdout or "").strip() else ""
    return parse_ide_version(first_line)


def require_gateway_ide_version(binary: Path) -> tuple[int, ...]:
    """Ensure Cursor IDE is at least ``MINIMUM_GATEWAY_IDE_VERSION`` (3.34)."""
    version = cursor_ide_version(binary)
    if version is None:
        raise RuntimeError(
            f"Could not determine Cursor IDE version at {binary}. Unity Gateway LLM Gateway "
            f"support requires Cursor IDE {MINIMUM_GATEWAY_IDE_VERSION_STR} or newer. "
            "Update Cursor IDE, then re-run `ug cursor-ide`."
        )
    if version[:2] < MINIMUM_GATEWAY_IDE_VERSION:
        raise RuntimeError(
            f"Installed Cursor IDE version {format_ide_version(version)} does not support "
            f"the full LLM Gateway integration. Cursor IDE {MINIMUM_GATEWAY_IDE_VERSION_STR} "
            "or newer is required. Update Cursor IDE, then re-run `ug cursor-ide`."
        )
    return version


def _pgrep_pids(args: Sequence[str]) -> list[str]:
    if sys.platform == "win32":
        return []
    pgrep = shutil.which("pgrep")
    if not pgrep:
        return []
    try:
        result = subprocess_cross_os.run(
            [pgrep, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    own_pid = str(os.getpid())
    return [
        line.strip()
        for line in (result.stdout or "").splitlines()
        if line.strip() and line.strip() != own_pid
    ]


def _check_no_running_cursor_ide(binary: Path) -> None:
    if sys.platform == "win32":
        return
    pids = _pgrep_pids(["-x", binary.name])
    if pids:
        quit_hint = "Cmd+Q" if sys.platform == "darwin" else "quit the running application"
        raise RuntimeError(
            f"Cursor IDE ({binary.name}) is already running (PID: {' '.join(pids)}). "
            f"Quit it completely ({quit_hint}), then re-run `ug cursor-ide` so it inherits "
            f"{cursor.CURSOR_GATEWAY_HELPER_ENV}."
        )


def _check_no_stale_agent_host() -> None:
    if sys.platform == "win32":
        return
    pids = sorted(
        set(_pgrep_pids(["-x", "grok-agents"]) + _pgrep_pids(["-f", "Cursor/agent-harness"]))
    )
    if pids:
        joined = " ".join(pids)
        raise RuntimeError(
            f"A Cursor agent-host daemon is still running from an earlier session (PID: {joined}). "
            "It survives Cmd+Q with its previous environment and causes 'LLM gateway credential "
            "missing' in Agent chat. Stop it first, then re-run `ug cursor-ide`:\n"
            f"  kill {joined}"
        )


def _launchctl_binary() -> str | None:
    if sys.platform != "darwin":
        return None
    if Path("/bin/launchctl").is_file():
        return "/bin/launchctl"
    return shutil.which("launchctl")


def set_macos_gui_env(env_vars: Mapping[str, str]) -> bool:
    """Propagate helper env vars to the macOS GUI launchd session (best-effort)."""
    launchctl = _launchctl_binary()
    if not launchctl:
        return False
    ok = True
    for key, value in env_vars.items():
        try:
            result = subprocess_cross_os.run(
                [launchctl, "setenv", key, value],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode != 0:
                ok = False
        except (OSError, subprocess.TimeoutExpired):
            ok = False
    if not ok:
        print_warning(
            "Could not propagate LLM Gateway helper variables via `launchctl setenv`; "
            "Cursor launched from this command will still inherit them."
        )
    return ok


def unset_macos_gui_env(keys: Sequence[str]) -> bool:
    """Clear helper env vars from the macOS GUI launchd session (best-effort)."""
    launchctl = _launchctl_binary()
    if not launchctl:
        return False
    ok = True
    for key in keys:
        try:
            result = subprocess_cross_os.run(
                [launchctl, "unsetenv", key],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode != 0:
                ok = False
        except (OSError, subprocess.TimeoutExpired):
            ok = False
    return ok


def launch(state: dict, tool_args: list[str], *, binary: Path | None = None) -> None:
    """Launch Cursor IDE with the Unity Gateway LLM Gateway key helper configured."""
    resolved = binary if binary is not None else find_cursor_ide_binary()
    if resolved is None or not resolved.is_file():
        raise RuntimeError(
            "Cursor IDE was not found. Install Cursor IDE "
            f"({MINIMUM_GATEWAY_IDE_VERSION_STR} or newer, https://cursor.com) or set "
            f"{CURSOR_IDE_BIN_ENV} to its executable path, then re-run `ug cursor-ide`."
        )

    require_gateway_ide_version(resolved)
    _check_no_running_cursor_ide(resolved)
    _check_no_stale_agent_host()

    workspace = state.get("workspace")
    if not isinstance(workspace, str) or not workspace.strip():
        raise RuntimeError("No Databricks workspace configured. Run `ug configure` first.")

    # Preflight auth before replacing the terminal with a GUI app so login errors surface cleanly.
    profile = state_cli_profile(state)
    if state.get("use_pat"):
        if not resolve_pat_token(profile):
            raise RuntimeError(
                f"No Databricks PAT found for profile {profile or 'DEFAULT'}. "
                "Check ~/.databrickscfg or re-run `ug configure`."
            )
    else:
        get_databricks_token(workspace.strip(), profile)

    helper_path = cursor.write_gateway_helper(state)
    env_vars = cursor.gateway_helper_env(helper_path)
    if sys.platform == "darwin":
        set_macos_gui_env(env_vars)
    os.environ.update(env_vars)
    print_success("Starting Cursor IDE")
    exec_or_spawn([os.fspath(resolved), *tool_args])


def revert_cursor_ide() -> str:
    """Remove generated Cursor gateway helper scripts and clear macOS GUI session env."""
    removed = cursor.remove_gateway_helper()
    if removed and sys.platform == "darwin":
        unset_macos_gui_env(
            (cursor.CURSOR_GATEWAY_HELPER_ENV, cursor.CURSOR_GATEWAY_HELPER_TTL_ENV)
        )
    return "removed" if removed else "unchanged"
