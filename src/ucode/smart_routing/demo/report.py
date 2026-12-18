"""Local presentation of measured usage. Never embed session streams or workspace details."""

from __future__ import annotations

import re
import webbrowser
from collections.abc import Mapping
from html import escape
from pathlib import Path

from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text


def label(model: str) -> str:
    model = re.sub(r"(\d+)-(\d+)(?=-|$)", r"\1.\2", model)
    name = model.removeprefix("system.ai.").removeprefix("claude-")
    family, _, rest = name.partition("-")
    if family in {"opus", "sonnet", "haiku", "glm", "gpt", "gemini", "kimi", "grok"}:
        prefix = {"gpt": "GPT-", "glm": "GLM "}.get(family, family.title() + " ")
        return prefix + rest.replace("-", " ").title()
    return name


def family(model: str) -> str:
    return model.removeprefix("system.ai.").partition("-")[0]


def outside_main(pairs: list[tuple[dict, dict]]) -> int:
    return sum(
        bool(b.get("worker")) and family(b["worker"]) != family(a.get("main_model", ""))
        for a, b in pairs
    )


def dollars(value: float | None) -> str:
    return "—" if value is None else f"${value:.3f}"


def change(delta: float | None, pct: float | None) -> str:
    if delta is None:
        return "Incomplete comparison"
    if not delta:
        return "Same cost"
    value = f"{abs(pct):.1f}%" if pct is not None else dollars(abs(delta))
    return value + (" lower cost" if delta < 0 else " higher cost")


def paired(sessions: list[dict]) -> list[tuple[dict, dict]]:
    by_task = {row["task"]: row for row in sessions if row["arm"] == "on"}
    return [(r, by_task[r["task"]]) for r in sessions if r["arm"] == "off" and r["task"] in by_task]


def checks(row: dict) -> str:
    values = row.get("verification", {}).get("checks", [])
    return f"{sum(c['ok'] for c in values)}/{len(values)}"


def outcome(r: dict) -> str:
    if r.get("passed"):
        return "Passed"
    if r.get("status") == "completed":
        return "Failed checks"
    return r.get("status", "queued").replace("_", " ").title()


def title_of(row: dict) -> str:
    return (
        row.get("title")
        or row["task"].partition("-")[2].replace("-", " ").capitalize()
        or row["task"]
    )


def result_line(report: dict) -> str:
    a, b = report["arms"]["off"], report["arms"]["on"]
    if not report["comparison_valid"]:
        return "No savings claim · see incomplete checks below"
    if a["tasks_passed"] != a["tasks_total"] or b["tasks_passed"] != b["tasks_total"]:
        return f"Tasks passed · {a['tasks_passed']}/{a['tasks_total']} off · {b['tasks_passed']}/{b['tasks_total']} on"
    if any(s.get("worker") for s in report["sessions"]) and all(
        s.get("worker") == s.get("main_model") for s in report["sessions"]
    ):
        return "Same worker models · costs can vary between runs"
    if b["tasks_total"] == 1:
        return f"Both passed the task and all {b['tests_passed']} checks"
    return (
        f"Both passed all {b['tasks_total']} tasks and {b['tests_passed']} checks"
        if a["tests_passed"] == b["tests_passed"]
        else "Both passed all tasks"
    )


def print_results(report: dict, console: Console) -> None:
    delta, pct = report["delta_usd"], report["delta_pct"]
    good = delta is not None and delta <= 0 and all(r.get("passed") for r in report["sessions"])
    headline = change(delta, pct)
    console.print()
    console.print(
        Text(
            "  " + headline + ("  ·  " + dollars(abs(delta)) + " difference" if delta else ""),
            style="bold " + ("bright_cyan" if good else "yellow"),
        )
    )
    console.print(Text("  " + result_line(report)))
    pairs = paired(report["sessions"])
    if pairs and pairs[0][0].get("main_model"):
        main = label(pairs[0][0]["main_model"])
        console.print(
            Text(
                f"  Off + both reviews · {main}    Other families · {outside_main(pairs)}/{len(pairs)} tasks",
                style="dim",
            )
        )
    table = Table(box=box.SIMPLE, expand=True, padding=(0, 1))
    for col in ("", "Routing OFF", "Routing ON"):
        table.add_column(
            col, justify="right" if col else "left", style="cyan" if col.endswith("ON") else ""
        )
    arms = [report["arms"][k] for k in ("off", "on")]
    table.add_row("Verification", *(f"{a['tests_passed']}/{a['tests_total']}" for a in arms))
    table.add_row("Elapsed", *(f"{a['elapsed_seconds']:.1f}s" for a in arms))
    table.add_row("Tokens", *(f"{a['tokens']:,}" for a in arms))
    table.add_row(
        "Inference USD", *(dollars(a["cost_usd"]) for a in arms), style="bold", end_section=True
    )
    console.print(table)
    tasks = Table(box=box.SIMPLE, expand=True, padding=(0, 1))
    tasks.add_column("Task", ratio=3)
    tasks.add_column("Router pick", style="bold bright_cyan", ratio=2)
    for col in ("Off", "On", "Change"):
        tasks.add_column(col, justify="right", no_wrap=True)
    for a, b in pairs:
        x, y = (r["accounting"]["cost_usd"] for r in (a, b))
        diff = f"{100 * (y - x) / x:+.1f}%" if delta is not None and x and y is not None else "—"
        tasks.add_row(
            Text(title_of(a)),
            Text(label(b.get("worker", "")) or "—"),
            *(
                Text(
                    ("✓ " if r["passed"] else "✗ ") + dollars(r["accounting"]["cost_usd"]),
                    style="" if r["passed"] else "yellow",
                )
                for r in (a, b)
            ),
            Text(diff, style="yellow" if diff.startswith("+") or not b["passed"] else "cyan"),
        )
    console.print(tasks)
    for msg in report["invalid_reasons"][:4]:
        console.print(Text(msg, style="yellow"))
    for row in report["sessions"]:
        if not row.get("passed"):
            for check in row.get("verification", {}).get("checks", []):
                if not check.get("ok"):
                    console.print(
                        Text(
                            f"{row['arm']} · {row['task']} · {check['name']} failed", style="yellow"
                        )
                    )
    console.print(
        Text(
            "  Estimated from observed token usage and Gateway rates · excludes probes", style="dim"
        )
    )


