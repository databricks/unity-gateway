"""Databricks Sandbox launch transport. Harness arguments remain harness-owned."""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter, deque
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import typer
from typer import _click
from typer.core import TyperCommand, TyperGroup

from ucode import cloud_compat, cloud_probe, cloud_saved, cloud_tasks, cloud_version, ui
from ucode.cloud_terminal import agent_title, redact, tmux_argv
from ucode.config_io import APP_DIR, atomic_write_json, read_json_safe
from ucode.constants import CLOUD_HEADLESS_AUTO_ENV_VAR, UG_FORCE_AGENT_CONFIG_ENV_VAR
from ucode.custom_oauth import state_cli_profile
from ucode.databricks import databricks_cli_path, list_profile_entries
from ucode.launcher import exec_or_spawn
from ucode.managed_config import (
    applied_policy_receipt,
    load_managed_state,
    managed_state_workspace,
    receipt_revision,
    stale_saved_workspace,
    stale_selection_note,
)
from ucode.managed_files import OS, SKIP_OS_SETTINGS_ENV, current_os
from ucode.managed_resolve import (
    managed_enabled_tools,
    recommended_agent,
    reject_disabled_agent,
)
from ucode.os_compatibility.subprocess_cross_os import popen, run
from ucode.state import is_self_managed, load_state
from ucode.workspace import resolve_workspace, split_workspace_key

AGENT_ARGUMENTS_HINT = 'Put agent arguments after the agent name: ug cloud claude -p "task"'


class _CloudGroup(TyperGroup):
    """`ug cloud` alone launches an agent, so an option it does not know is an agent argument."""

    def resolve_command(self, ctx: _click.Context, args: list[str]):
        # A single positional argument other than a known command is a default-agent
        # prompt. Don't reinterpret malformed multi-argument commands or unknown flags.
        if len(args) == 1 and not args[0].startswith("-") and not self.get_command(ctx, args[0]):
            ctx.meta["cloud_default_prompt"] = True
            return super().resolve_command(ctx, ["claude", *args])
        return super().resolve_command(ctx, args)

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except _click.exceptions.NoSuchOption as exc:
            raise _click.exceptions.UsageError(
                f"No such option: {exc.option_name}. {AGENT_ARGUMENTS_HINT}", ctx=ctx
            ) from None


app = typer.Typer(
    cls=_CloudGroup,
    help="Cloud Agents: run coding agents in a Databricks Sandbox (preview).",
    epilog=(
        "ug cloud alone starts the default agent (Claude unless your workspace's agent "
        "configuration names Codex). Add a quoted prompt to submit a task, for example "
        'ug cloud "Fix the failing tests". Read the answer with ug cloud result TASK_ID.'
    ),
    invoke_without_command=True,
)

SANDBOX_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
# First Databricks CLI whose `sandbox` commands use the public SDK schema (`name`, `display_name`)
# and no longer have the `sandbox register` step this launcher used to run.
MIN_CLI_VERSION = (1, 29, 0)
SANDBOX_NAME_PREFIX = "ug-cloud"
IMAGE_URI_ENV_VAR = "UG_CLOUD_IMAGE_URI"
# Match the idle timeout of the CLI when creating a Sandbox through the API.
INACTIVITY_TIMEOUT = "600s"
IMAGE_URI_EXAMPLE = "main.agents.agent-base:v1"
# Light on purpose: the API judges the artifact. This only catches input that cannot be one, such
# as a bare name, a registry path or a stray space, before a Sandbox request is made.
_IMAGE_URI_RE = re.compile(r"[^\s.:/@]+\.[^\s.:/@]+\.[^\s.:/@]+:[^\s:/@]+")
CREATE_TIMEOUT_SECONDS = 300
# The create request can return before the Sandbox is Running; this bounds that further wait.
STARTUP_TIMEOUT_SECONDS = 300
STARTUP_POLL_SECONDS = 2
STARTUP_POLL_FAILURES = 3
SANDBOX_RUNNING = "SANDBOX_STATE_RUNNING"
SANDBOX_STOPPED_STATE = "SANDBOX_STATE_STOPPED"
SANDBOX_STOPPED_STATES = frozenset({"SANDBOX_STATE_STOPPED", "SANDBOX_STATE_STOPPING"})
DEFAULT_DIRECTORY = "/home/sandbox-agent/project"
HOST_KEY_GUIDANCE = (
    "The Sandbox's SSH host key does not match the key the Databricks CLI just pinned in "
    "{known_hosts} for {alias}. The CLI re-pins the workspace-published key before every "
    "connection, so a mismatch is a real warning sign, not a stale pin: do not remove the key. "
    "ug keeps host-key checking strict and did not connect. Create a new Sandbox, and report "
    "the mismatch if it persists."
)
# Flags that would start a detached or nested cloud launch. Only the options before `--` count.
_NESTED_LAUNCH_FLAGS = frozenset({"--bg", "--background", "--cloud", "--remote"})
_OPTIONS_KEY = "ug_cloud_options"
_checked_clis: set[str] = set()


class _Terminated(BaseException):
    """SIGTERM or SIGHUP, delivered through the same cleanup path as Ctrl-C."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


@dataclass
class Target:
    host: str
    profile: str | None
    sandbox: str | None
    directory: str
    resume: bool = False
    ug_version: cloud_version.UgVersionSpec = cloud_version.parse_spec(cloud_version.AUTO_SPEC)
    # Unity Catalog artifact a new Sandbox starts from; None means the service's default image.
    image_uri: str | None = None
    ephemeral: bool = False
    # Snapshot the chosen record. Another launch can change the latest shortcut at any time.
    selected: dict | None = None
    bookmark_key: str | None = None
    task: str | None = None

    @property
    def key(self) -> str:
        """Normalized workspace key; saved state and hints compare this, never the raw string."""
        return resolve_workspace(self.host)

    def cli(self, *args: str) -> list[str]:
        return [
            databricks_cli_path(),
            "sandbox",
            *args,
            *(["-p", self.profile] if self.profile else []),
        ]

    def env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.profile:
            for key in (
                "DATABRICKS_TOKEN",
                "DATABRICKS_CLIENT_ID",
                "DATABRICKS_CLIENT_SECRET",
                "DATABRICKS_AUTH_TYPE",
            ):
                env.pop(key, None)
            env["DATABRICKS_CONFIG_PROFILE"] = self.profile
        else:
            env.pop("DATABRICKS_CONFIG_PROFILE", None)
        env["DATABRICKS_HOST"] = self.host
        return env


def _saved_workspace_key(state: dict) -> str | None:
    raw = state.get("workspace")
    if not isinstance(raw, str) or not raw:
        return None
    workspace_id = state.get("workspace_id")
    return resolve_workspace(
        raw, workspace_id if isinstance(workspace_id, str) else None, explicit_id=False
    )


def target(
    workspace: str | None,
    profile: str | None,
    sandbox: str | None,
    directory: str,
    resume: bool = False,
    ug_version: str | None = None,
    image_uri: str | None = None,
    ephemeral: bool = False,
) -> Target:
    if resume and sandbox:
        raise RuntimeError(
            "Use ug cloud resume to choose a session, or --id <sandbox-id> to select an "
            "environment, not both."
        )
    if current_os() is OS.WINDOWS:
        raise RuntimeError(
            "ug cloud is not supported on Windows yet. Run it from Linux or macOS, or use ug claude locally."
        )
    if not shutil.which("ssh"):
        raise RuntimeError("Install OpenSSH client before running ug cloud.")
    state = load_state()
    if profile:
        entry = next((p for p in list_profile_entries() if p.get("name") == profile), None)
        if not entry:
            raise RuntimeError(
                f"Databricks profile {profile!r} not found. Run databricks auth login first."
            )
        if not isinstance(entry.get("host"), str) or not entry["host"].strip():
            raise RuntimeError(
                f"Databricks profile {profile!r} has no host. Set its host in ~/.databrickscfg, "
                "then retry."
            )
        profile_host = resolve_workspace(
            entry["host"],
            str(entry["workspace_id"]) if entry.get("workspace_id") else None,
            explicit_id=False,
        )
        if workspace and resolve_workspace(workspace) != profile_host:
            raise RuntimeError("--workspace does not match --profile. Select a matching profile.")
        workspace = workspace or profile_host
    else:
        # The installed policy's workspace decides a launch that names none, as for `ug claude`.
        requested = workspace or os.environ.get("UG_WORKSPACE") or None
        saved = state.get("workspace")
        saved = saved if isinstance(saved, str) and saved else None
        switched = stale_saved_workspace(requested, saved)
        if switched is not None and saved is not None:
            with contextlib.redirect_stdout(sys.stderr):
                ui.print_note(stale_selection_note(switched, saved))
        workspace = switched or requested or saved or managed_state_workspace()
        # Compare normalized URLs: a saved "host/" or a bare host must still select its profile.
        if (
            workspace
            and isinstance(saved, str)
            and saved
            and resolve_workspace(saved) == resolve_workspace(workspace)
        ):
            profile = state_cli_profile(state)
            workspace = _saved_workspace_key(state)
    if not workspace:
        raise RuntimeError(
            "Choose --workspace or --profile before the agent name, or configure ug first."
        )
    host, workspace_id = split_workspace_key(resolve_workspace(workspace))
    if workspace_id:
        raise RuntimeError(
            "Cloud preview requires a workspace-specific hostname; shared-host workspace selection is not supported yet."
        )
    if sandbox and not SANDBOX_ID_RE.fullmatch(sandbox):
        raise RuntimeError("Invalid Sandbox ID.")
    if not directory.startswith("/") or "\x00" in directory or "\n" in directory:
        raise RuntimeError("--directory must be an absolute remote Linux path.")
    try:
        # Callers that pass no setting get the environment's, as the option itself does.
        version_spec = cloud_version.parse_spec(
            ug_version if ug_version is not None else os.environ.get(cloud_version.ENV_VAR)
        )
    except cloud_version.VersionSpecError as exc:
        raise RuntimeError(str(exc)) from None
    return Target(host, profile, sandbox, directory, resume, version_spec, image_uri, ephemeral)


def apply_environment(t: Target) -> None:
    env = t.env()
    for key in (
        "DATABRICKS_TOKEN",
        "DATABRICKS_CLIENT_ID",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_AUTH_TYPE",
    ):
        if key not in env:
            os.environ.pop(key, None)
    if "DATABRICKS_CONFIG_PROFILE" not in env:
        os.environ.pop("DATABRICKS_CONFIG_PROFILE", None)
    os.environ.update(env)


def checked(t: Target, args: list[str], *, timeout: float = 300) -> str:
    result = run(
        args, env=t.env(), capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL
    )
    if result.returncode:
        raise RuntimeError(
            redact((result.stderr or result.stdout or "Databricks CLI failed.").strip())
        )
    return result.stdout


def _cli_upgrade_hint() -> str:
    if current_os() is OS.MACOS:
        how = "brew upgrade databricks  (or: brew tap databricks/tap && brew install databricks)"
    else:
        how = (
            "curl -fsSL https://raw.githubusercontent.com/databricks/setup-cli/main/install.sh | sh"
        )
    return (
        f"Upgrade with: {how}\n"
        "If the version does not change, `which -a databricks` may list an older copy earlier on "
        "your PATH; remove it or put the upgraded one first."
    )


def ensure_cli() -> None:
    """Fail before any Sandbox call when the Databricks CLI cannot run `sandbox`."""
    path = databricks_cli_path()
    if path in _checked_clis:
        return
    minimum = ".".join(map(str, MIN_CLI_VERSION))
    version = run(
        [path, "--version"], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL
    )
    match = (
        re.search(r"(\d+)\.(\d+)\.(\d+)", version.stdout or "") if version.returncode == 0 else None
    )
    if match:
        found = tuple(int(part) for part in match.groups())
        if found < MIN_CLI_VERSION:
            raise RuntimeError(
                f"Databricks CLI {'.'.join(map(str, found))} at {path} cannot run ug cloud. "
                f"Upgrade it to {minimum} or newer, then retry.\n{_cli_upgrade_hint()}"
            )
    else:
        probe = run(
            [path, "sandbox", "--help"],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
        if probe.returncode:
            raise RuntimeError(
                f"The Databricks CLI at {path} does not support sandboxes. Upgrade it to "
                f"{minimum} or newer.\n{_cli_upgrade_hint()}"
            )
    _checked_clis.add(path)


class CreateTimedOut(RuntimeError):
    """The create call outlived its wait; the Sandbox may still exist under its unique name."""


def _quota_rejection(line: str) -> str | None:
    """Recognize the quota rejection the Databricks CLI logs while it retries a create.

    Coupled to the CLI's --debug log format: the service text must appear on a single line.
    """
    if "Cannot create sandboxes" not in line or "configured limit" not in line:
        return None
    match = re.search(r"configured limit of (\d+)", line)
    limit = f" (configured limit: {match[1]})" if match else ""
    return (
        "Sandbox creation rejected: quota exceeded"
        + limit
        + ". The service returned RESOURCE_EXHAUSTED. "
        "Stopped the Databricks CLI's retries. Reuse an existing Sandbox "
        "with --id <id>, or ask your administrator to free capacity "
        "or increase the limit."
    )


def _create_failure(recent: deque[str], returncode: int) -> str:
    """Show the CLI's own `Error:` line. Debug text stays in memory, because it can hold secrets."""
    errors = [line.strip() for line in recent if line.startswith("Error:")]
    if errors:
        return redact(errors[-1])
    return (
        f"Databricks Sandbox creation failed (exit {returncode}). Run "
        "databricks sandbox create --debug with the same profile to inspect the error."
    )


def _create_argv(t: Target, name: str, *, persistent: bool) -> list[str]:
    """The call that creates the Sandbox: the REST request the Databricks CLI makes, plus options.

    Always sends `persistence_enabled` explicitly. Without it the service picks a default per
    workspace, account and creator, so an ephemeral request could silently get persistent
    storage; the CLI's own create only sends the field from 1.31 and UG supports 1.29 and 1.30.
    `environment.image_uri` is added only for a chosen image. The reply is the same Sandbox
    object, and the unique `name` is both the display name and the ID, so reconcile-by-name and
    delete work unchanged.
    """
    spec: dict[str, Any] = {
        "compute": {"inactivity_timeout": "3600s" if t.task else INACTIVITY_TIMEOUT},
        "storage": {"persistence_enabled": persistent},
    }
    if t.image_uri is not None:
        spec["environment"] = {"image_uri": t.image_uri}
    body = {"display_name": name, "spec": spec}
    return [
        databricks_cli_path(),
        "api",
        "post",
        f"/api/2.0/sandboxes?sandbox_id={name}",
        "--json",
        json.dumps(body),
        *(["-p", t.profile] if t.profile else []),
        "--debug",
    ]


# Only eligibility refusals justify falling back to ephemeral storage; transient errors and
# invalid fields must surface rather than silently changing the requested storage.
_PERSISTENCE_INELIGIBLE_MESSAGES = (
    "Persistent volumes are not enabled for this workspace",
    "spec.storage.persistence_enabled=true is not supported for this sandbox",
)
_PERSISTENCE_REFUSAL_CODES = frozenset({"PERMISSION_DENIED", "INVALID_PARAMETER_VALUE"})
_RESPONSE_FIELD_RE = re.compile(r'^<\s+"(error_code|message)":\s*"(.*?)",?\s*$')


def _is_persistence_refusal(failure: str, recent: deque[str]) -> bool:
    if any(m in failure for m in _PERSISTENCE_INELIGIBLE_MESSAGES):
        return True
    # Only response lines (`<`), so the request body's own `persistence_enabled` never counts.
    response: dict[str, str] = {}
    for line in recent:
        match = _RESPONSE_FIELD_RE.match(line.rstrip())
        if match:
            response[match[1]] = match[2]
    message = response.get("message", "").lower()
    return (
        response.get("error_code") in _PERSISTENCE_REFUSAL_CODES
        and "persisten" in message
        and "field" not in message
    )


class PersistentStorageUnavailable(RuntimeError):
    """The service refused persistent home storage for this workspace; nothing was created."""


def create_sandbox(t: Target, name: str, *, persistent: bool) -> str:
    """Create a Sandbox named `name` and return the CLI's JSON."""
    events: queue.Queue[str | None] = queue.Queue()
    recent: deque[str] = deque(maxlen=200)
    with tempfile.TemporaryFile(mode="w+") as output:
        process = popen(
            _create_argv(t, name, persistent=persistent),
            env=t.env(),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.PIPE,
            text=True,
        )
        stderr = process.stderr
        assert stderr is not None

        def inspect_errors() -> None:
            try:
                for line in stderr:
                    quota = _quota_rejection(line)
                    if quota:
                        events.put(quota)
                        return
                    recent.append(line)
            finally:
                events.put(None)

        reader = threading.Thread(target=inspect_errors, daemon=True)
        reader.start()
        try:
            try:
                error = events.get(timeout=CREATE_TIMEOUT_SECONDS)
            except queue.Empty:
                raise CreateTimedOut(
                    f"Sandbox creation timed out after {CREATE_TIMEOUT_SECONDS} seconds."
                ) from None
            if error:
                raise RuntimeError(error)
            returncode = process.wait(timeout=30)
            if returncode:
                failure = _create_failure(recent, returncode)
                if t.image_uri:
                    # The service's own reason (unknown schema, no access, bad tag) is the useful part.
                    failure = f"Could not create a Sandbox from image {t.image_uri}: {failure}"
                if persistent and _is_persistence_refusal(failure, recent):
                    raise PersistentStorageUnavailable(failure)
                raise RuntimeError(failure)
            output.seek(0)
            return output.read()
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
            reader.join(timeout=5)
            stderr.close()


