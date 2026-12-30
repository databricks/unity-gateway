"""Resolve external smart-routing versions into backward-compatible feature flags."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, KeysView, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar

from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    CLAUDE_SUMMARIES_FLAG,
    CLAUDE_SUMMARIES_ORIGINAL,
    ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR,
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
    ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR,
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    ROUTER_POLICIES_VERSION_ENV_VAR,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTING_CONFIG_KEYS,
    TRUE_ENV_VALUES,
)
from ucode.constants import SMART_ROUTING_ENV_KEYS as SMART_ROUTING_ENV_KEYS

# Customer preset: route the first prompt and subagents, without orchestration.
FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0 = "first_prompt_and_subagent_no_orch_v0"

# Route only subagents, with V2 disabled and no orchestration.
SUBAGENT_ONLY_V0 = "subagent_only_v0"

# Route only subagents, with both V2 and subagent-only flags enabled; no orchestration.
SUBAGENT_ONLY_V1 = "subagent_only_v1"
# subagent_only_v1 plus the revision capabilities (see _ROUTED_EFFORT_REVISIONS).
SUBAGENT_ONLY_V2 = "subagent_only_v2"

# Route only subagents and inject the Smart Router Orchestrator workflow.
SUBAGENT_ORCH_V0 = "subagent_orch_v0"

# Route only subagents with V2, subagent-only, and orchestration all enabled.
SUBAGENT_ORCH_V1 = "subagent_orch_v1"
# subagent_orch_v1 plus the revision capabilities (see _ROUTED_EFFORT_REVISIONS).
SUBAGENT_ORCH_V3 = "subagent_orch_v3"

# subagent_orch_v0 with the router-policies-v1 policy layer attached to
# routes:select. ENABLE_SMART_ROUTING stays off, so only subagent selects carry
# the policy.
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1 = "subagent_orch_v0_router_policies_v1"
# subagent_orch_v0_router_policies_v1 plus the revision capabilities.
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2 = "subagent_orch_v0_router_policies_v2"
# The default enabled version.
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3 = "subagent_orch_v0_router_policies_v3"
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0 = (
    "subagent_orch_v0_router_policies_v3_compact_root_v0"
)
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1 = (
    "subagent_orch_v0_router_policies_v3_compact_root_v1"
)
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_CODEX_V0 = (
    "subagent_orch_v0_router_policies_v3_compact_codex_v0"
)
# subagent_orch_v0_router_policies_v2 plus failure denial for Claude spawns; routing is v2's, unchanged.
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED = "subagent_orch_v0_router_policies_v2_fail_closed"
# subagent_orch_v0_router_policies_v1 plus routed effort.
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0 = (
    "subagent_orch_v0_router_policies_v1_routed_effort_v0"
)

# The blind variant of subagent_orch_v0_router_policies_v1, hiding subagent model
# details in the main TUI.
SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1 = (
    "subagent_orch_v0_blind_subagent_model_router_policies_v1"
)

# first_prompt_and_subagent_orch_v0 with the router-policies-v1 policy layer, so
# first-prompt and subagent selects both carry the policy.
FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1 = (
    "first_prompt_and_subagent_orch_v0_router_policies_v1"
)

# Kept as an alias of subagent_orch_v1: the Codex orchestration runtime relay this
# preset selected was removed, so both agents get the V1 behavior.
SUBAGENT_ORCH_V2 = "subagent_orch_v2"

# Route only subagents with orchestration, hiding subagent model details in the main TUI.
SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL = "subagent_orch_v0_blind_subagent_model"
# subagent_orch_v0_blind_subagent_model plus the revision capabilities.
SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL = "subagent_orch_v1_blind_subagent_model"

# Preserve subagent_orch_v0 for Claude, with Codex routing and orchestration disabled.
SUBAGENT_ORCH_V0_CLAUDE_ONLY = "subagent_orch_v0_claude_only"

# Preserve subagent_orch_v0_blind_subagent_model for Claude, with all Codex routing flags disabled.
SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY = (
    "subagent_orch_v0_blind_subagent_model_claude_only"
)

# Historical selector for blinded subagent orchestration.
SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL = "subagent_orch_savings_v0_blind_subagent_model"

# The original savings revision with the
# router-policies-v1 policy layer attached to routes:select, so the server
# honors a model the user requests in their latest message. Routed effort
# follows the revision gate (see _ROUTED_EFFORT_REVISIONS), which leaves this
# revision out; the per-prompt route still follows its preset key, and
# attachment context stays off because the revision is not in
# _ATTACHMENT_CONTEXT_REVISIONS.
SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL = "subagent_orch_savings_v1_blind_subagent_model"
# Savings v2 turns on the routed-effort and prompt-route preset keys; attachment
# context stays off because the revision is not in _ATTACHMENT_CONTEXT_REVISIONS.
SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL = "subagent_orch_savings_v2_blind_subagent_model"

SUBAGENT_AUTO_V0_CLAUDE_ONLY = "subagent_auto_v0_claude_only"
SUBAGENT_AUTO_V0 = "subagent_auto_v0"
SUBAGENT_AUTO_SAVINGS_V0 = "subagent_auto_savings_v0"
SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY = "subagent_auto_savings_v0_claude_only"

CODEX_AUTO_VERSIONS = (SUBAGENT_AUTO_V0, SUBAGENT_AUTO_SAVINGS_V0)

# Route the first prompt and subagents with orchestration.
FIRST_PROMPT_AND_SUBAGENT_ORCH_V0 = "first_prompt_and_subagent_orch_v0"
# first_prompt_and_subagent_orch_v0 plus the revision capabilities.
FIRST_PROMPT_AND_SUBAGENT_ORCH_V1 = "first_prompt_and_subagent_orch_v1"
# first_prompt_and_subagent_orch_v0 plus routed effort.
FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0 = (
    "first_prompt_and_subagent_orch_v0_routed_effort_v0"
)

# Preserve first_prompt_and_subagent_orch_v0 for Claude, with all Codex routing flags disabled.
FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY = "first_prompt_and_subagent_orch_v0_claude_only"

# Selected by --enable-smart-routing and managed smart routing when no known version is set.
DEFAULT_ENABLED_VERSION = SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3

_RESTORE_KEYS = (*SMART_ROUTING_CONFIG_KEYS, SMART_ROUTER_CONFIG_VERSION_ENV_VAR)
# Savings v0 plus routed effort (_v0), and plus the prompt route as well (_v1).
SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0 = (
    "subagent_orch_savings_v0_blind_subagent_model_routed_effort_v0"
)
SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1 = (
    "subagent_orch_savings_v0_blind_subagent_model_routed_effort_v1"
)
# The one internal gate: the revisions whose routing selects accept an effort
# level — the explicit routed-effort opt-ins and their full-capability
# successors. A reader consults the session's selected revision name (the
# launch's session record, the not-yet-consumed selector, or the launch's
# scoped context). A launch that selected no revision — an unknown selector is
# a no-op — keeps the legacy effort fallback: the effort flag applies only
# while the launch's routing is on.
_ROUTED_EFFORT_REVISIONS = frozenset(
    {
        SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0,
        SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0,
        FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0,
        SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL,
        SUBAGENT_ORCH_V3,
        SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL,
        SUBAGENT_ONLY_V2,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_CODEX_V0,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED,
        FIRST_PROMPT_AND_SUBAGENT_ORCH_V1,
    }
)


_PROGRESS_SUMMARY_REVISIONS = frozenset({SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1})


def progress_summary_revision_enabled(revision: str) -> bool:
    return revision in _PROGRESS_SUMMARY_REVISIONS


def _revision_feature_enabled(
    revision: str,
    env: Mapping[str, str],
    flag: str,
    capable_revisions: frozenset[str],
    legacy_enabled: Callable[[str], bool],
) -> bool:
    exported = env.get(flag, "").strip().lower()
    if exported and exported not in TRUE_ENV_VALUES:
        return False
    if revision in capable_revisions:
        return True
    if revision in _VERSIONS:
        return False
    return legacy_enabled(exported)


def routed_effort_accepted(revision: str, env: Mapping[str, str]) -> bool:
    """Whether a routing select accepts an effort level.

    A session's explicit off beats a capable revision: overrides apply after
    the version resolution. A revision that accepts routed effort decides over
    every other known revision; a launch that selected none — an unknown
    selector is a no-op — keeps the legacy answer: the effort flag, and only
    while the launch's routing is already on.
    """
    return _revision_feature_enabled(
        revision,
        env,
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR,
        _ROUTED_EFFORT_REVISIONS,
        lambda exported: (
            "1" in (env.get(ENABLE_SMART_ROUTING_ENV_VAR), env.get(ENABLE_SUBAGENT_ROUTING_ENV_VAR))
            and exported in TRUE_ENV_VALUES
        ),
    )


# Revisions allowed to carry attachment context; savings v2 is excluded.
_ATTACHMENT_CONTEXT_REVISIONS = frozenset(
    {
        SUBAGENT_ORCH_V3,
        SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_CODEX_V0,
        SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED,
        FIRST_PROMPT_AND_SUBAGENT_ORCH_V1,
        SUBAGENT_ONLY_V2,
    }
)


def spawn_failure_denial_enabled(revision: str) -> bool:
    """Whether this revision denies Claude spawns after routing fails."""
    return revision == SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED


def known_revisions() -> KeysView[str]:
    """The registered version selectors."""
    return _VERSIONS.keys()


def known_revision(revision: object) -> bool:
    """Whether ``revision`` names a registered version."""
    return isinstance(revision, str) and revision in known_revisions()


def attachment_context_accepted(revision: str, env: Mapping[str, str]) -> bool:
    """Whether a routing select may carry the attachment-context payload.

    A known revision decides alone; a launch that selected none keeps the
    legacy opt-in, the flag set to a true value while routing is already on.
    """
    if revision in _VERSIONS:
        return revision in _ATTACHMENT_CONTEXT_REVISIONS
    exported = env.get(ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR, "").strip().lower()
    routing_on = "1" in (
        env.get(ENABLE_SMART_ROUTING_ENV_VAR),
        env.get(ENABLE_SUBAGENT_ROUTING_ENV_VAR),
    )
    return exported in TRUE_ENV_VALUES and routing_on


# A version token is at least two characters so a stray flag value ("0"/"1")
# from the wholesale clears cannot pass as a policy name.
_POLICY_VERSION_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,}")

_BASE_VERSIONS = {
    FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ONLY_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ONLY_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ORCH_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0],
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
}
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
}
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
}
_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0] = {
    **_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}
_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1] = {
    **_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}

# Agent-specific opt-out for versions that route only the other agent.
_ROUTING_OFF = {
    ENABLE_SMART_ROUTING_ENV_VAR: "0",
    ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "0",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
    ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR: "0",
    ROUTER_POLICIES_VERSION_ENV_VAR: "",
}

# The routed effort ships as a revision of the default enabled version: existing
# presets keep their behavior, and the revision is the supported opt-in.
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
}

# The routed-effort revision with the orchestrator's per-prompt route on: every
# routed prompt gets its own routes:select decision between delegating the turn
# and running it natively, where every earlier preset leaves the prompt unrouted.
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0],
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}


_AUTO_V0 = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0],
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "1",
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
}

_BASE_VERSIONS[SUBAGENT_ORCH_V3] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_BASE_VERSIONS[SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_BASE_VERSIONS[SUBAGENT_ONLY_V2] = {
    **_BASE_VERSIONS[SUBAGENT_ONLY_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "0",
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
# Preserve the established default selector.
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2],
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3],
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0],
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_CODEX_V0] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3],
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2],
}
_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V1] = {
    **_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL],
    ENABLE_SMART_ROUTING_EFFORT_ENV_VAR: "1",
    ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR: "1",
}

# Agents share the base preset unless explicitly changed; comment any intentional difference.
_VERSIONS = {
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[
            SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0
        ],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0],
    },
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[
            SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1
        ],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1],
    },
    FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0],
        AGENT_CODEX: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0],
    },
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
        AGENT_CODEX: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    },
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0],
        AGENT_CODEX: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0],
    },
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V1],
        AGENT_CODEX: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V1],
    },
    SUBAGENT_ONLY_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ONLY_V0],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ONLY_V0],
    },
    SUBAGENT_ONLY_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ONLY_V1],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ONLY_V1],
    },
    SUBAGENT_ONLY_V2: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ONLY_V2],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ONLY_V2],
    },
    SUBAGENT_ORCH_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0],
    },
    SUBAGENT_ORCH_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V1],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V1],
    },
    SUBAGENT_ORCH_V3: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V3],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V3],
    },
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL],
    },
    SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL],
    },
    SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL],
    },
    SUBAGENT_ORCH_V2: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V1],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V1],
    },
    SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
    },
    SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL],
    },
    # Codex opts out of routing and orchestration; Claude keeps subagent_orch_v0.
    SUBAGENT_ORCH_V0_CLAUDE_ONLY: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0],
        AGENT_CODEX: _ROUTING_OFF,
    },
    # Codex opts out of routing and orchestration; Claude keeps the blind orch v0 preset.
    SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_CLAUDE_ONLY: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
        AGENT_CODEX: _ROUTING_OFF,
    },
    SUBAGENT_AUTO_V0: {
        AGENT_CLAUDE: _AUTO_V0,
        AGENT_CODEX: _AUTO_V0,
    },
    SUBAGENT_AUTO_V0_CLAUDE_ONLY: {
        AGENT_CLAUDE: _AUTO_V0,
        AGENT_CODEX: _ROUTING_OFF,
    },
    SUBAGENT_AUTO_SAVINGS_V0: {
        AGENT_CLAUDE: _AUTO_V0,
        AGENT_CODEX: _AUTO_V0,
    },
    SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY: {
        AGENT_CLAUDE: _AUTO_V0,
        AGENT_CODEX: _ROUTING_OFF,
    },
    # Codex opts out of routing and orchestration; Claude keeps first_prompt_and_subagent_orch_v0.
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY: {
        AGENT_CLAUDE: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
        AGENT_CODEX: _ROUTING_OFF,
    },
    # Both agents keep subagent_orch_v0's flags and attach the policy layer.
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
    },
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0],
    },
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2],
    },
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3],
    },
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V0],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3],
    },
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_ROOT_V1],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3],
    },
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_CODEX_V0: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V3_COMPACT_CODEX_V0],
    },
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2_FAIL_CLOSED],
    },
    # Both agents keep the blind orch v0 preset and attach the policy layer.
    SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1],
        AGENT_CODEX: _BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1],
    },
    # Both agents keep first_prompt_and_subagent_orch_v0 and attach the policy layer.
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1: {
        AGENT_CLAUDE: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
        AGENT_CODEX: _BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1],
    },
}


def _validate_versions(versions: Mapping[str, Mapping[str, Mapping[str, str]]]) -> None:
    """Require both agents and a complete, explicit flag set for each."""
    expected_agents = {AGENT_CLAUDE, AGENT_CODEX}
    expected = set(SMART_ROUTING_CONFIG_KEYS)
    for version, agents in versions.items():
        if agents.keys() != expected_agents:
            raise ValueError(
                f"Invalid smart-routing version {version!r}: "
                f"expected agents {sorted(expected_agents)}, got {sorted(agents)}."
            )
        for agent, values in agents.items():
            missing = expected - values.keys()
            unexpected = values.keys() - expected
            if missing or unexpected:
                raise ValueError(
                    f"Invalid smart-routing version {version!r} for {agent!r}: "
                    f"missing env vars {sorted(missing)}; unexpected env vars {sorted(unexpected)}."
                )
            for key, value in values.items():
                if key == ROUTER_POLICIES_VERSION_ENV_VAR:
                    # The policy layer carries a version string, not a 0/1 flag.
                    # The value passes through so new server-side policy versions
                    # need no client change; this format check catches paste and
                    # typo bugs (including flag-like single characters) at import
                    # time instead of as a 400.
                    if value and not _POLICY_VERSION_RE.fullmatch(value):
                        raise ValueError(
                            f"Invalid smart-routing version {version!r} for {agent!r}: "
                            f"{key} must be blank or a version token, got {value!r}."
                        )
                    continue
                if value not in ("0", "1"):
                    raise ValueError(
                        f"Invalid smart-routing version {version!r} for {agent!r}: "
                        f"{key} must be '0' or '1', got {value!r}."
                    )


_validate_versions(_VERSIONS)

# The revisions whose selection routes each prompt at prompt time, derived
# from the version table per agent — every revision whose preset for that
# agent sets the prompt-route flag — so a new revision cannot drift out of
# the set for either agent. A reader consults the session's selected revision
# name (the launch's session record, the not-yet-consumed selector, or the
# launch's scoped context).
_PROMPT_ROUTE_REVISIONS = {
    agent: frozenset(
        name
        for name, per_agent in _VERSIONS.items()
        if per_agent.get(agent, {}).get(ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR) == "1"
    )
    for agent in {agent for per_agent in _VERSIONS.values() for agent in per_agent}
}


def prompt_route_selected(agent: str, revision: str, env: Mapping[str, str]) -> bool:
    """Whether the session's selected revision routes each of its prompts.

    A session's explicit off beats a capable revision — overrides apply after
    the version resolution — so the launch gate, which still requires the
    flag on, and the hook agree. A revision carrying the per-prompt route for
    this agent decides over every other known revision; a launch that selected
    none — an unknown selector is a no-op — keeps the legacy answer: the
    prompt-route flag, exactly "1", as the launch gate reads it.
    """
    return _revision_feature_enabled(
        revision,
        env,
        ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR,
        _PROMPT_ROUTE_REVISIONS.get(agent, frozenset()),
        lambda _exported: env.get(ENABLE_SMART_ROUTER_PROMPT_ROUTE_ENV_VAR) == "1",
    )


_selected_version: ContextVar[str] = ContextVar("smart_router_config_version", default="")


def scoped_version() -> str:
    """The launch's scoped selection alone, never the process environment."""
    return _selected_version.get()


