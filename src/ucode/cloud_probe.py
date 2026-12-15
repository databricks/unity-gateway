"""Startup status that `ug cloud` reads from a Sandbox's ug before it launches an agent.

`ug cloud-probe HOST` (hidden) prints one JSON object. The launcher runs it on every launch, so it
must stay cheap and must not configure anything or print anything else.
"""

from __future__ import annotations

import configparser
import json
import shutil
from pathlib import Path
from typing import Any

from ucode.state import load_state

# Bump when the JSON shape changes incompatibly. The launcher reads it before choosing a startup.
PROBE_PROTOCOL = 1


def _same_host(left: str, right: str) -> bool:
    return left.strip().rstrip("/").lower() == right.strip().rstrip("/").lower()


def _default_profile_has_token(host: str) -> bool:
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(Path.home() / ".databrickscfg")
    except configparser.Error:
        return False
    defaults = config.defaults()
    return bool(defaults.get("token", "").strip()) and _same_host(defaults.get("host", ""), host)


def status(host: str) -> dict[str, Any]:
    """Report readiness without exposing credential contents."""
    from ucode.telemetry import ug_version

    state = load_state()
    workspace = state.get("workspace")
    workspace = workspace if isinstance(workspace, str) and workspace else None
    profile = state.get("profile")
    profile = profile if isinstance(profile, str) else None
    credential = _default_profile_has_token(host)
    configured = (
        credential
        and state.get("use_pat") is True
        and profile == "DEFAULT"
        and workspace is not None
        and _same_host(workspace, host)
    )
    executable = shutil.which("ug") or ""
    return {
        "protocol": PROBE_PROTOCOL,
        "version": ug_version(),
        "executable": executable,
        "quiet_startup": True,
        "credential_available": credential,
        "configured": configured,
        "workspace": workspace,
        "profile": profile,
        "use_pat": state.get("use_pat") is True,
    }


def probe_json(host: str) -> str:
    return json.dumps(status(host), sort_keys=True)
