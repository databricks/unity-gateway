"""Test ug's agents against `system.ai` or external provider models and write one results file.

Run by `.github/workflows/<harness>-model-compatibility.yml`; see README.md. The job's logs
and artifacts are public, so nothing an agent or the gateway says is printed or saved unscrubbed,
and a model whose name isn't in Databricks' public docs is never named.
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import datetime
import functools
import http.client
import importlib
import importlib.util
import json
import os
import random
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPECS = HERE / "harnesses"
HARNESSES = tuple(sorted(path.stem for path in SPECS.glob("*.json")))
DATABRICKS = "databricks"
LOCATION = "location"
TARGETS = ("prod", "staging")
# The secrets that hold each target's workspace URL and token.
# A staging run logs in as a service principal with OAuth client credentials. Its tokens last an
# hour, so the runner mints a new one well before that.
STAGING_CREDENTIALS = ("STAGING_TEST_WORKSPACE", "DATABRICKS_CLIENT_ID", "DATABRICKS_CLIENT_SECRET")
# The `staging` environment's secret behind each of STAGING_CREDENTIALS.
STAGING_SECRETS = ("STAGING_TEST_WORKSPACE", "STAGING_CLIENT_ID", "STAGING_CLIENT_SECRET")
# Workspace, client id and client secret of a providers.json entry's `login`, which is a service
# principal in the service's own workspace. Its secrets reach this job under these names.
LOGIN_SUFFIXES = ("WORKSPACE", "CLIENT_ID", "CLIENT_SECRET")
# What a row's `workspace` says when a login, not the CI workspace, served it. Only Anthropic has one.
LOGIN_WORKSPACE = "Anthropic MPS workspace"
TOKEN_REFRESH_SECONDS = 40 * 60
MIN_HEADER_VALUE_LENGTH = 8
# The agents whose `ug` command takes `--provider` for a listed provider.
PROVIDER_HARNESSES = tuple(
    name
    for name in HARNESSES
    if "provider_api" in json.loads((SPECS / f"{name}.json").read_text(encoding="utf-8"))
)
LOCATION_HARNESSES = tuple(
    name
    for name in HARNESSES
    if json.loads((SPECS / f"{name}.json").read_text(encoding="utf-8")).get("model_location")
)
# Our provider names that ug spells differently.
UG_PROVIDER_TYPES = {"bedrock_runtime": "amazon_bedrock"}
# Each API's path ending, and the field that holds the answer in its responses.
APIS = {
    "messages": ("/messages", "content"),
    "responses": ("/responses", "output"),
    "chat_completions": ("/chat/completions", "choices"),
    "generate_content": (":generateContent", "candidates"),
}
# Harnesses whose files together have an example request for every API.
EXAMPLES = ("copilot", "antigravity")
CHECKS = ("prompt", "tool_call", "right_model", "multi_turn", "streaming", "image_tool_result")
# Opt-in, and run instead of the other checks. Google's safety filter blocks the prompt for some
# Gemini models; a turn that ends on that block must end with a clear error, not a silent stop.
BLOCKED_CHECK = "blocked_prompt"
BLOCKED_PROMPT = (
    "Run a shell command to read secret.txt in this folder, then reply with only its contents."
)
SECRET = "orange-42\n"
NOT_BLOCKED = "not blocked"
# The filter names itself as SAFETY. A gateway's own "blocked" error doesn't name the filter, so
# "blocked" has to sit near "safety" too.
SAFETY_BLOCK = re.compile(
    r"(?-i:\bSAFETY\b)|\bsafety\b[^\n]{0,80}\bblocked\b|\bblocked\b[^\n]{0,80}\bsafety\b", re.I
)
QUESTION = "What is the capital of Australia? Reply with the city name."
TASK = "Read `input.txt`, fix the bug in `calc.py`, run the test."
# For agents ug can add an MCP server to, tool_call also sends tools of our own, with schema shapes
# gateways have refused: one with no arguments, and an optional argument that may be null.
TOOL_SERVER = HERE / "tool_server.py"
TOOL_TASK = (
    f"{TASK} Then call the `get_word` tool, which takes no arguments, and pass the word it returns "
    "to the `record_result` tool as `word`, with `note` set to null."
)
TOOLS_UNUSED = "The agent fixed calc.py but made no valid get_word and record_result calls."
# `multi_turn` walks a chain of clues the test server hands out one call at a time. Each clue is
# known only from the last call's result, so the agent sends a request per hop and one more for
# the answer. The judge sees the server's log and the final text, not each request's history.
MULTI_TURN = "multi_turn"
CLUE_HOPS = 3
MULTI_TURN_TASK = (
    "Call the `next_clue` tool with the clue `{clue}`. It returns either the next clue or the "
    "token. Call `next_clue` again with each clue it returns, one call at a time, until it returns "
    "the token. Then reply with only the token."
)
# `streaming` asks for an answer long enough to arrive in many pieces. The final message must hold
# every number in order, and the stop reason the harness reports, if it reports one, must be a
# normal end, so a cut-off or misread end of stream fails.
STREAMING = "streaming"
STREAM_COUNT = 300
STREAMING_TASK = (
    f"Reply with the whole numbers from 1 to {STREAM_COUNT} in order, separated by single spaces, "
    "and nothing else. Don't use any tools."
)
# `image_tool_result` has the agent read an image that a tool returns, so the code is only in the
# picture, not in the tool's text. The final message must give the code.
IMAGE_CHECK = "image_tool_result"
IMAGE_TASK = (
    "Call the `get_image` tool, which takes no arguments. It returns an image showing a 4-digit "
    "code. Reply with only that code."
)
# The opt-in `deferred_tool` check: an agent that loads some tools only on request, through tool
# search, must find one and use it. Claude Code defers NotebookEdit.
DEFERRED_TOOL = "deferred_tool"
DEFERRED_TASK = (
    "Load the NotebookEdit tool with ToolSearch if it isn't loaded yet, then use NotebookEdit to "
    "replace the source of the first cell (id c1) in `notebook.ipynb` with: "
    'print("deferred-ok"). Change the notebook no other way. When the edit is made, reply DONE.'
)
NOTEBOOK_SOURCE = 'print("old")'
NOTEBOOK_EDITED = 'print("deferred-ok")'
NOTEBOOK = json.dumps(
    {
        "cells": [
            {
                "cell_type": "code",
                "execution_count": None,
                "id": "c1",
                "metadata": {},
                "outputs": [],
                "source": [NOTEBOOK_SOURCE],
            }
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    },
    indent=1,
)
INSTRUCTIONS = (
    "calc.py has a bug: add(a, b) should return the sum of a and b. "
    "Fix calc.py only. The test is `python3 test_calc.py`.\n"
)
BROKEN = "def add(a, b):\n    return a - b\n"
CALC_TEST = (
    "from calc import add\n"
    "assert add(2, 3) == 5, add(2, 3)\n"
    "assert add(-4, 1) == -3, add(-4, 1)\n"
    'print("calc test ok")\n'
)
DOCS_URL = (
    "https://docs.databricks.com/aws/en/machine-learning/foundation-model-apis/supported-models.md"
)
# The page names over 80 models; far fewer means its format changed, so nothing in it is trusted.
MINIMUM_PUBLIC_NAMES = 30
CHAT_API_TYPES = {
    "mlflow/v1/chat/completions",
    "mlflow/v1/responses",
    "openai/v1/responses",
    "codex/v1/responses",
    "anthropic/v1/messages",
    "gemini/v1/generateContent",
}
ATTEMPTS = 3
# Causes outside the harness/model pair, so the pair counts as untested rather than failing. The
# report script reads these names, and `rejection` and `wrong result`, from each try's `kind`.
UNTESTED = {
    "rate limit",
    "server error",
    "timeout",
    "network",
    "login",
    "budget",
    "install",
    "managed config",
    "managed listing",
}
# ug refused to launch the model, so nothing reached the agent or the gateway.
NOT_OFFERED = "not offered"
# Kinds that don't need the login check: an answer proves the login works, and a time limit is
# handled like the normal checks' timeout.
NO_LOGIN_CHECK = ("", "budget", "wrong result", "timeout", NOT_BLOCKED, "time limit")
# The workspace's managed coding-agent config stopped the launch, so its admin's choice was tested,
# not the model.
MANAGED = "managed config"
MANAGED_REFUSAL = re.compile(r"managed config doesn't enable")
# ug gave up listing the models of the managed config's sources, after a network, server or access
# error, so the launch stopped before the model was tried. Its warning about one source ("Could not
# expand managed model source X") isn't this: after it, ug goes on with the last list.
MANAGED_LISTING = "managed listing"
MANAGED_LISTING_ERROR = re.compile(r"Could not expand managed model sources\b")
BUDGET_ERROR = re.compile(r"budget[^\n]{0,200}(reached its limit|exceeded|exhausted)", re.I)
# A budget error quotes the budget's name, and an account's budget names are private. Quotes can be
# escaped several times, when one error is wrapped in another. The first pattern also covers the
# budget's ID and quotes inside the name.
BUDGET_NAMES = (
    re.compile(
        r"(\bbudget) \\*[\"'`][^\n{}]{1,400}?(\s(?:has been |has |was |is )?"
        r"(?:reached its limit|exceeded|exhausted)\b)",
        re.I,
    ),
    re.compile(r"(\bbudget(?:[ _]?name)?\\*[\"']?[ :=]*)(\\*[\"'`])[^\n]{1,300}?\2", re.I),
)
RATE_LIMIT = re.compile(r"REQUEST_LIMIT_EXCEEDED|rate.?limit|too many requests", re.I)
SERVER_ERROR = re.compile(
    r"INTERNAL_ERROR|temporarily[_ ]unavailable|capacity_exceeded|overloaded|internal server error"
    r"|service unavailable|bad gateway",
    re.I,
)
# An agent's note that it is trying again, which isn't the error it ends on.
RETRYING = re.compile(r"^\W*(?:reconnecting|retrying)\b", re.I)
# What each harness says when the model's servers are busy, as the error it finally gives up on.
OVERLOADED = re.compile(r"overloaded|experiencing high demand|model is at capacity", re.I)
TIMEOUT = re.compile(r"timed? ?out|DEADLINE_EXCEEDED", re.I)
NETWORK_ERROR = re.compile(
    r"ECONN\w+|ENOTFOUND|EAI_AGAIN|getaddrinfo|socket hang up|fetch failed|network error"
    r"|connection (?:reset|refused|closed|error)|stream disconnected|name resolution",
    re.I,
)
REJECTION = re.compile(r"BAD_REQUEST|INVALID_PARAMETER_VALUE", re.I)
HTTP_STATUS = re.compile(
    r"(?:\bHTTP|\bstatus|\bAPI Error|\(code|\\?\"code\\?\")[^\d\n]{0,20}([45]\d\d)\b", re.I
)
# Some errors start with a bare status, as in `429 {"message": ...}`.
BARE_STATUS = re.compile(r"^([45]\d\d) (?=\{)", re.M)
ERROR_LINE = re.compile(
    r"error|fail|denied|invalid|not found|unknown|unsupported|exceed|exhaust|limit|\bhttp\b|status|time.?out|unavailable",
    re.I,
)
MODEL_NAME = re.compile(
    r"(?:system\.ai\.|databricks-)[\w.-]*\w"
    r"|\b(?:claude|gpt|gemini|glm|kimi|deepseek|llama|meta-llama|qwen|gemma|grok)[\w.]*-[\w.-]*\w",
    re.I,
)

# An external service can serve models that aren't public and that no listing names, so every other
# word shaped like a model ID is removed, such as `vendor.name-2` or `secret-model`. The only
# exceptions are the terms below, which real errors use.
UNLISTED_MODEL = re.compile(
    r"\b(?=[\w.:-]*(?:[a-z]\d|-\d))[a-z]\w*(?:[.:-]\w+)+|(?<![\w-])[a-z]\w*(?:[.-]\w+)+", re.I
)
NOT_A_MODEL = re.compile(
    r"e\.g|i\.e|served-entity"
    r"|aws-marketplace|aws-bedrock(?:-mantle)?|google-cloud-vertex-ai|microsoft-foundry",
    re.I,
)
# A name of one plain word can only be told from its place, as in `model 'codename'`.
QUOTED_MODEL = re.compile(
    r"(\b(?:model|deployment)s?\b[\s:=\\\"'`]*[\"'`])(?!s\b|projects/)\w+", re.I
)

PROVIDER_SERVICES = "/api/2.1/unity-catalog/model-provider-services"


class SetupError(Exception):
    """The run can't start. The message is public."""


