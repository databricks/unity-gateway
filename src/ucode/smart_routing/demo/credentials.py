"""Credential reuse and silent refresh only: diagnostics never initiate sign-in."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from ucode import custom_oauth, databricks

AUTH_CACHE_NOTICE = (
    "Authentication is noninteractive: no login or browser consent is started. "
    "Silent OAuth refresh may update CLI/SDK token-cache and lock files, not ug or agent settings."
)
SIGN_IN_HINT = "Credentials are unavailable or expired; run `ug claude` once to sign in."
_AUTH_ENV_LOCK = threading.RLock()


@contextmanager
def _configured_pat(state: dict):
    # The launch helper exports a PAT into the environment. Restore the precise original
    # absent/empty/set state so a read-only diagnostic cannot affect later commands.
    with _AUTH_ENV_LOCK:
        previous = os.environ.get("DATABRICKS_BEARER")
        try:
            databricks.apply_pat_environment(
                {**state, "profile": custom_oauth.state_cli_profile(state)}
            )
            yield
        finally:
            if previous is None:
                os.environ.pop("DATABRICKS_BEARER", None)
            else:
                os.environ["DATABRICKS_BEARER"] = previous


def _cached_custom_token(workspace: str, saved: dict) -> str:
    from databricks.sdk import oauth

    from ucode.ui import normalize_workspace_url

    config = custom_oauth.create_custom_oauth_config(
        saved["client_id"], saved["scopes"], saved["redirect_url"]
    )
    workspace = normalize_workspace_url(workspace)
    endpoints = oauth.get_workspace_endpoints(workspace)
    cache = oauth.TokenCache(
        host=workspace,
        oidc_endpoints=endpoints,
        client_id=config["client_id"],
        redirect_url=config["redirect_url"],
        scopes=config["scopes"],
    )
    path = Path(cache.filename)
    if not path.is_file():
        raise RuntimeError(SIGN_IN_HINT)
    with custom_oauth._custom_oauth_lock(path.parent, config["redirect_url"]):
        credentials = cache.load()
        if credentials is None:
            raise RuntimeError(SIGN_IN_HINT)
        before = json.loads(path.read_text(encoding="utf-8"))
        token = credentials.token()  # SessionCredentials only reuses/refreshes an existing grant.
        if not token.access_token:
            raise RuntimeError(SIGN_IN_HINT)
        if before != {"token": token.as_dict()}:
            cache.save(credentials)
        return token.access_token


def noninteractive_token(state: dict, workspace: str) -> str:
    try:
        with _configured_pat(state):
            config = state.get("custom_oauth")
            if isinstance(config, dict) and not custom_oauth.custom_oauth_cli_enabled(config):
                return _cached_custom_token(workspace, config)
            return databricks.fetch_databricks_token_without_reauth(
                workspace, custom_oauth.state_cli_profile(state)
            )
    except Exception as exc:
        # SDK/CLI errors can include sensitive auth details. Keep one actionable sign-in hint.
        raise RuntimeError(SIGN_IN_HINT) from exc
