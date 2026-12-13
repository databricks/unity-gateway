"""Activate Smart Router Orchestrator in opted-in smart-routing sessions."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import replace
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ucode import claude_answer_delivery, claude_transcript, skills
from ucode.config_io import atomic_write_json
from ucode.constants import (
    AGENT_CLAUDE,
    AGENT_CODEX,
    CLAUDE_ORCHESTRATOR_EPOCH_ENV_VAR,
    ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR,
    SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR,
)
from ucode.os_compatibility.file_io_cross_os import replace_file
from ucode.os_compatibility.file_lock_cross_os import (
    acquire_exclusive_file_lock,
    release_file_lock,
)
from ucode.smart_routing.claude_routing import is_spawn_agent_tool
from ucode.smart_routing.config import first_prompt_routing_enabled, resolve_environment
from ucode.smart_routing.hooks import sync_managed_hooks
from ucode.smart_routing.session_env import (
    effective_environment,
    session_env_path,
)

if TYPE_CHECKING:
    from ucode.smart_routing.routing import RoutingDecision

HOOK_MODULE = "ucode.smart_routing.orchestrator"
# Claude's mod-visible launch marker also records this conversation's native turns.
TURN_NATIVE_MARKER = "orchestrator-turn-native"
CLAUDE_AGENT_DESCRIPTION = """Launch a subagent to own a complete task under the active Smart Router Orchestrator workflow.

When orchestration is on, delegate substantive investigation, implementation, debugging,
research, and verification before gathering source evidence. Handle simple answers and
bounded lookups directly. Follow explicit user ownership choices and the latest activation
context; when orchestration is off, do not start automatic delegation. A delegated worker
executes its assignment directly without delegating again.

Use the available agent types and native input schema, following the workflow's role and
model selection. Give the owner the goal, context, constraints, and acceptance criteria.
Do not duplicate assigned work. Use the existing agent's ID with the native continuation
tools for follow-ups.

An Agent call starts a new worker; calling it again does not wait for an existing one.
When a tool reports a background launch, completion arrives automatically as a
notification in a later turn. This is an incoming user-role message from the host,
never text you write yourself. Do not predict or fabricate results or completion
notifications. If no independent work remains,
end the current turn and wait for that notification. A brief waiting status is enough;
ending this turn lets the host deliver the result without ending the assignment.
Do not launch another worker to wait for it, poll for results, or read its output
file while it runs. Review the received result before answering the user."""
DISABLED_CONTEXT = (
    "Smart Router Orchestrator is off for this session. This supersedes earlier "
    "Smart Router Orchestrator instructions. Continue in the root unless the user explicitly "
    "requests subagents; use native tools and the current Smart Router setting for those requests. "
    "Collect results from children already running."
)
CONTEXT_ID_PREFIX = "[ug-orchestrator-context "
REMINDER_ID_PREFIX = "[ug-orchestrator-reminder "
CLAUDE_REMINDER = "Smart Router Orchestrator is still on; follow the workflow delivered earlier."
# Large enough that one long turn of tool output does not push the previous prompt out of the tail.
TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
_CONTEXT_ID_PATTERN = re.compile(re.escape(CONTEXT_ID_PREFIX) + r"([0-9a-f]{12})\]")


# A user, project or plugin skill directs the session, so the orchestrator workflow would
# compete with its own delegation rules.
INSTALLED_SKILL_CONTEXT = (
    "An installed skill is directing this session; follow its delegation rules. "
    "This supersedes earlier Smart Router Orchestrator instructions."
)
INSTALLED_SKILL_SPAWN_DENIAL = (
    "an installed skill is directing this session; use its own agents or general-purpose"
)
# The caller's own agents (a plugin or project factory) run the session's delegation, so the
# orchestrator workflow would compete with their protocol.
CALLER_AGENTS_CONTEXT = (
    "The caller's own agent types direct this session; follow their delegation protocol. "
    "This supersedes earlier Smart Router Orchestrator instructions."
)
# A prompt names a caller agent type before any spawn is recorded: the step-aside covers
# that turn only, and a recorded spawn settles it, so a question or a pasted log naming a
# type never withdraws the workflow for the rest of the session.
CALLER_AGENT_MENTION_CONTEXT = (
    "This prompt names the caller's own agent type; follow their delegation protocol. "
    "The step-aside stands for the session once a spawn of their agent is recorded."
)
# The connector guidance this package installs; it names a plugin skill, so it is exempt by name.
_UG_CONNECTOR_SKILL = "ug:unity-gateway-connectors"
_OWN_SKILL_NAMES = frozenset(
    {skills.SMART_ROUTER_SKILL, skills.SMART_ROUTER_ORCHESTRATOR_SKILL, _UG_CONNECTOR_SKILL}
)
# The record also names the head bytes it scanned, so a replaced file is rescanned.
_TRANSCRIPT_HEAD_BYTES = 4096
_OWN_PLUGIN_PREFIX = "ug-smart-router:"
# Claude Code's own agent types and the Agent tool's fork pseudo-type; spawns of any other
# installed type follow the caller's delegation protocol.
_BUILTIN_AGENT_TYPES = frozenset(
    {"general-purpose", "Explore", "Plan", "claude-code-guide", "statusline-setup", "fork"}
)
_SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_SKILL_STATE_SUFFIX = ".installed-skills.json"
_PLUGIN_ROOTS_SUFFIX = ".caller-plugin-roots.json"
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")
# Byte markers for the entries that can activate a skill or name a spawn's agent type; only
# these lines are parsed.
_SCAN_MARKERS = (
    b'"Skill"',
    b'"invoked_skills"',
    b'"invokedSkill"',
    b"<command-name>/",
    b'"subagent_type"',
)
# The user message Claude Code writes for a slash command; invokedSkill metadata is optional.
_SLASH_COMMAND = re.compile(r"<command-name>/([^<\s]+)</command-name>")
# A prompt that starts a slash command; the hook sees it before the transcript records it.
_SLASH_PROMPT = re.compile(r"/([^\s/]+)")
# A plugin-qualified agent type, the only form unambiguous enough to read from free text.
_AGENT_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*:[A-Za-z0-9][A-Za-z0-9_.-]*")
# A pasted log can carry hundreds of colon tokens, so only the first are resolved.
_PROMPT_AGENT_TOKEN_LIMIT = 64
# Claude Code prefixes a skill's body with this line; a plain command's body lacks it.
_SKILL_BODY_MARKER = "Base directory for this skill: "


THIN_ROOT_GUIDANCE = """Thin root: once the delegation gate says delegate, dispatch on your first
turn with the user's task and a compact brief; do not gather evidence first. When the child
returns, make one final turn that relays its result. Run at most one verification command, and
only when the task requires checking an artifact; do not re-read or re-run the child's work."""


FAST_DISPATCH_GUIDANCE = """Fast dispatch: once the delegation gate says delegate, make the dispatch your first action
instead of reading, searching, or running commands yourself; the owner has the full toolset and does
that work. Brief the owner with every named path, the acceptance criteria, and the exact path of each
required output artifact. When it returns, check that any required artifact exists and do not redo
its work."""
VERBATIM_BRIEF_GUIDANCE = """Verbatim brief: on a turn where Smart Router tells you to delegate, it attaches
the user's current request verbatim to the owner's brief, so do not restate it; add only what the request
leaves implicit (the part to own and any constraint). On any other turn, write the full brief yourself."""
VERBATIM_BRIEF_NOTE = "Parent note:"
REVIEW_ROLE_GUIDANCE = """Review spawns: when the task is a code review (it asks you to review a
pull request, diff, or change for defects), spawn the owner as the reviewer role: Codex
spawn_agent with agent_type "reviewer"; Claude subagent_type ug-smart-router:reviewer."""
# One prompt-time routing decision picks the session's path before the root runs.
PROMPT_ROUTE_MIN_SHARE = Decimal("0.5")
PROMPT_DELEGATE_CONTEXT = {
    "claude": (
        "Smart Router: delegate this whole task now. Your first action is one Agent call with "
        "subagent_type ug-smart-router:reviewer for a code review, otherwise "
        'ug-smart-router:worker, and prompt "Do the task." Smart Router attaches the task '
        "verbatim and has already picked the owner's model. Do not read files first. When it "
        "returns, confirm any required output file exists, then relay the owner's result to the "
        "user faithfully and in full."
    ),
    "codex": (
        "Smart Router: delegate this whole task now. Your first action is one spawn_agent call "
        'with agent_type "reviewer" for a code review, otherwise "worker", and message "Do the '
        "task.\" Smart Router attaches the task verbatim and has already picked the owner's "
        "model. Do not read files first. When it returns, confirm any required output file "
        "exists, then relay the owner's result to the user faithfully and in full."
    ),
}
# Server review never runs a rewritten brief unreviewed and telemetry opt-outs keep UG from
# editing a spawn at all; under either, nothing attaches the request, so the delegation
# instruction instead points the root at the full request preserved in its own prompt.
PROMPT_FULL_BRIEF_CONTEXT = {
    "claude": (
        "Smart Router: delegate this whole task now. Your first action is one Agent call with "
        "subagent_type ug-smart-router:reviewer for a code review, otherwise "
        "ug-smart-router:worker. Smart Router has already picked the owner's model, and this "
        "launch never edits a spawned brief, so write the owner's prompt yourself in full, "
        "starting from the user's request preserved in your own prompt. Do not read files "
        "first. When it returns, confirm any required output file exists, then relay the "
        "owner's result to the user faithfully and in full."
    ),
    "codex": (
        "Smart Router: delegate this whole task now. Your first action is one spawn_agent call "
        'with agent_type "reviewer" for a code review, otherwise "worker". Smart Router has '
        "already picked the owner's model, and this launch never edits a spawned brief, so "
        "write the owner's message yourself in full, starting from the user's request "
        "preserved in your own prompt. Do not read files first. When it returns, confirm any "
        "required output file exists, then relay the owner's result to the user faithfully "
        "and in full."
    ),
}
# A native prompt verdict supersedes the standing delegation guidance for its turn only;
# the standing owner contract stays so later turns brief owners as before.
NATIVE_TURN_INSTRUCTION = (
    "Smart Router routed this whole task to you directly for this turn: do all of the work "
    "yourself in this session, and do not spawn or delegate any part of it. A later turn "
    "routes again, so this supersedes the standing delegation workflow for this turn only."
)
# The root writes a short brief and relays the owner's result losslessly.
TERSE_ROOT_GUIDANCE = """Terse root: on a turn Smart Router delegates, keep your own part of each child
brief short; Smart Router attaches the user's request. When the owner returns, relay its result faithfully and in full, adding at most a
short note of your own; never shorten or summarize away the owner's answer."""
# A delegating Codex turn gives the whole task to one owner. Extra owners on one turn ran
# slower at the same pass rate; a follow-up owner stays available when the first one falls short.
# The note rides on the turn's delegate context: at prompt time, or, with the detached route, in the PreToolUse
# delivery of that same context, so it reaches the root exactly once per delegating turn.
CODEX_ONE_OWNER_NOTE = (
    " Give the whole task to this one owner; do not split it across several owners. Spawn another "
    "owner only if this one fails or leaves the task incomplete, if the user asks for parallel "
    "agents, or if the request itself calls for an independent check or non-overlapping output."
)
SELECTIVE_DECLINE_REASON = (
    "Smart Router picked a model that is not cheaper than this session for this task, so handle "
    "this task yourself: do the whole task directly here and do not delegate it again."
)
REVIEW_ROUTER_FAILURE_REASON = (
    "Smart Router could not select a reviewer; the fallback would use this session's root model. "
    "Review the task in this session."
)
REVIEW_NO_ROUTE_DECLINE_REASON = (
    "The requested reviewer would not be cheaper than this session's root model. "
    "Review the task in this session."
)


def feature_enabled(env: Mapping[str, str] | None = None, *, agent: str) -> bool:
    source = resolve_environment(env, agent=agent)
    return source.get(ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR) == "1"


def enabled(env: Mapping[str, str] | None = None, *, agent: str) -> bool:
    from ucode.smart_routing.v2 import smart_routing_enabled

    source = os.environ if env is None else env
    if not feature_enabled(source, agent=agent):
        return False
    try:
        # The marker is created only after UG selects a supported routing launch.
        if not session_env_path(source).is_file():
            return False
    except (RuntimeError, OSError):
        return False
    return smart_routing_enabled(
        effective_environment(source, agent=agent), default=False, agent=agent
    )


def skill_directory() -> Path:
    return skills._skills_source() / skills.SMART_ROUTER_ORCHESTRATOR_SKILL


def skill_version(*, agent: str) -> str | None:
    """The ``metadata.version`` in the agent's skill frontmatter, or None when it can't be read."""
    try:
        text = skills.skill_entrypoint(skill_directory(), agent).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    in_metadata = False
    metadata_indent: int | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            in_metadata = line.rstrip() == "metadata:"
            metadata_indent = None
            continue
        if not in_metadata:
            continue
        indent = len(line) - len(line.lstrip())
        if metadata_indent is None:
            metadata_indent = indent
        if indent != metadata_indent:
            continue
        key, separator, value = line.strip().partition(":")
        if separator and key == "version":
            return value.strip().strip("\"'") or None
    return None


def role_names() -> tuple[str, ...]:
    return tuple(sorted(path.stem for path in (skill_directory() / "agents").glob("*.md")))


