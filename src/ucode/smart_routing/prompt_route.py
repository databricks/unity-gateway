"""The prompt-time routing call the orchestrator's module hook makes.

The hook ``orchestrator.sync_hooks`` registers runs this module's parent
(``python -m ucode.smart_routing.orchestrator``) directly, so this module owns
its token discipline and its router call; CLI subagent hooks reuse its public
token helper. Run with ``--refresh-token``
it is the hook's refresh child: it prints one JSON line (``{"token": ...}`` or
null) and nothing else, so an abandoned refresh dies with its process group.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import redirect_stdout, suppress

from ucode import custom_oauth, tls
from ucode.constants import AGENT_CLAUDE, AGENT_CODEX
from ucode.databricks import ensure_pat_bearer
from ucode.os_compatibility import subprocess_cross_os
from ucode.smart_routing.attachment_context import ROUTE_REQUEST_RESERVE_S
from ucode.smart_routing.deadline import run_with_deadline
from ucode.state import load_full_state
from ucode.workspace import pin, workspace_id_args
from ucode.workspace_key import workspace_key

# The `databricks auth token` subprocess a refresh starts with, its own timeout
# bounding that first wait; the refresh's later steps (the `auth login --help` probe,
# a re-authentication, the re-fetch) are bounded by the caller's absolute deadline
# instead, so a refresh that outlives it is abandoned rather than blowing the hook's
# own timeout.
TOKEN_REFRESH_SUBPROCESS_S = 15.0
# The UserPromptSubmit hook's registered timeout, with the same 2 s emission margin.
PROMPT_HOOK_TIMEOUT_S = 35.0
# The selection cap for Codex prompt routes (Claude's shorter budget below applies on
# top of it): a route never hands the router more than the launch's own 20 s selection
# budget, whatever the refresh left of the hook's deadline.
ROUTE_SELECTION_TIMEOUT_S = 20.0
# Claude prompt routing shares this budget across auth, attachments, and selection;
# the PTY hook (cli.claude_router_hook_cmd) waits on the same value, and print mode
# (v2._route_print_mode_prompt) measures its own fresh deadline from this constant.
CLAUDE_PROMPT_ROUTE_BUDGET_S = 10.0
# The grace a killed refresh child gets between terminate and kill.
REFRESH_KILL_GRACE_S = 2.0
# The hook process is registered with PROMPT_HOOK_TIMEOUT_S from its launch, and the
# caller measures that start (``orchestrator.main`` captures it before anything else
# and passes it in). The emission margin keeps the output inside the registration,
# and the kill reserve leaves room to terminate an abandoned refresh after the routing
# deadline, so the whole route — startup, token, router call, kill — stays strictly
# under the registered timeout.
EMISSION_MARGIN_S = 2.0
KILL_RESERVE_S = 2 * REFRESH_KILL_GRACE_S + 1.0


def refresh_deadline(deadline: float) -> float:
    """When a refresh under the routing ``deadline`` must end.

    The full kill reserve stays even for a short budget: a refresh that cannot finish its
    terminate-then-kill sequence before the hook exits is never started, so it cannot be
    orphaned.
    """
    return deadline - KILL_RESERVE_S


# The reply is written and the hook exits before the native cutoff, so the hook's own cutoff
# is this much earlier.
CUTOFF_EMISSION_MARGIN_S = 0.5


def hook_budget_s(payload: dict, default_s: float) -> float:
    """The routing budget a spawn hook may use, from the mod's remaining time and its cutoff."""
    budget = default_s
    remaining_ms = payload.get("_routing_timeout_ms")
    if isinstance(remaining_ms, (int, float)) and not isinstance(remaining_ms, bool):
        budget = min(budget, mod_spawn_budget_s(remaining_ms))
    # The native caller's absolute cutoff: a pick that would land after it is never requested,
    # however long interpreter startup took.
    cutoff_ms = payload.get("_routing_cutoff_epoch_ms")
    if isinstance(cutoff_ms, (int, float)) and not isinstance(cutoff_ms, bool):
        budget = min(budget, max(0.0, cutoff_ms / 1000 - time.time() - CUTOFF_EMISSION_MARGIN_S))
    return budget


def mod_spawn_budget_s(remaining_ms: float) -> float:
    """The spawn budget left once the mod's process limit keeps the hook's emission margin."""
    return max(0.0, remaining_ms / 1000 - EMISSION_MARGIN_S)


def _routing_deadline(started_at: float) -> float:
    """The absolute deadline for every routing step, measured from the hook's start."""
    return started_at + PROMPT_HOOK_TIMEOUT_S - EMISSION_MARGIN_S - KILL_RESERVE_S