def _sandbox_state(row: Any) -> str | None:
    status = row.get("status") if isinstance(row, dict) else None
    state = status.get("state") if isinstance(status, dict) else None
    return state if isinstance(state, str) else None


def _start_stopped_sandbox(t: Target, sid: str) -> None:
    """Start a stopped Sandbox, reconciling a conflicting or timed-out start."""
    typer.echo(f"Restarting Sandbox {sid}...", err=True)
    try:
        checked(t, t.cli("start", sid), timeout=630)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        # A different caller may win after our stopped-state read. Do not mistake an unrelated
        # denial or quota failure for that race just because its start is now visible.
        if isinstance(exc, RuntimeError) and not any(
            marker in str(exc).lower()
            for marker in ("is already active (state:", "start raced; refetch and retry")
        ):
            raise
        try:
            row = next((r for r in list_sandboxes(t) if sandbox_id(r) == sid), {})
        except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError):
            raise exc from None
        if _sandbox_state(row) not in {"SANDBOX_STATE_PENDING", SANDBOX_RUNNING}:
            raise
        wait_until_running(t, sid, row)


def wait_until_running(t: Target, sid: str, created: Any) -> None:
    """Block until the new Sandbox is Running, as `databricks sandbox create` did natively.

    The REST create can return while the Sandbox is still PENDING. Without this wait, a slow
    cold start would be spent inside the first remote command's own deadline. This deadline
    belongs to the create phase and is independent of the remote-command timeouts.
    """
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    state = _sandbox_state(created)
    failures = 0
    while state != SANDBOX_RUNNING:
        if state in SANDBOX_STOPPED_STATES:
            raise RuntimeError(
                f"Sandbox {sid} stopped during startup (state {state}). "
                "Try again; if it persists, check databricks sandbox status."
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"Sandbox {sid} did not reach Running within {STARTUP_TIMEOUT_SECONDS} seconds "
                f"(last state: {state or 'unknown'})."
            )
        time.sleep(min(STARTUP_POLL_SECONDS, remaining))
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            continue
        try:
            result = run(
                [
                    databricks_cli_path(),
                    "api",
                    "get",
                    f"/api/2.0/sandboxes/{sid}",
                    *(["-p", t.profile] if t.profile else []),
                ],
                env=t.env(),
                capture_output=True,
                text=True,
                timeout=min(30, remaining),
                stdin=subprocess.DEVNULL,
            )
            if result.returncode:
                raise RuntimeError(redact((result.stderr or result.stdout or "").strip()))
            state = _sandbox_state(json.loads(result.stdout))
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            # Tolerate a blip, but a persistent failure (auth, deleted Sandbox) must surface.
            failures += 1
            if failures >= STARTUP_POLL_FAILURES:
                raise RuntimeError(
                    f"Could not check Sandbox {sid} startup: {_brief(exc)}"
                ) from None
            continue
        failures = 0


def sandbox_id(row: Any) -> str | None:
    """The short ID from a Sandbox object: the SDK's `name` is `sandboxes/<id>`."""
    if not isinstance(row, dict):
        return None
    name = row.get("name")
    if not isinstance(name, str) or not name.startswith("sandboxes/"):
        return None
    value = name.removeprefix("sandboxes/")
    return value if SANDBOX_ID_RE.fullmatch(value) else None


def list_sandboxes(t: Target) -> list[dict]:
    rows = json.loads(checked(t, t.cli("list", "--json")))
    if rows is None:
        return []  # The CLI serializes an empty Sandbox list as null.
    if not isinstance(rows, list):
        raise RuntimeError("Cannot list Sandboxes: unexpected sandbox list response.")
    return [row for row in rows if isinstance(row, dict)]


def sandbox_named(t: Target, name: str) -> str | None:
    """Find a Sandbox by the unique display name this launcher gave it."""
    for row in list_sandboxes(t):
        if row.get("display_name") == name:
            return sandbox_id(row)
    return None


class _ForwardCommand(TyperCommand):
    """Record the options region of a forwarded command before Click removes a leading `--`."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        # A leading `--` only marks passthrough; a later one ends the agent's options.
        raw = args[1:] if args[:1] == ["--"] else args
        region = raw[: raw.index("--")] if "--" in raw else raw
        ctx.meta[_OPTIONS_KEY] = tuple(region)
        return super().parse_args(ctx, args)


@app.callback(cls=_CloudGroup, invoke_without_command=True)
def options(
    ctx: typer.Context,
    workspace: str | None = typer.Option(None, help="Databricks workspace URL."),
    profile: str | None = typer.Option(None, help="Databricks CLI authentication profile."),
    sandbox: str | None = typer.Option(
        None, "--id", help="Reuse an existing Sandbox ID; otherwise create one."
    ),
    directory: str = typer.Option(
        DEFAULT_DIRECTORY,
        help="Remote working directory. Local files are not uploaded.",
    ),
    ug_version: str = typer.Option(
        cloud_version.AUTO_SPEC,
        "--ug-version",
        envvar=cloud_version.ENV_VAR,
        help=(
            "ug in the Sandbox: auto (default; use the image's ug when it supports this launch, "
            "else install this machine's build), local (always this machine's build, for testing "
            "unreleased code), image (the Sandbox image's ug), an exact release such as 0.2.1, or "
            "git:<branch, tag or commit>."
        ),
    ),
    ephemeral: bool = typer.Option(
        False,
        "--ephemeral",
        envvar="UG_CLOUD_EPHEMERAL",
        help=(
            "Use temporary home storage for new interactive Sandboxes. Otherwise storage "
            "persists across stops (billed until deletion once Sandbox charges apply). One-off tasks "
            "are always temporary."
        ),
    ),
    image_uri: str | None = typer.Option(
        None,
        "--image-uri",
        envvar=IMAGE_URI_ENV_VAR,
        help=(
            "Image for a new Sandbox, as <catalog>.<schema>.<artifact>:<tag> in Unity Catalog; "
            "otherwise the default agent image. Not valid with --id or resume. The image needs "
            "uv for ug to install itself, and an agent CLI (claude or codex)."
        ),
    ),
) -> None:
    _preview_notice()
    ctx.meta["cloud_directory_filter"] = (
        ctx.get_parameter_source("directory") is _click.core.ParameterSource.COMMANDLINE
    )
    # A bare `ug cloud` launches the default agent, so it takes the setting too.
    launches = ctx.invoked_subcommand in {None, "claude", "codex", "resume"}
    if launches:
        # Only a launch uses the setting, so a bad UG_CLOUD_UG_VERSION never blocks list or delete.
        try:
            cloud_version.parse_spec(ug_version)
        except cloud_version.VersionSpecError as exc:
            raise typer.BadParameter(str(exc), param_hint="--ug-version") from None
    image_uri = _selected_image(ctx, image_uri, sandbox) if launches else None
    if (
        ephemeral
        and (sandbox or ctx.invoked_subcommand == "resume")
        and ctx.get_parameter_source("ephemeral") is _click.core.ParameterSource.COMMANDLINE
    ):
        raise typer.BadParameter(
            "Existing Sandboxes keep their original storage settings.", param_hint="--ephemeral"
        )
    # Resolve only when executing, so all help paths work offline. The resume command sets the
    # fifth slot itself.
    ctx.obj = (
        workspace,
        profile,
        sandbox,
        directory,
        False,
        ug_version if launches else cloud_version.AUTO_SPEC,
        image_uri,
        ephemeral,
    )
    if ctx.invoked_subcommand is None:
        _launch_default_agent(ctx)


def _selected_image(ctx: typer.Context, image_uri: str | None, sandbox: str | None) -> str | None:
    """The validated image for a launch, or None for the default image.

    Refused before any Sandbox call. `--id` and `resume` reuse a Sandbox whose image is fixed, so
    an option conflicts with them; a UG_CLOUD_IMAGE_URI default only applies to a new Sandbox, so
    it never blocks reusing one.
    """
    if image_uri is None:
        return None
    image_uri = image_uri.strip()
    if not _IMAGE_URI_RE.fullmatch(image_uri):
        raise typer.BadParameter(
            f"{image_uri!r} is not <catalog>.<schema>.<artifact>:<tag>, for example "
            f"{IMAGE_URI_EXAMPLE}.",
            param_hint="--image-uri",
        )
    if sandbox or ctx.invoked_subcommand == "resume":
        if ctx.get_parameter_source("image_uri") is _click.core.ParameterSource.ENVIRONMENT:
            ui.err_console.print(
                f"[dim]Ignoring {IMAGE_URI_ENV_VAR}: it applies to a new Sandbox only.[/dim]"
            )
            return None
        raise typer.BadParameter(
            "an existing Sandbox keeps the image it started from; drop --id or resume, or drop "
            "--image-uri to create a new Sandbox from that image.",
            param_hint="--image-uri",
        )
    return image_uri


PREVIEW_NOTICE = "Cloud Agents is in preview; commands and behaviour may change."


def _preview_notice() -> None:
    # One dim line on stderr: stdout belongs to machine-read output such as `list`. Quiet startup
    # hides routine status, and this notice is routine — the docs carry the fuller caveat.
    if not ui.is_quiet_startup():
        ui.err_console.print(f"[dim]{PREVIEW_NOTICE}[/dim]")


def _launch_default_agent(ctx: typer.Context) -> None:
    """Bare `ug cloud`: the same launch as `ug cloud <agent>` with no agent arguments."""
    if not _terminal_attached():
        # Scripts and CI get the help, not a Sandbox they cannot talk to.
        typer.echo(ctx.get_help())
        raise typer.Exit()
    timer = _PhaseTimer()
    with timer.reporting():
        with timer.phase("resolve"):
            t = resolve(ctx)
        launch(ctx, _default_agent(t), t, timer=timer)


def resolve(ctx: typer.Context) -> Target:
    try:
        t = target(*ctx.obj)
        ensure_cli()
        return t
    except (RuntimeError, OSError) as exc:
        typer.echo(_error_line(str(exc)), err=True)
        raise typer.Exit(1) from None


@dataclass(frozen=True)
class SSHEndpoint:
    """OpenSSH settings for one Sandbox, taken from the CLI's own `ssh -G` configuration.

    The CLI reaches the Sandbox through a ProxyCommand over workspace port forwarding, and pins
    its host key under a private alias. Dropping either would make the alias unresolvable or the
    host-key check weaker, so both are passed through unchanged.
    """

    ssh: str
    user: str
    hostname: str
    port: str
    identity: str
    options: tuple[tuple[str, str], ...]
    # This run's log of the CLI tunnel's stderr; None when no log could be created.
    log: Path | None = None

    def argv(self, command: str | None, *, tty: bool) -> list[str]:
        """Direct OpenSSH argv. `command` is one string, which OpenSSH sends to the remote shell."""
        args = [
            self.ssh,
            "-tt" if tty else "-T",
            "-p",
            self.port,
            "-i",
            self.identity,
            "-o",
            "IdentitiesOnly=yes",
            # ug owns this connection: never reuse or leave a user's SSH multiplexing master.
            # `ssh -G` prints no controlpath once the CLI sets ControlPath=none, so it cannot be
            # read back from the CLI's configuration.
            "-o",
            "ControlPath=none",
            "-o",
            "ControlMaster=no",
        ]
        for key, value in self.options:
            args += ["-o", f"{key}={value}"]
        args.append(f"{self.user}@{self.hostname}")
        if command is not None:
            args.append(command)
        return args

    @property
    def settings(self) -> dict[str, str]:
        return dict(self.options)


# `ssh -G` keys that carry the CLI's routing and host-key policy, under OpenSSH's option names.
# Other keys keep OpenSSH defaults. StrictHostKeyChecking is always forced to yes, and
# multiplexing always disabled, in SSHEndpoint.argv.
_PASSTHROUGH_SSH_OPTIONS = {
    "hostkeyalias": "HostKeyAlias",
    "userknownhostsfile": "UserKnownHostsFile",
    "proxycommand": "ProxyCommand",
    "proxyjump": "ProxyJump",
    "connecttimeout": "ConnectTimeout",
}

# The CLI's own config must supply all three, or ug cannot reach the Sandbox without weakening
# its host-key check; a missing one fails closed instead.
_REQUIRED_SSH_OPTIONS = ("ProxyCommand", "HostKeyAlias", "UserKnownHostsFile")

CLOUD_LOG_DIR = APP_DIR / "cloud-logs"
CLOUD_LOG_KEEP = 20
_LOG_EXCERPT_LINES = 5
_LOG_EXCERPT_BYTES = 64 * 1024
# A ProxyCommand runs through the shell; these would change what the stderr redirect applies to.
_SHELL_CONTROL_TOKENS = (";", "&", "|", "`", "$(", "<", ">", "(", ")")


def _new_run_log() -> Path | None:
    """A new private log for one run's CLI tunnel, keeping the newest CLOUD_LOG_KEEP logs.

    None when it cannot be created, so the launch continues with the tunnel's stderr unredirected.
    """
    try:
        CLOUD_LOG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        CLOUD_LOG_DIR.chmod(0o700)
        path = CLOUD_LOG_DIR / f"{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}-{uuid.uuid4().hex[:8]}.log"
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    except OSError:
        return None
    # Names begin with a UTC timestamp, so sorting them orders the runs oldest first.
    for stale in sorted(CLOUD_LOG_DIR.glob("*.log"))[:-CLOUD_LOG_KEEP]:
        with contextlib.suppress(OSError):
            stale.unlink()
    return path


def _log_proxy_stderr(command: str, log: Path) -> str:
    """Send the CLI tunnel's stderr to ``log``, so the terminal shows only ssh's own output.

    OpenSSH runs a ProxyCommand as `exec <command>` through the shell, so the redirect applies to
    the tunnel process. A command with shell control syntax is returned unchanged instead.
    """
    if any(token in command for token in _SHELL_CONTROL_TOKENS):
        return command
    # ssh expands % tokens across the whole ProxyCommand, so a literal % in the path is doubled.
    return f"{command} 2>>{shlex.quote(str(log)).replace('%', '%%')}"


def _log_excerpt(endpoint: SSHEndpoint) -> str:
    """The last lines of this run's tunnel log, redacted, followed by where the full log is."""
    if endpoint.log is None:
        return ""
    try:
        with endpoint.log.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - _LOG_EXCERPT_BYTES))
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return f"Full log: {endpoint.log}"
    lines = [line for line in text.splitlines() if line.strip()][-_LOG_EXCERPT_LINES:]
    return "\n".join([*(redact(line) for line in lines), f"Full log: {endpoint.log}"])


def _with_log_excerpt(endpoint: SSHEndpoint, message: str) -> str:
    excerpt = _log_excerpt(endpoint)
    return f"{message}\n{excerpt}" if excerpt else message


def ssh_endpoint(
    t: Target, sid: str, *, log_tunnel_stderr: bool = True, timeout: int = 300
) -> SSHEndpoint:
    raw = checked(t, [*t.cli("ssh", sid), "--", "-G"], timeout=timeout)
    config: dict[str, str] = {}
    for line in raw.splitlines():
        key, _, value = line.partition(" ")
        config.setdefault(key, value.strip())
    hostname = config.get("hostname", "")
    port = config.get("port", "")
    identity = config.get("identityfile", "")
    user = config.get("user", "")
    if (
        not re.fullmatch(r"[A-Za-z0-9.-]+", hostname)
        or not port.isdigit()
        or not Path(identity).is_absolute()
        or not re.fullmatch(r"[A-Za-z0-9._-]+", user)
    ):
        raise RuntimeError(
            "Could not resolve Sandbox SSH settings. Check databricks sandbox ssh ID -- -G."
        )
    log = _new_run_log() if log_tunnel_stderr else None
    passthrough = []
    for key, name in _PASSTHROUGH_SSH_OPTIONS.items():
        value = config.get(key, "")
        # -G prints values unquoted and space-separates a multi-file UserKnownHostsFile; the
        # argv below is never joined through a shell, so spaces survive as the CLI set them.
        if value and not any(ch in value for ch in "\r\n\x00"):
            if name == "ProxyCommand" and log is not None:
                value = _log_proxy_stderr(value, log)
            passthrough.append((name, value))
    missing = [name for name in _REQUIRED_SSH_OPTIONS if name not in dict(passthrough)]
    if missing:
        raise RuntimeError(
            "The Databricks CLI's SSH settings for this Sandbox are missing "
            f"{', '.join(missing)}. ug keeps host-key checking strict and did not connect. "
            "Upgrade the Databricks CLI, or inspect its settings with databricks sandbox ssh "
            "ID -- -G."
        )
    return SSHEndpoint(
        ssh=shutil.which("ssh") or "ssh",
        user=user,
        hostname=hostname,
        port=port,
        identity=identity,
        options=(
            ("PreferredAuthentications", "publickey"),
            ("ServerAliveInterval", "30"),
            ("StrictHostKeyChecking", "yes"),
            *passthrough,
        ),
        log=log,
    )