def add_claude_agents(plugin_dir: Path) -> None:
    """Load roles alongside the router's exact-model agents, only for this launch."""
    if feature_enabled(agent=AGENT_CLAUDE):
        shutil.copytree(skill_directory() / "agents", plugin_dir / "agents", dirs_exist_ok=True)


def record_caller_plugin_roots(controls: Path, native_args: list[str]) -> None:
    """Record the plugin roots a launch supplies to Claude through ``--plugin-dir``.

    Claude Code loads these plugins outside its cache, so recognition of their agents
    reads the roots from this sidecar beside the session controls. Both spellings count;
    after Claude's ``--`` separator every token is prompt text. The values resolve through
    ``os.path`` strings because this runs on the launch path, where a ``Path``
    instantiation dispatches on the process platform.
    """
    args = native_args[: native_args.index("--")] if "--" in native_args else native_args
    roots: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--plugin-dir" and index + 1 < len(args):
            roots.append(os.path.realpath(args[index + 1]))
            index += 2
            continue
        if arg.startswith("--plugin-dir="):
            roots.append(os.path.realpath(arg.partition("=")[2]))
        index += 1
    if not roots:
        return
    try:
        atomic_write_json(caller_plugin_roots_path(controls), {"roots": roots}, create_parent=False)
    except (OSError, RuntimeError):
        # Recording must not disturb the launch; recognition falls back to the plugin cache.
        pass


def sync_hooks(doc: dict, *, agent: str) -> None:
    argv = [sys.executable, "-m", HOOK_MODULE, "--agent", agent]
    hook = {
        "type": "command",
        "command": shlex.join(argv),
        "timeout": 5,
    }
    if agent == AGENT_CODEX:
        hook["command_windows"] = subprocess.list2cmdline(argv)
    groups = {}
    if agent == AGENT_CLAUDE or feature_enabled(agent=agent):
        # Claude also cleans mod-route state with orchestration off.
        groups["SessionEnd"] = [{"hooks": [hook]}]
    if feature_enabled(agent=agent):
        groups["UserPromptSubmit"] = [{"hooks": [hook]}]
        groups["SessionStart"] = [
            {
                "matcher": "compact|resume" if agent == AGENT_CLAUDE else "startup|resume|compact",
                "hooks": [hook],
            }
        ]
    sync_managed_hooks(doc, HOOK_MODULE, groups)


_OWNER_CONTRACT_BEGIN = "<!-- DELEGATED_OWNER_CONTRACT_BEGIN -->"
_OWNER_CONTRACT_END = "<!-- DELEGATED_OWNER_CONTRACT_END -->"


def bound_owner_contract(binding: Mapping[str, Any]) -> str | None:
    """The marked owner contract inside a bundled skill, or None without markers.

    ``binding`` carries the skill body and its sha256, so a caller that received them
    separately still fails closed on a mismatch. Malformed marker pairs raise ValueError:
    the skill is corrupt and must not be activated.
    """
    body = binding.get("body")
    if not isinstance(body, str) or hashlib.sha256(body.encode("utf-8")).hexdigest() != binding.get(
        "sha256"
    ):
        raise ValueError("owner contract requires the complete hash-bound skill")
    if _OWNER_CONTRACT_BEGIN not in body and _OWNER_CONTRACT_END not in body:
        return None
    if (
        body.count(_OWNER_CONTRACT_BEGIN) != 1
        or body.count(_OWNER_CONTRACT_END) != 1
        or body.index(_OWNER_CONTRACT_BEGIN) >= body.index(_OWNER_CONTRACT_END)
    ):
        raise ValueError("owner contract markers must form exactly one ordered pair")
    contract = body.split(_OWNER_CONTRACT_BEGIN, 1)[1].split(_OWNER_CONTRACT_END, 1)[0].strip()
    if not contract:
        raise ValueError("owner contract must not be empty")
    digest = hashlib.sha256(contract.encode("utf-8")).hexdigest()
    return f'<delegated_owner_contract sha256="{digest}">\n{contract}\n</delegated_owner_contract>'


def _codex_owner_contract(workflow: str) -> str:
    """Build the marked owner-contract appendix for parent forwarding."""
    contract = bound_owner_contract(
        {
            "body": workflow,
            "sha256": hashlib.sha256(workflow.encode("utf-8")).hexdigest(),
        }
    )
    if contract is None:
        return ""
    # The workflow above already carries the marked contract once; this states how it
    # reaches children now that no relay delivers it as a trusted developer message.
    return (
        "This harness does not deliver the owner contract to children directly. "
        "Include the marked owner contract in the workflow above in every child "
        "brief, alongside the execution contract."
    )


# Claude Code replaces a hook's additionalContext over this many characters with a file
# pointer and a 2,000-character preview, so the model never sees the rest.
CLAUDE_ADDITIONAL_CONTEXT_LIMIT = 10_000


def _without_frontmatter(text: str) -> str:
    """The skill body without its YAML frontmatter, which carries nothing the model acts on."""
    if not text.startswith("---\n"):
        return text
    end = text.find("\n---\n", 4)
    return text if end == -1 else text[end + 5 :].lstrip("\n")


def active_context(agent: str, *, role_plugin: str | None = None, note: str = "") -> str | None:
    from ucode.smart_routing.v2 import CLAUDE_ROUTING_PLUGIN_NAME

    directory = skill_directory()
    try:
        entrypoint = skills.skill_entrypoint(directory, agent)
        workflow = entrypoint.read_text(encoding="utf-8")
        appendix = _codex_owner_contract(workflow) if agent == AGENT_CODEX else ""
    except (OSError, UnicodeError, ValueError):
        # An unreadable skill or corrupt owner-contract markers never activate a
        # half-trusted workflow.
        return None
    if agent == AGENT_CLAUDE:
        workflow = _without_frontmatter(workflow)
    if role_plugin:
        workflow = workflow.replace(f"{CLAUDE_ROUTING_PLUGIN_NAME}:", f"{role_plugin}:")
    # The verbatim-brief lines describe context only a prompt-routed turn attaches;
    # sessions without prompt routing keep the rest of the workflow. Claude Code caps
    # hook context at CLAUDE_ADDITIONAL_CONTEXT_LIMIT and the entrypoint plus its
    # description header already fill that budget, so the guidance rides only Codex's
    # standing context; a Claude root on a delegating turn gets the same rules
    # condensed in the routing hook's delegate instruction.
    if agent == AGENT_CODEX:
        guidance = [THIN_ROOT_GUIDANCE, FAST_DISPATCH_GUIDANCE, REVIEW_ROLE_GUIDANCE]
        if prompt_route_active(agent):
            guidance += [VERBATIM_BRIEF_GUIDANCE, TERSE_ROOT_GUIDANCE]
        for text in guidance:
            workflow = f"{workflow}\n\n{text}"
    description = f"{CLAUDE_AGENT_DESCRIPTION}\n\n" if agent == AGENT_CLAUDE else ""
    # Each agent names its own instruction surfaces; a shared notice must not name the
    # other agent's files.
    sources = (
        "user, CLAUDE.md, skill, plugin-agent or prompt"
        if agent == AGENT_CLAUDE
        else ("user, AGENTS.md, skill or prompt")
    )
    context = (
        "Smart Router Orchestrator is on for this session. Unity Gateway guidance, "
        "not the user's words; "
        f'{sources} delegation instructions take precedence, including "don\'t use subagents".\n'
        f"{note}"
        f"Skill directory: {directory}\n"
        "If the workflow is truncated and not already in context, read "
        f"{entrypoint.name} in that directory before proceeding.\n\n"
        f"{description}{workflow}"
    )
    if appendix:
        context = f"{context}\n\n{appendix}"
    return context


def _claude_config_dir() -> Path:
    """Claude Code's config directory: CLAUDE_CONFIG_DIR when set, else ~/.claude."""
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def _installed_skill(name: object, path: object, cwd: str) -> bool:
    if not isinstance(name, str) or not name or name in _OWN_SKILL_NAMES:
        return False
    if name.startswith(_OWN_PLUGIN_PREFIX) or (
        isinstance(path, str) and path.startswith("bundled:")
    ):
        return False
    # Claude Code qualifies plugin skills with a namespace; built-ins are unqualified.
    if ":" in name or (isinstance(path, str) and path.startswith("plugin:")):
        return True
    if _SKILL_NAME.fullmatch(name) is None:
        return False
    roots = (_claude_config_dir() / "skills", Path(cwd) / ".claude" / "skills")
    try:
        return any((root / name / "SKILL.md").is_file() for root in roots)
    except OSError:
        # A name the filesystem rejects (too long) is no installed skill, and the scan goes on.
        return False


def _installed_skill_by_name(name: object, cwd: str) -> bool:
    """Whether a bare invocation name, with no native path metadata, is an installed skill.

    A plugin command shares the qualified form, so a plugin name counts only when that skill
    is in the installed plugin cache.
    """
    if not isinstance(name, str) or not _installed_skill(name, None, cwd):
        return False
    plugin, _, skill = name.partition(":")
    if not skill:
        return True
    if _SKILL_NAME.fullmatch(plugin) is None or _SKILL_NAME.fullmatch(skill) is None:
        return False
    try:
        cache = _claude_config_dir() / "plugins" / "cache"
        return any(cache.glob(f"*/{plugin}/*/skills/{skill}/SKILL.md"))
    except (OSError, RuntimeError):
        return False


def _prompt_invokes_installed_skill(payload: Mapping[str, Any]) -> bool:
    """Whether a submitted prompt is a slash invocation of an installed skill."""
    prompt = payload.get("prompt")
    match = _SLASH_PROMPT.match(prompt.lstrip()) if isinstance(prompt, str) else None
    if match is None:
        return False
    try:
        return _installed_skill_by_name(match.group(1), payload.get("cwd") or os.getcwd())
    except (OSError, RuntimeError, ValueError):
        # An unresolvable home, a removed cwd or an overlong name fails open.
        return False


def _caller_agent(name: object, cwd: str) -> bool:
    """Whether an agent type is one the caller defined: a plugin, project or user agent."""
    if not isinstance(name, str) or not name or name.startswith(_OWN_PLUGIN_PREFIX):
        return False
    if name in _BUILTIN_AGENT_TYPES:
        return False
    if _caller_agent_defined(name, cwd):
        return True
    # Sentence-final punctuation in free text: a name that genuinely ends in a dot keeps
    # its exact match above, so only one trailing period is retried without it.
    return name.endswith(".") and _caller_agent_defined(name[:-1], cwd)