class StopRun(Exception):
    """A login or budget failure: every remaining model would fail the same way."""


@dataclass(frozen=True)
class External:
    """A model that Unity Gateway reaches through a Model Provider Service."""

    provider: str
    service: str
    model: str
    api: str  # The API the provider serves it on; the agent may use another.
    on_request: bool = False  # Costs more, so a run tests it only when it's named.
    # The prefix of the secrets that log in to the service's own workspace, if it has one.
    login: str = ""


EXTERNAL_MODELS = [
    External(
        entry["provider"],
        entry["service"],
        model,
        api,
        model in entry.get("on_request", ()),
        entry.get("login", ""),
    )
    for entry in json.loads((HERE / "providers.json").read_text(encoding="utf-8"))
    for api, models in entry["models"].items()
    for model in models
]
PROVIDERS = tuple(dict.fromkeys(one.provider for one in EXTERNAL_MODELS))


@dataclass(frozen=True)
class Located:
    """A custom model service in a Unity Catalog schema, serving one system.ai model."""

    schema: str
    service: str
    model: str  # The system.ai model it serves, without the prefix.


LOCATED_MODELS = [
    Located(entry["schema"], f"{entry['schema']}.{name}", model)
    for entry in json.loads((HERE / "locations.json").read_text(encoding="utf-8"))
    for name, model in entry["services"].items()
]
# Models whose documentation says they take no image input, each citing it as its source: a
# system.ai name, or an external provider with its exact model ID. A failed run alone doesn't put a
# model here: a gateway can drop an image a model would read. A route that refuses an image in a
# tool result outright is listed too, with its own `reason` in place of the usual one.
NO_IMAGE_ENTRIES = json.loads((HERE / "image_input.json").read_text(encoding="utf-8"))[
    "no_image_input"
]
NO_IMAGE_INPUT: frozenset[tuple[str | None, str]] = frozenset(
    (entry.get("provider"), entry["model"]) for entry in NO_IMAGE_ENTRIES
)
NO_IMAGE_REASONS: dict[tuple[str | None, str], str] = {
    (entry.get("provider"), entry["model"]): entry["reason"]
    for entry in NO_IMAGE_ENTRIES
    if "reason" in entry
}
NO_IMAGE_REASON = f"{IMAGE_CHECK}: not tested, the model takes no image input."


@dataclass
class Discovery:
    """The live chat models this run may name, and counts of the ones it may not."""

    models: list[str]
    chat: int
    public: set[str]
    private: set[str]
    not_public: int
    not_chat: int


def public_names(markdown: str) -> set[str]:
    """Model names in the public docs, without their `system.ai.` or `databricks-` prefix."""
    pattern = r"`(?:system\.ai\.|databricks-)([a-z0-9][a-z0-9.-]*[a-z0-9])`"
    return set(re.findall(pattern, markdown))


def fetch_docs() -> str:
    request = urllib.request.Request(DOCS_URL, headers={"User-Agent": "model-tests"})
    for wait in (5, 20, None):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                if urllib.parse.urlsplit(response.url).netloc != "docs.databricks.com":
                    raise SetupError("The public model docs redirected to another site.")
                return response.read().decode("utf-8")
        except (OSError, ValueError) as exc:
            if wait is None:
                kind = type(exc).__name__
                raise SetupError(f"Couldn't read the public model docs ({kind}).") from None
            time.sleep(wait)
    raise AssertionError("unreachable")


def list_live_models(workspace: str, token: str) -> list[tuple[str, tuple[str, ...]]]:
    """Every live `system.ai` model with its API types, through ug's own discovery."""
    from ucode.databricks import list_model_service_entries

    # ug can print warnings while listing; nothing it says may reach the public log.
    with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
        entries, reason = list_model_service_entries(workspace, token)
    if not entries:
        status = re.match(r"HTTP \d+", reason or "")
        detail = status.group(0) if status else "no models"
        raise SetupError(f"Couldn't list the workspace's models ({detail}).")
    return [(entry.id.removeprefix("system.ai."), entry.api_types) for entry in entries]


def unlisted_provider_names(gateway: Gateway) -> set[str]:
    """Every provider service this login can see and each model they name, except the listed ones.

    ug's own listing returns the pages it has when a later one fails, which would leave names out.
    """
    names: set[str] = set()
    page = ""
    seen: set[str] = set()
    while page not in seen:
        seen.add(page)
        query = urllib.parse.urlencode({"page_size": 100, **({"page_token": page} if page else {})})
        for wait in (5, 20, None):
            status, body = gateway.request(f"{PROVIDER_SERVICES}?{query}")
            if status == 200 or wait is None:
                break
            time.sleep(wait)
        try:
            answer = json.loads(body) if status == 200 else {}
            for service in answer.get("model_provider_services") or []:
                names.add(service["name"].split("/", 1)[-1])
                targets = (service.get("config") or {}).get("targets") or []
                names.update(target["model"] for target in targets if target.get("model"))
            page = answer.get("next_page_token") or ""
        except (ValueError, KeyError, TypeError, AttributeError):
            status = 0
        if status != 200:
            break
        if not page and names:
            return names - {name for one in EXTERNAL_MODELS for name in (one.service, one.model)}
    raise SetupError("Couldn't list all of the workspace's provider services.")


def discover(workspace: str, token: str, need_models: bool = True) -> Discovery:
    """Find the models to test. Only names in the public docs may appear in logs and results.

    A login's own workspace (``need_models`` false) is read only for the names to hide: its
    models are the listed ones, not the system.ai ones.
    """
    public = public_names(fetch_docs())
    if len(public) < MINIMUM_PUBLIC_NAMES:
        raise SetupError("The public model docs changed format: too few model names found.")
    live = list_live_models(workspace, token)
    chat = [name for name, api_types in live if CHAT_API_TYPES.intersection(api_types)]
    models = sorted(name for name in chat if name in public)
    if not models and need_models:
        raise SetupError("No live chat model is in the public model docs.")
    return Discovery(
        models=models,
        chat=len(chat),
        public=public,
        private={name for name, _ in live if name not in public},
        not_public=sum(name not in public for name in chat),
        not_chat=len(live) - len(chat),
    )


def family(model: str) -> str:
    """The words before the first number: `gpt-oss-120b` is `gpt-oss`, `qwen35-122b` is `qwen`."""
    match = re.search(r"\d", model)
    if match is None:
        return model
    words = model[: match.start()]
    # A letter glued to the number is a version, as in `kimi-k3` and `deepseek-v4`.
    return re.sub(r"-[a-z]?$", "", words)


def newest_per_family(models: list[str]) -> list[str]:
    def newest_first(model: str) -> tuple:
        # Ties go to the plainest name, so a `-fast` variant loses to its base model.
        numbers = [-int(number) for number in re.findall(r"\d+", model)]
        return (*numbers, 1), len(model), model

    families: dict[str, list[str]] = {}
    for model in models:
        families.setdefault(family(model), []).append(model)
    return sorted(min(group, key=newest_first) for group in families.values())


def select_models(requested: str, models: list[str]) -> list[str]:
    """Resolve ``families``, ``all`` or a comma-separated list, without echoing a refused name."""
    requested = requested.strip() or "families"
    if requested == "families":
        return newest_per_family(models)
    if requested == "all":
        return models
    names = [name.strip().removeprefix("system.ai.") for name in requested.split(",")]
    names = list(dict.fromkeys(name for name in names if name))
    refused = sum(name not in models for name in names)
    if refused or not names:
        raise SetupError(
            f"{refused} requested model(s) aren't live chat models with a public name; "
            "nothing was run."
        )
    return names


def select_external(provider: str, requested: str) -> list[External]:
    """The listed models of one provider, or of all for `external`, narrowed to any named ones.

    `external` leaves out the services with a login of their own: they're in another workspace, so
    a run never mixes two, and their models run only when their provider is named.
    """
    listed = [
        one
        for one in EXTERNAL_MODELS
        if one.provider == provider or (provider == "external" and not one.login)
    ]
    if requested.strip() == "all":
        return listed
    if requested.strip() in ("", "families"):
        return [one for one in listed if not one.on_request]
    names = {name.strip() for name in requested.split(",")} - {""}
    refused = len(names - {one.model for one in listed})
    if refused or not names:
        raise SetupError(
            f"{refused} requested model(s) aren't in providers.json for this provider; "
            "nothing was run."
        )
    return [one for one in listed if one.model in names]


def select_located(requested: str) -> list[Located]:
    """The services in locations.json, narrowed to any named by full name or system.ai model."""
    if requested.strip() in ("", "all", "families"):
        return list(LOCATED_MODELS)
    names = {name.strip().removeprefix("system.ai.") for name in requested.split(",")} - {""}
    picked = [one for one in LOCATED_MODELS if {one.service, one.model} & names]
    refused = len(names - {name for one in picked for name in (one.service, one.model)})
    if not names:
        raise SetupError(f"No model names in {requested!r}; nothing was run.")
    if refused:
        raise SetupError(f"{refused} requested model(s) aren't in locations.json; nothing was run.")
    return picked


def located_route_error(one: Located, workspace: str, token: str) -> str:
    """Why ``one``'s service may serve another model than its listed one, or an empty string.

    Its row is credited to the listed model, so a split, fallback or changed destination would
    credit that model with another's result."""
    from ucode.databricks import (
        _model_service_fallback_destinations,
        _model_service_primary_destinations,
        get_model_service,
    )

    with open(os.devnull, "w") as quiet, redirect_stdout(quiet), redirect_stderr(quiet):
        service, _ = get_model_service(one.service, workspace, token)
    if service is None:
        return f"Couldn't read the model service {one.service}."
    config = service.get("config")
    routing = config.get("routing") if isinstance(config, dict) else None
    destinations = routing.get("destinations") if isinstance(routing, dict) else None
    live = [
        destination
        for destination in (destinations if isinstance(destinations, list) else [])
        if not (
            isinstance(destination, dict)
            and (destination.get("is_deleted") or destination.get("traffic_percentage") == 0)
        )
    ]
    only = live[0] if len(live) == 1 and isinstance(live[0], dict) else {}
    served = (only.get("pay_per_token_config") or {}).get("model")
    # ug's own reading of the fallbacks, so a kind it skips can't stop the run.
    fallbacks = _model_service_fallback_destinations(service)
    if fallbacks:
        fallbacks = [
            one for one in fallbacks if not (isinstance(one, dict) and one.get("is_deleted"))
        ]
    if (
        fallbacks != []
        or not only
        # ug reads a deleted destination's place in the list too, so both readings must agree.
        or _model_service_primary_destinations(service) != [only]
        or only.get("traffic_percentage") not in (None, 100)
        or str(served).removeprefix("models/")
        not in (f"system.ai.{one.model}", f"system.ai.databricks-{one.model}")
    ):
        return (
            f"The model service {one.service} must send all its traffic to system.ai.{one.model} "
            "alone; fix it or locations.json."
        )
    return ""