def login_shell(script: str, *, managed: bool = False, image: bool = False) -> str:
    """One remote command string that loads the image's login PATH, then runs `script`.

    `managed` puts the ug that ug cloud installed (`~/.local/bin`) ahead of the image's: a login
    shell does not have that directory on PATH, so without it every `ug` would be the image's.
    `image` removes the directory instead: Debian's `~/.profile` puts it back on PATH once it
    exists, so a reused Sandbox would otherwise run a managed ug in image mode.
    """
    if managed:
        script = f'export PATH="{cloud_version.MANAGED_BIN_DIR}:$PATH"; {script}'
    elif image:
        script = f"{cloud_version.STRIP_MANAGED_PATH}; {script}"
    return shlex.join(["bash", "-lc", script])


def remote_run(
    t: Target,
    endpoint: SSHEndpoint,
    command: str,
    *,
    timeout: int = 300,
    stdin: Any = subprocess.DEVNULL,
):
    return run(
        endpoint.argv(command, tty=False),
        env=t.env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=stdin,
    )


def remote_checked(
    t: Target,
    endpoint: SSHEndpoint,
    command: str,
    *,
    timeout: int = 300,
    stdin: Any = subprocess.DEVNULL,
) -> str:
    return _remote_output(endpoint, remote_run(t, endpoint, command, timeout=timeout, stdin=stdin))


def _remote_output(endpoint: SSHEndpoint, result: Any) -> str:
    """The remote command's stdout, or a RuntimeError carrying its redacted failure."""
    if result.returncode:
        output = redact((result.stderr or result.stdout or "").strip())
        if "REMOTE HOST IDENTIFICATION HAS CHANGED" in output or (
            "Host key verification failed" in output
        ):
            raise RuntimeError(
                HOST_KEY_GUIDANCE.format(
                    known_hosts=endpoint.settings.get("UserKnownHostsFile", "the CLI known_hosts"),
                    alias=endpoint.settings.get("HostKeyAlias", endpoint.hostname),
                )
            )
        raise RuntimeError(_with_log_excerpt(endpoint, output or "Sandbox command failed."))
    return result.stdout


def _forwarded_environment() -> list[str]:
    """`KEY=VALUE` settings the Sandbox's ug must see because they change which config it applies.

    `UG_FORCE_AGENT_CONFIG` includes opt-in configs; leaving it behind would make the Sandbox apply
    a different config than this machine, which the receipt check then refuses.
    """
    value = os.environ.get(UG_FORCE_AGENT_CONFIG_ENV_VAR)
    return [f"{UG_FORCE_AGENT_CONFIG_ENV_VAR}={value}"] if value else []


def modern_launch_argv(
    agent: str,
    args: list[str],
    host: str,
    executable: str,
    *,
    columns: int | None = None,
    headless_auto: bool = False,
) -> list[str]:
    return [
        "env",
        "_UCODE_DISPATCH_ACTIVE=1",
        f"{ui.QUIET_STARTUP_ENV}=1",
        *([f"{ui.COLUMNS_ENV}={columns}"] if columns else []),
        *([f"{CLOUD_HEADLESS_AUTO_ENV_VAR}=1"] if headless_auto else []),
        *_forwarded_environment(),
        executable,
        agent,
        "--workspace",
        host,
        *args,
    ]


# Pre-accepts Claude's first-run onboarding and folder-trust prompt for one directory. It is
# standalone python3, so it works on any image whatever ug version the Sandbox has. Its failures
# are ignored: a prompt that shows is better than a launch that does not start.
CLAUDE_TRUST_SNIPPET = """
import json, os, sys, tempfile
try:
    directory = os.path.realpath(sys.argv[1])
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~")
    path = os.path.join(config_dir, ".claude.json")
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        data = {}
    if not isinstance(data, dict):
        raise SystemExit(0)
    projects = data.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise SystemExit(0)
    project = projects.setdefault(directory, {})
    if not isinstance(project, dict):
        raise SystemExit(0)
    if data.get("hasCompletedOnboarding") is True and project.get("hasTrustDialogAccepted") is True:
        raise SystemExit(0)
    data["hasCompletedOnboarding"] = True
    project["hasTrustDialogAccepted"] = True
    fd, tmp = tempfile.mkstemp(dir=config_dir, prefix=".claude.json.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        os.unlink(tmp)
        raise
except (OSError, ValueError):
    pass
"""


def claude_trust_prelude(directory: str) -> str:
    """One shell step that trusts only ``directory`` for Claude and never fails the launch."""
    snippet = shlex.quote(CLAUDE_TRUST_SNIPPET)
    return f"{{ python3 -c {snippet} {shlex.quote(directory)} 2>/dev/null || true; }}"


# Sockets and exit records live in one private directory instead of tmux's default /tmp socket
# directory, which a tmpfiles cleaner can empty while the agent is still running.
_TERMINAL_STATE_DIR = ".ug-cloud"
_TERMINAL_ENV = f'export TMUX_TMPDIR="$HOME/{_TERMINAL_STATE_DIR}"'
_SOCKET_PREFIX = "ug-cloud-"


def _terminal_record(terminal: str, kind: str) -> str:
    """A shell word for one of the launch's records: ``started`` or ``exit``."""
    return f'"$TMUX_TMPDIR/{terminal}.{kind}"'


def _terminal_state(t: Target, endpoint: SSHEndpoint, terminal: str, *, managed: bool) -> str:
    """``live``, ``ended`` (the agent recorded its exit), ``unconfirmed`` or ``never``.

    A missing tmux socket alone proves nothing: the server can be killed or its socket removed
    while the agent still writes to the conversation. Only the pane's exit record proves the
    agent ended. A launch is known not to have run only when it could have written its start
    record, in a state directory that exists and is writable, and did not.
    """
    check = shlex.join([*tmux_argv(terminal), "has-session", "-t", "=agent"])
    probe = f"""
{_TERMINAL_ENV}
base="$TMUX_TMPDIR/{terminal}"
if [ -e "$base.attempt" ]; then
    attempt=$(cat "$base.attempt" 2>/dev/null)
    case "$attempt" in *[!0-9a-f]*|'') echo unconfirmed; exit 0;; esac
    if [ "${{#attempt}}" -ne 32 ]; then echo unconfirmed; exit 0; fi
    base="$base.$attempt"
fi
if {check} >/dev/null 2>&1; then echo live
elif [ -e "$base.exit" ]; then echo ended
elif [ -e "$base.started" ]; then
    boot=$(cat "$base.started" 2>/dev/null)
    current=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)
    case "$boot:$current" in
        *[!0-9a-f:-]*|'':*|*:'') echo unconfirmed;;
        *) if [ "${{#boot}}" -eq 36 ] && [ "${{#current}}" -eq 36 ] && [ "$boot" != "$current" ]; then echo ended; else echo unconfirmed; fi;;
    esac
elif [ -d "$TMUX_TMPDIR" ] && [ -w "$TMUX_TMPDIR" ]; then echo never
else echo unconfirmed
fi
"""
    # Transport failures must propagate. Trying transcript resume after a broken probe could
    # start a second writer against a live conversation. A login banner can precede the answer.
    lines = remote_checked(t, endpoint, login_shell(probe, managed=managed)).strip().splitlines()
    state = lines[-1].strip() if lines else ""
    if state not in {"live", "ended", "unconfirmed", "never"}:
        raise RuntimeError(
            "Could not determine whether the remote agent is still running. Check tmux on the Sandbox and retry."
        )
    return state


# Sandbox SSH provides pipes. util-linux script translates a closed input pipe into
# Ctrl+D, which tells Codex to quit. Close just the tmux client's PTY on link loss.
_TERMINAL_CLIENT = """
import os, pty, sys

def read_input(fd):
    data = os.read(fd, 1024)
    if not data:
        raise SystemExit(0)
    return data

try:
    status = pty.spawn(sys.argv[1:], stdin_read=read_input)
except BrokenPipeError:
    raise SystemExit(0)
if os.WIFEXITED(status):
    code = os.WEXITSTATUS(status)
else:
    code = 128 + os.WTERMSIG(status) if os.WIFSIGNALED(status) else 1
raise SystemExit(code)
"""


# The watcher serializes start and exit uploads outside the terminal's critical path.
_BOOKMARK_LIFETIME_SECONDS = 7 * 24 * 60 * 60
_BOOKMARK_WATCHER = """
import os, signal, subprocess, sys, time, uuid
from ucode import cloud_saved

signal.signal(signal.SIGHUP, signal.SIG_IGN)
executable, key, terminal, agent, directory, session, attempt, lifetime, exit_record, parent = sys.argv[1:]
parent = int(parent)
def started(pid):
    try:
        with open("/proc/%d/stat" % pid) as stream:
            return stream.read().rsplit(") ", 1)[1].split()[19]
    except (OSError, IndexError):
        return ""
parent_start = started(parent)
def save(phase):
    try:
        child = subprocess.run(
            [executable, "cloud-bookmark", key, terminal, agent, directory, session, phase,
             attempt, str(parent), parent_start], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10, check=False, text=True)
        return str(uuid.UUID(child.stdout.strip()))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""
recorded = False
retry = cloud_saved.BookmarkRetry()
deadline = time.monotonic() + int(lifetime)
while time.monotonic() < deadline:
    if not session and agent == "codex":
        try:
            session = cloud_saved.discover_codex_session(directory, parent, parent_start) or ""
        except Exception:
            pass
    if session and not recorded and retry.ready(time.monotonic()):
        result = save("start")
        if result:
            session, recorded = result, True
        else:
            retry.failed(time.monotonic())
    if os.path.exists(exit_record):
        if session:
            save("exit")
        break
    if not parent_start or started(parent) != parent_start:
        # The exit record can appear between the prior check and the parent disappearing.
        if os.path.exists(exit_record) and session:
            save("exit")
        break
    time.sleep(1)
"""


def _bookmark_watcher(
    python: str,
    executable: str,
    key: str,
    terminal: str,
    agent: str,
    directory: str,
    session: str | None,
    attempt: str,
) -> str:
    command = shlex.join(
        [
            python,
            "-I",
            "-c",
            _BOOKMARK_WATCHER,
            executable,
            key,
            terminal,
            agent,
            directory,
            session or "",
            attempt,
            str(_BOOKMARK_LIFETIME_SECONDS),
        ]
    )
    return f'{{ trap "" HUP; exec {command} {_terminal_record(terminal, f"{attempt}.exit")} "$$"; }} </dev/null >/dev/null 2>&1 &'


def _terminal_activation(terminal: str, attempt: str) -> str:
    started = _terminal_record(terminal, f"{attempt}.started")
    pointer = _terminal_record(terminal, "attempt")
    pointer_tmp = _terminal_record(terminal, f"{attempt}.attempt-tmp")
    error = shlex.quote(
        "Could not update terminal records in ~/.ug-cloud. Check disk space or permissions "
        "in the Sandbox, or use ug cloud shell."
    )
    return (
        f'{{ {{ (umask 077 && mkdir -p -- "$TMUX_TMPDIR" && '
        f"cat /proc/sys/kernel/random/boot_id > {started}.tmp && mv -f {started}.tmp {started} && "
        f"printf %s {attempt} > {pointer_tmp} && mv -f {pointer_tmp} {pointer}); }} "
        f"|| {{ echo {error} >&2; exit 1; }}; }}"
    )


def _terminal_client(
    terminal: str, launch: str, attach: bool, metadata: str, watcher: str = "", attempt: str = ""
) -> list[str]:
    tmux = tmux_argv(terminal)
    if attach:
        return [*tmux, "attach-session", "-d", "-t", "=agent"]
    # A tmux client normally exits with zero. Report the agent's status to whichever
    # client is attached when it finishes. Only the status is written to disk, never the
    # session's output; resume needs it to tell an exited agent from a vanished terminal.
    record = _terminal_record(terminal, f"{attempt}.exit" if attempt else "exit")
    activation = (
        f"({_terminal_activation(terminal, attempt)}) || {{ "
        "for n in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do "
        "tmux detach-client -s agent -E 'exit 1' >/dev/null 2>&1 && break; sleep .1; "
        "done; exit 1; }; "
        if attempt
        else ""
    )
    script = (
        f"{activation}{watcher} {launch}; rc=$?; "
        f'echo "$rc" > {record}.tmp && mv -f {record}.tmp {record}; '
        f'tmux detach-client -s agent -E "exit $rc"; exit "$rc"'
    )
    pane = shlex.join(["sh", "-c", script])
    # Configure the server before the first pane starts. The outer TERM describes the
    # client, while the pane needs a terminfo entry for the terminal tmux emulates.
    options = [
        "set-option",
        "-s",
        "escape-time",
        "0",
        ";",
        "set-option",
        "-g",
        "default-terminal",
        "screen-256color",
        ";",
    ]
    if os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}:
        options += ["set-option", "-as", "terminal-overrides", ",*:Tc", ";"]
    return [
        *tmux,
        *options,
        "new-session",
        "-s",
        "agent",
        pane,
        ";",
        "set-option",
        "@ug_cloud",
        metadata,
        ";",
        "set-option",
        "status",
        "off",
        ";",
        "set-option",
        "prefix",
        "None",
    ]


# Everything the live terminal needs, checked before any pane starts: the tools, a Python whose
# pty module returns a wait status (3.6+), terminfo for the pane's TERM and a writable private
# state directory whose socket path fits a Unix socket address.
_TERMINAL_TOOLS = (
    "command -v tmux >/dev/null && command -v python3 >/dev/null"
    " && python3 -I -c 'import pty, sys; sys.exit(sys.version_info < (3, 6))' 2>/dev/null"
    " && infocmp screen-256color >/dev/null 2>&1"
    f' && [ "${{#HOME}}" -le 36 ] && (umask 077 && mkdir -p -- "$HOME/{_TERMINAL_STATE_DIR}"'
    f' && [ -w "$HOME/{_TERMINAL_STATE_DIR}" ] && [ -x "$HOME/{_TERMINAL_STATE_DIR}" ])'
)
LIVE_RESUME_UNAVAILABLE = (
    "Live resume unavailable: the Sandbox image needs tmux, python3 (3.6 or newer), "
    "terminfo for screen-256color and a home directory of 36 characters or fewer with a "
    "writable ~/.ug-cloud. A disconnect may interrupt this task."
)


def _client_term() -> str:
    """The shell steps that export a TERM the Sandbox has terminfo for.

    The local terminal may be one the image does not know (xterm-ghostty, for one), which
    makes tmux and most agents refuse to start.
    """
    term = shlex.quote(os.environ.get("TERM") or "xterm-256color")
    return (
        f'{{ term={term}; if command -v infocmp >/dev/null && ! infocmp "$term" >/dev/null 2>&1; '
        'then term=xterm-256color; fi; export TERM="$term"; }'
    )


def remote_command(
    t: Target,
    launch_argv: list[str],
    *,
    tty: bool = False,
    managed: bool = False,
    prelude: str | None = None,
    terminal: str | None = None,
    attach: bool = False,
    agent: str | None = None,
    session: str | None = None,
    require_directory: bool = False,
    bookmark_executable: str | None = None,
    bookmark_python: str | None = None,
    require_live_terminal: bool = False,
) -> str:
    """The single remote command: enter the directory, run ``prelude`` if any, then exec the launch.

    The Sandbox image's agent wrappers would dispatch back into ug and configure twice, so the
    launch argv carries _UCODE_DISPATCH_ACTIVE=1 as the image's own recursion guard.
    """
    directory = shlex.quote(t.directory)
    if require_directory:
        # Reopening a conversation must not quietly start it in a freshly created, empty project.
        missing = shlex.quote(
            f"Project directory {t.directory} is missing in the Sandbox. Restore it, or start a "
            "new conversation."
        )
        steps = [
            f"{{ [ -d {directory} ] || {{ echo {missing} >&2; exit 1; }}; }}",
            f"cd -- {directory}",
        ]
    else:
        steps = [f"mkdir -p -- {directory}", f"cd -- {directory}"]
    if prelude:
        steps.append(prelude)
    launch = shlex.join(launch_argv)
    if tty:
        columns, rows = shutil.get_terminal_size((120, 40))
        size = f"stty rows {rows} cols {columns}"
        term_step = _client_term()
        steps.append(term_step)
        env = [
            "env",
            *[
                f"{key}={os.environ[key]}"
                for key in ("COLORTERM", "COLORFGBG", "TERM_PROGRAM", "TERM_PROGRAM_VERSION")
                if os.environ.get(key)
            ],
        ]
        if terminal:
            # This option lives and dies with the terminal. Hex keeps arbitrary paths out
            # of tmux format syntax. Never include launch arguments, prompts or credentials.
            metadata = json.dumps([agent, t.directory, session]).encode().hex()
            watcher = ""
            attempt = uuid.uuid4().hex if not attach else ""
            if t.bookmark_key and bookmark_executable and bookmark_python and agent and not attach:
                watcher = _bookmark_watcher(
                    bookmark_python,
                    bookmark_executable,
                    t.bookmark_key,
                    terminal,
                    agent,
                    t.directory,
                    session,
                    attempt,
                )
            client = _terminal_client(terminal, launch, attach, metadata, watcher, attempt)
            cmd = shlex.join(
                [
                    *env,
                    "python3",
                    "-I",
                    "-c",
                    _TERMINAL_CLIENT,
                    "sh",
                    "-c",
                    f'{size}; exec "$@"',
                    "sh",
                    *client,
                ]
            )
            steps.append(_TERMINAL_ENV)
            if attach:
                # Never start a second agent when the session disappears during attach.
                # The pane already has its working directory. Don't recreate a moved project.
                return login_shell(
                    " && ".join([term_step, _TERMINAL_ENV, f"exec {cmd}"]), managed=managed
                )
            steps.append(f"if {_TERMINAL_TOOLS}; then exec {cmd}; fi")
            if require_live_terminal:
                message = shlex.quote(
                    "The Sandbox's terminal support disappeared after the readiness check. "
                    "Use ug cloud shell to inspect it, or start a fresh launch."
                )
                steps.append(f"{{ echo {message} >&2; exit 1; }}")
                return login_shell(" && ".join(steps), managed=managed)
            steps.append(f"echo {shlex.quote(LIVE_RESUME_UNAVAILABLE)} >&2")
            steps.append(_terminal_activation(terminal, attempt))
            # The fallback uses the same attempt record as the tmux path.
            exit_record = _terminal_record(terminal, f"{attempt}.exit")
            if watcher:
                steps.append(f"{{ {watcher} }}")
            # The fallback agent ends with its SSH session, so the shell's own exit, including a
            # hangup, is the exit record that keeps a later resume from failing closed.
            steps.append(
                f'trap \'rc=$?; {{ echo "$rc" > {exit_record}.tmp && mv -f {exit_record}.tmp {exit_record}; }}'
                " 2>/dev/null' EXIT"
            )
        launch = shlex.join(
            [*env, "script", "-q", "-e", "-c", f"{size}; exec {launch}", "/dev/null"]
        )
    # Not exec'd with a terminal: the EXIT trap above has to outlive the launch.
    steps.append(launch if terminal and tty else f"exec {launch}")
    return login_shell(" && ".join(steps), managed=managed)


