"""Cursor CLI agent: LLM Gateway key helper + Databricks MCP servers in ~/.cursor/mcp.json.

Cursor routes model traffic through Databricks AI Gateway when the team admin enables
LLM Gateway (Client Token Local) and Cursor is launched with
``CURSOR_LLM_GATEWAY_API_KEY_HELPER`` pointing at a helper that prints the user's
Databricks token. CLI support requires ``cursor-agent`` 2026.12.14 or newer.

Because model routing is configured in Cursor's team dashboard rather than a local
settings file, ucode writes no local model settings for Cursor (it stays out of
``agents.__init__._MODULES``). What ucode does is:

1. Generate a cross-platform helper wrapper (``~/.ucode/cursor-gateway-helper.{sh,cmd}``)
   that invokes ``sys.executable -m ucode.cli auth-token`` for the saved workspace/profile,
   and launch ``cursor-agent`` with ``CURSOR_LLM_GATEWAY_API_KEY_HELPER`` and
   ``CURSOR_LLM_GATEWAY_API_KEY_HELPER_TTL_MS`` set.
2. Register Databricks MCP servers in ``~/.cursor/mcp.json`` (merging surgically so
   user entries survive). Connection-backed services use Cursor's native HTTP OAuth with
   its published CIMD client (2026.10.22+); other services use ``ug mcp-proxy``.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

from ucode import metrics
from ucode.config_io import APP_DIR, apply_json_mcp_diff, read_json_safe, write_json_file
from ucode.custom_oauth import create_custom_oauth_config, state_cli_profile
from ucode.launcher import exec_or_spawn
from ucode.os_compatibility import subprocess_cross_os
from ucode.state import AUTH_REFRESH_INTERVAL_MS

CURSOR_BINARY = "cursor-agent"
CURSOR_CONFIG_DIR = Path.home() / ".cursor"
CURSOR_MCP_CONFIG_PATH = CURSOR_CONFIG_DIR / "mcp.json"
MINIMUM_CIMD_VERSION = (2026, 10, 22)
MINIMUM_GATEWAY_CLI_VERSION = (2026, 12, 14)
MINIMUM_GATEWAY_CLI_VERSION_STR = ".".join(f"{part:02d}" for part in MINIMUM_GATEWAY_CLI_VERSION)

CURSOR_GATEWAY_HELPER_ENV = "CURSOR_LLM_GATEWAY_API_KEY_HELPER"
CURSOR_GATEWAY_HELPER_TTL_ENV = "CURSOR_LLM_GATEWAY_API_KEY_HELPER_TTL_MS"
CURSOR_GATEWAY_HELPER_TTL_MS = AUTH_REFRESH_INTERVAL_MS
CURSOR_GATEWAY_HELPER_STEM = "cursor-gateway-helper"

_CLI_VERSION_RE = re.compile(r"\b(\d{4})\.(\d{2})\.(\d{2})\b")


def parse_cli_version(output: str) -> tuple[int, int, int] | None:
    """Extract a ``YYYY.MM.DD`` version tuple from ``cursor-agent --version`` output."""
    match = _CLI_VERSION_RE.search(output or "")
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def format_cli_version(version: tuple[int, int, int]) -> str:
    return f"{version[0]:04d}.{version[1]:02d}.{version[2]:02d}"


def cursor_cli_version(binary: str | None = None) -> tuple[int, int, int] | None:
    """Return the installed ``cursor-agent`` date version, or ``None`` if unavailable."""
    cmd = binary or shutil.which(CURSOR_BINARY) or CURSOR_BINARY
    try:
        with metrics.probe(metrics.CURSOR_CLI_VERSION_OPERATION):
            result = subprocess_cross_os.run(
                [cmd, "--version"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return parse_cli_version(result.stdout or "")


def supports_cimd() -> bool:
    """Older Cursor builds ignore auth.CLIENT_ID and attempt unsupported DCR."""
    version = cursor_cli_version()
    if version is not None:
        return version >= MINIMUM_CIMD_VERSION
    from ucode.agents.desktop import cursor_ide

    ide_bin = cursor_ide.find_cursor_ide_binary()
    if ide_bin is None:
        return False
    ide_version = cursor_ide.cursor_ide_version(ide_bin)
    return ide_version is not None and ide_version[:2] >= cursor_ide.MINIMUM_GATEWAY_IDE_VERSION


def require_gateway_cli_version(binary: str | None = None) -> tuple[int, int, int]:
    """Ensure ``cursor-agent`` is at least ``MINIMUM_GATEWAY_CLI_VERSION``."""
    version = cursor_cli_version(binary)
    if version is None:
        raise RuntimeError(
            f"Could not determine `{CURSOR_BINARY}` version. Unity Gateway LLM Gateway "
            f"support requires Cursor CLI {MINIMUM_GATEWAY_CLI_VERSION_STR} or newer. "
            f"Update with `{CURSOR_BINARY} update`, then re-run `ug cursor`."
        )
    if version < MINIMUM_GATEWAY_CLI_VERSION:
        raise RuntimeError(
            f"Installed `{CURSOR_BINARY}` version {format_cli_version(version)} does not "
            f"support the LLM Gateway key helper. Cursor CLI "
            f"{MINIMUM_GATEWAY_CLI_VERSION_STR} or newer is required. "
            f"Update with `{CURSOR_BINARY} update`, then re-run `ug cursor`."
        )
    return version


def gateway_helper_path(app_dir: Path | None = None) -> Path:
    """Path to the generated Cursor LLM Gateway auth helper wrapper script."""
    base = app_dir if app_dir is not None else APP_DIR
    suffix = ".cmd" if sys.platform == "win32" else ".sh"
    return base / f"{CURSOR_GATEWAY_HELPER_STEM}{suffix}"


def build_gateway_auth_argv(state: dict) -> list[str]:
    """Build the ``sys.executable -m ucode.cli auth-token ...`` command for Cursor's helper.

    Pins ``os.path.abspath(sys.executable)`` (preserving virtualenv paths without resolving
    to system Python) so GUI/agent-host subprocesses with a minimal ``PATH`` always run
    this exact ``ug`` installation.
    """
    workspace = state.get("workspace")
    if not isinstance(workspace, str) or not workspace.strip():
        raise RuntimeError("No Databricks workspace configured. Run `ug configure` first.")

    argv = [
        os.path.abspath(sys.executable),
        "-P",
        "-m",
        "ucode.cli",
        "auth-token",
        "--host",
        workspace.strip().rstrip("/"),
    ]
    profile = state_cli_profile(state)
    custom_oauth = state.get("custom_oauth")
    if profile:
        argv += ["--profile", profile]
    elif isinstance(custom_oauth, dict) and custom_oauth.get("client_id"):
        normalized = create_custom_oauth_config(
            custom_oauth["client_id"],
            custom_oauth["scopes"],
            custom_oauth["redirect_url"],
        )
        argv += [
            "--client-id",
            normalized["client_id"],
            "--redirect-url",
            normalized["redirect_url"],
            "--scopes",
            ",".join(normalized["scopes"]),
        ]
    if state.get("use_pat") and not (
        isinstance(custom_oauth, dict) and custom_oauth.get("client_id")
    ):
        argv.append("--use-pat")
    return argv


def render_gateway_helper_script(command: Sequence[str], *, windows: bool) -> str:
    """Render an executable wrapper script that prints only the raw bearer token on stdout."""
    if not command:
        raise RuntimeError("Cursor gateway helper command is required.")
    if not windows:
        py_dir = os.path.dirname(command[0])
        path_parts = [
            p for p in (py_dir, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin") if p
        ]
        extra_path = ":".join(dict.fromkeys(path_parts))
        return (
            "#!/bin/sh\n"
            "set +x\n"
            f'export PATH={shlex.quote(extra_path)}:"$PATH"\n'
            f"exec {shlex.join(command)}\n"
        )
    if any(ch in arg for arg in command for ch in '"\r\n\0'):
        raise RuntimeError("Cursor gateway helper arguments contain invalid characters.")
    quoted = " ".join(
        '"' + arg.replace("%", "%%") + "\\" * (len(arg) - len(arg.rstrip("\\"))) + '"'
        for arg in command
    )
    return f"@echo off\r\nsetlocal DisableDelayedExpansion\r\nchcp 65001 >nul\r\n{quoted}\r\n"


def write_gateway_helper(state: dict, *, app_dir: Path | None = None) -> Path:
    """Atomically write the Cursor LLM Gateway auth helper wrapper script and return its path."""
    path = gateway_helper_path(app_dir)
    argv = build_gateway_auth_argv(state)
    contents = render_gateway_helper_script(argv, windows=sys.platform == "win32").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(contents)
        if sys.platform != "win32":
            os.chmod(tmp_path, stat.S_IRWXU)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    return path


def remove_gateway_helper(*, app_dir: Path | None = None) -> bool:
    """Remove generated Cursor gateway helper wrapper scripts if present."""
    base = app_dir if app_dir is not None else APP_DIR
    removed = False
    for suffix in (".sh", ".cmd"):
        path = base / f"{CURSOR_GATEWAY_HELPER_STEM}{suffix}"
        try:
            path.unlink()
            removed = True
        except FileNotFoundError:
            pass
    return removed


def gateway_helper_env(helper_path: Path) -> dict[str, str]:
    """Environment variables Cursor reads to invoke the LLM Gateway auth helper."""
    return {
        CURSOR_GATEWAY_HELPER_ENV: os.fspath(helper_path),
        CURSOR_GATEWAY_HELPER_TTL_ENV: str(CURSOR_GATEWAY_HELPER_TTL_MS),
    }


def build_mcp_server_entry(argv: list[str]) -> dict:
    # Cursor's stdio MCP schema: `command` + `args`. ucode registers the
    # `ug mcp-proxy ...` bridge here so the proxy handles auth/refresh.
    return {
        "command": argv[0],
        "args": list(argv[1:]),
    }


def _upsert_mcp_server(name: str, entry: dict) -> bool:
    """Add (or replace) one entry in ~/.cursor/mcp.json's `mcpServers`, merging so
    unrelated entries the user already configured survive. Returns True when an
    entry with this name was already present (i.e. this was a replacement)."""
    existing = read_json_safe(CURSOR_MCP_CONFIG_PATH)
    mcp_servers = existing.get("mcpServers")
    if not isinstance(mcp_servers, dict):
        mcp_servers = {}
    removed = name in mcp_servers
    mcp_servers[name] = entry
    existing["mcpServers"] = mcp_servers
    write_json_file(CURSOR_MCP_CONFIG_PATH, existing)
    return removed


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    """Apply ``add``/``remove`` to Cursor's `mcpServers` in a single read-modify-write. Returns the names actually removed."""
    return apply_json_mcp_diff(CURSOR_MCP_CONFIG_PATH, "mcpServers", add, remove)