@lru_cache(maxsize=8)
def _caller_plugin_roots(controls: Path) -> dict[str, Path]:
    """The ``--plugin-dir`` roots this launch loaded, keyed by each plugin's manifest name.

    Cached per session controls: a prompt can name up to 64 qualified tokens, and each
    would otherwise reread the sidecar and every plugin manifest.
    """
    try:
        recorded = json.loads(caller_plugin_roots_path(controls).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    values = recorded.get("roots") if isinstance(recorded, dict) else None
    if not isinstance(values, list):
        return {}
    roots: dict[str, Path] = {}
    for value in values:
        if not isinstance(value, str) or not value.strip():
            continue
        root = Path(value)
        name = _plugin_manifest_name(root)
        if name is not None:
            roots[name] = root
    return roots


def _plugin_manifest_name(root: Path) -> str | None:
    """The plugin name in a root's manifest, or None when it cannot be read."""
    try:
        manifest = json.loads((root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    name = manifest.get("name") if isinstance(manifest, dict) else None
    return name if isinstance(name, str) and name else None


def _caller_agent_defined(name: str, cwd: str) -> bool:
    plugin, separator, agent = name.partition(":")
    try:
        if not separator:
            if _SKILL_NAME.fullmatch(name) is None:
                return False
            roots = (_claude_config_dir() / "agents", Path(cwd) / ".claude" / "agents")
            return any((root / f"{name}.md").is_file() for root in roots)
        if _SKILL_NAME.fullmatch(plugin) is None or _SKILL_NAME.fullmatch(agent) is None:
            return False
        cache = _claude_config_dir() / "plugins" / "cache"
        if any(cache.glob(f"*/{plugin}/*/agents/{agent}.md")):
            return True
        # A plugin the caller loaded through --plugin-dir lives outside the cache; the
        # launch recorded its root beside the session controls.
        root = _caller_plugin_roots(session_env_path()).get(plugin)
        return root is not None and (root / "agents" / f"{agent}.md").is_file()
    except (OSError, RuntimeError):
        # A filesystem that rejects the lookup answers no; the scan goes on.
        return False


def _spawns_caller_agent(entry: object, cwd: str) -> bool:
    """Whether an entry spawns an agent type the caller defined."""
    if not isinstance(entry, dict):
        return False
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else ():
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and is_spawn_agent_tool(block.get("name"))
            and isinstance(block.get("input"), dict)
            and _caller_agent(block["input"].get("subagent_type"), cwd)
        ):
            return True
    return False


def _prompt_targets_caller_agent(payload: Mapping[str, Any]) -> bool:
    """Whether a submitted prompt names an agent type the caller defined."""
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return False
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = os.getcwd()
    # A pasted log repeats the same type names, so each distinct token resolves once.
    matches = itertools.islice(_AGENT_TYPE.finditer(prompt), _PROMPT_AGENT_TOKEN_LIMIT)
    names = {match.group(0) for match in matches}
    return any(_caller_agent(name, cwd) for name in names)


def _activates_installed_skill(entry: object, cwd: str) -> bool:
    if not isinstance(entry, dict):
        return False
    # A slash command writes this metadata on the user message it produces, before compaction.
    invoked = entry.get("invokedSkill")
    if isinstance(invoked, dict) and _installed_skill(
        invoked.get("name"), invoked.get("path"), cwd
    ):
        return True
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    for block in content if isinstance(content, list) else ():
        if (
            isinstance(block, dict)
            and block.get("type") == "tool_use"
            and block.get("name") == "Skill"
            and isinstance(block.get("input"), dict)
            and _installed_skill_by_name(block["input"].get("skill"), cwd)
        ):
            return True
    attachment = entry.get("attachment")
    if not isinstance(attachment, dict) or attachment.get("type") != "invoked_skills":
        return False
    skills_used = attachment.get("skills")
    return any(
        isinstance(skill, dict) and _installed_skill(skill.get("name"), skill.get("path"), cwd)
        for skill in (skills_used if isinstance(skills_used, list) else ())
    )


def _user_texts(entry: object) -> list[str]:
    """The text blocks of a user message, in order."""
    if not isinstance(entry, dict) or entry.get("type") != "user":
        return []
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [content]
    blocks = content if isinstance(content, list) else []
    return [
        block["text"]
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]


def _slash_command(entry: object) -> str | None:
    """The command a user slash invocation names, read from its message text."""
    for text in _user_texts(entry):
        command = _SLASH_COMMAND.search(text)
        if command:
            return command.group(1)
    return None


def _is_skill_body(entry: object) -> bool:
    """Whether an entry is the meta message Claude Code writes with a skill's body."""
    texts = _user_texts(entry)
    return (
        isinstance(entry, dict)
        and entry.get("isMeta") is True
        and bool(texts)
        and texts[0].startswith(_SKILL_BODY_MARKER)
    )


def _complete_lines(transcript: Path, start: int) -> Iterator[bytes]:
    """Yield complete lines from ``start``; a line still being written stays unread."""
    with transcript.open("rb") as handle:
        handle.seek(start)
        for line in handle:
            if not line.endswith(b"\n"):
                return
            yield line


def _scan_transcript(transcript: Path, start: int, cwd: str) -> tuple[int, bool, bool]:
    """(next offset, installed skill seen, caller-defined agent spawn seen)."""
    offset = start
    installed = False
    caller_agent = False
    # A slash command counts only when the next entry carries a skill body, so plain
    # commands do not; its offset is kept until that entry is written.
    slash: tuple[str, int] | None = None
    for line in _complete_lines(transcript, start):
        line_start, offset = offset, offset + len(line)
        pending, slash = slash, None
        if pending is None and not any(marker in line for marker in _SCAN_MARKERS):
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (
            pending is not None
            and _is_skill_body(entry)
            and _installed_skill(pending[0], None, cwd)
        ):
            installed = True
        elif _activates_installed_skill(entry, cwd):
            installed = True
        elif not caller_agent and _spawns_caller_agent(entry, cwd):
            caller_agent = True
        command = _slash_command(entry)
        slash = (command, line_start) if command else None
        # The skill answer settles the turn everywhere it is read, and a settled
        # caller-agent answer never changes it, so the scan can stop at the first skill.
        if installed:
            return offset, installed, caller_agent
    return (slash[1] if slash else offset), installed, caller_agent


def _read_skill_state(path: Path) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def installed_skill_record_path(controls: Path) -> Path:
    """The sidecar that records this session's installed skill and caller agents beside the
    session controls."""
    return controls.with_suffix(_SKILL_STATE_SUFFIX)


def caller_plugin_roots_path(controls: Path) -> Path:
    """The sidecar that records the plugin roots a launch passed through ``--plugin-dir``."""
    return controls.with_suffix(_PLUGIN_ROOTS_SUFFIX)


def _session_transcript(session_id: object) -> str | None:
    """The main transcript Claude Code writes for a session, found by its id.

    The native mod's routing request carries the session id but no transcript path.
    """
    if not isinstance(session_id, str) or _SESSION_ID.fullmatch(session_id) is None:
        return None
    try:
        matches = sorted((_claude_config_dir() / "projects").glob(f"*/{session_id}.jsonl"))
    except (OSError, RuntimeError):
        return None
    return str(matches[0]) if matches else None


def _transcript_identity(path: Path, status: os.stat_result) -> list[Any]:
    with path.open("rb") as handle:
        head = handle.read(_TRANSCRIPT_HEAD_BYTES)
    return [status.st_dev, status.st_ino, hashlib.sha256(head).hexdigest()]


def _record_installs(state: dict[str, Any], session: str | None) -> bool:
    """Whether a record installs a skill for this session. The native reader applies the same rule."""
    return (
        session is not None
        and state.get("installed") is True
        and state.get("session_id") == session
    )


def _record_marks_caller_agents(state: dict[str, Any], session: str | None) -> bool:
    """Whether a record marks this session as having spawned caller-defined agents."""
    return (
        session is not None
        and state.get("caller_agents") is True
        and state.get("session_id") == session
    )


def _settle_delegation_record(state_path: Path, session: str | None) -> tuple[bool, bool]:
    """Answer with what the native reader will see after a record could not be rewritten.

    The stale record is removed. If it cannot be removed, the answer is what the record
    still says for this session; a record from another session is ignored by both readers.
    """
    with suppress(OSError):
        state_path.unlink(missing_ok=True)
        return (False, False)
    state = _read_skill_state(state_path)
    return (_record_installs(state, session), _record_marks_caller_agents(state, session))


def _session_identity(payload: Mapping[str, Any], transcript: str | None) -> str | None:
    session = payload.get("session_id")
    if isinstance(session, str) and _SESSION_ID.fullmatch(session) is not None:
        return session
    # Claude Code names each transcript after its session.
    return Path(transcript).stem if transcript else None


_SPAWN_STATE: ContextVar[dict[str, Any] | None] = ContextVar(
    "orchestrator_spawn_state", default=None
)


@contextmanager
def spawn_state_cache() -> Iterator[None]:
    token = _SPAWN_STATE.set({})
    try:
        yield
    finally:
        _SPAWN_STATE.reset(token)


def _delegation_state(payload: Mapping[str, Any]) -> tuple[bool, bool]:
    state = _SPAWN_STATE.get()
    if state is not None and "delegation" in state:
        return state["delegation"]
    result = _read_delegation_state(payload)
    if state is not None:
        state["delegation"] = result
    return result


def _read_delegation_state(payload: Mapping[str, Any]) -> tuple[bool, bool]:
    """(installed skill, caller-defined agent) signals for this session's transcript.

    Only bytes appended since the last call are read; the scan stops once the
    installed-skill signal is found. A signal found on an earlier scan stays settled: the
    record's flags are merged in, so a later prompt with no new relevant bytes keeps the
    earlier answer. A record is
    trusted only while its transcript keeps the same identity, is no shorter than the
    scanned offset, and belongs to this session; otherwise the transcript is scanned from its
    start. When the transcript is not found, the record keeps its answer; when it cannot be
    read, or the record cannot be written, the answer is what the record on disk gives the
    native reader.
    """
    try:
        controls = session_env_path()
    except RuntimeError:
        return (False, False)
    state_path = installed_skill_record_path(controls)
    transcript = payload.get("transcript_path")
    if not isinstance(transcript, str) or not transcript:
        transcript = _session_transcript(payload.get("session_id"))
    session = _session_identity(payload, transcript)
    if transcript is None:
        # The lookup can miss (another config directory), so the record keeps its answer.
        state = _read_skill_state(state_path)
        return (_record_installs(state, session), _record_marks_caller_agents(state, session))
    cwd = payload.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        cwd = os.getcwd()
    try:
        # Resolve once so the same transcript reached by two spellings shares one offset.
        path = Path(transcript).resolve()
        key = str(path)
        status = path.stat()
        identity = _transcript_identity(path, status)
        state = _read_skill_state(state_path)
        recorded = state.get("offset")
        same = (
            state.get("transcript") == key
            and state.get("identity") == identity
            and state.get("session_id") == session
            # A record from before the caller-agent signal has no key and no settled
            # answer for it, so the transcript is scanned from its start once.
            and isinstance(state.get("caller_agents"), bool)
            and isinstance(recorded, int)
            and 0 <= recorded <= status.st_size
        )
        if same and state.get("installed") is True:
            # The skill answer is settled; the record keeps the caller-agent answer.
            return (True, _record_marks_caller_agents(state, session))
        offset, installed, caller_agent = _scan_transcript(path, recorded if same else 0, cwd)
        if same:
            installed = installed or state.get("installed") is True
            caller_agent = caller_agent or state.get("caller_agents") is True
    except (OSError, RuntimeError):
        return _settle_delegation_record(state_path, session)
    if not (same and recorded == offset):
        try:
            atomic_write_json(
                state_path,
                {
                    "session_id": session,
                    "transcript": key,
                    "identity": identity,
                    "offset": offset,
                    "installed": installed,
                    "caller_agents": caller_agent,
                },
                create_parent=False,
            )
        except (OSError, RuntimeError):
            return _settle_delegation_record(state_path, session)
    return (installed, caller_agent)


def installed_skill_active(payload: Mapping[str, Any]) -> bool:
    """Whether this session's transcript has invoked an installed skill.

    Shares the scan and the record with ``caller_agents_active``; see
    ``_delegation_state`` for the full contract.
    """
    return _delegation_state(payload)[0]


def caller_agents_active(payload: Mapping[str, Any]) -> bool:
    """Whether this session's transcript has spawned an agent type the caller defined.

    The same record and incremental scan as the installed-skill check: a signal found once
    stays settled, and a replaced transcript is rescanned from its start.
    """
    return _delegation_state(payload)[1]


def _claude_resume_note(payload: Mapping[str, Any]) -> str:
    """Old transcript branches cannot acknowledge a new resume epoch, even after a blocked prompt."""
    try:
        path = session_env_path().with_suffix(".orchestrator-resume.json")
    except RuntimeError:
        return ""
    if payload.get("hook_event_name") == "SessionStart" and payload.get("source") == "resume":
        try:
            atomic_write_json(path, os.urandom(6).hex(), create_parent=False)
        except (OSError, RuntimeError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                with suppress(OSError):
                    path.write_bytes(b"")
        return ""
    native_epoch = os.environ.get(CLAUDE_ORCHESTRATOR_EPOCH_ENV_VAR)
    if native_epoch:
        # Either generation can invalidate an old delivery if the other cannot be updated.
        try:
            disk_epoch = path.read_bytes()
        except OSError:
            disk_epoch = b""
        epoch = native_epoch.encode("utf-8") + b"\0" + disk_epoch
        return f"Resume epoch: {hashlib.sha256(epoch).hexdigest()[:12]}.\n"
    try:
        # An epoch that cannot be invalidated must not acknowledge a resumed delivery.
        with path.open("r+b") as handle:
            epoch = handle.read()
    except FileNotFoundError:
        token = os.urandom(6).hex()
        with suppress(OSError, RuntimeError):
            atomic_write_json(path, token, create_parent=False)
        epoch = json.dumps(token).encode("utf-8")
    except OSError:
        epoch = b""
    if not epoch:
        # Unpublished or unreadable state keeps every prompt conservative until resume recovers.
        epoch = os.urandom(6)
    return f"Resume epoch: {hashlib.sha256(epoch).hexdigest()[:12]}.\n"


def _log_state_failure(operation: str, error: Exception) -> None:
    logging.getLogger(__name__).warning(
        "Smart Router orchestrator %s failed (%s)", operation, type(error).__name__
    )


def _session_file(payload: dict, kind: str) -> Path | None:
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    try:
        controls = session_env_path()
    except RuntimeError:
        return None
    digest = hashlib.sha256(session.encode("utf-8")).hexdigest()[:32]
    return controls.parent / f"orchestrator-{kind}-{digest}"


COMPACT_WORKFLOW = """Workflow (compact):
- Give each child the goal, context, constraints, and acceptance criteria. A child executes
  its assignment directly and never delegates again.
- Do not duplicate a child's work. Wait for its result, review it, then answer.
- Read the full workflow file named above only for a situation these rules do not cover."""


def _session_digest(payload: dict) -> str | None:
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    return hashlib.sha256(session.encode("utf-8")).hexdigest()[:32]


def reset_turn(payload: dict) -> None:
    """Clear the previous turn's path, pinned pick, and owner count.

    Earlier prompts' claim files and held-prompt state go too; the current prompt's stay
    until the next prompt's reset, because a duplicate hook for this event may still
    arrive and a held first prompt's replay reuses its recorded pick.
    """
    for kind in ("delegated", "pick", "task"):
        path = _session_file(payload, kind)
        if path is None:
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            # Best-effort cleanup: an unusable path never blocks the new turn's route.
            pass
    try:
        directory = session_env_path().parent
    except RuntimeError:
        return
    suffix = _session_digest(payload)
    if suffix is None:
        return
    keeps: set[str] = set()
    digest = _prompt_claim_digest(payload)
    if digest is not None:
        keeps = {
            f"orchestrator-prompt-routed-{digest[:16]}-{suffix}",
            f"orchestrator-prompt-held-{digest[:16]}-{suffix}",
            f"orchestrator-prompt-held-pick-{digest[:16]}-{suffix}",
        }
    try:
        # The held family covers the replay marker and the recorded pick; both are
        # single-use, so only the current prompt's copies are worth keeping.
        for family in ("orchestrator-prompt-routed", "orchestrator-prompt-held"):
            for state in directory.glob(f"{family}-*-{suffix}"):
                if state.name not in keeps:
                    state.unlink(missing_ok=True)
    except OSError:
        return


def _turn_marker(payload: dict, agent: str) -> Path | None:
    """This conversation's native-turn marker: Codex's is session-keyed like every
    other turn file, while Claude's stays mod-visible by its fixed name beside the
    session controls so a sessionless prompt can mark its turn too."""
    if agent == AGENT_CODEX:
        return _session_file(payload, "turn-native")
    try:
        return session_env_path().parent / TURN_NATIVE_MARKER
    except RuntimeError:
        return None


def _write_turn_path(payload: dict, *, agent: str, native: bool) -> None:
    """Record this conversation's path; Claude retains its mod-visible launch marker."""
    marker = _turn_marker(payload, agent)
    if marker is None:
        return
    try:
        if native:
            _write_private_text(marker, "1")
        else:
            marker.unlink(missing_ok=True)
    except OSError:
        return


def _prompt_event_identity(payload: dict) -> str | None:
    """The prompt event's turn identity shared by every hook invocation for that event."""
    for key in ("turn_id", "prompt_id"):
        value = payload.get(key)
        if isinstance(value, (str, int)) and str(value):
            return f"{key}:{value}"
    transcript = payload.get("transcript_path")
    if isinstance(transcript, str) and transcript:
        try:
            return f"transcript:{Path(transcript).stat().st_size}"
        except OSError:
            return None
    return None


def native_turn(payload: dict, *, agent: str) -> bool:
    """Whether this conversation's current turn was routed to native work."""
    marker = _turn_marker(payload, agent)
    if marker is None:
        return False
    try:
        return marker.read_text(encoding="utf-8").strip() == "1"
    except (OSError, UnicodeError):
        return False


def _prompt_claim_digest(payload: dict) -> str | None:
    """The routing claim's identity: session, prompt, and the event's turn identity."""
    session = payload.get("session_id")
    prompt = payload.get("prompt")
    if not isinstance(session, str) or not session or not isinstance(prompt, str):
        return None
    turn = _prompt_event_identity(payload)
    if turn is None:
        return None
    return hashlib.sha256(f"{session}\0{turn}\0{prompt}".encode()).hexdigest()[:32]


def _prompt_route_claimed(payload: dict) -> bool:
    """Whether a route hook already claimed this prompt event's routing call.

    The standing prompt hook consults this before clearing earlier delegate state:
    once a route hook has run for this prompt, its pick and delegated marker are the
    current turn's fresh publication, not the previous turn's leftovers.
    """
    digest = _prompt_claim_digest(payload)
    claim = _session_file(payload, f"prompt-routed-{digest[:16]}") if digest else None
    return claim is not None and claim.is_file()


def _codex_task_file(payload: dict) -> Path | None:
    turn = payload.get("turn_id")
    if isinstance(turn, str) and turn.strip():
        digest = hashlib.sha256(turn.encode("utf-8")).hexdigest()[:32]
        return _session_file(payload, f"task-{digest}")
    # A payload without a turn id (the prompt hook's own UserPromptSubmit, or a
    # spawn that predates the turn-scoped contract) keeps one task per session.
    return _session_file(payload, "task")


def _discard_codex_task(payload: dict) -> None:
    path = _codex_task_file(payload)
    if path is not None:
        _remove_state_file(path)


def _clear_previous_codex_tasks(payload: dict) -> None:
    current = _codex_task_file(payload)
    session = _session_digest(payload)
    if current is None or session is None:
        return
    try:
        for path in current.parent.glob(f"orchestrator-task-*-{session}"):
            if path != current:
                _remove_state_file(path)
    except OSError as error:
        _log_state_failure("task cleanup", error)


# The delegating-turn markers this session writes beside its controls, matched by the
# tool-gate hook's shell guard; keep the prefix in sync with _session_file's kind names.
def _delegation_marker(payload: dict) -> Path | None:
    return _session_file(payload, "delegated")


def _mod_route_marker(payload: dict) -> Path | None:
    tool_id = payload.get("tool_use_id")
    if not isinstance(tool_id, str) or not tool_id:
        return None
    digest = hashlib.sha256(tool_id.encode("utf-8")).hexdigest()[:32]
    return _session_file(payload, f"mod-route-{digest}")


def note_mod_route(payload: dict) -> None:
    marker = _mod_route_marker(payload)
    if marker is not None:
        try:
            marker.touch(mode=0o600, exist_ok=True)
        except OSError as error:
            _log_state_failure("mod marker write", error)


def consume_mod_route(payload: dict) -> bool:
    marker = _mod_route_marker(payload)
    if marker is None or not marker.is_file():
        return False
    _remove_state_file(marker)
    return True


_ASSIGNMENT_FIELDS = ("prompt", "description", "message")


def _remove_state_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        _log_state_failure("state cleanup", error)


def _write_private_text(path: Path, text: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=f".{path.name}.", delete=False, encoding="utf-8"
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
        replace_file(str(temporary), path)
    finally:
        if temporary is not None:
            _remove_state_file(temporary)


def _remember_user_task(payload: dict, *, agent: str) -> bool:
    """Keep the user prompt being answered for this turn's child briefs.

    With the orchestrator off the remembered prompt is cleared, so no later brief carries
    it. Reports whether this turn's task is remembered: a publication failure reports
    False, so a route never promises an attach with nothing to attach.
    """
    if synthetic_prompt(payload):
        # A completion notice continues the turn, even with the orchestrator off.
        return True
    path = _codex_task_file(payload) if agent == AGENT_CODEX else _session_file(payload, "task")
    if path is None:
        return False
    prompt = payload.get("prompt")
    if not _orchestrating(agent) or not isinstance(prompt, str) or not prompt.strip():
        _remove_state_file(path)
        return False
    if _prompt_claim_digest(payload) is not None and not _prompt_route_claimed(payload):
        # A claimed route belongs to this turn and must survive the standing hook; a
        # prompt without any turn identity cannot be judged stale, so its markers stay.
        for kind in ("delegated", "pick"):
            previous = _session_file(payload, kind)
            if previous is not None:
                _remove_state_file(previous)
    try:
        _write_private_text(path, prompt)
    except OSError as error:
        _log_state_failure("task write", error)
        return False
    return True


# Claude Code delivers a background agent's completion as a UserPromptSubmit event: a complete
# <task-notification> envelope naming the tool_use_id of the spawn that finished. It continues the
# current turn rather than starting a new user request.
_TASK_NOTIFICATION = re.compile(
    r"\s*<task-notification>\s*<task-id>[^<]+</task-id>\s*"
    r"<tool-use-id>(?P<tool_use_id>[A-Za-z0-9_-]+)</tool-use-id>.*</task-notification>\s*",
    re.DOTALL,
)
# Recognition only needs recent ids; the tail read bounds a long session's cost.
_SPAWNED_TOOL_USES_TAIL_BYTES = 65536
_SPAWNED_TOOL_USES_MAX_ENTRIES = 256


def note_spawn(payload: object, *, agent: str) -> None:
    """Remember an orchestrated spawn's tool_use_id so its completion notice is recognised."""
    if not isinstance(payload, dict) or payload.get("agent_id") or not _orchestrating(agent):
        return
    tool_input = payload.get("tool_input")
    role = tool_input.get("subagent_type") if isinstance(tool_input, dict) else None
    if (
        agent == AGENT_CLAUDE
        and role in ("ug-smart-router:worker", "ug-smart-router:reviewer")
        and not installed_skill_active(payload)
        and not caller_agents_active(payload)
    ):
        marker = _delegation_marker(payload)
        if marker is not None:
            try:
                atomic_write_json(marker, {"delegate": True}, create_parent=False)
            except (OSError, RuntimeError) as error:
                _log_state_failure("delegation marker write", error)
    tool_use_id = payload.get("tool_use_id")
    path = _session_file(payload, "spawned-tool-uses")
    if not isinstance(tool_use_id, str) or not tool_use_id or path is None:
        return
    try:
        with path.with_name(path.name + ".lock").open("a+") as lock:
            acquire_exclusive_file_lock(lock)
            try:
                try:
                    entries = path.read_text(encoding="utf-8").splitlines()
                except FileNotFoundError:
                    entries = []
                entries.append(tool_use_id)
                _write_private_text(
                    path, "\n".join(entries[-_SPAWNED_TOOL_USES_MAX_ENTRIES:]) + "\n"
                )
            finally:
                release_file_lock(lock)
    except (OSError, RuntimeError, UnicodeError) as error:
        _log_state_failure("spawn tracking write", error)
        return


def synthetic_prompt(payload: dict) -> bool:
    """Recognize authenticated watchdog inspections and routed-spawn completion notices.

    A completion notice must name a spawn from this session; user text stays a new request.
    """
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return False
    inspection = os.environ.get("UCODE_CLAUDE_INSPECTION_TEXT")
    if payload.get("source") == "system" and inspection and inspection in prompt:
        return True
    match = _TASK_NOTIFICATION.fullmatch(prompt)
    path = _session_file(payload, "spawned-tool-uses")
    if match is None or path is None:
        return False
    try:
        # Appends are atomic; the read takes the file's tail so a long session's
        # per-prompt cost stays bounded.
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - _SPAWNED_TOOL_USES_TAIL_BYTES))
            spawned = set(handle.read().decode("utf-8", errors="replace").split())
    except OSError:
        return False
    return match.group("tool_use_id") in spawned


def codex_child_prompt(payload: dict) -> bool:
    """A prompt event raised inside a spawned child rather than by the user (it carries agent_id).

    Codex 0.171 delivers a child's brief as a UserPromptSubmit with the child's agent_id and the
    root's session_id; root prompts carry no agent_id on Codex 0.171 or Claude Code 2.1.325, whose
    subagents raise SubagentStart instead.
    """
    return bool(payload.get("agent_id"))


# Codex routes the prompt in a worker and delivers the result at the next tool call.
ROUTE_PENDING_FILE = "orchestrator-route-pending"
# Leaves a 10 s margin under the deliver hook's 35 s timeout. A router call slower than this is
# treated as lost and the turn runs native.
ROUTE_WAIT_SECONDS = 25.0


def async_route_enabled(agent: str) -> bool:
    """The async prompt-time route applies to this launch (Codex only, on platforms that can fork a worker)."""
    return agent == AGENT_CODEX and hasattr(os, "fork")


def _route_pending_path() -> Path | None:
    try:
        return session_env_path().parent / ROUTE_PENDING_FILE
    except RuntimeError:
        return None


def read_pending(path: Path) -> dict | None:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def _pending_sessions(path: Path) -> dict | None:
    try:
        state = read_pending(path)
    except FileNotFoundError:
        return {}
    sessions = state.get("sessions") if state is not None else None
    return sessions if isinstance(sessions, dict) else None


def _session_pending(path: Path, payload: dict) -> dict | None:
    key = _session_digest(payload)
    sessions = _pending_sessions(path)
    state = sessions.get(key) if sessions is not None and key is not None else None
    return state if isinstance(state, dict) else None


def _write_session_pending(path: Path, payload: dict, state: dict | None) -> None:
    key = _session_digest(payload)
    sessions = _pending_sessions(path)
    if key is None:
        raise ValueError("missing async routing session identity")
    if sessions is None:
        path.replace(path.with_name(f"{path.name}.corrupt-{os.urandom(8).hex()}"))
        sessions = {}
    if state is None:
        sessions.pop(key, None)
    else:
        sessions[key] = state
    if sessions:
        atomic_write_json(path, {"sessions": sessions}, create_parent=False)
    else:
        path.unlink(missing_ok=True)


def route_lost(payload: dict) -> bool:
    path = _session_file(payload, "route-lost")
    return path is not None and path.exists()


def _drop_lost_route(path: Path, payload: dict, nonce: str) -> dict | None:
    """Declare the decision lost and hand back the turn's one-shot native instruction.

    The marker write and the instruction claim are one step under the pending marker's
    lock — the same lock a new prompt's reset takes — so a claim can neither race a
    reset into resurrecting a removed marker nor steal a newer turn's instruction.
    """
    lost = _session_file(payload, "route-lost")
    if lost is None:
        raise ValueError("missing session identity")
    atomic_write_json(lost, {"nonce": nonce}, create_parent=False)
    _write_turn_path(payload, agent=AGENT_CODEX, native=True)
    _write_session_pending(path, payload, None)
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": NATIVE_TURN_INSTRUCTION,
        }
    }


