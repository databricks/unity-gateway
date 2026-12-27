"""Render validated macOS daemon configuration and launchd plists without shell interpolation.

Called by ``scripts/mdm/macos-daemon-install.sh`` and ``macos-daemon-uninstall.sh`` so
Jamf parameters (workspace URL, agent list, optional expected user, git ref) are
validated in Python and serialized via ``json`` / ``plistlib`` rather than interpolated
into shell heredocs.
"""

from __future__ import annotations

import argparse
import json
import plistlib
import re
import sys
from pathlib import Path

from ucode import managed_files
from ucode.daemon.config import (
    ALLOWED_MANAGED_AGENTS,
    DEFAULT_GATED_DESKTOP_APPS,
    DEFAULT_REFRESH_INTERVAL_SECONDS,
    DEFAULT_SESSION_TTL_SECONDS,
    MAX_REFRESH_INTERVAL_SECONDS,
    MIN_REFRESH_INTERVAL_SECONDS,
    DaemonConfigError,
    validate_bundle_id,
    validate_session_ttl,
    validate_workspace_url,
)

# Isolated root-only directory (NO _ugwriter ACL) so _ugwriter cannot unlink/replace daemon.json.
MACOS_DAEMON_CONFIG_DIR = Path("/private/etc/unitygateway-daemon")
MACOS_DAEMON_CONFIG_PATH = MACOS_DAEMON_CONFIG_DIR / "daemon.json"
MACOS_SOCKET_PATH = Path("/private/var/run/unitygateway/writer.sock")
MACOS_STATE_PATH = Path("/Library/Application Support/UnityGateway/writer-state.json")
MACOS_LOG_DIR = Path("/Library/Logs/UnityGateway")
MACOS_WRITER_LABEL = "com.databricks.ugwriter"
MACOS_AGENT_LABEL = "com.databricks.ugagent"
MACOS_MENUBAR_LABEL = "com.databricks.ugmenubar"
MACOS_MENUBAR_APP_PATH = Path("/usr/local/unity-gateway/UGMenuBar.app")
MACOS_MENUBAR_EXECUTABLE = MACOS_MENUBAR_APP_PATH / "Contents" / "MacOS" / "ug-menubar"
MACOS_WRITER_USER = "_ugwriter"
MACOS_PRELOGIN_PLACEHOLDER_URL = "https://prelogin.invalid"

_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")


def _canonicalize_macos_path(path: Path) -> Path:
    """Normalize macOS ``/etc/...`` and ``/var/...`` aliases to ``/private/...``."""
    raw = str(path)
    if raw.startswith("/etc/"):
        return Path("/private" + raw)
    if raw.startswith("/var/"):
        return Path("/private" + raw)
    return path


def required_macos_policy_dirs() -> tuple[Path, ...]:
    """Return every directory that must be pre-created and ACL-granted to ``_ugwriter`` on macOS.

    Derived directly from ``managed_files._SUDO_REPLACE_TARGETS[OS.MACOS]`` (including
    all nested ``ucode-plugins`` hook/plugin subdirectories) plus the daemon's own socket
    and persistent state directories. Excludes ``MACOS_DAEMON_CONFIG_DIR`` so ``daemon.json``
    stays strictly root-only.
    """
    dirs: set[Path] = {
        MACOS_SOCKET_PATH.parent,
        MACOS_STATE_PATH.parent,
    }
    macos_targets = managed_files._SUDO_REPLACE_TARGETS.get(managed_files.OS.MACOS, frozenset())
    claude_root = Path("/Library/Application Support/ClaudeCode")
    for target in macos_targets:
        # Never grant a directory ACL on /Library/Managed Preferences (shared across all apps).
        if target == managed_files.CLAUDE_DESKTOP_POLICY_PATH:
            continue
        canonical = _canonicalize_macos_path(target)
        parent = canonical.parent
        dirs.add(parent)
        try:
            rel = parent.relative_to(claude_root)
            cur = claude_root
            dirs.add(cur)
            for part in rel.parts:
                cur = cur / part
                dirs.add(cur)
        except ValueError:
            pass

    dirs.discard(MACOS_DAEMON_CONFIG_DIR)
    return tuple(sorted(dirs, key=lambda p: (len(p.parts), str(p))))


