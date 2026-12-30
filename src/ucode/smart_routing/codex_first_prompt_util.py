"""Route a Codex app-server's first prompt for the client that sends it.

A terminal launch routes the first prompt in ug's interposer, between the Codex TUI and its
app-server. An app-server launch hands Codex to a client ug doesn't sit in front of, so ug
leaves that client a command instead. When the launcher sets ``ROUTING_FILE_ENV_VAR`` and the
launch routes Codex's first prompt, ug writes this JSON to that path, as a file only its owner can
read or write (mode 0600), so a client can refuse to run any other::

    {"version": 1,
     "command": ["<ug's python>", "-P", "-m", "ucode.entrypoint",
                 "smart-router-first-prompt-route", ...],
     "env": {"SMART_ROUTER_NAME": "...", "UCODE_SESSION_ENV_FILE": "...", ...}}

The client runs ``command`` with ``env`` added to its own environment and the prompt on stdin.
The command prints the Codex model to switch the thread to, or nothing to keep its model.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

from ucode import config_io
from ucode.constants import (
    AGENT_CODEX,
    ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR,
    ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR,
    SMART_ROUTING_ENV_KEYS,
    UG_HEADERS_ENV_VAR,
)
from ucode.custom_oauth import CUSTOM_OAUTH_CLI_ENV_VAR
from ucode.smart_routing import codex_routing
from ucode.smart_routing.attachment_context import routing_payload_within
from ucode.smart_routing.codex_hooks import route_args
from ucode.smart_routing.config import first_prompt_routing_enabled, resolve_environment
from ucode.smart_routing.routing import ROUTER_NAME_ENV_VAR
from ucode.smart_routing.session_env import SESSION_ENV_VAR, effective_environment
from ucode.ui import print_warning_err

ROUTING_FILE_ENV_VAR = "UG_CODEX_FIRST_PROMPT_ROUTING_FILE"
# Bump on any incompatible change: clients parse the file.
ROUTING_FILE_VERSION = 1
ROUTE_COMMAND = "smart-router-first-prompt-route"
# The launch's environment the command needs, since the client's own lacks it.
# The route command only picks the launch's first prompt; the revision flag it
# does not need, because the preset resolver reads the selector itself. The
# attachment opt-out travels too: the command resolves attachments for the
# prompt, so an exported off value must reach it.
_ROUTE_ENV_KEYS = (
    *SMART_ROUTING_ENV_KEYS,
    ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT_ENV_VAR,
    ROUTER_NAME_ENV_VAR,
    SESSION_ENV_VAR,
    UG_HEADERS_ENV_VAR,
    CUSTOM_OAUTH_CLI_ENV_VAR,
)


def write_routing_file(state: dict, available_models: list[str]) -> None:
    """Write the route command where the launcher asked, if this launch routes the first prompt.

    The variable is consumed, so Codex and the tools it runs never see it.
    """
    path = os.environ.pop(ROUTING_FILE_ENV_VAR, "").strip()
    if not path or not first_prompt_routing_enabled(agent=AGENT_CODEX):
        return
    environment = resolve_environment(agent=AGENT_CODEX)
    if environment.get(ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR) == "0":
        environment.pop(ENABLE_SMART_ROUTER_CODEX_ROOT_NATIVE_TOOLS_ENV_VAR)
    routing = {
        "version": ROUTING_FILE_VERSION,
        # This interpreter, not `ug` on PATH, so the command runs the ug that launched Codex,
        # and `ug`'s own entry point, which starts its metrics. `-P` keeps a `ucode` package in
        # the client's working directory from shadowing it.
        "command": [
            sys.executable,
            "-P",
            "-m",
            "ucode.entrypoint",
            ROUTE_COMMAND,
            *route_args(state, available_models),
        ],
        "env": {key: environment[key] for key in _ROUTE_ENV_KEYS if environment.get(key)},
    }
    try:
        config_io.atomic_write_json(Path(path), routing)
    except (OSError, RuntimeError) as exc:
        print_warning_err(f"Smart routing can't route this launch's first prompt: {exc}")


def route(
    prompt: str,
    *,
    workspace: str,
    token: Callable[[], str | None],
    available_models: list[str],
    provider: str | None = None,
    bundled_catalog: bool = True,
) -> str | None:
    """The Codex model for ``prompt``, or None to keep the thread's model.

    Session controls apply, so a session whose routing was turned off, or whose controls can't be
    read, keeps its model.
    """
    try:
        session = effective_environment(agent=AGENT_CODEX, strict=True)
    except (OSError, UnicodeError, ValueError):
        _log("[ROUTE] could not read this session's controls; keeping current model")
        return None
    if not first_prompt_routing_enabled(session, agent=AGENT_CODEX):
        _log("[ROUTE] first prompt routing is off for this session; keeping current model")
        return None
    if not prompt.strip():
        _log("[ROUTE] first prompt had no text; keeping current model")
        return None
    bearer = token()
    if not bearer:
        _log("[ROUTE] no workspace token; keeping current model")
        return None
    # The app-server hook routes before it knows the thread, so the resolver
    # treats this as a fresh session.
    attachments, timeout = routing_payload_within(
        codex_routing.REQUEST_TIMEOUT_S, prompt, agent=AGENT_CODEX
    )
    decision, reason = codex_routing.request_routing_decision(
        workspace,
        bearer,
        prompt,
        available_models,
        timeout=timeout,
        log=_log,
        attachment_context=attachments,
        **({"provider": provider} if provider else {}),
    )
    if decision is None:
        _log(f"[ROUTE] selection failed; keeping current model: {reason}")
        return None
    model = codex_routing.codex_model_id(decision.model, bundled_catalog=bundled_catalog)
    _log(f"[ROUTE] selected {model!r}; rationale={decision.rationale!r}")
    return model


def _log(message: str) -> None:
    try:
        with open(config_io.APP_DIR / "codex-first-prompt-route.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}\n")
    except OSError:
        pass