def open_view(path: Path) -> None:
    try:
        webbrowser.open(path.resolve().as_uri(), new=2)
    except (OSError, webbrowser.Error):
        pass


def _page(status: str, body: str, live: bool) -> str:
    template = Path(__file__).with_name("report.html").read_text(encoding="utf-8")
    return (
        template.replace(
            "<!--refresh-->", '<meta http-equiv="refresh" content="2">' if live else ""
        )
        .replace("<!--status-->", '<div class="tag">' + status + "</div>")
        .replace("<!--body-->", body)
    )


def failed_html() -> str:
    return _page("Failed", "<h1>Demo stopped</h1><p>Check the terminal for details.</p>", False)


def report_html(report: dict, *, live: bool = False) -> str:
    off, on = [report["arms"][a] for a in ("off", "on")]
    delta, pct = report.get("delta_usd"), report.get("delta_pct")
    ready = all(s.get("passed") for s in report["sessions"])
    color = "good" if delta is not None and delta <= 0 and ready else "bad"
    agent = "Claude Code" if report["harness"] == "claude" else "Codex"
    pairs = paired(report["sessions"])
    total = len(pairs)
    finished = sum(r.get("status") == "completed" for r in report["sessions"])
    main = escape(label(pairs[0][0].get("main_model", ""))) if pairs else ""
    if live:
        headline = f'{finished} of {2 * total} <strong class="good">done</strong>'
        subtitle = "Running paired tasks · costs update as usage arrives"
    else:
        headline = change(delta, pct)
        if delta is not None:
            head, _, tail = headline.partition(" ")
            headline = f'<strong class="{color}">{head}</strong> {tail}'
        subtitle = escape(result_line(report))
    content = report.get("content", {})
    project = escape(content.get("name") or "Demo")
    controlled = content.get("controlled_delegation", False)
    body = f'<section class="top"><div class="hero"><em>{agent} &nbsp; / &nbsp; {project}</em><h1>{headline}</h1><p>{subtitle}</p>'
    if delta is not None:
        body += f'<p class="sub">{dollars(abs(delta))} difference in estimated inference cost</p>'
    body += '</div><div class="compare">'
    maxcost = max(off["known_cost_usd"], on["known_cost_usd"], 0.000001)
    for a, name, style in [(off, "Routing off", ""), (on, "Smart Routing", "active")]:
        cost = a["known_cost_usd"]
        partial = "" if live or a["cost_usd"] is not None else "partial · "
        body += f'<div class="{style}"><div class="rail">{name}<b>{partial}{dollars(cost)}</b></div><div class="track"><div class="fill" style="width:{100 * cost / maxcost:.2f}%"></div></div><small>{a["tokens"]:,} tokens · {a["elapsed_seconds"]:.0f}s</small></div>'
    body += '</div></section><section class="stats">'
    counts = sum(b.get("worker") != a.get("worker") and bool(b.get("worker")) for a, b in pairs)
    stats = (
        [
            ("Main model", main, "Off worker + both reviews"),
            ("Different worker", f"{counts} of {total} tasks", "Selected by the router"),
            (
                "Other model families",
                f"{outside_main(pairs)} of {total} tasks",
                "Outside the main model family",
            ),
        ]
        if controlled
        else [
            ("Tasks", str(total), "Paired comparisons"),
            ("Routing off", f"{off['tests_passed']}/{off['tests_total']}", "Checks passed"),
            ("Routing on", f"{on['tests_passed']}/{on['tests_total']}", "Checks passed"),
        ]
    )
    for k, v, note in stats:
        body += f'<div class="stat"><small>{k}</small><b>{v}</b><small>{note}</small></div>'
    body += (
        '</section><h2>Task comparison</h2><div class="row labels"><span>Ticket</span><span>Router pick</span><span>Off</span><span>On</span><span>'
        + ("On tokens" if live else "Change")
        + "</span><span></span></div>"
    )
    for a, b in pairs:
        x, y = [r["accounting"]["cost_usd"] for r in (a, b)]
        diff = y - x if x is not None and y is not None and delta is not None else None
        title = escape(title_of(a))
        choice = escape(label(b.get("worker", "")) or ("Pending" if live else "—"))
        desc = escape(str(b.get("routing", {}).get("rationale") or ""))
        k = escape(a["task"].split("-")[0][1:].zfill(2))
        diff_label = (
            f"{b['accounting']['tokens']:,}"
            if live
            else "—"
            if diff is None
            else f"{100 * diff / x:+.1f}%"
            if x
            else dollars(diff)
        )
        impact = (
            "good" if diff is not None and diff <= 0 and b.get("passed") else "bad" if diff else ""
        )
        body += f'<details><summary class="row"><span><i>{k}</i><b>{title}</b></span><span class="model">{choice}</span>'
        for r in (a, b):
            result = escape(outcome(r))
            if not live and not r.get("passed"):
                result = '<span class="bad">' + result + "</span>"
            body += f"<span>{dollars(r['accounting']['cost_usd'])}<small>{result}</small></span>"
        body += f'<span class="{impact}">{escape(diff_label)}</span><span class="chev">›</span></summary><div class="extra">{desc}<div class="lanes">'
        for r, name in [(a, "Off"), (b, "On")]:
            body += f"<div><strong>{name} · {escape(label(r.get('worker', '')))} · {dollars(r['accounting']['cost_usd'])}</strong>"
            if r.get("worker"):
                body += f"<br><small>{escape(r['worker'])}</small>"
            if not live:
                body += f"<p>{checks(r)} checks · {r['elapsed_seconds']:.1f}s</p>"
                for check in r.get("verification", {}).get("checks", []):
                    if not check["ok"]:
                        body += f'<p class="bad">{escape(check["name"])}</p>'
                for stage, role in zip(r.get("stages", []), ("Worker", "Review"), strict=False):
                    body += f"<small>{role} · {stage['tokens']:,} tokens · {dollars(stage['cost_usd'])}</small><br>"
            body += "</div>"
        body += "</div></div></details>"
    if report.get("invalid_reasons"):
        body += (
            '<div class="extra bad">'
            + "<br>".join(escape(reason) for reason in report["invalid_reasons"])
            + "</div>"
        )
    body += "<footer>Select a ticket for details. "
    if controlled:
        body += "Both sides use the same main model for review. The router chooses a worker for each ticket on the right. "
    body += "Estimates use observed tokens at Gateway rates and exclude access probes. One run measures these tasks only."
    if agent == "Codex":
        body += " Codex usage is attributed to the requested model. A turn in progress can exceed the observed cost limit."
    body += "</footer>"
    return _page(
        "Live · updating"
        if live
        else "Verified"
        if ready and report.get("comparison_valid")
        else "Review results",
        body,
        live,
    )


