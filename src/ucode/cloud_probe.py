"""Startup status that `ug cloud` reads from a Sandbox's ug before it launches an agent.

`ug cloud-probe HOST` (hidden) prints one JSON object. The launcher runs it on every launch, so it
must stay cheap and must not configure anything or print anything else.
"""

from __future__ import annotations

import configparser
import contextlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

from ucode.managed_config import (
    ManagedCredentialUnavailable,
    ManagedPolicySpecIncompatible,
    applied_policy_receipt,
)
from ucode.state import load_state
from ucode.ui import normalize_workspace_url

# Bump when the JSON shape changes incompatibly. The launcher reads it before choosing a startup.
PROBE_PROTOCOL = 2
# The first protocol whose ug can run the modern launch. Older images get the compatibility path.
MODERN_LAUNCH_PROTOCOL = 1
# The first protocol that reports the coding agent config this Sandbox's ug applies (`cac`).
CAC_PROTOCOL = 2


def _same_host(left: str, right: str) -> bool:
    """Whether two workspace hosts name the same URL, whatever scheme or trailing slash they carry."""
    if not left.strip() or not right.strip():
        return False
    return normalize_workspace_url(left).lower() == normalize_workspace_url(right).lower()


def _default_profile_has_token(host: str) -> bool:
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(Path.home() / ".databrickscfg")
    except configparser.Error:
        return False
    defaults = config.defaults()
    return bool(defaults.get("token", "").strip()) and _same_host(defaults.get("host", ""), host)


def _probe_state(state: dict, host: str) -> dict:
    """The state the Sandbox's ug would launch from for ``host``.

    A Sandbox that is not configured yet has no saved workspace, so the service-mounted DEFAULT
    profile is what a launch would authenticate with (see ``ensure_remote_auth``).
    """
    saved = state.get("workspace")
    if isinstance(saved, str) and _same_host(saved, host):
        return state
    return {"workspace": host, "profile": "DEFAULT", "use_pat": True}


def _applied_policy(state: dict, host: str, credential: bool) -> tuple[dict | None, str | None]:
    """The coding agent config this ug applies, read the way a launch reads it, without installing.

    The probe runs non-interactively, so it never starts a login: without the Sandbox credential the
    read is skipped, and an expired credential is reported rather than refreshed. Launch warnings go
    to stderr, which keeps this probe's stdout a single JSON object.
    """
    if not credential:
        return None, "Sandbox-provided Databricks authentication is missing."
    try:
        with contextlib.redirect_stdout(sys.stderr):
            _, receipt = applied_policy_receipt(_probe_state(state, host), allow_login=False)
    except ManagedCredentialUnavailable:
        return None, "credential expired"
    except ManagedPolicySpecIncompatible as exc:
        return None, str(exc)
    except (RuntimeError, OSError, ValueError) as exc:
        return None, f"Could not read the coding agent config: {exc}"
    return receipt, None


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
    cac, cac_error = _applied_policy(state, host, credential)
    return {
        "protocol": PROBE_PROTOCOL,
        "version": ug_version(),
        "executable": executable,
        "quiet_startup": True,
        "wrapper_saved_sessions": True,
        "async_tasks": True,
        "python_executable": sys.executable,
        "credential_available": credential,
        "configured": configured,
        "workspace": workspace,
        "profile": profile,
        "use_pat": state.get("use_pat") is True,
        "cac": cac,
        "cac_error": cac_error,
    }


def probe_json(host: str) -> str:
    return json.dumps(status(host), sort_keys=True)
