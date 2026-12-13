"""The prompt-time routing call the orchestrator's module hook makes.

Re-homed from the CLI wiring piece (PR #2301) so the hook that
``orchestrator.sync_hooks`` already registers can route a prompt without a
``ucode`` CLI process: the hook runs ``python -m ucode.smart_routing.orchestrator``
directly, and this module owns the token discipline and the router call that
piece made. The CLI keeps its own hook-token helper for its subagent hooks;
the two stay aligned until the CLI side retires.
"""

from __future__ import annotations

import os
import threading
import time

from ucode import custom_oauth
from ucode.constants import AGENT_CLAUDE
from ucode.databricks import ensure_pat_bearer
from ucode.state import load_full_state

# The `databricks auth token` subprocess a refresh starts with, its own timeout
# bounding that first wait; the refresh's later steps (the `auth login --help` probe,
# a re-authentication, the re-fetch) are bounded by the caller's absolute deadline
# instead, so a refresh that outlives it is abandoned rather than blowing the hook's
# own timeout.
TOKEN_REFRESH_SUBPROCESS_S = 15.0
# The UserPromptSubmit hook's registered timeout, with the same 2 s emission margin.
PROMPT_HOOK_TIMEOUT_S = 35.0
# One selection cap for both agents: a prompt route never hands the router more than
# the launch's own 20 s Claude-side selection budget, whatever the refresh left of the
# hook's deadline — a slow routes:select blocks the turn for that long and no longer.
ROUTE_SELECTION_TIMEOUT_S = 20.0


def _oauth_token_is_fresh(token: str, buffer_seconds: float = 120) -> bool:
    import base64
    import binascii
    import json

    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        expires_at = float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, TypeError, ValueError, binascii.Error, json.JSONDecodeError):
        return False
    return time.time() < expires_at - buffer_seconds


def _router_hook_token(
    host: str, profile: str | None, use_pat: bool, refresh_before: float | None = None
) -> str | None:
    # The launch-time OAUTH_TOKEN is never refreshed, so a long session must not reuse it expired.
    if use_pat and not ensure_pat_bearer(profile):
        return None
    token = os.environ.get("DATABRICKS_BEARER", "").strip()
    if token:
        return token
    oauth_token = os.environ.get("OAUTH_TOKEN", "").strip()
    if _oauth_token_is_fresh(oauth_token):
        return oauth_token
    # Refresh through the same client the launch used, including CLI-backed custom OAuth.
    state = {**load_full_state().get("workspaces", {}).get(host, {}), "profile": profile}
    if refresh_before is None:
        try:
            return custom_oauth.launch_token(state, host, force_refresh=bool(oauth_token))
        except RuntimeError:
            return None
    remaining = refresh_before - time.monotonic()
    if remaining < TOKEN_REFRESH_SUBPROCESS_S:
        # Not even the first token subprocess fits: the hook fails open to native.
        return None
    # The refresh's whole path — the token subprocess, the re-auth probe, the
    # re-fetch — runs against the caller's absolute deadline: a refresh that is still
    # running when it passes is abandoned, and its late result is never used.
    minted: list[str | None] = []

    def refresh() -> None:
        try:
            minted.append(custom_oauth.launch_token(state, host, force_refresh=bool(oauth_token)))
        except RuntimeError:
            minted.append(None)

    worker = threading.Thread(target=refresh, name="router-token-refresh", daemon=True)
    worker.start()
    worker.join(max(refresh_before - time.monotonic(), 0.0))
    if minted and time.monotonic() < refresh_before:
        return minted[0]
    return None


def prompt_route_decision(payload, agent, host, profile, use_pat, models, provider):
    """The router's pick for this prompt, or None when no pick can be made.

    Authentication and routing share one absolute deadline: the request gets only the
    budget the refresh left, and a deadline the refresh already exhausted emits the
    turn's native outcome without a request at all. The request itself never outlives
    ``ROUTE_SELECTION_TIMEOUT_S`` on either agent.
    """
    prompt = payload.get("prompt")
    deadline = time.monotonic() + PROMPT_HOOK_TIMEOUT_S - 2.0
    token = _router_hook_token(host, profile, use_pat, deadline) if host else None
    if not (host and token and isinstance(prompt, str) and prompt.strip()):
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    from ucode.smart_routing import routing, v2

    # This prompt is the human's latest message, so it is the policy layer's instruction too.
    policy_version = routing.configured_policy_version()
    latest_user_instruction = prompt if policy_version else None
    if agent == AGENT_CLAUDE:
        decision, _ = v2.request_claude_routing_decision(
            host,
            token,
            prompt,
            models,
            provider,
            policy_version=policy_version,
            latest_user_instruction=latest_user_instruction,
            timeout=min(ROUTE_SELECTION_TIMEOUT_S, remaining),
        )
        return decision
    from ucode.smart_routing.codex_routing import request_routing_decision

    decision, _ = request_routing_decision(
        host,
        token,
        prompt,
        models,
        **({"provider": provider} if provider else {}),
        policy_version=policy_version,
        latest_user_instruction=latest_user_instruction,
        timeout=min(ROUTE_SELECTION_TIMEOUT_S, remaining),
    )
    return decision