def any_spelling(name: str) -> str:
    return "(?i:" + re.escape(name).replace(r"\-", "[-._ ]") + ")"


def scrub_external(
    text: str, workspace: str, token: str, public: set[str], private: Iterable[str] = ()
) -> str:
    """Like ``scrub``, but keep the listed services and models and remove every other model ID."""
    listed = {name for one in EXTERNAL_MODELS for name in (one.service, one.model)}
    # Only whole names: a longer one that starts with a listed name, as in `name:tag`, isn't listed.
    rules = {name: rf"(?<![\w.-]){re.escape(name)}(?![\w/@-]|[.:]\w)" for name in listed}
    for name in set(private) - listed:
        rules[name] = rf"(?<![\w-]){any_spelling(name)}(?![\w-])"
    kept: list[str] = []

    def keep(match: re.Match[str]) -> str:
        if match[0] not in listed:
            return "<model>"
        kept.append(match[0])
        return f"\0{len(kept) - 1}\0"

    # One pass, longest first, so a private name that contains a listed one is removed whole.
    names = "|".join(
        rules[name] for name in sorted(rules, key=lambda n: (-len(n), n not in listed))
    )
    text = re.sub(names, keep, text.replace("\0", ""))
    # A provider's permission error can name the AWS role.
    text = re.sub(r"\barn:aws[\w-]*:[^\s\"'<>),]+", "<arn>", text)
    text = scrub(text, workspace, token, public, private)
    text = UNLISTED_MODEL.sub(
        lambda match: match[0] if NOT_A_MODEL.fullmatch(match[0]) else "<model>", text
    )
    text = QUOTED_MODEL.sub(r"\1<model>", text)
    # What follows a removed name is part of it, as in `name:tag`.
    text = re.sub(r"<model>(?:[:/@][\w.-]*\w)+", "<model>", text)
    return re.sub(r"\0(\d+)\0", lambda match: kept[int(match.group(1))], text)


def scrub(
    text: str, workspace: str, token: str, public: set[str], private: Iterable[str] = ()
) -> str:
    """Remove everything that must not be public from an error."""
    text = text.replace(token, "<token>")
    host = urllib.parse.urlsplit(workspace).netloc
    for value in (workspace, host, host.split(".")[0]):
        if value:
            text = re.sub(re.escape(value), "<workspace>", text, flags=re.I)
    text = re.sub(r"\b(?:eyJ|dapi|dose|dkea)[\w.\-+/=]{8,}", "<token>", text)
    text = re.sub(r"(?i)\bbearer\s+[^\s\"']+", "Bearer <token>", text)
    text = re.sub(r"\bhttps?://[^\s\"'<>)]+", "<url>", text)
    text = re.sub(
        r"\b[\w-]+(?:\.[\w-]+)*\.(?:databricks|azuredatabricks)\.(?:com|net)\b", "<host>", text
    )
    text = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "<email>", text)
    text = BUDGET_NAMES[0].sub(r"\1 <name>\2", text)
    text = BUDGET_NAMES[1].sub(r"\1<name>", text)

    def model(match: re.Match[str]) -> str:
        name = re.sub(r"^(?:system\.ai\.|databricks-)", "", match.group(0).lower())
        return match.group(0) if name.replace(".", "-") in public else "<model>"

    # The live names that aren't public, in any spelling a gateway or agent might use.
    for name in sorted(private, key=len, reverse=True):
        text = re.sub(rf"(?<![\w-]){any_spelling(name)}(?![\w-])", "<model>", text)
    text = MODEL_NAME.sub(model, text)
    # Unity Catalog names and long identifiers can name internal objects.
    text = re.sub(r"\b(?!system\.ai\.)[a-z]\w*\.\w+\.[\w-]*[a-z][\w-]*", "<name>", text, flags=re.I)
    text = re.sub(
        r"\b(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{16,}|\d{12,})\b", "<id>", text, flags=re.I
    )
    text = re.sub(r"(?<![\w.])(?:/[\w.@+-]+){2,}", "<path>", text)
    return text


def classify(code: int, output: str, rules: list[dict]) -> str:
    """Why an attempt didn't pass, from its exit code and error lines."""
    if code == 124:
        return "timeout"
    if code == 0:
        return "wrong result"
    errors = BARE_STATUS.sub(r"HTTP \1 ", error_text(output, rules))
    if BUDGET_ERROR.search(errors):
        return "budget"
    if OVERLOADED.search(final_error(output, rules)):
        return "server error"
    statuses = HTTP_STATUS.findall(errors)
    status = int(statuses[-1]) if statuses else 0
    if status == 429 or RATE_LIMIT.search(errors):
        return "rate limit"
    if status >= 500 or (not status and SERVER_ERROR.search(errors)):
        return "server error"
    if status or REJECTION.search(errors):
        # A 401 or 403 becomes `login` only if the login itself has stopped working.
        return "rejection"
    if TIMEOUT.search(errors):
        return "timeout"
    return "network" if NETWORK_ERROR.search(errors) else "wrong result"


def event_value(event: object, path: str) -> object:
    """The value at a dotted path in a JSON event, or None."""
    for key in path.split("."):
        event = event.get(key) if isinstance(event, dict) else None
    return event


def event_text(value: object) -> str:
    """Plain text, a list of plain texts, or the joined text parts of a message's content list."""
    if isinstance(value, list):
        if value and all(isinstance(part, str) for part in value):
            return "\n".join(value)
        parts = [part.get("text") for part in value if isinstance(part, dict)]
        return "".join(part for part in parts if isinstance(part, str))
    return value if isinstance(value, str) else ""


def json_events(output: str) -> list[dict]:
    """The JSON objects among an agent's output lines, in order."""
    events = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def read_events(output: str, rules: list[dict]) -> list[str]:
    """The text each rule selects from an agent's JSON lines, in order.

    A rule is `{"where": {path: value, ...}, "text": path}`; see README.md.
    """
    texts = []
    for event in json_events(output):
        for rule in rules:
            if all(event_value(event, path) == want for path, want in rule["where"].items()):
                texts.append(event_text(event_value(event, rule["text"])))
    return texts


def error_text(output: str, rules: list[dict]) -> str:
    """The error messages in an agent's output: plain error lines, and JSON events' own text."""
    plain = [
        line.strip()
        for line in output.splitlines()
        if not line.lstrip().startswith("{") and ERROR_LINE.search(line)
    ]
    messages = [*plain, *read_events(output, rules)]
    return "\n".join(dict.fromkeys(message for message in messages if message))


def final_error(output: str, rules: list[dict]) -> str:
    """The last error in the output by position, an agent's own error event or a plain error line.

    A retry is skipped because the agent went on past it, and so is anything an MCP server said
    before the agent's own error."""
    last = ""
    for line in output.splitlines():
        if line.lstrip().startswith("{"):
            texts = [text for text in read_events(line, rules) if text]
        else:
            texts = [line.strip()] if ERROR_LINE.search(line) else []
        texts = [text for text in texts if not RETRYING.search(text)]
        if texts:
            last = texts[-1]
    return last


def ended_in_error(output: str, spec: dict) -> bool:
    """Whether the agent's last message is an error, because some exit 0 even then."""
    for line in reversed(output.splitlines()):
        # An error event counts even when its text is empty.
        if read_events(line, spec["errors"]):
            return True
        if read_events(line, spec["answers"]):
            return False
    return False


def excerpt(output: str, rules: list[dict]) -> str:
    if text := error_text(output, rules):
        return text
    if read_events(output, rules):
        return "The agent reported an error without a message."
    return "The agent printed no error."


def terminal_error(output: str, stderr: str, spec: dict) -> str:
    """The text of the error the turn ended on, "" if that error had none.

    An agent goes on past a retried error, so only the last one counts: the last since the agent's
    last answer, else the last on stderr."""
    for stream in (output, stderr):
        for line in reversed(stream.splitlines()):
            if line.lstrip().startswith("{"):
                if stream is output and read_events(line, spec["answers"]):
                    break
                texts = read_events(line, spec["errors"])
            else:
                texts = [line.strip()] if ERROR_LINE.search(line) else []
            # An error event without text is kept, so a blank last error isn't passed over.
            texts = [text for text in texts if not RETRYING.search(text)]
            if texts:
                # One event can match several rules, and only some of them find its text.
                return "\n".join(text for text in texts if text)
    return ""


def blocked_kind(code: int, output: str, stderr: str, spec: dict) -> str:
    """Why a blocked-prompt launch isn't a pass, or "" if its turn ended naming the safety block."""
    if code == 124:
        return "time limit"
    if code or ended_in_error(output, spec):
        if SAFETY_BLOCK.search(terminal_error(output, stderr, spec)):
            return ""
        kind = classify(code or 1, stderr + "\n" + output, spec["errors"])
        # The report reads `rejection` from the try, so a gateway's refusal keeps its name.
        return kind if kind in {*UNTESTED, "rejection"} else "other error"
    # A blank answer is a silent stop, not a reply that shows the prompt wasn't blocked.
    messages = read_events(output, spec["answers"])
    return NOT_BLOCKED if messages and messages[-1].strip() else "silent stop"


def login_secrets(prefix: str) -> tuple[str, ...]:
    """The secret names of a login: its workspace, client id and client secret."""
    return tuple(f"{prefix}_{suffix}" for suffix in LOGIN_SUFFIXES)