def validate_git_ref(raw: str) -> str:
    """Validate a git branch, tag, or commit SHA supplied via Jamf parameter 7."""
    val = raw.strip()
    if not val:
        return "main"
    if ".." in val or not _GIT_REF_RE.match(val):
        raise DaemonConfigError(
            f"Invalid unity-gateway git ref: {raw!r}. Use a branch, tag, or commit SHA."
        )
    return val


def _validate_abs_executable(raw: str) -> str:
    p = Path(raw)
    if not p.is_absolute():
        raise DaemonConfigError(f"Executable path must be absolute: {raw}")
    if any(ch in raw for ch in ("\n", "\r", "\x00")):
        raise DaemonConfigError("Executable path contains control characters.")
    return str(p)


def build_daemon_config_dict(
    *,
    workspace: str,
    agents: list[str] | None = None,
    expected_user: str | None = None,
    bind_first_user: bool = False,
    refresh_interval_seconds: int = DEFAULT_REFRESH_INTERVAL_SECONDS,
    session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
    desktop_apps: list[str] | None = None,
    desktop_plist_path: Path | None = None,
    socket_path: Path = MACOS_SOCKET_PATH,
    state_path: Path = MACOS_STATE_PATH,
) -> dict[str, object]:
    """Validate installer parameters and return the canonical ``daemon.json`` dict."""
    clean_ws = validate_workspace_url(workspace)
    selected = ["claude", "codex"] if not agents else []
    if agents:
        for item in agents:
            name = item.strip().lower()
            if not name:
                continue
            if name not in ALLOWED_MANAGED_AGENTS:
                raise DaemonConfigError(
                    f"Unsupported managed agent: {item!r}. "
                    f"Allowed: {', '.join(sorted(ALLOWED_MANAGED_AGENTS))}."
                )
            if name not in selected:
                selected.append(name)
        if not selected:
            raise DaemonConfigError("At least one managed agent must be selected.")

    if not (
        MIN_REFRESH_INTERVAL_SECONDS <= refresh_interval_seconds <= MAX_REFRESH_INTERVAL_SECONDS
    ):
        raise DaemonConfigError(
            f"refresh_interval_seconds must be between {MIN_REFRESH_INTERVAL_SECONDS} "
            f"and {MAX_REFRESH_INTERVAL_SECONDS}."
        )

    clean_ttl = validate_session_ttl(session_ttl_seconds)
    if desktop_apps is None:
        clean_desktop_apps = list(DEFAULT_GATED_DESKTOP_APPS)
    else:
        clean_desktop_apps = []
        for entry in desktop_apps:
            if not entry.strip():
                continue
            bid = validate_bundle_id(entry)
            if bid not in clean_desktop_apps:
                clean_desktop_apps.append(bid)

    doc: dict[str, object] = {
        "workspace": clean_ws,
        "agents": selected,
        "bind_first_user": bool(bind_first_user),
        "socket_path": str(socket_path),
        "state_path": str(state_path),
        "refresh_interval_seconds": refresh_interval_seconds,
        "session_ttl_seconds": clean_ttl,
        "desktop_apps": clean_desktop_apps,
    }
    if expected_user is not None and expected_user.strip():
        clean_user = expected_user.strip().lower()
        if "@" not in clean_user or any(ch.isspace() for ch in clean_user):
            raise DaemonConfigError("expected_user must be a valid email address.")
        doc["expected_user"] = clean_user
    if desktop_plist_path is not None:
        if not desktop_plist_path.is_absolute():
            raise DaemonConfigError("desktop_plist_path must be absolute.")
        doc["desktop_plist_path"] = str(desktop_plist_path)
    return doc


