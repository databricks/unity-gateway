"""Persistent Smart Router controls for supported native integrations."""

from __future__ import annotations

import sys

import typer

TARGETS = {
    "claude": "Claude Code CLI + local Desktop Code (shared, 2.1.325+)",
    "codex": "Codex CLI",
    "cowork": "Claude Desktop Cowork",
    "codex-desktop": "Codex Desktop",
}
SUPPORTED = frozenset({"claude", "cowork"})


def supported_targets() -> frozenset[str]:
    """Targets whose native integration is available to the current user."""
    from ucode.smart_routing import native_codex

    return (
        SUPPORTED | {"codex"}
        if native_codex.available() or native_codex.preference()
        else SUPPORTED
    )


def _installed() -> set[str]:
    from ucode.agents.desktop import cowork
    from ucode.smart_routing import native_codex
    from ucode.smart_routing.native_claude import ENABLED_KEY, _runtime_state

    result = {"cowork"} if cowork.router_installed() else set()
    try:
        claude_enabled = _runtime_state().get(ENABLED_KEY) is True
    except (OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"Managed Claude Code: {exc}", err=True)
        claude_enabled = False
    if native_codex.preference().get("generation"):
        result.add("codex")
    if claude_enabled:
        result.add("claude")
    return result


def has_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def _select(
    prompt: str, *, selected: set[str] | None = None, supported: frozenset[str] = SUPPORTED
) -> list[str] | None:
    if not has_terminal():
        raise typer.BadParameter(
            "Specify targets, --all or --agents in a non-interactive terminal."
        )
    from ucode.ui import prompt_for_multi_selection

    return prompt_for_multi_selection(
        prompt,
        [
            (name, "Codex CLI + Desktop (shared hook)" if name == "codex" else TARGETS[name])
            for name in TARGETS
            if name in supported
        ],
        preselected=selected,
    )


def _install_targets() -> frozenset[str]:
    from ucode.agents.desktop import cowork
    from ucode.smart_routing import native_codex
    from ucode.state import load_state

    state = load_state()
    supported = (
        {"claude"}
        if not state.get("available_tools") or "claude" in state["available_tools"]
        else set()
    )
    try:
        if cowork.router_installed() or cowork.router_available(state):
            supported.add("cowork")
    except (OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"Cowork unavailable: {exc}", err=True)
    if native_codex.preference() or native_codex.available(state):
        supported.add("codex")
    return frozenset(supported)


def _apply(names: list[str], action: str) -> None:
    # Reuse the Cowork command's workspace-scoped state and plugin lifecycle.
    from ucode.agents.desktop.cowork_routing import configure_preference
    from ucode.managed_config import smart_router_policy_default
    from ucode.state import load_state

    enabled = action in {"install", "enable"}
    uninstall = action == "uninstall"
    failed = False
    if "claude" in names:
        from ucode.smart_routing import native_claude

        try:
            if uninstall:
                native_claude.uninstall()
            elif action == "install":
                native_claude.set_enabled(
                    True,
                    default_enabled=smart_router_policy_default(
                        native_claude.load_state(), "claude"
                    ),
                )
            else:
                native_claude.set_enabled(enabled)
        except (OSError, RuntimeError, ValueError) as exc:
            typer.echo(f"Claude Code: {exc}", err=True)
            failed = True
        else:
            if action == "install":
                typer.echo(
                    "Smart Router installed for Claude Code and local Desktop Code. Use /smart-router on or off in a new session."
                )
            elif uninstall:
                typer.echo(
                    "Claude Code user integration removed. Managed installations are unchanged."
                )
            else:
                typer.echo(
                    f"Shared CLI and local Desktop Code Smart Router preference is {'on' if enabled else 'off'}. Restart Claude Code (requires 2.1.325+)."
                )
    if "codex" in names:
        from ucode.smart_routing import native_codex

        try:
            if action == "install":
                native_codex.set_enabled(
                    True,
                    default_enabled=smart_router_policy_default(native_codex.load_state(), "codex"),
                    refresh=True,
                )
            else:
                native_codex.set_enabled(enabled)
        except (OSError, ValueError, RuntimeError) as exc:
            typer.echo(f"Codex: {exc}", err=True)
            failed = True
        else:
            if enabled and (saved := native_codex.preference()).get("mode") == "direct":
                from ucode.workspace import workspace_key

                target = workspace_key(saved["host"], saved.get("workspace_id"))
                typer.echo(
                    f"Codex will send eligible subagent tasks to {target}. "
                    "A profile or runtime override reusing the Databricks provider name "
                    "can still send tasks here even if inference goes elsewhere."
                )
            if action == "install":
                typer.echo(
                    "Smart Router installed for Codex CLI and Desktop. Use $smart-router on or off in a new chat. Review the hooks in /hooks if prompted."
                )
            elif uninstall:
                typer.echo("Codex CLI and Desktop user integration removed.")
            else:
                typer.echo(
                    f"Native Codex CLI and Desktop routing is {'on' if enabled else 'off'}. Restart Codex and review the hook in /hooks if prompted."
                )
    if "cowork" in names:
        try:
            configure_preference(
                load_state(),
                action if action in {"install", "uninstall"} else "on" if enabled else "off",
            )
        except typer.Exit as exc:
            if exc.exit_code:
                failed = True
    if failed:
        raise typer.Exit(1)


