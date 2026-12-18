"""User-scoped stdio MCP registrations for Claude Desktop."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from ucode import config_io
from ucode.config_io import atomic_write_json, ensure_parent_dir, is_dry_run, write_json_file
from ucode.databricks import databricks_cli_path
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)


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
    cli = databricks_cli_path()
    directories = [os.path.dirname(cli)] if os.path.isabs(cli) else []
    directories.extend(
        directory for directory in os.environ.get("PATH", "").split(os.pathsep) if directory
    )
    return {
        "command": argv[0],
        "args": argv[1:],
        "env": {"PATH": os.pathsep.join(dict.fromkeys(directories))},
    }


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Merge named servers atomically; return the removed names that were present."""
    path = config_path()
    if not add and not path.exists():
        return set()

    def update() -> set[str]:
        try:
            config = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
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
        updated = {name: entry for name, entry in servers.items() if name not in remove}
        updated.update(add)
        if updated == servers:
            return set()
        config["mcpServers"] = updated
        if is_dry_run():
            write_json_file(path, config)
        else:
            mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
            atomic_write_json(path, config)
            os.chmod(path, mode)
        return remove.intersection(servers)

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
