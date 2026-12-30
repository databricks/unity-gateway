"""Request-tag header helper shared by coding-agent launchers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR
from ucode.ui import print_warning_err


def request_tags_header_value(env: Mapping[str, str] | None = None) -> str | None:
    """The ``Databricks-Ai-Gateway-Request-Tags`` value for this session, or None.

    Reads ``AI_GATEWAY_REQUEST_TAGS`` (defaulting to the process environment) and
    returns its stripped value, or None when it is unset or blank so callers can
    simply skip the header.

    A value containing a line break cannot be sent as a single HTTP header: for
    Claude it would spill into extra header lines, and other agents' HTTP clients
    reject it before the request reaches the gateway. Such values are warned about
    and skipped (returns None) rather than silently corrupting the request."""
    source = os.environ if env is None else env
    value = (source.get(AI_GATEWAY_REQUEST_TAGS_ENV_VAR) or "").strip()
    if not value:
        return None
    if "\n" in value or "\r" in value:
        print_warning_err(
            f"Ignoring {AI_GATEWAY_REQUEST_TAGS_ENV_VAR}: value contains line breaks. Provide the tags as JSON on a single line."
        )
        return None
    try:
        # Make sure the value is a JSON object
        parsed = json.loads(value)
        if type(parsed) is not dict:
            print_warning_err(
                f"Ignoring {AI_GATEWAY_REQUEST_TAGS_ENV_VAR}: expected a JSON object, but got a {type(parsed)}"
            )
            return None
        return value
    except Exception as e:
        print_warning_err(
            f"Ignoring {AI_GATEWAY_REQUEST_TAGS_ENV_VAR}: value is not valid JSON. Provide the tags as JSON on a single line.\n{e}"
        )
        return None


ISAAC_REQUEST_TAG_EXTRAS_ENV_VAR = "ISAAC_REQUEST_TAG_EXTRAS"
_ISAAC_LAUNCH_TAG_KEYS = (
    "isaac_launch_id",
    "isaac_session_template",
    "omnigent_origin",
    "omnigent_scheduled_task_id",
)


def with_isaac_launch_tags(value: str, extras: str | None) -> str:
    """``value`` with the attribution of the Isaac launch whose tags are ``extras`` merged in.

    Matches the Claude recipe mod's ``withLaunchTags``: only keys the managed tags lack are
    added, only string fields are copied, and only the default ``isaac-cli`` source may become
    ``isaac-omni``. ``value`` stays unchanged unless it is a string-valued JSON object and
    ``extras`` is a JSON object with a non-blank launch id. The result stays ASCII, since Codex
    drops a header with non-ASCII bytes."""
    if not extras:
        return value
    try:
        launch = json.loads(extras)
        launch_id = launch.get("isaac_launch_id") if isinstance(launch, dict) else None
        if not isinstance(launch_id, str) or not launch_id.strip():
            return value
        tags = json.loads(value)
        if not isinstance(tags, dict) or not all(isinstance(v, str) for v in tags.values()):
            return value
        changed = False
        for key in _ISAAC_LAUNCH_TAG_KEYS:
            if key not in tags and isinstance(launch.get(key), str):
                tags[key] = launch[key]
                changed = True
        if tags.get("source") == "isaac-cli" and launch.get("source") == "isaac-omni":
            tags["source"] = "isaac-omni"
            changed = True
        return json.dumps(tags, separators=(",", ":")) if changed else value
    except ValueError:
        return value