def write_mcp_server_config(name: str, argv: list[str]) -> bool:
    """Add (or replace) a stdio (`ug mcp-proxy`) MCP server in ~/.cursor/mcp.json."""
    return _upsert_mcp_server(name, build_mcp_server_entry(argv))


def build_http_mcp_server_entry(url: str, client_id: str) -> dict:
    """Let Cursor drive the MCP OAuth login with its published CIMD client."""
    return {"url": url, "auth": {"CLIENT_ID": client_id}}


def write_http_mcp_server_config(name: str, url: str, client_id: str) -> bool:
    return _upsert_mcp_server(name, build_http_mcp_server_entry(url, client_id))


def remove_mcp_server_config(name: str) -> bool:
    """Surgically remove one MCP server entry from ~/.cursor/mcp.json.

    Returns True when an entry was removed, False when it wasn't present."""
    existing = read_json_safe(CURSOR_MCP_CONFIG_PATH)
    mcp_servers = existing.get("mcpServers")
    if not isinstance(mcp_servers, dict) or name not in mcp_servers:
        return False
    mcp_servers.pop(name)
    existing["mcpServers"] = mcp_servers
    write_json_file(CURSOR_MCP_CONFIG_PATH, existing)
    return True


def launch(
    state: dict,
    tool_args: list[str],
    *,
    binary: str | None = None,
    experimental: bool = False,
) -> None:
    """Hand the terminal to ``cursor-agent``.

    By default (``experimental=False``), ``ug cursor`` keeps its existing MCP-only
    behavior as a thin wrapper over ``cursor-agent``. With ``experimental=True``,
    enforces Cursor CLI ``>= 2026.12.14``, writes the Unity Gateway key helper,
    and sets ``CURSOR_LLM_GATEWAY_API_KEY_HELPER`` +
    ``CURSOR_LLM_GATEWAY_API_KEY_HELPER_TTL_MS`` in the child environment.
    """
    cursor_binary = binary or shutil.which(CURSOR_BINARY) or CURSOR_BINARY
    if experimental:
        require_gateway_cli_version(cursor_binary)
        helper_path = write_gateway_helper(state)
        os.environ.update(gateway_helper_env(helper_path))
    exec_or_spawn([cursor_binary, *tool_args])
