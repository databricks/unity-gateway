"""Genie Code CLI's user configuration."""

from __future__ import annotations

import json
import os
from pathlib import Path

import tomlkit
from tomlkit.exceptions import ParseError

from ucode.config_io import APP_DIR, atomic_write_json, is_dry_run, write_toml_file
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import list_profile_entries
from ucode.ui import normalize_workspace_url

PROFILE_STATE_PATH = APP_DIR / "genie-profile.json"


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


def _profile_state() -> dict:
    if not PROFILE_STATE_PATH.exists():
        return {}
    try:
        state = json.loads(PROFILE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise RuntimeError(f"Cannot read Genie profile backup at {PROFILE_STATE_PATH}.") from exc
    if not isinstance(state, dict):
        raise RuntimeError(f"Invalid Genie profile backup at {PROFILE_STATE_PATH}.")
    return state


def configure_profile(profile: str) -> None:
    path = config_path()
    doc = _read_config(path)
    prior = doc.get("databricks_profile")
    if prior is not None and not isinstance(prior, str):
        raise RuntimeError(f"Invalid databricks_profile in Genie configuration at {path}.")
    state = _profile_state()
    record = state.get(str(path))
    if record is None:
        record = {"previous": prior}
    elif not isinstance(record, dict) or not isinstance(record.get("written"), str):
        raise RuntimeError(f"Invalid Genie profile backup at {PROFILE_STATE_PATH}.")
    elif prior != record.get("written"):
        record["previous"] = prior
    record["written"] = profile
    state[str(path)] = record
    if not is_dry_run():
        atomic_write_json(PROFILE_STATE_PATH, state)
    doc["databricks_profile"] = profile
    write_toml_file(path, doc)


def configured_profile() -> str | None:
    value = _read_config(config_path()).get("databricks_profile")
    return value if isinstance(value, str) and value else None


def profile_managed() -> bool:
    return str(config_path()) in _profile_state()


def validate_workspace_profile(state: dict) -> str:
    profile = state_cli_profile(state)
    workspace = state.get("workspace")
    if not profile or not workspace or state.get("use_pat"):
        raise RuntimeError(
            "Genie requires a Databricks OAuth user profile for the selected workspace."
        )
    entries = list_profile_entries(strict=True)
    entry = next((item for item in entries if item.get("name") == profile), None)
    if not entry or entry.get("auth_type") in {"pat", "oauth-m2m"}:
        raise RuntimeError(
            f"Genie requires an OAuth user profile; check Databricks profile `{profile}`."
        )
    host = entry.get("host")
    workspace_id = state.get("workspace_id")
    if (
        not isinstance(host, str)
        or normalize_workspace_url(host) != normalize_workspace_url(workspace)
        or (workspace_id and str(entry.get("workspace_id") or "") != str(workspace_id))
    ):
        raise RuntimeError(
            f"Databricks profile `{profile}` does not match ug's selected workspace. "
            "Run `ug configure --agents genie --profile <oauth-profile>` with a matching profile."
        )
    return profile


def revert_profile() -> None:
    state = _profile_state()
    for filename, record in state.items():
        if not isinstance(record, dict) or not isinstance(record.get("written"), str):
            raise RuntimeError("Genie profile backup is invalid; fix it before retrying revert.")
        path = Path(filename)
        doc = _read_config(path)
        if doc.get("databricks_profile") != record["written"]:
            continue
        previous = record.get("previous")
        if previous is None:
            doc.pop("databricks_profile", None)
        elif isinstance(previous, str):
            doc["databricks_profile"] = previous
        else:
            raise RuntimeError("Genie profile backup is invalid; fix it before retrying revert.")
        write_toml_file(path, doc)
    if PROFILE_STATE_PATH.exists() and not is_dry_run():
        PROFILE_STATE_PATH.unlink()


def write_user_mcp_servers(add: dict[str, dict], remove: set[str]) -> set[str]:
    path = config_path()
    doc = _read_config(path)
    table = doc.get("mcp_servers")
    if table is not None and not isinstance(table, dict):
        raise RuntimeError(f"Invalid mcp_servers in Genie configuration at {path}.")
    removed = {name for name in remove if table is not None and name in table}
    if not add and not removed:
        return removed
    if table is None:
        table = tomlkit.table()
        doc["mcp_servers"] = table
    for name in remove:
        table.pop(name, None)
    for name, entry in add.items():
        table[name] = entry
    write_toml_file(path, doc)
    return removed
