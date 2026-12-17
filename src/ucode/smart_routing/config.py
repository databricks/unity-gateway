"""Resolve external smart-routing versions into backward-compatible feature flags."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar

from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    ENABLE_SMART_ROUTING_ENV_VAR,
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR,
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR,
    ENABLE_SUBAGENT_ROUTING_ENV_VAR,
    FALSE_ENV_VALUES,
    ROUTER_POLICIES_VERSION_ENV_VAR,
    SMART_ROUTER_CONFIG_VERSION_ENV_VAR,
    SMART_ROUTING_ENV_KEYS,
    TRUE_ENV_VALUES,
)

# Customer preset: route the first prompt and subagents, without orchestration.
FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0 = "first_prompt_and_subagent_no_orch_v0"

# Route only subagents, with V2 disabled and no orchestration.
SUBAGENT_ONLY_V0 = "subagent_only_v0"

# Route only subagents, with both V2 and subagent-only flags enabled; no orchestration.
SUBAGENT_ONLY_V1 = "subagent_only_v1"
# subagent_only_v1 plus the revision capabilities (see _CAPABILITY_REVISIONS).
SUBAGENT_ONLY_V2 = "subagent_only_v2"

# Route only subagents and inject the Smart Router Orchestrator workflow.
SUBAGENT_ORCH_V0 = "subagent_orch_v0"

# Route only subagents with V2, subagent-only, and orchestration all enabled.
SUBAGENT_ORCH_V1 = "subagent_orch_v1"
# subagent_orch_v1 plus the revision capabilities (see _CAPABILITY_REVISIONS).
SUBAGENT_ORCH_V3 = "subagent_orch_v3"

# subagent_orch_v0 with the router-policies-v1 policy layer attached to
# routes:select. ENABLE_SMART_ROUTING stays off, so only subagent selects carry
# the policy.
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1 = "subagent_orch_v0_router_policies_v1"
# subagent_orch_v0_router_policies_v1 plus the revision capabilities.
SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2 = "subagent_orch_v0_router_policies_v2"
# Matches subagent_orch_v0_router_policies_v1.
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

# Blinded subagent orchestration with savings estimates enabled.
SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL = "subagent_orch_savings_v0_blind_subagent_model"

# The original savings revision with the
# router-policies-v1 policy layer attached to routes:select, so the server
# honors a model the user requests in their latest message. The per-prompt
# route, the attachment-context resolver and routed effort carry no preset key:
# the revision the session selects decides them (see _CAPABILITY_REVISIONS).
SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL = "subagent_orch_savings_v1_blind_subagent_model"
# The new default adds per-prompt routing and routed effort to savings v1.
# Attachment context still requires an explicitly selected revision.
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
# Matches first_prompt_and_subagent_orch_v0.
FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0 = (
    "first_prompt_and_subagent_orch_v0_routed_effort_v0"
)

# Preserve first_prompt_and_subagent_orch_v0 for Claude, with all Codex routing flags disabled.
FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_CLAUDE_ONLY = "first_prompt_and_subagent_orch_v0_claude_only"

# Selected by --enable-smart-routing and managed smart routing when no known version is set.
DEFAULT_ENABLED_VERSION = SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL

_RESTORE_KEYS = (*SMART_ROUTING_ENV_KEYS, SMART_ROUTER_CONFIG_VERSION_ENV_VAR)
# The revision-scoped behaviors, as shared constants: a bare string typo in a
# consumer would quietly turn a feature off.
CAPABILITY_ROUTED_EFFORT = "routed_effort"
CAPABILITY_PROMPT_ROUTE = "prompt_route"
CAPABILITY_ATTACHMENT_CONTEXT = "attachment_context"
# The retired flag names whose "=1" a no-selector launch maps onto the default
# revision, which carries both behaviors; an explicit selector always wins.
RETIRED_BEHAVIOR_FLAGS = (
    "ENABLE_SMART_ROUTING_EFFORT",
    "ENABLE_SMART_ROUTER_PROMPT_ROUTE",
)
# The full set, named once so the per-revision frozensets cannot drift when a
# fourth capability lands.
_ALL_CAPABILITIES = frozenset(
    {CAPABILITY_ROUTED_EFFORT, CAPABILITY_PROMPT_ROUTE, CAPABILITY_ATTACHMENT_CONTEXT}
)
# Both match subagent_orch_savings_v0_blind_subagent_model.
SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0 = (
    "subagent_orch_savings_v0_blind_subagent_model_routed_effort_v0"
)
SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1 = (
    "subagent_orch_savings_v0_blind_subagent_model_routed_effort_v1"
)
# The one internal capability table: which selected revision enables each of the
# three revision-scoped behaviors. A reader consults the session's
# selected revision name (the launch's session record, the not-yet-consumed
# selector, or the launch's scoped context) — never an environment key, a
# session control or a user opt-in, so no _v0 name changes its behavior.
_CAPABILITY_REVISIONS: dict[str, frozenset[str]] = {
    # The routed-effort opt-in revisions keep exactly their shipped capabilities:
    # routed effort, and on ..._routed_effort_v1 the per-prompt route too.
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0: frozenset(
        {CAPABILITY_ROUTED_EFFORT}
    ),
    SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1: frozenset(
        {CAPABILITY_ROUTED_EFFORT, CAPABILITY_PROMPT_ROUTE}
    ),
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1_ROUTED_EFFORT_V0: frozenset({CAPABILITY_ROUTED_EFFORT}),
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0: frozenset({CAPABILITY_ROUTED_EFFORT}),
    # The explicit capable revisions carry all three capabilities. The
    # default revision keeps the per-prompt route and routed effort but not
    # attachment context: sending prompt text to a resolver the user merely
    # installed stays opt-in, behind one of these explicit selections.
    SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL: frozenset(
        {CAPABILITY_ROUTED_EFFORT, CAPABILITY_PROMPT_ROUTE}
    ),
    SUBAGENT_ORCH_V3: _ALL_CAPABILITIES,
    SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL: _ALL_CAPABILITIES,
    SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2: _ALL_CAPABILITIES,
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V1: _ALL_CAPABILITIES,
    # No orchestrator, so no per-prompt route; subagent-only routing still
    # prices effort and, with a resolver installed, sends attachment context.
    SUBAGENT_ONLY_V2: frozenset({CAPABILITY_ROUTED_EFFORT, CAPABILITY_ATTACHMENT_CONTEXT}),
}


def revision_capabilities(version: str) -> frozenset[str]:
    """The behaviors a selected revision enables; empty for every other name."""
    return _CAPABILITY_REVISIONS.get(version, frozenset())


def legacy_behavior_requested(env: Mapping[str, str] | None = None) -> bool:
    """Whether a no-selector launch exports a retired behavior flag's "=1".

    The deprecation window: the flags stay out of the key set and the
    presets, nothing else reads them, and an explicit selector always wins —
    but a legacy `ENABLE_SMART_ROUTING_EFFORT=1` or
    `..._PROMPT_ROUTE=1` launch keeps its behavior by mapping onto the
    default revision, which carries both.
    """
    source = os.environ if env is None else env
    return any(
        source.get(name, "").strip().lower() in TRUE_ENV_VALUES for name in RETIRED_BEHAVIOR_FLAGS
    )


# The retired opt-in flags: still meaningful in a user's shell profile, never read.
RETIRED_ROUTING_FLAGS = (
    "ENABLE_SMART_ROUTER_PROMPT_ROUTE",
    "ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT",
    "ENABLE_SMART_ROUTING_EFFORT",
)
# The one value still honored after retirement: an exported off value on the
# attachment flag opts the process out of the resolver, so a user who pinned
# privacy keeps it. A "1" (or either other flag's value) is notice-only.
ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR = "ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT"


def attachment_context_opted_out(env: Mapping[str, str] | None = None) -> bool:
    """Whether this process opts out of the attachment resolver.

    The retirement tombstone for the old flag's only surviving meaning: an
    exported off value keeps the resolver off for this process. The launch
    surfaces one notice naming the retirement and the durable opt-outs.
    """
    source = os.environ if env is None else env
    value = source.get(ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR, "").strip().lower()
    return value in FALSE_ENV_VALUES


_retired_flag_warning_shown = False


_RETIREMENT_MARKER = "retired-routing-flags"
_ATTACHMENT_OPT_OUT_MARKER = "attachment-context-opt-out"


def warn_retired_routing_flags(env: MutableMapping[str, str] | None = None) -> None:
    """Note once per install that the retired opt-in flags no longer control routing.

    The notices go to stderr: hooks answer on stdout, and stdout is never safe
    for a launch or hook process to write. Each notice keeps its own state-dir
    marker — hooks are fresh processes, so a marker, not a flag, is the
    shown-once record — so the attachment opt-out message and the retirement
    message never mask each other. Every set value draws the retirement
    notice except the attachment flag's off value, whose tombstone notice
    says it still opts the process out.
    """
    global _retired_flag_warning_shown
    from ucode.config_io import record_warn_once_marker, warn_once_marker_shown

    source = os.environ if env is None else env
    retired = [
        name
        for name in RETIRED_ROUTING_FLAGS
        if source.get(name, "").strip() != ""
        and not (
            name == ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR and attachment_context_opted_out(source)
        )
    ]
    opted_out = attachment_context_opted_out(source)
    retirement_pending = bool(retired) and not (
        _retired_flag_warning_shown or warn_once_marker_shown(_RETIREMENT_MARKER)
    )
    opt_out_pending = opted_out and not warn_once_marker_shown(_ATTACHMENT_OPT_OUT_MARKER)
    if not retirement_pending and not opt_out_pending:
        return
    if opt_out_pending:
        record_warn_once_marker(_ATTACHMENT_OPT_OUT_MARKER)
        # The notice names the value the user actually exported: every off
        # spelling opts out, so a hardcoded "=0" would misquote an "off".
        exported = source.get(ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR, "").strip()
        print(
            f"Unity Gateway: {ATTACHMENT_CONTEXT_OPT_OUT_ENV_VAR}={exported} still"
            " opts this process out of the attachment-context resolver, but the"
            " flag is retired: to make the opt-out durable, remove the resolver"
            " file (or the ATTACHMENT_CONTEXT_DIR directory) or pin a revision"
            " without attachment context (such as"
            f" {SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL}).",
            file=sys.stderr,
        )
    if retirement_pending:
        # Only the retirement notice sets the process flag: an opt-out-only
        # call must leave a later retired flag its turn in this same process.
        _retired_flag_warning_shown = True
        record_warn_once_marker(_RETIREMENT_MARKER)
        names = ", ".join(sorted(retired))
        verb = "no longer controls" if len(retired) == 1 else "no longer control"
        suffix = (
            " This no-selector launch uses the default revision"
            f" ({DEFAULT_ENABLED_VERSION}), which carries the behavior."
            if legacy_behavior_requested(source)
            and not source.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
            else ""
        )
        print(
            f"Unity Gateway: {names} {verb} Smart Router: the per-prompt route, the"
            " attachment resolver and routed effort follow the selected revision. Turn"
            " routing off in the session with /smart-router off, or launch with"
            f" --disable-smart-routing.{suffix}",
            file=sys.stderr,
        )


# A version token is at least two characters so a stray flag value ("0"/"1")
# from the wholesale clears cannot pass as a policy name.
_POLICY_VERSION_RE = re.compile(r"[a-z0-9][a-z0-9._-]{1,}")

_BASE_VERSIONS = {
    FIRST_PROMPT_AND_SUBAGENT_NO_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    FIRST_PROMPT_AND_SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ONLY_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ONLY_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ORCH_V0: {
        ENABLE_SMART_ROUTING_ENV_VAR: "0",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
    SUBAGENT_ORCH_V1: {
        ENABLE_SMART_ROUTING_ENV_VAR: "1",
        ENABLE_SUBAGENT_ROUTING_ENV_VAR: "1",
        ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "1",
        ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
        ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
        ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
        ROUTER_POLICIES_VERSION_ENV_VAR: "",
    },
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0],
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
}
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1",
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
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1]
}
_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTED_EFFORT_V0] = {
    **_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0]
}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL_ROUTER_POLICIES_V1] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}
_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1] = {
    **_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0],
    ROUTER_POLICIES_VERSION_ENV_VAR: "router-policies-v1",
}

_BASE_VERSIONS[SUBAGENT_ORCH_V3] = {**_BASE_VERSIONS[SUBAGENT_ORCH_V1]}
_BASE_VERSIONS[SUBAGENT_ORCH_V1_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_BLIND_SUBAGENT_MODEL]
}
_BASE_VERSIONS[SUBAGENT_ONLY_V2] = {**_BASE_VERSIONS[SUBAGENT_ONLY_V1]}
_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V2] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0_ROUTER_POLICIES_V1]
}
_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V1] = {
    **_BASE_VERSIONS[FIRST_PROMPT_AND_SUBAGENT_ORCH_V0]
}

# Agent-specific opt-out for versions that route only the other agent.
_ROUTING_OFF = {
    ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "0",
    ENABLE_SMART_ROUTING_ENV_VAR: "0",
    ENABLE_SUBAGENT_ROUTING_ENV_VAR: "0",
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR: "0",
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "0",
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "1",
    ROUTER_POLICIES_VERSION_ENV_VAR: "",
}

_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V0] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL]
}
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL_ROUTED_EFFORT_V1] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V0_BLIND_SUBAGENT_MODEL]
}
_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V2_BLIND_SUBAGENT_MODEL] = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_SAVINGS_V1_BLIND_SUBAGENT_MODEL]
}

_AUTO_V0 = {
    **_BASE_VERSIONS[SUBAGENT_ORCH_V0],
    ENABLE_SMART_ROUTER_AUTO_MODE_ENV_VAR: "1",
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI_ENV_VAR: "0",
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
        AGENT_CLAUDE: {**_AUTO_V0, ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"},
        AGENT_CODEX: {**_AUTO_V0, ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"},
    },
    SUBAGENT_AUTO_SAVINGS_V0_CLAUDE_ONLY: {
        AGENT_CLAUDE: {**_AUTO_V0, ENABLE_SMART_ROUTING_SAVINGS_ENV_VAR: "1"},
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
    expected = set(SMART_ROUTING_ENV_KEYS)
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


_selected_version: ContextVar[str] = ContextVar("smart_router_config_version", default="")


def selected_version(env: Mapping[str, str] | None = None) -> str:
    """Read a selector or the current launch's already-consumed selector."""
    source = os.environ if env is None else env
    if env is not None or SMART_ROUTER_CONFIG_VERSION_ENV_VAR in source:
        return source.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
    return _selected_version.get()