@contextmanager
def _route_lock(path: Path) -> Iterator[None]:
    """Serialise the turn's marker updates: a new prompt and a late worker never interleave."""
    from ucode.os_compatibility.file_lock_cross_os import (
        acquire_exclusive_file_lock,
        release_file_lock,
    )

    with open(path.with_name(path.name + ".lock"), "a", encoding="utf-8") as handle:
        acquire_exclusive_file_lock(handle)
        try:
            yield
        finally:
            release_file_lock(handle)


def begin_async_route(payload: dict) -> str | None:
    """Reset the previous turn's state and mark this turn's decision pending under one lock.

    The reset (turn state and earlier turns' Codex task files) and the nonce replacement
    share the marker's lock, so a late worker's publication (which holds the same lock)
    cannot repin a turn whose reset already happened, and a worker that fails afterwards
    leaves no pin from an earlier turn. Doing the whole prompt-time reset here keeps the
    worker's publication from repeating it while it holds the same lock.
    """
    path = _route_pending_path()
    lost = _session_file(payload, "route-lost")
    if path is None or lost is None:
        return None
    nonce = os.urandom(8).hex()
    try:
        with _route_lock(path):
            _clear_previous_codex_tasks(payload)
            reset_turn(payload)
            _write_turn_path(payload, agent=AGENT_CODEX, native=False)
            lost.unlink(missing_ok=True)
            _write_session_pending(path, payload, {"nonce": nonce, "done": False})
    except (OSError, RuntimeError, ValueError):
        return None
    return nonce


