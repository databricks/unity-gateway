"""Check the installed launch catalog against the active router without running inference."""

from __future__ import annotations

import subprocess

from rich.console import Console
from rich.text import Text

from ucode.constants import ROUTER_HARNESS_CLAUDE_CODE
from ucode.smart_routing import routing
from ucode.smart_routing.demo.preflight import WorkspaceGateway, eligible_model_keys
from ucode.smart_routing.pricing import model_key


def diagnose(client: WorkspaceGateway, harnesses: tuple[str, ...]) -> dict:
    reports = {}
    for h in harnesses:
        row: dict = {"ready": False, "offered": [], "eligible": [], "alternatives": []}
        reports[h] = row
        try:
            inv = client.inventory(h, None)
            row.update(version=inv.version, offered=inv.route_models)
            if not inv.ready or not inv.route_models:
                row["reason"] = inv.reason or f"Configure {h} with UG and expose models first."
                continue
            if h == "claude":
                ok, reason = client.routing_ready(h)
                if not ok:
                    row["reason"] = reason
                    continue
            payload, error = client.validate(h, inv.route_models)
            eligible = eligible_model_keys(payload, h)
            row["eligible"] = [m for m in inv.route_models if model_key(m) in eligible]
            row["inventory_returned"] = isinstance(payload.get("eligible_route_options"), list)
            row["ready"] = error is None and payload.get("is_supported") is True
            if not row["ready"]:
                metadata = payload.get("metadata")
                row["reason"] = (
                    error
                    or (
                        metadata.get("routing_unsupported_reason")
                        if isinstance(metadata, dict)
                        else None
                    )
                    or "Gateway did not confirm support."
                )
                options = payload.get("available_route_options")
                accepted = {h, ROUTER_HARNESS_CLAUDE_CODE} if h == "claude" else {h}
                offered = {model_key(m) for m in inv.route_models}
                row["alternatives"] = (
                    [
                        o["model"]
                        for o in options
                        if isinstance(o, dict)
                        and o.get("harness") in accepted
                        and isinstance(o.get("model"), str)
                        and model_key(o["model"]) not in offered
                    ]
                    if isinstance(options, list)
                    else []
                )
        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
            row["reason"] = str(exc)
    return {
        "workspace": client.workspace_info,
        "router": routing.configured_router_name(),
        "agents": reports,
        "blocked": any(not x["ready"] for x in reports.values()),
        "billable_probes_planned": 0,
    }


def show_diagnosis(report: dict, console: Console, verbose: bool) -> None:
    for h, row in report["agents"].items():
        ok = row["ready"]
        label = "Claude Code" if h == "claude" else "Codex"
        console.print(
            Text(
                "  "
                + ("✓ " if ok else "✗ ")
                + label
                + " · "
                + ("Routing supported" if ok else "Routing unavailable"),
                style="bold green" if ok else "bold red",
            )
        )
        if row.get("inventory_returned"):
            console.print(
                Text(
                    f"    {len(row['eligible'])} of {len(row['offered'])} configured models eligible · {report['router']}"
                )
            )
        if not ok:
            console.print(Text("    " + row["reason"]))
            if row["alternatives"]:
                console.print(Text("    Other recipe options · " + ", ".join(row["alternatives"])))
        if verbose:
            for m in row["offered"]:
                console.print(Text("    " + ("✓ " if m in row["eligible"] else "· ") + m))
    console.print(
        Text(
            "\n  Eligibility only · No inference calls. Use demo preflight to test access.",
            style="dim",
        )
    )