@contextmanager
def selected_version_scope(version: str) -> Iterator[None]:
    """Pin the scoped selected version for a block, restoring the caller's on exit.

    The public seam for tests and embedded callers that need a launch's scoped
    selection without exporting a selector into the environment.
    """
    token = _selected_version.set(version)
    try:
        yield
    finally:
        _selected_version.reset(token)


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
    default_preset = _VERSIONS[DEFAULT_ENABLED_VERSION].get(agent)
    if default_preset is not None:
        warn_retired_routing_flags(target)
    version = target.get(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, "").strip()
    preset = _VERSIONS.get(version, {}).get(agent)
    if preset is None:
        # Only a preset may set the policy; drop a shell export unless this
        # launch already consumed one (the wholesale clears' "0" stays).
        # Unknown selectors stay a no-op per the contract, so a newer client's
        # preset (or a typo) never mutates the env; only an absent selector
        # drops. The consumed-version check applies to the launch's own env —
        # a caller-owned dict carries no version scope.
        launch_consumed_preset = target is os.environ and version_chosen()
        if not version and not launch_consumed_preset:
            # The deprecation window: a no-selector launch that exports a
            # retired behavior flag's "=1" maps onto the default revision,
            # which carries both behaviors. An explicit selector — known or
            # not — always wins. Applied here at the CLI boundary, the
            # mapping materializes the default's flags like any selector and,
            # like apply_enabled_version, records the mapped version in the
            # scoped selection: without it the launch would expand the
            # default's flags but record no revision, and the capabilities
            # the mapping promises would stay empty.
            if default_preset is not None and legacy_behavior_requested(target):
                previous = {key: target.get(key) for key in _RESTORE_KEYS}
                for key, value in default_preset.items():
                    if key == ROUTER_POLICIES_VERSION_ENV_VAR or key not in target:
                        target[key] = value
                target.pop(SMART_ROUTER_CONFIG_VERSION_ENV_VAR, None)
                if target is os.environ:
                    _selected_version.set(DEFAULT_ENABLED_VERSION)
                return previous
            value = target.get(ROUTER_POLICIES_VERSION_ENV_VAR, "")
            if value not in ("", "0"):
                target.pop(ROUTER_POLICIES_VERSION_ENV_VAR, None)
                return {ROUTER_POLICIES_VERSION_ENV_VAR: value}
        return {}
    previous = {key: target.get(key) for key in _RESTORE_KEYS}
    target.update(preset)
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
    apply_config(target, agent=agent)
    if target is os.environ:
        # apply_config consumes the selector, so record the applied version for the enclosing
        # version_scope; otherwise a launch that fell back to the default would report none.
        _selected_version.set(version)
    return previous
