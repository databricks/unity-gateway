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
SUPPORTED = frozenset({"cowork"})


def _cowork_source() -> str:
    from ucode.agents.desktop import cowork_routing
    from ucode.state import load_state

    state = load_state()
    if isinstance(state.get(cowork_routing.ENABLED_STATE_KEY), bool):
        return "preference"
    return "managed default" if cowork_routing.is_enabled(state) else "default"


def _enabled() -> set[str]:
    from ucode.agents.desktop import cowork_routing
    from ucode.state import load_state

    return {"cowork"} if cowork_routing.is_enabled(load_state()) else set()


def has_terminal() -> bool:
    # A picker needs a keyboard and a screen; `ug smart-router | cat` prints help instead.
    return all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout))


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


def configure_cowork(state: dict, action: str) -> None:
    """Synchronize Cowork routing settings and the user's generated plugin."""
    from ucode.agents.desktop import cowork, cowork_routing
    from ucode.mcp import managed_mcp_servers
    from ucode.state import save_state
    from ucode.ui import print_err, print_success

    if not state.get("workspace") or not state.get("profile"):
        print_err("Run ug configure --agents claude with an explicit profile first.")
        raise typer.Exit(1)
    state[cowork_routing.ENABLED_STATE_KEY] = action == "on"
    if action == "off":
        with cowork_routing.session_controls_lock():
            save_state(state)  # Existing sessions stop routing before the plugin refreshes.
            cowork_routing.clear_session_cache(state["workspace"], state.get("workspace_id"))
    try:
        servers = [
            *(state.get("mcp_servers") or []),
            *managed_mcp_servers(state, {"claude"}),
        ]
        if not cowork.configure_cowork(state, servers, require_routing=action == "on"):
            raise RuntimeError("Open Claude Desktop Cowork once, then retry this command.")
        if action == "on":
            save_state(state)
    except RuntimeError as exc:
        print_err(str(exc))
        raise typer.Exit(1) from None
    print_success(f"Cowork Smart Routing is {action}. Quit and reopen Claude Desktop.")


def _workspace(state: dict) -> tuple:
    return state.get("workspace"), state.get("workspace_id"), state.get("profile")


def _apply(names: list[str], enabled: bool, *, shown: tuple | None = None) -> None:
    # Reuse the Cowork command's workspace-scoped state and plugin lifecycle.
    from ucode.state import load_state
    from ucode.ui import print_err

    if "cowork" in names:
        state = load_state()
        # A picker answer applies only to the workspace it was shown for.
        if shown is not None and _workspace(state) != shown:
            print_err(
                "The selected workspace changed while the picker was open. Nothing was saved."
            )
            raise typer.Exit(1)
        configure_cowork(state, "on" if enabled else "off")


def change(*, enabled: bool, agents: str | None, all_agents: bool) -> None:
    if agents is not None and all_agents:
        raise typer.BadParameter("Choose --all or --agents.")
    shown = None
    if all_agents:
        names = [name for name in TARGETS if name in SUPPORTED]
        unavailable = [name for name in TARGETS if name not in SUPPORTED]
        if enabled and unavailable:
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
        from ucode.state import load_state

        shown = _workspace(load_state())
        names = _select(f"Select agents to {'enable' if enabled else 'disable'}:")
        if names is None:
            return
        if not names:
            typer.echo("No agents selected. Nothing changed.")
            return
    if not enabled:
        # Turning off Cowork when it is already off is a no-op, not a setup error. Other
        # targets always run their off path, which keeps an opt-out a stale policy hides.
        current = _enabled()
        names = [name for name in names if name != "cowork" or name in current]
        if not names:
            typer.echo("Smart Router is already off. Nothing changed.")
            return
    _apply(names, enabled, shown=shown)


def interactive() -> None:
    from ucode.state import load_state

    shown = _workspace(load_state())
    current = _enabled()
    selected = _select("Select agents where Smart Router should be enabled:", selected=current)
    if selected is None:
        return
    chosen = set(selected)
    _apply(sorted(current - chosen), False, shown=shown)
    _apply(sorted(chosen - current), True, shown=shown)


def status() -> None:
    current = _enabled()
    for name, label in TARGETS.items():
        if name not in SUPPORTED:
            value = "not yet supported"
        else:
            source = _cowork_source() if name == "cowork" else "preference"
            value = f"{'on' if name in current else 'off'} ({source})"
        typer.echo(f"{label}: {value}")