def selected_version(env: Mapping[str, str] | None = None) -> str:
    """Read a selector or the current launch's already-consumed selector."""
    source = os.environ if env is None else env
    if env is not None or SMART_ROUTER_CONFIG_VERSION_ENV_VAR in source:
        return source.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
    return scoped_version()


@contextmanager
def version_scope() -> Iterator[None]:
    """Retain version identity for this call without reapplying its routing flags."""
    token = _selected_version.set(selected_version())
    try:
        yield
    finally:
        _selected_version.reset(token)


def auto_mode_enabled(env: Mapping[str, str] | None = None) -> bool:
    """Whether this launch selected an Auto configuration version."""
    return selected_version(env) in (
        *CODEX_AUTO_VERSIONS,
        SUBAGENT_AUTO_V0_CLAUDE_ONLY,
        SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY,
    )


def subagent_model_visible(env: Mapping[str, str]) -> bool:
    """Whether a resolved environment shows subagent model details in the main TUI."""
    return env.get(ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR) != "0"


ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR = ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR


def attachment_context_opted_out(env: Mapping[str, str] | None = None) -> bool:
    """Whether the inherited attachment flag opts this process out of the resolver."""
    source = os.environ if env is None else env
    exported = source.get(ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR, "").strip().lower()
    # Fail closed: any set value other than a true one opts out.
    return bool(exported) and exported not in TRUE_ENV_VALUES


