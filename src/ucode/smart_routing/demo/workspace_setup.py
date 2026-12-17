"""Workspace confirmation and installed-auth reuse before diagnostic/model checks."""

from __future__ import annotations

from collections.abc import Callable

from ucode import databricks
from ucode.smart_routing.demo.credentials import (
    noninteractive_token,
    resolved_profile,
    sign_in_token,
)
from ucode.workspace import activate_state, split_workspace_key, state_workspace_key


def workspace_details(state: dict, *, harness: str = "claude") -> tuple[dict, dict]:
    from ucode.managed_config import managed_launch_workspace

    selected = state_workspace_key(state)
    target = managed_launch_workspace(selected)
    if not target:
        raise RuntimeError("No installed ug workspace. Run `ug configure` to select one.")
    host, workspace_id = split_workspace_key(target)
    effective = {**state, "workspace": host}
    if workspace_id:
        effective["workspace_id"] = workspace_id
    else:
        effective.pop("workspace_id", None)
    profile = resolved_profile(effective, target)
    if profile and not isinstance(effective.get("custom_oauth"), dict):
        effective["profile"] = profile
    config = effective.get("custom_oauth")
    if isinstance(config, dict) and not config.get("profile"):
        auth_type = "custom SDK OAuth"
    elif databricks.external_bearer_configured():
        auth_type = "environment bearer"
    elif effective.get("use_pat"):
        auth_type = "PAT"
    elif isinstance(config, dict):
        auth_type = "custom CLI OAuth"
    else:
        auth_type = "CLI OAuth"
    return effective, {
        "workspace": target,
        "profile": profile,
        "auth_type": auth_type,
        "resolution": "state.json current_workspace"
        if selected
        else "installed ug workspace policy",
        "signed_in": False,
        "fix": f"Run `ug {harness}` once to sign in.",
    }


def prepare_workspace(
    state: dict,
    *,
    harness: str = "claude",
    interactive: bool,
    yes: bool,
    confirm: Callable[[str], bool],
    announce: Callable[[str], None],
) -> tuple[dict, dict, str | None]:
    effective, info = workspace_details(state, harness=harness)
    target = info["workspace"]
    activate_state(effective)
    if interactive and not yes and not confirm(f"Check workspace {target}?"):
        info.update(
            declined=True,
            error="Workspace check cancelled.",
            fix="To switch, run `ug configure --workspace WORKSPACE_URL` with your chosen URL, then retry.",
        )
        return effective, info, None
    try:
        token = noninteractive_token(effective, target)
    except RuntimeError as error:
        if not interactive:
            info["error"] = str(error)
            return effective, info, None
        try:
            token, profile = sign_in_token(effective, target, announce=announce)
            if profile:
                if isinstance(effective.get("custom_oauth"), dict):
                    effective["custom_oauth"] = {**effective["custom_oauth"], "profile": profile}
                else:
                    effective["profile"] = profile
                info["profile"] = profile
        except (RuntimeError, OSError, ValueError, KeyError) as failure:
            info["error"] = str(failure)
            return effective, info, None
    if state_workspace_key(effective) != target:
        raise RuntimeError("Workspace changed during sign-in; refusing to run model checks.")
    info.update(signed_in=True, fix="")
    return effective, info, token
