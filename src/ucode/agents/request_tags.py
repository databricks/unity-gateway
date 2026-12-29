"""Request-tag header helper shared by coding-agent launchers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR, ISAAC_REQUEST_TAG_EXTRAS_ENV_VAR
from ucode.ui import print_warning_err

_ISAAC_LAUNCH_TAG_KEYS = (
    "isaac_launch_id",
    "isaac_session_template",
    "omnigent_origin",
    "omnigent_scheduled_task_id",
    "service_tier",
)
_ISAAC_DEFAULT_SOURCE = "isaac-cli"
_ISAAC_OMNI_SOURCE = "isaac-omni"


def merge_isaac_launch_request_tags(
    header_value: str,
    env: Mapping[str, str] | None = None,
) -> str:
    """Fill supported Isaac launch attribution into an existing request-tags JSON header.

    Preserves admin-set tag values and only allows the default ``isaac-cli`` source to upgrade
    to ``isaac-omni``. Invalid or incomplete payloads leave ``header_value`` unchanged.
    """
    source = os.environ if env is None else env
    raw_extras = source.get(ISAAC_REQUEST_TAG_EXTRAS_ENV_VAR)
    if not raw_extras:
        return header_value
    try:
        launch = json.loads(raw_extras)
        if not isinstance(launch, dict):
            return header_value
        launch_id = launch.get("isaac_launch_id")
        if not isinstance(launch_id, str) or not launch_id.strip():
            return header_value
        tags = json.loads(header_value)
        if not isinstance(tags, dict) or any(not isinstance(v, str) for v in tags.values()):
            return header_value
    except Exception:
        return header_value

    changed = False
    for key in _ISAAC_LAUNCH_TAG_KEYS:
        if key not in tags and isinstance(launch.get(key), str):
            tags[key] = launch[key]
            changed = True
    if tags.get("source") == _ISAAC_DEFAULT_SOURCE and launch.get("source") == _ISAAC_OMNI_SOURCE:
        tags["source"] = _ISAAC_OMNI_SOURCE
        changed = True
    return json.dumps(tags) if changed else header_value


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