def attachment_context_opt_out_kept(saved: bool, env: Mapping[str, str] | None = None) -> bool:
    """The opt-out a reconfigure keeps: an off flag, or a saved one a true flag has not cleared.

    An unset flag keeps the saved opt-out, so a reconfigure from a shell without
    the flag cannot start sending prompts to the resolver again.
    """
    source = os.environ if env is None else env
    exported = source.get(ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR, "").strip().lower()
    return attachment_context_opted_out(source) or (saved and exported not in TRUE_ENV_VALUES)


def warn_retired_attachment_flag(env: Mapping[str, str] | None = None) -> None:
    """Explain the retired attachment flag once per notice, without writing hook stdout."""
    from ucode.config_io import record_warn_once_marker, warn_once_marker_shown
    from ucode.ui import print_warning_err

    source = os.environ if env is None else env
    exported = source.get(ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR, "").strip()
    if not exported:
        return
    opted_out = attachment_context_opted_out(source)
    marker = "attachment-context-opt-out" if opted_out else "retired-attachment-context"
    if warn_once_marker_shown(marker):
        return
    record_warn_once_marker(marker)
    if opted_out:
        from ucode.smart_routing.attachment_context import resolver_path

        where = resolver_path() or "the resolver file"
        notice = (
            f"{ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR}={exported} still opts this process out "
            f"of the attachment-context resolver, but the flag is retired: remove {where} "
            "or select a revision without attachment context for a durable opt-out."
        )
    else:
        notice = (
            f"{ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR} is retired: attachment context follows the "
            "selected revision, and the flag only applies when no revision is selected."
        )
    print_warning_err(notice)


