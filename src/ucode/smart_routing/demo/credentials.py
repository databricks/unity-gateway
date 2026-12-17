"""Reuse installed launch credentials; sign-in is an explicitly interactive first step."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from contextlib import contextmanager

from ucode import custom_oauth, databricks

AUTH_CACHE_NOTICE = "Sign-in tokens and token-cache files may be refreshed; ug and agent configuration are not changed."
SIGN_IN_HINT = "Credentials are unavailable or expired; run `ug claude` once to sign in."
_AUTH_ENV_LOCK = threading.RLock()


@contextmanager
def _configured_pat(state: dict):
    # The launch helper exports a PAT into the environment. Restore the precise original
    # absent/empty/set state so a read-only diagnostic cannot affect later commands.
    with _AUTH_ENV_LOCK:
        previous = os.environ.get("DATABRICKS_BEARER")
        selector = os.environ.get(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR)
        try:
            # An ordinary installed-agent launch has no --client-id argument and clears
            # this configure-only selector; the saved profile identifies the backend.
            os.environ.pop(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, None)
            databricks.apply_pat_environment(
                {**state, "profile": custom_oauth.state_cli_profile(state)}
            )
            yield
        finally:
            if selector is None:
                os.environ.pop(custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR, None)
            else:
                os.environ[custom_oauth.CUSTOM_OAUTH_CLI_ENV_VAR] = selector
            if previous is None:
                os.environ.pop("DATABRICKS_BEARER", None)
            else:
                os.environ["DATABRICKS_BEARER"] = previous


def resolved_profile(state: dict, workspace: str) -> str | None:
    from ucode.workspace import split_workspace_key

    custom = state.get("custom_oauth")
    if isinstance(custom, dict):
        return custom.get("profile") or None
    profile = custom_oauth.state_cli_profile(state)
    if profile or databricks.external_bearer_configured():
        return profile
    host, workspace_id = split_workspace_key(workspace)
    return databricks.find_profile_name_for_workspace(host, workspace_id)


def _fetch_existing(state: dict, workspace: str) -> str:
    from ucode.workspace import split_workspace_key

    host, _workspace_id = split_workspace_key(workspace)
    config = state.get("custom_oauth")
    selected = dict(state)
    if not isinstance(config, dict):
        selected["profile"] = resolved_profile(state, workspace)
    return custom_oauth.launch_token(selected, host, allow_login=False)


def noninteractive_token(state: dict, workspace: str) -> str:
    try:
        with _configured_pat(state):
            return _fetch_existing(state, workspace)
    except Exception as exc:
        raise RuntimeError(SIGN_IN_HINT) from exc


def sign_in_token(
    state: dict, workspace: str, *, announce: Callable[[str], None] | None = None
) -> tuple[str, str | None]:
    """The normal UG launch sign-in functions, never a second OAuth implementation."""
    from ucode.workspace import split_workspace_key

    host, workspace_id = split_workspace_key(workspace)
    config = state.get("custom_oauth")

    def on_login() -> None:
        if announce is not None:
            announce(f"Signing in to {workspace}…")

    with _configured_pat(state):
        if (
            isinstance(config, dict)
            and not config.get("profile")
            and not custom_oauth.custom_oauth_cli_enabled(config)
        ):
            return custom_oauth.launch_token(
                state, host, **({"on_login": on_login} if announce is not None else {})
            ), None
        if isinstance(config, dict) and all(
            key in config for key in ("client_id", "redirect_url", "scopes")
        ):
            saved = custom_oauth.create_custom_oauth_config(
                config["client_id"], config["scopes"], config["redirect_url"]
            )
            if config.get("profile"):
                saved["profile"] = config["profile"]
            token = custom_oauth.ensure_custom_oauth_cli_token(
                host,
                saved,
                workspace_id,
                **({"on_login": on_login} if announce is not None else {}),
            )
            return token, saved.get("profile")
        profile = resolved_profile(state, workspace)
        if state.get("use_pat") and not databricks.ensure_pat_bearer(profile):
            raise RuntimeError(
                "The configured PAT is missing. Add it to the selected CLI profile or run ug configure --profile PROFILE --use-pat."
            )
        databricks.ensure_databricks_auth(
            host,
            profile,
            quiet=True,
            **({"workspace_id": workspace_id} if workspace_id else {}),
            **({"on_login": on_login} if announce is not None else {}),
        )
        profile = profile or databricks.find_profile_name_for_workspace(host, workspace_id)
        return databricks.get_databricks_token(host, profile), profile