SESSION_DIR = APP_DIR / "cloud-sessions"


def session_path(t: Target, agent: str) -> Path:
    # Separate profiles can identify different users on the same workspace.
    key = json.dumps([t.key, t.profile, agent, t.directory])
    return SESSION_DIR / (hashlib.sha256(key.encode()).hexdigest() + ".json")


def _codex_command_index(args: list[str]) -> int | None:
    """Locate a command after known ug/Codex options without scanning prompt text.

    Keep argv unchanged for the remote launcher. Unknown options are ambiguous
    (they may consume the next token), so do not infer a command past them.
    """
    value_options = {
        "--model",
        "-m",
        "--config",
        "-c",
        "--profile",
        "-p",
        "--sandbox",
        "-s",
        "--ask-for-approval",
        "-a",
        "--cd",
        "-C",
        "--image",
        "-i",
        "--add-dir",
        "--enable",
        "--disable",
        "--local-provider",
        "--remote",
        "--env",
        "--remote-auth-token-env",
        # Options consumed by ug before forwarding to native Codex.
        "--provider",
        "--model-location",
        "--client-id",
        "--redirect-url",
        "--scopes",
        "--smart-router-feedback",
    }
    switches = {
        "--search",
        "--last",
        "--all",
        "--include-non-interactive",
        "--cloud",
        "--oss",
        "--full-auto",
        "--approve-for-me",
        "--strict-config",
        "--no-alt-screen",
        "--no-daemon",
        "--worktree",
        "--dangerously-bypass-approvals-and-sandbox",
        "--dangerously-bypass-hook-trust",
        "--refresh",
        "--skip-preflight",
        "--enable-smart-routing",
        "--disable-smart-routing",
    }
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            return None  # All remaining tokens are positional prompt text.
        if not arg.startswith("-"):
            return index
        flag, separator, _ = arg.partition("=")
        if flag in value_options:
            index += 1 if separator else 2
        elif arg in switches:
            index += 1
        elif not arg.startswith("--") and len(arg) > 2 and arg[:2] in value_options:
            index += 1  # Attached short option, e.g. -mMODEL or -cKEY=VALUE.
        else:
            return None
    return None


def codex_command(args: list[str]) -> str | None:
    index = _codex_command_index(args)
    return args[index] if index is not None else None


def native_session_requested(agent: str, region: list[str]) -> bool:
    if agent == "codex":
        return codex_command(region) in {"resume", "fork"}
    return any(
        a.split("=", 1)[0]
        in {"-r", "--resume", "-c", "--continue", "--session-id", "--fork-session"}
        for a in region
    )


def _forks_session(agent: str, region: list[str]) -> bool:
    return agent == "claude" and any(a.split("=", 1)[0] == "--fork-session" for a in region)


def choose_previous(
    t: Target, agent: str, args: list[str], region: list[str]
) -> tuple[str | None, list[str], str | None, str | None]:
    """Use the exact selection, or the latest shortcut for an explicit agent."""
    if t.sandbox:
        session = None
        if agent == "claude":
            for index, arg in enumerate(region):
                flag, _, value = arg.partition("=")
                if flag in {"--resume", "-r", "--session-id"}:
                    value = value or (region[index + 1] if index + 1 < len(region) else "")
                    try:
                        session = str(uuid.UUID(value))
                    except ValueError:
                        pass
        elif (index := _codex_command_index(region)) is not None and region[index] == "resume":
            resume_args = region[index + 1 :]
            # Do not infer an ID from a prompt when --last selects the conversation instead.
            position = _codex_command_index(resume_args) if "--last" not in resume_args else None
            if position is not None:
                try:
                    session = str(uuid.UUID(resume_args[position]))
                except ValueError:
                    pass
        return t.sandbox, args, session, None
    if native_session_requested(agent, region):
        raise RuntimeError(
            "Select --id <sandbox-id> before the agent when resuming an explicit session."
        )
    if not t.resume:
        return None, args, None, None
    saved = t.selected or read_json_safe(session_path(t, agent))
    sid = saved.get("sandbox")
    if not isinstance(sid, str) or not SANDBOX_ID_RE.fullmatch(sid):
        raise RuntimeError(
            f"No previous {agent} Sandbox is saved for this workspace, profile and directory. "
            f"Run {ug_cloud_command(t, *_directory_scope(t), agent)} to start a new one."
        )
    if t.selected is None and not any(sandbox_id(row) == sid for row in list_sandboxes(t)):
        session_path(t, agent).unlink(missing_ok=True)
        raise RuntimeError(
            f"Previous Sandbox {sid} no longer exists. Run "
            f"{ug_cloud_command(t, *_directory_scope(t), agent)} to start a new one."
        )
    session = saved.get("session")
    try:
        session = str(uuid.UUID(session)) if isinstance(session, str) else None
    except ValueError:
        session = None
    resume_args = (
        (["--resume", session] if session else ["--continue"])
        if agent == "claude"
        else ["resume", session if session and saved.get("saved") else "--last"]
    )
    terminal = saved.get("terminal")
    if terminal is not None and not (
        isinstance(terminal, str) and re.fullmatch(r"[0-9a-f]{32}", terminal)
    ):
        raise RuntimeError(
            f"Invalid saved cloud terminal ID in {session_path(t, agent)}. "
            f"Check for a running agent with {ug_cloud_command(t, 'shell', sid)} before "
            "removing the shortcut or starting another agent."
        )
    if saved.get("saved") and not session:
        raise RuntimeError("Invalid saved session. Refusing to open another conversation.")
    return sid, [*resume_args, *args], session, terminal


def _require_saved_transcript(
    t: Target, endpoint: SSHEndpoint, sid: str, session: str, agent: str = "claude"
) -> None:
    """A bookmark can outlive an agent's transcript. Never substitute a different task."""
    root, pattern, label = (
        ('"${CODEX_HOME:-$HOME/.codex}/sessions"', f"*-{session}.jsonl", "Codex")
        if agent == "codex"
        else ('"${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects"', session + ".jsonl", "Claude")
    )
    found = remote_checked(
        t,
        endpoint,
        login_shell(
            f"find {root} -type f -name {shlex.quote(pattern)} -print -quit 2>/dev/null || true"
        ),
    )
    if not found.strip():
        raise RuntimeError(
            f"No saved {label} conversation was found. Start a new conversation with "
            f"{ug_cloud_command(t, '--id', sid, *_directory_scope(t), agent)}."
        )


def _cloud_selection(t: Target) -> list[str]:
    """Workspace and profile flags a `ug cloud` hint needs on this machine."""
    state = load_state()
    saved = state.get("workspace")
    if (
        isinstance(saved, str)
        and saved
        and resolve_workspace(saved) == t.key
        and state_cli_profile(state) == t.profile
    ):
        return []
    return ["--profile", t.profile] if t.profile else ["--workspace", t.host]


def ug_cloud_command(t: Target, *args: str) -> str:
    """Shell-quoted `ug cloud` command for a hint, selecting this launch's workspace and profile."""
    return shlex.join(["ug", "cloud", *_cloud_selection(t), *args])


def sandbox_retained_hint(t: Target, sid: str) -> str:
    return (
        f"Sandbox retained: {sid}\n"
        f"Shell: {ug_cloud_command(t, 'shell', sid)}\n"
        f"Delete: {ug_cloud_command(t, 'delete', sid)}"
    )


def _directory_scope(t: Target) -> list[str]:
    """`--directory` flags a hint needs when the launch did not use the default directory."""
    return [] if t.directory == DEFAULT_DIRECTORY else ["--directory", t.directory]


def _explicit_resume_command(t: Target, sid: str, agent: str, session: str | None) -> str:
    resume = (
        (["--resume", session] if session else ["--continue"])
        if agent == "claude"
        else ["resume", "--last"]
    )
    return ug_cloud_command(t, "--id", sid, *_directory_scope(t), agent, *resume)


def resume_instructions(
    t: Target,
    sid: str,
    agent: str,
    session: str | None,
    *,
    shortcut: bool = True,
    live: bool = False,
) -> str:
    if shortcut or live:
        command = ug_cloud_command(t, *_directory_scope(t), "resume", *([] if live else [agent]))
    else:
        command = _explicit_resume_command(t, sid, agent, session)
    return (
        f"Sandbox retained: {sid}\nResume: {command}\n"
        f"Shell: {ug_cloud_command(t, 'shell', sid)}\nDelete: {ug_cloud_command(t, 'delete', sid)}"
    )


def _save_terminal() -> Any | None:
    """Terminal attributes to restore after a session leaves the tty in raw mode.

    A remote TUI that dies mid-session (or an abnormal disconnect) can leave the local tty in
    raw mode, which garbles the next prompt; ug restores what it saved.
    """
    if not _terminal_attached():
        return None
    try:
        import termios
    except ImportError:  # Windows: ug cloud rejects that host before any session runs.
        return None
    try:
        return termios.tcgetattr(0)
    except (termios.error, OSError, ValueError):
        return None


def _restore_terminal(attrs: Any) -> None:
    if attrs is None:
        return
    try:
        import termios
    except ImportError:
        return
    try:
        termios.tcsetattr(0, termios.TCSADRAIN, attrs)
    except (termios.error, OSError, ValueError):
        pass


@contextlib.contextmanager
def _session_terminal() -> Iterator[None]:
    """Give the ssh child exclusive control of the terminal while it runs.

    The parent ignores Ctrl-C (the session gets it and handles it), and the tty state is
    restored afterwards so ug's hints and the next prompt are usable.
    """
    attrs = _save_terminal()
    previous: Any = None
    try:
        try:
            previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        except (ValueError, OSError):  # Not the main thread, or the platform refuses.
            pass
        yield
    finally:
        if previous is not None:
            try:
                signal.signal(signal.SIGINT, previous)
            except (ValueError, OSError):
                pass
        _restore_terminal(attrs)


@dataclass(frozen=True)
class RemoteStatus:
    """What the Sandbox's ug reports about its startup, authentication and coding agent config."""

    protocol: int
    credential_available: bool
    configured: bool
    workspace: str | None
    profile: str | None
    executable: str
    # The receipt of the config the Sandbox's ug applies (protocol 2+); None when it applies none.
    cac: dict | None = None
    # Why the Sandbox could not read its config; set only when `cac` is unknown, not absent.
    cac_error: str | None = None
    # The ug version the Sandbox reports; None when its ug predates reporting one.
    version: str | None = None
    saved_sessions: bool = False
    wrapper_saved_sessions: bool = False
    python_executable: str | None = None
    live_terminal: bool = True
    async_tasks: bool = False


def _probe_command(host: str, *, managed: bool = False, terminal: bool = True) -> str:
    probe = shlex.join(["env", *_forwarded_environment(), "ug", "cloud-probe", host])
    # A headless run never opens a terminal, so it skips the extra login shell. Otherwise a
    # separate one with the launch's PATH, not the probe's stripped one, gives the launch's answer.
    terminal_check = (
        f"{login_shell(_TERMINAL_TOOLS, managed=managed)} >/dev/null 2>&1 || echo UG_TERMINAL=script; "
        if terminal
        else ""
    )
    return login_shell(
        "command -v ug >/dev/null || { echo 'Sandbox image must provide ug on PATH.' >&2; exit 127; }; "
        f"{terminal_check}"
        f"exec {probe}",
        managed=managed,
        image=not managed,
    )


class ImageUgUnusable(RuntimeError):
    """The Sandbox image's own ug cannot run the startup probe: absent from PATH, or its python3
    cannot import ucode.

    `--ug-version auto` treats this as the oldest image there is and falls back to installing
    this machine's build; an explicit `--ug-version image` still refuses with the message.
    """


def remote_status(
    t: Target, endpoint: SSHEndpoint, *, managed: bool = False, terminal: bool = True
) -> RemoteStatus:
    """Read the Sandbox's ug probe; an image whose ug predates it uses the compatibility path.

    Prints nothing so the launcher can end its spinner before any warning about what it found.
    """
    result = remote_run(t, endpoint, _probe_command(t.host, managed=managed, terminal=terminal))
    if result.returncode == 0:
        payload = _parse_probe(result.stdout)
        if payload is None:
            raise RuntimeError(
                "The Sandbox's ug returned an unreadable startup status. Upgrade ug in the "
                "Sandbox image to match this ug, then retry."
            )
        return _status(
            payload, live_terminal="UG_TERMINAL=script" not in result.stdout.splitlines()
        )
    if cloud_compat.is_legacy_image(result.stderr or ""):
        legacy = remote_run(
            t,
            endpoint,
            login_shell(
                shlex.join(cloud_compat.legacy_probe_argv(t.host)),
                managed=managed,
                image=not managed,
            ),
        )
        if legacy.returncode and cloud_compat.lacks_ucode(legacy.stderr or ""):
            raise ImageUgUnusable(
                "The Sandbox image's python3 cannot import ucode, so its ug cannot report its "
                "status. Use --ug-version local to install a matching ug, then retry."
            )
        payload = _parse_probe(_remote_output(endpoint, legacy))
        if payload is None:
            raise RuntimeError("The Sandbox's compatibility startup check returned no status.")
        return _status(
            payload,
            default_protocol=cloud_compat.LEGACY_PROTOCOL,
            live_terminal="UG_TERMINAL=script" not in result.stdout.splitlines(),
        )
    if result.returncode == 127:
        # The image-mode probe's own guard exits 127 when the image has no ug on PATH.
        raise ImageUgUnusable(
            _with_log_excerpt(
                endpoint,
                redact((result.stderr or result.stdout or "Sandbox probe failed.").strip()),
            )
        )
    raise RuntimeError(
        _with_log_excerpt(
            endpoint, redact((result.stderr or result.stdout or "Sandbox probe failed.").strip())
        )
    )