def build_writer_launchdaemon_plist(
    *,
    python_executable: str,
    config_path: Path = MACOS_DAEMON_CONFIG_PATH,
    writer_user: str = MACOS_WRITER_USER,
    log_dir: Path = MACOS_LOG_DIR,
) -> bytes:
    """Render ``com.databricks.ugwriter.plist`` running as least-privilege ``_ugwriter``."""
    py = _validate_abs_executable(python_executable)
    if not config_path.is_absolute():
        raise DaemonConfigError("config_path must be absolute.")
    payload = {
        "Label": MACOS_WRITER_LABEL,
        "UserName": writer_user,
        "GroupName": writer_user,
        "ProgramArguments": [
            py,
            "-I",
            "-m",
            "ucode.daemon.server",
            "--config",
            str(config_path),
        ],
        "EnvironmentVariables": {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "Umask": 0o022,
        "ProcessType": "Background",
        "StandardOutPath": str(log_dir / "ugwriter.out.log"),
        "StandardErrorPath": str(log_dir / "ugwriter.err.log"),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def build_agent_launchagent_plist(
    *,
    python_executable: str,
    config_path: Path = MACOS_DAEMON_CONFIG_PATH,
    watch_desktop: bool = True,
    interactive: bool = False,
) -> bytes:
    """Render ``com.databricks.ugagent.plist`` running in each logged-in user's Aqua session.

    Defaults to ``--watch-desktop`` standby mode: completely inactive at macOS login
    (no login prompt at startup), intercepting Desktop AI app launches only when the
    user opens Claude Desktop or Codex Desktop while unconfigured or expired.
    """
    py = _validate_abs_executable(python_executable)
    if not config_path.is_absolute():
        raise DaemonConfigError("config_path must be absolute.")
    argv = [
        py,
        "-I",
        "-m",
        "ucode.daemon.agent",
        "--config",
        str(config_path),
    ]
    if watch_desktop:
        argv.append("--watch-desktop")
    elif interactive:
        argv.append("--interactive")
    payload = {
        "Label": MACOS_AGENT_LABEL,
        "LimitLoadToSessionType": "Aqua",
        "ProgramArguments": argv,
        "EnvironmentVariables": {
            "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def build_menubar_info_plist() -> bytes:
    """Render ``UGMenuBar.app/Contents/Info.plist`` with ``LSUIElement=True`` (no Dock icon)."""
    payload = {
        "CFBundleDevelopmentRegion": "en",
        "CFBundleExecutable": "ug-menubar",
        "CFBundleIdentifier": MACOS_MENUBAR_LABEL,
        "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleName": "Unity Gateway",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "1.0",
        "CFBundleVersion": "1",
        "LSUIElement": True,
        "NSHighResolutionCapable": True,
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def build_menubar_launchagent_plist(
    *,
    python_executable: str,
    config_path: Path = MACOS_DAEMON_CONFIG_PATH,
    menubar_executable: Path = MACOS_MENUBAR_EXECUTABLE,
) -> bytes:
    """Render ``com.databricks.ugmenubar.plist`` running the Databricks menu bar icon in Aqua."""
    py = _validate_abs_executable(python_executable)
    exe = _validate_abs_executable(str(menubar_executable))
    if not config_path.is_absolute():
        raise DaemonConfigError("config_path must be absolute.")
    payload = {
        "Label": MACOS_MENUBAR_LABEL,
        "LimitLoadToSessionType": "Aqua",
        "ProgramArguments": [
            exe,
            "--python",
            py,
            "--config",
            str(config_path),
        ],
        "EnvironmentVariables": {
            "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def menubar_swift_source_path() -> Path:
    """Return the path to the bundled Swift menu bar source file."""
    return Path(__file__).resolve().with_name("menubar_macos.swift")


def build_prelogin_baselines() -> dict[str, bytes]:
    """Return real, enforcing secret-free pre-login deny baselines for fresh managed Macs."""
    claude_code = (
        json.dumps(
            {
                "apiKeyHelper": "/usr/bin/false",
                "forceLoginMethod": "console",
                "env": {
                    "ANTHROPIC_BASE_URL": MACOS_PRELOGIN_PLACEHOLDER_URL,
                },
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    ).encode()
    codex_req = (
        'model_provider = "unity-gateway"\n'
        "\n"
        "[model_providers.unity-gateway]\n"
        'name = "Databricks Unity Gateway (sign in required)"\n'
        f'base_url = "{MACOS_PRELOGIN_PLACEHOLDER_URL}"\n'
    ).encode()
    claude_desktop = plistlib.dumps(
        {
            "deploymentMode": "3p",
            "inferenceProvider": "gateway",
            "inferenceGatewayBaseUrl": MACOS_PRELOGIN_PLACEHOLDER_URL,
            "ugManaged": True,
        },
        fmt=plistlib.FMT_XML,
        sort_keys=True,
    )
    return {
        "claude_code_managed_settings.json": claude_code,
        "codex_requirements.toml": codex_req,
        "claude_desktop.plist": claude_desktop,
    }


def _parse_bool(raw: str) -> bool:
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off", ""):
        return False
    raise DaemonConfigError(f"Invalid boolean value: {raw!r}")


def main(argv: list[str] | None = None) -> int:
    """CLI invoked by ``scripts/mdm/macos-daemon-install.sh`` and ``uninstall.sh``."""
    parser = argparse.ArgumentParser(
        prog="ug-macos-daemon-render",
        description="Render validated macOS Unity Gateway daemon config, plists, and policy dirs.",
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--workspace", default="")
    parser.add_argument("--python", dest="python_executable", default="")
    parser.add_argument("--agents", default="claude,codex")
    parser.add_argument("--expected-user", default="")
    parser.add_argument("--bind-first-user", default="false")
    parser.add_argument("--baselines-only", action="store_true")
    parser.add_argument(
        "--refresh-interval",
        type=int,
        default=DEFAULT_REFRESH_INTERVAL_SECONDS,
    )
    parser.add_argument(
        "--session-ttl",
        type=int,
        default=DEFAULT_SESSION_TTL_SECONDS,
        help="Session expiry TTL in seconds (0 disables periodic expiry; default 86400).",
    )
    parser.add_argument(
        "--desktop-plist-path",
        type=Path,
        default=None,
        help="Optional pre-provisioned Claude Desktop managed plist path for in-place updates.",
    )
    parser.add_argument("--config-path", type=Path, default=MACOS_DAEMON_CONFIG_PATH)
    args = parser.parse_args(argv)

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    baselines = build_prelogin_baselines()
    baseline_dir = out_dir / "baselines"
    baseline_dir.mkdir(parents=True, exist_ok=True)
    for name, content in baselines.items():
        (baseline_dir / name).write_bytes(content)

    policy_dirs = required_macos_policy_dirs()
    (out_dir / "policy_dirs.txt").write_text(
        "\n".join(str(d) for d in policy_dirs) + "\n", encoding="utf-8"
    )

    if args.baselines_only:
        return 0

    try:
        agent_list = [a.strip() for a in args.agents.split(",") if a.strip()]
        cfg_doc = build_daemon_config_dict(
            workspace=args.workspace,
            agents=agent_list,
            expected_user=args.expected_user or None,
            bind_first_user=_parse_bool(args.bind_first_user),
            refresh_interval_seconds=args.refresh_interval,
            session_ttl_seconds=args.session_ttl,
            desktop_plist_path=args.desktop_plist_path,
        )
        writer_plist = build_writer_launchdaemon_plist(
            python_executable=args.python_executable,
            config_path=args.config_path,
        )
        agent_plist = build_agent_launchagent_plist(
            python_executable=args.python_executable,
            config_path=args.config_path,
        )
        menubar_info = build_menubar_info_plist()
        menubar_plist = build_menubar_launchagent_plist(
            python_executable=args.python_executable,
            config_path=args.config_path,
        )
    except DaemonConfigError as exc:
        print(f"ug-macos-daemon-render: {exc}", file=sys.stderr)
        return 2

    (out_dir / "daemon.json").write_text(
        json.dumps(cfg_doc, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / f"{MACOS_WRITER_LABEL}.plist").write_bytes(writer_plist)
    (out_dir / f"{MACOS_AGENT_LABEL}.plist").write_bytes(agent_plist)
    (out_dir / f"{MACOS_MENUBAR_LABEL}.plist").write_bytes(menubar_plist)
    (out_dir / "UGMenuBar-Info.plist").write_bytes(menubar_info)
    swift_src = menubar_swift_source_path()
    if swift_src.is_file():
        (out_dir / "menubar_macos.swift").write_bytes(swift_src.read_bytes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