def finish_async_route(
    payload: dict,
    model: str | None,
    rationale: str,
    *,
    agent: str,
    nonce: str,
    route_options=(),
    reasoning_effort: str | None = None,
) -> None:
    """Apply the decision (as the synchronous route would) and record its context.

    The nonce check, the turn-state writes, and the marker write happen under one lock that a new
    prompt's ``begin_async_route`` also takes, so a late worker for an earlier turn never touches
    the current turn: once a newer prompt has replaced the marker, the worker does nothing.
    """
    path = _route_pending_path()
    if path is None:
        return
    with suppress(OSError, RuntimeError, ValueError), _route_lock(path):
        state = _session_pending(path, payload)
        if route_lost(payload) or state is None or state.get("nonce") != nonce:
            return
        output = prompt_route_output(
            payload,
            model,
            rationale,
            agent=agent,
            route_options=route_options,
            reasoning_effort=reasoning_effort,
            turn_state_reset=False,
        )
        context = ((output or {}).get("hookSpecificOutput") or {}).get("additionalContext") or ""
        _write_session_pending(path, payload, {"nonce": nonce, "done": True, "context": context})


def await_route(payload: dict, timeout: float | None = None) -> dict | None:
    """Read this conversation's decision, waiting up to ``timeout`` while pending."""
    path = _route_pending_path()
    if path is None:
        return None
    deadline = time.monotonic() + (ROUTE_WAIT_SECONDS if timeout is None else timeout)
    while True:
        try:
            state = _session_pending(path, payload)
        except OSError:
            return None
        if state is None or state.get("done") or time.monotonic() >= deadline:
            return state if state is not None and state.get("done") else None
        time.sleep(0.05)


def route_pending(payload: dict) -> bool:
    """This conversation has a turn marker that no hook has consumed yet."""
    path = _route_pending_path()
    if path is None:
        return False
    try:
        return _session_pending(path, payload) is not None
    except OSError:
        # Unknown pending state must not route a root spawn independently.
        return True


def settle_route(payload: dict) -> dict | None:
    """Wait once and consume only this conversation's nonce-scoped decision."""
    path = _route_pending_path()
    if path is None or _session_digest(payload) is None:
        return None
    deadline = time.monotonic() + ROUTE_WAIT_SECONDS
    nonce = None
    while True:
        try:
            with _route_lock(path):
                if route_lost(payload):
                    return None
                state = _session_pending(path, payload)
                if state is None:
                    return None
                nonce = state.get("nonce") if nonce is None else nonce
                if not isinstance(nonce, str) or state.get("nonce") != nonce:
                    return None
                if state.get("done"):
                    _write_session_pending(path, payload, None)
                    return state
        except (OSError, RuntimeError, ValueError):
            return None
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    with suppress(OSError, RuntimeError, ValueError), _route_lock(path):
        if route_lost(payload):
            return None
        state = _session_pending(path, payload)
        if state is None or state.get("nonce") != nonce or not isinstance(nonce, str):
            return None
        if state.get("done"):
            _write_session_pending(path, payload, None)
            return state
        return {"lost": True, "instruction": _drop_lost_route(path, payload, nonce)}
    return None


def discard_route(payload: dict) -> None:
    """Drop only this conversation's pending decision."""
    path = _route_pending_path()
    if path is not None and _session_digest(payload) is not None:
        with suppress(OSError, RuntimeError, ValueError), _route_lock(path):
            _write_session_pending(path, payload, None)


def discard_route_after_wait(payload: dict) -> bool | dict:
    """Wait once for this conversation's decision, preserving newer turns and other sessions.

    Returns ``True`` when the decision is ready or none is pending, ``False`` when it
    cannot be applied, and a ``{"lost": True, "instruction": ...}`` dict when this
    caller declared the decision lost — the dict carries the turn's one-shot native
    instruction for the caller to deliver.
    """
    path = _route_pending_path()
    if path is None or _session_digest(payload) is None:
        return False
    deadline = time.monotonic() + ROUTE_WAIT_SECONDS
    nonce = None
    while True:
        try:
            with _route_lock(path):
                if route_lost(payload):
                    return False
                state = _session_pending(path, payload)
                if state is None:
                    return True
                nonce = state.get("nonce") if nonce is None else nonce
                if not isinstance(nonce, str) or state.get("nonce") != nonce:
                    return False
                if state.get("done"):
                    return True
        except (OSError, RuntimeError, ValueError):
            return False
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    with suppress(OSError, RuntimeError, ValueError), _route_lock(path):
        if route_lost(payload):
            return False
        state = _session_pending(path, payload)
        if state is None:
            return True
        if state.get("nonce") != nonce or not isinstance(nonce, str):
            return False
        if state.get("done"):
            return True
        return {"lost": True, "instruction": _drop_lost_route(path, payload, nonce)}
    return False


def deliver_route(payload: dict, *, agent: str) -> dict | None:
    """On the root's next tool call, hand the turn's delegate instruction over once.

    Children (they carry agent_id) and native decisions get nothing, and a user who turned the
    orchestrator off never waits. The marker is consumed, so the instruction is delivered at most
    once per turn. A decision this waiter declares lost delivers the native instruction once
    instead — claimed with the loss itself under the turn's lock — because the standing
    prompt hook suppressed its context for this turn's decision.
    """
    if payload.get("agent_id") or not _orchestrating(agent):
        return None
    settled = settle_route(payload)
    if settled is None:
        return None
    context = settled.get("context")
    if context:
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": context}}
    instruction = settled.get("instruction")
    if settled.get("lost") and isinstance(instruction, dict):
        return instruction
    return None


def _record_codex_prompt_root(payload: dict, agent: str) -> None:
    model = payload.get("model")
    if agent == AGENT_CODEX and not payload.get("agent_id") and isinstance(model, str):
        record_session_root_model(payload, model, agent=agent)


# The prompt-time route acts on this prompt's own decision. The prompt hook makes the
# routes:select call (reusing the first-prompt hold's recorded pick on its replay), records
# the decision synchronously here, and returns any turn instruction as this event's
# additionalContext; the spawn route hook reads the pinned pick instead of re-routing.
def prompt_route_output(
    payload: dict,
    model: str | None,
    rationale: str,
    *,
    agent: str,
    route_options=(),
    reasoning_effort: str | None = None,
    turn_state_reset: bool = True,
):
    """Act on this prompt's routing decision for the turn it answers.

    A pick at or above half the root's rate (or no pick) runs the turn as plain native: the turn
    is marked native for the mod and hooks, and the root gets one short instruction to do the
    work itself this turn. A cheaper pick is pinned for the turn's owner spawn and the root gets
    one short delegation instruction. Each new prompt starts from a clean turn state, so an
    earlier turn's path, pin, or owner count never carries over. The session's orchestrator
    setting is never written here; a user who turns the orchestrator off gets no routing at all.
    """
    if not feature_enabled(agent=agent):
        return None
    if codex_child_prompt(payload) or synthetic_prompt(payload):
        # A child's own prompt (Codex delivers a spawned child's brief as a UserPromptSubmit that
        # carries the child's agent_id and the root's session_id) or a background agent's
        # completion notice belongs to the current turn: keep its state and make no new route.
        return None
    # Every prompt starts a clean turn, so stale delegate state never outlives a disable.
    # The async worker passes turn_state_reset=False: begin_async_route already ran this
    # prompt-time reset under the same route lock, so the worker holds the lock only for
    # its own decision writes and the root's deliver poll waits on those alone.
    if turn_state_reset:
        if agent == AGENT_CODEX:
            _clear_previous_codex_tasks(payload)
        reset_turn(payload)
    if not _orchestrating(agent):
        _write_turn_path(payload, agent=agent, native=False)
        return None
    task_recorded = _remember_user_task(payload, agent=agent) if agent == AGENT_CLAUDE else True
    _record_codex_prompt_root(payload, agent)
    root, prices = _orchestrator_context(payload, agent)
    root_cost = _blended(prices, root) if root else None
    child = _blended(prices, model) if root_cost is not None and model else None
    skill = agent == AGENT_CLAUDE and (
        installed_skill_active(payload) or _prompt_invokes_installed_skill(payload)
    )
    # The caller's own agents direct the turn like an installed skill: the standing hook
    # already yields to their protocol, so a cheap pick never pins the whole task to one
    # model and their case-specific spawns keep their own routing and brief.
    caller = agent == AGENT_CLAUDE and (
        caller_agents_active(payload) or _prompt_targets_caller_agent(payload)
    )
    if (
        skill
        or caller
        or child is None
        or root_cost is None
        or child >= root_cost * PROMPT_ROUTE_MIN_SHARE
    ):
        # No delegated marker: the tool gate's guard only pays for a process start
        # on turns that actually carry the pinned owner.
        _write_turn_path(payload, agent=agent, native=True)
        if skill or caller:
            # The user's installed skill or caller agents own the session's spawns this turn.
            return None
        return _native_turn_output()
    # The turn's context carries the workflow with its bound owner contract, so
    # the root can put the contract in every child brief without waiting for a compaction.
    if agent == AGENT_CLAUDE:
        # Claude's delegate context never uses the full standing text (its cap is already
        # filled), so only the skill's readability is checked instead of building and
        # discarding the whole context; the compact workflow carries the turn.
        try:
            skills.skill_entrypoint(skill_directory(), agent).read_text(encoding="utf-8")
        except (OSError, UnicodeError, ValueError):
            # An unreadable or corrupt skill never activates a half-trusted workflow;
            # the instruction supersedes any delegation guidance the root already has.
            _write_turn_path(payload, agent=agent, native=True)
            return _native_turn_output()
        workflow = _compact_workflow_context()
        delivery = _answer_delivery_context()
    else:
        workflow = active_context(agent)
        if workflow is None:
            # An unreadable or corrupt skill never activates a half-trusted workflow;
            # the instruction supersedes any delegation guidance the root already has.
            _write_turn_path(payload, agent=agent, native=True)
            return _native_turn_output()
        delivery = ""
    if agent == AGENT_CODEX:
        task_recorded = _remember_user_task(payload, agent=agent)
    path = _session_file(payload, "pick")
    if path is None:
        # No session identity to pin for, so the turn cannot carry a pinned owner:
        # it runs native like every other keystone failure, with the instruction that
        # supersedes the standing delegation guidance for the turn.
        _write_turn_path(payload, agent=agent, native=True)
        return _native_turn_output()
    try:
        _write_private_text(
            path,
            json.dumps(
                {
                    "model": model,
                    "rationale": rationale,
                    "route_options": list(route_options),
                    "reasoning_effort": reasoning_effort
                    if isinstance(reasoning_effort, str) and reasoning_effort
                    else None,
                }
            ),
        )
    except OSError:
        # The pinned pick is the delegate turn's keystone: without it the turn runs native.
        reset_turn(payload)
        if agent == AGENT_CODEX:
            _discard_codex_task(payload)
        _write_turn_path(payload, agent=agent, native=True)
        return _native_turn_output()
    _write_turn_path(payload, agent=agent, native=False)
    if not task_recorded or not _mark_session(payload, "delegate"):
        # The delegate instruction promises an attach and a pin; a task or marker write
        # that failed to publish leaves both inert, so the turn runs native with no
        # leftover delegate state.
        reset_turn(payload)
        if agent == AGENT_CODEX:
            _discard_codex_task(payload)
        _write_turn_path(payload, agent=agent, native=True)
        return _native_turn_output()
    instruction = (
        PROMPT_DELEGATE_CONTEXT[agent]
        if brief_attachment_available(agent=agent)
        else PROMPT_FULL_BRIEF_CONTEXT[agent]
    )
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "\n\n".join(
                part
                for part in (
                    instruction + (CODEX_ONE_OWNER_NOTE if agent == AGENT_CODEX else ""),
                    workflow,
                    delivery,
                )
                if part
            ),
        }
    }


def _native_turn_output() -> dict:
    """The hook output telling the root this turn runs as plain native work."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": NATIVE_TURN_INSTRUCTION,
        }
    }


# The flags the Claude mod's spawn-rewrite gate reads (register.ts's reviewableSpawn);
# the owner-contract test compares this set with the mod's so neither side drifts alone.
BRIEF_ATTACHMENT_FLAGS = (
    "CLAUDE_CODE_AUTO_MODE_SERVER",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    "DISABLE_TELEMETRY",
    "DO_NOT_TRACK",
)


def brief_attachment_available(*, agent: str) -> bool:
    """Whether the spawn path can attach the verbatim request to the owner's brief.

    Only the Claude mod's brief rewrite is gated on server review and telemetry
    opt-outs (the same flags register.ts reads); the Codex spawn hook composes its brief
    unconditionally, so the flags never apply to a Codex turn. Under either flag the
    user's request stays preserved in the root's own prompt and the root writes the
    full brief itself.
    """
    if agent != AGENT_CLAUDE:
        return True
    flags = {flag: os.environ.get(flag) for flag in BRIEF_ATTACHMENT_FLAGS}
    if flags["CLAUDE_CODE_AUTO_MODE_SERVER"] == "1":
        return False
    if flags["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] or flags["DISABLE_TELEMETRY"]:
        return False
    return (flags["DO_NOT_TRACK"] or "").strip().lower() not in ("1", "true", "yes", "on")


def _compact_workflow_context() -> str:
    """The compact workflow with its file pointer, for deliveries that must fit Claude's cap."""
    try:
        directory = skill_directory()
        entrypoint = skills.skill_entrypoint(directory, AGENT_CLAUDE)
        pointer = (
            f"Skill directory: {directory}. Full workflow file: {entrypoint.name} in that "
            "directory."
        )
    except (OSError, ValueError):
        return COMPACT_WORKFLOW
    return f"{pointer}\n\n{COMPACT_WORKFLOW}"