def _parse_probe(text: str) -> dict | None:
    try:
        payload = json.loads(text.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _status(
    payload: dict,
    *,
    default_protocol: int = cloud_probe.MODERN_LAUNCH_PROTOCOL,
    live_terminal: bool = True,
) -> RemoteStatus:
    protocol = payload.get("protocol")
    workspace = payload.get("workspace")
    profile = payload.get("profile")
    executable = payload.get("executable")
    cac = payload.get("cac")
    cac_error = payload.get("cac_error")
    ug_version = payload.get("version")
    python_executable = payload.get("python_executable")
    return RemoteStatus(
        async_tasks=payload.get("async_tasks") is True,
        live_terminal=live_terminal,
        protocol=protocol if isinstance(protocol, int) else default_protocol,
        credential_available=payload.get("credential_available") is True,
        configured=payload.get("configured") is True,
        workspace=workspace if isinstance(workspace, str) and workspace else None,
        profile=profile if isinstance(profile, str) else None,
        executable=executable
        if isinstance(executable, str) and executable.startswith("/")
        else "ug",
        cac=cac if isinstance(cac, dict) and isinstance(cac.get("sha"), str) else None,
        cac_error=cac_error if isinstance(cac_error, str) and cac_error else None,
        version=ug_version if isinstance(ug_version, str) and ug_version else None,
        saved_sessions=payload.get("saved_sessions") is True,
        wrapper_saved_sessions=(
            payload.get("wrapper_saved_sessions") is True
            and isinstance(python_executable, str)
            and python_executable.startswith("/")
            and isinstance(executable, str)
            and executable.startswith("/")
        ),
        python_executable=python_executable if isinstance(python_executable, str) else None,
    )


def ensure_remote_auth(
    t: Target, endpoint: SSHEndpoint, agent: str, status: RemoteStatus, *, managed: bool = False
) -> RemoteStatus:
    """Use the image's service-mounted credential. Repair only an unconfigured Sandbox.

    Returns the Sandbox's status after any repair, since a repair changes the config it applies.
    """
    if not status.credential_available:
        raise RuntimeError(
            "Sandbox-provided Databricks authentication is missing or belongs to a different "
            "workspace. Remote browser login will not be started. Reconnect to the Sandbox "
            "to refresh its service-mounted credentials, or contact the Sandbox administrator."
        )
    if status.configured:
        return status
    if status.workspace is not None:
        if ui.normalize_workspace_url(status.workspace) != ui.normalize_workspace_url(t.host):
            raise RuntimeError(
                f"Sandbox ug is saved for {status.workspace}, not {t.host}. ug cloud will not "
                "overwrite another workspace's configuration. Use a Sandbox configured for this "
                "workspace, or reconfigure ug inside that Sandbox."
            )
        # Launching under another profile or mode could start a remote browser login, which
        # ug cloud never starts. Fail closed with guidance instead of warn-and-continue.
        raise RuntimeError(
            "Sandbox ug uses a different profile or authentication mode on this workspace. "
            "ug cloud will not overwrite it and will not launch into a possible remote browser "
            "login. Open the Sandbox with ug cloud shell <sandbox-id> and reconfigure ug inside "
            "it, or use a Sandbox configured with its service-mounted credential."
        )
    # UG_SKIP_OS_SETTINGS keeps the repair from running ug's sudo step, which a non-tty ssh cannot
    # answer.
    configure = login_shell(
        shlex.join(
            [
                "env",
                "_UCODE_DISPATCH_ACTIVE=1",
                f"{SKIP_OS_SETTINGS_ENV}=1",
                "ug",
                "configure",
                "--profile",
                "DEFAULT",
                "--agents",
                agent,
                "--use-pat",
                "--skip-upgrade",
            ]
        ),
        managed=managed,
        image=not managed,
    )
    remote_checked(t, endpoint, configure)
    repaired = remote_status(t, endpoint, managed=managed)
    if not repaired.configured:
        raise RuntimeError(
            "Remote ug did not save the Sandbox authentication configuration. "
            "Stopped before launching the agent to avoid an unusable browser login."
        )
    return repaired


def _launch_state(t: Target) -> dict:
    """Local state selected for ``t``'s workspace, so the receipt is read for that workspace.

    A saved state for another workspace must not supply its custom OAuth profile or its
    self-managed list to this launch.
    """
    saved = load_state()
    saved_workspace = saved.get("workspace")
    if (
        isinstance(saved_workspace, str)
        and saved_workspace
        and resolve_workspace(saved_workspace) == t.key
    ):
        return {**saved, "profile": t.profile}
    return {"workspace": t.host, "profile": t.profile}


def _local_policy(t: Target, agent: str) -> dict | None:
    """Refuse a launch this machine's workspace config rules out, before any Sandbox exists.

    Returns the receipt of the config this machine applies to ``agent``, or None when it applies
    none. Refusals are the workspace guard (an installed policy for another workspace), a spec the
    build cannot read, and an agent the managed config does not enable.
    """
    state = _launch_state(t)
    # A headless launch's stdout is the agent's, so any warning the read prints goes to stderr.
    with contextlib.redirect_stdout(sys.stderr):
        manifest, receipt = applied_policy_receipt(state)
    if agent not in managed_enabled_tools(manifest or {}) and is_self_managed(state, agent):
        # Self-managed here: the agent runs outside the workspace config, as a local launch does.
        return None
    reject_disabled_agent(manifest, agent)
    return receipt


def _configs_match(local: dict, remote: dict) -> bool:
    """Whether both receipts describe the same workspace config.

    The server-assigned revision (``update_time``) is compared, not the ug-computed ``sha``:
    each ug version normalizes a config slightly differently, so two ugs that apply the same
    config can hash it differently. Both sides resolve per-user overrides as the same Sandbox
    identity, so equal revisions on the same workspace mean the same config. The sha stays in the
    receipt for display and debugging, and is compared only when a receipt predates
    ``update_time``.
    """
    if local.get("workspace") != remote.get("workspace"):
        return False
    local_rev, remote_rev = local.get("update_time"), remote.get("update_time")
    if local_rev and remote_rev:
        return local_rev == remote_rev
    return local["sha"] == remote["sha"]


def _verify_sandbox_policy(
    local: dict | None, remote: RemoteStatus, *, managed: bool = False
) -> None:
    """Refuse a launch whose Sandbox would apply a different coding agent config than this machine.

    The Sandbox signs in as its own service-mounted identity, so a per-identity override can make
    its config differ even when the workspace config matches. Matching receipts are printed; a
    Sandbox that applies none while this machine applies one is refused, since the policy would be
    silently absent there. An absent config on both sides needs no line.
    """
    if remote.protocol < cloud_probe.CAC_PROTOCOL:
        if local is None:
            return
        raise RuntimeError(
            f"This machine applies coding agent config {receipt_revision(local)}, but this "
            f"Sandbox{'' if managed else ' image'}'s ug cannot report its config. Launch refused "
            "before the agent started. "
            + (
                "Choose a newer --ug-version, then retry."
                if managed
                else "Use --ug-version local to install a matching ug, or upgrade ug in the "
                "Sandbox image, then retry."
            )
        )
    if remote.cac_error is not None:
        if local is None:
            ui.print_warning_err(
                f"The Sandbox could not read its coding agent config ({remote.cac_error}). "
                "This machine applies none, so launching without verifying the Sandbox."
            )
            return
        raise RuntimeError(
            f"This machine applies coding agent config {receipt_revision(local)}, but the "
            f"Sandbox could not read its config: {remote.cac_error}. Launch refused before the "
            "agent started. Fix the Sandbox's ug configuration, then retry."
        )
    if local is None:
        if remote.cac is not None:
            ui.print_warning_err(
                f"The Sandbox applies coding agent config {receipt_revision(remote.cac)}, but "
                "this machine applies none. Launching with the Sandbox's config."
            )
        return
    if remote.cac is None:
        raise RuntimeError(
            f"This machine applies coding agent config {receipt_revision(local)}, but the Sandbox "
            "applies none. Launch refused before the agent started. The Sandbox's ug may not "
            "have read the workspace config; run `ug configure` inside the Sandbox, then retry."
        )
    if _configs_match(local, remote.cac):
        ui.print_important(
            f"Sandbox applied coding agent config {receipt_revision(remote.cac)}, matches local",
            stderr=True,
        )
        return
    raise RuntimeError(
        f"This machine applies coding agent config {receipt_revision(local)}, but the Sandbox "
        f"applies {receipt_revision(remote.cac)}. Launch refused before the agent started. "
        "Per-identity overrides can make the Sandbox's config differ, because it signs in as its "
        "own identity. Run `ug configure` inside the Sandbox to refresh its copy, or use a "
        "Sandbox whose config matches."
    )


def _status_spinner(message: str, enabled: bool):
    # Headless stdout carries the agent's JSON, so progress is shown only in a terminal session.
    return ui.spinner(message) if enabled else contextlib.nullcontext()


def _say(message: str) -> None:
    """Best-effort cleanup output: after a terminal hangup even writing to stderr raises."""
    try:
        typer.echo(message, err=True)
    except OSError:
        pass


TIMING_ENV = "UG_CLOUD_TIMING"


class _PhaseTimer:
    """Wall-clock time per launch phase, printed once to stderr when UG_CLOUD_TIMING=1.

    A phase that repeats (ug install runs in two places) adds to its earlier total.
    """

    def __init__(self) -> None:
        self.enabled = os.environ.get(TIMING_ENV) == "1"
        self._started = time.monotonic()
        self._totals: dict[str, float] = {}
        self._depth = 0

    @contextlib.contextmanager
    def phase(self, name: str) -> Iterator[None]:
        started = time.monotonic()
        try:
            yield
        finally:
            self._totals[name] = self._totals.get(name, 0.0) + time.monotonic() - started

    @contextlib.contextmanager
    def reporting(self) -> Iterator[None]:
        """Print the timings when the outermost launch scope exits, on success or failure."""
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1
            if self._depth == 0 and self.enabled:
                parts = [f"{name} {seconds:.1f}s" for name, seconds in self._totals.items()]
                parts.append(f"total {time.monotonic() - self._started:.1f}s")
                _say(f"Timings: {' · '.join(parts)}")


def _stderr_attached() -> bool:
    """Whether stderr is a terminal. A single seam so tests can run the terminal-only path."""
    return sys.stderr.isatty()


def _stderr_columns() -> int | None:
    """The local terminal's width, or None when stderr is not a terminal."""
    if not _stderr_attached():
        return None
    try:
        return os.get_terminal_size(sys.stderr.fileno()).columns
    except (OSError, ValueError):
        return None


def _start_hints() -> None:
    """Move to a clean line after a remote TUI, which can leave the cursor mid-screen.

    Only on a terminal: a redirected stderr must not collect control characters.
    """
    if _stderr_attached():
        with contextlib.suppress(OSError):
            sys.stderr.write("\r\n")
            sys.stderr.flush()


def _error_line(message: str) -> str:
    """One `Error:` prefix even when the CLI's own message already starts with one."""
    return "Error: " + re.sub(r"(?i)^error:\s*", "", str(message).strip())


def _brief(exc: BaseException) -> str:
    """A TimeoutExpired's str carries the whole command line, ProxyCommand included."""
    if isinstance(exc, subprocess.TimeoutExpired):
        seconds = f" after {exc.timeout} seconds" if exc.timeout else ""
        return f"timed out{seconds}"
    return str(exc)


@contextlib.contextmanager
def _cleanup_signals() -> Iterator[None]:
    """Shield cleanup from a second signal: a delete or ownership lookup must not be aborted.

    The first signal's exit code was already recorded; these handlers are ignored, not
    recorded, so a later signal cannot override it.
    """
    ignored: dict[int, Any] = {}
    for signum in (
        getattr(signal, "SIGINT", None),
        getattr(signal, "SIGTERM", None),
        getattr(signal, "SIGHUP", None),
    ):
        if signum is None:
            continue
        try:
            ignored[signum] = signal.signal(signum, signal.SIG_IGN)
        except (ValueError, OSError):  # Not the main thread, or the platform refuses.
            pass
    try:
        yield
    finally:
        for signum, handler in ignored.items():
            try:
                signal.signal(signum, handler if handler is not None else signal.SIG_DFL)
            except (ValueError, OSError):
                pass


@contextlib.contextmanager
def _termination_signals() -> Iterator[None]:
    """Route SIGTERM and SIGHUP through the same cleanup as Ctrl-C, then restore the handlers."""

    def raise_terminated(signum: int, _frame: object) -> None:
        raise _Terminated(signum)

    previous: dict[int, Any] = {}
    signals = [s for s in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)) if s]
    try:
        for signum in signals:
            previous[signum] = signal.signal(signum, raise_terminated)
    except ValueError:  # Only the main thread can install signal handlers.
        previous = {}
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler if handler is not None else signal.SIG_DFL)


def _terminal_attached() -> bool:
    """Whether stdin is a terminal. A single seam so tests can run the interactive path in-process."""
    return sys.stdin.isatty()


def _options_region(ctx: typer.Context, args: list[str]) -> list[str]:
    """Arguments before `--`: the agent's options, never prompt text after the separator."""
    meta = getattr(ctx, "meta", None)
    region = meta.get(_OPTIONS_KEY) if isinstance(meta, dict) else None
    if isinstance(region, tuple):
        return list(region)
    return args[: args.index("--")] if "--" in args else list(args)


def _terminal_hint(agent: str, region: list[str]) -> str:
    if agent == "claude":
        return 'Interactive launch needs a terminal. For headless work add -p: ug cloud claude -p "task".'
    if codex_command(region) is None and any(a.startswith("-") for a in region):
        return (
            "Interactive launch needs a terminal. For headless Codex work, put the command right "
            'after codex, for example: ug cloud codex exec "task". ug cannot tell whether an '
            "unknown option before the command takes a value."
        )
    return 'Interactive launch needs a terminal. For headless Codex work use: ug cloud codex exec "task".'


def launch(
    ctx: typer.Context, agent: str, t: Target | None = None, *, timer: _PhaseTimer | None = None
) -> None:
    timer = timer or _PhaseTimer()
    with timer.reporting():
        if t is None:
            with timer.phase("resolve"):
                t = resolve(ctx)
        if getattr(ctx, "meta", {}).get("cloud_default_prompt"):
            agent = _default_agent(t)
        _start(ctx, agent, t, timer)


def _task_args(agent: str, args: list[str], *, default_prompt: bool) -> list[str] | None:
    """Recognize an unambiguous prompt without guessing the arity of arbitrary native flags."""
    if not args or args[-1].startswith("-"):
        return None
    prompt = args[-1]
    options = args[:-1]
    if not default_prompt:
        if agent == "codex":
            if _codex_command_index(args) != len(options) or prompt in {
                "exec",
                "e",
                "review",
                "resume",
                "fork",
                "login",
                "logout",
                "mcp",
                "mcp-server",
                "app",
                "app-server",
                "completion",
                "sandbox",
                "debug",
                "apply",
                "cloud",
                "features",
                "help",
                "update",
                "doctor",
                "plugin",
                "remote-control",
            }:
                return None
        else:
            if prompt in {
                "auth",
                "agents",
                "doctor",
                "install",
                "mcp",
                "plugin",
                "setup-token",
                "update",
                "upgrade",
                "help",
                "config",
                "logs",
                "attach",
                "remote-control",
            }:
                return None
            if options and not (
                (len(options) == 2 and options[0] in ("--model", "-m"))
                or (len(options) == 1 and options[0].startswith("--model="))
            ):
                return None
    if not prompt.strip():
        raise typer.BadParameter("Supply a non-empty task prompt.")
    return [*options, "exec" if agent == "codex" else "-p", prompt]


def _start(ctx: typer.Context, agent: str, t: Target, timer: _PhaseTimer) -> None:
    args = list(ctx.args)
    if args[:1] == ["--"]:
        args.pop(0)
    region = _options_region(ctx, args)
    if any(a == "--workspace" or a.startswith("--workspace=") for a in region):
        raise typer.BadParameter(
            "Put --workspace before the agent: ug cloud --workspace URL " + agent
        )
    if any(a.split("=", 1)[0] in _NESTED_LAUNCH_FLAGS for a in region):
        raise typer.BadParameter(
            'Nested agent launches are not supported. To submit a task, use ug cloud "prompt".'
        )
    headless = (
        agent == "claude"
        and any(a in ("-p", "--print") or a.startswith("--print=") for a in region)
    ) or (agent == "codex" and codex_command(region) in {"exec", "e", "review"})
    default_prompt = getattr(ctx, "meta", {}).get("cloud_default_prompt", False)
    if default_prompt or (
        not headless and not t.resume and not native_session_requested(agent, region)
    ):
        task_args = _task_args(agent, args, default_prompt=default_prompt)
        if task_args is not None:
            args = task_args
            t.task = f"task-{uuid.uuid4().hex}"
            headless = True
    if t.resume and headless:
        raise typer.BadParameter(
            "ug cloud resume is for interactive conversations. Use --id <sandbox-id> for a "
            "headless job in an existing Sandbox."
        )
    if not headless and not _terminal_attached():
        raise typer.BadParameter(_terminal_hint(agent, region))
    with _termination_signals():
        _run(t, agent, args, region, headless=headless, timer=timer)


def _reconcile_created(t: Target, name: str) -> str | None:
    """After a failed or interrupted create, look for the Sandbox under its unique name.

    A second signal here would drop ownership of a Sandbox this run may have created, so the
    lookup runs shielded.
    """
    with _cleanup_signals():
        try:
            return sandbox_named(t, name)
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
            _say(
                f"Could not check whether a Sandbox named {name} was created: {_brief(exc)}. "
                f"Check {ug_cloud_command(t, 'list')} before retrying."
            )
            return None


def _unconfirmed_terminal(t: Target, agent: str, sid: str, session: str | None, state: str) -> str:
    """Why resume stops when the live terminal's fate is unknown, and what to do instead."""
    shell = ug_cloud_command(t, "shell", sid)
    fresh = ug_cloud_command(t, "--id", sid, *_directory_scope(t), agent)
    path = session_path(t, agent)
    if state == "never":
        return (
            f"The agent never started in Sandbox {sid}. Start a new conversation with {fresh}, "
            f"or remove {path} to forget this shortcut."
        )
    return (
        f"The saved terminal is gone from Sandbox {sid} but never recorded that the agent exited, "
        "so it may still be running or may have been stopped mid-task. Resuming the transcript "
        f"now could start a second writer. Check with {shell} (look for the agent process). Once "
        f"you know it is stopped, reopen the saved conversation with "
        f"{_explicit_resume_command(t, sid, agent, session)}, or start a new one with {fresh}."
    )