# A new session gives the refresh child its own process group, so the whole
# group — the child plus any `databricks auth` process it started — can be killed
# at the deadline instead of outliving the hook. POSIX only; elsewhere the child
# itself is terminated.
_PROCESS_GROUPS = hasattr(os, "setsid") and hasattr(os, "killpg")


def _oauth_token_is_fresh(token: str, buffer_seconds: float = 120) -> bool:
    import base64
    import binascii

    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        expires_at = float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except (IndexError, KeyError, TypeError, ValueError, binascii.Error, json.JSONDecodeError):
        return False
    return time.time() < expires_at - buffer_seconds


def _refresh_token_child_argv(host: str, profile: str | None, *, force_refresh: bool) -> list[str]:
    """The refresh child's command: this module run with ``--refresh-token``.

    ``-P`` keeps a ``ucode`` package in the project's working directory from
    shadowing the installed one, the same isolation the poll hooks use.
    """
    argv = [
        sys.executable,
        "-P",
        "-m",
        "ucode.smart_routing.prompt_route",
        "--refresh-token",
        "--host",
        host,
        # The parent hook is pinned to the launch's workspace; this child is a fresh
        # process, so it carries the same selector args and re-pins itself below.
        *workspace_id_args(host),
    ]
    if profile:
        argv += ["--profile", profile]
    if force_refresh:
        argv.append("--force-refresh")
    return argv


def _kill_refresh_child(proc) -> None:
    """Terminate the refresh child and, on POSIX, its whole process group.

    The group is the point: a refresh may itself have started a ``databricks auth``
    re-auth, and an abandoned refresh must not leave that running on every prompt.
    """
    if _PROCESS_GROUPS:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
    else:
        with suppress(OSError):
            proc.terminate()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=REFRESH_KILL_GRACE_S)
        return
    if _PROCESS_GROUPS:
        with suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    else:
        with suppress(OSError):
            proc.kill()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=REFRESH_KILL_GRACE_S)


def _refresh_token_child(
    host: str, profile: str | None, *, force_refresh: bool, deadline: float
) -> str | None:
    """Run the refresh in a child process and kill its group at ``deadline``.

    The refresh's whole path — the token subprocess, the re-auth probe, the
    re-fetch — runs against the caller's absolute deadline: a refresh that is
    still running when it passes is killed with its process group, and its late
    result is never used.
    """
    argv = _refresh_token_child_argv(host, profile, force_refresh=force_refresh)
    group = {"start_new_session": True} if _PROCESS_GROUPS else {}
    try:
        proc = subprocess_cross_os.popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            **group,
        )
    except OSError:
        return None
    try:
        out, _err = proc.communicate(timeout=max(deadline - time.monotonic(), 0.0))
    except subprocess.TimeoutExpired:
        _kill_refresh_child(proc)
        return None
    if proc.returncode != 0:
        return None
    try:
        minted = json.loads(out or "")
    except ValueError:
        return None
    if not isinstance(minted, dict):
        return None
    token = minted.get("token")
    return token if isinstance(token, str) and token else None


def router_hook_token(
    host: str,
    profile: str | None,
    use_pat: bool,
    refresh_before: float | None = None,
    *,
    allow_short_refresh: bool = False,
):
    """The routing call's token, or None when no token can be had in time.

    The launch-time OAUTH_TOKEN is never refreshed, so a long session must not
    reuse it expired. By default a refresh starts only when its first token subprocess
    fits; a short hook budget may instead start it with a hard child deadline.
    """
    if use_pat and not ensure_pat_bearer(profile):
        return None
    token = os.environ.get("DATABRICKS_BEARER", "").strip()
    if token:
        return token
    oauth_token = os.environ.get("OAUTH_TOKEN", "").strip()
    if _oauth_token_is_fresh(oauth_token):
        return oauth_token
    if refresh_before is None:
        state = {**load_full_state().get("workspaces", {}).get(host, {}), "profile": profile}
        try:
            return custom_oauth.launch_token(state, host, force_refresh=bool(oauth_token))
        except RuntimeError:
            return None
    remaining = refresh_before - time.monotonic()
    if remaining <= 0 or (not allow_short_refresh and remaining < TOKEN_REFRESH_SUBPROCESS_S):
        # Not even the first token subprocess fits: the hook fails open to native.
        return None
    # Refresh through the same client the launch used, including CLI-backed custom OAuth.
    return _refresh_token_child(
        host, profile, force_refresh=bool(oauth_token), deadline=refresh_before
    )


