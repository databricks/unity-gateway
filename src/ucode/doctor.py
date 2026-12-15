"""`ucode doctor` — diagnose the local ucode setup and offer to fix what it can.

Mirrors the `brew doctor` / `flutter doctor` / `npm doctor` pattern: run a
series of independent checks, print a status line for each, and for any problem
ucode knows how to fix, prompt the user to apply the fix and report whether it
worked. The command is read-only until the user says yes to a specific
suggestion, and a declined or piped run (no tty) changes nothing.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass

from ucode.agents import (
    TOOL_SPECS,
    copilot,
    tool_binary_installed,
    tool_version_error,
    update_tool_binary,
)
from ucode.agents import (
    claude as claude_agent,
)
from ucode.databricks import (
    MIN_DATABRICKS_CLI_VERSION,
    check_databricks_auth,
    databricks_cli_installed,
    databricks_cli_version,
    get_databricks_token,
    get_model_provider_service,
    has_valid_databricks_auth,
    install_databricks_cli,
    run_databricks_login,
    upgrade_databricks_cli,
)
from ucode.managed_config import load_managed_state
from ucode.managed_files import read_managed_file
from ucode.managed_resolve import resolve_state
from ucode.state import get_model_location, get_provider_service, load_state
from ucode.telemetry import ug_version
from ucode.ui import (
    console,
    encodable_glyph,
    heading,
    label,
    print_note,
    print_success,
    print_warning,
    prompt_yes_no_default,
    spinner,
    status_badge,
)
from ucode.workspace import state_workspace_key

# Env vars that shadow the credential ucode configures for Claude Code. Claude
# warns when its own token and one of these are both set, so we surface them.
_CLAUDE_TOKEN_ENV_VARS = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


# status -> (glyph, status_badge kind). "info" is a healthy line that still
# carries an optional suggestion (e.g. installing a missing dependency).
_BADGES = {
    "ok": (("✓", "+"), "ok"),
    "warn": (("!", "!"), "warn"),
    "error": (("✗", "x"), "error"),
    "info": (("•", "*"), "info"),
}


@dataclass
class Suggestion:
    """A fix ucode offers to apply. ``apply`` returns True on success."""

    prompt: str
    apply: Callable[[], bool]


@dataclass
class Check:
    name: str
    status: str  # one of _BADGES
    detail: str
    suggestion: Suggestion | None = None


def _fmt_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(n) for n in version)


# ── individual checks ──────────────────────────────────────────────────────


def _check_uv() -> Check:
    if shutil.which("uv"):
        return Check("uv", "ok", "found on PATH")
    return Check(
        "uv",
        "error",
        "not found — needed to install and upgrade ucode. Install it from "
        "https://docs.astral.sh/uv/getting-started/installation/.",
    )


def _check_npm() -> Check:
    if shutil.which("npm"):
        return Check("npm", "ok", "found on PATH")
    return Check(
        "npm",
        "warn",
        "not found — needed to install coding-agent CLIs automatically. "
        "Install Node.js/npm from https://nodejs.org/.",
    )


def _install_databricks() -> bool:
    try:
        install_databricks_cli()
    except RuntimeError:
        return False
    return databricks_cli_installed()


def _check_databricks_cli() -> Check:
    if not databricks_cli_installed():
        return Check(
            "Databricks CLI",
            "error",
            "not installed",
            Suggestion("Install the Databricks CLI?", _install_databricks),
        )
    version = databricks_cli_version()
    if version is None:
        return Check("Databricks CLI", "warn", "installed, but its version could not be read")
    current = _fmt_version(version)
    if version < MIN_DATABRICKS_CLI_VERSION:
        floor = _fmt_version(MIN_DATABRICKS_CLI_VERSION)
        return Check(
            "Databricks CLI",
            "warn",
            f"v{current} is below v{floor}, the release that ships `databricks aitools`",
            Suggestion("Upgrade the Databricks CLI to the latest release?", upgrade_databricks_cli),
        )
    return Check("Databricks CLI", "ok", f"v{current}")


def _check_workspace() -> Check:
    workspace = load_state().get("workspace")
    if workspace:
        return Check("Workspace", "ok", str(workspace))
    return Check(
        "Workspace",
        "warn",
        "not configured — run `ug configure` to set your Databricks workspace",
    )


def _check_agent_clis() -> list[Check]:
    """One check per configured coding agent: installed and compatible?"""
    tools = load_state().get("available_tools") or []
    checks: list[Check] = []
    for tool in tools:
        if tool not in TOOL_SPECS:
            continue
        spec = TOOL_SPECS[tool]
        display = spec["display"]
        if not tool_binary_installed(tool):
            checks.append(
                Check(
                    display,
                    "warn",
                    f"`{spec['binary']}` not found on PATH",
                    Suggestion(f"Install {display}?", lambda t=tool: update_tool_binary(t)),
                )
            )
            continue
        blocker = tool_version_error(tool)
        if blocker:
            checks.append(
                Check(
                    display,
                    "warn",
                    blocker,
                    Suggestion(
                        f"Upgrade {display} to meet the required version?",
                        lambda t=tool: update_tool_binary(t),
                    ),
                )
            )
        else:
            checks.append(Check(display, "ok", "installed; no required update"))
    return checks


def _check_copilot_models() -> Check | None:
    """The models `ug copilot` registers for the current workspace, when Copilot is configured."""
    state = load_state()
    if "copilot" not in (state.get("available_tools") or []):
        return None
    managed = load_managed_state(state_workspace_key(state))
    if managed:
        state = resolve_state(managed, state, "copilot")
    catalog = copilot.copilot_catalog(state)
    if not catalog:
        return Check(
            "Copilot models",
            "warn",
            "none Copilot can use — run `ug configure --agents copilot` to rediscover them",
        )
    counts = ", ".join(
        f"{sum(m.provider == provider for m in catalog)} {provider}"
        for provider in copilot.PROVIDER_NAMES.values()
        if any(m.provider == provider for m in catalog)
    )
    return Check("Copilot models", "ok", f"{len(catalog)} models ({counts})")


def _check_copilot_app() -> Check | None:
    """The GitHub Copilot app's view of ug's plugin, when Copilot is configured and the app is
    installed: its version, the plugin, its models and what the app refused."""
    from ucode.agents.desktop import copilot_inference_url
    from ucode.agents.desktop import setup as desktop_setup

    state = load_state()
    if "copilot" not in (state.get("available_tools") or []):
        return None
    managed = load_managed_state(state_workspace_key(state))
    if managed:
        state = resolve_state(managed, state, "copilot")
    try:
        app = desktop_setup.copilot_app_status(
            state,
            provider=get_provider_service(state, "copilot"),
            location=get_model_location(state, "copilot"),
        )
    except (OSError, RuntimeError) as exc:
        return Check("GitHub Copilot app", "warn", f"couldn't check ug's plugin: {exc}")
    if app is None:
        return None
    detail = app.row
    if runtime := desktop_setup.copilot_app_runtime_version():
        detail += f", Copilot runtime {runtime}"
    blocks = desktop_setup.copilot_app_managed_blocks()
    if blocks:
        detail += f"; managed settings set {', '.join(blocks)}, which can stop ug's plugin"
    if app.warnings:
        return Check("GitHub Copilot app", "warn", f"{detail} - {app.warnings[0]}")
    if blocks:
        return Check("GitHub Copilot app", "warn", detail)
    healthy = "models registered" in detail or "models through " in detail
    if copilot_inference_url.MACHINE_WIDE_NOTE in app.notes:
        detail += f". {copilot_inference_url.MACHINE_WIDE_NOTE}"
    return Check("GitHub Copilot app", "ok" if healthy else "info", detail)


def _check_databricks_auth() -> Check | None:
    """Validate the configured workspace's Databricks credentials.

    The most common ucode failure at launch is an expired/invalid token
    surfacing as a `403 Invalid Token` from the agent. Checking auth up front
    (and offering to re-run `databricks auth login`) catches it before launch.
    Returns None when there's no workspace yet — `_check_workspace` covers that.
    """
    state = load_state()
    workspace = state.get("workspace")
    if not workspace:
        return None
    profile = state.get("profile")
    with spinner("Verifying Databricks credentials..."):
        ok = check_databricks_auth(workspace, profile)
    if ok:
        return Check("Databricks auth", "ok", "credentials are valid")
    if ok is None:
        # Logging in would hit the same unrunnable CLI, so offer no fix.
        return Check(
            "Databricks auth",
            "warn",
            "could not run the Databricks CLI to check credentials",
        )

    def _login() -> bool:
        try:
            run_databricks_login(workspace, profile)
        except RuntimeError:
            return False
        return has_valid_databricks_auth(workspace, profile)

    return Check(
        "Databricks auth",
        "warn",
        "no valid credentials for this workspace (launches will fail to authenticate)",
        Suggestion("Log in to Databricks now?", _login),
    )


def _check_anthropic_env_collision() -> Check | None:
    """Note a Claude token env var that would outrank ucode's own credential.

    Claude Code ranks `ANTHROPIC_AUTH_TOKEN`/`ANTHROPIC_API_KEY` above ucode's
    `apiKeyHelper`. `ug configure` and `ug claude` blank both in ucode's Claude
    settings, so Claude launched via ug ignores the shell's value; a bare `claude`
    sees the blanks only once `ug configure` has written them to the managed file.
    Says so, and names the supported ways to use your own token. Advisory (no fix).
    Returns None when nothing collides.
    """
    set_vars = [name for name in _CLAUDE_TOKEN_ENV_VARS if os.environ.get(name, "").strip()]
    if not set_vars:
        return None
    joined = ", ".join(set_vars)
    return Check(
        "Claude auth env",
        "info",
        f"{joined} is set; Claude Code launched via ug ignores it. To use your own Databricks "
        "token, set DATABRICKS_BEARER or run `ug configure --profile <name> --use-pat` "
        "(re-run `ug configure` if bare `claude` still fails with a 401)",
    )


_MODEL_PROVIDER_SERVICE_HEADER = "Databricks-Model-Provider-Service"


def _managed_claude_provider_service() -> str | None:
    """The model provider service the machine-wide Claude file names in its headers, if any."""
    path = claude_agent._managed_settings_path()
    if path is None:
        return None
    try:
        text = read_managed_file(path)
        settings = json.loads(text) if text else {}
    except (RuntimeError, ValueError):
        return None
    env = settings.get("env") if isinstance(settings, dict) else None
    headers = env.get("ANTHROPIC_CUSTOM_HEADERS") if isinstance(env, dict) else None
    for line in (headers or "").splitlines():
        name, _, value = line.partition(":")
        if name.strip() == _MODEL_PROVIDER_SERVICE_HEADER and value.strip():
            return value.strip()
    return None


def _check_managed_relayed_service() -> Check | None:
    """Flag a machine-wide Claude file that sends a subscription-relay service the Databricks token.

    `ug configure --global` refuses to publish a relayed model provider service now, but a file
    written before that still sends each request the Databricks token, which the relay rejects.
    Returns None when the file names no service, or the service is not relayed.
    """
    service = _managed_claude_provider_service()
    if service is None:
        return None
    workspace = load_state().get("workspace")
    if not workspace:
        return None
    try:
        token = get_databricks_token(workspace, load_state().get("profile"))
        entry, reason = get_model_provider_service(service, workspace, token)
    except RuntimeError as exc:
        return Check(
            "Managed Claude settings",
            "info",
            f"could not check whether {service} relays a subscription: {exc}",
        )
    if entry is None:
        return Check(
            "Managed Claude settings",
            "info",
            f"could not check whether {service} relays a subscription: {reason}",
        )
    if not entry.get("relayed"):
        return None
    return Check(
        "Managed Claude settings",
        "warn",
        f"machine-wide Claude settings send relayed model provider service {service} the "
        "Databricks token, which the gateway rejects. Run `sudo ug revert` on this machine, then "
        "have each developer run `ug configure` for that service.",
    )


def _check_background_service() -> list[Check]:
    """One line per listener in ug's background service."""
    from ucode import background_service

    return [
        Check(
            f"Background service: {name}",
            "ok" if row.startswith("running") and "earlier ug" not in row else "warn",
            row
            + (
                ""
                if row.startswith("running")
                else "; run `ug configure` for the agent that uses it"
            ),
        )
        for name, row in background_service.describe()
    ]


