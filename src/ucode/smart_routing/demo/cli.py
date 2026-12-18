"""Smart Router diagnostics and the separately consented demo comparison."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typer import _click

from ucode.config_io import APP_DIR

if TYPE_CHECKING:
    from ucode.smart_routing.demo.content import DemoSource
    from ucode.smart_routing.demo.preflight import PreflightResult, WorkspaceGateway

app = typer.Typer(add_completion=False, no_args_is_help=True)
demo_app = typer.Typer(add_completion=False, invoke_without_command=True, no_args_is_help=False)
app.add_typer(demo_app, name="demo", help="Compare routing costs or watch a live Claude Code task.")


def demo_root() -> Path:
    return APP_DIR / "smart-router" / "demo"


def _open_source(destination: Path, *, announce: bool = True) -> DemoSource:
    from ucode.smart_routing.demo.content import DemoSource

    source = DemoSource.open(destination)
    if source.development and announce:
        typer.echo(f"Development demo content: {source.root} (not release-pinned).", err=True)
    return source


def _run_directory(run_id: str | None) -> Path:
    from ucode.smart_routing.demo.content import SAFE_ID

    root = demo_root()
    if run_id is not None:
        if not SAFE_ID.fullmatch(run_id):
            raise ValueError("Invalid run id.")
        directory = root / run_id
    else:
        runs = (
            sorted(
                (p for p in root.iterdir() if p.is_dir() and (p / "run.json").is_file()),
                key=lambda p: p.name,
            )
            if root.is_dir()
            else []
        )
        if not runs:
            raise ValueError("No saved demo runs. Run ug smart-router demo first.")
        directory = runs[-1]
    if not (directory / "run.json").is_file():
        raise ValueError(f"Demo run not found: {directory.name}")
    return directory


def _show_preflight_verbose(result: PreflightResult) -> None:
    table = Table(title="Smart Router preflight — tiny billable model probes, no coding sessions")
    for column in ("Harness", "Check", "Status", "Detail / fix"):
        table.add_column(column)
    for row in result.checks:
        status = (
            "UNKNOWN"
            if row["ok"] is None
            else "PASS"
            if row["ok"]
            else "BLOCK"
            if row["blocking"]
            else "WAIVED"
        )
        detail = row["detail"] + (f"\nFix: {row['hint']}" if row["hint"] else "")
        table.add_row(row["harness"], row["check"], status, detail)
    console = Console(stderr=True)
    console.print(table)
    for harness, recipe in result.recipe_tables.items():
        recipes = Table(title=f"{harness}: recipe models")
        for name in ("Status", "Model", "Reason", "Priced", "Callable"):
            recipes.add_column(name)
        for row in recipe["rows"]:

            def label(value: bool | None) -> str:
                return "yes" if value is True else "no" if value is False else "UNKNOWN"

            recipes.add_row(
                row["status"],
                row["model"],
                row["reason"],
                label(row["priced"]),
                label(row["callable"]),
            )
        console.print(recipes)
        if recipe["notice"]:
            console.print(recipe["notice"], markup=False)
        console.print(recipe["caveat"], markup=False)


def _console() -> Console:
    return Console(stderr=True, width=min(shutil.get_terminal_size((80, 24)).columns, 80))


def _show_preflight(
    result: PreflightResult,
    *,
    verbose: bool = False,
    title: str = "Smart Router doctor",
    started: bool = False,
) -> None:
    from ucode.smart_routing.demo.diagnostics import print_diagnostics

    if verbose:
        _show_preflight_verbose(result)
    if result.pools:
        c = _console()
        for h, pool in result.pools.items():
            total = len(result.probes_executed.get(h, []))
            if not result.blocked:
                c.print(
                    Text(
                        f"  ✓ {len(pool)} models ready · access and prices confirmed",
                        style="green",
                    )
                )
            if verbose or title.endswith("preflight"):
                c.print(Text("    " + ", ".join(m.removeprefix("system.ai.") for m in pool)))
            if result.skipped_models:
                c.print(
                    Text(
                        f"  {len(result.skipped_models)} of {total} probes excluded · see --verbose",
                        style="dim",
                    )
                )
                if verbose:
                    for msg in result.skipped_models:
                        c.print(Text(msg))
        for row in result.checks:
            if row["blocking"] and not row["ok"]:
                c.print(Text(f"  ✗ {row['check']} · {row['detail']}", "red"))
                c.print(Text(f"    {row['hint']}"))
        return
    print_diagnostics(result, _console(), title=title, header=not started, workspace=not started)


def _begin_workspace(
    client: WorkspaceGateway,
    harnesses: tuple[str, ...],
    *,
    yes: bool,
    machine: bool,
    title: str,
    demo_intro: bool = False,
    verbose: bool = False,
) -> PreflightResult | None:
    from ucode.smart_routing.demo.diagnostics import print_workspace
    from ucode.smart_routing.demo.preflight import PreflightResult

    console = _console()
    if not machine:
        if demo_intro:
            from ucode.smart_routing.demo.presentation import print_demo_intro

            print_demo_intro(console, harnesses[0])
        else:
            console.print(title, style="bold")
            console.print()
    try:
        info = client.prepare_workspace(
            harness=harnesses[0],
            interactive=sys.stdin.isatty() and not machine,
            yes=yes,
            confirm=lambda question: typer.confirm(
                textwrap.fill(question, width=max(console.width - 7, 20)), default=True, err=True
            ),
            announce=lambda message: console.print(message, markup=False),
        )
    except (OSError, RuntimeError, ValueError) as error:
        info = {
            "workspace": None,
            "signed_in": False,
            "error": str(error),
            "fix": "Run `ug configure` to select a workspace, then retry.",
        }
        client.workspace_info = info
    if not machine:
        if demo_intro and not verbose and info.get("signed_in"):
            if yes or not sys.stdin.isatty():
                console.print(Text(f"✓ Signed in to {info['workspace']}", style="green"))
            else:
                console.print("✓ Signed in", style="green")
            console.print()
        else:
            print_workspace(console, info)
    else:
        typer.echo(
            f"Workspace: {info.get('workspace') or 'not configured'}; profile: {info.get('profile') or 'automatic'}; auth: {info.get('auth_type') or 'unknown'}; source: {info.get('resolution') or 'installed state'}",
            err=True,
        )
    if info.get("signed_in"):
        return None
    result = PreflightResult(workspace=info, skipped_harnesses=list(harnesses))
    if machine:
        typer.echo("Model checks SKIPPED until you're signed in.", err=True)
        typer.echo(json.dumps(result.document(), indent=2))
    else:
        _show_preflight(result, title=title, started=True)
    return result


def _diagnostic_notices(verbose: bool, machine: bool):
    if verbose:
        return None

    def notice(text: str) -> None:
        if text.startswith(("Planned billable model probes:", "Checking access to ")):
            typer.echo(text if machine else "  " + text, err=True)

    return notice


def _confirm_probes(count: int) -> bool:
    if not sys.stdin.isatty():
        return False
    return typer.confirm(
        f"Check access with {count} small, paid requests?",
        default=False,
        err=True,
    )


def _fail(exc: Exception, *, machine: bool = False) -> None:
    if machine:
        typer.echo(json.dumps({"error": str(exc)}))
    else:
        console = _console()
        console.print(Text("  ✗ " + str(exc), style="red"), overflow="fold")
        console.print(Text("  1 issue blocks the demo", style="bold red"))
    raise typer.Exit(1) from exc


def _check_target(client: WorkspaceGateway, workspace: str | None, profile: str | None) -> None:
    from ucode.workspace import resolve_workspace

    if not workspace and not profile:
        return
    from ucode.smart_routing.demo.workspace_setup import workspace_details

    _, info = workspace_details(client.state)
    if (workspace and resolve_workspace(workspace) != info["workspace"]) or (
        profile and profile != info.get("profile")
    ):
        raise ValueError(
            "This target differs from the installed agent. Run ug configure for the requested workspace and profile first."
        )


def _choose_demo() -> str:
    choices = (
        (
            "compare",
            "Compare costs and test results",
            "Run four tasks with routing off and on. Follow along in your browser.",
        ),
        (
            "live",
            "Watch a task live in Claude Code",
            "See which models investigate a bug, then review usage and keep coding.",
        ),
    )
    console = _console()
    console.print("\n[bold]Smart Routing demo[/bold]")
    console.print("Both demos use billable models in your workspace.\n", style="dim")
    for number, (_, title, description) in enumerate(choices, start=1):
        console.print(f"  [bold cyan]{number}[/]  [bold]{title}[/]")
        console.print(f"     {description}\n", style="dim")
    numbers = [str(i) for i in range(1, len(choices) + 1)]
    while True:
        choice = typer.prompt("Choose a demo", default="1", err=True).strip()
        if choice in numbers:
            return choices[int(choice) - 1][0]
        console.print(f"Enter a number from 1 to {len(choices)}.", style="yellow")


@demo_app.callback()
def demo(
    ctx: typer.Context,
    interactive: Annotated[
        bool,
        typer.Option(
            "--interactive",
            help="Watch Claude Code solve one task with Smart Routing and show usage when it finishes.",
        ),
    ] = False,
    open_browser: Annotated[
        bool | None,
        typer.Option(
            "--open/--no-open",
            help="Open the live report in your browser. On by default for terminal comparisons.",
        ),
    ] = None,
    workspace: Annotated[
        str | None, typer.Option(help="Require this configured UG workspace URL.")
    ] = None,
    profile: Annotated[str | None, typer.Option(help="Require this configured UG profile.")] = None,
    tasks: Annotated[str | None, typer.Option(help="Comma-separated task ids.")] = None,
    all_tasks: Annotated[bool, typer.Option("--all", help="Run all manifest tasks.")] = False,
    codex: Annotated[
        bool,
        typer.Option("--codex", help="Run the comparison with Codex."),
    ] = False,
    model: Annotated[str | None, typer.Option(help="Main model from the demo pool.")] = None,
    max_cost_per_arm: Annotated[
        float,
        typer.Option(min=0.000001, help="Stop an arm once observed usage reaches this USD cap."),
    ] = 5.0,
    concurrency: Annotated[
        int, typer.Option(min=1, max=32, help="Concurrent sessions per arm.")
    ] = 3,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Confirm demo code execution and tiny preflight probes."),
    ] = False,
    skip_missing: Annotated[
        bool,
        typer.Option(
            help="Exclude failed worker probes if the remaining pool still passes validation."
        ),
    ] = False,
    machine: Annotated[
        bool, typer.Option("--json", help="Print machine-readable output to stdout.")
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Show full diagnostics and execution warnings.")
    ] = False,
) -> None:
    from ucode.smart_routing.demo.capabilities import require_demo_harness
    from ucode.smart_routing.demo.configuration import ensure_hosted_sources
    from ucode.smart_routing.demo.content import load_manifest
    from ucode.smart_routing.demo.preflight import WorkspaceGateway, preflight
    from ucode.smart_routing.demo.report import print_results

    if ctx.invoked_subcommand:
        if interactive:
            raise typer.BadParameter(
                "--interactive starts a session and cannot be used with a demo subcommand."
            )
        return
    supplied = {
        key
        for key in ctx.params
        if ctx.get_parameter_source(key) == _click.core.ParameterSource.COMMANDLINE
    }
    terminal = (interactive or not supplied) and sys.stdin.isatty() and sys.stdout.isatty()
    mode = "live" if interactive else "compare"
    if terminal and not supplied:
        mode = _choose_demo()
    if mode == "live":
        unsupported = supplied - {"interactive", "profile", "workspace", "yes"}
        if unsupported:
            raise typer.BadParameter(
                "The live Claude Code demo accepts only --workspace, --profile and --yes with --interactive."
            )
        if not terminal:
            raise typer.BadParameter("--interactive needs an interactive terminal.")
    if open_browser is None:
        open_browser = sys.stdin.isatty() and not machine
    try:
        harness = "codex" if codex else "claude"
        client = WorkspaceGateway()
        _check_target(client, workspace, profile)
        if mode == "live":
            from ucode.smart_routing.demo.interactive import start

            start(ctx, client.state, _console())
            return
        if (
            _begin_workspace(
                client,
                (harness,),
                yes=yes,
                machine=machine,
                title="Smart Router demo",
                demo_intro=True,
                verbose=verbose,
            )
            is not None
        ):
            raise typer.Exit(1)
        if not math.isfinite(max_cost_per_arm):
            raise ValueError("--max-cost-per-arm must be finite.")
        from ucode.smart_routing.demo.runner import DemoRunner, prepare_run_projects

        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        directory = demo_root() / run_id
        # Validate content before sending inference requests.
        source = _open_source(directory / "repo", announce=verbose)
        manifest = load_manifest(source.root)
        selected = manifest.select(tasks, all_tasks=all_tasks)
        if not manifest.controlled_delegation:
            require_demo_harness(harness)
        if not machine:
            from ucode.smart_routing.demo.presentation import print_demo_plan

            print_demo_plan(
                _console(),
                selected,
                (model or manifest.main_models[harness])
                if manifest.controlled_delegation
                else None,
                max_cost_per_arm,
                open_browser=open_browser,
            )
        if verbose:
            typer.echo(
                "Coding agents and external verifiers run with your permissions, without a sandbox. Preflight probes are separately billable; in-flight usage may exceed the observed cap.",
                err=True,
            )
        if not yes and (machine or not sys.stdin.isatty()):
            raise ValueError(
                "Noninteractive demos require --yes after reviewing the execution/cost notice."
            )
        if not yes and not typer.confirm(
            "Check model access and start both runs?", default=False, err=True
        ):
            raise typer.Exit(0)
        workdirs = prepare_run_projects(directory, source, manifest, selected)
        client.workdirs = workdirs
        changes = (
            []
            if manifest.controlled_delegation
            else ensure_hosted_sources(
                client,
                (harness,),
                model=model,
                interactive=sys.stdin.isatty() and not yes and not machine,
                confirm=lambda question: typer.confirm(question, default=False, err=True),
                reconfigure=client.reconfigure,
            )
        )
        if not machine:
            _console().print("  Finding models and checking prices…", style="dim")
        checks = preflight(
            manifest,
            client,
            harnesses=(harness,),
            model=model,
            skip_missing=skip_missing,
            yes=yes,
            confirm_probes=None if machine else _confirm_probes,
            announce=_diagnostic_notices(verbose, machine),
            show_progress=not machine,
        )
        checks.configuration_changes = changes
        if not machine:
            _show_preflight(checks, verbose=verbose, title="Smart Router demo", started=True)
        if checks.blocked:
            if machine:
                typer.echo(json.dumps({"preflight": checks.document()}))
            raise typer.Exit(1)
        report = DemoRunner(
            directory,
            source,
            manifest,
            selected,
            checks,
            harness=harness,
            gateway=client,
            open_browser=open_browser,
            model=model,
            concurrency=concurrency,
            max_cost_per_arm=max_cost_per_arm,
            machine=machine,
        ).run()
        if machine:
            typer.echo(json.dumps(report, indent=2))
            typer.echo(f"Saved: {directory / 'report.json'}", err=True)
        else:
            print_results(report, Console())
            typer.echo(
                f"  Report   {directory / ('report.html' if (directory / 'report.html').is_file() else 'report.md')}"
            )
            typer.echo(f"  Replay   ug smart-router demo report {run_id} --open")

        if any(row["status"] == "interrupted" for row in report["sessions"]):
            raise typer.Exit(130)
        if not report["comparison_valid"] or any(not row["passed"] for row in report["sessions"]):
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)


@demo_app.command("preflight")
def preflight_command(
    workspace: Annotated[
        str | None, typer.Option(help="Require this configured UG workspace URL.")
    ] = None,
    profile: Annotated[str | None, typer.Option(help="Require this configured UG profile.")] = None,
    codex: Annotated[bool, typer.Option("--codex", help="Check Codex instead of Claude.")] = False,
    model: Annotated[
        str | None, typer.Option(help="Override the main model for the selected agent.")
    ] = None,
    skip_missing: Annotated[
        bool,
        typer.Option(
            help="Exclude failed worker probes if the remaining pool still passes validation."
        ),
    ] = False,
    machine: Annotated[bool, typer.Option("--json")] = False,
    verbose: Annotated[bool, typer.Option("--verbose")] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            help="Approve more than 25 billable probes; never authorizes configuration changes.",
        ),
    ] = False,
) -> None:
    """Check the selected demo pool with tiny billable model probes."""
    from ucode.smart_routing.demo.content import load_manifest
    from ucode.smart_routing.demo.preflight import WorkspaceGateway, preflight

    try:
        client = WorkspaceGateway()
        _check_target(client, workspace, profile)
        if (
            _begin_workspace(
                client,
                ("codex",) if codex else ("claude",),
                yes=yes,
                machine=machine,
                title="Smart Router demo preflight",
            )
            is not None
        ):
            raise typer.Exit(1)
        from ucode.smart_routing.demo.runner import prepare_run_projects

        demo_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="preflight-", dir=demo_root()) as temporary:
            root = Path(temporary)
            source = _open_source(root / "repo", announce=verbose)
            manifest = load_manifest(source.root)
            workdirs = prepare_run_projects(
                root, source, manifest, manifest.select(), check_project=False
            )
            client.workdirs = workdirs
            result = preflight(
                manifest,
                client,
                harnesses=("codex",) if codex else ("claude",),
                model=model,
                skip_missing=skip_missing,
                yes=yes,
                confirm_probes=None if machine else _confirm_probes,
                announce=_diagnostic_notices(verbose, machine),
                show_progress=not machine,
            )
        if machine:
            typer.echo(json.dumps(result.document(), indent=2))
        else:
            _show_preflight(
                result, verbose=verbose, title="Smart Router demo preflight", started=True
            )
        if result.blocked:
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)


@demo_app.command("tasks")
def tasks_command(
    machine: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List the quick and full task sets without contacting the gateway."""
    from dataclasses import asdict

    from ucode.smart_routing.demo.content import load_manifest

    try:
        with tempfile.TemporaryDirectory(prefix="ug-demo-tasks-") as temporary:
            source = _open_source(Path(temporary) / "repo", announce=False)
            manifest = load_manifest(source.root)
            rows = [
                asdict(task) | {"default": task.id in manifest.default_tasks}
                for task in manifest.tasks
            ]
        if machine:
            typer.echo(json.dumps(rows, indent=2))
        else:
            table = Table(
                title=manifest.name.title() + " · Smart Routing", box=box.SIMPLE, expand=True
            )
            table.add_column("ID", style="bold cyan", no_wrap=True)
            table.add_column("Task", ratio=1)
            table.add_column("Size", justify="center")
            table.add_column("Kind")
            table.add_column("Quick", justify="center")
            for row in rows:
                table.add_row(
                    str(row["id"]).partition("-")[0],
                    Text(str(row["title"])),
                    str(row["size"]),
                    str(row["kind"]),
                    Text("✓", style="green") if row["default"] else "",
                )
            Console().print(table)
            Console().print(
                Text(
                    "  Choose tickets with --tasks t1,t3  ·  Run the full set with --all",
                    style="dim",
                )
            )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)