def prompt_route_decision(
    payload,
    agent,
    host,
    profile,
    use_pat,
    models,
    provider,
    started_at=None,
    *,
    route_decision_provider=None,
):
    """Bound the Claude prompt route even if a dependency ignores its timeout."""
    start = started_at if started_at is not None else time.monotonic()
    deadline = _routing_deadline(start)
    if agent != AGENT_CLAUDE:
        return _prompt_route_decision(
            payload,
            agent,
            host,
            profile,
            use_pat,
            models,
            provider,
            deadline,
            route_decision_provider=route_decision_provider,
        )
    deadline = min(deadline, start + CLAUDE_PROMPT_ROUTE_BUDGET_S)
    return run_with_deadline(
        lambda: _prompt_route_decision(
            payload,
            agent,
            host,
            profile,
            use_pat,
            models,
            provider,
            deadline,
            route_decision_provider=route_decision_provider,
        ),
        deadline,
        message="Claude prompt routing timed out at its deadline",
    )


def _prompt_route_decision(
    payload,
    agent,
    host,
    profile,
    use_pat,
    models,
    provider,
    deadline,
    *,
    route_decision_provider=None,
):
    """Resolve a decision before the supplied absolute deadline."""
    prompt = payload.get("prompt")
    if agent == AGENT_CODEX and route_decision_provider is not None:
        token = None
    elif agent == AGENT_CLAUDE:
        token = (
            router_hook_token(
                host, profile, use_pat, refresh_deadline(deadline), allow_short_refresh=True
            )
            if host
            else None
        )
    else:
        token = router_hook_token(host, profile, use_pat, deadline) if host else None
    if not (
        host
        and (token or (agent == AGENT_CODEX and route_decision_provider is not None))
        and isinstance(prompt, str)
        and prompt.strip()
    ):
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    from ucode.smart_routing import routing, v2
    from ucode.smart_routing.attachment_context import routing_payload

    # This prompt is the human's latest message, so it is the policy layer's instruction too.
    policy_version = routing.configured_policy_version()
    latest_user_instruction = prompt if policy_version else None
    # The first prompt's own session resolves its attachments; there is no
    # parent session to inherit items from.
    # The optional resolver never takes the time routes:select needs, so a slow one
    # costs only the payload, never the routing decision.
    attachments = routing_payload(
        prompt,
        payload.get("session_id"),
        agent=agent,
        budget=remaining - ROUTE_REQUEST_RESERVE_S,
    )
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    if agent == AGENT_CLAUDE:
        if not isinstance(token, str):
            return None
        decision, _ = v2.request_claude_routing_decision(
            host,
            token,
            prompt,
            models,
            provider,
            policy_version=policy_version,
            latest_user_instruction=latest_user_instruction,
            attachment_context=attachments,
            timeout=min(ROUTE_SELECTION_TIMEOUT_S, remaining),
        )
        return decision if time.monotonic() < deadline else None
    if route_decision_provider is not None:
        decision, _reason = route_decision_provider(
            prompt,
            models,
            attachment_context=attachments,
        )
        return decision if time.monotonic() < deadline else None
    if not isinstance(token, str):
        return None
    from ucode.smart_routing.codex_routing import request_routing_decision

    decision, _ = request_routing_decision(
        host,
        token,
        prompt,
        models,
        **({"provider": provider} if provider else {}),
        policy_version=policy_version,
        latest_user_instruction=latest_user_instruction,
        attachment_context=attachments,
        timeout=min(ROUTE_SELECTION_TIMEOUT_S, remaining),
    )
    return decision


def main() -> None:
    """The refresh child's entry: mint the token and print it as one JSON line.

    A failed refresh prints null rather than failing, so the parent fails open
    to the turn's native outcome instead of a broken hook.
    """
    tls.apply()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh-token", action="store_true")
    parser.add_argument("--host", required=True)
    parser.add_argument("--workspace-id")
    parser.add_argument("--profile")
    parser.add_argument("--force-refresh", action="store_true")
    args = parser.parse_args()
    if not args.refresh_token:
        return
    if args.workspace_id:
        # Re-activate the launch's workspace before any state load can move the
        # selection, the same way the parent hook pins itself.
        pin(args.host, args.workspace_id)
    # The state key carries the workspace id on a multi-workspace host, so the
    # refresh finds the launch's own custom-OAuth client there.
    state = {
        **load_full_state()
        .get("workspaces", {})
        .get(workspace_key(args.host, args.workspace_id), {}),
        "profile": args.profile,
    }
    try:
        # The login path may talk; its stdout would break the parent's single JSON
        # line, so it goes to stderr — which the parent drops entirely.
        with redirect_stdout(sys.stderr):
            token = custom_oauth.launch_token(state, args.host, force_refresh=args.force_refresh)
    except RuntimeError:
        token = None
    print(json.dumps({"token": token}))


if __name__ == "__main__":
    main()