def resolve_environment(env: Mapping[str, str] | None = None, *, agent: str) -> dict[str, str]:
    """Expand a version before applying any launch or session-specific overrides."""
    resolved = dict(os.environ if env is None else env)
    version = resolved.pop(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
    resolved.update(_VERSIONS.get(version, {}).get(agent, {}))
    return resolved


def first_prompt_routing_enabled(
    env: MutableMapping[str, str] | None = None, *, agent: str
) -> bool:
    """Whether the first prompt is routed. Subagent-only wins over the full V2 flag."""
    source = resolve_environment(env, agent=agent)
    return (
        source.get(ENABLE_SMART_ROUTING_ENV_VAR) == "1"
        and source.get(ENABLE_SUBAGENT_ROUTING_ENV_VAR) != "1"
    )


def apply_config(
    env: MutableMapping[str, str] | None = None, *, agent: str
) -> dict[str, str | None]:
    """Consume the launch selector, returning the values needed to restore its input."""
    target = os.environ if env is None else env
    if agent in (AGENT_CLAUDE, AGENT_CODEX):
        warn_retired_attachment_flag(target)
    version = target.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
    preset = _VERSIONS.get(version, {}).get(agent)
    inherited: dict[str, str | None] = {}
    if agent != AGENT_CLAUDE and CLAUDE_SUMMARIES_ORIGINAL in target:
        from ucode.launcher import clear_inherited_summary_setting

        inherited = clear_inherited_summary_setting(target)
    if preset is None:
        # Only a preset may set the policy; drop a shell export unless this
        # launch already consumed one (the wholesale clears' "0" stays).
        # Unknown selectors never apply a preset; non-Claude launch cleanup is independent.
        # Only an absent selector drops the policy. The consumed-version check applies to
        # the launch's own env —
        # a caller-owned dict carries no version scope.
        launch_consumed_preset = target is os.environ and version_chosen()
        if not version and not launch_consumed_preset:
            value = target.get(ROUTER_POLICIES_VERSION_ENV_VAR, "")
            if value not in ("", "0"):
                target.pop(ROUTER_POLICIES_VERSION_ENV_VAR, None)
                inherited[ROUTER_POLICIES_VERSION_ENV_VAR] = value
        return inherited
    previous = {key: target.get(key) for key in _RESTORE_KEYS}
    if inherited:
        previous.update(inherited)
    if agent == AGENT_CLAUDE and progress_summary_revision_enabled(version):
        previous.update(
            {key: target.get(key) for key in (CLAUDE_SUMMARIES_FLAG, CLAUDE_SUMMARIES_ORIGINAL)}
        )
        original = target.get(CLAUDE_SUMMARIES_FLAG)
        if original != "1":
            target[CLAUDE_SUMMARIES_ORIGINAL] = json.dumps(original)
        target[CLAUDE_SUMMARIES_FLAG] = "1"
    target.update(preset)
    if preset[ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR] == "0":
        target.pop(ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR, None)
    target.pop(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, None)
    return previous


def known_version(env: Mapping[str, str] | None = None) -> bool:
    """Whether the launch selector names a version, which then decides the launch's routing."""
    source = os.environ if env is None else env
    return source.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip() in _VERSIONS


def enabled_version_routes(env: Mapping[str, str] | None = None, *, agent: str) -> bool:
    """Whether the version ``apply_enabled_version`` would select routes this agent at all.

    Orchestration alone does not route, so only the V2 and subagent-only flags count. An agent
    the versions do not cover is never routed.
    """
    source = os.environ if env is None else env
    version = source.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
    preset = _VERSIONS.get(version, _VERSIONS[DEFAULT_ENABLED_VERSION]).get(agent)
    if preset is None:
        return False
    return "1" in (preset[ENABLE_SMART_ROUTING_ENV_VAR], preset[ENABLE_SUBAGENT_ROUTING_ENV_VAR])


def version_chosen() -> bool:
    """Whether this launch selected a known version, including one already consumed into flags."""
    return selected_version().strip() in _VERSIONS


def with_default_version(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment that selects ``DEFAULT_ENABLED_VERSION`` unless a known version is set.

    For callers, such as ``ug configure``, that must see the version a managed-smart-routing launch
    would apply without consuming the selector.
    """
    resolved = dict(os.environ if env is None else env)
    if not known_version(resolved):
        resolved[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = DEFAULT_ENABLED_VERSION
    return resolved


def apply_enabled_version(
    env: MutableMapping[str, str] | None = None, *, agent: str
) -> dict[str, str | None]:
    """Turn routing on through a version, returning the values needed to restore the input.

    A known version is kept; otherwise the selector is set to ``DEFAULT_ENABLED_VERSION``. Either
    way the version then overwrites every routing env var. Call it inside ``version_scope`` when
    applying to the process environment, which restores the version identity on exit.
    """
    target = os.environ if env is None else env
    previous = {key: target.get(key) for key in _RESTORE_KEYS}
    if not known_version(target):
        target[SMART_ROUTER_CONFIG_VERSION_ENV_VAR] = DEFAULT_ENABLED_VERSION
    version = target[SMART_ROUTER_CONFIG_VERSION_ENV_VAR].strip()
    applied_previous = apply_config(target, agent=agent)
    previous.update({key: value for key, value in applied_previous.items() if key not in previous})
    if target is os.environ:
        # apply_config consumes the selector, so record the applied version for the enclosing
        # version_scope; otherwise a launch that fell back to the default would report none.
        _selected_version.set(version)
    return previous