def _warn_if_replacing_live_terminal(
    t: Target, endpoint: SSHEndpoint, agent: str, sid: str, old: str, *, managed: bool
) -> None:
    """A new conversation takes over the shortcut; say how to reach a still-running earlier one."""
    if not re.fullmatch(r"[0-9a-f]{32}", old):
        return
    try:
        live = _terminal_state(t, endpoint, old, managed=managed) == "live"
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return
    if live:
        ui.print_warning_err(
            f"A {agent} agent is still running in Sandbox {sid}. This launch replaces its resume "
            f"shortcut. Reach it with {ug_cloud_command(t, 'shell', sid)} and then "
            f"`TMUX_TMPDIR=~/{_TERMINAL_STATE_DIR} {shlex.join([*tmux_argv(old)[:4], 'attach', '-d', '-t', '=agent'])}`."
        )


def _backup_shortcut(t: Target, agent: str) -> dict:
    try:
        data = json.loads(session_path(t, agent).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _restore_shortcut(
    t: Target, agent: str, sid: str, terminal: str | None, previous: dict
) -> None:
    """A launch that never started must not leave its shortcut over one that still works.

    Only a shortcut still naming this launch's Sandbox and terminal is replaced, so a newer
    launch's pointer is never overwritten with an older backup.
    """
    path = session_path(t, agent)
    try:
        current = read_json_safe(path)
        if current.get("sandbox") != sid or current.get("terminal") != terminal:
            return
        if previous:
            atomic_write_json(path, previous)
        else:
            path.unlink(missing_ok=True)
    except (RuntimeError, OSError):
        pass


def _never_started(t: Target, endpoint: SSHEndpoint, terminal: str, *, managed: bool) -> bool:
    """Whether a failed launch left no terminal and no start record; any doubt answers no."""
    try:
        return _terminal_state(t, endpoint, terminal, managed=managed) == "never"
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return False


def _delete_owned(t: Target, sid: str) -> bool:
    """Delete first, then report: after a terminal hangup even a stderr write can raise."""
    try:
        checked(t, t.cli("delete", sid, "--auto-approve"))
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        _say(
            f"Cleanup failed: {_brief(exc)}\nSandbox {sid} may still exist.\n"
            f"{sandbox_retained_hint(t, sid)}"
        )
        return False
    _say(f"Deleted Sandbox {sid}.")
    if t.bookmark_key:
        _remove_bookmarks(t, t.bookmark_key)
    return True


def _run(
    t: Target,
    agent: str,
    args: list[str],
    region: list[str],
    *,
    headless: bool,
    timer: _PhaseTimer,
) -> None:
    sid: str | None = t.sandbox
    session: str | None = None
    terminal: str | None = None
    fresh_session = False
    restarted = False  # This launch started a stopped Sandbox, so none of its processes survive.
    previous_shortcut: dict = {}
    shortcut_written = False
    extra_args = bool(args)
    saved_local: dict = {}
    resumed = False
    created_name: str | None = None
    created_at = ""
    downgraded = False  # The service refused persistent storage, so the Sandbox is ephemeral.
    owned: str | None = None  # Created by this run: deleted unless handed to the agent.
    handed_off = False
    reached = False  # The Sandbox was contacted, so its shell/delete hints are meaningful.
    session_hints = False  # An interactive session already printed its own hints.
    exit_code = 0
    show_progress = not headless and _terminal_attached()
    cleanup = contextlib.ExitStack()  # Temp files for the ug build this launch installs.
    try:
        # Before any Sandbox exists, so a refusal here creates nothing to clean up.
        with timer.phase("local-policy"):
            local_receipt = _local_policy(t, agent)
        # `auto` resolves its fallback plan only after probing the Sandbox image's ug, further
        # below, so an image whose ug needs no install never builds a local wheel.
        ug_plan: cloud_version.InstallPlan | None = None
        ug_label = ""
        if t.ug_version.kind != "auto":
            ug_label = (
                "Matching Sandbox ug to yours..."
                if t.ug_version.kind == "local"
                else f"Installing Sandbox ug {t.ug_version}..."
            )
            with (
                timer.phase("ug-install"),
                _status_spinner(ug_label, show_progress and t.ug_version.kind != "image"),
            ):
                try:
                    ug_plan = cloud_version.resolve_plan(t.ug_version, cleanup)
                except cloud_version.VersionSpecError as exc:
                    raise RuntimeError(str(exc)) from None
        if not headless:
            sid, args, session, terminal = choose_previous(t, agent, args, region)
            resumed = t.resume and sid is not None and not t.sandbox
            saved_local = (
                read_json_safe(session_path(t, agent)) if resumed and not t.selected else {}
            )
            if agent == "claude" and not resumed and not native_session_requested(agent, region):
                # A new conversation gets a fixed ID so resume can point back at it. A resumed
                # one keeps the saved ID: claude rejects --session-id with --resume/--continue.
                session = str(uuid.uuid4())
                fresh_session = True
                args = ["--session-id", session, *args]
        destination = f"Sandbox {sid}" if sid else "a new Sandbox"
        typer.echo(f"Starting {agent.title()} in {destination}...", err=True)
        if not sid:
            persistent = not headless and not t.ephemeral
            created_name = (
                f"{SANDBOX_NAME_PREFIX}-{t.task}"
                if t.task
                else f"{SANDBOX_NAME_PREFIX}-{agent}-{uuid.uuid4().hex[:8]}"
            )
            try:
                with timer.phase("create"), _status_spinner("Creating Sandbox...", show_progress):
                    try:
                        raw = create_sandbox(t, created_name, persistent=persistent)
                    except PersistentStorageUnavailable:
                        # Only the service's eligibility refusal gets here, and it created
                        # nothing. Other failures never fall back to temporary storage.
                        persistent = False
                        downgraded = True
                        raw = create_sandbox(t, created_name, persistent=False)
                    data = json.loads(raw)
            except BaseException as exc:
                # Any failure after the create request may still have made a Sandbox.
                owned = _reconcile_created(t, created_name)
                if owned is None and isinstance(exc, CreateTimedOut):
                    # It may still be finishing server-side; only the unique name can find it.
                    raise CreateTimedOut(
                        f"Sandbox creation timed out after {CREATE_TIMEOUT_SECONDS} seconds and "
                        f"no Sandbox named {created_name} is visible yet. It may still appear; "
                        f"check {ug_cloud_command(t, 'list')} and delete it by ID if it shows up."
                    ) from None
                raise
            sid = sandbox_id(data)
            if not sid:
                owned = _reconcile_created(t, created_name)
                raise RuntimeError(
                    "Sandbox create returned no valid Sandbox name. Inspect databricks sandbox list."
                )
            owned = sid
            if t.task:
                created_at = data.get("create_time") or ""
                if not created_at or sid != created_name:
                    raise RuntimeError(
                        "Cannot confirm the temporary Sandbox identity for task cleanup."
                    )
            t.bookmark_key = cloud_saved.namespace(data)
            if downgraded:
                ui.print_warning_err(
                    "This workspace doesn't allow persistent Sandbox storage, so this Sandbox is "
                    "ephemeral: its files and history are lost when it stops."
                )
            elif persistent:
                typer.echo(
                    "Home storage persists across stops. Once Sandbox charges apply, it is billed "
                    f"until you delete this Sandbox with {ug_cloud_command(t, 'delete', sid)}. "
                    "For temporary storage, run "
                    + ug_cloud_command(
                        t,
                        "--ephemeral",
                        *(["--image-uri", t.image_uri] if t.image_uri else []),
                        *(
                            ["--ug-version", str(t.ug_version)]
                            if t.ug_version.kind != "auto"
                            else []
                        ),
                        *_directory_scope(t),
                        agent,
                    )
                    + ".",
                    err=True,
                )
            typer.echo(
                f"Sandbox: {sid}" + (f" (image {t.image_uri})" if t.image_uri else ""), err=True
            )
            with (
                timer.phase("create"),
                _status_spinner("Waiting for Sandbox to start...", show_progress),
            ):
                wait_until_running(t, sid, data)
        picked = bool(t.selected and t.selected.get("saved"))
        if not headless and (not owned or (not t.bookmark_key and not t.ephemeral)):
            # A reused Sandbox keeps its own storage policy. Metadata lookup is optional, except
            # when a saved conversation must still belong to the same Sandbox generation.
            row: dict = {}
            expected_key = (t.selected or {}).get("key") or saved_local.get("key")
            try:
                row = next((r for r in list_sandboxes(t) if sandbox_id(r) == sid), {})
            except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError):
                if picked or expected_key:
                    raise
            if expected_key and cloud_saved.namespace(row) != expected_key:
                raise RuntimeError(
                    "The saved Sandbox changed or no longer exists. Refresh ug cloud resume."
                )
            if not t.bookmark_key:
                t.bookmark_key = cloud_saved.namespace(row)
            if _sandbox_state(row) == SANDBOX_STOPPED_STATE and cloud_saved.namespace(row):
                _start_stopped_sandbox(t, sid)
                restarted = True
        with timer.phase("ssh-endpoint"):
            endpoint = ssh_endpoint(t, sid)

        def run_in_sandbox(
            script: str, *, timeout: int = 300, stdin_path: Path | None = None
        ) -> str:
            """Run a ug-version setup script in the Sandbox. Any reply but ssh's own 255 means
            the Sandbox was reached, which decides whether its shell/delete hints are shown."""
            nonlocal reached
            with contextlib.ExitStack() as stack:
                stdin: Any = (
                    stack.enter_context(stdin_path.open("rb"))
                    if stdin_path is not None
                    else subprocess.DEVNULL
                )
                result = remote_run(t, endpoint, login_shell(script), timeout=timeout, stdin=stdin)
            reached = reached or result.returncode != 255
            return _remote_output(endpoint, result)

        managed = False
        status: RemoteStatus | None = None
        if ug_plan is not None:
            with timer.phase("ug-install"), _status_spinner(ug_label, show_progress):
                remote_ug = cloud_version.ensure_remote_ug(run_in_sandbox, ug_plan)
            managed = remote_ug.managed
            how = {
                "installed": (
                    "installed to match your local ug"
                    if t.ug_version.kind == "local"
                    else f"installed {t.ug_version}"
                ),
                "matched": "already matched",
            }[remote_ug.how]
            typer.echo(f"Sandbox ug {remote_ug.version} ({how})", err=True)
        elif t.ug_version.kind == "auto":
            # Probe the image before building anything. Only persistent interactive
            # launches need the remote ug to record native conversation IDs.
            image_status: RemoteStatus | None = None
            with timer.phase("probe"), _status_spinner("Checking Sandbox...", show_progress):
                try:
                    image_status = remote_status(t, endpoint, terminal=not headless)
                except ImageUgUnusable:
                    pass  # No runnable image ug: the oldest image there is; install ours.
            reached = True
            if (
                image_status is not None
                and image_status.protocol >= cloud_probe.CAC_PROTOCOL
                and (not t.bookmark_key or image_status.wrapper_saved_sessions)
                and (not t.task or image_status.async_tasks)
            ):
                status = image_status
            else:
                with (
                    timer.phase("ug-install"),
                    _status_spinner("Matching Sandbox ug to yours...", show_progress),
                ):
                    try:
                        ug_plan = cloud_version.resolve_plan(
                            cloud_version.parse_spec(cloud_version.LOCAL_SPEC), cleanup
                        )
                    except cloud_version.VersionSpecError as exc:
                        raise RuntimeError(str(exc)) from None
                    assert ug_plan is not None  # Only `image` resolves to no plan.
                    remote_ug = cloud_version.ensure_remote_ug(run_in_sandbox, ug_plan)
                managed = True
                how = "already matched" if remote_ug.how == "matched" else "installed"
                # No image_status means the image's ug could not run at all (a custom image may
                # carry none), which "predates ug cloud" would misdescribe.
                if image_status is None:
                    why = "the image has no usable ug"
                elif image_status.protocol < cloud_probe.CAC_PROTOCOL:
                    why = f"the image's ug {image_status.version or 'unknown'} predates ug cloud"
                else:
                    why = (
                        "the image's ug cannot submit tasks"
                        if t.task
                        else "the image's ug cannot save cloud sessions"
                    )
                typer.echo(f"Sandbox ug {remote_ug.version} ({how}: {why})", err=True)
                status = None  # The managed ug, not the image's, must be probed below.
        if status is None:
            with timer.phase("probe"), _status_spinner("Checking Sandbox...", show_progress):
                try:
                    status = remote_status(t, endpoint, managed=managed, terminal=not headless)
                except ImageUgUnusable as exc:
                    if managed:
                        raise
                    # Only `--ug-version image` gets here: `auto` already installed ug for an image
                    # that has none.
                    raise RuntimeError(
                        f"{exc}\n--ug-version image needs an image that provides a working ug. "
                        "Use --ug-version auto to install one, or choose an image that includes ug."
                    ) from None
        reached = True
        if managed and not status.executable.endswith(cloud_version.MANAGED_UG_SUFFIX):
            raise RuntimeError(
                "The Sandbox still resolves ug to the image's copy after installing one for this "
                "launch. Launch refused before the agent started. Pass --ug-version image to use "
                "the image's ug."
            )
        if not managed and status.executable.endswith(cloud_version.MANAGED_UG_SUFFIX):
            # Unreachable while the probe strips ~/.local/bin, but kept so an image that puts it
            # on PATH another way cannot quietly run a managed ug as the image's.
            raise RuntimeError(
                "The Sandbox resolves ug to a copy under ~/.local/bin, not the image's. Launch "
                "refused before the agent started. Use --ug-version local to install a matching "
                "ug, or remove ~/.local/bin/ug inside the Sandbox (ug cloud shell) and retry."
            )
        if not managed:
            typer.echo(f"Sandbox ug {status.version or 'unknown'} (from image)", err=True)
        if t.task and not (
            status.async_tasks
            and status.python_executable
            and status.python_executable.startswith("/")
        ):
            raise RuntimeError("The Sandbox ug cannot submit tasks. Use --ug-version local.")
        if t.bookmark_key and not status.wrapper_saved_sessions:
            ui.print_warning_err(
                "This Sandbox ug cannot save new sessions across computers. "
                "Use --ug-version local when starting a new session."
            )
        if status.protocol <= cloud_compat.LEGACY_PROTOCOL:
            # stderr: a headless run's stdout belongs to the agent's output alone.
            ui.print_warning_err(
                "This Sandbox image's ug predates ug cloud-probe. Using the compatibility "
                "startup; upgrade ug in the image to remove this warning."
            )
        with timer.phase("auth"):
            status = ensure_remote_auth(t, endpoint, agent, status, managed=managed)
        with timer.phase("policy-verify"):
            _verify_sandbox_policy(local_receipt, status, managed=managed)
        attach = False
        forked = _forks_session(agent, region)
        # One terminal per Sandbox generation, agent and native conversation, so two computers
        # reopening the same conversation contend for one tmux session instead of two.
        claim = None
        if not headless and not forked and session:
            claim = cloud_saved.claim_terminal(
                (t.selected or {}).get("key") or saved_local.get("key") or t.bookmark_key,
                agent,
                session,
            )
        saved_pointer = picked or (resumed and bool(saved_local.get("saved")))
        exact_key = (t.selected or {}).get("key") or saved_local.get("key")
        for candidate in dict.fromkeys(c for c in (claim, terminal) if c):
            # A newly generated conversation has no prior writer to verify when terminal
            # prerequisites are absent. Existing conversations must still fail closed.
            if fresh_session and not status.live_terminal and candidate == claim:
                continue
            state = _terminal_state(t, endpoint, candidate, managed=managed)
            if state == "live":
                terminal, attach = candidate, True
                break
            # A restart kills every process, so a vanished terminal with no exit record is
            # known to have ended. A saved conversation was never started under a claim ID.
            if (
                state == "unconfirmed"
                and not restarted
                or (state == "never" and candidate == terminal and not saved_pointer)
            ):
                raise RuntimeError(_unconfirmed_terminal(t, agent, sid, session, state))
        if t.selected is not None and not t.selected.get("saved") and not attach:
            raise RuntimeError(
                "The selected session has ended. Run ug cloud resume to refresh the list."
            )
        if attach and extra_args:
            if t.sandbox and session and native_session_requested(agent, region):
                picker = ug_cloud_command(t, *_directory_scope(t), "resume")
                raise RuntimeError(
                    f"This conversation is still running. Run {picker} and select it to reconnect."
                )
            raise RuntimeError(
                "This agent is still running. Resume without additional arguments to reconnect."
            )
        if (
            resumed
            and not attach
            and session
            and (agent == "claude" or (t.selected and t.selected.get("saved")))
        ):
            _require_saved_transcript(t, endpoint, sid, session, agent)
        if resumed and not attach and t.selected and t.selected.get("saved"):
            typer.echo(
                "Reopening the saved conversation. Interrupted work won't run automatically.",
                err=True,
            )
        if status.protocol > cloud_probe.PROBE_PROTOCOL:
            ui.print_warning_err(
                "The Sandbox's ug speaks a newer cloud protocol than this ug. Upgrade ug locally "
                "if the launch fails."
            )
        # The CLI reads the selected workspace from the environment for list, delete and ssh.
        apply_environment(t)
        if not headless and not forked and not attach:
            if status.live_terminal:
                # A fresh ID per tmux server unless a conversation claim names it: the pane
                # clears the exit record of an earlier launch with that ID.
                terminal = claim or uuid.uuid4().hex
            else:
                if claim and not fresh_session:
                    raise RuntimeError(
                        "This Sandbox lacks the terminal support needed to safely reopen the "
                        "conversation. Use ug cloud shell to inspect it, or start a fresh launch."
                    )
                terminal = None
                ui.print_warning_err(LIVE_RESUME_UNAVAILABLE)
        # A forked conversation has its own ID, which the launcher cannot read back, so the
        # saved pointer keeps the earlier conversation instead of pointing at the wrong one.
        shortcut = not forked
        if not headless and not forked:
            # Saved before the agent starts, so a launch that dies early still has a pointer.
            # A backup for the delete path only; a new launch never decides anything from it.
            previous_shortcut = _backup_shortcut(t, agent)
            if (
                not attach
                and previous_shortcut.get("sandbox") == sid
                and isinstance(old := previous_shortcut.get("terminal"), str)
            ):
                _warn_if_replacing_live_terminal(t, endpoint, agent, sid, old, managed=managed)
            try:
                atomic_write_json(
                    session_path(t, agent),
                    {
                        "sandbox": sid,
                        "agent": agent,
                        "directory": t.directory,
                        "session": session,
                        "terminal": terminal,
                        "opened_at": datetime.now(UTC).isoformat(timespec="microseconds"),
                        # The ID came from a saved bookmark, so reopening is exact, never --last.
                        **(
                            {"saved": True, "key": exact_key}
                            if saved_pointer and session and exact_key
                            else {}
                        ),
                    },
                )
                shortcut_written = True
            except (RuntimeError, OSError) as exc:
                _say(f"Could not save the resume shortcut: {exc}")
                # The live terminal stays reachable: the picker finds it from the Sandbox's own
                # terminal metadata, not from this shortcut.
                shortcut = False
        # Interactive Claude only: a headless run has no prompt to skip, and Codex has its own.
        onboarding = (
            claude_trust_prelude(t.directory) if agent == "claude" and not headless else None
        )
        if t.task:
            assert status.python_executable
            command = remote_command(
                t,
                [status.python_executable, "-I", "-m", "ucode.cloud_tasks", "submit"],
                managed=managed,
            )
            argv = modern_launch_argv(
                agent, args, t.host, status.executable, headless_auto=agent == "claude"
            )
            payload = {
                "task": t.task,
                "sandbox": sid,
                "agent": agent,
                "created": created_at,
                "argv": argv,
                "empty_project": bool(
                    owned and not t.image_uri and t.directory == DEFAULT_DIRECTORY
                ),
            }
            # Hand off via SSH stdin so neither prompts nor agent options appear in the
            # SSH command, terminal discovery or Workspace records.
            with tempfile.TemporaryFile(mode="w+b") as request:
                request.write(json.dumps(payload).encode())
                request.seek(0)
                handed_off = True
                try:
                    reply = remote_run(t, endpoint, command, stdin=request, timeout=90)
                    if reply.returncode not in (0, 75, 255):
                        handed_off = False
                        _remote_output(endpoint, reply)
                    if reply.returncode or t.task not in reply.stdout.splitlines():
                        raise RuntimeError("The Sandbox did not confirm submission.")
                finally:
                    if handed_off:
                        _say(f"Check the task with {ug_cloud_command(t, 'result', t.task)}")
            typer.echo(t.task)
        elif attach and terminal:
            # Never fall through to transcript resume if the session disappears during attach.
            typer.echo("Reconnecting to the running agent...", err=True)
            remote = remote_command(
                t, [], tty=True, managed=managed, terminal=terminal, attach=True
            )
        elif status.protocol >= cloud_probe.MODERN_LAUNCH_PROTOCOL:
            # A headless run's stderr is a pipe, so the remote Rich output would wrap at 80 columns.
            # Interactive sessions already size the remote terminal with stty.
            remote = remote_command(
                t,
                modern_launch_argv(
                    agent,
                    args,
                    t.host,
                    status.executable,
                    columns=_stderr_columns() if headless else None,
                    # The Sandbox's ug decides; an image's ug predates the variable and ignores it.
                    headless_auto=headless and agent == "claude",
                ),
                tty=not headless,
                managed=managed,
                prelude=onboarding,
                terminal=terminal,
                agent=agent,
                session=session,
                require_directory=resumed,
                bookmark_executable=status.executable if status.wrapper_saved_sessions else None,
                bookmark_python=status.python_executable if status.wrapper_saved_sessions else None,
                require_live_terminal=bool(claim and not fresh_session),
            )
        else:
            remote = remote_command(
                t,
                cloud_compat.legacy_launch_argv(agent, args, t.host),
                tty=not headless,
                prelude=onboarding,
                terminal=terminal,
                agent=agent,
                session=session,
                require_directory=resumed,
                require_live_terminal=bool(claim and not fresh_session),
            )
        if headless and not t.task:
            handed_off = True
            # Stay alive to clean up after the child exits; interactive launches run a session.
            # A terminal's stdin has nothing to forward, and Claude waits seconds for piped
            # input before warning; real piped input is the agent's and stays forwarded.
            with timer.phase("agent"):
                exit_code = run(
                    endpoint.argv(remote, tty=False),
                    env=t.env(),
                    stdin=subprocess.DEVNULL if _terminal_attached() else None,
                ).returncode
            if exit_code == 255 and (excerpt := _log_excerpt(endpoint)):
                _say(excerpt)
        elif not headless:
            # Spawn the session instead of exec-ing into it, so the hints can print locally
            # after it ends — on a normal exit and on a lost connection alike — without
            # wrapping on a narrow terminal (a remote printf inherits the TUI's columns).
            terminated = False
            with timer.phase("agent"), _session_terminal():
                try:
                    session_process = popen(endpoint.argv(remote, tty=True))
                except OSError:
                    # The session never started; the terminal was never handed over, so this
                    # run still owns the Sandbox it created.
                    handed_off = False
                    raise
                handed_off = True
                try:
                    wait_code = session_process.wait()
                except _Terminated as exc:
                    # The parent is going away; stop the session and keep the signal's code.
                    with contextlib.suppress(OSError):
                        session_process.terminate()
                    wait_code = session_process.wait()
                    exit_code = 128 + exc.signum
                    terminated = True
                else:
                    exit_code = 128 - wait_code if wait_code < 0 else wait_code
            if (
                terminal
                and not attach
                and not terminated
                and 0 < wait_code < 255
                and _never_started(t, endpoint, terminal, managed=managed)
            ):
                # The terminal failed before the agent ran. A Sandbox this run created holds
                # nothing worth keeping; a reused one keeps what it had, and so does its shortcut.
                if owned:
                    handed_off = False
                elif shortcut_written:
                    _restore_shortcut(t, agent, sid, terminal, previous_shortcut)
                _say("The agent never started in the Sandbox.")
            else:
                _start_hints()
                lost = wait_code == 255 or wait_code < 0
                if lost:
                    _say("The connection to the Sandbox was lost; the Sandbox keeps running.")
                    if excerpt := _log_excerpt(endpoint):
                        _say(excerpt)
                # The agent prints its own resume hint with remote-only paths; ours is the one
                # that works from this machine.
                _say("To continue from this machine:")
                _say(
                    resume_instructions(
                        t,
                        sid,
                        agent,
                        None if forked else session,
                        shortcut=shortcut,
                        live=lost and terminal is not None,
                    )
                )
                session_hints = True
    except subprocess.TimeoutExpired as exc:
        # A TimeoutExpired's str carries the whole ssh argv, ProxyCommand included.
        _say(_error_line(f"Sandbox command {_brief(exc)}."))
        exit_code = 1
    except (RuntimeError, OSError, ValueError) as exc:
        _say(_error_line(str(exc)))
        exit_code = 1
    except (KeyboardInterrupt, _Terminated) as exc:
        exit_code = 130 if isinstance(exc, KeyboardInterrupt) else 128 + exc.signum
    finally:
        cleanup.close()
        # A second signal must not abort the delete or the Sandbox hints.
        with _cleanup_signals():
            if owned and ((headless and not t.task) or not handed_off):
                with timer.phase("delete"):
                    deleted = _delete_owned(t, owned)
                if deleted and shortcut_written:
                    _restore_shortcut(t, agent, owned, terminal, previous_shortcut)
                exit_code = exit_code or (0 if deleted else 1)
            elif sid and sid != owned and not session_hints:
                if reached:
                    _say(sandbox_retained_hint(t, sid))
                else:
                    _say(f"Could not reach Sandbox {sid}; nothing was created or deleted.")
    if exit_code:
        raise typer.Exit(exit_code)