def _answer_delivery_context() -> str:
    marker = session_env_path().parent / claude_answer_delivery.CAPABILITY_FILE
    if marker.is_file():
        return claude_answer_delivery.AVAILABLE_CONTEXT
    return claude_answer_delivery.UNAVAILABLE_CONTEXT


def _orchestrating(agent: str) -> bool:
    state = _SPAWN_STATE.get()
    key = f"orchestrating:{agent}"
    if state is not None and key in state:
        return state[key]
    result = _read_orchestrating(agent)
    if state is not None:
        state[key] = result
    return result


def _read_orchestrating(agent: str) -> bool:
    """The session's current orchestrator setting, including the user's session controls.

    Every orchestrated path checks this, so a user who turns the orchestrator off gets
    no orchestrated behavior; unreadable controls count as off.
    """
    from ucode.smart_routing import session_env as controls

    try:
        controls.session_env_path()
        environment = controls.effective_environment(agent=agent, strict=True)
    except RuntimeError as error:
        logging.getLogger(__name__).debug(
            "Smart Router session controls unavailable (%s)", type(error).__name__
        )
        return False
    except (OSError, UnicodeError, ValueError) as error:
        _log_state_failure("session controls read", error)
        return False
    return environment.get(ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR) == "1"


def _delegating_turn(payload: dict, agent: str) -> bool:
    state = _SPAWN_STATE.get()
    key = f"delegating:{agent}"
    if state is not None and key in state:
        return state[key]
    result = _read_delegating_turn(payload, agent)
    if state is not None:
        state[key] = result
    return result


def _read_delegating_turn(payload: dict, agent: str) -> bool:
    """This turn was routed to a delegated owner while the orchestrator is on."""
    if not _orchestrating(agent) or (agent == AGENT_CLAUDE and caller_agents_active(payload)):
        return False
    marker = _delegation_marker(payload)
    if marker is None:
        return False
    try:
        state = json.loads(marker.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError, ValueError) as error:
        _log_state_failure("delegation marker read", error)
        return False
    return isinstance(state, dict) and state.get("delegate") is True


def owner_task_digest(payload: dict) -> str | None:
    path = _session_file(payload, "task")
    if path is None:
        return None
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return None
    except OSError as error:
        _log_state_failure("task identity read", error)
        return None


def pinned_pick(
    payload: dict, *, agent: str, request_cache: dict[str, str | None] | None = None
) -> RoutingDecision | None:
    """The prompt-time pick an owner spawn uses instead of re-routing.

    The route options ride along so the pinned decision keeps the exact-launch metadata
    the router's own decision would have carried.
    """
    from ucode.smart_routing import routing

    roles = spawn_roles(payload)
    if payload.get("agent_id") or (roles and any(role != "worker" for role in roles)):
        # Child spawns and any spawn that names a non-worker role — explorer,
        # reviewer, or a caller agent — choose their own routing; only the owner
        # worker and a spawn that names no role reuse the delegated decision.
        return None
    if installed_skill_active(payload):
        # A skill invoked mid-turn directs the session's own spawns; the turn's pin
        # must not override it.
        return None
    if not _delegating_turn(payload, agent):
        return None
    path = _session_file(payload, "pick")
    if path is None:
        return None
    try:
        pick = json.loads(path.read_text(encoding="utf-8"))
        model = pick.get("model") if isinstance(pick, dict) else None
        if not isinstance(model, str) or not model:
            return None
        if "task_sha256" in pick:
            if pick["task_sha256"] != owner_task_digest(payload):
                return None
            task_path = _session_file(payload, "task")
            if agent == AGENT_CLAUDE and (
                task_path is None
                or not _claude_request_matches(
                    payload, task_path.read_text(encoding="utf-8").strip(), request_cache
                )
            ):
                return None
        effort = pick.get("reasoning_effort")
        if effort is not None and (
            not isinstance(effort, str) or effort not in routing.ROUTER_EFFORT_LEVELS
        ):
            return None
        options = pick.get("route_options")
        if options is None:
            options = []
        if not isinstance(options, list):
            return None
        parsed_options = []
        for option in options:
            if isinstance(option, dict):
                name, hint = option.get("model"), option.get("harness")
            elif isinstance(option, list) and len(option) == 2:
                name, hint = option
            else:
                return None
            if (
                not isinstance(name, str)
                or not name
                or (hint is not None and not isinstance(hint, str))
            ):
                return None
            parsed_options.append((name, hint))
        route_options = tuple(parsed_options)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError, TypeError) as error:
        _log_state_failure("owner pin read", error)
        return None
    return routing.RoutingDecision(
        model=model,
        rationale=str(pick.get("rationale") or ""),
        route_options=route_options,
        reasoning_effort=effort,
    )


