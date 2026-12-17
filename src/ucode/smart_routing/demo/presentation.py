"""Live progress and saved comparison reports."""

from __future__ import annotations

import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from rich.console import Console
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text


def make_report(
    run_id: str, harness: str, sessions: list[dict], preflight: dict, content: dict
) -> dict:
    arms: dict[str, Any] = {}
    warnings = [*preflight.get("notes", []), *preflight.get("configuration_changes", [])]
    if preflight.get("request_tagging", {}).get(harness) is False:
        warnings.append(
            f"{harness}: gateway request-tag reconciliation unavailable; no launch-only header channel, so demo request tags were omitted."
        )
    for arm in ("off", "on"):
        rows = [row for row in sessions if row["arm"] == arm]
        accounting = [row["accounting"] for row in rows]
        partial = any(a["partial"] for a in accounting)
        known = sum(a["known_cost_usd"] for a in accounting)
        models: dict[str, dict] = {}
        for a in accounting:
            for model, usage in a["models"].items():
                merged = models.setdefault(model, {"known_cost_usd": 0.0, "tokens": 0})
                merged["known_cost_usd"] += usage["known_cost_usd"]
                merged["tokens"] += sum(usage["tokens"].values())
        for usage in models.values():
            usage["share_of_known_cost_pct"] = 100 * usage["known_cost_usd"] / known if known else 0
        starts = [row["started_at"] for row in rows if row.get("started_at") is not None]
        ends = [row["finished_at"] for row in rows if row.get("finished_at") is not None]
        checks = [check for row in rows for check in row.get("verification", {}).get("checks", [])]
        arms[arm] = {
            "tasks_passed": sum(row.get("passed", False) for row in rows),
            "tasks_total": len(rows),
            "tests_passed": sum(check.get("ok") is True for check in checks),
            "tests_total": len(checks),
            "elapsed_seconds": max(ends) - min(starts) if starts and ends else 0,
            "cost_usd": None if partial else known,
            "known_cost_usd": known,
            "tokens": sum(a["tokens"] for a in accounting),
            "models": models,
            "partial": partial,
            "unpriced": [u for a in accounting for u in a["unpriced"]],
        }
        for row in rows:
            for warning in row["accounting"]["warnings"]:
                warnings.append(f"{arm}/{row['task']}: {warning}")
            if row["status"] != "completed":
                warnings.append(
                    f"{arm}/{row['task']}: {row['status']} {row.get('error', '')}".strip()
                )
            crosscheck = row.get("savings_crosscheck", {})
            if crosscheck.get("matches") is False:
                warnings.append(
                    f"{arm}/{row['task']}: stream cost disagrees with the savings snapshot."
                )
    invalid_reasons = [
        f"ON/{row['task']}: {row.get('routing', {}).get('reason', 'Routing not proven: launch-scoped evidence is missing.')}"
        for row in sessions
        if row["arm"] == "on" and not row.get("routing", {}).get("enabled_proven")
    ]
    not_exercised = [
        row["task"]
        for row in sessions
        if row["arm"] == "on" and row.get("routing", {}).get("state") == "enabled_not_exercised"
    ]
    session_groups = Counter((row["task"], row["arm"]) for row in sessions)
    sessions_complete = (
        bool(sessions)
        and all(row["status"] == "completed" for row in sessions)
        and all(
            session_groups[task, arm] == 1 for task, _ in session_groups for arm in ("off", "on")
        )
    )
    if not sessions_complete:
        invalid_reasons.extend(
            f"{row['arm'].upper()}/{row['task']}: session did not complete ({row['status']})."
            for row in sessions
            if row["status"] != "completed"
        )
        if not sessions or any(
            session_groups[task, arm] != 1 for task, _ in session_groups for arm in ("off", "on")
        ):
            invalid_reasons.append(
                "Both arms must have exactly one completed session for every task."
            )
    routing_valid = all(
        row.get("routing", {}).get("enabled_proven") for row in sessions if row["arm"] == "on"
    ) and bool(sessions)
    accounting_complete = not any(arm["partial"] for arm in arms.values())
    if not accounting_complete:
        invalid_reasons.extend(
            f"{name.upper()}: incomplete or unpriced accounting."
            for name, arm in arms.items()
            if arm["partial"]
        )
    comparison_valid = routing_valid and accounting_complete and sessions_complete
    warnings.extend(invalid_reasons)
    for row in sessions:
        if row["arm"] == "on" and row.get("routing", {}).get("state") in {
            "enabled_no_decisions",
            "enabled_with_runtime_hook",
        }:
            warnings.append(f"ON/{row['task']}: routing enabled; no routing decisions made.")
    off, on = arms["off"]["cost_usd"], arms["on"]["cost_usd"]
    delta = on - off if comparison_valid and on is not None and off is not None else None
    percent = 100 * delta / off if delta is not None and off else None
    return {
        "schema_version": 1,
        "run_id": run_id,
        "harness": harness,
        "content": content,
        "arms": arms,
        "comparison_valid": comparison_valid,
        "routing_valid": routing_valid,
        "sessions_complete": sessions_complete,
        "not_exercised_tasks": not_exercised,
        "accounting_complete": accounting_complete,
        "invalid_reasons": invalid_reasons,
        "delta_usd": delta,
        "delta_pct": percent,
        "delta_convention": "ON minus OFF; positive means Smart Routing cost more.",
        "sessions": sessions,
        "skipped_models": preflight.get("skipped_models", []),
        "warnings": sorted(set(warnings)),
        "preflight": preflight,
    }


