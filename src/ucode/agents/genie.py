"""Genie Code CLI's user configuration."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import tomlkit
from tomlkit.exceptions import ParseError

from ucode.config_io import APP_DIR, atomic_write_json, is_dry_run, write_toml_file
from ucode.os_compatibility import subprocess_cross_os

SETUP_STATE_PATH = APP_DIR / "genie-setup.json"
INSTALL_URL = "https://github.com/databricks/genie-code-cli/releases/latest/download/"


def resolve_binary() -> str | None:
    if shutil.which("genie"):
        return "genie"
    directory = os.environ.get("GENIE_INSTALL_DIR")
    if not directory:
        if sys.platform == "win32":
            local = os.environ.get("LOCALAPPDATA")
            if not local:
                return None
            directory = str(Path(local) / "Programs" / "Genie" / "bin")
        else:
            directory = str(Path.home() / ".local" / "bin")
    candidate = Path(directory) / ("genie.cmd" if sys.platform == "win32" else "genie")
    if candidate.is_file() and (sys.platform == "win32" or os.access(candidate, os.X_OK)):
        return str(candidate)
    return None


def install_binary() -> None:
    windows = sys.platform == "win32"
    interpreter = shutil.which("powershell.exe" if windows else "bash")
    if not interpreter:
        raise RuntimeError(
            "The Genie installer requires PowerShell on Windows or bash on macOS/Linux."
        )
    name = "install.ps1" if windows else "install.sh"
    try:
        with urllib.request.urlopen(INSTALL_URL + name, timeout=60) as response:
            script = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"Could not download the Genie installer: {exc}") from exc
    with tempfile.TemporaryDirectory(prefix="ug-genie-install-") as tmp:
        path = Path(tmp) / name
        path.write_bytes(script)
        argv = (
            [interpreter, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)]
            if windows
            else [interpreter, str(path)]
        )
        subprocess_cross_os.run(argv, check=True, timeout=600)


def config_path() -> Path:
    home = os.environ.get("GENIE_HOME")
    return (Path(home) if home else Path.home() / ".genie") / "config.toml"


def build_mcp_server_entry(argv: list[str]) -> dict:
    return {"command": argv[0], "args": list(argv[1:])}


def _read_config(path: Path):
    try:
        return (
            tomlkit.parse(path.read_text(encoding="utf-8")) if path.exists() else tomlkit.document()
        )
    except (OSError, UnicodeError, ParseError) as exc:
        raise RuntimeError(f"Cannot read Genie configuration at {path}: {exc}") from exc


def _setup_state() -> dict:
    if not SETUP_STATE_PATH.exists():
        return {}
    try:
        state = json.loads(SETUP_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError(f"Cannot read Genie setup record at {SETUP_STATE_PATH}.") from exc
    if not isinstance(state, dict):
        raise RuntimeError(f"Invalid Genie setup record at {SETUP_STATE_PATH}.")
    return state


def register_setup() -> None:
    path = config_path()
    state = _setup_state()
    record = state.setdefault(str(path), {})
    if not isinstance(record, dict):
        raise RuntimeError(f"Invalid Genie setup record at {SETUP_STATE_PATH}.")
    record["configured"] = True
    if not is_dry_run():
        atomic_write_json(SETUP_STATE_PATH, state)


def setup_managed() -> bool:
    record = _setup_state().get(str(config_path()))
    return isinstance(record, dict) and record.get("configured") is True


def revert_setup() -> None:
    state = _setup_state()
    for filename, record in state.items():
        if not isinstance(record, dict) or not isinstance(record.get("mcp", {}), dict):
            raise RuntimeError(f"Invalid Genie setup record at {SETUP_STATE_PATH}.")
        owned = record.get("mcp", {})
        if not owned:
            continue
        path = Path(filename)
        doc = _read_config(path)
        table = doc.get("mcp_servers")
        if table is None:
            continue
        if not isinstance(table, dict):
            raise RuntimeError(f"Invalid mcp_servers in Genie configuration at {path}.")
        removed = False
        for name, entry in owned.items():
            if table.get(name) == entry:
                del table[name]
                removed = True
        if removed:
            write_toml_file(path, doc)
    if SETUP_STATE_PATH.exists() and not is_dry_run():
        SETUP_STATE_PATH.unlink()


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    path = config_path()
    doc = _read_config(path)
    table = doc.get("mcp_servers")
    if table is not None and not isinstance(table, dict):
        raise RuntimeError(f"Invalid mcp_servers in Genie configuration at {path}.")
    if not add and (table is None or not any(name in table for name in remove)):
        return set()
    if table is None:
        table = tomlkit.table()
        doc["mcp_servers"] = table
    state = _setup_state()
    record = state.setdefault(str(path), {})
    if not isinstance(record, dict) or not isinstance(record.get("mcp", {}), dict):
        raise RuntimeError(f"Invalid Genie setup record at {SETUP_STATE_PATH}.")
    owned = record.setdefault("mcp", {})
    removed = {
        name
        for name in remove
        if name in table and (name in add or (name in owned and table[name] == owned[name]))
    }
    if not add and not removed:
        return set()
    owned.update(add)
    if add and not is_dry_run():
        atomic_write_json(SETUP_STATE_PATH, state)
    for name in removed:
        table.pop(name, None)
    for name, entry in add.items():
        table[name] = entry
    write_toml_file(path, doc)
    for name in remove - add.keys():
        owned.pop(name, None)
    if not is_dry_run() and SETUP_STATE_PATH.exists():
        atomic_write_json(SETUP_STATE_PATH, state)
    return removed