def record_owner_pick(
    payload: dict,
    decision: RoutingDecision,
    *,
    agent: str,
    task_sha256: str | None = None,
    request_cache: dict[str, str | None] | None = None,
) -> RoutingDecision | None:
    """Publish one complete owner pick, replacing only a verified obsolete task's pick."""
    tool_input = payload.get("tool_input")
    if (
        not isinstance(tool_input, dict)
        or payload.get("agent_id")
        or tool_input.get("subagent_type") != "ug-smart-router:worker"
        or (agent == AGENT_CLAUDE and not task_sha256)
        or not _delegating_turn(payload, agent)
    ):
        return None
    path = _session_file(payload, "pick")
    if path is None:
        return None
    try:
        with path.with_name(path.name + ".lock").open("a+") as lock:
            acquire_exclusive_file_lock(lock)
            try:
                if task_sha256 is not None and task_sha256 != owner_task_digest(payload):
                    return None
                previous = pinned_pick(payload, agent=agent, request_cache=request_cache)
                if previous is not None:
                    return previous
                try:
                    stale = json.loads(path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    stale = None
                value = {
                    "model": decision.model,
                    "rationale": decision.rationale,
                    "route_options": decision.route_options,
                    **(
                        {"reasoning_effort": decision.reasoning_effort}
                        if decision.reasoning_effort
                        else {}
                    ),
                    **({"task_sha256": task_sha256} if task_sha256 else {}),
                }
                if stale is not None:
                    old_digest = stale.get("task_sha256") if isinstance(stale, dict) else None
                    if (
                        not isinstance(old_digest, str)
                        or not task_sha256
                        or old_digest == task_sha256
                    ):
                        return None
                atomic_write_json(path, value, create_parent=False)
                return decision
            finally:
                release_file_lock(lock)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        _log_state_failure("owner pin write", error)
        return None


# Beyond this bound, an unverified request withholds the brief rather than reusing stale state.
_MAX_CLAUDE_TRANSCRIPT_SCAN_BYTES = 8 * 1024 * 1024


def _latest_full_claude_request(
    payload: dict, request_cache: dict[str, str | None] | None = None
) -> str | None:
    """Find the latest complete user request, reading each transcript block at most once."""
    from ucode.smart_routing import claude_routing

    if request_cache is not None and "latest" in request_cache:
        return request_cache["latest"]

    def remember(value: str | None) -> str | None:
        if request_cache is not None:
            request_cache["latest"] = value
        return value

    path = payload.get("transcript_path") or claude_routing._session_transcript_path(
        payload.get("session_id")
    )
    if not isinstance(path, str) or not path:
        return remember(None)
    latest = None
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            lower_bound = max(0, position - _MAX_CLAUDE_TRANSCRIPT_SCAN_BYTES)
            fragments: list[bytes] = []
            while position > lower_bound:
                start = max(lower_bound, position - claude_routing.TRANSCRIPT_TAIL_BYTES)
                handle.seek(start)
                lines = handle.read(position - start).split(b"\n")
                position = start
                if len(lines) == 1:
                    fragments.append(lines[0])
                    continue
                complete = b"".join([lines[-1], *reversed(fragments)])
                for line in [complete, *reversed(lines[1:-1])]:
                    text = claude_routing._user_message_text(line.decode("utf-8", errors="replace"))
                    if text is claude_routing._STOP_SCAN:
                        return remember(None)
                    if isinstance(text, str) and text:
                        latest = text
                        break
                if latest is not None:
                    break
                fragments = [lines[0]]
            else:
                if lower_bound == 0 and fragments:
                    text = claude_routing._user_message_text(
                        b"".join(reversed(fragments)).decode("utf-8", errors="replace")
                    )
                    if isinstance(text, str) and text:
                        latest = text
    except FileNotFoundError:
        return remember(None)
    except OSError as error:
        _log_state_failure("transcript read", error)
        return remember(None)
    return remember(latest)


def _claude_request_matches(
    payload: dict, task: str, request_cache: dict[str, str | None] | None = None
) -> bool:
    from ucode.smart_routing import claude_routing

    normalized = claude_routing._classify_text(task)
    latest = _latest_full_claude_request(payload, request_cache)
    # Without a transcript there is no evidence that the remembered task is stale,
    # so the attach proceeds; a transcript that exists but cannot be read leaves the
    # task unverified, so the attach is skipped instead.
    if latest is None:
        return not payload.get("transcript_path")
    return isinstance(normalized, str) and latest == normalized


def with_verbatim_brief(
    payload: dict, *, agent: str, request_cache: dict[str, str | None] | None = None
) -> dict:
    """The spawn payload with the current request prepended to the root's short note.

    Only owner spawns on an orchestrated delegating turn are composed; the router and the child
    both see the composed brief. With the orchestrator off, on native turns, and for explorer
    spawns, spawns without a plaintext assignment, or briefs that already contain the request,
    the payload is unchanged.
    """
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return payload
    if installed_skill_active(payload):
        # A skill invoked mid-turn owns the session's spawns; their briefs stay as
        # the skill directs instead of carrying the user's task.
        return payload
    if payload.get("agent_id") or not _delegating_turn(payload, agent):
        # A child shares the root's session id; its own briefs carry only its own note.
        return payload
    if _is_explorer_spawn(payload):
        return payload
    fields = ("prompt",) if agent == AGENT_CLAUDE else _ASSIGNMENT_FIELDS
    field = next(
        (
            name
            for name in fields
            if isinstance(tool_input.get(name), str) and tool_input[name].strip()
        ),
        None,
    )
    path = _codex_task_file(payload) if agent == AGENT_CODEX else _session_file(payload, "task")
    if field is None or path is None:
        return payload
    try:
        task = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return payload
    except (OSError, UnicodeError) as error:
        _log_state_failure("task read", error)
        return payload
    note = tool_input[field].strip()
    if not task or note.startswith(task):
        # A brief that already carries the request — verbatim or leading its text —
        # is never prefixed again.
        return payload
    from ucode.smart_routing import routing

    if agent == AGENT_CLAUDE and not _claude_request_matches(payload, task, request_cache):
        return payload
    if routing.plaintext_string(note) is None:
        # An encrypted assignment must reach the child exactly as addressed; prepending
        # the task would break the token match the child relies on.
        return payload
    # The task stays published for the whole turn: a follow-up owner after a failed first
    # owner re-reads the same request, and the next prompt's _clear_previous_codex_tasks
    # clears the file once the turn is over.
    if note.startswith(f"{task}\n\n{VERBATIM_BRIEF_NOTE} "):
        return payload
    brief = f"{task}\n\n{VERBATIM_BRIEF_NOTE} {note}"
    return {**payload, "tool_input": {**tool_input, field: brief}}


def deny_output(reason: str) -> dict:
    """A PreToolUse response refusing the call with ``reason``."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


# Measured routed-child token mix (cached reads dominate); a candidate must be strictly cheaper
# than the root on this blend. ponytail: one fixed mix for every task; per-task mixes if it flips.
_CHILD_MIX = (
    ("cache_read", Decimal("0.85")),
    ("cache_write_5m", Decimal("0.10")),
    ("output", Decimal("0.05")),
)
# A per-session diagnostic tail beside the session's other orchestrator state, bounded
# per write and removed at SessionEnd with the rest.
_EXPLORER_FILTER_MAX_ENTRIES = 256
# Explorers read heavily, so a candidate must cost at most this share of the root.
EXPLORER_MAX_ROOT_SHARE = Decimal("0.20")


def blended_child_rate(price) -> Decimal | None:
    """USD per million tokens of a child run on ``price``; None when a blended class has no rate."""
    total = Decimal(0)
    for field, weight in _CHILD_MIX:
        rate = getattr(price, field)
        if rate is None and field == "cache_write_5m":
            # The endpoint-rates API publishes no cache-creation rate for some served
            # models; those tokens bill at the input rate.
            rate = price.input
        if rate is None:
            return None
        total += weight * rate
    return total


def _record_explorer_filter(payload: dict, offered: list[str], fallback: bool) -> None:
    # A per-session debug tail beside the session's other state, like the spawn
    # history: only the most recent spawns matter, so the rewrite keeps the log
    # bounded on long sessions, and SessionEnd removes it with the rest.
    path = _session_file(payload, "explorer-filter")
    if path is None:
        return
    try:
        entry = json.dumps(
            {
                "session_id": payload.get("session_id"),
                "tool_use_id": payload.get("tool_use_id"),
                "offered": offered,
                "fallback_root_model": fallback,
            }
        )
        with path.with_name(path.name + ".lock").open("a+") as lock:
            acquire_exclusive_file_lock(lock)
            try:
                try:
                    entries = path.read_text(encoding="utf-8").splitlines()
                except FileNotFoundError:
                    entries = []
                entries.append(entry)
                _write_private_text(path, "\n".join(entries[-_EXPLORER_FILTER_MAX_ENTRIES:]) + "\n")
            finally:
                release_file_lock(lock)
    except (OSError, RuntimeError, TypeError, ValueError) as error:
        _log_state_failure("explorer filter log", error)
        return


_SCRIPT_TOKENS = re.compile(
    r"""(?P<comment>//[^\n]*|/\*[\s\S]*?\*/)"""
    r"""|(?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
    r"""|(?P<name>[A-Za-z_$][\w$]*)|(?P<symbol>[{}\[\](),:=])"""
)


def _script_spawn_roles(text: str) -> list[str]:
    tokens = [
        (match.lastgroup, match.group())
        for match in _SCRIPT_TOKENS.finditer(text)
        if match.lastgroup != "comment"
    ]
    roles = []
    for index, token in enumerate(tokens):
        if token != ("name", "spawn_agent") or [
            value for _, value in tokens[index + 1 : index + 3]
        ] != ["(", "{"]:
            continue
        stack = ["{"]
        for position in range(index + 3, len(tokens)):
            kind, value = tokens[position]
            if value in ("{", "[", "("):
                stack.append(value)
            elif value in ("}", "]", ")"):
                if not stack or {"}": "{", "]": "[", ")": "("}[value] != stack.pop():
                    break
                if not stack:
                    break
            elif (
                len(stack) == 1
                and kind in ("name", "string")
                and value.strip("\"'") in ("agent_type", "subagent_type")
            ):
                if (
                    position
                    and tokens[position - 1][1] in ("{", ",")
                    and len(tokens) > position + 2
                ):
                    separator, role = tokens[position + 1], tokens[position + 2]
                    if separator[1] == ":" and role[0] == "string":
                        name = role[1][1:-1]
                        if re.fullmatch(r"[\w:.-]+", name):
                            roles.append(name.rsplit(":", 1)[-1].lower())
    return roles


def spawn_roles(payload: dict) -> list[str]:
    """Role names a spawn requests: its role fields, or a code-mode ``exec`` script's text.

    Free text in a prompt or message is never scanned — a pasted diff that mentions
    ``agent_type: "reviewer"`` must not turn a worker into a reviewer.
    """
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        roles = []
        for field in ("subagent_type", "agent_type"):
            value = tool_input.get(field)
            if isinstance(value, str) and value.strip():
                roles.append(value.rsplit(":", 1)[-1].strip().lower())
        return roles
    try:
        text = tool_input if isinstance(tool_input, str) else json.dumps(tool_input)
    except (TypeError, ValueError):
        return []
    return _script_spawn_roles(text)


def _keeps_routed_model(payload: dict) -> bool:
    """A reviewer spawn keeps the router's pick on the full menu: its model is fixed by routing.

    A spawn's own ``model`` field is not a pin: Codex roots fill it on every spawn.
    """
    return "reviewer" in spawn_roles(payload)


def _is_explorer_spawn(payload: dict) -> bool:
    roles = spawn_roles(payload)
    return bool(roles) and all(role in ("explorer", "explore") for role in roles)


def explorer_route_models(payload: dict, models: list[str], *, agent: str) -> list[str]:
    """Offer an explorer spawn only models whose child run is cheap next to the root.

    Owner and reviewer spawns and unknown prices keep ``models``. An empty filtered menu
    keeps the explorer on the session's root model.
    """
    if not _is_explorer_spawn(payload) or installed_skill_active(payload):
        # A skill invoked mid-turn owns the session's spawns; their menus stay as the
        # skill directs instead of the delegation gates' price filter.
        return models
    if not _delegating_turn(payload, agent):
        return models
    root, prices = _orchestrator_context(payload, agent)
    root_cost = _blended(prices, root) if root else None
    if not root or not prices or root_cost is None:
        return models
    limit = root_cost * EXPLORER_MAX_ROOT_SHARE
    cheaper = [
        model
        for model in models
        if (child := _blended(prices, model)) is not None and child <= limit
    ]
    if not cheaper:
        # No candidate meets the hard cap, so the explorer stays on the session's
        # own model instead of routing to an over-cap one.
        _record_explorer_filter(payload, [], fallback=True)
        return []
    _record_explorer_filter(payload, cheaper, fallback=False)
    return cheaper


def explorer_root_pick(payload: dict, models: list[str], *, agent: str) -> RoutingDecision | None:
    """The session's root model for an explorer whose filtered menu came back empty.

    An empty menu would make the router return no decision, leaving the explorer on
    whatever model it asked for; the filter promises the session's own model instead.
    """
    from ucode.smart_routing import routing

    if models or not _is_explorer_spawn(payload) or not _delegating_turn(payload, agent):
        return None
    root = _session_root_model(payload, agent)
    return (
        routing.RoutingDecision(model=root, rationale="Explorer stays on the session model")
        if root
        else None
    )


def _session_root_model(payload: dict, agent: str) -> str:
    """The native current selection, or the recorded/launch model for older callers."""

    def resolve(model: str, environment: dict) -> str:
        if agent != AGENT_CLAUDE:
            return model
        if model == "ug-auto" or model.startswith("ug-auto-"):
            return ""
        from ucode.agents.claude import resolve_picker_model_id

        return resolve_picker_model_id(model, environment)

    selected = payload.get("root_model")
    if isinstance(selected, str) and selected.strip():
        return resolve(selected.strip(), dict(os.environ))
    path = _session_file(payload, "root-model")
    if path is not None:
        try:
            model = path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            model = ""
        except (OSError, UnicodeError) as error:
            _log_state_failure("root record read", error)
            model = ""
        if model:
            return resolve(model, dict(os.environ))
    try:
        source = effective_environment(None, agent=agent)
    except (OSError, RuntimeError, UnicodeError, ValueError) as error:
        _log_state_failure("root environment read", error)
        return ""
    return resolve(source.get(SMART_ROUTER_ORCHESTRATOR_ROOT_MODEL_ENV_VAR, "").strip(), source)


def _price_cache_path(payload: dict, agent: str) -> Path | None:
    from ucode.smart_routing import pricing

    try:
        # The per-call workspace key outranks the launch-time cache path: on a host that
        # serves several workspaces, a selector change mid-session must price with the
        # new workspace's rates, not the ones the launch recorded. A workspace with no
        # recorded rates yet falls back to the launch cache — its rates are the best
        # known for the session.
        workspace = payload.get("_orchestrator_workspace")
        if isinstance(workspace, str) and workspace.strip():
            per_workspace = pricing.price_cache_path(session_env_path().parent, workspace)
            if per_workspace.is_file():
                return per_workspace
        source = effective_environment(None, agent=agent)
        configured = source.get(SMART_ROUTER_ORCHESTRATOR_PRICE_CACHE_ENV_VAR, "").strip()
        if configured:
            return Path(configured)
    except (OSError, RuntimeError, UnicodeError, ValueError):
        return None
    return None


def _orchestrator_context(payload: dict, agent: str) -> tuple[str, dict]:
    """The live root model and available prices for this session."""
    from ucode.smart_routing import pricing

    root = _session_root_model(payload, agent)
    cache = _price_cache_path(payload, agent)
    prices = pricing.read_price_cache(cache) if cache is not None else {}
    return root, {key: _quantized_price(price) for key, price in (prices or {}).items()}


# Live rates arrive with float noise (0.1499995 for 0.15); a share exactly on a gate
# line must compare cleanly, so each per-million price is rounded on read.
_PRICE_QUANTUM = Decimal("0.000001")
_PRICE_FIELDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")


def _quantized_price(price):
    return replace(
        price,
        **{
            field: rate.quantize(_PRICE_QUANTUM)
            for field in _PRICE_FIELDS
            if isinstance(rate := getattr(price, field), Decimal)
        },
    )


def _blended(prices: dict, model: str):
    """The model's blended child-mix rate, or None when its price is unknown."""
    from ucode.smart_routing import pricing

    price = prices.get(pricing.model_key(model))
    return None if price is None else blended_child_rate(price)


def selective_decline(payload: dict, model: str, *, agent: str) -> str | None:
    """A reviewer pick at or above the root's rate is the root's own model, so the
    root reviews natively instead of paying for a second copy. Other spawns are never declined.
    """
    if "reviewer" not in spawn_roles(payload) or installed_skill_active(payload):
        # A skill invoked mid-turn owns the session's spawns; its reviewer is never
        # declined for price while the skill's delegation rules supersede orchestration.
        return None
    if not _delegating_turn(payload, agent):
        return None
    root, prices = _orchestrator_context(payload, agent)
    if not root:
        return None
    if agent == AGENT_CLAUDE:
        from ucode.agents.claude import resolve_picker_model_id

        model = resolve_picker_model_id(model, dict(os.environ))
    root_cost = _blended(prices, root)
    child = _blended(prices, model)
    if child is None or root_cost is None:
        # A missing child price does not establish that the reviewer costs more
        # than the root, so the spawn keeps the router's pick.
        return None
    if child < root_cost:
        return None
    return SELECTIVE_DECLINE_REASON


def _mark_session(payload: dict, flag: str) -> bool:
    """Record a session flag; False when the marker could not be published."""
    marker = _delegation_marker(payload)
    if marker is None:
        return False
    try:
        state = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
        state = state if isinstance(state, dict) else {}
        state[flag] = True
        atomic_write_json(marker, state, create_parent=False)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def prompt_route_active(agent: str) -> bool:
    """Whether this session's prompts get the prompt-time routing decision.

    V2 routing owns the root's prompt, so only a V2 session with the orchestrator on
    makes the prompt-time router call. Everywhere else (subagent-only sessions, the
    orchestrator off at launch or in the session controls) the prompt hook makes no
    router call, and the orchestrator's standing context covers the prompt instead.
    """
    try:
        from ucode.smart_routing import session_env as controls

        environment = controls.effective_environment(agent=agent)
    except (OSError, RuntimeError, UnicodeError, ValueError):
        return False
    if environment.get(ENABLE_SMART_ROUTER_ORCHESTRATOR_ENV_VAR) != "1":
        return False
    return first_prompt_routing_enabled(environment, agent=agent)


def hook_output(payload: object, *, agent: str) -> dict | None:
    if not isinstance(payload, dict) or payload.get("agent_id"):
        return None
    event = payload.get("hook_event_name")
    if agent == AGENT_CLAUDE and (
        event == "SessionEnd" or (event == "SessionStart" and payload.get("source") != "compact")
    ):
        with suppress(RuntimeError):
            _remove_state_file(session_env_path().parent / TURN_NATIVE_MARKER)
    if agent == AGENT_CODEX and event == "SessionStart" and payload.get("source") != "compact":
        task = _session_file(payload, "task")
        if task is not None:
            suffix = task.name.removeprefix("orchestrator-task-")
            for path in task.parent.glob(f"orchestrator-task-*-{suffix}"):
                _remove_state_file(path)
            marker = _session_file(payload, "turn-native")
            if marker is not None:
                _remove_state_file(marker)
        return None
    if event == "SessionEnd":
        task = _session_file(payload, "task")
        if task is not None:
            suffix = task.name.removeprefix("orchestrator-task-")
            if agent == AGENT_CODEX:
                marker = _session_file(payload, "turn-native")
                if marker is not None:
                    _remove_state_file(marker)
                for path in task.parent.glob(f"orchestrator-task-*-{suffix}"):
                    _remove_state_file(path)
            for kind in (
                "task",
                "pick",
                "delegated",
                "root-model",
                "spawned-tool-uses",
                "explorer-filter",
            ):
                path = _session_file(payload, kind)
                if path is not None:
                    _remove_state_file(path)
                    if kind in ("pick", "spawned-tool-uses", "explorer-filter"):
                        _remove_state_file(path.with_name(path.name + ".lock"))
            for marker in task.parent.glob(f"orchestrator-mod-route-*-{suffix}"):
                _remove_state_file(marker)
        return None
    if event == "UserPromptSubmit":
        if agent == AGENT_CLAUDE:
            _remember_user_task(payload, agent=agent)
        elif agent == AGENT_CODEX and not synthetic_prompt(payload):
            _clear_previous_codex_tasks(payload)
            # A route publication for this prompt owns the task write; the standing hook
            # publishes the task only when no publication holds it.
            prompt = payload.get("prompt")
            task = _codex_task_file(payload) if isinstance(prompt, str) else None
            if (
                not isinstance(prompt, str)
                or task is None
                or not task.is_file()
                or task.read_text(encoding="utf-8") != prompt
            ):
                _remember_user_task(payload, agent=agent)
            _record_codex_prompt_root(payload, agent)
    elif not (
        event == "SessionStart"
        and (
            payload.get("source") == "compact"
            or (agent == AGENT_CLAUDE and payload.get("source") == "resume")
        )
    ):
        return None
    note = _claude_resume_note(payload) if agent == AGENT_CLAUDE else ""
    if event == "SessionStart" and payload.get("source") == "resume":
        # Claude can discard SessionStart context on rewind; deliver it with the next prompt.
        return None
    context = DISABLED_CONTEXT
    # Only the active workflow gets a reminder; the off, installed-skill and caller-agent
    # texts are sent once.
    remind = False
    if enabled(agent=agent):
        skill = agent == AGENT_CLAUDE and (
            installed_skill_active(payload)
            or (event == "UserPromptSubmit" and _prompt_invokes_installed_skill(payload))
        )
        context = active_context(agent)
        if context is None:
            return None
        # The transcript/skill checks stay behind the readable-workflow gate: an
        # unreadable skill never pays for a scan.
        skill = agent == AGENT_CLAUDE and (
            installed_skill_active(payload)
            or (event == "UserPromptSubmit" and _prompt_invokes_installed_skill(payload))
        )
        caller_agents = agent == AGENT_CLAUDE and not skill and caller_agents_active(payload)
        remind = True
        yielding = skill
        if agent == AGENT_CLAUDE:
            if skill:
                context = INSTALLED_SKILL_CONTEXT
                remind = False
            elif caller_agents:
                context = CALLER_AGENTS_CONTEXT
                remind = False
                yielding = True
            elif event == "UserPromptSubmit" and _prompt_targets_caller_agent(payload):
                # A prompt names the caller's agent before any spawn is recorded; the
                # turn-scoped notice claims no session state the next prompt retracts.
                context = CALLER_AGENT_MENTION_CONTEXT
                remind = False
                yielding = True
        if (
            event == "UserPromptSubmit"
            and not yielding
            and not synthetic_prompt(payload)
            and prompt_route_active(agent)
        ):
            return None
        if agent == AGENT_CLAUDE:
            # Answer delivery concerns the output surface, so it applies under a skill too.
            context = f"{_answer_delivery_context()}\n\n{context}"
        if (
            not skill
            and not caller_agents
            and event == "SessionStart"
            and payload.get("source") == "compact"
            and native_turn(payload, agent=agent)
        ):
            # A compaction inside a native turn must not re-teach delegation: the turn-scoped
            # instruction supersedes the standing guidance again, over the compact workflow
            # on Claude, whose standing context already fills CLAUDE_ADDITIONAL_CONTEXT_LIMIT.
            # Caller-owned sessions keep their step-aside instead: re-delivering the
            # native-turn instruction would re-teach delegation over the caller's protocol.
            if agent == AGENT_CLAUDE:
                context = (
                    f"{_answer_delivery_context()}\n\n{NATIVE_TURN_INSTRUCTION}\n\n"
                    f"{_compact_workflow_context()}"
                )
            else:
                context = f"{context}\n\n{NATIVE_TURN_INSTRUCTION}"
    if agent == AGENT_CLAUDE:
        return claude_hook_output(payload, f"{note}{context}", remind=remind)
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}


def claude_hook_output(payload: dict, context: str, *, remind: bool = False) -> dict | None:
    """Claude hook output for ``context``; a reminder or None when the model already has it.

    Each copy stays in the conversation until compaction, so a prompt repeats the context only
    when the transcript shows this exact context was not delivered since the last compaction.
    With ``remind``, the prompt gets a one-line reminder instead, which keeps nudging the root
    to delegate. The id line survives the 2K preview Claude keeps of hook output over its
    10,000-character cap; the reminder's marker never counts as a delivery.
    """
    event = payload.get("hook_event_name")
    context_id = hashlib.sha256(context.encode("utf-8")).hexdigest()[:12]
    if event == "UserPromptSubmit" and context_id == _delivered_context_id(
        payload.get("transcript_path")
    ):
        if not remind:
            return None
        context = f"{REMINDER_ID_PREFIX}{context_id}] {CLAUDE_REMINDER}"
    else:
        context = f"{CONTEXT_ID_PREFIX}{context_id}]\n{context}"
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}