def change(
    ctx: typer.Context | None,
    *,
    action: str,
    agents: str | None,
    all_agents: bool,
    machine: bool = False,
    targets: list[str] | None = None,
) -> None:
    uninstall = action == "uninstall"
    enabled = action in {"install", "enable"}
    if machine:
        supported = frozenset({"claude"})
    elif uninstall:
        # Cleanup must still work after a provider change or interrupted install.
        supported = SUPPORTED | {"codex"}
    elif action == "install":
        supported = _install_targets()
    else:
        supported = supported_targets()
    if targets:
        if agents is not None or all_agents:
            raise typer.BadParameter("Choose target names, --agents or --all.")
        agents = ",".join(targets)
    if agents is not None and all_agents:
        raise typer.BadParameter("Choose --all or --agents.")
    if all_agents:
        names = [name for name in TARGETS if name in supported]
        if not enabled and not machine and not uninstall:
            current = _installed()
            names = [name for name in names if name in current]
        unavailable = [
            name for name in TARGETS if name not in supported and name != "codex-desktop"
        ]
        if unavailable and not uninstall and not machine:
            typer.echo(f"Skipped unavailable agents: {', '.join(unavailable)}.")
    elif agents is not None:
        # Local Code sessions share the CLI's settings, hooks, skills and agents.
        requested = [name.strip().lower() for name in agents.split(",")]
        if not all(requested):
            raise typer.BadParameter("Provide a target name between commas.")
        names = list(
            dict.fromkeys(
                {"claude-desktop": "claude", "codex-desktop": "codex"}.get(name, name)
                for name in requested
            )
        )
        unknown = [name for name in names if name not in TARGETS]
        if unknown:
            raise typer.BadParameter(f"Unknown agents: {', '.join(unknown)}.")
        unavailable = [name for name in names if name not in supported]
        if unavailable:
            reason = (
                " Plain Codex needs the Databricks provider and models for this workspace or a configured app relay."
                if "codex" in unavailable and not machine
                else ""
            )
            raise typer.BadParameter(
                f"Direct-launch Smart Router is not available for: {', '.join(unavailable)}.{reason}"
            )
    else:
        names = _select(f"Select agents for Smart Router {action}:", supported=supported)
        if names is None:
            return
    if machine:
        if "claude" in names:
            from ucode.smart_routing import managed_native_claude

            try:
                managed_native_claude.set_enabled(enabled, use_policy_default=action == "install")
            except (OSError, ValueError, RuntimeError) as exc:
                typer.echo(f"Managed Claude Code: {exc}", err=True)
                raise typer.Exit(1) from exc
            typer.echo(
                f"Managed Smart Router for Claude Code is {'installed' if enabled else 'removed'}. Restart Claude Code."
            )
        return
    _apply(names, action)


