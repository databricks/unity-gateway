"""Smart Router diagnostics and the separately consented demo comparison."""

from __future__ import annotations

import json
import math
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.table import Table

from ucode.config_io import APP_DIR
from ucode.smart_routing.demo.accounting import event_from_line, transcript_lines
from ucode.smart_routing.demo.capabilities import require_demo_harness
from ucode.smart_routing.demo.configuration import ensure_hosted_sources
from ucode.smart_routing.demo.content import (
    SAFE_ID,
    DemoSource,
    load_manifest,
)
from ucode.smart_routing.demo.preflight import PreflightResult, WorkspaceGateway, preflight
from ucode.smart_routing.demo.presentation import render_report

app = typer.Typer(add_completion=False, no_args_is_help=True)
demo_app = typer.Typer(add_completion=False, invoke_without_command=True, no_args_is_help=False)
app.add_typer(
    demo_app, name="demo", help="Demo only: compare the same project tasks with routing OFF and ON."
)


def demo_root() -> Path:
    return APP_DIR / "smart-router" / "demo"


def _open_source(destination: Path) -> DemoSource:
    source = DemoSource.open(destination)
    if source.development:
        typer.echo(f"Development demo content: {source.root} (not release-pinned).", err=True)
    return source


def _run_directory(run_id: str | None) -> Path:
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


def _show_preflight(result: PreflightResult) -> None:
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


def _confirm_probes(count: int) -> bool:
    if not sys.stdin.isatty():
        return False
    return typer.confirm(
        f"Send {count} billable model probes (above the unconfirmed limit of 25)?",
        default=False,
        err=True,
    )


def _fail(exc: Exception, *, machine: bool = False) -> None:
    if machine:
        typer.echo(json.dumps({"error": str(exc)}))
    else:
        typer.echo(f"Error: {exc}", err=True)
    raise typer.Exit(1) from exc


@demo_app.callback()
def demo(
    ctx: typer.Context,
    tasks: Annotated[str | None, typer.Option(help="Comma-separated task ids.")] = None,
    all_tasks: Annotated[bool, typer.Option("--all", help="Run all manifest tasks.")] = False,
    codex: Annotated[
        bool,
        typer.Option(
            "--codex", help="Reserved; capped headless Codex demos are not supported yet."
        ),
    ] = False,
    model: Annotated[
        str | None, typer.Option(help="Main model; default is the installed harness default.")
    ] = None,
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
        bool, typer.Option(help="Waive missing/unpriced optional route-model checks.")
    ] = False,
    machine: Annotated[
        bool, typer.Option("--json", help="Print machine-readable output to stdout.")
    ] = False,
) -> None:
    if ctx.invoked_subcommand:
        return
    try:
        require_demo_harness("codex" if codex else "claude")
        if not math.isfinite(max_cost_per_arm):
            raise ValueError("--max-cost-per-arm must be finite.")
        from ucode.smart_routing.demo.runner import DemoRunner, prepare_run_projects

        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        directory = demo_root() / run_id
        # Source resolution and content validation happen before any gateway calls.
        source = _open_source(directory / "repo")
        manifest = load_manifest(source.root)
        selected = manifest.select(tasks, all_tasks=all_tasks)
        estimate = 2 * sum(task.estimate_usd for task in selected)
        typer.echo(
            f"Demo only: {len(selected)} tasks × 2 arms; estimated ${estimate:.2f}, observed cap ${max_cost_per_arm:.2f}/arm.\n"
            "Agents and external verifier code run with your user's permissions, without a sandbox.\n"
            "Preflight sends tiny billable model probes (outside the comparison). In-flight usage may exceed the cap.",
            err=True,
        )
        if not yes and (machine or not sys.stdin.isatty()):
            raise ValueError(
                "Noninteractive demos require --yes after reviewing the execution/cost notice."
            )
        if not yes and not typer.confirm(
            "Run this demo and its preflight probes?", default=False, err=True
        ):
            raise typer.Exit(0)
        workdirs = prepare_run_projects(directory, source, manifest, selected)
        harness = "codex" if codex else "claude"
        client = WorkspaceGateway(workdirs=workdirs)
        changes = ensure_hosted_sources(
            client,
            (harness,),
            model=model,
            interactive=sys.stdin.isatty() and not yes and not machine,
            confirm=lambda question: typer.confirm(question, default=False, err=True),
            reconfigure=client.reconfigure,
        )
        checks = preflight(
            manifest,
            client,
            harnesses=(harness,),
            model=model,
            skip_missing=skip_missing,
            yes=yes,
            confirm_probes=None if machine else _confirm_probes,
        )
        checks.configuration_changes = changes
        _show_preflight(checks)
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
            model=model,
            concurrency=concurrency,
            max_cost_per_arm=max_cost_per_arm,
            machine=machine,
        ).run()
        typer.echo(json.dumps(report, indent=2) if machine else render_report(report))
        typer.echo(f"Saved: {directory / 'report.json'}", err=True)
        if any(row["status"] == "interrupted" for row in report["sessions"]):
            raise typer.Exit(130)
        if any(not row["passed"] for row in report["sessions"]):
            raise typer.Exit(1)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)


