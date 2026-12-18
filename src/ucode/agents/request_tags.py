"""Request-tag header helper shared by coding-agent launchers."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping

from ucode.constants import AI_GATEWAY_REQUEST_TAGS_ENV_VAR, PROJECT_TAG_KEY, UG_PROJECT_ENV_VAR
from ucode.ui import print_warning_err


def _user_request_tags(source: Mapping[str, str]) -> str | None:
    """The validated ``AI_GATEWAY_REQUEST_TAGS`` value, or None (warning when it is unusable)."""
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


def project_tag_value(env: Mapping[str, str] | None = None) -> str | None:
    """The project this session's requests are tagged with (``UG_PROJECT``), or None."""
    source = os.environ if env is None else env
    project = (source.get(UG_PROJECT_ENV_VAR) or "").strip()
    if not project:
        return None
    if "\n" in project or "\r" in project:
        print_warning_err(f"Ignoring {UG_PROJECT_ENV_VAR}: value contains line breaks.")
        return None
    return project


def request_tags_header_value(env: Mapping[str, str] | None = None) -> str | None:
    """The ``Databricks-Ai-Gateway-Request-Tags`` value for this session, or None.

    Reads ``AI_GATEWAY_REQUEST_TAGS`` (defaulting to the process environment) and
    returns its stripped value, or None when it is unset or blank so callers can
    simply skip the header.

    A value containing a line break cannot be sent as a single HTTP header: for
    Claude it would spill into extra header lines, and other agents' HTTP clients
    reject it before the request reaches the gateway. Such values are warned about
    and skipped rather than silently corrupting the request.

    A selected project (``UG_PROJECT``) replaces only the ``project`` key of those
    tags and keeps every other tag; with no project the value passes through verbatim."""
    source = os.environ if env is None else env
    tags = _user_request_tags(source)
    project = project_tag_value(source)
    if project is None:
        return tags
    parsed = json.loads(tags) if tags else {}
    parsed[PROJECT_TAG_KEY] = project
    # ASCII escapes keep a non-ASCII project name valid as an HTTP header value.
    return json.dumps(parsed, separators=(",", ":"))