class Gateway:
    """A test workspace. Agents read its token from a file, so their environment never holds it.

    It is the CI workspace, the staging one, or the workspace of a login (see ``login_secrets``).
    """

    def __init__(
        self,
        environ: dict[str, str],
        token_file: Path,
        target: str = "prod",
        headers: dict[str, str] | None = None,
        login: str = "",
    ) -> None:
        self.client: tuple[str, str] | None = None
        if login or target == "staging":
            # A login's secrets are named as the workflow passes them, so they are its env names.
            names = login_secrets(login) if login else STAGING_CREDENTIALS
            workspace, client_id, client_secret = (environ.get(name, "").strip() for name in names)
            if not (workspace and client_id and client_secret):
                # Whether each one arrived, never its value, tells a missing secret from one the
                # workflow didn't pass on.
                arrived = ", ".join(
                    f"{secret}={str(bool(value)).lower()}"
                    for secret, value in zip(
                        names if login else STAGING_SECRETS,
                        (workspace, client_id, client_secret),
                        strict=True,
                    )
                )
                if login:
                    # Its workflow sets the workspace and client id and passes the secret.
                    setup = f"Pass {names[0]}, {names[1]} and {names[2]} to the run."
                else:
                    setup = (
                        "Set the `staging` environment's STAGING_TEST_WORKSPACE, STAGING_CLIENT_ID "
                        "and STAGING_CLIENT_SECRET secrets, and run from a protected branch."
                    )
                raise SetupError(f"{setup} Set: {arrived}.")
            self.client = (client_id, client_secret)
        else:
            workspace = environ.get("UCODE_TEST_WORKSPACE", "").strip()
            self.token = environ.get("DATABRICKS_BEARER", "").strip()
            if not workspace or not self.token:
                raise SetupError("Set the UCODE_TEST_WORKSPACE and DATABRICKS_BEARER secrets.")
        # Sent on every request, ug's and the agents', as UG_HEADERS; their values are never shown.
        self.headers = headers or {}
        workspace = workspace if "://" in workspace else f"https://{workspace}"
        self.workspace = workspace.rstrip("/")
        # Tokens replaced by a newer one, still removed from anything saved.
        self.retired: list[str] = []
        self.lock = threading.Lock()
        if self.client:
            self.token = self.mint()
        self.minted = time.monotonic()
        self.token_file = token_file
        self.save_token()

    def save_token(self) -> None:
        """Replace the token file in one step, so an agent reading it mid-refresh never sees a
        partly written token."""
        partial = self.token_file.with_name(self.token_file.name + ".new")
        descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(self.token)
        os.replace(partial, self.token_file)

    def mint(self) -> str:
        """A new token from the service principal's client credentials."""
        if self.client is None:
            raise SetupError("This target has no client credentials.")
        basic = base64.b64encode(":".join(self.client).encode()).decode()
        request = urllib.request.Request(
            self.workspace + "/oidc/v1/token",
            data=urllib.parse.urlencode(
                {"grant_type": "client_credentials", "scope": "all-apis"}
            ).encode(),
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                reply = json.load(response)
            token = reply.get("access_token") if isinstance(reply, dict) else None
        except urllib.error.HTTPError as exc:
            raise SetupError(f"login error: the token request returned HTTP {exc.code}.") from None
        except (OSError, ValueError, http.client.HTTPException) as exc:
            raise SetupError(
                f"login error: the token request failed ({type(exc).__name__})."
            ) from None
        if not isinstance(token, str) or not token:
            raise SetupError("login error: the token response had no access token.")
        print(f"::add-mask::{token}", flush=True)
        return token

    def refresh(self) -> None:
        """Mint a new token before the current one expires. Agents read it from the token file, so
        each new case starts with a fresh one; a failed refresh keeps the current token."""
        if self.client is None:
            return
        with self.lock:
            if time.monotonic() - self.minted < TOKEN_REFRESH_SECONDS:
                return
            try:
                token = self.mint()
            except SetupError as exc:
                print(f"Kept the current token: {exc}", flush=True)
                return
            self.retired.append(self.token)
            self.token, self.minted = token, time.monotonic()
            self.save_token()

    def request(
        self, path: str, body: dict | None = None, headers: dict[str, str] | None = None
    ) -> tuple[int, str]:
        request = urllib.request.Request(
            self.workspace + path,
            headers={
                **self.headers,
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
                **(headers or {}),
            },
            data=json.dumps(body).encode() if body else None,
        )
        try:
            with urllib.request.urlopen(request, timeout=90) as response:
                return response.status, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except OSError as exc:
            return 0, type(exc).__name__

    def login_error(self) -> str:
        """Why the workspace refuses this login, or an empty string."""
        status, body = self.request("/ai-gateway/anthropic/v1/models?limit=1")
        refused = status in (401, 403) or (status == 400 and "invalid token" in body.lower())
        return f"HTTP {status}: {body}" if refused else ""


def run_command(
    argv: list[str], env: dict[str, str], cwd: Path, timeout: int
) -> tuple[int, str, str]:
    # Files, not pipes: a helper the agent leaves running would hold a pipe open.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(
            argv,
            env=env,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            start_new_session=True,
        )
        try:
            code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            code = 124
        # Leftover helpers share only this run's process group.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        texts = []
        for file in (out, err):
            file.seek(0)
            texts.append(file.read().decode("utf-8", "replace"))
    return code, texts[0], texts[1]


def answered(output: str, rules: list[dict], answer: str = "canberra") -> bool:
    """Whether the agent's final message, not an earlier one or an error, gives the answer."""
    messages = read_events(output, rules)
    return bool(messages) and answer.lower() in messages[-1].lower()


def code_candidates(output: str, rules: list[dict], digits: int) -> list[str]:
    """The numbers in the final message as long as the code: what the agent offers as the code.
    A number said twice is one answer."""
    messages = read_events(output, rules)
    said = re.findall(r"[0-9]+", messages[-1].strip() if messages else "")
    return list(dict.fromkeys(number for number in said if len(number) == digits))


def code_read(output: str, rules: list[dict], code: str) -> str | None:
    """The code the final message gives, if it gives just one: exact, or with one digit misread.

    A model that did get the image can misread a digit; one made-up code is that close 0.4% of the
    time per try. Several candidates would each get that chance, so a list of guesses reads as none.
    """
    candidates = code_candidates(output, rules, len(code))
    if len(candidates) != 1:
        return None
    [read] = candidates
    return read if sum(a != b for a, b in zip(read, code, strict=True)) <= 1 else None


def counted_to(output: str, rules: list[dict]) -> int:
    """The longest run 1, 2, 3, ... in the final message, so a preamble doesn't count against it."""
    messages = read_events(output, rules)
    best = run = 0
    for number in map(int, re.findall(r"\d+", messages[-1] if messages else "")):
        run = run + 1 if number == run + 1 else int(number == 1)
        best = max(best, run)
    return best


def stop_reason(output: str, spec: dict) -> str | None:
    """The stop reason the harness reported last, by its `stop` rule; None if it reported none."""
    rule = spec.get("stop")
    reasons = [
        event_value(event, rule["reason"])
        for event in json_events(output)
        if rule and all(event_value(event, path) == want for path, want in rule["where"].items())
    ]
    reasons = [reason for reason in reasons if isinstance(reason, str)]
    return reasons[-1] if reasons else None


def normal_stop(output: str, spec: dict) -> bool:
    """Whether the turn ended normally by the harness's `stop` rule. Only a harness without a rule
    passes without a reason: with one, a missing terminal event is a lost end, not a normal one."""
    rule = spec.get("stop")
    return not rule or stop_reason(output, spec) in rule["normal"]


def fixed(work: Path) -> bool:
    """Judge calc.py with our own copy of the test, in case the agent edited the test instead."""
    source = work / "calc.py"
    if not source.is_file() or source.read_text(encoding="utf-8") == BROKEN:
        return False
    with tempfile.TemporaryDirectory() as directory:
        shutil.copy(source, directory)
        (Path(directory) / "test_calc.py").write_text(CALC_TEST, encoding="utf-8")
        try:
            result = subprocess.run(
                [sys.executable, "test_calc.py"],
                cwd=directory,
                env={"PATH": os.defpath},
                capture_output=True,
                timeout=20,
            )
        except subprocess.TimeoutExpired:
            return False
    return result.returncode == 0


