"""User-scoped stdio MCP registrations for Claude Desktop."""

from __future__ import annotations

import json
import ntpath
import os
import re
import sys
from pathlib import Path

from ucode import config_io
from ucode.config_io import atomic_write_text, ensure_parent_dir, is_dry_run, write_json_file
from ucode.databricks import databricks_cli_path, running_launcher, windows_ug_exe
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)
from ucode.ui import print_note, print_warning


def config_path(*, home: Path | None = None, platform: str | None = None) -> Path:
    home_path = home if home is not None else Path.home()
    platform_name = (platform if platform is not None else sys.platform).lower()
    if platform_name == "darwin":
        root = home_path / "Library" / "Application Support"
    elif platform_name == "win32":
        app_data = os.environ.get("APPDATA")
        root = Path(app_data) if app_data else home_path / "AppData" / "Roaming"
    else:
        root = home_path / ".config"
    return root / "Claude" / "claude_desktop_config.json"


def build_mcp_server_entry(argv: list[str]) -> dict:
    launcher = running_launcher()
    path_module = os.path
    if sys.platform == "win32":
        launcher = windows_ug_exe("", launcher)
        path_module = ntpath
    if not launcher or not path_module.isabs(launcher):
        raise RuntimeError(
            "Claude Desktop needs the absolute installed ug launcher "
            "(ug.exe on Windows). Run this command with the installed `ug` launcher."
        )
    cli = databricks_cli_path()
    directories = [os.path.dirname(cli)] if os.path.isabs(cli) else []
    directories.extend(
        directory for directory in os.environ.get("PATH", "").split(os.pathsep) if directory
    )
    return {
        "command": launcher,
        "args": argv[1:],
        "env": {"PATH": os.pathsep.join(dict.fromkeys(directories))},
    }


def owns_mcp_server(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    command, args = entry.get("command"), entry.get("args")
    return (
        isinstance(command, str)
        and isinstance(args, list)
        and bool(args)
        and args[0] == "mcp-proxy"
        and re.fullmatch(r"(?:ug|ucode)(?:\.(?:exe|cmd|bat))?", ntpath.basename(command), re.I)
        is not None
    )


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON value: {value}")


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Merge named ug-owned servers; never overwrite or remove a foreign entry."""
    path = config_path()

    def refuse_symlink() -> None:
        if path.is_symlink():
            raise RuntimeError(
                f"Claude Desktop configuration at {path} is a symlink; refusing to edit it."
            )

    refuse_symlink()
    if not add and not path.exists():
        return set()

    def update() -> set[str]:
        refuse_symlink()
        try:
            before = path.read_bytes() if path.exists() else None
            config = (
                json.loads(before.decode("utf-8-sig"), parse_constant=_reject_json_constant)
                if before is not None
                else {}
            )
            json.dumps(config, allow_nan=False)
        except (OSError, ValueError) as exc:
            raise RuntimeError(
                f"Cannot read Claude Desktop configuration at {path}. "
                "Fix the file's JSON and permissions, then rerun the command."
            ) from exc
        if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
            raise RuntimeError(
                f"Invalid Claude Desktop configuration at {path}. "
                "The root and mcpServers must be JSON objects; fix the file, then rerun."
            )
        servers = config.get("mcpServers", {})
        conflicts = sorted(
            name for name in add if name in servers and not owns_mcp_server(servers[name])
        )
        if conflicts:
            raise RuntimeError(
                f"Claude Desktop servers are not owned by ug: {', '.join(conflicts)}. "
                "Rename or remove those Desktop servers, then rerun the command."
            )
        removed = {name for name in remove if name in servers and owns_mcp_server(servers[name])}
        foreign = sorted(remove.intersection(servers) - removed)
        if foreign:
            print_warning(
                "Leaving Claude Desktop servers no longer owned by ug: "
                f"{', '.join(foreign)}. Remove them in Desktop if they are no longer needed."
            )
        updated = {name: entry for name, entry in servers.items() if name not in removed}
        updated.update(add)
        if updated == servers:
            return set()
        config["mcpServers"] = updated
        content = json.dumps(config, indent=2, allow_nan=False) + "\n"
        print_note(
            "Quit Claude Desktop before editing its MCP configuration; reopen it after the change."
        )
        if is_dry_run():
            write_json_file(path, config)
        else:
            refuse_symlink()
            if (path.read_bytes() if path.exists() else None) != before:
                raise RuntimeError(
                    "Claude Desktop configuration changed while ug was editing it. "
                    "Quit Claude Desktop and rerun the command."
                )
            mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
            atomic_write_text(path, content)
            os.chmod(path, mode)
        return removed

    if is_dry_run():
        return update()
    ensure_parent_dir(path)
    lock_path = config_io.APP_DIR / "claude-desktop-mcp.lock"
    ensure_parent_dir(lock_path)
    try:
        with lock_path.open("a+b") as lock_file:
            acquire_exclusive_file_lock(lock_file, timeout=5)
            try:
                return update()
            finally:
                release_file_lock(lock_file)
    except TimeoutError as exc:
        raise RuntimeError(f"Timed out waiting for another ug process to update {path}") from exc
    except OSError as exc:
        raise RuntimeError(f"Failed to write Claude Desktop configuration at {path}") from exc