def _dollars(arm: dict) -> str:
    cost = arm["cost_usd"]
    return f"${cost:.6f}" if cost is not None else f"partial (known ${arm['known_cost_usd']:.6f})"


def render_report(report: dict) -> str:
    off, on = report["arms"]["off"], report["arms"]["on"]
    lines = [
        f"# Smart Router demo — {report['run_id']} ({report['harness']})",
        "",
        "| Metric | Smart Routing OFF | Smart Routing ON |",
        "| --- | --- | --- |",
        f"| Tasks passed | {off['tasks_passed']}/{off['tasks_total']} | {on['tasks_passed']}/{on['tasks_total']} |",
        f"| Tests passed (verifier checks) | {off['tests_passed']}/{off['tests_total']} | {on['tests_passed']}/{on['tests_total']} |",
        f"| Elapsed (parallel wall seconds) | {off['elapsed_seconds']:.1f} | {on['elapsed_seconds']:.1f} |",
        f"| Tokens captured | {off['tokens']} | {on['tokens']} |",
        f"| Gateway cost (USD) | {_dollars(off)} | {_dollars(on)} |",
        "",
    ]
    delta, percent = report["delta_usd"], report["delta_pct"]
    if not report.get("sessions_complete", True):
        lines.append(
            "Comparison INVALID: both arms must complete every task; no delta or savings claimed."
        )
    elif report.get("not_exercised_tasks"):
        lines.append(
            "routing enabled but not exercised: no subagent spawns; no delta or savings claimed."
        )
    elif not report.get("routing_valid", report.get("comparison_valid", False)):
        lines.append(
            "Comparison INVALID: Smart Routing was not positively proven for every ON session; no delta or savings claimed."
        )
    elif delta is None:
        lines.append(
            "Cost delta unavailable: incomplete or unpriced accounting; no savings claimed."
        )
    else:
        change = "increase" if delta > 0 else ("decrease" if delta < 0 else "change")
        pct = (
            f"{percent:+.2f}%" if percent is not None else "percentage undefined (OFF cost is zero)"
        )
        lines.append(f"ON − OFF: ${delta:+.6f} ({pct}) — {change}.")
    lines += [
        "",
        "## Models used (share of captured, priced cost)",
        "",
        "| Arm | Model | USD | Share |",
        "| --- | --- | --- | --- |",
    ]
    for arm, summary in report["arms"].items():
        for model, usage in sorted(summary["models"].items()):
            lines.append(
                f"| {arm.upper()} | {_cell(model)} | ${usage['known_cost_usd']:.6f} | {usage['share_of_known_cost_pct']:.1f}% |"
            )
    lines += [
        "",
        "## Per-task results",
        "",
        "| Task | Arm | Result | Tests | Seconds | USD |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for row in report["sessions"]:
        checks = row.get("verification", {}).get("checks", [])
        tests = f"{sum(c.get('ok') is True for c in checks)}/{len(checks)}"
        outcome = (
            "pass"
            if row.get("passed")
            else row["status"]
            if row["status"] != "completed"
            else "fail"
        )
        lines.append(
            f"| {_cell(row['task'])} | {row['arm'].upper()} | {_cell(outcome)} | {tests} | {row.get('elapsed_seconds', 0):.1f} | {_dollars(row['accounting'])} |"
        )
    if report["skipped_models"]:
        lines += ["", "Waived model checks: " + ", ".join(map(_cell, report["skipped_models"]))]
    for arm, summary in report["arms"].items():
        for usage in summary["unpriced"]:
            lines.append(
                f"\nUnpriced {arm}: {_cell(usage['model'])} / {_cell(usage['token_class'])}: {usage['tokens']} tokens."
            )
    if report["warnings"]:
        lines += ["", "## Caveats", *[f"- {_cell(value)}" for value in report["warnings"]]]
    lines += [
        "",
        "Demo only. Costs use one gateway endpoint-rate snapshot for both arms; native harness cost is reference-only.",
        "The dollar cap is enforced on observed usage, not a hard gateway budget; in-flight requests may exceed it.",
    ]
    return "\n".join(lines) + "\n"


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").replace("\r", " ")


class Dashboard(AbstractContextManager):
    def __init__(
        self,
        run_id: str,
        tasks: list[str],
        *,
        machine: bool = False,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.run_id = run_id
        self.rows: dict[tuple[str, str], dict[str, Any]] = {
            (arm, task): {"status": "queued", "activity": "", "tokens": 0, "known_cost_usd": 0.0}
            for arm in ("off", "on")
            for task in tasks
        }
        self.lock = threading.Lock()
        self.clock = clock
        self.last_refresh = float("-inf")
        self.console = Console(stderr=True)
        self.live = (
            Live(self._table(), console=self.console, auto_refresh=False)
            if self.console.is_terminal and not machine
            else None
        )

    def __enter__(self) -> Dashboard:
        if self.live:
            self.live.start()
        else:
            print(f"Watch: ug smart-router demo watch {self.run_id} --arm on", file=sys.stderr)
        return self

    def __exit__(self, *args: object) -> None:
        if self.live:
            self.live.update(self._table(), refresh=False)
            self.live.stop()

    def update(self, arm: str, task: str, **values: object) -> None:
        with self.lock:
            values = {
                key: value
                for key, value in values.items()
                if key != "activity" or isinstance(value, str) and bool(value)
            }
            previous = self.rows[arm, task].get("activity")
            self.rows[arm, task].update(values)
            if self.live:
                now = self.clock()
                if now - self.last_refresh >= 0.25:
                    self.last_refresh = now
                    self.live.update(self._table(), refresh=True)
            elif (
                isinstance(values.get("activity"), str)
                and values["activity"]
                and values["activity"] != previous
            ):
                print(
                    f"[{arm.upper()}/{task}] {values.get('status', self.rows[arm, task]['status'])} {values.get('activity', '')}",
                    file=sys.stderr,
                )

    def _table(self) -> Table:
        table = Table.grid(expand=True)
        for _ in ("off", "on"):
            table.add_column(ratio=1)
        columns = []
        for arm in ("off", "on"):
            text = Text()
            cost, tokens = 0.0, 0
            for (row_arm, task), row in self.rows.items():
                if row_arm == arm:
                    text.append(f"{task}: {row['status']}\n{row['activity']}\n")
                    cost += row["known_cost_usd"]
                    tokens += row["tokens"]
            text.append(f"\nCaptured: {tokens:,} tokens · known ${cost:.6f}")
            columns.append(Panel(text, title=f"Smart Routing {arm.upper()}"))
        table.add_row(*columns)
        table.add_row(
            Text(f"ug smart-router demo watch {self.run_id} --arm off"),
            Text(f"ug smart-router demo watch {self.run_id} --arm on"),
        )
        return table