def offer_installation(
    ctx: typer.Context | None, configured_tools: set[str], *, machine: bool = False
) -> None:
    from ucode.ui import prompt_for_multi_selection

    if not configured_tools.intersection({"claude", "codex"}):
        return
    if machine:
        from ucode.smart_routing import managed_native_claude

        if "claude" not in configured_tools or not managed_native_claude.install_available():
            return
        supported = {"claude"}
        try:
            managed_native_claude.active_policy()
        except (OSError, RuntimeError, ValueError) as exc:
            typer.echo(
                f"Agent setup completed. Repair the managed Claude installation: {exc}", err=True
            )
            return
    else:
        supported = set(_install_targets()) & (
            configured_tools | ({"cowork"} if "claude" in configured_tools else set())
        )
        if "codex" in configured_tools and "codex" not in supported:
            typer.echo(
                "Smart Router skipped Codex. Plain Codex needs the configured Databricks provider and models."
            )
        if not supported:
            return
    selected = prompt_for_multi_selection(
        "Additional features", [("install", "Install Smart Router")], preselected=["install"]
    )
    # The general configure checkbox is opt-in. Removal is an explicit CLI action.
    if not selected:
        return
    try:
        change(
            ctx,
            action="install",
            agents=",".join(sorted(supported)),
            all_agents=False,
            machine=machine,
        )
    except (typer.Exit, typer.BadParameter, OSError, RuntimeError, ValueError) as exc:
        if not isinstance(exc, typer.Exit) or exc.exit_code:
            from ucode.ui import print_warning

            print_warning(
                "Agent setup completed. Retry Smart Router with ug configure smart-router."
            )


def interactive(ctx: typer.Context, *, machine: bool = False) -> None:
    supported = frozenset({"claude"}) if machine else _install_targets() | _installed()
    if not supported:
        return
    if machine:
        from ucode.smart_routing import managed_native_claude

        try:
            current = {"claude"} if managed_native_claude.active_policy() else set()
        except (OSError, RuntimeError, ValueError) as exc:
            typer.echo(f"Managed Claude Code: {exc}", err=True)
            raise typer.Exit(1) from exc
    else:
        current = _installed() & supported
    selected = _select(
        "Install Smart Router for selected agents:",
        selected=current,
        supported=supported,
    )
    if selected is None:
        return
    chosen = set(selected) & supported
    for enabled, targets in ((False, sorted(current - chosen)), (True, sorted(chosen - current))):
        if targets:
            change(
                ctx,
                action="install" if enabled else "uninstall",
                agents=",".join(targets),
                all_agents=False,
                machine=machine,
            )


def status(*, machine: bool = False) -> None:
    from ucode.smart_routing import managed_native_claude

    try:
        managed = managed_native_claude.active_policy()
    except (OSError, RuntimeError, ValueError) as exc:
        typer.echo(f"Managed Claude Code: {exc}", err=True)
        if machine:
            raise typer.Exit(1) from exc
        managed = None
    if machine:
        typer.echo(
            f"{TARGETS['claude']} (managed): " + ("installed" if managed else "not installed")
        )
        return
    current = _installed()
    supported = _install_targets() | current
    for name, label in TARGETS.items():
        canonical = "codex" if name == "codex-desktop" else name
        value = (
            "unavailable"
            if canonical not in supported
            else "installed"
            if canonical in current
            else "not installed"
        )
        if name == "claude" and managed:
            value = (
                "installed (managed)"
                if name in current
                else "installed (managed, disabled for user)"
            )
        if name in {"codex", "codex-desktop"}:
            from ucode.smart_routing import native_codex
            from ucode.workspace import workspace_key

            pref = native_codex.preference()
            state = native_codex.load_state()
            if pref.get("generation") and (pref.get("host"), pref.get("workspace_id")) != (
                state.get("workspace"),
                state.get("workspace_id"),
            ):
                value = "inactive (configured for another workspace)"
            if pref.get("mode") == "direct" and pref.get("host"):
                target = workspace_key(pref["host"], pref.get("workspace_id"))
                value += f" (fixed routing workspace {target})"
            value += " (direct plaintext subagent calls only)"
        typer.echo(f"{label}: {value}")