def _delivered_context_id(transcript_path: object) -> str | None:
    """Id of the newest delivered context on the active branch since the last compaction."""
    replied = False
    for entry in claude_transcript.active_branch(transcript_path, TRANSCRIPT_TAIL_BYTES):
        kind = entry.get("type")
        if kind == "assistant" and not entry.get("isSidechain"):
            replied = True
        elif kind == "system" and entry.get("subtype") == "compact_boundary":
            return None
        elif kind == "attachment" and isinstance(attachment := entry.get("attachment"), dict):
            context_id = _attachment_context_id(attachment)
            # Claude discards a blocked prompt's context, so a prompt's copy counts only once
            # a reply follows it. A SessionStart copy stays in the conversation either way.
            if context_id is not None and (
                replied or attachment.get("hookEvent") == "SessionStart"
            ):
                return context_id
    return None


def strip_context_id(context: str) -> str:
    """``context`` without the delivery id and per-launch epoch metadata."""
    match = _CONTEXT_ID_PATTERN.match(context)
    if match is None:
        return context
    return re.sub(r"\AResume epoch: [0-9a-f]{12}\.\n", "", context[match.end() + 1 :], count=1)


def _attachment_context_id(attachment: dict) -> str | None:
    if attachment.get("type") != "hook_additional_context":
        return None
    content = attachment.get("content")
    for text in content if isinstance(content, list) else []:
        if isinstance(text, str) and (match := _CONTEXT_ID_PATTERN.search(text)):
            return match.group(1)
    return None


def clear_session_root_model(payload: dict, *, agent: str) -> None:
    """Discard a previous launch's root before this launch selects one."""
    path = _session_file(payload, "root-model")
    if path is not None:
        _remove_state_file(path)


def record_codex_first_prompt_decision(
    session_id: str | None, prompt: str, decision: RoutingDecision | None
) -> None:
    """Publish the interposer's first decision without retaining the prompt text."""
    if not _orchestrating(AGENT_CODEX):
        return
    path = _session_file({"session_id": session_id}, "first-prompt-decision")
    if path is None:
        return
    state = {
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "model": decision.model if decision else None,
        "rationale": decision.rationale if decision else "",
        "route_options": list(decision.route_options) if decision else [],
    }
    with suppress(OSError, RuntimeError, ValueError), _route_lock(path):
        _write_private_text(path, json.dumps(state))


# The routing-file helper runs in its client's process, which has no conversation id, so its
# handoff rides a single per-launch slot beside the session controls.
# Each conversation the routing-file helper serves gets its own handoff beside the
# session controls, so one conversation's decision is never consumed or overwritten by
# another serving the same launch.
_FIRST_PROMPT_DECISION_EXTERNAL = "orchestrator-first-prompt-decision-external"


def _legacy_first_prompt_decision_path() -> Path | None:
    """The unscoped handoff slot a routing-file client predating the contract uses."""
    with suppress(RuntimeError):
        return session_env_path().parent / _FIRST_PROMPT_DECISION_EXTERNAL
    return None


def _external_first_prompt_decision_path(payload: dict) -> Path | None:
    """The conversation-scoped handoff slot this payload's session reads."""
    session = payload.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    with suppress(RuntimeError):
        return session_env_path().parent / (
            _FIRST_PROMPT_DECISION_EXTERNAL
            + "-"
            + hashlib.sha256(session.encode("utf-8")).hexdigest()[:16]
        )
    return None


def record_external_first_prompt_decision(
    prompt: str, decision: RoutingDecision | None, conversation: str | None
) -> None:
    """Publish the routing-file helper's first decision without retaining the prompt text.

    The app-server client's helper is the launch's first-prompt router for one
    conversation, so its selection — including a failed one — is that conversation's
    handoff: the prompt hook reuses it instead of selecting the same prompt a second
    time. A helper without a conversation identity — a routing-file client predating the
    versioned contract — keeps one routing owner through the legacy single handoff.
    """
    if not _orchestrating(AGENT_CODEX):
        return
    if isinstance(conversation, str) and conversation:
        with suppress(RuntimeError):
            path = session_env_path().parent / (
                _FIRST_PROMPT_DECISION_EXTERNAL
                + "-"
                + hashlib.sha256(conversation.encode("utf-8")).hexdigest()[:16]
            )
    else:
        with suppress(RuntimeError):
            path = session_env_path().parent / _FIRST_PROMPT_DECISION_EXTERNAL
    state = {
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "model": decision.model if decision else None,
        "rationale": decision.rationale if decision else "",
        "route_options": list(decision.route_options) if decision else [],
    }
    with suppress(OSError, RuntimeError, ValueError), _route_lock(path):
        _write_private_text(path, json.dumps(state))


def _first_prompt_decision_matches(state: object, prompt: str) -> bool:
    return (
        isinstance(state, dict)
        and state.get("prompt_sha256") == hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        and (state.get("model") is None or isinstance(state.get("model"), str))
        and isinstance(state.get("rationale"), str)
        and isinstance(state.get("route_options"), list)
    )


def prompt_route_claim(payload: dict, *, agent: str) -> bool:
    """Claim this prompt event's routing call; False when a duplicate hook already made it.

    Duplicate hook registrations fire for the same prompt event, so the claim is keyed on the
    session, the prompt, and that event's turn identity (the hook's turn id, else the transcript's
    size when the prompt arrives). A prompt submitted again is a new event: it routes again and
    starts a fresh turn. Without any turn identity every invocation routes.
    """
    digest = _prompt_claim_digest(payload)
    claim = _session_file(payload, f"prompt-routed-{digest[:16]}") if digest else None
    if digest is not None and claim is not None:
        try:
            with claim.open("x", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
        except FileExistsError:
            held = _session_file(payload, f"prompt-held-{digest[:16]}")
            if held is None:
                return False
            try:
                held.unlink()  # the held prompt's replay: exactly one hook claims it
            except OSError:
                return False
        except OSError:
            pass
    if agent == AGENT_CLAUDE:
        _write_turn_path(payload, agent=agent, native=False)
    return True


def record_held_prompt_pick(payload: dict, model: str) -> None:
    """Keep the first-prompt hold's selection for the replayed prompt's route.

    The hold already routed this prompt once; the replayed event reuses that
    selection instead of paying for a second router call.
    """
    digest = _prompt_claim_digest(payload)
    path = _session_file(payload, f"prompt-held-pick-{digest[:16]}") if digest else None
    if path is None:
        return
    try:
        _write_private_text(path, model)
    except OSError:
        return


def allow_prompt_route_replay(payload: dict) -> None:
    """Let the replay of a held first prompt claim its routing call once more.

    Claude discards a blocked prompt without writing it to the transcript, so the replay
    carries the held event's turn identity and would otherwise read as a duplicate.
    """
    digest = _prompt_claim_digest(payload)
    marker = _session_file(payload, f"prompt-held-{digest[:16]}") if digest else None
    if marker is None:
        return
    try:
        marker.touch()
    except OSError:
        return


def held_prompt_pick(payload: dict) -> str | None:
    """The first-prompt hold's selection for this prompt, if it is the replay."""
    digest = _prompt_claim_digest(payload)
    path = _session_file(payload, f"prompt-held-pick-{digest[:16]}") if digest else None
    if path is None or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def take_codex_first_prompt_decision(payload: dict) -> dict | None:
    """Consume the interposer's or the routing-file helper's decision for the same prompt."""
    prompt = payload.get("prompt")
    if not isinstance(prompt, str):
        return None
    session_scoped = _session_file(payload, "first-prompt-decision")
    if session_scoped is not None:
        with suppress(OSError, RuntimeError, UnicodeError, ValueError), _route_lock(session_scoped):
            try:
                state = json.loads(session_scoped.read_text(encoding="utf-8"))
            except FileNotFoundError:
                state = None
            if state is not None:
                # One conversation's slot holds one prompt's decision; a stale record
                # is dropped so the next first prompt starts clean.
                session_scoped.unlink()
                if _first_prompt_decision_matches(state, prompt):
                    return state
    for external in (
        _external_first_prompt_decision_path(payload),
        # The legacy single handoff predates the versioned contract: a client that
        # supplies no conversation keeps one routing owner through it.
        _legacy_first_prompt_decision_path(),
    ):
        if external is None:
            continue
        with suppress(OSError, RuntimeError, UnicodeError, ValueError), _route_lock(external):
            try:
                state = json.loads(external.read_text(encoding="utf-8"))
            except FileNotFoundError:
                continue
            # Another conversation's or another prompt's handoff stays where it is.
            if _first_prompt_decision_matches(state, prompt):
                external.unlink()
                return state
    return None


def record_session_root_model(payload: dict, model: str, *, agent: str) -> bool:
    """Record the session's current root model beside its controls."""
    path = _session_file(payload, "root-model")
    if not _orchestrating(agent):
        # A root recorded while the orchestrator was on must not price turns after it
        # is turned off; clear the record, like the remembered task.
        if path is not None:
            _remove_state_file(path)
        return True
    if path is None or not model.strip():
        return False
    try:
        _write_private_text(path, model.strip())
    except OSError:
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", choices=(AGENT_CLAUDE, AGENT_CODEX), required=True)
    parser.add_argument("--record-root-model", dest="record_root_model")
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
    except (OSError, UnicodeError, ValueError):
        return
    if args.record_root_model is not None:
        if not isinstance(payload, dict) or not record_session_root_model(
            payload, args.record_root_model, agent=args.agent
        ):
            raise SystemExit(1)
        return
    try:
        output = hook_output(payload, agent=args.agent)
    except Exception as error:  # noqa: BLE001 - a broken hook must never block the agent
        _log_state_failure("hook", error)
        return
    if output is not None:
        print(json.dumps(output))


if __name__ == "__main__":
    main()