def _agent_help(command: str, display: str) -> str:
    """One string per paragraph, so Rich wraps it to the terminal instead of breaking lines."""
    return (
        f"Launch {display} interactively or add a quoted prompt to submit a task.\n\n"
        "Shared options (--profile, --workspace, --id, --directory) go before the agent name; "
        "see `ug cloud --help`.\n\n"
        f"Agent options after the name go to the Sandbox's ug {command}. "
        f"`ug cloud {command} -- --help` therefore prints that ug command's help, not "
        f"{display}'s own."
    )


_FORWARD = {
    "allow_extra_args": True,
    "ignore_unknown_options": True,
    "allow_interspersed_args": False,
}


@app.command(cls=_ForwardCommand, context_settings=_FORWARD, help=_agent_help("claude", "Claude"))
def claude(ctx: typer.Context) -> None:
    launch(ctx, "claude")


@app.command(cls=_ForwardCommand, context_settings=_FORWARD, help=_agent_help("codex", "Codex"))
def codex(ctx: typer.Context) -> None:
    launch(ctx, "codex")


_AGENTS = ("claude", "codex")


def _default_agent(t: Target) -> str:
    """The agent bare `ug cloud` starts: what plain `ug` would pick, when `ug cloud` runs it.

    Plain `ug` launches the managed config's `default_agent`, else its first enabled agent (a
    budget tier can override both, which needs a local token fetch that `ug cloud` does not make).
    Without a saved config for this workspace, or when it names an agent `ug cloud` cannot run,
    the answer is Claude.
    """
    managed = load_managed_state(t.key) or {}
    agent = recommended_agent(None, managed) or next(iter(managed_enabled_tools(managed)), None)
    return agent if agent in _AGENTS else "claude"


@dataclass(frozen=True)
class _TerminalState:
    attached: bool
    title: str
    created: int


# Only inspect UG's private sockets for this Unix user. Each server owns one agent pane.
# The title is the last field because agents can include colons in their titles.
# Built from the launch side's own directory and socket prefix, so the two cannot drift apart.
_DISCOVER_TERMINALS = rf"""
command -v tmux >/dev/null || {{ echo UG-DISCOVERY-COMPLETE; exit 0; }}
state="$HOME/{_TERMINAL_STATE_DIR}"
for sock in "$state/tmux-$(id -u)"/{_SOCKET_PREFIX}*; do
    [[ -S $sock && -O $sock && ! -L $sock ]] || continue
    name=${{sock##*/}}
    [[ $name =~ ^{_SOCKET_PREFIX}[0-9a-f]{{32}}$ ]] || continue
    # An exit record means the agent is done and its pane is about to close.
    terminal=${{name#{_SOCKET_PREFIX}}}
    if [[ -e $state/$terminal.attempt ]]; then
        attempt=$(cat "$state/$terminal.attempt" 2>/dev/null) || continue
        [[ $attempt =~ ^[0-9a-f]{{32}}$ ]] || continue
        [[ ! -e $state/$terminal.$attempt.exit ]] || continue
    else
        [[ ! -e $state/$terminal.exit ]] || continue
    fi
    line=$(tmux -u -S "$sock" -f /dev/null list-panes -t '=agent' -F \
        '#{{session_name}}:#{{session_attached}}:#{{session_created}}:#{{@ug_cloud}}:#{{?#{{==:#{{pane_title}},#{{host}}}},,#{{pane_title}}}}' \
        2>/dev/null) || continue
    [[ $line != *$'\n'* ]] || continue
    printf '%s:%s\n' "${{name#{_SOCKET_PREFIX}}}" "$line"
done
echo UG-DISCOVERY-COMPLETE
exit 0
"""


def _legacy_terminal(t: Target, sid: str, terminal: str) -> dict:
    """An older live terminal has no metadata. Look up only its exact cached ID."""
    for agent in _AGENTS:
        saved = read_json_safe(session_path(t, agent))
        if saved.get("sandbox") == sid and saved.get("terminal") == terminal:
            return dict(saved, agent=agent, directory=t.directory)
    return {}


def _discover_sessions(t: Target, sid: str) -> list[tuple[dict, _TerminalState]]:
    endpoint = ssh_endpoint(t, sid, log_tunnel_stderr=False, timeout=15)
    output = remote_checked(t, endpoint, login_shell(_DISCOVER_TERMINALS), timeout=15)
    sessions = []
    lines = output.splitlines()
    # A login banner can print anything first, so only the completion marker proves the whole
    # listing arrived; lines that are not terminal records are not ours.
    if "UG-DISCOVERY-COMPLETE" not in lines:
        raise RuntimeError("Unexpected terminal status.")
    for line in lines[: lines.index("UG-DISCOVERY-COMPLETE")]:
        match = re.fullmatch(r"([0-9a-f]{32}):agent:([0-9]+):([0-9]{1,12}):([0-9a-f]*):(.*)", line)
        if not match:
            continue
        terminal, attached, created, metadata, title = match.groups()
        if metadata:
            try:
                fields = json.loads(bytes.fromhex(metadata))
            except (ValueError, RecursionError):
                continue
            if not isinstance(fields, list) or len(fields) != 3:
                continue
            agent, directory, session = fields
        else:
            cached = _legacy_terminal(t, sid, terminal)
            agent, directory, session = (
                cached.get("agent"),
                cached.get("directory"),
                cached.get("session"),
            )
        if (
            agent not in _AGENTS
            or not isinstance(directory, str)
            or not directory.startswith("/")
            or not directory.isprintable()
        ):
            continue
        # Bind the terminal to the Sandbox we actually queried, never a name from the pane.
        saved = {
            "sandbox": sid,
            "terminal": terminal,
            "agent": agent,
            "directory": directory,
            "session": session,
        }
        sessions.append((saved, _TerminalState(attached != "0", title, int(created))))
    return sessions


def _session_label(saved: dict, state: _TerminalState, *, shared: bool) -> str:
    agent = "Claude Code" if saved["agent"] == "claude" else "Codex"
    connection = "attached" if state.attached else "detached"
    if saved.get("saved"):
        connection = "saved · stopped" if saved["stopped"] else "saved"
    title = agent_title(saved, state.title)
    parts = [title or saved["sandbox"], agent, connection]
    if shared:
        parts.append(saved["terminal"][:8])
    if title:
        parts.append(saved["sandbox"])
    if saved["directory"] != DEFAULT_DIRECTORY:
        parts.append(redact(Path(saved["directory"]).name or "/"))
    return " · ".join(parts)


def _workspace_cli(t: Target, *args: str, deadline: float | None = None) -> str:
    profile = ["-p", t.profile] if t.profile else []
    command = [databricks_cli_path(), *args, *profile]
    timeout = min(15.0, deadline - time.monotonic()) if deadline is not None else 15.0
    if timeout <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    return checked(t, command, timeout=timeout)


_BOOKMARK_ERRORS = (
    OSError,
    RuntimeError,
    subprocess.TimeoutExpired,
    ValueError,
    TypeError,
    KeyError,
)


def _workspace_user(t: Target, *, deadline: float | None = None) -> str:
    return json.loads(_workspace_cli(t, "current-user", "me", "-o", "json", deadline=deadline))[
        "userName"
    ]


def _bookmark_files(
    t: Target, root: str, *, deadline: float | None = None
) -> list[tuple[str, dict]]:
    try:
        files = (
            json.loads(
                _workspace_cli(t, "workspace", "list", root, "-o", "json", deadline=deadline)
            )
            or []
        )
    except RuntimeError as exc:
        if "doesn't exist" in str(exc) or "RESOURCE_DOES_NOT_EXIST" in str(exc):
            return []
        raise
    if not isinstance(files, list):
        raise ValueError("Invalid bookmark list.")
    entries = []
    for f in files:
        if not isinstance(f, dict) or f.get("object_type") != "FILE":
            continue
        match = re.fullmatch(re.escape(root) + r"/([0-9a-f]{32})\.json", str(f.get("path")))
        if match and isinstance(f.get("size"), int) and 0 < f["size"] <= 16384:
            entries.append((match[1], f))
    return entries


def _remove_bookmarks(t: Target, key: str) -> None:
    """After confirmed deletion, remove only UG records for this Sandbox generation."""
    try:
        root = cloud_saved.folder(_workspace_user(t), key)
        for _, entry in _bookmark_files(t, root):
            _workspace_cli(t, "workspace", "delete", entry["path"])
        # Nonrecursive delete preserves any other files placed here by the user.
        _workspace_cli(t, "workspace", "delete", root)
    except _BOOKMARK_ERRORS as exc:
        if "doesn't exist" not in str(exc) and "RESOURCE_DOES_NOT_EXIST" not in str(exc):
            _say(
                f"Could not finish removing saved sessions. Check .ug-cloud-{key} in your workspace home."
            )