def live_html(
    rows: Mapping[tuple[str, str], dict], harness: str, main: str, elapsed: float, project: str
) -> str:
    sessions = []
    arms = {}
    for arm in ("off", "on"):
        selected = [v for (a, _), v in rows.items() if a == arm]
        arms[arm] = {
            "known_cost_usd": sum(v["known_cost_usd"] for v in selected),
            "tokens": sum(v["tokens"] for v in selected),
            "elapsed_seconds": elapsed,
        }
    for (a, t), v in rows.items():
        sessions.append(
            {
                "arm": a,
                "task": t,
                "main_model": main,
                "worker": v.get("worker", ""),
                "title": v.get("title", t),
                "status": "reviewing"
                if v.get("phase") == "review" and v["status"] == "running"
                else v["status"],
                "accounting": {"cost_usd": v["known_cost_usd"], "tokens": v["tokens"]},
                "routing": {"rationale": v.get("reason", "")},
            }
        )
    return report_html(
        {
            "sessions": sessions,
            "arms": arms,
            "harness": harness,
            "content": {"name": project, "controlled_delegation": True},
        },
        live=True,
    )


def write_view(path: Path, content: str) -> None:
    from ucode.config_io import write_text_file

    tmp = path.with_suffix(".html.tmp")
    write_text_file(tmp, content)
    tmp.replace(path)
