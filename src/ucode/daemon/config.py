"""Admin-owned configuration loader for the Unity Gateway writer daemon.

The daemon never takes its workspace URL, allowed agents, TTL, or policy paths
from IPC callers or environment variables. It reads a single root-owned JSON
file whose full ancestor path is verified to be non-symlinked and non-writable
by group/other users.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,127}$")


def _default_config_path() -> Path:
    """Root-only directory separated from ``/etc/unitygateway`` so ``_ugwriter`` cannot unlink it."""
    if sys.platform == "darwin":
        return Path("/private/etc/unitygateway-daemon/daemon.json")
    return Path("/etc/unitygateway-daemon/daemon.json")


def _default_socket_path() -> Path:
    if sys.platform == "darwin":
        return Path("/private/var/run/unitygateway/writer.sock")
    return Path("/run/unitygateway/writer.sock")


def _default_state_path() -> Path:
    """Persistent state location that survives reboot (never under tmpfs /run)."""
    if sys.platform == "darwin":
        return Path("/Library/Application Support/UnityGateway/writer-state.json")
    return Path("/var/lib/unitygateway/writer-state.json")


DEFAULT_DAEMON_CONFIG_PATH = _default_config_path()
DEFAULT_SOCKET_PATH = _default_socket_path()
DEFAULT_STATE_PATH = _default_state_path()

ALLOWED_MANAGED_AGENTS = frozenset({"claude", "codex"})
DEFAULT_GATED_DESKTOP_APPS: tuple[str, ...] = (
    "com.anthropic.claudefordesktop",
    "com.openai.codex",
    "com.openai.chat",
)

MIN_REFRESH_INTERVAL_SECONDS = 300
MAX_REFRESH_INTERVAL_SECONDS = 86_400
DEFAULT_REFRESH_INTERVAL_SECONDS = 14_400

# Periodic session expiry (0 disables expiry; positive values enforce re-auth + resync).
MIN_SESSION_TTL_SECONDS = 60
MAX_SESSION_TTL_SECONDS = 30 * 86_400
DEFAULT_SESSION_TTL_SECONDS = 86_400  # 24 hours

MAX_CONFIG_BYTES = 64 * 1024

_ALLOWED_CONFIG_KEYS = frozenset(
    {
        "workspace",
        "agents",
        "expected_user",
        "bind_first_user",
        "socket_path",
        "state_path",
        "refresh_interval_seconds",
        "session_ttl_seconds",
        "desktop_apps",
        "allowed_client_uids",
        "desktop_plist_path",
    }
)


class DaemonConfigError(ValueError):
    """Raised when the admin daemon configuration is missing, untrusted, or invalid."""


@dataclass(frozen=True)
class DaemonConfig:
    """Validated, admin-owned settings governing the writer daemon."""

    workspace: str
    agents: tuple[str, ...] = ("claude", "codex")
    expected_user: str | None = None
    bind_first_user: bool = False
    socket_path: Path = DEFAULT_SOCKET_PATH
    state_path: Path = DEFAULT_STATE_PATH
    refresh_interval_seconds: int = DEFAULT_REFRESH_INTERVAL_SECONDS
    session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS
    desktop_apps: tuple[str, ...] = DEFAULT_GATED_DESKTOP_APPS
    allowed_client_uids: tuple[int, ...] | None = None
    desktop_plist_path: Path | None = None


def validate_bundle_id(raw: object) -> str:
    """Validate a macOS reverse-DNS bundle identifier (no quotes or shell/AppleScript chars)."""
    if not isinstance(raw, str) or not _BUNDLE_ID_RE.match(raw.strip()):
        raise DaemonConfigError(f"Invalid desktop app bundle ID: {raw!r}")
    return raw.strip()


def validate_session_ttl(raw: object) -> int:
    """Validate ``session_ttl_seconds`` (0 disables expiry; else 60..2592000 seconds)."""
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise DaemonConfigError("Config 'session_ttl_seconds' must be an integer.")
    if raw == 0:
        return 0
    if not (MIN_SESSION_TTL_SECONDS <= raw <= MAX_SESSION_TTL_SECONDS):
        raise DaemonConfigError(
            f"Config 'session_ttl_seconds' must be 0 or between "
            f"{MIN_SESSION_TTL_SECONDS} and {MAX_SESSION_TTL_SECONDS}."
        )
    return raw


def validate_workspace_url(raw: object) -> str:
    """Validate that ``raw`` is a clean HTTPS workspace origin URL with no credentials or query."""
    if not isinstance(raw, str) or not raw.strip():
        raise DaemonConfigError("Config 'workspace' must be a non-empty HTTPS URL.")
    value = raw.strip().rstrip("/")
    parsed = urlparse(value)
    if parsed.scheme != "https":
        raise DaemonConfigError("Config 'workspace' must use https://.")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise DaemonConfigError("Config 'workspace' must have a valid hostname and no credentials.")
    hostname = parsed.hostname.lower()
    if len(hostname) > 253 or not _HOSTNAME_RE.match(hostname):
        raise DaemonConfigError("Config 'workspace' hostname contains disallowed characters.")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.params:
        raise DaemonConfigError("Config 'workspace' must be an origin URL without path or query.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise DaemonConfigError("Config 'workspace' contains an invalid port.") from exc
    if port is not None:
        return f"https://{hostname}:{port}"
    return f"https://{hostname}"


def verify_secure_path(
    path: Path,
    *,
    expected_owner_uid: int | None = 0,
    expect_dir: bool = False,
    allow_symlink_ancestors: frozenset[Path] = frozenset(),
    stop_at: Path | None = None,
) -> os.stat_result:
    """Verify ``path`` and its ancestors are not symlinks and not group/world-writable.

    ``allow_symlink_ancestors`` permits well-known OS system symlinks such as
    macOS ``/var -> /private/var`` or ``/etc -> /private/etc`` only when explicitly
    listed by the caller. ``stop_at`` lets tests scope ancestor checks to a temporary
    root directory without failing on ``/tmp``'s sticky bit.
    """
    if not path.is_absolute():
        raise DaemonConfigError(f"Path must be absolute: {path}")

    parts: list[Path] = []
    cur = path
    while True:
        parts.append(cur)
        if stop_at is not None and cur == stop_at:
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    parts.reverse()

    last_st: os.stat_result | None = None
    for idx, component in enumerate(parts):
        is_target = idx == len(parts) - 1
        try:
            st = os.lstat(component)
        except OSError as exc:
            raise DaemonConfigError(
                f"Required path is missing or inaccessible: {component}"
            ) from exc

        if stat.S_ISLNK(st.st_mode):
            if not is_target and component in allow_symlink_ancestors:
                try:
                    st = os.stat(component)
                except OSError as exc:
                    raise DaemonConfigError(f"Could not stat symlink target: {component}") from exc
            else:
                raise DaemonConfigError(f"Refusing symlink in protected path: {component}")

        if is_target:
            if expect_dir and not stat.S_ISDIR(st.st_mode):
                raise DaemonConfigError(f"Expected directory at {component}")
            if not expect_dir and not stat.S_ISREG(st.st_mode):
                raise DaemonConfigError(f"Expected regular file at {component}")
        elif not stat.S_ISDIR(st.st_mode):
            raise DaemonConfigError(f"Expected directory ancestor at {component}")

        if expected_owner_uid is not None and st.st_uid != expected_owner_uid:
            raise DaemonConfigError(
                f"Untrusted owner (uid={st.st_uid}, expected {expected_owner_uid}) on {component}"
            )

        mode = stat.S_IMODE(st.st_mode)
        if mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise DaemonConfigError(
                f"Path is writable by group or others (mode={oct(mode)}): {component}"
            )
        last_st = st

    assert last_st is not None
    return last_st


def _system_symlink_ancestors() -> frozenset[Path]:
    if sys.platform == "darwin":
        return frozenset({Path("/etc"), Path("/var"), Path("/tmp")})
    if sys.platform.startswith("linux"):
        return frozenset({Path("/var/run")})
    return frozenset()


MACOS_SYSTEM_SYMLINK_ANCESTORS = _system_symlink_ancestors()


def load_daemon_config(
    path: Path = DEFAULT_DAEMON_CONFIG_PATH,
    *,
    expected_owner_uid: int | None = 0,
    stop_at: Path | None = None,
) -> DaemonConfig:
    """Load and validate the admin-owned daemon configuration file."""
    allow_symlinks = MACOS_SYSTEM_SYMLINK_ANCESTORS if stop_at is None else frozenset()
    st = verify_secure_path(
        path,
        expected_owner_uid=expected_owner_uid,
        expect_dir=False,
        allow_symlink_ancestors=allow_symlinks,
        stop_at=stop_at,
    )
    if st.st_size > MAX_CONFIG_BYTES:
        raise DaemonConfigError(f"Daemon config exceeds {MAX_CONFIG_BYTES} bytes: {path}")

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise DaemonConfigError(f"Could not open daemon config {path}: {exc}") from exc
    try:
        fd_st = os.fstat(fd)
        if not stat.S_ISREG(fd_st.st_mode):
            raise DaemonConfigError(f"Daemon config is not a regular file: {path}")
        if expected_owner_uid is not None and fd_st.st_uid != expected_owner_uid:
            raise DaemonConfigError(f"Daemon config owner changed during open: {path}")
        raw_bytes = os.read(fd, MAX_CONFIG_BYTES + 1)
    finally:
        os.close(fd)

    if len(raw_bytes) > MAX_CONFIG_BYTES:
        raise DaemonConfigError(f"Daemon config exceeds {MAX_CONFIG_BYTES} bytes: {path}")

    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DaemonConfigError(f"Daemon config is not valid UTF-8 JSON: {path}") from exc
    if not isinstance(data, dict):
        raise DaemonConfigError("Daemon config must be a JSON object.")

    unknown = set(data.keys()) - _ALLOWED_CONFIG_KEYS
    if unknown:
        raise DaemonConfigError(f"Unknown keys in daemon config: {', '.join(sorted(unknown))}")

    workspace = validate_workspace_url(data.get("workspace"))

    raw_agents = data.get("agents", ["claude", "codex"])
    if not isinstance(raw_agents, list) or not raw_agents:
        raise DaemonConfigError("Config 'agents' must be a non-empty list.")
    agents: list[str] = []
    for item in raw_agents:
        if not isinstance(item, str) or item not in ALLOWED_MANAGED_AGENTS:
            raise DaemonConfigError(
                f"Unsupported agent in daemon config: {item!r}. "
                f"Allowed: {', '.join(sorted(ALLOWED_MANAGED_AGENTS))}."
            )
        if item not in agents:
            agents.append(item)

    expected_user = data.get("expected_user")
    if expected_user is not None:
        if not isinstance(expected_user, str) or "@" not in expected_user.strip():
            raise DaemonConfigError("Config 'expected_user' must be a valid email address or null.")
        expected_user = expected_user.strip().lower()

    bind_first_user = data.get("bind_first_user", False)
    if not isinstance(bind_first_user, bool):
        raise DaemonConfigError("Config 'bind_first_user' must be a boolean.")

    socket_path_raw = data.get("socket_path")
    if socket_path_raw is None:
        socket_path = DEFAULT_SOCKET_PATH
    elif isinstance(socket_path_raw, str) and Path(socket_path_raw).is_absolute():
        socket_path = Path(socket_path_raw)
    else:
        raise DaemonConfigError("Config 'socket_path' must be an absolute path.")

    state_path_raw = data.get("state_path")
    if state_path_raw is None:
        state_path = DEFAULT_STATE_PATH
    elif isinstance(state_path_raw, str) and Path(state_path_raw).is_absolute():
        state_path = Path(state_path_raw)
    else:
        raise DaemonConfigError("Config 'state_path' must be an absolute path.")

    refresh_interval = data.get("refresh_interval_seconds", DEFAULT_REFRESH_INTERVAL_SECONDS)
    if (
        isinstance(refresh_interval, bool)
        or not isinstance(refresh_interval, int)
        or not (MIN_REFRESH_INTERVAL_SECONDS <= refresh_interval <= MAX_REFRESH_INTERVAL_SECONDS)
    ):
        raise DaemonConfigError(
            f"Config 'refresh_interval_seconds' must be an integer between "
            f"{MIN_REFRESH_INTERVAL_SECONDS} and {MAX_REFRESH_INTERVAL_SECONDS}."
        )

    session_ttl = validate_session_ttl(data.get("session_ttl_seconds", DEFAULT_SESSION_TTL_SECONDS))

    raw_desktop_apps = data.get("desktop_apps")
    if raw_desktop_apps is None:
        desktop_apps = DEFAULT_GATED_DESKTOP_APPS
    elif isinstance(raw_desktop_apps, list):
        validated_apps: list[str] = []
        for entry in raw_desktop_apps:
            bid = validate_bundle_id(entry)
            if bid not in validated_apps:
                validated_apps.append(bid)
        desktop_apps = tuple(validated_apps)
    else:
        raise DaemonConfigError("Config 'desktop_apps' must be a list of bundle IDs.")

    raw_uids = data.get("allowed_client_uids")
    allowed_client_uids: tuple[int, ...] | None = None
    if raw_uids is not None:
        if not isinstance(raw_uids, list) or not all(
            isinstance(u, int) and not isinstance(u, bool) and u >= 0 for u in raw_uids
        ):
            raise DaemonConfigError(
                "Config 'allowed_client_uids' must be a list of non-negative integers."
            )
        allowed_client_uids = tuple(raw_uids)

    desktop_plist_raw = data.get("desktop_plist_path")
    desktop_plist_path: Path | None = None
    if desktop_plist_raw is not None:
        if not isinstance(desktop_plist_raw, str) or not Path(desktop_plist_raw).is_absolute():
            raise DaemonConfigError("Config 'desktop_plist_path' must be an absolute path.")
        desktop_plist_path = Path(desktop_plist_raw)

    return DaemonConfig(
        workspace=workspace,
        agents=tuple(agents),
        expected_user=expected_user,
        bind_first_user=bind_first_user,
        socket_path=socket_path,
        state_path=state_path,
        refresh_interval_seconds=refresh_interval,
        session_ttl_seconds=session_ttl,
        desktop_apps=desktop_apps,
        allowed_client_uids=allowed_client_uids,
        desktop_plist_path=desktop_plist_path,
    )
