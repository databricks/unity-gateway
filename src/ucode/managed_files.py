"""Safely manage root-owned, highest-precedence agent settings files.

Interactive updates preserve unrelated policy, retain a private baseline for ``ucode revert``, and
verify the privileged atomic replacement. Without a terminal, writes use sudo's non-prompting mode
without consuming the caller's standard input; managed settings are only repaired in place then.
Windows has no sudo: only an elevated process writes there, with or without a terminal.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum
from importlib import resources
from pathlib import Path
from typing import Any, cast

from ucode import metrics
from ucode.config_io import APP_DIR, is_dry_run
from ucode.env import env_bool
from ucode.os_compatibility import subprocess_cross_os, system_cross_os
from ucode.ui import console, print_important, print_success, print_warning

# Absolute path so a stripped PATH (desktop/GUI launchers) still finds it.
_SUDO = "/usr/bin/sudo"
# Opt out of all OS-managed settings work (read, conflict check, and the privileged sudo write).
SKIP_OS_SETTINGS_ENV = "UG_SKIP_OS_SETTINGS"
CONFIG_SCOPES = ("global", "user")
DEFAULT_CONFIG_SCOPE = "global"
_config_scope = DEFAULT_CONFIG_SCOPE
# Set by an explicit `ug configure --global`: that run writes machine-wide settings and no per-user
# agent settings. Not saved; launches and other commands are unaffected.
_machine_wide_only = False
# Set by `ug configure --preserve-sessions`: skip writing files that break or disrupt running sessions.
_preserve_sessions = False
_preserve_sessions_skips: list[tuple[str, str]] = []
_preserve_sessions_warned: set[tuple[str, str]] = set()
_PRESERVE_SESSIONS_AGENT_DISPLAY = {"claude": "Claude Code", "codex": "Codex"}
MANAGED_BACKUP_DIR = APP_DIR / "managed-backups"
MANAGED_BACKUP_MANIFEST_PATH = MANAGED_BACKUP_DIR / "manifest.json"
MANAGED_FINGERPRINT_VERSION = 1
# Written by a managed run: `ug configure --global` on a workspace that publishes an agent
# configuration. While it exists, the machine-wide files come from that published agent
# configuration, and every other run leaves them alone.
_POSIX_PUBLISHED_AGENT_CONFIG_MARKER_PATH = Path("/etc/unitygateway/agents-state.json")
CODEX_SYSTEM_REQUIREMENTS_PATH = Path("/etc/codex/requirements.toml")
CODEX_SYSTEM_CONFIG_PATH = Path("/etc/codex/config.toml")
# ug's machine-wide Codex catalog file name, the one constant every OS derives its catalog path
# from (``codex.MANAGED_MODEL_CATALOG_NAME`` aliases it).
CODEX_MODEL_CATALOG_NAME = "ug-model-catalog.json"
_MISSING = object()
_managed_write_batch: tuple[str, ...] = ()
_managed_write_notice_shown = False
_managed_write_session_depth = 0
_managed_write_worker: _SudoReplaceWorker | None = None
_explicit_managed_command: str | None = None

ManagedParser = Callable[[str], dict]
ManagedDumper = Callable[[dict], str]


class ManagedFileWriteUnavailable(RuntimeError):
    """The privileged managed-file write failed, so callers may use local settings if safe."""


class OS(Enum):
    """The host OS families this module distinguishes, off `sys.platform`."""

    LINUX = "linux"
    MACOS = "macos"
    WINDOWS = "windows"
    OTHER = "other"


MANAGED_FILES_SUPPORTED_OSES = (OS.LINUX, OS.MACOS, OS.WINDOWS)

# ug's root-owned Claude plugin marketplace, holding the mod that adds `UG_HEADERS` to each request.
# Claude treats a mod as the organization's only when it loads from a directory marketplace that
# managed settings name, so it lives beside the managed file rather than in ug's own install.
CLAUDE_HEADER_MOD_ROOTS = {
    OS.LINUX: Path("/etc/claude-code/ucode-plugins"),
    OS.MACOS: Path("/Library/Application Support/ClaudeCode/ucode-plugins"),
}
CLAUDE_HEADER_MOD_FILES = (
    ".claude-plugin/marketplace.json",
    "ug-headers/.claude-plugin/plugin.json",
    "ug-headers/hooks/hooks.json",
    "ug-headers/hooks/register.ts",
    "ug-smart-router-recipe/.claude-plugin/plugin.json",
    "ug-smart-router-recipe/hooks/hooks.json",
    "ug-smart-router-recipe/hooks/register.ts",
    "ug-smart-router-recipe/hooks/request_gate.ts",
    "ug-smart-router-recipe/hooks/route_classifier.ts",
    "ug-smart-router-recipe/hooks/recipe_ownership.ts",
    "ug-smart-router-recipe/hooks/constants.ts",
    "ug-smart-router-recipe/hooks/extra-body.ts",
    "ug-smart-router-recipe/hooks/routing-state.ts",
)

CLAUDE_DESKTOP_MDM_ROOT = Path("/Library/Application Support/UnityGateway/claude-desktop-mdm")
CLAUDE_DESKTOP_POLICY_PATH = Path(
    "/Library/Managed Preferences/com.anthropic.claudefordesktop.plist"
)


def current_os() -> OS:
    """Map `sys.platform` onto :class:`OS` (lowercased, so a mixed-case value can't slip through)."""
    platform = sys.platform.lower()
    if platform.startswith("linux"):
        return OS.LINUX
    if platform == "darwin":
        return OS.MACOS
    if platform.startswith("win"):
        return OS.WINDOWS
    return OS.OTHER


_POSIX_UNITY_GATEWAY_MANAGED_SETTINGS_PATH = Path("/etc/unitygateway/managed-settings.json")
# Kilo Code's machine-wide managed config, which Kilo applies over user and project config.
KILO_SYSTEM_CONFIG_PATHS = {
    OS.LINUX: Path("/etc/kilo/kilo.json"),
    OS.MACOS: Path("/Library/Application Support/kilo/kilo.json"),
}
# OpenCode's machine-wide managed config, which OpenCode applies over user and project config.
OPENCODE_SYSTEM_CONFIG_PATHS = {
    OS.LINUX: Path("/etc/opencode/opencode.json"),
    OS.MACOS: Path("/Library/Application Support/opencode/opencode.json"),
}
COPILOT_MANAGED_SETTINGS_PATHS = {
    OS.LINUX: Path("/etc/github-copilot/managed-settings.json"),
    OS.MACOS: Path("/Library/Application Support/GitHubCopilot/managed-settings.json"),
}


def copilot_managed_settings_path() -> Path | None:
    """GitHub Copilot's device managed settings, which every Copilot client on the machine reads."""
    if current_os() is OS.WINDOWS:
        return _windows_copilot_managed_settings_path()
    return COPILOT_MANAGED_SETTINGS_PATHS.get(current_os())


def unity_gateway_managed_settings_path() -> Path:
    """The machine-wide workspace policy: root-owned on Linux/macOS, administrator-only under
    ProgramData on Windows (readable by every user, like the other machine-wide agent files)."""
    if current_os() is OS.WINDOWS:
        return system_cross_os.windows_program_data_dir() / "UnityGateway" / "managed-settings.json"
    return _POSIX_UNITY_GATEWAY_MANAGED_SETTINGS_PATH


UNITY_GATEWAY_MANAGED_SETTINGS_PATH = unity_gateway_managed_settings_path()


def published_agent_config_marker_path() -> Path:
    """The marker a managed run writes: root-owned on Linux/macOS, administrator-only under
    ProgramData on Windows."""
    if current_os() is OS.WINDOWS:
        return system_cross_os.windows_program_data_dir() / "UnityGateway" / "agents-state.json"
    return _POSIX_PUBLISHED_AGENT_CONFIG_MARKER_PATH


PUBLISHED_AGENT_CONFIG_MARKER_PATH = published_agent_config_marker_path()

_SUDO_REPLACE_TARGETS = {
    OS.LINUX: frozenset(
        {
            Path("/etc/claude-code/managed-settings.json"),
            Path("/etc/codex/managed_config.toml"),
            Path("/etc/codex/ug-model-catalog.json"),
            _POSIX_UNITY_GATEWAY_MANAGED_SETTINGS_PATH,
            _POSIX_PUBLISHED_AGENT_CONFIG_MARKER_PATH,
            CODEX_SYSTEM_REQUIREMENTS_PATH,
            CODEX_SYSTEM_CONFIG_PATH,
            KILO_SYSTEM_CONFIG_PATHS[OS.LINUX],
            OPENCODE_SYSTEM_CONFIG_PATHS[OS.LINUX],
            COPILOT_MANAGED_SETTINGS_PATHS[OS.LINUX],
            *(CLAUDE_HEADER_MOD_ROOTS[OS.LINUX] / name for name in CLAUDE_HEADER_MOD_FILES),
        }
    ),
    OS.MACOS: frozenset(
        {
            Path("/Library/Application Support/ClaudeCode/managed-settings.json"),
            Path("/etc/codex/managed_config.toml"),
            Path("/etc/codex/ug-model-catalog.json"),
            _POSIX_UNITY_GATEWAY_MANAGED_SETTINGS_PATH,
            _POSIX_PUBLISHED_AGENT_CONFIG_MARKER_PATH,
            CODEX_SYSTEM_REQUIREMENTS_PATH,
            CODEX_SYSTEM_CONFIG_PATH,
            CLAUDE_DESKTOP_POLICY_PATH,
            CLAUDE_DESKTOP_MDM_ROOT / "ug",
            CLAUDE_DESKTOP_MDM_ROOT / "otel-headers.sh",
            KILO_SYSTEM_CONFIG_PATHS[OS.MACOS],
            OPENCODE_SYSTEM_CONFIG_PATHS[OS.MACOS],
            COPILOT_MANAGED_SETTINGS_PATHS[OS.MACOS],
            *(CLAUDE_HEADER_MOD_ROOTS[OS.MACOS] / name for name in CLAUDE_HEADER_MOD_FILES),
        }
    ),
}


def set_config_scope(scope: str) -> None:
    global _config_scope
    if scope not in CONFIG_SCOPES:
        raise ValueError(f"Unknown config scope {scope!r}; expected one of {CONFIG_SCOPES}.")
    _config_scope = scope


def config_scope() -> str:
    return _config_scope


def set_machine_wide_only(enabled: bool) -> None:
    """Mark this run as an explicit ``ug configure --global``, which writes no per-user settings."""
    global _machine_wide_only
    _machine_wide_only = enabled


def machine_wide_only() -> bool:
    """Whether this run writes only machine-wide settings and leaves per-user agent settings alone.

    True only during an explicit ``ug configure --global``. ug's own state under ``~/.ucode`` and the
    Databricks login are still written, since the machine-wide settings rely on them.
    """
    return _machine_wide_only


def set_preserve_sessions(enabled: bool) -> None:
    """Toggle ``ug configure --preserve-sessions`` and clear per-run skip records."""
    global _preserve_sessions
    _preserve_sessions = enabled
    _preserve_sessions_skips.clear()
    _preserve_sessions_warned.clear()


def preserve_sessions() -> bool:
    """Whether this run skips writing files that can disrupt running agent sessions."""
    return _preserve_sessions


def preserve_sessions_skips() -> list[tuple[str, str]]:
    """``(agent, target)`` pairs skipped during this ``--preserve-sessions`` run."""
    return list(_preserve_sessions_skips)


def _preserve_sessions_agent_display(agent: str) -> str:
    return _PRESERVE_SESSIONS_AGENT_DISPLAY.get(agent, agent)


def preserve_sessions_skip_message(
    agent: str, target: str, *, dry_run: bool = False, command: str = "ug configure"
) -> str:
    display = _preserve_sessions_agent_display(agent)
    if dry_run:
        return (
            f"Would skip {target}: pending changes would not be written under "
            f"--preserve-sessions. Re-run `{command}` without --preserve-sessions when no "
            f"{display} sessions are running to apply."
        )
    return (
        f"Skipped {target}: pending changes were not written under --preserve-sessions. "
        f"Re-run `{command}` without --preserve-sessions when no {display} sessions are "
        "running to apply."
    )


def record_preserve_sessions_skip(agent: str, target: str, *, warn: bool = True) -> None:
    """Record a pending write skipped by ``--preserve-sessions`` and warn once per ``(agent, target)``."""
    key = (agent, target)
    if key in _preserve_sessions_warned:
        return
    _preserve_sessions_warned.add(key)
    _preserve_sessions_skips.append((agent, target))
    if not warn:
        return
    command = "ug configure --global" if machine_wide_only() else "ug configure"
    dry_run = is_dry_run()
    message = preserve_sessions_skip_message(agent, target, dry_run=dry_run, command=command)
    print_warning(f"[dry run] {message}" if dry_run else message)


def managed_file_has_changes(
    current_text: str | None, current_doc: dict, desired_doc: dict
) -> bool:
    """Whether ``desired_doc`` differs semantically from the file on disk (UA versions masked)."""
    if current_text is None:
        return True
    return not is_semantically_equal(
        mask_user_agent_versions(current_doc),
        mask_user_agent_versions(desired_doc),
    )


def privileged_files_have_changes(files: Mapping[Path, str | None]) -> bool:
    """Whether any allowlisted privileged file differs in bytes from its desired content."""
    for path, text in files.items():
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        desired = text.encode("utf-8") if text is not None else None
        if current != desired:
            return True
    return False


def per_user_paths(paths: list[str]) -> list[str]:
    """The ``paths`` inside a user's home folder, where other users may not be able to run them.

    Checks each path both as given and with symlinks resolved, since a shared ``/usr/local/bin/ug``
    can still point into one user's home."""
    home = Path.home()
    # A home of the filesystem root (HOME=/, as some MDM and system jobs run) holds every path.
    roots = [home] if home.parent != home else []
    if (profiles := system_cross_os.user_profiles_dir()) is not None:
        roots.append(profiles)
    found = []
    for path in paths:
        candidates = {Path(path).absolute(), Path(path).resolve()}
        if any(c.is_relative_to(root) for c in candidates for root in roots):
            found.append(path)
    return found


def _trusted_marker_uids() -> frozenset[int]:
    """POSIX UIDs trusted to own the machine-wide published-config marker (root and ``_ugwriter``)."""
    uids = {0}
    if current_os() is not OS.WINDOWS:
        try:
            import pwd

            uids.add(pwd.getpwnam("_ugwriter").pw_uid)
        except (ImportError, KeyError):
            pass
    return frozenset(uids)


def published_agent_config_marker() -> dict | None:
    """The marker a managed run left on this machine, or None when it left none.

    Only a root/``_ugwriter``-owned (Linux/macOS) or administrator-owned (Windows) regular
    file counts, so a developer can't create or forge one.
    """
    os_kind = current_os()
    if os_kind not in MANAGED_FILES_SUPPORTED_OSES:
        return None
    try:
        info = PUBLISHED_AGENT_CONFIG_MARKER_PATH.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    if os_kind is OS.WINDOWS:
        from ucode.os_compatibility import windows_machine_paths

        if not windows_machine_paths.is_admin_owned(PUBLISHED_AGENT_CONFIG_MARKER_PATH):
            return None
    elif info.st_uid not in _trusted_marker_uids() or info.st_mode & 0o022:
        return None
    try:
        data = json.loads(PUBLISHED_AGENT_CONFIG_MARKER_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def published_agent_config_agent_state(marker: dict | None, agent: str) -> dict:
    """Per-agent state dictionary from a published-agent-config marker, or ``{}``."""
    if not isinstance(marker, dict):
        return {}
    agents = marker.get("agents")
    if not isinstance(agents, dict):
        return {}
    entry = agents.get(agent)
    return entry if isinstance(entry, dict) else {}


def published_agent_config_used() -> bool:
    """Whether this machine's machine-wide agent settings come from a published agent configuration."""
    return published_agent_config_marker() is not None


def managed_settings_skipped() -> bool:
    """Whether OS-managed settings are opted out via ``UG_SKIP_OS_SETTINGS`` or the ``user`` scope.

    Set the variable to ``1``/``true``/``yes``/``on`` to make ucode skip updating the
    root-owned managed files (Claude Code ``managed-settings.json``, Codex ``managed_config.toml``
    or, on Windows, ``requirements.toml``). Read-only checks such as Claude's external
    ``modelPicker`` still inspect an existing file because Claude Code always loads it.
    ucode then relies solely on its per-user settings, which is enough for a single-user setup that
    always launches through ``ug`` and never needs a bare ``claude``/``codex`` to reach the gateway.
    Skips the privileged ``sudo`` step entirely, so an interactive run is never prompted for a
    password and never hits the "OS-managed settings could not be updated" failure on hosts where
    that write is blocked. ug also trusts whatever OS-managed files exist and doesn't check them
    against its own settings; the agents apply their native precedence. ``ug configure --user`` has
    the same effect, and so does :func:`published_agent_config_used`, because then only the managed
    run, an explicit ``ug configure --global`` (:func:`machine_wide_only`), writes the machine-wide
    files.
    """
    return (
        env_bool(SKIP_OS_SETTINGS_ENV)
        or _config_scope == "user"
        or (published_agent_config_used() and not _machine_wide_only)
    )


def managed_files_supported() -> bool:
    """True on the platforms whose managed-settings write path is implemented.

    Linux and macOS write through `sudo`; Windows writes directly from an elevated process.
    ``UG_SKIP_OS_SETTINGS`` also opts out entirely, which routes managed MCP servers to the user
    scope instead of the OS-managed file.
    """
    if managed_settings_skipped():
        return False
    return current_os() in MANAGED_FILES_SUPPORTED_OSES


def claude_header_mod_install_root() -> Path | None:
    """OS-specific path of ug's Claude managed mods, regardless of write opt-outs."""
    if current_os() is OS.WINDOWS:
        return _windows_claude_header_mod_root()
    return CLAUDE_HEADER_MOD_ROOTS.get(current_os())


def claude_header_mod_root() -> Path | None:
    """Where ug installs its Claude header mod, or ``None`` where it installs none."""
    if managed_settings_skipped():
        return None
    return claude_header_mod_install_root()


def _windows_claude_header_mod_root() -> Path:
    # Beside the managed file, so it inherits Program Files' administrator-only write access.
    return windows_claude_managed_settings_path().parent / "ucode-plugins"


def claude_desktop_org_plugin_path() -> Path | None:
    if current_os() is OS.MACOS:
        return Path("/Library/Application Support/Claude/org-plugins/ug")
    if current_os() is OS.WINDOWS:
        return system_cross_os.windows_program_files_dir() / "Claude" / "org-plugins" / "ug"
    return None


def windows_desktop_mdm_root() -> Path:
    return system_cross_os.windows_program_files_dir() / "UnityGateway" / "claude-desktop-mdm"


def windows_desktop_mdm_files() -> set[Path]:
    return {
        windows_desktop_mdm_root() / name
        for name in ("runtime.py", "otel-headers.cmd", "ownership.json")
    }


def replace_privileged_bundle(path: Path, source: Path | None) -> None:
    """Copy or remove UG's Desktop organization plugin."""
    if path != claude_desktop_org_plugin_path():
        raise RuntimeError(f"Refusing unexpected privileged bundle target: {path}")
    if is_dry_run():
        return
    for folder in (path, *path.parents):
        if folder.is_symlink() or folder.is_junction():
            raise RuntimeError(f"Refusing linked Desktop plugin path: {folder}")
    if current_os() is OS.WINDOWS:
        _replace_windows_desktop_bundle(path, source)
        return
    if current_os() is not OS.MACOS:
        raise RuntimeError("System Desktop plugins require macOS.")
    if source is None and not path.exists():
        return
    try:
        with managed_write_session():
            if _sudo_may_prompt():
                _print_managed_write_permission("Claude Desktop")
            _session_worker().replace(
                path, str(source.resolve()) if source is not None else "-", operation="BUNDLE"
            )
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(getattr(exc, "stderr", None) or exc).strip()
        raise ManagedFileWriteUnavailable(
            f"Could not update Desktop plugin at {path}: {detail}. Resolve the error and retry."
        ) from exc


def _replace_windows_desktop_bundle(path: Path, source: Path | None) -> None:
    from ucode.os_compatibility import windows_machine_paths

    if not system_cross_os.is_admin():
        raise PermissionError("administrator rights are required")
    windows_machine_paths.validate(path)
    windows_machine_paths.validate_tree(path)
    if source is None and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    windows_machine_paths.validate(path.parent, required=True)
    staging = path.parent / f".ug-plugin-{uuid.uuid4().hex}"
    staging.mkdir()
    replacement = staging / "new"
    backup = staging / "previous"
    published = False
    try:
        if source is not None:
            windows_machine_paths.validate_tree(source)
            shutil.copytree(source, replacement)
            windows_machine_paths.validate(replacement, required=True)
        if path.exists():
            path.rename(backup)
        try:
            if source is not None:
                replacement.rename(path)
        except OSError:
            if backup.exists():
                backup.rename(path)
            raise
        published = True
    finally:
        if published or not backup.exists():
            shutil.rmtree(staging)


def reconcile_privileged_files(files: Mapping[Path, str | None], *, display: str) -> None:
    """Update or remove changed allowlisted root-owned files through the existing sudo helpers.

    Without a terminal it runs ``sudo -n``, so a headless ``ug configure`` installs them where sudo
    needs no password, as it does the workspace policy."""
    changed = []
    for path, text in files.items():
        try:
            current = path.read_bytes()
        except FileNotFoundError:
            current = None
        desired = text.encode("utf-8") if text is not None else None
        if current != desired:
            changed.append((path, text))
    if changed and _sudo_may_prompt():
        _print_managed_write_permission(display)
    for path, text in changed:
        if text is None:
            if current_os() is not OS.WINDOWS:
                _validate_sudo_replace_target(path)
            _privileged_remove(path)
        elif current_os() is OS.WINDOWS:
            _windows_replace(path, text)
        else:
            _sudo_replace(path, text)


def remove_privileged_tree(root: Path, *, empty_only: bool = False) -> None:
    """Remove a root-owned folder ug owns entirely, such as its header mod's, through sudo."""
    if root.is_symlink():
        raise RuntimeError(f"Refusing to remove {root} through a symlink.")
    if current_os() is OS.WINDOWS:
        if (
            root not in {_windows_claude_header_mod_root(), windows_desktop_mdm_root()}
            or root.is_junction()
        ):
            raise RuntimeError(f"Refusing to remove unexpected folder {root}.")
        if root == windows_desktop_mdm_root():
            from ucode.os_compatibility import windows_machine_paths

            windows_machine_paths.validate(root)
            if not empty_only:
                raise RuntimeError("Desktop runtime directories may only be removed when empty.")
        if root.exists():
            if not system_cross_os.is_admin():
                raise PermissionError("administrator rights are required")
            if empty_only:
                root.rmdir()
            else:
                shutil.rmtree(root)
        return
    if root.exists():
        command = ("rmdir", "--", str(root)) if empty_only else ("rm", "-rf", "--", str(root))
        subprocess_cross_os.run(_sudo_command(*command), capture_output=True, text=True, check=True)


def windows_claude_managed_settings_path() -> Path:
    """The only machine-wide settings file Claude Code reads on Windows."""
    return system_cross_os.windows_program_files_dir() / "ClaudeCode" / "managed-settings.json"


CODEX_REQUIREMENTS_FILE = "requirements.toml"


def windows_codex_managed_settings_path() -> Path:
    """Codex's admin-enforced settings on Windows: ``requirements.toml``, which outranks the
    user's config and ``-c``."""
    return system_cross_os.windows_program_data_dir() / "OpenAI" / "Codex" / CODEX_REQUIREMENTS_FILE


def windows_codex_system_config_path() -> Path:
    """Codex's machine-wide defaults on Windows: ``%ProgramData%\\OpenAI\\Codex\\config.toml``."""
    return system_cross_os.windows_program_data_dir() / "OpenAI" / "Codex" / "config.toml"


def codex_system_config_path() -> Path | None:
    """Codex's machine-wide ``config.toml`` path on the current OS, if supported."""
    os_kind = current_os()
    if os_kind in (OS.LINUX, OS.MACOS):
        return CODEX_SYSTEM_CONFIG_PATH
    if os_kind is OS.WINDOWS:
        return windows_codex_system_config_path()
    return None


def kilo_system_config_path() -> Path | None:
    """Kilo Code's machine-wide managed ``kilo.json`` on the current OS, if ug writes one there."""
    if current_os() is OS.WINDOWS:
        return windows_kilo_managed_config_path()
    return KILO_SYSTEM_CONFIG_PATHS.get(current_os())


def windows_kilo_managed_config_path() -> Path:
    """Kilo Code's machine-wide managed config on Windows: ``%ProgramData%\\kilo\\kilo.json``."""
    return system_cross_os.windows_program_data_dir() / "kilo" / "kilo.json"


def opencode_system_config_path() -> Path | None:
    """OpenCode's machine-wide managed ``opencode.json`` on the current OS, if ug writes one there."""
    if current_os() is OS.WINDOWS:
        return windows_opencode_managed_config_path()
    return OPENCODE_SYSTEM_CONFIG_PATHS.get(current_os())


def windows_opencode_managed_config_path() -> Path:
    """OpenCode's machine-wide managed config on Windows: ``%ProgramData%\\opencode\\opencode.json``."""
    return system_cross_os.windows_program_data_dir() / "opencode" / "opencode.json"


def codex_model_catalog_path(system_config: Path | None = None) -> Path | None:
    """ug's machine-wide Codex model catalog beside the system ``config.toml`` that names it."""
    path = codex_system_config_path() if system_config is None else system_config
    return path.with_name(CODEX_MODEL_CATALOG_NAME) if path is not None else None


def windows_codex_model_catalog_path() -> Path:
    """ug's machine-wide Codex model catalog beside the Windows system ``config.toml``."""
    return windows_codex_system_config_path().with_name(CODEX_MODEL_CATALOG_NAME)


def read_managed_file(path: Path) -> str | None:
    """Read a managed file strictly, returning ``None`` only when it is absent."""
    try:
        # utf-8-sig: Windows PowerShell 5.1 writes a BOM that JSON and TOML parsers reject.
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"Cannot read managed settings at {path}: {exc}") from exc


def machine_managed_file_is_trusted(path: Path) -> bool:
    """Whether an OS-managed file is owned by root or an administrator, not a developer."""
    if current_os() is OS.WINDOWS:
        from ucode.os_compatibility import windows_machine_paths

        return windows_machine_paths.is_admin_owned(path)
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022


def managed_file_fingerprint(path: Path) -> dict[str, int | bool]:
    """Return metadata sufficient to detect normal MDM replacement or in-place edits."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {"exists": False}
    except OSError as exc:
        raise RuntimeError(f"Cannot inspect managed settings at {path}: {exc}") from exc
    return {
        "exists": True,
        "device": stat.st_dev,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "ctime_ns": stat.st_ctime_ns,
    }


def managed_file_is_verified(
    state: dict, tool: str, path: Path, *, required_scope: str | None = None
) -> bool:
    """Fast cached-launch guard: one stat and no content parsing when unchanged."""
    records = state.get("managed_file_fingerprints")
    if not isinstance(records, dict):
        return False
    record = records.get(tool)
    if not isinstance(record, dict):
        return False
    if record.get("version") != MANAGED_FINGERPRINT_VERSION or record.get("path") != str(path):
        return False
    if required_scope is not None and record.get("scope") != required_scope:
        return False
    try:
        return record.get("fingerprint") == managed_file_fingerprint(path)
    except RuntimeError:
        return False


def mark_managed_file_verified(
    state: dict, tool: str, path: Path, *, scope: str = "managed"
) -> None:
    records = dict(state.get("managed_file_fingerprints") or {})
    records[tool] = {
        "version": MANAGED_FINGERPRINT_VERSION,
        "path": str(path),
        "scope": scope,
        "fingerprint": managed_file_fingerprint(path),
    }
    state["managed_file_fingerprints"] = records


def managed_file_scope(state: dict, tool: str) -> str:
    """Return the scope recorded for ``tool``'s last managed-file verification, else ``"managed"``.

    Lets a second writer to the same file (the MCP reconcile, which runs after the model reconcile)
    refresh the fingerprint without discarding the first writer's ``relay-compatible`` or
    ``local-compatible`` scope."""
    records = state.get("managed_file_fingerprints")
    record = records.get(tool) if isinstance(records, dict) else None
    scope = record.get("scope") if isinstance(record, dict) else None
    return scope if isinstance(scope, str) else "managed"


def _sudo_may_prompt() -> bool:
    """A terminal is attached, so sudo can prompt and the persistent worker is usable."""
    return current_os() is not OS.WINDOWS and sys.stdin.isatty()


_sudo_needs_password_cache: bool | None = None


def _sudo_needs_password() -> bool:
    """False when sudo is passwordless, so the "Enter password" note would be misleading.

    Informs that note and interactive-wait metrics; whether and how writes happen is unchanged.
    Skips the probe (and assumes a prompt) on Windows and in dry-run mode, where no sudo is run."""
    global _sudo_needs_password_cache
    if current_os() is OS.WINDOWS or is_dry_run():
        return True
    if _sudo_needs_password_cache is None:
        try:
            result = subprocess_cross_os.run(
                [_SUDO, "-n", "true"], capture_output=True, timeout=10, check=False
            )
            _sudo_needs_password_cache = result.returncode != 0
        except (OSError, subprocess.SubprocessError):
            _sudo_needs_password_cache = True
    return _sudo_needs_password_cache


def _print_password_note(message: str) -> None:
    if _sudo_needs_password():
        # print_important, not print_note: a headless Sandbox run must still see the prompt.
        print_important(message)


def request_explicit_managed_writes(command: str | None = "ug configure") -> None:
    """Mark this run as the explicit ``command`` (``ug configure`` or ``ug revert``); ``None``
    clears it. Error messages name the command to rerun.

    Those commands always attempt the machine-wide writes, with or without a terminal, so an
    interactive and a headless run take the same path. The write itself settles privilege: root
    writes directly, a terminal lets sudo prompt, and otherwise ``sudo -n`` either succeeds or
    fails with an actionable error. Launches still need a terminal or a file to repair."""
    global _explicit_managed_command
    _explicit_managed_command = command


def explicit_managed_writes() -> bool:
    """Whether this run is an explicit ``ug configure`` or ``ug revert``."""
    return _explicit_managed_command is not None


def managed_writes_allowed(*, repair_existing: bool = False) -> bool:
    """Whether this run may write the OS-managed files.

    ``ug configure`` and ``ug revert`` always may; the write decides whether privilege is available.
    Otherwise writes need an interactive terminal or an existing file to repair in place. Windows
    has nothing to prompt with, so only an elevated (or SYSTEM) process may write there."""
    if _explicit_managed_command is not None:
        return True
    if current_os() is not OS.WINDOWS:
        return _sudo_may_prompt() or repair_existing
    return system_cross_os.is_admin()


def _windows_admin_required_message(display: str, path: Path, command: str) -> str:
    return (
        f"Updating {display} machine-wide settings at {path} requires administrator rights. "
        f"Run `{command}` from an elevated terminal (Run as administrator), or ask your "
        "administrator to run it."
    )


@contextmanager
def managed_write_batch(displays: list[str]) -> Iterator[None]:
    """Group setup messaging for agents configured in one command."""
    global _managed_write_batch, _managed_write_notice_shown

    previous_batch = _managed_write_batch
    previous_notice = _managed_write_notice_shown
    _managed_write_batch = tuple(dict.fromkeys(displays))
    _managed_write_notice_shown = False
    try:
        yield
        if _managed_write_notice_shown:
            print_success(f"Settings configured for {' and '.join(_managed_write_batch)}")
    finally:
        _managed_write_batch = previous_batch
        _managed_write_notice_shown = previous_notice


def warn_managed_write_skipped(path: Path, current: dict, desired: dict) -> None:
    """Tell configure that ``path`` still lacks ug's settings because this run can't write it.

    Launches reconfigure on every run outside a configure batch, so they stay quiet."""
    if not _managed_write_batch or is_dry_run():
        return
    if is_semantically_equal(mask_user_agent_versions(current), mask_user_agent_versions(desired)):
        return
    if current_os() is OS.WINDOWS:
        print_warning(
            f"{path} wasn't updated: writing it needs administrator rights. Run `ug configure` "
            "from an elevated terminal to update it."
        )
        return
    print_warning(
        f"{path} wasn't updated: this run has no terminal to approve sudo. Run `ug configure` "
        "to update it."
    )


@contextmanager
def managed_write_session() -> Iterator[None]:
    """Share one lazy sudo worker across managed-file replacements in a command.

    Unchanged reconciliations never start the worker. Nested sessions share the outer worker and
    only the outermost exit closes it.
    """
    global _managed_write_session_depth, _managed_write_worker

    _managed_write_session_depth += 1
    try:
        yield
    finally:
        _managed_write_session_depth -= 1
        if _managed_write_session_depth == 0:
            worker = _managed_write_worker
            _managed_write_worker = None
            if worker is not None:
                unwinding = sys.exc_info()[0] is not None
                try:
                    worker.close()
                except Exception as exc:  # noqa: BLE001 -- preserve the original setup failure
                    if not unwinding:
                        raise RuntimeError(
                            "Could not close the privileged settings session."
                        ) from exc
                    print_warning("The privileged settings session did not close cleanly.")


def _print_managed_write_permission(display: str) -> None:
    global _managed_write_notice_shown

    if _managed_write_session_depth:
        # The worker is lazy: this message immediately precedes its first sudo invocation. Once it
        # exists, later Claude/Codex and MCP reconciliations reuse the same authenticated process
        # and must not tell the developer to enter their password again. A reused worker still
        # counts as a write in the current batch, so its success summary is printed.
        if _managed_write_worker is not None and _managed_write_worker.usable:
            _managed_write_notice_shown = True
            return
        _print_password_note("Enter password once to configure machine-wide coding agent settings.")
        _managed_write_notice_shown = True
        return
    if not _managed_write_batch:
        _print_password_note(f"Enter password to configure settings for {display}.")
        return
    if _managed_write_notice_shown:
        return

    displays = " and ".join(_managed_write_batch)
    _print_password_note(f"Enter password to configure settings for {displays}.")
    _managed_write_notice_shown = True


@dataclass
class ManagedFileSnapshots:
    """The pre-ucode baseline and ucode's last write for a managed file, for a three-way merge."""

    original_before_ug: dict | None
    last_applied_by_ug: dict | None
    # Picker values ug itself last wrote to this file; only these may later be reverted.
    ug_picker: dict | None = None
    # ``[path, value]`` leaves ug last delivered here from the admin's agent_native_settings.
    settings_passthrough: list | None = None
    # ``[path, value]`` trace leaves ug last wrote here; None when never recorded (older manifest).
    ug_tracing: list | None = None


def managed_file_snapshots(tool: str, parser: ManagedParser) -> ManagedFileSnapshots:
    """Return the parsed baseline and last-applied snapshots of ``tool``'s managed file.

    ``original_before_ug`` is the pre-ucode baseline; ``last_applied_by_ug`` is what ucode last
    wrote. A caller reverting a value ucode owns compares the live value against
    ``last_applied_by_ug`` (unchanged since ucode wrote it) and restores ``original_before_ug`` (the
    value before ucode, if any) as a three-way merge, so it removes only what ucode itself introduced
    and never an administrator's own or edited entry. Either field is None when its snapshot is absent
    or cannot be read/parsed, so callers fall back to keeping the live value.
    """

    def _parse(text: str | None) -> dict | None:
        if text is None:
            return None
        try:
            return parser(text)
        except Exception:  # noqa: BLE001 - an unparseable snapshot just means "unknown".
            return None

    try:
        entry = _manifest_files(_load_manifest()).get(tool)
        if not isinstance(entry, dict):
            return ManagedFileSnapshots(None, None)
        ug_picker = entry.get("ug_picker")
        passthrough = entry.get("settings_passthrough")
        ug_tracing = entry.get("ug_tracing")
        return ManagedFileSnapshots(
            _parse(_snapshot_text(entry, "backup_file")),
            _parse(_snapshot_text(entry, "last_applied_file")),
            ug_picker if isinstance(ug_picker, dict) else None,
            passthrough if isinstance(passthrough, list) else None,
            ug_tracing if isinstance(ug_tracing, list) else None,
        )
    except RuntimeError:
        return ManagedFileSnapshots(None, None)


def record_ug_picker(tool: str, picker: dict) -> None:
    """Record the picker values ug just confirmed in ``tool``'s managed file; empty clears it.

    Kept in the file-keyed manifest because the managed file is machine-wide, not per workspace. An
    unreadable manifest or a file ug never wrote leaves no record, so nothing is later reverted."""
    if is_dry_run():
        return
    try:
        manifest = _load_manifest()
    except RuntimeError:
        return
    entry = _manifest_files(manifest).get(tool)
    if not isinstance(entry, dict) or entry.get("ug_picker", {}) == picker:
        return
    if picker:
        entry["ug_picker"] = picker
    else:
        entry.pop("ug_picker", None)
    _write_manifest(manifest)


def record_ug_tracing(tool: str, leaves: list) -> None:
    """Record the ``[path, value]`` trace leaves ug just wrote to ``tool``'s managed file.

    Unlike the picker record, an empty list is kept: it tells a later run that ug wrote no trace
    values, as opposed to an older manifest that never recorded them."""
    if is_dry_run():
        return
    try:
        manifest = _load_manifest()
    except RuntimeError:
        return
    entry = _manifest_files(manifest).get(tool)
    if not isinstance(entry, dict) or entry.get("ug_tracing") == leaves:
        return
    entry["ug_tracing"] = leaves
    _write_manifest(manifest)


def record_settings_passthrough(tool: str, leaves: list) -> None:
    """Record the agent_native_settings leaves ug just confirmed in ``tool``'s managed file.

    File-keyed like :func:`record_ug_picker`: the managed file is machine-wide, so a launch for any
    workspace must see what ug last delivered there to withdraw what that workspace doesn't set."""
    if is_dry_run():
        return
    try:
        manifest = _load_manifest()
    except RuntimeError:
        return
    entry = _manifest_files(manifest).get(tool)
    if not isinstance(entry, dict) or entry.get("settings_passthrough", []) == leaves:
        return
    if leaves:
        entry["settings_passthrough"] = leaves
    else:
        entry.pop("settings_passthrough", None)
    _write_manifest(manifest)


def managed_file_conflicts(
    existing: dict, desired: dict, owned_paths: list[list[str]]
) -> list[str]:
    """Return managed leaves that would override ucode's local settings."""
    conflicts: list[str] = []
    existing = cast(dict, mask_user_agent_versions(existing))
    desired = cast(dict, mask_user_agent_versions(desired))
    for path in owned_paths:
        existing_value = _path_value(existing, path)
        if existing_value is _MISSING:
            continue
        if existing_value != _path_value(desired, path):
            conflicts.append(".".join(path))
    return conflicts


def _unwrap(value: object) -> object:
    """Return a plain-Python view of a value, unwrapping tomlkit items so it compares by content."""
    unwrap = getattr(value, "unwrap", None)
    if callable(unwrap):
        try:
            return unwrap()
        except Exception:  # noqa: BLE001
            return value
    return value


# Header-safe version text only, so a token copied out of a managed file can't break a header.
_VERSION = r"[0-9A-Za-z.+_-]+"


# Optional trailing parenthesized platform; generic so new fields never break matching, and
# absent in User-Agents written by older ug versions.
_PLATFORM_SUFFIX = r"(?: \([^()]*\))?"


def ug_agent_token(user_agent: str, agent: str) -> str | None:
    """The ``<agent>/<v>`` token of ug's exact ``ucode/<v> <agent>/<v>[ (<os>; <arch>)]`` User-Agent,
    else None."""
    match = re.fullmatch(
        rf"ucode/{_VERSION} ({re.escape(agent)}/{_VERSION}){_PLATFORM_SUFFIX}", user_agent
    )
    return match.group(1) if match else None


_UG_USER_AGENT = re.compile(rf"ucode/{_VERSION} ([a-z][a-z0-9-]*)/{_VERSION}( \([^()]*\))?")


def same_ug_user_agent(first: str, second: str) -> bool:
    """Whether two ug User-Agents name the same agent and platform; their versions may differ."""
    a, b = _UG_USER_AGENT.fullmatch(first.strip()), _UG_USER_AGENT.fullmatch(second.strip())
    return a is not None and b is not None and a.groups() == b.groups()


# Stands in for both versions where a ug User-Agent must stay the same across upgrades.
UNVERSIONED_TOKEN = "managed"


def unversioned_ug_user_agent(user_agent: str) -> str:
    """``user_agent`` with both versions replaced by ``UNVERSIONED_TOKEN`` if it is ug's, else as is."""
    match = _UG_USER_AGENT.fullmatch(user_agent.strip())
    if match is None:
        return user_agent
    agent, platform = match.group(1), match.group(2) or ""
    return f"ucode/{UNVERSIONED_TOKEN} {agent}/{UNVERSIONED_TOKEN}{platform}"


def mask_user_agent_versions(value: object, key: object = None) -> object:
    """Copy of a parsed managed document with the versions in ug's ``ucode/<v> <agent>/<v>``
    User-Agent masked. They change on every ug or agent upgrade, which alone must not rewrite (and
    prompt for sudo to replace) the root-owned file. The ``(<os>; <arch>)`` suffix is dropped too:
    it describes the machine that owns the file, and keeping it would force one sudo rewrite on the
    first ug upgrade that adds it. Its ``mdm`` field is kept during ``ug configure``/``ug revert``,
    so adding or dropping ``--mdm`` rewrites a file that no longer matches; a launch ignores it, so an unsaved
    MDM change never becomes a policy conflict. Only User-Agent headers are masked: a
    ``User-Agent`` key, or a ``User-Agent:`` line in a header string; every other value compares
    exactly."""
    value = _unwrap(value)
    if isinstance(value, Mapping):
        return {name: mask_user_agent_versions(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [mask_user_agent_versions(item) for item in value]
    if not isinstance(value, str):
        return value
    if _is_user_agent(key):
        return _mask_ug_user_agent(value)
    lines = []
    for line in value.split("\n"):
        name, separator, header_value = line.partition(":")
        if separator and _is_user_agent(name.strip()):
            line = f"{name}{separator} {_mask_ug_user_agent(header_value.strip())}"
        lines.append(line)
    return "\n".join(lines)


def _is_user_agent(name: object) -> bool:
    return isinstance(name, str) and name.casefold() == "user-agent"


def _mask_ug_user_agent(user_agent: str) -> str:
    match = _UG_USER_AGENT.fullmatch(user_agent.strip())
    if not match:
        return user_agent
    marked = (match.group(2) or "").endswith("; mdm)")
    mdm = " (mdm)" if marked and explicit_managed_writes() else ""
    return f"ucode/* {match.group(1)}/*{mdm}"


def is_semantically_equal(current: object, desired: object) -> bool:
    """Whether two parsed configs are equal ignoring map order, keeping array order, with strict scalar types."""
    current, desired = _unwrap(current), _unwrap(desired)
    if isinstance(current, bool) or isinstance(desired, bool):
        return isinstance(current, bool) and isinstance(desired, bool) and current == desired
    if isinstance(current, dict) and isinstance(desired, dict):
        if set(current.keys()) != set(desired.keys()):
            return False
        return all(is_semantically_equal(current[key], desired[key]) for key in current)
    if isinstance(current, (list, tuple)) and isinstance(desired, (list, tuple)):
        if len(current) != len(desired):
            return False
        return all(is_semantically_equal(a, b) for a, b in zip(current, desired, strict=True))
    if isinstance(current, float) and isinstance(desired, float):
        return (math.isnan(current) and math.isnan(desired)) or current == desired
    if isinstance(current, int) and isinstance(desired, int):
        return current == desired
    if isinstance(current, str) and isinstance(desired, str):
        return current == desired
    return type(current) is type(desired) and current == desired


def managed_file_status(
    state: dict,
    tool: str,
    path: Path | None,
    *,
    parser: ManagedParser | None = None,
) -> tuple[str, str]:
    """Return a read-only status and backup label for ``ucode status``."""
    if path is None:
        return "unsupported", "none"
    try:
        fingerprint = managed_file_fingerprint(path)
    except RuntimeError:
        return "unreadable", _backup_label(tool)
    records = state.get("managed_file_fingerprints")
    record = records.get(tool) if isinstance(records, dict) else None
    if not fingerprint.get("exists"):
        status = "missing" if isinstance(record, dict) else "not configured"
    elif not isinstance(record, dict):
        status = "not configured"
    elif managed_file_is_verified(state, tool, path):
        scope = record.get("scope")
        if scope == "local-compatible":
            status = "compatible (local settings)"
        elif scope == "relay-compatible":
            status = "compatible (relay settings)"
        else:
            status = "current"
    else:
        status = "drifted"
    if parser is not None and status in {"current", "drifted", "not configured"}:
        try:
            text = read_managed_file(path)
        except RuntimeError:
            status = "unreadable"
        else:
            try:
                if text is not None:
                    parser(text)
            except RuntimeError:
                status = "invalid"
    return status, _backup_label(tool)


@contextmanager
def _companion_update(
    companion: tuple[Path, str | None] | None, *, display: str, managed_path: Path
) -> Iterator[None]:
    """Roll back the catalog when its managed-file update fails."""
    if companion is None:
        yield
        return
    path, desired = companion
    if path.is_symlink():
        raise RuntimeError(f"Refusing to update linked managed companion file {path}.")
    before = read_managed_file(path)
    managed_before = read_managed_file(managed_path)
    try:
        yield
    except Exception as exc:
        try:
            current = read_managed_file(path)
            if current != before:
                if current != desired:
                    raise RuntimeError(
                        f"{path} changed concurrently; its newer contents were retained"
                    )
                if before is None and read_managed_file(managed_path) != managed_before:
                    raise RuntimeError(
                        f"{managed_path} changed; retained {path} to avoid a missing reference"
                    )
                reconcile_privileged_files({path: before}, display=display)
        except Exception as rollback_error:
            raise RuntimeError(
                f"{display} settings update failed ({exc}); companion rollback also failed: "
                f"{rollback_error}. Repair the managed settings before retrying."
            ) from exc
        if isinstance(exc, (OSError, subprocess.CalledProcessError)):
            raise ManagedFileWriteUnavailable(
                f"Could not update {display} companion file: {exc}"
            ) from exc
        raise


@contextmanager
def managed_companion_file(
    tool: str, managed_path: Path, companion: tuple[Path, str | None] | None, *, display: str
) -> Iterator[None]:
    """Back up a referenced file and update it around the caller's settings write."""
    if companion is None or is_dry_run() or not managed_files_supported():
        yield
        return
    path, desired = companion
    if path.is_symlink():
        raise RuntimeError(f"Refusing to update linked managed companion file {path}.")
    original = read_managed_file(path)
    if original == desired:
        yield
        return
    _ensure_backup(tool, managed_path, read_managed_file(managed_path))
    manifest = _load_manifest()
    snapshots = _manifest_files(manifest)[tool].setdefault("companion_files", {})
    if str(path) not in snapshots:
        snapshot = {"original_existed": original is not None}
        if original is not None:
            filename = f"{tool}-companion-{_sha256(str(path))}.backup"
            _write_private_file(MANAGED_BACKUP_DIR / filename, original)
            snapshot.update(backup_file=filename, original_sha256=_sha256(original))
        snapshots[str(path)] = snapshot
        _write_manifest(manifest)
    with _companion_update(companion, display=display, managed_path=managed_path):
        if desired is not None:
            reconcile_privileged_files({path: desired}, display=display)
        yield
        if desired is None:
            reconcile_privileged_files({path: None}, display=display)
        # A catalog-only update still needs a last-applied TOML snapshot for revert.
        if "last_applied_file" not in _manifest_files(_load_manifest())[tool]:
            text = read_managed_file(managed_path)
            if text is None:
                raise RuntimeError(
                    f"Managed settings disappeared during the update: {managed_path}"
                )
            _record_last_applied(tool, managed_path, text, [])
        manifest = _load_manifest()
        _manifest_files(manifest)[tool]["companion_files"][str(path)]["last_applied_sha256"] = (
            _sha256(desired) if desired is not None else None
        )
        _write_manifest(manifest)


def reconcile_managed_file(
    path: Path,
    desired_text: str,
    *,
    tool: str,
    display: str,
    owned_paths: list[list[str]],
    parser: ManagedParser,
    quiet: bool = False,
) -> str:
    """Back up, atomically write, and verify one OS-managed settings file.

    The first pre-ucode contents are retained until ``ucode revert``. Subsequent writes update only
    the last-applied snapshot used for drift-safe three-way restoration. A difference only in ug's
    User-Agent versions counts as unchanged (see ``mask_user_agent_versions``).
    """
    return _reconcile_managed_file(
        path,
        desired_text,
        tool=tool,
        display=display,
        owned_paths=owned_paths,
        parser=parser,
        dumper=None,
        expected_current_text=None,
        quiet=quiet,
    )


def _reconcile_managed_file(
    path: Path,
    desired_text: str,
    *,
    tool: str,
    display: str,
    owned_paths: list[list[str]],
    parser: ManagedParser,
    dumper: ManagedDumper | None,
    expected_current_text: str | None,
    quiet: bool,
) -> str:
    if not managed_files_supported():
        print_warning(
            f"{display}: OS-managed settings aren't supported on this platform; skipped {path}."
        )
        return "unsupported"
    if path.is_symlink():
        raise RuntimeError(
            f"Refusing to update {display} managed settings through symlink {path}. "
            "Replace it with a regular file or contact your administrator."
        )
    current_text = read_managed_file(path)
    if expected_current_text is not None and current_text != expected_current_text:
        raise RuntimeError(
            f"{display} managed settings changed while preparing the update at {path}. "
            "Run the command again."
        )
    if not managed_writes_allowed(repair_existing=current_text is not None) and not is_dry_run():
        if current_os() is not OS.WINDOWS:
            raise RuntimeError(
                f"Refusing to update {display} managed settings at {path} non-interactively. "
                "Run the command from an interactive terminal."
            )
        raise ManagedFileWriteUnavailable(
            _windows_admin_required_message(display, path, "ug configure")
        )
    if current_text == desired_text:
        return "unchanged"
    if current_text is not None:
        try:
            semantically_unchanged = is_semantically_equal(
                mask_user_agent_versions(parser(current_text)),
                mask_user_agent_versions(parser(desired_text)),
            )
        except RuntimeError:
            semantically_unchanged = False
        if semantically_unchanged:
            return "unchanged"
    if is_dry_run():
        via = "as administrator" if current_os() is OS.WINDOWS else "via sudo"
        console.print(f"\n[bold]\\[dry run] {path} ({via})[/bold]\n{desired_text}")
        return "written"

    created = current_text is None
    _ensure_backup(tool, path, current_text)
    snapshot_text = desired_text
    if dumper is not None and current_text is not None:
        entry = _manifest_files(_load_manifest())[tool]
        last_text = _snapshot_text(entry, "last_applied_file")
        if last_text is not None:
            last = parser(last_text)
            before = {tuple(key): value for key, value in _leaf_paths(parser(current_text), [])}
            desired = parser(desired_text)
            after = {tuple(key): value for key, value in _leaf_paths(desired, [])}
            # Retained external edits are not ug writes and must stay out of its revert snapshot.
            for key in dict.fromkeys([*before, *after]):
                if before.get(key, _MISSING) != after.get(key, _MISSING):
                    if key in after:
                        _set_path_value(last, list(key), after[key])
                    else:
                        _delete_path_value(last, list(key))
            if not is_semantically_equal(last, desired):
                snapshot_text = dumper(last)
    if _sudo_may_prompt():
        _print_managed_write_permission(display)
    if read_managed_file(path) != current_text:
        raise RuntimeError(
            f"{display} managed settings changed while ucode was preparing the update. "
            "ucode preserved the newer file; run the command again."
        )
    for attempt in range(2):
        try:
            _privileged_replace(path, desired_text)
        except PermissionError as exc:
            if _explicit_managed_command is not None:
                raise ManagedFileWriteUnavailable(
                    _windows_admin_required_message(display, path, _explicit_managed_command)
                    if current_os() is OS.WINDOWS
                    else _explicit_write_failure_message(display, path, str(exc))
                ) from exc
            if current_os() is not OS.WINDOWS:
                raise ManagedFileWriteUnavailable(
                    f"{display} cannot start because ucode could not update {path}: {exc}. "
                    "Run the ucode command from an interactive terminal and approve the "
                    "administrator prompt, or contact your administrator."
                ) from exc
            raise ManagedFileWriteUnavailable(
                f"{display} cannot start because ucode could not update {path}: {exc}. Check "
                "that it isn't read-only or open in another program, or contact your administrator."
            ) from exc
        except subprocess.CalledProcessError as exc:
            raise ManagedFileWriteUnavailable(_sudo_failure_message(path, display, exc)) from exc
        except OSError as exc:
            # E.g. no sudo binary in a slim container: report it like a denied write.
            raise ManagedFileWriteUnavailable(
                _explicit_write_failure_message(display, path, str(exc))
                if _explicit_managed_command is not None
                else f"{display} cannot start because ucode could not update {path}: {exc}. "
                "Contact your administrator."
            ) from exc

        written_text = read_managed_file(path)
        if written_text == desired_text:
            break
        if attempt == 0 and written_text == current_text:
            print_warning(
                f"{display} managed settings were restored during the update; retrying once."
            )
            continue
        if written_text == current_text:
            raise RuntimeError(
                f"{display} managed settings at {path} were updated but immediately restored by "
                "device management. Contact your administrator."
            )
        raise RuntimeError(
            f"{display} managed settings changed concurrently at {path}. ucode will not overwrite "
            "the newer policy; run the command again or contact your administrator."
        )
    _record_last_applied(tool, path, snapshot_text, owned_paths)
    if not _managed_write_batch and not quiet:
        print_success(f"Settings configured for {display}")
    return "created" if created else "written"


def withdraw_ug_managed_paths(
    tool: str,
    path: Path,
    paths: list[list[str]],
    *,
    display: str,
    parser: ManagedParser,
    dumper: ManagedDumper,
    apply: bool,
) -> bool:
    """Withdraw unchanged settings introduced by ug, retaining its baseline for later revert."""
    if not paths or not managed_files_supported():
        return False
    entry = _manifest_files(_load_manifest()).get(tool)
    if (
        not isinstance(entry, dict)
        or entry.get("path") != str(path)
        or not isinstance(entry.get("original_existed"), bool)
        or not isinstance(entry.get("owned_paths"), list)
    ):
        return False
    current_text = read_managed_file(path)
    last_text = _snapshot_text(entry, "last_applied_file")
    if current_text is None or last_text is None:
        return False
    current, last = parser(current_text), parser(last_text)
    original_text = _original_text(entry)
    if entry.get("original_existed") and original_text is None:
        return False
    original = parser(original_text) if original_text is not None else {}
    owned = [owner for raw in entry.get("owned_paths", []) if (owner := _owned_path(raw))]
    for key in paths:
        if (
            not any(key[: len(owner)] == owner for owner in owned)
            or _path_value(original, key) is not _MISSING
            or _path_value(current, key) != _path_value(last, key)
        ):
            return False
    if not apply:
        return True
    desired = _three_way_revert(current, original, last, paths)
    _reconcile_managed_file(
        path,
        dumper(desired),
        tool=tool,
        display=display,
        owned_paths=paths,
        parser=parser,
        dumper=dumper,
        expected_current_text=current_text,
        quiet=False,
    )
    return True


def revert_managed_file(
    tool: str,
    *,
    display: str,
    parser: ManagedParser,
    dumper: ManagedDumper,
    companion_reference: tuple[str, Path] | None = None,
    companion_referenced_elsewhere: bool = False,
) -> str:
    """Restore one managed file from its baseline while preserving later external edits."""
    manifest = _load_manifest()
    entry = _manifest_files(manifest).get(tool)
    if not isinstance(entry, dict):
        return "unchanged"
    path = Path(str(entry.get("path") or ""))
    if not path.is_absolute():
        raise RuntimeError(f"Invalid managed-settings backup path for {display}.")
    if path.is_symlink():
        raise RuntimeError(
            f"Refusing to restore {display} managed settings through symlink {path}."
        )
    current_text = read_managed_file(path)
    original_text = _original_text(entry)
    last_text = _snapshot_text(entry, "last_applied_file")

    if current_text == last_text:
        desired_text = original_text
    elif current_text is None or last_text is None:
        desired_text = current_text
    else:
        try:
            current_doc = parser(current_text)
            original_doc = parser(original_text) if original_text is not None else {}
            last_doc = parser(last_text)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Cannot safely revert {display} managed settings at {path}: {exc}"
            ) from exc
        owned_paths = entry.get("owned_paths")
        paths = owned_paths if isinstance(owned_paths, list) else []
        reverted = _three_way_revert(current_doc, original_doc, last_doc, paths)
        desired_text = (
            current_text if is_semantically_equal(reverted, current_doc) else dumper(reverted)
        )

    if desired_text != current_text:
        if not managed_writes_allowed():
            if current_os() is not OS.WINDOWS:
                raise RuntimeError(
                    f"Cannot restore {display} managed settings non-interactively. Run "
                    "`ug revert` from an interactive terminal."
                )
            raise RuntimeError(_windows_admin_required_message(display, path, "ug revert"))

    companion = None
    if companion_reference is not None:
        key, companion_path = companion_reference
        snapshot = entry.get("companion_files", {}).get(str(companion_path))
        if isinstance(snapshot, dict):
            if companion_path.is_symlink():
                raise RuntimeError(
                    f"Refusing to restore linked managed companion file {companion_path}."
                )
            current = read_managed_file(companion_path)
            fingerprint = _sha256(current) if current is not None else None
            # Preserve a later writer's catalog, just as we preserve their TOML edits.
            if fingerprint == snapshot.get("last_applied_sha256"):
                desired_doc = parser(desired_text) if desired_text is not None else {}
                if desired_doc.get(key) == str(companion_path) or companion_referenced_elsewhere:
                    original = _original_text(snapshot)
                    if original is not None:
                        companion = (companion_path, original)
                else:
                    companion = (companion_path, None)
    with _companion_update(companion, display=display, managed_path=path):
        if companion is not None and companion[1] is not None:
            reconcile_privileged_files({companion[0]: companion[1]}, display=display)
        if desired_text != current_text:
            try:
                if desired_text is None:
                    _privileged_remove(path)
                else:
                    _privileged_replace(path, desired_text)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise RuntimeError(
                    f"Could not restore {display} managed settings at {path}. The backup was retained "
                    f"under {MANAGED_BACKUP_DIR}. Resolve the permission issue and run `ug revert` "
                    "again."
                ) from exc
            if read_managed_file(path) != desired_text:
                raise RuntimeError(
                    f"Could not verify restored {display} managed settings at {path}. The backup was "
                    f"retained under {MANAGED_BACKUP_DIR}."
                )
        if companion is not None and companion[1] is None:
            reconcile_privileged_files({companion[0]: None}, display=display)

    _delete_backup(tool, manifest, entry)
    if original_text is None and desired_text is None:
        return "removed"
    if current_text != last_text:
        return "ucode entries removed; external changes preserved"
    return "restored"


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _manifest_files(manifest: dict) -> dict:
    files = manifest.get("files")
    if not isinstance(files, dict):
        files = {}
        manifest["files"] = files
    return files


def _load_manifest() -> dict:
    try:
        if MANAGED_BACKUP_MANIFEST_PATH.is_symlink():
            raise RuntimeError(
                f"Refusing to read symlinked managed-settings backup manifest at "
                f"{MANAGED_BACKUP_MANIFEST_PATH}."
            )
        if not MANAGED_BACKUP_MANIFEST_PATH.exists():
            return {"version": 1, "files": {}}
        manifest = json.loads(MANAGED_BACKUP_MANIFEST_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Cannot read managed-settings backup manifest at {MANAGED_BACKUP_MANIFEST_PATH}: {exc}"
        ) from exc
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise RuntimeError(
            f"Unsupported managed-settings backup manifest at {MANAGED_BACKUP_MANIFEST_PATH}."
        )
    return manifest


def _write_private_file(path: Path, text: str) -> None:
    if MANAGED_BACKUP_DIR.is_symlink():
        raise RuntimeError(f"Refusing to use symlinked backup directory {MANAGED_BACKUP_DIR}.")
    MANAGED_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(MANAGED_BACKUP_DIR, 0o700)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=MANAGED_BACKUP_DIR, delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write(text)
        tmp_path = Path(tmp.name)
    try:
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _write_manifest(manifest: dict) -> None:
    _write_private_file(MANAGED_BACKUP_MANIFEST_PATH, json.dumps(manifest, indent=2) + "\n")


def _backup_filename(tool: str, path: Path) -> str:
    suffix = path.suffix or ".txt"
    return f"{tool}-managed-settings.backup{suffix}"


def _last_applied_filename(tool: str, path: Path) -> str:
    suffix = path.suffix or ".txt"
    return f"{tool}-managed-settings.last-applied{suffix}"


def _ensure_backup(tool: str, path: Path, current_text: str | None) -> bool:
    manifest = _load_manifest()
    files = _manifest_files(manifest)
    existing = files.get(tool)
    if isinstance(existing, dict):
        if existing.get("path") != str(path):
            raise RuntimeError(
                f"The saved {tool} managed-settings backup targets {existing.get('path')}, not "
                f"{path}. Run `ug revert` before configuring this path."
            )
        if existing.get("original_existed"):
            _original_text(existing)
        return False

    entry: dict[str, Any] = {
        "path": str(path),
        "original_existed": current_text is not None,
        "owned_paths": [],
    }
    if current_text is not None:
        backup_file = _backup_filename(tool, path)
        _write_private_file(MANAGED_BACKUP_DIR / backup_file, current_text)
        entry["backup_file"] = backup_file
        entry["original_sha256"] = _sha256(current_text)
    files[tool] = entry
    _write_manifest(manifest)
    return True


def _record_last_applied(
    tool: str, path: Path, desired_text: str, owned_paths: list[list[str]]
) -> None:
    manifest = _load_manifest()
    entry = _manifest_files(manifest).get(tool)
    if not isinstance(entry, dict):
        raise RuntimeError(f"Missing managed-settings backup metadata for {tool}.")
    last_file = _last_applied_filename(tool, path)
    _write_private_file(MANAGED_BACKUP_DIR / last_file, desired_text)
    entry["last_applied_file"] = last_file
    entry["last_applied_sha256"] = _sha256(desired_text)
    known_paths = entry.get("owned_paths") if isinstance(entry.get("owned_paths"), list) else []
    for owned_path in owned_paths:
        if owned_path not in known_paths:
            known_paths.append(list(owned_path))
    entry["owned_paths"] = known_paths
    _write_manifest(manifest)


def _snapshot_text(entry: dict, key: str) -> str | None:
    filename = entry.get(key)
    if not isinstance(filename, str):
        return None
    path = _snapshot_path(filename)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Cannot read managed-settings snapshot at {path}: {exc}") from exc
    hash_key = "original_sha256" if key == "backup_file" else "last_applied_sha256"
    expected_hash = entry.get(hash_key)
    if not isinstance(expected_hash, str) or _sha256(text) != expected_hash:
        raise RuntimeError(f"Managed-settings snapshot failed integrity verification at {path}.")
    return text


def _original_text(entry: dict) -> str | None:
    if not entry.get("original_existed"):
        return None
    return _snapshot_text(entry, "backup_file")


def _backup_label(tool: str) -> str:
    try:
        entry = _manifest_files(_load_manifest()).get(tool)
    except RuntimeError:
        return "invalid"
    return "available" if isinstance(entry, dict) else "none"


def _delete_backup(tool: str, manifest: dict, entry: dict) -> None:
    for snapshot in (entry, *entry.get("companion_files", {}).values()):
        for key in ("backup_file", "last_applied_file"):
            filename = snapshot.get(key)
            if isinstance(filename, str):
                try:
                    _snapshot_path(filename).unlink(missing_ok=True)
                except OSError as exc:
                    raise RuntimeError(f"Could not remove managed-settings backup: {exc}") from exc
    _manifest_files(manifest).pop(tool, None)
    _write_manifest(manifest)


def _snapshot_path(filename: str) -> Path:
    if Path(filename).name != filename:
        raise RuntimeError(f"Invalid managed-settings snapshot filename: {filename}")
    return MANAGED_BACKUP_DIR / filename


def _path_value(doc: dict, path: list[str]) -> object:
    node: object = doc
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return _MISSING
        node = cast(dict, node)[key]
    return node


def _set_path_value(doc: dict, path: list[str], value: object) -> None:
    node = doc
    for key in path[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            node[key] = {}
            child = node[key]
        node = child
    node[path[-1]] = deepcopy(value)


def _delete_path_value(doc: dict, path: list[str]) -> None:
    parents: list[tuple[dict, str]] = []
    node = doc
    for key in path[:-1]:
        child = node.get(key)
        if not isinstance(child, dict):
            return
        parents.append((node, key))
        node = child
    node.pop(path[-1], None)
    for parent, key in reversed(parents):
        child = parent.get(key)
        if isinstance(child, dict) and not child:
            parent.pop(key, None)


def _owned_path(value: object) -> list[str] | None:
    if not isinstance(value, list) or not value or not all(isinstance(part, str) for part in value):
        return None
    return cast(list[str], value)


def _three_way_revert(current: dict, original: dict, last: dict, paths: list) -> dict:
    reverted = deepcopy(current)
    for raw_path in paths:
        path = _owned_path(raw_path)
        if path is None:
            continue
        current_value = _path_value(reverted, path)
        original_value = _path_value(original, path)
        last_value = _path_value(last, path)
        if current_value == last_value:
            if original_value is _MISSING:
                _delete_path_value(reverted, path)
            else:
                _set_path_value(reverted, path, original_value)
            continue
        if not isinstance(current_value, list) or not isinstance(last_value, list):
            continue
        original_list = original_value if isinstance(original_value, list) else []
        additions = [item for item in last_value if item not in original_list]
        cleaned = [item for item in current_value if item not in additions]
        if cleaned:
            _set_path_value(reverted, path, cleaned)
        else:
            _delete_path_value(reverted, path)
    return reverted


def withdraw_ug_written_paths(doc: dict, snapshots: ManagedFileSnapshots, written: list) -> dict:
    """Withdraw the ``[path, value]`` leaves in ``written`` that ``doc`` still holds unchanged,
    restoring the pre-ug baseline value; edited or foreign values pass through untouched."""
    withdrawn = deepcopy(doc)
    original = snapshots.original_before_ug or {}
    for leaf in written:
        if not isinstance(leaf, list) or len(leaf) != 2:
            continue
        path = _owned_path(leaf[0])
        if path is None or _path_value(withdrawn, path) != leaf[1]:
            continue
        original_value = _path_value(original, path)
        if original_value is _MISSING:
            _delete_path_value(withdrawn, path)
        else:
            _set_path_value(withdrawn, path, original_value)
    return withdrawn


@dataclass
class SettingsPassthrough:
    """An admin's harness-native settings, split into the leaves to deliver and those skipped."""

    # (leaf path, value) pairs to write into the managed file; ucode owns these paths for revert.
    leaves: list[tuple[list[str], object]]
    # Dotted leaf paths skipped because ucode writes them itself or the file format can't hold them.
    ignored: list[str]

    @property
    def paths(self) -> list[list[str]]:
        return [path for path, _ in self.leaves]

    def items_at(self, path: list[str]) -> list:
        """The admin's list at ``path``, or an empty list when it doesn't set one there."""
        return next(
            (value for leaf, value in self.leaves if leaf == path and isinstance(value, list)), []
        )

    def record(self) -> list:
        """The ``[path, value]`` pairs to persist, so the next apply knows what ucode delivered."""
        return [[path, value] for path, value in self.leaves]


def _leaf_paths(value: dict, prefix: list[str]) -> Iterator[tuple[list[str], object]]:
    for key, child in value.items():
        if not isinstance(key, str):
            continue
        if isinstance(child, dict) and child:
            yield from _leaf_paths(child, [*prefix, key])
        else:
            yield [*prefix, key], child


def _overlaps(path: list[str], other: list[str]) -> bool:
    """True when one path is a prefix of the other, so writing one would clobber the other."""
    shorter = min(len(path), len(other))
    return path[:shorter] == other[:shorter]


def plan_settings_passthrough(
    settings: dict | None,
    *,
    reserved_paths: list[list[str]],
) -> SettingsPassthrough:
    """Split an admin's harness-native ``settings`` into leaves to deliver and leaves to skip.

    The managed config carries these verbatim rather than as ucode fields, so a new harness setting
    needs no ucode change. A leaf overlapping ``reserved_paths`` is skipped: ucode's own gateway
    wiring must keep working.
    """
    leaves: list[tuple[list[str], object]] = []
    ignored: list[str] = []
    for path, value in _leaf_paths(settings or {}, []):
        if any(_overlaps(path, reserved) for reserved in reserved_paths):
            ignored.append(".".join(path))
        else:
            leaves.append((path, value))
    return SettingsPassthrough(leaves, ignored)


def warn_skipped_settings_passthrough(
    state: dict,
    state_key: str,
    passthrough: SettingsPassthrough,
    display: str,
    warn: Callable[[str], None],
) -> None:
    """Warn about skipped settings once, recording them in ``state[state_key]`` so a relaunch with
    the same config stays quiet, while an admin edit that changes the skipped set warns again."""
    if passthrough.ignored and passthrough.ignored != state.get(state_key):
        warn(
            f"Skipped managed {display} settings that ug configures itself or the file can't "
            f"hold: {', '.join(passthrough.ignored)}."
        )
    if passthrough.ignored:
        state[state_key] = passthrough.ignored
    else:
        state.pop(state_key, None)


def apply_settings_passthrough(
    doc: dict,
    passthrough: SettingsPassthrough,
    *,
    previous_leaves: list,
    snapshots: ManagedFileSnapshots,
    is_shared_list: Callable[[list[str]], bool] = lambda path: False,
    restore_baseline: bool = True,
    owned_paths: list[list[str]] | None = None,
) -> dict:
    """Write ``passthrough``'s leaves into ``doc`` and withdraw ones the admin has since dropped.

    Each leaf is written as-is (lists replace), except a list the file shares with other authors
    (``is_shared_list``, e.g. Claude's ``permissions.deny`` or a hook event): there the admin's items
    are merged in, and only items ucode itself delivered last time are withdrawn, so IT-authored
    entries survive.

    ``previous_leaves`` is the ``[path, value]`` list :meth:`SettingsPassthrough.record` saved last
    time. When ``restore_baseline`` is True, a dropped scalar path is withdrawn by the three-way
    rule ``ucode revert`` uses; when False, dropped paths are deleted directly. ``owned_paths``
    are paths the caller renders itself this run: a dropped leaf overlapping one is left for the
    caller's fresh value instead of withdrawn, so the withdrawal can't delete keys the caller
    just wrote (e.g. ug's overlay re-owning a picker key the admin stopped delivering).
    """
    previous = _recorded_leaves(previous_leaves)
    applied = passthrough.paths
    shared_paths = [
        path for path, value in passthrough.leaves if _is_shared(path, value, is_shared_list)
    ]
    shared_paths += [
        path
        for path, value in previous
        if path not in shared_paths and _is_shared(path, value, is_shared_list)
    ]
    owned = owned_paths or []
    stale = [
        path
        for path, _ in previous
        if path not in applied
        and path not in shared_paths
        and not any(_overlaps(path, candidate) for candidate in owned)
    ]
    if stale:
        if restore_baseline:
            if snapshots.last_applied_by_ug is not None:
                doc = _three_way_revert(
                    doc, snapshots.original_before_ug or {}, snapshots.last_applied_by_ug, stale
                )
        else:
            for path in stale:
                _delete_path_value(doc, path)
    for path, value in passthrough.leaves:
        if path not in shared_paths:
            _set_path_value(doc, path, value)
    for path in shared_paths:
        _merge_shared_list(
            doc,
            path,
            passthrough.items_at(path),
            withdrawn=withdrawn_list_items(path, passthrough, previous_leaves),
        )
    return doc


def withdrawn_list_items(
    path: list[str], passthrough: SettingsPassthrough, previous_leaves: list
) -> list:
    """Items ucode delivered into the shared list at ``path`` last time that the admin has dropped."""
    current = passthrough.items_at(path)
    return [
        item
        for previous_path, value in _recorded_leaves(previous_leaves)
        if previous_path == path and isinstance(value, list)
        for item in value
        if item not in current
    ]


def _is_shared(path: list[str], value: object, is_shared_list: Callable[[list[str]], bool]) -> bool:
    return isinstance(value, list) and is_shared_list(path)


def _recorded_leaves(raw: object) -> list[tuple[list[str], object]]:
    if not isinstance(raw, list):
        return []
    leaves: list[tuple[list[str], object]] = []
    for entry in raw:
        if isinstance(entry, list) and len(entry) == 2 and (path := _owned_path(entry[0])):
            leaves.append((path, entry[1]))
    return leaves


def _merge_shared_list(doc: dict, path: list[str], admin_items: list, *, withdrawn: list) -> None:
    existing = _path_value(doc, path)
    current = existing if isinstance(existing, list) else []
    merged = [item for item in current if item not in withdrawn]
    merged.extend(item for item in admin_items if item not in merged)
    if merged:
        _set_path_value(doc, path, merged)
    elif existing is not _MISSING:
        _delete_path_value(doc, path)


# Read once into memory and passed to `sh -c`: root never executes a file from the (user-writable)
# install directory, so the script can't be swapped between validation and use.
_SUDO_REPLACE_SCRIPT = (
    resources.files("ucode").joinpath("managed_replace.sh").read_text(encoding="utf-8")
)


def _sudo_replace_command(mode: str, *args: str, non_interactive: bool = False) -> list[str]:
    command = [
        "/bin/sh",
        "-c",
        _SUDO_REPLACE_SCRIPT,
        "ucode-managed-replace",
        mode,
        current_os().value,
        *args,
    ]
    if _running_as_root():
        # Run directly as root, the script still checks the temp source's owner against SUDO_UID,
        # which is unset (a device-management agent) or names the caller (`sudo ug configure`)
        # while root owns the source. Point it at root, as sudo itself does for root.
        return ["/usr/bin/env", "SUDO_UID=0", *command]
    if non_interactive:
        return [_SUDO, "-n", *command]
    return _sudo_command(*command)


def _write_windows_workspace_policy(path: Path, desired_text: str | None) -> None:
    """Install or remove the policy from an elevated process."""
    try:
        if desired_text is None:
            _privileged_remove(path)
        else:
            _privileged_replace(path, desired_text)
    except PermissionError as exc:
        raise ManagedFileWriteUnavailable(
            f"Could not update workspace policy at {path}: {exc}"
        ) from exc
    if read_managed_file(path) != desired_text:
        raise ManagedFileWriteUnavailable(
            f"Workspace policy at {path} changed during installation; run `ug configure` again."
        )


def update_workspace_policy(
    path: Path,
    desired_text: str | None,
    *,
    interactive: bool = False,
    allow_sudo: bool = False,
) -> None:
    """Install or remove changed policy; unprivileged launches never invoke sudo.

    Windows has no sudo: only an already-elevated process writes, whether it is a launch or an
    explicit configure, like root on Linux and macOS.
    """
    if path != UNITY_GATEWAY_MANAGED_SETTINGS_PATH:
        raise RuntimeError(f"Refusing unexpected workspace-policy target: {path}")
    if managed_settings_skipped():
        raise ManagedFileWriteUnavailable("Machine-wide workspace policy is skipped for this run.")
    windows = current_os() is OS.WINDOWS
    if not windows and current_os() not in (OS.LINUX, OS.MACOS):
        raise ManagedFileWriteUnavailable(
            "Machine-wide workspace policy is supported only on Linux, macOS, and Windows."
        )
    if not windows:
        _validate_sudo_replace_target(path)
    current_text = read_managed_file(path)
    if current_text == desired_text:
        return
    # Checked before the dry-run preview, so a dry run never shows a write the real run refuses.
    if windows:
        if not system_cross_os.is_admin():
            raise ManagedFileWriteUnavailable(
                _windows_admin_required_message("Unity Gateway workspace", path, "ug configure")
            )
    elif not allow_sudo and not _running_as_root():
        raise ManagedFileWriteUnavailable(
            "Workspace policy updates require an administrator or root provisioning run."
        )
    if is_dry_run():
        via = "as administrator" if windows else "via sudo"
        console.print(
            f"\n[bold]\\[dry run] {path} ({via})[/bold]\n"
            f"{desired_text if desired_text is not None else '(remove)'}"
        )
        return
    if windows:
        _write_windows_workspace_policy(path, desired_text)
        return
    running_as_root = _running_as_root()
    can_prompt = interactive and _sudo_may_prompt() and not running_as_root
    try:
        if desired_text is not None and can_prompt:
            _sudo_replace(path, desired_text)
        else:
            # Raw bytes, so removal's byte-for-byte check matches a file with a BOM or CRLF endings.
            with tempfile.NamedTemporaryFile(mode="wb", suffix=".json") as source:
                source.write(
                    desired_text.encode("utf-8") if desired_text is not None else path.read_bytes()
                )
                source.flush()
                subprocess_cross_os.run(
                    _sudo_replace_command(
                        "once" if desired_text is not None else "remove",
                        source.name,
                        str(path),
                        non_interactive=not can_prompt,
                    ),
                    capture_output=True,
                    text=True,
                    check=True,
                    # A password prompt waits on the person typing; only unattended runs time out.
                    timeout=None if can_prompt else 30,
                )
    except (OSError, subprocess.SubprocessError) as exc:
        stderr = getattr(exc, "stderr", None)
        if isinstance(stderr, bytes):
            # TimeoutExpired carries bytes even when the run used text mode.
            stderr = stderr.decode("utf-8", "replace")
        detail = (stderr or "").strip()
        raise ManagedFileWriteUnavailable(
            f"Could not update workspace policy at {path}." + (f" {detail}" if detail else "")
        ) from exc
    if read_managed_file(path) != desired_text:
        raise ManagedFileWriteUnavailable(
            f"Workspace policy at {path} changed during installation; run `ug configure` again."
        )


def _encode_worker_arg(value: str) -> str:
    return base64.b64encode(os.fsencode(value)).decode("ascii")


def _validate_sudo_replace_target(path: Path) -> None:
    if path not in _SUDO_REPLACE_TARGETS.get(current_os(), frozenset()):
        raise RuntimeError(f"Refusing unexpected managed-settings target: {path}")
    if path.is_symlink():
        raise RuntimeError(f"Refusing to replace symlinked managed settings: {path}")


class _SudoReplaceWorker:
    """One privileged shell serving atomic replacements for a managed-write session."""

    def __init__(self) -> None:
        self.command = _sudo_replace_command("session")
        self.process = subprocess_cross_os.popen(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        stdin = self.process.stdin
        stdout = self.process.stdout
        if stdin is None or stdout is None:
            self.process.kill()
            raise RuntimeError("Could not open the privileged managed-settings session.")
        self.stdin = stdin
        self.stdout = stdout
        self._next_request_id = 1
        self._broken = False

    @property
    def usable(self) -> bool:
        """Whether this worker can still serve requests (authenticated and running)."""
        return not self._broken and self.process.poll() is None

    def replace(self, path: Path, source_path: str, *, operation: str = "REPLACE") -> None:
        request_id = str(self._next_request_id)
        self._next_request_id += 1
        fields = (
            operation,
            request_id,
            _encode_worker_arg(source_path),
            _encode_worker_arg(str(path)),
        )
        try:
            self.stdin.write(" ".join(fields) + "\n")
            self.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            self._broken = True
            raise self._process_error("privileged worker stopped before the update") from exc

        response = self.stdout.readline()
        parts = response.rstrip("\n").split(" ", 3)
        if parts == ["OK", request_id]:
            return
        if len(parts) == 4 and parts[:2] == ["ERROR", request_id]:
            try:
                returncode = int(parts[2])
                stderr = base64.b64decode(parts[3], validate=True).decode("utf-8", errors="replace")
            except (binascii.Error, ValueError, UnicodeError):
                returncode = 1
                stderr = "Invalid error response from privileged managed-settings worker"
            raise subprocess.CalledProcessError(
                returncode, self.command, stderr=stderr or "managed-settings replacement failed"
            )
        if not response:
            self._broken = True
            raise self._process_error("privileged worker exited during the update")
        raise subprocess.CalledProcessError(
            1, self.command, stderr=f"Invalid privileged-worker response: {response!r}"
        )

    def _process_error(self, message: str) -> subprocess.CalledProcessError:
        returncode = self.process.poll()
        if returncode is None:
            returncode = 1
        stderr = ""
        if self.process.stderr is not None and self.process.poll() is not None:
            stderr = self.process.stderr.read()
        return subprocess.CalledProcessError(
            returncode, self.command, stderr=stderr.strip() or message
        )

    def close(self) -> None:
        try:
            if self.process.poll() is None:
                try:
                    self.stdin.write("QUIT\n")
                    self.stdin.flush()
                    self.stdin.close()
                except (BrokenPipeError, OSError):
                    self._broken = True
            try:
                returncode = self.process.wait(timeout=5)
            except subprocess.TimeoutExpired as exc:
                self.process.terminate()
                try:
                    self.process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=5)
                raise RuntimeError(
                    "The privileged settings session timed out during shutdown."
                ) from exc
            if returncode != 0 and not self._broken:
                raise self._process_error("privileged worker failed while closing")
        finally:
            # A dead worker can make a buffered pipe close raise BrokenPipeError. Still close
            # every stream without hiding the worker's exit status or the shutdown timeout.
            for stream in (self.stdin, self.stdout, self.process.stderr):
                if stream is not None:
                    with suppress(OSError):
                        stream.close()


def _session_worker() -> _SudoReplaceWorker:
    global _managed_write_worker

    worker = _managed_write_worker
    if worker is not None and not worker.usable:
        # Failed authentication or an exited shell must not poison later writes: callers treat a
        # failed managed write as recoverable, so the next one starts (and prompts for) a new worker.
        _managed_write_worker = None
        with suppress(Exception):
            worker.close()
        worker = None
    if worker is None:
        worker = _managed_write_worker = _SudoReplaceWorker()
    return worker


def _privileged_replace(path: Path, desired_text: str) -> None:
    if current_os() is not OS.WINDOWS:
        _sudo_replace(path, desired_text)
        return
    _windows_replace(path, desired_text)


def _privileged_remove(path: Path) -> None:
    if current_os() is not OS.WINDOWS:
        _sudo_remove(path)
        return
    _validate_windows_target(path)
    if not system_cross_os.is_admin():
        raise PermissionError("administrator rights are required")
    path.unlink(missing_ok=True)


def _windows_codex_targets() -> tuple[Path, ...]:
    return (
        windows_codex_managed_settings_path(),
        windows_codex_system_config_path(),
        windows_codex_model_catalog_path(),
    )


def _windows_managed_targets() -> tuple[Path, ...]:
    return (
        windows_claude_managed_settings_path(),
        *_windows_codex_targets(),
        UNITY_GATEWAY_MANAGED_SETTINGS_PATH,
        PUBLISHED_AGENT_CONFIG_MARKER_PATH,
        _windows_copilot_managed_settings_path(),
        windows_kilo_managed_config_path(),
        windows_opencode_managed_config_path(),
    )


def _windows_copilot_managed_settings_path() -> Path:
    return system_cross_os.windows_program_files_dir() / "GitHubCopilot" / "managed-settings.json"


def _validate_windows_target(path: Path) -> None:
    header_mod_files = {
        _windows_claude_header_mod_root() / name for name in CLAUDE_HEADER_MOD_FILES
    }
    if path not in {*_windows_managed_targets(), *header_mod_files, *windows_desktop_mdm_files()}:
        raise RuntimeError(f"Refusing unexpected managed-settings target: {path}")
    if path in windows_desktop_mdm_files():
        from ucode.os_compatibility import windows_machine_paths

        windows_machine_paths.validate(path)
    if path.is_symlink():
        raise RuntimeError(f"Refusing to replace symlinked managed settings: {path}")
    if path in _windows_codex_targets():
        # Standard users can create folders under ProgramData; a linked one would redirect us.
        for folder in (path.parent, path.parent.parent):
            if folder.is_symlink() or folder.is_junction():
                raise RuntimeError(f"Refusing to write managed settings through link {folder}")
    elif path in (
        UNITY_GATEWAY_MANAGED_SETTINGS_PATH,
        PUBLISHED_AGENT_CONFIG_MARKER_PATH,
        _windows_copilot_managed_settings_path(),
        windows_kilo_managed_config_path(),
        windows_opencode_managed_config_path(),
    ):
        if path.parent.is_symlink() or path.parent.is_junction():
            raise RuntimeError(f"Refusing to write managed settings through link {path.parent}")


# Well-known SIDs, because Windows translates the group names.
_WINDOWS_SYSTEM_SID = "*S-1-5-18"
_WINDOWS_ADMINISTRATORS_SID = "*S-1-5-32-544"
_WINDOWS_USERS_SID = "*S-1-5-32-545"


def _run_windows_icacls(folder: Path, *change: str) -> None:
    """Apply one ``icacls`` change to a folder itself (``/L``), failing the write if it can't."""
    icacls = str(system_cross_os.windows_system32_dir() / "icacls.exe")
    result = subprocess_cross_os.run(
        [icacls, str(folder), *change, "/L"], capture_output=True, text=True, check=False
    )
    if result.returncode:
        output = f"{result.stdout}{result.stderr}".strip()
        raise PermissionError(f"could not secure {folder}: {output}")


def _secure_windows_leaf_folder(folder: Path) -> None:
    """Give a folder to Administrators and let standard users only read it, like the root-owned
    0755 folders on Linux and macOS."""
    # Set the owner before resetting: the inherited CREATOR OWNER entry maps to the current owner.
    _run_windows_icacls(folder, "/setowner", _WINDOWS_ADMINISTRATORS_SID)
    _run_windows_icacls(
        folder,
        "/inheritance:r",
        "/grant:r",
        f"{_WINDOWS_SYSTEM_SID}:(OI)(CI)F",
        f"{_WINDOWS_ADMINISTRATORS_SID}:(OI)(CI)F",
        f"{_WINDOWS_USERS_SID}:(OI)(CI)RX",
    )


def _secure_windows_codex_folders(path: Path) -> None:
    """Give the ``OpenAI`` and ``Codex`` folders to Administrators and let standard users only read
    ``Codex``. A standard user may have created them first and would otherwise keep control.

    Only the folders change, never their contents, so a planted hard link can't redirect the change
    onto another file. ``/L`` changes a link itself rather than its target, and the caller checks
    for links again afterwards."""
    codex, openai = path.parent, path.parent.parent
    _run_windows_icacls(openai, "/setowner", _WINDOWS_ADMINISTRATORS_SID)
    _run_windows_icacls(openai, "/reset")
    _secure_windows_leaf_folder(codex)


def _windows_replace(path: Path, desired_text: str) -> None:
    """Atomically replace ``path`` from this elevated process.

    The temp file is created beside the target so the rename stays on one volume and the new file
    inherits the folder's ACL, which lets standard users read but not write: Program Files comes
    that way, and the Codex and Unity Gateway folders under ProgramData are secured first."""
    _validate_windows_target(path)
    if not system_cross_os.is_admin():
        raise PermissionError("administrator rights are required")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path in _windows_codex_targets():
        _secure_windows_codex_folders(path)
    elif path in (
        UNITY_GATEWAY_MANAGED_SETTINGS_PATH,
        PUBLISHED_AGENT_CONFIG_MARKER_PATH,
        windows_kilo_managed_config_path(),
        windows_opencode_managed_config_path(),
    ):
        # A standard user can create a folder under ProgramData first and would keep control of it.
        _secure_windows_leaf_folder(path.parent)
    _validate_windows_target(path)  # a folder may have been created or swapped for a link meanwhile
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as tmp:
            tmp.write(desired_text)
        if path == PUBLISHED_AGENT_CONFIG_MARKER_PATH:
            # Ensure Administrators owns the marker even when GPO sets default owner to creator.
            _run_windows_icacls(Path(tmp_name), "/setowner", _WINDOWS_ADMINISTRATORS_SID)
        os.replace(tmp_name, path)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def _sudo_remove(path: Path) -> None:
    original_flags = _clear_immutable(path)
    try:
        subprocess_cross_os.run(
            _sudo_command("rm", "-f", str(path)), capture_output=True, text=True, check=True
        )
    finally:
        if original_flags and path.exists():
            _restore_immutable(path, original_flags)


def _sudo_replace(path: Path, desired_text: str) -> None:
    """Atomically replace ``path`` while preserving metadata and file flags.

    Callers decide whether a write is allowed; without a terminal this runs ``sudo -n``."""
    _validate_sudo_replace_target(path)
    non_interactive = not _sudo_may_prompt()
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=path.suffix or ".tmp", delete=False, encoding="utf-8"
    ) as tmp:
        tmp.write(desired_text)
        tmp_path = tmp.name
    try:
        if _managed_write_session_depth and not non_interactive:
            _session_worker().replace(path, tmp_path)
        else:
            subprocess_cross_os.run(
                _sudo_replace_command(
                    "once",
                    tmp_path,
                    str(path),
                ),
                stdin=subprocess.DEVNULL if non_interactive else None,
                capture_output=True,
                text=True,
                check=True,
            )
    finally:
        os.unlink(tmp_path)


def _clear_immutable(path: Path) -> tuple[str, ...]:
    """Clear immutable/append-only flags and return the flags that must be restored."""
    try:
        if not path.exists():
            return ()
    except OSError:
        return ()
    if current_os() is OS.MACOS:
        result = subprocess_cross_os.run(
            ["/usr/bin/stat", "-f", "%Sf", str(path)], capture_output=True, text=True, check=False
        )
        if result.returncode != 0:
            return ()
        supported = {"schg", "uchg", "sappnd", "uappnd"}
        flags = tuple(flag for flag in result.stdout.strip().split(",") if flag in supported)
        if flags:
            subprocess_cross_os.run(
                _sudo_command("chflags", ",".join(f"no{flag}" for flag in flags), str(path)),
                capture_output=True,
                text=True,
                check=True,
            )
        return flags
    result = subprocess_cross_os.run(
        _sudo_command("lsattr", "-d", str(path)), capture_output=True, text=True, check=False
    )
    if result.returncode != 0 or not result.stdout.strip():
        return ()
    attributes = result.stdout.split()[0]
    flags = tuple(flag for flag in ("i", "a") if flag in attributes)
    if flags:
        subprocess_cross_os.run(
            _sudo_command("chattr", f"-{''.join(flags)}", str(path)),
            capture_output=True,
            text=True,
            check=True,
        )
    return flags


def _restore_immutable(path: Path, flags: tuple[str, ...]) -> None:
    """Restore immutable/append-only flags after replacing a managed file."""
    if not flags:
        return
    if current_os() is OS.MACOS:
        command = _sudo_command("chflags", ",".join(flags), str(path))
    else:
        command = _sudo_command("chattr", f"+{''.join(flags)}", str(path))
    result = subprocess_cross_os.run(command, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        print_warning(f"Could not restore the immutable flag on {path}.")


def _sudo_failure_message(path: Path, display: str, exc: subprocess.CalledProcessError) -> str:
    stderr = (exc.stderr or "").strip() if isinstance(exc.stderr, str) else ""
    cmd = exc.cmd or []
    cp_failed = "cp" in cmd[1:3]
    if cp_failed and "Operation not permitted" in stderr:
        return (
            f"{display} managed settings at {path} are immutable and could not be updated. "
            "Contact your administrator."
        )
    if _explicit_managed_command is not None:
        return _explicit_write_failure_message(display, path, stderr or str(exc))
    return (
        f"{display} cannot start because ucode could not update {path}: {stderr or exc}. "
        "Run the ucode command from an interactive terminal and approve the administrator prompt, "
        "or contact your administrator."
    )


def _explicit_write_failure_message(display: str, path: Path, reason: str) -> str:
    """The error when ``ug configure`` or ``ug revert`` can't write a machine-wide file."""
    command = _explicit_managed_command or "ug configure"
    user_scope = (
        ", or pass `--user` to keep the settings per-user" if command == "ug configure" else ""
    )
    return (
        f"Could not update {display} machine-wide settings at {path}: {reason}. Run `{command}` "
        f"as root or from a terminal where you can approve the sudo prompt{user_scope}."
    )


def _running_as_root() -> bool:
    """Whether this POSIX process runs as root (Windows has no effective user ID)."""
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _sudo_command(*args: str) -> list[str]:
    """Run a privileged command: directly as root, otherwise through sudo, which never prompts
    when no terminal is available."""
    if _running_as_root():
        return list(args)
    if _sudo_may_prompt() and not is_dry_run() and _sudo_needs_password():
        metrics.mark_interactive_wait()
    return [_SUDO, *([] if _sudo_may_prompt() else ["-n"]), *args]