def _check_ug() -> Check:
    """Report the installed build. Explicit updates are available via `ug upgrade`."""
    version = ug_version()
    return Check("ug", "info", f"v{version} (installed from GitHub)")


# ── orchestration ──────────────────────────────────────────────────────────


def _gather_checks() -> list[Check]:
    checks: list[Check] = [_check_uv(), _check_npm(), _check_databricks_cli(), _check_workspace()]
    # These return None when they don't apply (no workspace, no env collision),
    # so drop the Nones before display.
    optional = [
        _check_databricks_auth(),
        _check_anthropic_env_collision(),
        _check_copilot_models(),
        _check_copilot_app(),
        _check_managed_relayed_service(),
    ]
    checks.extend(c for c in optional if c is not None)
    checks.extend(_check_background_service())
    checks.extend(_check_agent_clis())
    checks.append(_check_ug())
    return checks


def doctor() -> int:
    """Run every check, print its status, and prompt to apply any offered fix."""
    console.print(heading("ug doctor"))
    console.print()

    checks = _gather_checks()
    problems = 0
    applied = 0
    for check in checks:
        (glyph, fallback), kind = _BADGES[check.status]
        badge = status_badge(encodable_glyph(glyph, fallback), kind)
        console.print(f"  {badge} {label(check.name)}: {check.detail}")
        if check.status in ("warn", "error"):
            problems += 1
        if check.suggestion is None:
            continue
        if prompt_yes_no_default(f"    {check.suggestion.prompt}", default=False):
            if check.suggestion.apply():
                print_success(f"{check.name}: fixed")
                applied += 1
            else:
                print_warning(f"{check.name}: fix did not complete")

    console.print()
    if problems == 0:
        print_success("No problems detected.")
    else:
        noun = "issue" if problems == 1 else "issues"
        print_note(f"{problems} {noun} found; {applied} fix(es) applied.")
    return 0