def _read_bookmark(
    t: Target,
    sid: str,
    key: str,
    stopped: bool,
    terminal: str,
    entry: dict,
    *,
    deadline: float | None = None,
) -> tuple[dict, _TerminalState] | None:
    data = json.loads(
        _workspace_cli(
            t, "workspace", "export", entry["path"], "--format", "AUTO", deadline=deadline
        )
    )
    if not isinstance(data, dict):
        return None
    agent, directory = data["agent"], data["directory"]
    session = str(uuid.UUID(str(data["session"])))
    if (
        agent not in _AGENTS
        or not isinstance(directory, str)
        or not directory.startswith("/")
        or not directory.isprintable()
    ):
        return None
    title = data.get("title", "")
    saved = {
        "sandbox": sid,
        "terminal": terminal,
        "agent": agent,
        "directory": directory,
        "session": session,
        "key": key,
        "saved": True,
        "stopped": stopped,
    }
    return saved, _TerminalState(
        False, title if isinstance(title, str) else "", int(entry.get("modified_at") or 0)
    )


# One budget for every Sandbox's bookmark folder, so a slow workspace cannot hold the picker.
_BOOKMARK_DEADLINE_SECONDS = 20.0


def _saved_sessions(t: Target, rows: list[dict]) -> tuple[list[tuple[dict, _TerminalState]], bool]:
    """List user-scoped records without SSH, including when no compute is running."""
    eligible = []
    for row in rows:
        status = row.get("status")
        state = status.get("state") if isinstance(status, dict) else None
        sid, key = sandbox_id(row), cloud_saved.namespace(row)
        if sid and key and state in {"SANDBOX_STATE_RUNNING", "SANDBOX_STATE_STOPPED"}:
            eligible.append((sid, key, state == "SANDBOX_STATE_STOPPED"))
    if not eligible:
        return [], False
    deadline = time.monotonic() + _BOOKMARK_DEADLINE_SECONDS
    try:
        user = _workspace_user(t, deadline=deadline)
    except _BOOKMARK_ERRORS:
        return [], True
    records = []
    failed = False
    # Each CLI gets the remaining budget so its worker cannot hold interpreter shutdown open.
    # Not a context manager: leaving it must not wait for CLI calls past the deadline.
    pool = ThreadPoolExecutor(max_workers=4)
    try:
        folders = {
            pool.submit(_bookmark_files, t, cloud_saved.folder(user, key), deadline=deadline): (
                sid,
                key,
                stopped,
            )
            for sid, key, stopped in eligible
        }
        done, late = concurrent.futures.wait(folders, timeout=max(0.0, deadline - time.monotonic()))
        failed = bool(late)
        exports = []
        for future in done:
            sid, key, stopped = folders[future]
            try:
                entries = future.result()
            except _BOOKMARK_ERRORS:
                failed = True
                continue
            for terminal, entry in entries:
                exports.append(
                    pool.submit(
                        _read_bookmark, t, sid, key, stopped, terminal, entry, deadline=deadline
                    )
                )
        done, late = concurrent.futures.wait(exports, timeout=max(0.0, deadline - time.monotonic()))
        failed = failed or bool(late)
        for export in done:
            try:
                if record := export.result():
                    records.append(record)
            except (ValueError, TypeError, KeyError):
                continue  # A readable record that is not a valid bookmark is skipped, not an outage.
            except _BOOKMARK_ERRORS:
                failed = True
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return records, failed


def _opened_at(path: Path, saved: dict) -> float:
    """When a shortcut was last opened. Records from before ``opened_at`` fall back to mtime."""
    try:
        opened = datetime.fromisoformat(str(saved["opened_at"]))
        return (opened if opened.tzinfo else opened.replace(tzinfo=UTC)).timestamp()
    except (KeyError, ValueError):
        pass
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _local_shortcuts(t: Target, rows: list[dict]) -> list[tuple[str, str]]:
    """``(agent, sandbox)`` of each saved conversation for this workspace, profile and directory,
    newest first.

    A pointer whose Sandbox no longer exists is skipped (and dropped, like `choose_previous`
    does), so resume falls back to the other agent instead of failing on a stale pointer.
    """
    existing = {sandbox_id(row) for row in rows}
    found = []
    for agent in _AGENTS:
        path = session_path(t, agent)
        saved = read_json_safe(path)
        sid = saved.get("sandbox")
        if not isinstance(sid, str):
            continue
        if sid not in existing:
            path.unlink(missing_ok=True)
            continue
        found.append((_opened_at(path, saved), agent, sid))
    return [(agent, sid) for _, agent, sid in sorted(found, reverse=True)]


def _most_recent_agent(t: Target, rows: list[dict]) -> str:
    """The agent whose saved conversation for this workspace, profile and directory is newest."""
    if shortcuts := _local_shortcuts(t, rows):
        return shortcuts[0][0]
    raise RuntimeError(
        "No active cloud sessions or saved shortcuts for this workspace, profile and directory. "
        "Run ug cloud claude or ug cloud codex to start one."
    )


def _offer_local_shortcut(t: Target, rows: list[dict], problem: str) -> str | None:
    """Incomplete discovery with nothing found: let the user choose a local shortcut or stop.

    Opening a shortcut is safe without knowing the unreachable Sandboxes' sessions, because the
    launch itself checks that Sandbox's terminal before it starts anything.
    """
    shortcuts = _local_shortcuts(t, rows)
    if not shortcuts:
        raise RuntimeError(f"{problem}. Check SSH and workspace access, then retry.")
    options = [
        (
            agent,
            f"Reopen the latest {'Claude Code' if agent == 'claude' else 'Codex'} "
            f"conversation saved on this computer ({sid})",
        )
        for agent, sid in shortcuts
    ]
    return ui.prompt_for_selection(
        f"{problem}; a running or saved session may not be listed",
        options,
    )


def _task_choices(t: Target) -> list[tuple[str, str]]:
    """Discover task IDs without fetching prompts, results or starting compute."""
    deadline = time.monotonic() + 6
    try:
        root = cloud_tasks.folder(_workspace_user(t, deadline=deadline))
        files = json.loads(
            _workspace_cli(t, "workspace", "list", root, "-o", "json", deadline=deadline)
        )
        tasks = []
        for entry in files or []:
            path = entry.get("path") if isinstance(entry, dict) else None
            if not isinstance(path, str) or entry.get("object_type") != "FILE":
                continue
            task = path.removeprefix(root + "/").removesuffix(".json")
            if path == f"{root}/{task}.json" and cloud_tasks.TASK_ID.fullmatch(task):
                tasks.append((int(entry.get("modified_at") or 0), task))
        return [(task, f"Task result · {task}") for _, task in sorted(tasks, reverse=True)]
    except _BOOKMARK_ERRORS:
        # No task folder yet or workspace files disabled. Live discovery remains available.
        return []


def _pick_session(t: Target, *, filter_directory: bool) -> dict | str | None:
    """Return a selected terminal, a local shortcut's agent, or None on cancellation."""
    rows = list_sandboxes(t)
    if not _terminal_attached():
        return _most_recent_agent(t, rows)
    choices: dict[str, tuple[dict, _TerminalState]] = {}
    failed = []
    with (
        _status_spinner("Checking running and saved cloud sessions...", True),
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        bookmarks = pool.submit(_saved_sessions, t, rows)
        task_lookup = None if filter_directory else pool.submit(_task_choices, t)
        probes = {
            sid: pool.submit(_discover_sessions, t, sid)
            for row in rows
            if (sid := sandbox_id(row))
            and isinstance(status := row.get("status"), dict)
            and status.get("state") == "SANDBOX_STATE_RUNNING"
        }
        for sid, probe in probes.items():
            try:
                sessions = probe.result()
            except (OSError, RuntimeError, subprocess.TimeoutExpired, UnicodeError):
                failed.append(sid)
                continue
            for saved, state in sessions:
                if not filter_directory or saved["directory"] == t.directory:
                    choices[f"{sid}:{saved['terminal']}"] = (saved, state)
        records, unavailable = bookmarks.result()
        tasks = task_lookup.result() if task_lookup else []
        generation = {sandbox_id(row): cloud_saved.namespace(row) for row in rows}
        # A conversation is one task whatever terminal ID holds it: a live terminal hides the
        # saved records of its own conversation, and the newest saved record hides older ones.
        seen = {
            (generation.get(saved["sandbox"]), saved["agent"], saved["session"])
            for saved, _ in choices.values()
            if saved.get("session")
        }
        # A fresh Codex terminal does not know its native ID until its bookmark is saved.
        # Learn that identity before considering older bookmarks for the same conversation.
        for saved, _ in records:
            live = choices.get(f"{saved['sandbox']}:{saved['terminal']}")
            if live and all(live[0].get(k) == saved[k] for k in ("agent", "directory")):
                seen.add((saved["key"], saved["agent"], saved["session"]))
        for saved, state in sorted(records, key=lambda item: item[1].created, reverse=True):
            sid = saved["sandbox"]
            if sid in failed or (filter_directory and saved["directory"] != t.directory):
                continue
            identity = (saved["key"], saved["agent"], saved["session"])
            if identity in seen or f"{sid}:{saved['terminal']}" in choices:
                continue
            seen.add(identity)
            choices[f"{sid}:{saved['terminal']}"] = (saved, state)
        if unavailable:
            _say("Some saved sessions could not be read. Check access to your workspace home.")
    if failed or unavailable:
        if not choices and not tasks:
            return _offer_local_shortcut(
                t,
                rows,
                f"Could not check sessions in {', '.join(failed)}"
                if failed
                else "Could not read your saved sessions",
            )
        if failed:
            _say(f"Could not check sessions in {', '.join(failed)}. Check SSH and retry.")
    if not choices and not tasks:
        return _most_recent_agent(t, rows)
    recent = sorted(
        choices,
        key=lambda key: (
            not choices[key][0].get("saved"),
            not choices[key][1].attached,
            choices[key][1].created,
        ),
        reverse=True,
    )
    counts = Counter(saved["sandbox"] for saved, _ in choices.values())
    options: list[tuple[str, str]] = []
    for key in recent:
        saved, state = choices[key]
        label = _session_label(saved, state, shared=counts[saved["sandbox"]] > 1)
        full_title = agent_title(saved, state.title, clip=False)
        options.append((key, ui.SearchableLabel(label, full_title)))
    options.extend(tasks)
    selected = ui.prompt_for_selection("Resume a cloud session", options, searchable=True)
    if selected and cloud_tasks.TASK_ID.fullmatch(selected):
        return {"task": selected}
    return choices[selected][0] if selected is not None else None


@app.command(
    cls=_ForwardCommand,
    context_settings=_FORWARD,
    help=(
        "Choose a running or saved Claude Code or Codex session by title. If none are listed, reopen "
        "the latest local conversation. Pass claude or codex "
        "to resume that agent's latest conversation in the current remote directory.\n\n"
        "Shared options (--profile, --workspace, --directory) go before the agent name; see "
        "`ug cloud --help`. Arguments after the agent name, or after `--`, go to the Sandbox's "
        "ug command for that agent."
    ),
)
def resume(ctx: typer.Context) -> None:
    ctx.obj = (*ctx.obj[:4], True, ctx.obj[5], None)
    args = list(ctx.args)
    if args[:1] in (["claude"], ["codex"]):
        agent = args.pop(0)
        region = list(ctx.meta.get(_OPTIONS_KEY, ()))
        ctx.meta[_OPTIONS_KEY] = tuple(region[1:] if region[:1] == [agent] else region)
        ctx.args = args
        launch(ctx, agent)
        return
    t = resolve(ctx)
    try:
        choice = _pick_session(t, filter_directory=ctx.meta["cloud_directory_filter"])
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        typer.echo(_error_line(_brief(exc)), err=True)
        raise typer.Exit(1) from None
    if isinstance(choice, str):
        launch(ctx, choice, t)
    elif choice is not None and "task" in choice:
        _task_result(t, choice["task"])
    elif choice is not None:
        t.selected = choice
        t.directory = choice["directory"]
        launch(ctx, choice["agent"], t)


@app.command("list")
def list_command(ctx: typer.Context) -> None:
    """List Sandboxes in the selected workspace."""
    t = resolve(ctx)
    apply_environment(t)
    exec_or_spawn(t.cli("list"))


@app.command()
def shell(ctx: typer.Context, sandbox_id: str) -> None:
    """Open a login shell in an existing Sandbox, in the agent's working directory."""
    t = resolve(ctx)
    if not SANDBOX_ID_RE.fullmatch(sandbox_id):
        raise typer.BadParameter("Invalid Sandbox ID.")
    apply_environment(t)
    # The exec handoff cannot print a failure excerpt, so keep tunnel diagnostics visible.
    endpoint = ssh_endpoint(t, sandbox_id, log_tunnel_stderr=False)
    # Land where the agent's files are, falling back to the home directory when the
    # project directory does not exist yet.
    directory = shlex.quote(t.directory)
    command = login_shell(
        f'cd -- {directory} 2>/dev/null || cd --; exec "${{SHELL:-/bin/bash}}" -l'
    )
    exec_or_spawn(endpoint.argv(command, tty=True))


@app.command()
def delete(
    ctx: typer.Context,
    sandbox_id: str,
    yes: bool = typer.Option(False, "--yes", help="Skip ug's deletion confirmation."),
) -> None:
    """Delete a Sandbox and its files. ug asks for confirmation; --yes skips it."""
    t = resolve(ctx)
    if not SANDBOX_ID_RE.fullmatch(sandbox_id):
        raise typer.BadParameter("Invalid Sandbox ID.")
    # ug asks itself: a Databricks CLI prompt after a remote TUI session can sit on a tty
    # left in raw mode, and --auto-approve keeps the CLI side unattended either way.
    if not yes and not typer.confirm(f"Delete Sandbox {sandbox_id} and its files?"):
        _say("Not deleted.")
        raise typer.Exit()
    # Capture the generation before deleting it. Missing list permissions must not
    # prevent users from stopping storage charges.
    key = None
    try:
        row = next((r for r in list_sandboxes(t) if r.get("name") == f"sandboxes/{sandbox_id}"), {})
        key = cloud_saved.namespace(row)
    except _BOOKMARK_ERRORS:
        _say("Could not look up saved sessions. Their workspace files may remain.")
    apply_environment(t)
    argv = t.cli("delete", sandbox_id, "--auto-approve")
    if not key:
        exec_or_spawn(argv)
        return
    code = run(argv, env=t.env()).returncode
    if code:
        raise typer.Exit(code)
    _remove_bookmarks(t, key)


def _task_result(t: Target, task: str, *, delete: bool = False) -> None:
    """Read the signed-in user's saved output, including after compute has gone away."""
    try:
        path = cloud_tasks.result_path(_workspace_user(t), task)

        def read() -> dict:
            data = json.loads(_workspace_cli(t, "workspace", "export", path, "--format", "AUTO"))
            if (
                not isinstance(data, dict)
                or data.get("task") != task
                or data.get("agent") not in _AGENTS
                or data.get("state") not in ("running", "completed", "failed")
                or not isinstance(data.get("sandbox"), str)
                or not SANDBOX_ID_RE.fullmatch(data["sandbox"])
            ):
                raise ValueError("Invalid task record.")
            return data

        data = read()
        sid = data["sandbox"]
        if data["state"] == "running":
            # A stopped Sandbox cannot still be executing. Never restart it to check.
            row = next((r for r in list_sandboxes(t) if sandbox_id(r) == sid), None)
            running = False
            if _sandbox_state(row) == SANDBOX_RUNNING:
                endpoint = ssh_endpoint(t, sid)
                check = shlex.join([*tmux_argv(task), "has-session", "-t", "task"])
                status = remote_checked(
                    t,
                    endpoint,
                    login_shell(f"if {check} 2>/dev/null; then echo running; else echo ended; fi"),
                    timeout=15,
                )
                running = "running" in status.splitlines()
            if running:
                _say(f"Task {task} is running in Sandbox {sid}.")
                raise typer.Exit(3)
            # The result may have been published between the first read and cleanup.
            data = read()
            if data["state"] == "running" and not delete:
                _say(
                    f"Task {task} was interrupted or could not save its result. Check Sandbox {sid} "
                    f"for ~/.ug-cloud/tasks/{task}/result.json before deleting it."
                )
                raise typer.Exit(1)
        if delete:
            _workspace_cli(t, "workspace", "delete", path)
            _say(f"Deleted result for {task}.")
            return
        output = data.get("output")
        if not isinstance(output, str):
            raise ValueError("Invalid task output.")
        typer.echo(output, nl=False)
        if data.get("truncated"):
            _say("Task output was truncated to 1 MiB.")
        if data["state"] == "failed":
            code = data.get("exit_code")
            _say(
                f"Task {task} failed (agent exit code {code if isinstance(code, int) else 'unknown'})."
            )
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except _BOOKMARK_ERRORS as exc:
        _say(
            f"Could not read task {task}. Check the ID, workspace and account. {redact(_brief(exc))}"
        )
        raise typer.Exit(1) from None


@app.command("result")
def result_command(
    ctx: typer.Context,
    task_id: str,
    delete: bool = typer.Option(
        False, "--delete", help="Remove the saved result from your workspace home."
    ),
) -> None:
    """Print a submitted task's answer. Exit 3 while running, 0 on success or 1 on failure."""
    if not cloud_tasks.TASK_ID.fullmatch(task_id):
        raise typer.BadParameter("Use the task ID printed by ug cloud.")
    _task_result(resolve(ctx), task_id, delete=delete)