@demo_app.command("report")
def report_command(
    open_browser: Annotated[
        bool, typer.Option("--open", help="Open the saved HTML summary.")
    ] = False,
    run_id: Annotated[
        str | None, typer.Argument(help="Run id; defaults to the latest run.")
    ] = None,
    machine: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Reprint a saved comparison without launching agents or authenticating."""
    from ucode.smart_routing.demo.report import open_view, print_results, report_html, write_view

    try:
        directory = _run_directory(run_id)
        if not (directory / "report.json").is_file():
            if (
                json.loads((directory / "run.json").read_text(encoding="utf-8")).get("status")
                == "failed"
            ):
                raise ValueError("Demo failed before a report was available. Check the run logs.")
            raise ValueError("This run has no final report yet; use demo watch.")
        document = json.loads((directory / "report.json").read_text(encoding="utf-8"))
        if open_browser:
            path = directory / "report.html"
            write_view(path, report_html(document))
            open_view(path)
        if machine:
            typer.echo(json.dumps(document, indent=2))
        else:
            print_results(document, Console())

    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)


@demo_app.command("watch")
def watch_command(
    run_id: Annotated[
        str | None, typer.Argument(help="Run id; defaults to the latest run.")
    ] = None,
    arm: Annotated[str | None, typer.Option(help="Filter arm: on or off.")] = None,
    task: Annotated[str | None, typer.Option(help="Filter task id.")] = None,
) -> None:
    """Tail one session as a readable transcript, including recorded routing reasons."""
    from ucode.smart_routing.demo.accounting import event_from_line, transcript_lines
    from ucode.smart_routing.demo.content import SAFE_ID

    try:
        if arm not in (None, "on", "off") or task is not None and not SAFE_ID.fullmatch(task):
            raise ValueError("Use --arm on|off and a manifest task id.")
        directory = _run_directory(run_id)
        run_info = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        if task:
            task = next((v for v in run_info["tasks"] if v.partition("-")[0] == task), task)
        if task and task not in run_info["tasks"]:
            raise ValueError(f"Unknown task: {task}")
        candidates = [
            directory / "arms" / selected_arm / selected_task
            for selected_arm in ([arm] if arm else ["on", "off"])
            for selected_task in ([task] if task else run_info["tasks"])
        ]
        session = next(
            (
                p
                for p in candidates
                if (p / "stream.jsonl").is_file() and not (p / "session.json").is_file()
            ),
            candidates[0],
        )
        typer.echo(f"Watching {directory.name}/{session.parent.name}/{session.name}")
        offsets = {"routing.jsonl": 0, "stream.jsonl": 0}
        pending = dict.fromkeys(offsets, "")
        while True:
            for name in offsets:
                path = session / name
                if not path.is_file():
                    continue
                with path.open(encoding="utf-8") as handle:
                    handle.seek(offsets[name])
                    text = pending[name] + handle.read()
                    offsets[name] = handle.tell()
                lines = text.split("\n")
                pending[name] = lines.pop()
                for line in lines:
                    event = event_from_line(line)
                    if name == "routing.jsonl":
                        rendered = (
                            f"Routing → {event['selected_model']}: {event.get('rationale', '')}"
                            if event.get("type") == "decision"
                            else None
                        )
                        if rendered:
                            typer.echo(rendered)
                    else:
                        for rendered in transcript_lines(event):
                            typer.echo(rendered)
            if (session / "session.json").is_file() or (directory / "report.json").is_file():
                break
            if (
                json.loads((directory / "run.json").read_text(encoding="utf-8")).get("status")
                == "failed"
            ):
                raise RuntimeError("Demo stopped after a session failed. Check the run logs.")
            time.sleep(0.2)
    except KeyboardInterrupt:
        return
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc)


@app.command("doctor")
def doctor_command(
    codex: Annotated[
        bool, typer.Option("--codex", help="Check Codex instead of Claude Code.")
    ] = False,
    all_harnesses: Annotated[bool, typer.Option(help="Check Claude Code and Codex.")] = False,
    machine: Annotated[bool, typer.Option("--json")] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", help="Show the full diagnostic table and notes.")
    ] = False,
    workspace: Annotated[
        str | None, typer.Option(help="Require this installed workspace URL.")
    ] = None,
    profile: Annotated[str | None, typer.Option(help="Require this installed profile.")] = None,
    yes: Annotated[bool, typer.Option("--yes", help="Skip workspace confirmation.")] = False,
) -> None:
    """Validate the installed agent's model list. No inference or pricing calls."""
    from ucode.smart_routing.demo.preflight import WorkspaceGateway

    try:
        if codex and all_harnesses:
            raise ValueError("Use --codex or --all-harnesses, not both.")
        harnesses = ("claude", "codex") if all_harnesses else ("codex",) if codex else ("claude",)
        client = WorkspaceGateway()
        _check_target(client, workspace, profile)
        if (
            _begin_workspace(
                client, harnesses, yes=yes, machine=machine, title="Smart Router doctor"
            )
            is not None
        ):
            raise typer.Exit(1)
        from ucode.smart_routing.demo.doctor import diagnose, show_diagnosis

        report = diagnose(client, harnesses)
        if machine:
            typer.echo(json.dumps(report, indent=2))
        else:
            show_diagnosis(report, _console(), verbose)
        if report["blocked"]:
            raise typer.Exit(1)
    except typer.Exit:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)
