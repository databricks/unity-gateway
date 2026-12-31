"""Persistent Smart Router controls for supported native integrations."""

from __future__ import annotations

import sys

import typer

TARGETS = {
    "claude": "Claude Code CLI",
    "codex": "Codex CLI",
    "cowork": "Claude Desktop Cowork",
    "claude-desktop": "Claude Desktop Code",
    "codex-desktop": "Codex Desktop",
}
SUPPORTED = frozenset({"claude", "cowork"})


def _cowork_source() -> str:
    from ucode.agents.desktop import cowork_routing
    from ucode.state import load_state

    state = load_state()
    if isinstance(state.get(cowork_routing.ENABLED_STATE_KEY), bool):
        return "preference"
    return "managed default" if cowork_routing.is_enabled(state) else "default"


def _enabled() -> set[str]:
    from ucode.agents.desktop import cowork_routing
    from ucode.smart_routing.native_claude import ENABLED_KEY, _other_workspace
    from ucode.state import load_state

    state = load_state()
    result = {"cowork"} if cowork_routing.is_enabled(state) else set()
    if state.get(ENABLED_KEY) is True and not _other_workspace(state):
        result.add("claude")
    return result


def has_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


def _select(prompt: str, *, selected: set[str] | None = None) -> list[str] | None:
    if not has_terminal():
        raise typer.BadParameter("Use --all or --agents in a non-interactive terminal.")
    from ucode.ui import prompt_for_multi_selection

    if selected and "cowork" in selected and _cowork_source() == "managed default":
        typer.echo("Cowork follows the managed default. Unchecking it saves an override.")
    return prompt_for_multi_selection(
        prompt,
        [(name, TARGETS[name]) for name in TARGETS if name in SUPPORTED],
        preselected=selected,
    )


def _apply(ctx: typer.Context, names: list[str], enabled: bool) -> None:
    # Reuse the Cowork command's workspace-scoped state and plugin lifecycle.
    from ucode.agents.desktop.cowork_routing import configure_preference
    from ucode.state import load_state

    failed = False
    if "claude" in names:
        from ucode.smart_routing import native_claude

        try:
            native_claude.set_enabled(enabled)
        except (OSError, RuntimeError, ValueError) as exc:
            typer.echo(f"Claude Code: {exc}", err=True)
            failed = True
        else:
            typer.echo(
                f"Claude Code Smart Router preference is {'on' if enabled else 'off'}. Restart Claude."
            )
    if "cowork" in names:
        try:
            configure_preference(load_state(), "on" if enabled else "off")
        except typer.Exit as exc:
            if exc.exit_code:
                failed = True
    if failed:
        raise typer.Exit(1)


def _save_cowork_opt_out() -> None:
    """Pin Cowork off when it is off only by default, so a later managed default can't turn it on."""
    from ucode.agents.desktop import cowork_routing
    from ucode.state import load_state, save_state

    state = load_state()
    if isinstance(state.get(cowork_routing.ENABLED_STATE_KEY), bool):
        return
    if not state.get("workspace") or not state.get("profile"):
        return
    state[cowork_routing.ENABLED_STATE_KEY] = False
    save_state(state)  # Routing is already off, so the plugin needs no refresh.


def change(ctx: typer.Context, *, enabled: bool, agents: str | None, all_agents: bool) -> None:
    if agents is not None and all_agents:
        raise typer.BadParameter("Choose --all or --agents.")
    if all_agents:
        names = [name for name in TARGETS if name in SUPPORTED]
        if not enabled:
            current = _enabled()
            names = [name for name in names if name in current]
            if "cowork" not in names:
                _save_cowork_opt_out()
        unavailable = [name for name in TARGETS if name not in SUPPORTED]
        typer.echo(f"Not yet supported for direct launches: {', '.join(unavailable)}.")
    elif agents is not None:
        requested = [name.strip().lower() for name in agents.split(",")]
        if not all(requested):
            raise typer.BadParameter("Provide a target name between commas.")
        names = list(dict.fromkeys(requested))
        unknown = [name for name in names if name not in TARGETS]
        if unknown:
            raise typer.BadParameter(f"Unknown agents: {', '.join(unknown)}.")
        unavailable = [name for name in names if name not in SUPPORTED]
        if unavailable:
            raise typer.BadParameter(
                f"Direct-launch Smart Router is not available for: {', '.join(unavailable)}."
            )
    else:
        names = _select(f"Select agents to {'enable' if enabled else 'disable'}:")
        if names is None:
            return
    _apply(ctx, names, enabled)


def interactive(ctx: typer.Context) -> None:
    current = _enabled()
    selected = _select("Select agents where Smart Router should be enabled:", selected=current)
    if selected is None:
        return
    chosen = set(selected)
    _apply(ctx, sorted(current - chosen), False)
    _apply(ctx, sorted(chosen - current), True)


def status() -> None:
    current = _enabled()
    for name, label in TARGETS.items():
        value = (
            "not yet supported"
            if name not in SUPPORTED
            else "on (preference)"
            if name in current
            else "off (preference)"
        )
        if name == "cowork":
            value = value.replace("preference", _cowork_source())
        typer.echo(f"{label}: {value}")
