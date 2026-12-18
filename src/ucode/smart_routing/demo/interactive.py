"""One real Claude Code session in a fresh, editable copy of TinyLedger."""

from __future__ import annotations

import tempfile
from contextlib import ExitStack
from pathlib import Path

import typer
from rich.console import Console
from rich.text import Text

from ucode.smart_routing.demo.configuration import on_routing_readiness
from ucode.smart_routing.demo.content import DemoSource, load_manifest
from ucode.smart_routing.demo.runner import prepare_workdir
from ucode.smart_routing.demo.workspace_setup import workspace_details

# A normal developer request. Let the workspace router choose each helper's model.
PROMPT = (
    "Invoice lists sometimes show a Next button that leads to an empty page. "
    "Use two read-only subagents in parallel: have one trace the page count in "
    "tinyledger/pagination.py and the other reproduce the failing test in tests/test_api.py. "
    "Ask each for a brief finding. Wait for both, then make the smallest fix yourself, "
    "leave the tests unchanged, and run the full unittest suite. "
    "Summarize the cause, fix and test result in three lines."
)


def start(ctx: typer.Context, state: dict, console: Console) -> None:
    from ucode.cli import launch_interactive_demo

    _, info = workspace_details(state)
    workspace = info["workspace"]
    console.print("\n[bold cyan]Smart Routing[/]  ·  [bold]Live in Claude Code[/]\n")
    console.print("  [bold]TinyLedger  ·  Fix an extra page of invoices[/]")
    console.print("  Watch Claude investigate a failing test with two helpers and fix the bug.")
    console.print("  See usage when the task finishes, then keep coding in the same session.\n")
    console.print(Text(f"  Workspace   {workspace}"))
    console.print(
        "  Billable session · local tools run with your permissions · no demo cost cap", style="dim"
    )
    with ExitStack() as cleanup:
        with console.status("Preparing a fresh copy of TinyLedger…"):
            with tempfile.TemporaryDirectory(prefix="ug-demo-source-") as temp:
                source = DemoSource.open(Path(temp) / "repo")
                manifest = load_manifest(source.root)
                task = manifest.select("t3-fix-pagination")[0]
                # TemporaryDirectory.cleanup handles read-only Git objects on Windows.
                workdir = tempfile.TemporaryDirectory(prefix="ug-tinyledger-", delete=False)
                cleanup.callback(workdir.cleanup)
                project = Path(workdir.name) / "tinyledger"
                prepare_workdir(source, manifest, task, project)
                exclude_file = project / ".git/info/exclude"
                exclude_file.parent.mkdir(exist_ok=True)
                with exclude_file.open("a", encoding="utf-8") as exclude:
                    exclude.write("\n__pycache__/\n")
        console.print(Text(f"\n  Sample project\n  {project}\n", style="dim"))
        ready, reason = on_routing_readiness(project)
        if not ready:
            raise RuntimeError(reason)

        def keep_project() -> None:
            # Once Claude starts, even an interrupted session may contain user edits.
            cleanup.pop_all()

        launch_interactive_demo(ctx, project, PROMPT, workspace, on_demo_started=keep_project)
