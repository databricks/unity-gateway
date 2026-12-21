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


def _cowork_source() -> str:
    from ucode.agents.desktop import cowork_routing
    from ucode.state import load_state

    state = load_state()
    if isinstance(state.get(cowork_routing.ENABLED_STATE_KEY), bool):
        return "preference"
    return "managed default" if cowork_routing.is_enabled(state) else "default"


def _enabled() -> set[str]:
    from ucode.agents.desktop import cowork_routing
    from ucode.smart_routing import native_codex
    from ucode.smart_routing.native_claude import ENABLED_KEY, _runtime_state
    from ucode.state import load_state

    state = load_state()
    result = {"cowork"} if cowork_routing.is_enabled(state) else set()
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

    if selected and "cowork" in selected and _cowork_source() == "managed default":
        typer.echo("Cowork follows the managed default. Unchecking it saves an override.")
    return prompt_for_multi_selection(
        prompt,
        [
            (name, "Codex CLI + Desktop (shared hook)" if name == "codex" else TARGETS[name])
            for name in TARGETS
            if name in supported
        ],
        preselected=selected,
    )


def _apply(ctx: typer.Context, names: list[str], enabled: bool, *, uninstall: bool = False) -> None:
    # Reuse the Cowork command's workspace-scoped state and plugin lifecycle.
    from ucode.agents.desktop.cowork_routing import configure_preference
    from ucode.state import load_state

    failed = False
    if "claude" in names:
        from ucode.smart_routing import native_claude

        try:
            if uninstall:
                native_claude.uninstall()
            else:
                native_claude.set_enabled(enabled)
        except (OSError, RuntimeError, ValueError) as exc:
            typer.echo(f"Claude Code: {exc}", err=True)
            failed = True
        else:
            if uninstall:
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
            if uninstall:
                typer.echo("Codex CLI and Desktop user integration removed.")
            else:
                typer.echo(
                    f"Native Codex CLI and Desktop routing is {'on' if enabled else 'off'}. Restart Codex and review the hook in /hooks if prompted."
                )
    if "cowork" in names:
        try:
            from ucode.agents.desktop import cowork

            if uninstall and not cowork.router_installed():
                from ucode.agents.desktop import cowork_routing
                from ucode.state import save_state

                saved = load_state()
                if saved.get(cowork_routing.ENABLED_STATE_KEY) is True:
                    saved[cowork_routing.ENABLED_STATE_KEY] = False
                    save_state(saved)
            else:
                configure_preference(load_state(), "on" if enabled else "off")
        except typer.Exit as exc:
            if exc.exit_code:
                failed = True
    if failed:
        raise typer.Exit(1)


def change(
    ctx: typer.Context,
    *,
    enabled: bool,
    agents: str | None,
    all_agents: bool,
    machine: bool = False,
    targets: list[str] | None = None,
    uninstall: bool = False,
) -> None:
    if machine:
        supported = frozenset({"claude"})
    elif uninstall:
        # Cleanup must still work after a provider change or interrupted install.
        supported = SUPPORTED | {"codex"}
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
            current = _enabled()
            names = [name for name in names if name in current]
        unavailable = [
            name for name in TARGETS if name not in supported and name != "codex-desktop"
        ]
        if unavailable and not uninstall:
            typer.echo(f"Not yet supported for direct launches: {', '.join(unavailable)}.")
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
        action = "uninstall Smart Router from" if uninstall else "enable" if enabled else "disable"
        names = _select(f"Select agents to {action}:", supported=supported)
        if names is None:
            return
    if machine:
        if "claude" in names:
            from ucode.smart_routing import managed_native_claude

            try:
                managed_native_claude.set_enabled(enabled)
            except (OSError, ValueError, RuntimeError) as exc:
                typer.echo(f"Managed Claude Code: {exc}", err=True)
                raise typer.Exit(1) from exc
            typer.echo(
                f"Managed Smart Router for the CLI and local Desktop Code is {'enabled' if enabled else 'disabled'}. Restart Claude Code (requires 2.1.325+)."
            )
        return
    _apply(ctx, names, enabled, uninstall=uninstall)


def interactive(
    ctx: typer.Context, *, machine: bool = False, configured_tools: set[str] | None = None
) -> None:
    supported = frozenset({"claude"}) if machine else supported_targets()
    if configured_tools is not None:
        # Cowork shares Claude's workspace and is provisioned alongside Claude.
        supported = frozenset(
            name
            for name in supported
            if name in configured_tools or (name == "cowork" and "claude" in configured_tools)
        )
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
        current = _enabled() & supported
    selected = _select(
        "Select agents where Smart Router should be enabled:",
        selected=current,
        supported=supported,
    )
    if selected is None:
        return
    chosen = set(selected) & supported
    for enabled, targets in ((False, sorted(current - chosen)), (True, sorted(chosen - current))):
        if targets:
            change(
                ctx, enabled=enabled, agents=",".join(targets), all_agents=False, machine=machine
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
        typer.echo(f"{TARGETS['claude']} (managed): " + ("installed" if managed else "off"))
        return
    current = _enabled()
    supported = supported_targets()
    for name, label in TARGETS.items():
        canonical = "codex" if name == "codex-desktop" else name
        value = (
            "not yet supported"
            if canonical not in supported
            else "on (preference)"
            if canonical in current
            else "off (preference)"
        )
        if name == "claude" and managed:
            value = "on (managed)" if name in current else "off (user override)"
        if name in {"codex", "codex-desktop"}:
            from ucode.smart_routing import native_codex
            from ucode.workspace import workspace_key

            pref = native_codex.preference()
            if pref.get("mode") == "direct" and pref.get("host"):
                target = workspace_key(pref["host"], pref.get("workspace_id"))
                value += f" (fixed routing workspace {target})"
            value += " (direct plaintext subagent calls only)"
        if name == "cowork":
            value = value.replace("preference", _cowork_source())
        typer.echo(f"{label}: {value}")