@demo_app.command("preflight")
def preflight_command(
    model: Annotated[
        str | None, typer.Option(help="Override the main model for both harness checks.")
    ] = None,
    skip_missing: Annotated[bool, typer.Option()] = False,
    machine: Annotated[bool, typer.Option("--json")] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            help="Approve more than 25 billable probes; never authorizes configuration changes.",
        ),
    ] = False,
) -> None:
    """Check both harnesses; tiny billable probes, no coding sessions."""
    try:
        from ucode.smart_routing.demo.runner import prepare_run_projects

        demo_root().mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="preflight-", dir=demo_root()) as temporary:
            root = Path(temporary)
            source = _open_source(root / "repo")
            manifest = load_manifest(source.root)
            workdirs = prepare_run_projects(
                root, source, manifest, manifest.select(), check_project=False
            )
            result = preflight(
                manifest,
                WorkspaceGateway(workdirs=workdirs),
                model=model,
                skip_missing=skip_missing,
                yes=yes,
                confirm_probes=None if machine else _confirm_probes,
            )
        if machine:
            typer.echo(json.dumps(result.document(), indent=2))
        else:
            _show_preflight(result)
        if result.blocked:
            raise typer.Exit(1)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)


@demo_app.command("tasks")
def tasks_command(
    machine: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List task descriptions and estimates without contacting the gateway."""
    from dataclasses import asdict

    try:
        with tempfile.TemporaryDirectory(prefix="ug-demo-tasks-") as temporary:
            source = _open_source(Path(temporary) / "repo")
            manifest = load_manifest(source.root)
            rows = [
                asdict(task) | {"default": task.id in manifest.default_tasks}
                for task in manifest.tasks
            ]
        if machine:
            typer.echo(json.dumps(rows, indent=2))
        else:
            table = Table(title=manifest.name)
            for column in ("Task", "Title", "Size", "Kind", "Estimate / arm", "Default"):
                table.add_column(column)
            for row in rows:
                table.add_row(
                    str(row["id"]),
                    str(row["title"]),
                    str(row["size"]),
                    str(row["kind"]),
                    f"${row['estimate_usd']:.2f}",
                    "yes" if row["default"] else "",
                )
            Console().print(table)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)


@demo_app.command("report")
def report_command(
    run_id: Annotated[
        str | None, typer.Argument(help="Run id; defaults to the latest run.")
    ] = None,
    machine: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Reprint a saved comparison without launching agents or authenticating."""
    try:
        directory = _run_directory(run_id)
        if not (directory / "report.json").is_file():
            raise ValueError("This run has no final report yet; use demo watch.")
        document = json.loads((directory / "report.json").read_text(encoding="utf-8"))
        typer.echo(json.dumps(document, indent=2) if machine else render_report(document))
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
    try:
        if arm not in (None, "on", "off") or task is not None and not SAFE_ID.fullmatch(task):
            raise ValueError("Use --arm on|off and a manifest task id.")
        directory = _run_directory(run_id)
        run_info = json.loads((directory / "run.json").read_text(encoding="utf-8"))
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
        offsets = {"stream.jsonl": 0, "routing.jsonl": 0}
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
    skip_missing: Annotated[
        bool, typer.Option(help="Waive UNKNOWN model callability without claiming it passed.")
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes", help="Approve the displayed plan when it exceeds 25 billable probes."
        ),
    ] = False,
) -> None:
    """Read-only recipe/model readiness checks, including tiny billable inference probes."""
    try:
        if codex and all_harnesses:
            raise ValueError("Use --codex or --all-harnesses, not both.")
        typer.echo(
            "Smart Router doctor: read-only checks with tiny billable model probes; no configuration changes.",
            err=True,
        )
        harnesses = ("claude", "codex") if all_harnesses else ("codex",) if codex else ("claude",)
        result = preflight(
            None,
            WorkspaceGateway(),
            harnesses=harnesses,
            skip_missing=skip_missing,
            yes=yes,
            confirm_probes=None if machine else _confirm_probes,
        )
        if machine:
            typer.echo(json.dumps(result.document(), indent=2))
        else:
            _show_preflight(result)
        if result.blocked:
            raise typer.Exit(1)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        _fail(exc, machine=machine)