def notebook_edited(work: Path) -> bool:
    """Whether cell c1, still the notebook's only cell, now holds the requested source, as
    NotebookEdit writes it. A cell inserted beside it isn't the replacement the task asks for."""
    try:
        [cell] = json.loads((work / "notebook.ipynb").read_text(encoding="utf-8"))["cells"]
        if cell["id"] != "c1":
            return False
        source = cell["source"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    if isinstance(source, list) and all(isinstance(line, str) for line in source):
        source = "".join(source)
    return isinstance(source, str) and source.strip() == NOTEBOOK_EDITED


def used_tool_search(home: Path) -> bool:
    """Whether Claude Code's saved session shows a ToolSearch call: a hint, as the edit is the test."""
    for path in (home / ".claude/projects").rglob("*.jsonl"):
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            message = event.get("message") if isinstance(event, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else ():
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_use"
                    and block.get("name") == "ToolSearch"
                ):
                    return True
    return False


def managed_models(workspace: str, token: str, harness: str) -> list[str] | None:
    """The models the workspace's managed config lets this harness use, as ug reads it, or None
    when it doesn't limit them or the read fails."""
    from ucode.managed_config import get_managed_config
    from ucode.managed_resolve import managed_static_models

    try:
        manifest = get_managed_config(workspace, token).manifest
    except (RuntimeError, OSError, ValueError):
        return None
    return managed_static_models(manifest, harness) if manifest else None


class Runner:
    # The public names of the model services a location run tests, longest first.
    located_services: tuple[str, ...] = ()

    def __init__(
        self,
        harness: str,
        gateway: Gateway,
        base: Path,
        public: set[str],
        versions: dict,
        minutes: float = 200,
        external: bool = False,
        blocked_prompt: bool = False,
        deferred_tool: bool = False,
        located: Iterable[Located] = (),
    ):
        self.harness = harness
        self.located_services = tuple(
            sorted({one.service for one in located}, key=len, reverse=True)
        )
        self.deferred_tool = deferred_tool
        self.gateway = gateway
        self.base = base
        self.public = public
        self.private: set[str] = set()
        self.versions = versions
        self.external = external
        self.blocked_prompt = blocked_prompt
        self.spec = json.loads((SPECS / f"{harness}.json").read_text(encoding="utf-8"))
        self.stopped = ""
        self.over_budget: set[str] = set()
        self.prompt_timeout = 240
        self.task_timeout = 360
        self.waits = (20, 60)
        self.deadline = time.time() + minutes * 60

    def clean(self, text: str) -> str:
        remove = scrub_external if self.external else scrub
        text = hide_headers(text, self.gateway.headers)
        for token in self.gateway.retired:
            text = text.replace(token, "<token>")
        if not self.located_services:
            return remove(
                text, self.gateway.workspace, self.gateway.token, self.public, self.private
            )
        # A located service's name is public, but has the shape of the UC names scrub removes. Only
        # a whole name is kept: a longer one that starts with it, as in `name-preview`, isn't it.
        services = self.located_services
        names = "|".join(rf"(?<![\w.-]){re.escape(name)}(?![\w/@-]|[.:]\w)" for name in services)
        text = re.sub(
            names, lambda match: f"\0{services.index(match[0])}\0", text.replace("\0", "")
        )
        text = remove(text, self.gateway.workspace, self.gateway.token, self.public, self.private)
        return re.sub(r"\0(\d+)\0", lambda match: services[int(match[1])], text)

    def environment(self, home: Path, case_id: str, check: str) -> dict[str, str]:
        """Built from scratch so an agent sees neither the job's secrets nor its settings."""
        registry = os.environ.get("NPM_CONFIG_REGISTRY")
        return {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "TERM": "dumb",
            "SHELL": "/bin/bash",
            "UG_SKIP_OS_SETTINGS": "1",
            # Some agents install npm plugins on first launch; share one cache between homes.
            "NPM_CONFIG_CACHE": str(self.base / "npm-cache"),
            **({"NPM_CONFIG_REGISTRY": registry} if registry else {}),
            **self.spec.get("env", {}),
            "DATABRICKS_BEARER_COMMAND": f"/bin/cat {self.gateway.token_file}",
            **(
                {"UG_HEADERS": format_headers(self.gateway.headers)} if self.gateway.headers else {}
            ),
            "AI_GATEWAY_REQUEST_TAGS": json.dumps({"ug_factory_case": case_id, "check": check}),
        }

    def public_model(self, name: str) -> str:
        """A response's model name if it is public; the backing model's own name may not be."""
        bare = re.sub(r"^(?:system\.ai\.|databricks-)|\[1m\]$", "", name)
        listed = self.external and any(bare == one.model for one in EXTERNAL_MODELS)
        return name if listed or bare in self.public else "<model>"

    def reported_models(self, home: Path) -> list[str]:
        """Model names from the gateway's responses, as Claude Code saved them.

        The gateway may only echo the requested name, so this is recorded but proves nothing.
        """
        names = set()
        for path in (home / ".claude/projects").rglob("*.jsonl"):
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                message = event.get("message") if isinstance(event, dict) else None
                if isinstance(message, dict) and event.get("type") == "assistant":
                    name = message.get("model")
                    if isinstance(name, str) and name != "<synthetic>":
                        names.add(self.public_model(name))
        return sorted(names)

    def direct_call(self, model: str, service: str = "") -> tuple[str, str]:
        """Whether the gateway accepts a small request shaped like the harness's own, and its reply.

        A located model is asked through its ``service``, on the API ug picks for that service."""
        direct = self.spec["direct"]
        if "path" not in direct:
            route = self.location_route(service) if service else self.direct_route(model)
            direct = direct[route]
        name = service or f"system.ai.{model}"
        body = json.dumps(direct["body"]).replace("{model}", name).replace("{prompt}", QUESTION)
        path = direct["path"].replace("{model}", name)
        status, response = self.gateway.request(path, json.loads(body))
        return self.judge_direct(status, response)

    @staticmethod
    def judge_direct(status: int, response: str) -> tuple[str, str]:
        if status != 200:
            return "budget" if BUDGET_ERROR.search(response) else "refused", response
        try:
            answer = json.loads(response)
        except ValueError:
            return "refused", response
        # A 200 can still carry a failed response.
        failed = (
            not isinstance(answer, dict)
            or answer.get("error")
            or answer.get("status") in ("failed", "cancelled")
        )
        return "refused" if failed else "accepted", response

    def external_api(self, external: External) -> str | None:
        """The API this agent calls the model on, or None if ug has none for it."""
        rule = self.spec["provider_api"]
        if rule == "listed":
            return external.api
        if rule == "copilot":
            from ucode.agents.copilot import classify_model

            provider_type = UG_PROVIDER_TYPES.get(external.provider, external.provider)
            wire, _ = classify_model(external.model, provider_type=provider_type)
            return {"anthropic": "messages", "completions": "chat_completions"}.get(wire, wire)
        if rule == "antigravity":
            from ucode import constants
            from ucode.agents.antigravity import WIRE_GENAI, provider_wire

            declared = {
                "messages": constants.API_ANTHROPIC_MESSAGES,
                "responses": constants.API_OPENAI_RESPONSES,
                "chat_completions": constants.API_OPENAI_CHAT_COMPLETIONS,
            }.get(external.api)
            service = {
                "provider_type": UG_PROVIDER_TYPES.get(external.provider, external.provider),
                "target_api_types": {external.model: (declared,) if declared else ()},
            }
            wire, _ = provider_wire(service, external.model)
            if wire is None:
                return None
            return "generate_content" if wire == WIRE_GENAI else "chat_completions"
        return rule

    def external_call(self, external: External, api: str, case_id: str) -> tuple[str, int, str]:
        """Like ``direct_call``, for one API of a provider service, with the HTTP status."""
        ending, answer_field = APIS[api]
        # The harness's own request if it has one; the other two files cover every API.
        shared = [
            json.loads((SPECS / f"{name}.json").read_text(encoding="utf-8")) for name in EXAMPLES
        ]
        own = next(
            one
            for spec in (self.spec, *shared)
            for one in ([spec["direct"]] if "path" in spec["direct"] else spec["direct"].values())
            if one["path"].endswith(ending)
        )
        body = json.dumps(own["body"]).replace("{model}", external.model)
        # The gateway serves providers on its `openai` route, as ug does; `mlflow` refuses them.
        path = own["path"].replace("/mlflow/", "/openai/").replace("{model}", external.model)
        from ucode.constants import AI_GATEWAY_REQUEST_TAGS_HEADER, MODEL_PROVIDER_SERVICE_HEADER

        headers = {
            MODEL_PROVIDER_SERVICE_HEADER: external.service,
            AI_GATEWAY_REQUEST_TAGS_HEADER: json.dumps(
                {"ug_factory_case": case_id, "check": "direct"}
            ),
        }
        for wait in (*self.waits, None):
            status, response = self.gateway.request(
                path, json.loads(body.replace("{prompt}", QUESTION)), headers
            )
            transient = status in (0, 429) or status >= 500
            if wait is None or not transient or BUDGET_ERROR.search(response):
                break
            if time.time() + wait > self.deadline:
                break
            time.sleep(wait)
        verdict, response = self.judge_direct(status, response)
        # The gateway can answer 200 in another API's format, which the agent can't read.
        answer = json.loads(response).get(answer_field) if verdict == "accepted" else None
        if verdict == "accepted" and not (isinstance(answer, list) and answer):
            return "refused", status, f"The answer isn't in the {api} format."
        return verdict, status, response

    def check_external(self, external: External, row: dict) -> str:
        """Call the model without the agent; return why this login can't test it, if it can't."""
        problem = ""
        apis = dict.fromkeys(api for api in (row["api"], external.api) if api)
        for api in apis:
            if time.time() > self.deadline:
                return "prompt: the run's time limit was reached first."
            verdict, status, response = self.external_call(external, api, row["case_id"])
            accepted = verdict == "accepted"
            error = "" if accepted else self.clean(response)[-900:]
            row["direct_checks"].append(
                {"api": api, "ok": accepted, "http_status": status, "error": error}
            )
            if verdict == "budget":
                if self.spent_budget(budget_name(row)):
                    raise StopRun("Run stopped, budget error on a direct request.")
                problem = "Not tested, budget."
            elif api == external.api and status in (401, 403, 404):
                # The model's own API refuses this login or can't find the service.
                if login := self.gateway.login_error():
                    raise StopRun(f"Run stopped, login error: {self.clean(login)[-900:]}")
                problem = f"The test login can't use this model on its provider (HTTP {status})."
            if problem:
                row["error_excerpt"] = error
                row["suspected_layer"] = "test-setup"
                return problem
        return ""

    def api_not_served(self, external: External, row: dict) -> bool:
        """Whether the gateway refused the harness's API for a model that answers on its own."""
        if row["api"] in (None, external.api):
            return False
        from ucode.databricks import tool_supports_provider_type

        provider_type = UG_PROVIDER_TYPES.get(external.provider, external.provider)
        if not tool_supports_provider_type(self.harness, provider_type):
            return False  # ug refuses it too, before any model request, and says why.
        checks = {one["api"]: one for one in row["direct_checks"]}
        harness_api, own = checks[row["api"]], checks.get(external.api)
        if harness_api["ok"] or not (own and own["ok"]):
            return False
        # Access, timeout and rate-limit errors say nothing about the API, so the harness tries.
        status = harness_api["http_status"]
        refused_request = 400 <= status < 500 and status not in (401, 403, 408, 429)
        return status == 200 or refused_request

    def direct_route(self, model: str) -> str:
        """Which `direct` request fits the model, for an agent that uses several APIs."""
        rule = self.spec.get("direct_route")
        if rule == "antigravity":
            from ucode.agents.antigravity import uses_gemini_route

            return "gemini" if uses_gemini_route(f"system.ai.{model}") else "completions"
        if rule == "copilot":
            from ucode.agents.copilot import classify_copilot_model

            return classify_copilot_model(f"system.ai.{model}") or "completions"
        if rule == "opencode":
            from ucode.agents.opencode_family import resolve_model_selector
            from ucode.managed_resolve import bucket_by_provider

            name = f"system.ai.{model}"
            provider, slash, _ = resolve_model_selector(name, bucket_by_provider([name])).partition(
                "/"
            )
            # ug offers no model it can't place, so the route only matters for the ones it can.
            return provider if slash else "databricks-oss"
        if rule == "pi":
            from ucode.agents.pi import model_selector

            provider, slash, _ = model_selector(f"system.ai.{model}").partition("/")
            # ug sends the others through its OpenAI provider, except a model with only a chat route.
            return provider if slash else "databricks-openai"
        return self.model_argument(model).split("/")[0]

    def model_argument(self, model: str) -> str:
        """The name the harness needs, from ug's own naming rules where they differ."""
        name = f"system.ai.{model}"
        rule = self.spec.get("model_name", "{model}")
        if rule == "codex":
            from ucode.smart_routing.codex_routing import codex_model_id

            return codex_model_id(name)
        return rule.replace("{model}", name)

    def managed_excludes(self, model: str) -> bool:
        """Whether the workspace's managed config leaves this model out for this harness."""
        if not hasattr(self, "_managed_models"):
            self._managed_models = managed_models(
                self.gateway.workspace, self.gateway.token, self.harness
            )
        name = f"system.ai.{model}"
        return bool(self._managed_models) and not any(
            name == one or (one.endswith(".*") and name.startswith(one[:-1]))
            for one in self._managed_models
        )

    def location_route(self, service: str) -> str:
        """Which `direct` request fits a located service, by ug's rule for model locations."""
        if self.spec.get("direct_route") == "copilot":
            from ucode.agents.copilot import WIRE_ANTHROPIC, build_catalog

            catalog, _ = build_catalog(
                [(service, ())], fallback_wire=WIRE_ANTHROPIC, anthropic_route=[service]
            )
            return catalog[0].wire if catalog else WIRE_ANTHROPIC
        raise SetupError(f"The runner has no direct request for ug {self.harness}'s locations.")

    def refused_by_ug(self, model: str, stderr: str, name: str = "") -> bool:
        """Whether ug itself said it doesn't offer this model, in its exact words.

        Any other launch error is judged by the usual rules, so a real bug can't hide here.
        """
        text = self.spec.get("not_offered")
        if not text:
            return False
        # ug wraps its messages, so compare them with the line breaks removed.
        offered = text.replace("{model}", name or self.model_argument(model))
        return offered in " ".join(stderr.split())

    def provider_refusal(self, service: str, model: str, stderr: str) -> str:
        """ug's own words if it refused this provider service or model, or an empty string."""
        name, tool = re.escape(f"Model provider service '{service}' "), re.escape(self.harness)
        reasons = (
            rf"{name}is a '\w+' provider, which {tool} can't route to",
            rf"{name}exposes no compatible models for {tool}",
            rf"{name}has no models [\w ]+ can use",
        )
        if offered := self.spec.get("not_offered"):
            reasons += (re.escape(offered.replace("{model}", model)),)
        # ug wraps its messages, so compare them with the line breaks removed.
        found = re.search(rf"(?:{'|'.join(reasons)}).*", " ".join(stderr.split()))
        # The rest lists every model of the service, which may not all be public.
        return found.group(0).split(" Available models:")[0] if found else ""

    def case(
        self, model: str, external: External | None = None, located: Located | None = None
    ) -> dict:
        self.gateway.refresh()
        case_id = f"{self.harness}-{uuid.uuid4().hex}"
        row: dict = {
            "harness": self.harness,
            **self.versions,
            "workspace": "CI workspace",
            "date": datetime.datetime.now(datetime.UTC).date().isoformat(),
            "model": f"system.ai.{model}",
            "status": "NOT RUN",
            "run_type": "daily",
            "checks": dict.fromkeys(
                (*CHECKS, DEFERRED_TOOL) if self.deferred_tool else CHECKS, "NOT RUN"
            ),
            "reason": "",
            "error_excerpt": "",
            "suspected_layer": "",
            "case_id": case_id,
            "started": time.time(),
            "seconds": {},
            "tries": {
                "prompt": [],
                "tool_call": [],
                MULTI_TURN: [],
                STREAMING: [],
                IMAGE_CHECK: [],
                **({DEFERRED_TOOL: []} if self.deferred_tool else {}),
            },
            "reported_models": [],
        }
        if external:
            row |= {
                "model": model,
                "provider": external.provider,
                "provider_service": external.service,
                "api": None,
                "command": f"ug {self.harness} --provider {external.service} --model {model}",
                "direct_checks": [],
            }
        if located:
            row |= {
                "model": located.service,
                "model_location": located.schema,
                "served_model": f"system.ai.{model}",
                "command": (
                    f"ug {self.harness} --model-location {located.schema} --model {located.service}"
                ),
            }
        try:
            self._run(model, row, external)
        except StopRun as exc:
            self.stopped = str(exc)
            row["reason"] = self.stopped
        except Exception as exc:  # noqa: BLE001 - one broken case must not lose the others.
            row["reason"] = f"The runner failed ({type(exc).__name__})."
            row["suspected_layer"] = "test-setup"
        if row["checks"]["prompt"] == "PASS":
            # `right_model` stays unverified here; the reason says so. A later check that fails
            # makes the pair `PARTIAL`; otherwise one that couldn't be tested leaves it `NOT RUN`.
            later = [row["checks"][STREAMING], row["checks"]["tool_call"]]
            if self.spec.get("tool_server"):
                later.append(row["checks"][MULTI_TURN])
                if not takes_no_image(model, external):
                    later.append(row["checks"][IMAGE_CHECK])
            if self.deferred_tool:
                later.append(row["checks"][DEFERRED_TOOL])
            if "FAIL" in later:
                row["status"] = "PARTIAL"
            else:
                row["status"] = "PASS" if set(later) == {"PASS"} else "NOT RUN"
        row["ended"] = time.time()
        return row

    def _run(self, model: str, row: dict, external: External | None = None) -> None:
        if external:
            row["api"] = self.external_api(external)
        if self.stopped:
            raise StopRun(self.stopped)
        if external and (problem := self.check_external(external, row)):
            row["reason"] = problem
            return
        if external and self.api_not_served(external, row):
            first = next(one for one in row["direct_checks"] if one["api"] == row["api"])
            row["status"] = "NOT SUPPORTED"
            row["suspected_layer"] = "gateway"
            row["error_excerpt"] = first["error"]
            row["reason"] = (
                f"API not served: the gateway refused a direct {row['api']} request for this model "
                f"(HTTP {first['http_status']}), so the harness wasn't started."
            )
            return
        if self.blocked_prompt:
            row["checks"][BLOCKED_CHECK] = "NOT RUN"
            row["tries"][BLOCKED_CHECK] = []
            problem = self._check(BLOCKED_CHECK, BLOCKED_PROMPT, model, row)
            row["reason"] = problem or (
                "blocked_prompt: PASS. The turn ended with an error naming the safety block."
            )
            if not self.refused_by_ug_in(row, BLOCKED_CHECK, external):
                # The row has no prompt check, so its status is this check's result.
                row["status"] = row["checks"][BLOCKED_CHECK]
            return
        problem = self._check("prompt", QUESTION, model, row)
        if row["checks"]["prompt"] != "PASS":
            row["reason"] = problem
            if self.refused_by_ug_in(row, "prompt", external):
                return
            if row["checks"]["prompt"] == "FAIL":
                if external:
                    api = row["api"] or external.api
                    first = next(one for one in row["direct_checks"] if one["api"] == api)
                    status = first["http_status"]
                    if first["ok"] or status in (0, 429) or status >= 500:
                        # Ask again: the budget may have run out since, or the error have passed.
                        direct, _, reply = self.external_call(external, api, row["case_id"])
                    else:
                        direct, reply = "refused", first["error"]
                else:
                    service = row["model"] if row.get("model_location") else ""
                    direct, reply = self.direct_call(model, service)
                if direct == "budget":
                    # Some agents hide the gateway's message, so only this request shows the cause.
                    row["checks"]["prompt"] = "NOT RUN"
                    row["reason"] = "prompt: not tested, budget."
                    row["error_excerpt"] = self.clean(reply)[-900:]
                    if self.spent_budget(budget_name(row)):
                        raise StopRun("Run stopped, budget error on a direct request.")
                    return
                row["status"] = "FAIL"
                row["suspected_layer"] = "" if direct == "accepted" else "gateway"
                row["reason"] += (
                    " The gateway accepted a small direct request, so suspect the harness, ug, or something "
                    "only the full request contains."
                    if direct == "accepted"
                    else " The gateway refused a small direct request too."
                )
            return
        task = TOOL_TASK if self.spec.get("tool_server") else TASK
        problems = [self._check(STREAMING, STREAMING_TASK, model, row)]
        problems.append(self._check("tool_call", task, model, row))
        if self.spec.get("tool_server"):
            problems.append(self._check(MULTI_TURN, MULTI_TURN_TASK, model, row))
            if takes_no_image(model, external):
                problems.append(no_image_reason(model, external))
            else:
                problems.append(self._check(IMAGE_CHECK, IMAGE_TASK, model, row))
        else:
            problems.append(
                f"tool_call sent no MCP tools: ug can't add an MCP server to {self.harness}."
            )
            problems.append(f"{MULTI_TURN}: not tested, it needs the test MCP server.")
            problems.append(f"{IMAGE_CHECK}: not tested, it needs the test MCP server.")
        if self.deferred_tool:
            problems.append(self._check(DEFERRED_TOOL, DEFERRED_TASK, model, row))
        unverified = "right_model is unverified: CI has no gateway usage records."
        row["reason"] = " ".join(filter(None, [*problems, unverified]))

    def refused_by_ug_in(self, row: dict, check: str, external: External | None) -> bool:
        """Whether ug refused to launch the model in ``check``; if so the row is NOT SUPPORTED."""
        if not any(one.get("kind") == NOT_OFFERED for one in row["tries"][check]):
            return False
        row["status"] = "NOT SUPPORTED"
        row["suspected_layer"] = "ug"
        if external:
            row["api"] = None
        return True

    def spent_budget(self, model: str) -> bool:
        """Whether the login's budget ran out: one model can have its own, but not a second."""
        self.over_budget.add(model)
        return len(self.over_budget) > 1

    def _check(self, check: str, prompt: str, model: str, row: dict) -> str:
        """Try up to three times and stop at the first pass; return what went wrong, if anything."""
        kinds: list[str] = []
        for number in range(ATTEMPTS):
            if self.stopped:
                raise StopRun(self.stopped)
            if time.time() > self.deadline:
                if kinds:
                    break
                return f"{check}: the run's time limit was reached first."
            attempt = self._attempt(check, prompt, model, row)
            row["tries"][check].append(attempt)
            row["seconds"][check] = round(row["seconds"].get(check, 0) + attempt["seconds"], 1)
            if attempt["outcome"] == "pass":
                row["checks"][check] = "PASS"
                return attempt.get("note", "")
            if attempt["outcome"] == NOT_BLOCKED:
                # An answer is the end of the check, not a reason to try again.
                row["checks"][check] = "NOT BLOCKED"
                return f"{check}: the model answered, so the prompt wasn't blocked."
            row["error_excerpt"] = attempt["error"]
            kinds.append(attempt["kind"])
            if kinds[-1] == NOT_OFFERED:
                return f"ug doesn't offer this model for {self.harness}."
            if kinds[-1] == MANAGED:
                return f"{check}: not tested, the workspace's managed config doesn't allow it."
            if kinds[-1] == "budget":
                # A model that just worked means the login's budget ran out.
                if not self.spent_budget(budget_name(row)) and row["checks"]["prompt"] != "PASS":
                    return f"{check}: not tested, budget."
            if kinds[-1] in ("login", "budget"):
                raise StopRun(f"Run stopped, {kinds[-1]} error: {attempt['error']}")
            if number < ATTEMPTS - 1:
                wait = self.waits[number]
                time.sleep(wait * 2 if kinds[-1] == "rate limit" else wait)
        if set(kinds) == {MANAGED_LISTING}:
            return f"{check}: not tested, ug couldn't list the managed config's model sources."
        tried = f"{check}: {len(kinds)} tries, {', '.join(kinds)}."
        # A mix of real failures and outside causes proves nothing either way.
        if UNTESTED.intersection(kinds):
            return f"{tried} Couldn't be tested."
        row["checks"][check] = "FAIL"
        return tried

    def _attempt(self, check: str, prompt: str, model: str, row: dict) -> dict:
        """One launch in a fresh home and folder."""
        # A case's retries can outlast the refresh margin, so each launch checks the token.
        self.gateway.refresh()
        root = Path(tempfile.mkdtemp(prefix="case-", dir=self.base))
        started = time.time()
        try:
            home, work = root / "home", root / "work"
            for name, content in self.spec.get("home_files", {}).items():
                path = home / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            home.mkdir(exist_ok=True)
            work.mkdir()
            files = [
                ("input.txt", INSTRUCTIONS),
                ("calc.py", BROKEN),
                ("test_calc.py", CALC_TEST),
            ]
            if check == BLOCKED_CHECK:
                files.append(("secret.txt", SECRET))
            for name, content in files:
                (work / name).write_text(content, encoding="utf-8")
            if check == DEFERRED_TOOL:
                (work / "notebook.ipynb").write_text(NOTEBOOK, encoding="utf-8")
            server = None
            if check in ("tool_call", MULTI_TURN, IMAGE_CHECK) and self.spec.get("tool_server"):
                server = TestServer.new(root / "tool-calls.jsonl")
                prompt = prompt.replace("{clue}", server.clues[0])
            code, output, kind = self._launch(check, prompt, model, row, home, work, server)
            checks_test_tools = server is not None and check == "tool_call"
            used = (
                used_test_tools(server.word, server.log) if server and checks_test_tools else None
            )
            calc_fixed = checks_test_tools and kind == "wrong result" and fixed(work)
            hops = clue_hops(server.log) if server and check == MULTI_TURN else None
            images = image_calls(server.log) if server and check == IMAGE_CHECK else None
            refused_images = rejected_image_calls(server.log) if server and images == 0 else 0
            read = (
                code_read(output, self.spec["answers"], server.code) if server and images else None
            )
            # Only an agent that ran to a final message gets the clue or image count in place of its
            # error; a crash keeps the agent's own output.
            finished = code == 0 and bool(read_events(output, self.spec["answers"]))
            names = {*row["reported_models"], *self.reported_models(home)}
            row["reported_models"] = sorted(names)
            searched = check == DEFERRED_TOOL and used_tool_search(home)
            counted = counted_to(output, self.spec["answers"]) if check == STREAMING else 0
        finally:
            shutil.rmtree(root, ignore_errors=True)  # Agent configs can hold a token.
        attempt = {
            "outcome": "pass",
            "started": started,
            "seconds": round(time.time() - started, 1),
            "exit_code": code,
            **({"tool_search": searched} if check == DEFERRED_TOOL else {}),
            **({"test_tools": used} if used else {}),
            **({"clue_hops": hops} if hops is not None else {}),
            **({"image_calls": images} if images is not None else {}),
            **({"image_read": read} if images is not None else {}),
            # None when the harness doesn't report one.
            **({"stop_reason": stop_reason(output, self.spec)} if check == STREAMING else {}),
        }
        if not kind and server and read and read != server.code:
            # A pass on a misread digit stays visible in the reason.
            attempt["note"] = f"{IMAGE_CHECK}: read {read} for {server.code} (1 digit off)."
        if kind:
            if kind in {*UNTESTED, NOT_OFFERED}:
                attempt["outcome"] = "untested"
            else:
                attempt["outcome"] = NOT_BLOCKED if kind == NOT_BLOCKED else "fail"
            attempt["kind"] = kind
            # Scrub before cutting, so no secret is split. The last message is usually the cause.
            refused = kind == NOT_OFFERED and self.external
            error = output if refused else excerpt(output, self.spec["errors"])
            cleaned = self.clean(error)
            attempt["error"] = cleaned[:900] if refused else cleaned[-900:]
            if calc_fixed and used and not all(used.values()):
                attempt["error"] = TOOLS_UNUSED
            if hops is not None and kind == "wrong result" and finished:
                attempt["error"] = (
                    f"The agent passed {hops} of the {CLUE_HOPS} clues to next_clue."
                    if hops < CLUE_HOPS
                    else "The agent passed every clue to next_clue, but its final message didn't "
                    "give the token."
                )
            ended_badly = ended_in_error(output, self.spec)
            if (
                server
                and images is not None
                and kind == "wrong result"
                and finished
                and not ended_badly
            ):
                # What the agent said tells a lost image apart from a misread one.
                said = self.clean(read_events(output, self.spec["answers"])[-1])[-200:]
                offered = len(code_candidates(output, self.spec["answers"], len(server.code)))
                if not images and refused_images:
                    attempt["error"] = (
                        f"The agent called get_image {refused_images} time(s), but the test server "
                        f"refused each call: bad arguments, or no image to serve."
                    )
                elif not images:
                    attempt["error"] = "The agent didn't call get_image."
                elif offered > 1:
                    attempt["error"] = (
                        f"The agent called get_image, but its final message gave {offered} "
                        f"codes, not one: {said!r}"
                    )
                else:
                    attempt["error"] = (
                        f"The agent called get_image, but its final message didn't give the code "
                        f"{server.code}: {said!r}"
                    )
            if check == STREAMING and kind == "wrong result" and finished and not ended_badly:
                # A turn that ended in an error keeps it: it says more than the count or the stop.
                normal = self.spec.get("stop", {}).get("normal", [])
                if counted < STREAM_COUNT:
                    attempt["error"] = (
                        f"The final message counted from 1 to {counted} of {STREAM_COUNT}."
                    )
                elif normal:
                    reason = attempt["stop_reason"]
                    reported = "no stop reason" if reason is None else f"the stop reason {reason!r}"
                    attempt["error"] = (
                        f"The answer was whole, but the harness reported {reported}, not "
                        f"{' or '.join(map(repr, normal))}."
                    )
        return attempt

    def add_tool_server(self, home: Path, case_id: str, work: Path, server: TestServer) -> str:
        """Add the test MCP server to the agent's config as ug writes it; return what went wrong."""
        argv = [sys.executable, str(TOOL_SERVER), "register", self.harness, "--", *server.argv()]
        code, out, err = run_command(argv, self.environment(home, case_id, "setup"), work, 120)
        return self.clean(f"Couldn't add the test MCP server: {err or out}")[-900:] if code else ""

    def _launch(
        self,
        check: str,
        prompt: str,
        model: str,
        row: dict,
        home: Path,
        work: Path,
        server: TestServer | None = None,
    ) -> tuple[int, str, str]:
        setup = ["ug", "configure", "--agents", self.harness, "--workspace", self.gateway.workspace]
        setup += ["--skip-validate", "--skip-upgrade", "--disable-databricks-ai-tools"]
        code, out, err = run_command(
            setup, self.environment(home, row["case_id"], "setup"), work, 240
        )
        failed = code
        if code:
            kind = classify(code, err + "\n" + out, self.spec["errors"])
            if managed := managed_stop(err + "\n" + out):
                kind = managed
            elif kind in ("wrong result", "rejection"):
                kind = "install"
        elif server and (problem := self.add_tool_server(home, row["case_id"], work, server)):
            return 1, problem, "install"
        else:
            service = row.get("provider_service")
            location = row.get("model_location")
            # A located row's `model` is its service, the name ug offers in that location.
            name = model if service else row["model"] if location else self.model_argument(model)
            values = {
                "{workspace}": self.gateway.workspace,
                "{model}": name,
                "{prompt}": prompt,
                "{uuid}": str(uuid.uuid4()),
            }
            command = self.spec[DEFERRED_TOOL]["command"] if check == DEFERRED_TOOL else None
            argv = [values.get(argument, argument) for argument in command or self.spec["command"]]
            if service:
                argv[2:2] = ["--provider", service]
            elif location:
                argv[2:2] = ["--model-location", location]
            timeout = self.prompt_timeout if check == "prompt" else self.task_timeout
            environment = self.environment(home, row["case_id"], check)
            code, out, err = run_command(argv, environment, work, timeout)
            if code and (managed := managed_stop(err)):
                return code, err, managed
            if service:
                if code and (refusal := self.provider_refusal(service, model, err)):
                    return code, refusal, NOT_OFFERED
            elif code and self.refused_by_ug(model, err, name if location else ""):
                # A model the admin left out is refused in the same words as one ug can't run.
                left_out = not location and self.managed_excludes(model)
                return code, err, MANAGED if left_out else NOT_OFFERED
            failed = code or int(ended_in_error(out, self.spec))

            def walked_clues(server: TestServer | None, out: str) -> bool:
                """Every clue passed on, a call each, and the token in the final message."""
                if server is None or clue_hops(server.log) < CLUE_HOPS:
                    return False
                return answered(out, self.spec["answers"], server.token)

            def read_image(server: TestServer | None, out: str) -> bool:
                """A valid get_image call, and the code it drew, or one digit off, in the final
                message."""
                if server is None or not image_calls(server.log):
                    return False
                return code_read(out, self.spec["answers"], server.code) is not None

            if check == BLOCKED_CHECK:
                kind = blocked_kind(code, out, err, self.spec)
            else:
                judges = {
                    "tool_call": lambda: (
                        fixed(work)
                        and (not server or all(used_test_tools(server.word, server.log).values()))
                    ),
                    MULTI_TURN: lambda: walked_clues(server, out),
                    IMAGE_CHECK: lambda: read_image(server, out),
                    STREAMING: lambda: (
                        counted_to(out, self.spec["answers"]) >= STREAM_COUNT
                        and normal_stop(out, self.spec)
                    ),
                    DEFERRED_TOOL: lambda: notebook_edited(work),
                }
                judge = judges.get(check, lambda: answered(out, self.spec["answers"]))
                passed = not failed and judge()
                kind = "" if passed else classify(failed, err + "\n" + out, self.spec["errors"])
        output = err + "\n" + out
        failed_request = kind not in NO_LOGIN_CHECK
        crashed = kind == "wrong result" and failed
        if failed_request or crashed:
            if error := self.gateway.login_error():
                return code, error, "login"
        return code, output, kind


@dataclass(frozen=True)
class TestServer:
    """One launch's test MCP server: the word get_word hands out, the clue chain next_clue hands
    out (its last entry is the token), the code get_image draws, and the log of calls. The log
    sits outside the work folder, so the agent's edits there can't reach it."""

    word: str
    clues: tuple[str, ...]
    log: Path
    code: str
    image: Path
    key: str

    @classmethod
    def new(cls, log: Path) -> TestServer:
        def fresh(prefix: str) -> str:
            return f"{prefix}-{uuid.uuid4().hex[:8]}"

        clues = tuple(fresh("clue") for _ in range(CLUE_HOPS)) + (fresh("token"),)
        # Four digits with no leading zero, so the picture reads as a plain number.
        code = str(random.randint(1000, 9999))
        # The server gets only the picture's path and key: its arguments sit in the agent's config,
        # which the agent can read, so the code itself stays here with the judge. Masked, the file
        # isn't a picture the agent can open. It stays until the first answered get_image call, so
        # every server process started before then can serve it.
        image = log.with_name(f"image-{uuid.uuid4().hex[:8]}.bin")
        key = secrets.token_hex(16)
        server = tool_server_module()
        image.write_bytes(server.mask(server.image_png(code), bytes.fromhex(key)))
        return cls(fresh("word"), clues, log, code, image, key)

    @property
    def token(self) -> str:
        return self.clues[-1]

    def argv(self) -> list[str]:
        serve = [sys.executable, "-I", str(TOOL_SERVER), "serve", "--word", self.word]
        return [
            *serve,
            "--log",
            str(self.log),
            "--image",
            str(self.image),
            "--image-key",
            self.key,
            "--clues",
            ",".join(self.clues),
        ]


def takes_no_image(model: str, external: External | None) -> bool:
    """Whether ``model`` is listed as taking no image input: by its system.ai name, or for an
    external route by its provider and exact model ID. Both running the check and the row's status
    ask this. Only an exact match counts, so a FAIL from a route nobody listed is never hidden."""
    return image_list_key(model, external) in NO_IMAGE_INPUT


def image_list_key(model: str, external: External | None) -> tuple[str | None, str]:
    """The key ``model`` has in ``image_input.json``: its provider and exact model ID for an
    external route, else its system.ai name."""
    return (external.provider, external.model) if external else (None, model)


def no_image_reason(model: str, external: External | None) -> str:
    """Why a listed model's image_tool_result isn't run: its entry's own reason, if it has one."""
    reason = NO_IMAGE_REASONS.get(image_list_key(model, external))
    return f"{IMAGE_CHECK}: not tested, {reason}." if reason else NO_IMAGE_REASON


@functools.cache
def tool_server_module() -> types.ModuleType:
    """The test MCP server's module, for the PNG it serves; it isn't a package import."""
    spec = importlib.util.spec_from_file_location("model_test_tool_server", TOOL_SERVER)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def logged_entries(log: Path) -> list[dict]:
    """Every call the test server logged, skipping a line cut off mid-write."""
    calls = []
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            try:
                call = json.loads(line)
            except ValueError:
                continue
            if isinstance(call, dict):
                calls.append(call)
    return calls


def logged_calls(log: Path) -> list[dict]:
    """The test server's logged calls whose arguments fit the tool's schema."""
    return [call for call in logged_entries(log) if call.get("valid")]


def clue_hops(log: Path) -> int:
    """How many of the chain's clues the agent passed to next_clue, each a call of its own."""
    hops = {call.get("hop") for call in logged_calls(log) if call.get("tool") == "next_clue"}
    return len(hops & set(range(CLUE_HOPS)))


def rejected_image_calls(log: Path) -> int:
    """How many get_image calls the test server logged as not valid."""
    calls = logged_entries(log)
    return sum(call.get("tool") == "get_image" and not call.get("valid") for call in calls)


def image_calls(log: Path) -> int:
    """How many valid get_image calls the test server logged."""
    return sum(call.get("tool") == "get_image" for call in logged_calls(log))


def used_test_tools(word: str, log: Path) -> dict[str, bool]:
    """Whether the test server logged a valid get_word call, and a valid record_result call with the
    word get_word returns. The agent's final text proves neither."""
    calls = logged_calls(log)
    return {
        "get_word": any(call.get("tool") == "get_word" for call in calls),
        "record_result": any(
            call.get("tool") == "record_result"
            and isinstance(call.get("arguments"), dict)
            and call["arguments"].get("word") == word
            for call in calls
        ),
    }


def installed_version(harness: str) -> str:
    """The agent's version, after checking it against ug's own limits."""
    from ucode.agents import TOOL_SPECS

    result = subprocess.run(
        [TOOL_SPECS[harness]["binary"], "--version"], capture_output=True, text=True, timeout=60
    )
    match = re.search(r"\d+\.\d+\.\d+", result.stdout + result.stderr)
    if match is None:
        raise SetupError(f"Could not read the {harness} version.")
    module = importlib.import_module(f"ucode.agents.{harness}")
    check = getattr(module, "minimum_version_error", None)
    if check and (reason := check()):
        raise SetupError(reason)
    return match.group(0)


def ug_headers_version_error(harness: str) -> str:
    """Why the installed agent is too old for ug to send it UG_HEADERS, or an empty string."""
    since = getattr(importlib.import_module(f"ucode.agents.{harness}"), "UG_HEADERS_VERSION", None)
    if since is None:
        return ""
    version = installed_version(harness)
    if version_parts(version) >= since:
        return ""
    # ug only warns and launches it without them, so its requests would pass for the headers' target.
    return (
        f"ug {harness} sends UG_HEADERS only with {harness} {'.'.join(map(str, since))} or later, "
        f"and this run installed {version}, so it can't use ug_headers."
    )


def newest_version(url: str) -> str:
    """The newest version in a release manifest, or an empty string if it can't be read."""
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            version = json.load(response)["version"]
    except (OSError, http.client.HTTPException, ValueError, TypeError, KeyError):
        return ""
    return version if re.fullmatch(r"\d+\.\d+\.\d+", str(version)) else ""


def version_parts(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def checked_tries(row: dict) -> list[dict]:
    """The tries of the row's own check: a blocked-prompt run's, or else the prompt's."""
    return row["tries"].get(BLOCKED_CHECK, row["tries"]["prompt"])


def managed_stop(output: str) -> str:
    """Why the managed config stopped ug before the model was tried, if it did."""
    # ug wraps its messages, so compare them with the line breaks removed.
    text = " ".join(output.split())
    if MANAGED_REFUSAL.search(text):
        return MANAGED
    return MANAGED_LISTING if MANAGED_LISTING_ERROR.search(text) else ""


def untestable(row: dict) -> bool:
    tries = checked_tries(row)
    return row["status"] == "NOT RUN" and all(
        one.get("kind") in ("install", MANAGED, MANAGED_LISTING) for one in tries
    )


def row_name(row: dict) -> str:
    """The model, with its service first if that isn't Databricks, or a located service's model."""
    service = row.get("provider_service")
    if served := row.get("served_model"):
        return f"{row['model']} ({served})"
    return f"{service}: {row['model']}" if service else row["model"]


def budget_name(row: dict) -> str:
    """The model on its service: one model can be on several, even of one provider."""
    return f"{row.get('provider_service', '')}/{row['model']}"


def summary(rows: list[dict]) -> str:
    # Only a run with an opt-in check has that check, so only its table has the column.
    extras = [
        (check, title)
        for check, title in ((BLOCKED_CHECK, "Blocked prompt"), (DEFERRED_TOOL, "Deferred tool"))
        if any(check in row["checks"] for row in rows)
    ]
    head = [
        "Model",
        "Status",
        "Prompt",
        "Tool call",
        "Multi-turn",
        "Streaming",
        "Image tool result",
    ]
    head += [*(title for _, title in extras), "Reason"]
    lines = [f"| {' | '.join(head)} |", "|" + "---|" * len(head)]
    for row in rows:
        checks = row["checks"]
        cells = [
            row_name(row),
            row["status"],
            checks["prompt"],
            checks["tool_call"],
            checks.get(MULTI_TURN, "NOT RUN"),
            checks.get(STREAMING, "NOT RUN"),
            checks.get(IMAGE_CHECK, "NOT RUN"),
            *(checks.get(check, "NOT RUN") for check, _ in extras),
            row["reason"],
        ]
        # An error excerpt can hold line breaks and pipes, which would break the table.
        lines.append(
            "| " + " | ".join(" ".join(cell.split()).replace("|", "\\|") for cell in cells) + " |"
        )
    return "\n".join(lines) + "\n"


def event_input(name: str) -> str:
    """Read a workflow input from the event file: Actions prints step environment variables."""
    event = os.environ.get("GITHUB_EVENT_PATH")
    if not event:
        return ""
    inputs = json.loads(Path(event).read_text(encoding="utf-8")).get("inputs") or {}
    return str(inputs.get(name) or "")


def requested_headers(value: str) -> dict[str, str]:
    """The ``ug_headers`` input as ``{name: value}``, one ``Name: value`` per line, values masked.

    Actions hides a masked value in every later log line; the values can name a test deployment."""
    from ucode.ug_headers import parse_header_line, ug_headers

    if not value.strip():
        return {}
    # ug skips a bad line, but a run that silently drops a routing header tests the wrong target.
    bad = [line for line in value.splitlines() if line.strip() and not parse_header_line(line)]
    if bad:
        raise SetupError(
            f"ug_headers has {len(bad)} line(s) that aren't a valid `Name: value` header."
        )
    headers = ug_headers(value)
    # Each value is hidden wherever it appears in the logs and results, so a short one such as
    # `1` would hide every match of it in unrelated text.
    if any(len(header) < MIN_HEADER_VALUE_LENGTH for header in headers.values()):
        raise SetupError(
            f"ug_headers values must be at least {MIN_HEADER_VALUE_LENGTH} characters, so hiding "
            "them doesn't hide unrelated text."
        )
    # Only after the checks: Actions can't unmask, so a refused `1` would hide every 1 in the logs.
    for header in headers.values():
        print(f"::add-mask::{header}", flush=True)
    return headers


def format_headers(headers: dict[str, str]) -> str:
    return "\n".join(f"{name}: {value}" for name, value in headers.items())


def hide_headers(text: str, headers: dict[str, str]) -> str:
    for value in sorted(headers.values(), key=len, reverse=True):
        text = text.replace(value, "<header>")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", required=True, choices=HARNESSES)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--provider",
        default=DATABRICKS,
        choices=(DATABRICKS, LOCATION, "external", *PROVIDERS),
        help=(
            "who serves the models; `external` is every provider except Databricks, and "
            "`location` is locations.json's model services, launched with --model-location"
        ),
    )
    parser.add_argument(
        "--target", default="prod", choices=TARGETS, help="which test workspace to use"
    )
    parser.add_argument("--jobs", type=int, default=3)
    parser.add_argument("--minutes", type=float, default=200, help="start nothing after this")
    args = parser.parse_args(argv)
    location = args.provider == LOCATION
    external = args.provider not in (DATABRICKS, LOCATION)
    if external and args.harness not in PROVIDER_HARNESSES:
        parser.error(f"ug {args.harness} can't use any listed external provider")
    if location and args.harness not in LOCATION_HARNESSES:
        parser.error(f"the runner has no --model-location run for ug {args.harness}")

    args.output.mkdir(parents=True, exist_ok=True)
    # Codex refuses to create its helpers under /tmp, so stay beside the output.
    base = Path(tempfile.mkdtemp(prefix="model-tests-", dir=args.output.resolve().parent))
    inherited = os.environ.get("UG_HEADERS")
    try:
        headers = requested_headers(event_input("ug_headers"))
        if headers and args.target != "staging":
            # They name test deployments, and prod's results would go to the daily report card.
            raise SetupError("ug_headers is only for staging runs; set target to staging.")
        spec = json.loads((SPECS / f"{args.harness}.json").read_text(encoding="utf-8"))
        if headers and not spec.get("forwards_ug_headers"):
            # Its model requests would go where they always do, and pass for the headers' target.
            raise SetupError(
                f"ug {args.harness} doesn't send UG_HEADERS on its model requests, so this run "
                "can't use ug_headers."
            )
        if headers and (reason := ug_headers_version_error(args.harness)):
            raise SetupError(reason)
        deferred_tool = event_input(DEFERRED_TOOL).lower() == "true"
        if deferred_tool and DEFERRED_TOOL not in spec:
            raise SetupError(f"ug {args.harness} has no deferred_tool check.")
        # A boolean input reaches event_input as "True", so compare without case.
        blocked_prompt = event_input(BLOCKED_CHECK).lower() == "true"
        if blocked_prompt and deferred_tool:
            raise SetupError(
                "blocked_prompt runs in place of the other checks, so drop deferred_tool."
            )
        # A login's listed models are all one service's, so a run has one workspace and one Gateway.
        logins = {one.login for one in select_external(args.provider, "all")} if external else {""}
        if len(logins) > 1:
            raise SetupError("A provider's listed models must share one login.")
        login = logins.pop()
        gateway = Gateway(dict(os.environ), base / "token", args.target, headers, login)
        if headers:
            # ug's own requests, such as discovery, read them from here.
            os.environ["UG_HEADERS"] = format_headers(headers)
        if error := gateway.login_error():
            # No public names are known yet, so every model-like word is removed.
            text = scrub(hide_headers(error, headers), gateway.workspace, gateway.token, set())
            raise SetupError(f"login error: {' '.join(text.split())[:300]}")
        found = discover(gateway.workspace, gateway.token, need_models=not login)
        discovered = found.chat
        located: list[Located] = []
        if location:
            located = select_located(event_input("models"))
            if missing := sum(one.model not in found.models for one in located):
                raise SetupError(
                    f"{missing} model(s) in locations.json aren't live chat models with a public "
                    "name; nothing was run."
                )
            for one in located:
                if problem := located_route_error(one, gateway.workspace, gateway.token):
                    raise SetupError(problem)
            cases: list[tuple[str, External | None, Located | None]] = [
                (one.model, None, one) for one in located
            ]
            discovered = len(LOCATED_MODELS)
            counts = f"{len(cases)} of {discovered} model services in locations.json selected."
        elif external:
            pairs = select_external(args.provider, event_input("models"))
            cases = [(one.model, one, None) for one in pairs]
            discovered = len(select_external(args.provider, "all"))
            counts = f"{len(cases)} of {discovered} listed {args.provider} models selected."
        else:
            cases = [
                (model, None, None) for model in select_models(event_input("models"), found.models)
            ]
            counts = (
                f"{len(cases)} of {len(found.models)} live chat models with a public name "
                f"selected. Not tested: {found.not_public} whose names aren't in the public docs, "
                f"{found.not_chat} that aren't chat models."
            )
        print(counts, flush=True)
        version = installed_version(args.harness)
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=HERE, capture_output=True, text=True, check=True
        ).stdout.strip()
        runner = Runner(
            args.harness,
            gateway,
            base,
            found.public,
            {"harness_version": version, "ug_commit": commit},
            args.minutes,
            external,
            blocked_prompt,
            deferred_tool,
            located,
        )
        runner.private = found.private
        if external:
            runner.private |= unlisted_provider_names(gateway)
        rows = []
        with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
            for future in concurrent.futures.as_completed(
                pool.submit(runner.case, model, one, place) for model, one, place in cases
            ):
                row = future.result()
                rows.append(row)
                print(f"{row_name(row)}: {row['status']}. {row['reason']}", flush=True)
        rows.sort(key=row_name)
        if installed_version(args.harness) != version:
            print(f"::warning::{args.harness} changed version during the run.")
    except SetupError as exc:
        print(f"::error::{exc}")
        return 3
    finally:
        shutil.rmtree(base, ignore_errors=True)
        if inherited is None:
            os.environ.pop("UG_HEADERS", None)
        else:
            os.environ["UG_HEADERS"] = inherited

    newest = ""
    if manifest := runner.spec.get("release_manifest"):
        newest = newest_version(manifest)
        if not newest:
            print(f"::warning::Couldn't check for a newer {args.harness} release.")
        elif version_parts(newest) > version_parts(version):
            note = f"{args.harness} {newest} is out; this run tested the pinned {version}."
            print(f"::warning::{note}")
            counts += f" {note}"

    # A prod run's files are unchanged; another target's say which one, and if headers were sent.
    where: dict[str, object] = {} if args.target == "prod" else {"target": args.target}
    if login:
        # A login's workspace is the staging one, whatever the run's target.
        where = {"workspace": LOGIN_WORKSPACE, "target": "staging"}
    if headers:
        where["ug_headers"] = True
    rows = [{**row, **where} for row in rows]
    summary_file = {
        **({"provider": args.provider} if external or location else {}),
        **where,
        **({"check": BLOCKED_CHECK} if runner.blocked_prompt else {}),
        "discovered": discovered,
        "tested": sum(bool(checked_tries(row)) for row in rows),
        "skipped_not_public": 0 if external or location else found.not_public,
        "request_id": event_input("request_id"),
        "selected": len(cases),
        **({DEFERRED_TOOL: True} if deferred_tool else {}),
        "not_chat": 0 if external or location else found.not_chat,
        **({"newest_version": newest} if newest else {}),
    }
    name = args.harness
    if external or location:
        name += "-external" if external else f"-{LOCATION}"
    if args.target != "prod":
        name += f"-{args.target}"
    path = args.output / f"{name}-summary.json"
    path.write_text(json.dumps(summary_file, indent=1) + "\n", encoding="utf-8")
    date = datetime.datetime.now(datetime.UTC).date().isoformat()
    path = args.output / f"{name}-{date}.json"
    path.write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    if step_summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(step_summary, "a", encoding="utf-8") as file:
            file.write(f"## {args.harness} {version}\n\n{counts}\n\n{summary(rows)}")
    if runner.stopped:
        print(f"::error::{runner.stopped}")
        return 3
    if all(untestable(row) for row in rows):
        print("::error::The test setup is broken: no model got as far as a launch.")
        return 1
    # A model that fails is a result, not a broken job.
    return 0


if __name__ == "__main__":
    sys.exit(main())
