"""Compact human diagnostics; the JSON document remains the detailed interface."""

from __future__ import annotations

import io
import re

from rich.console import Console
from rich.padding import Padding
from rich.text import Text

from ucode.smart_routing.demo.preflight import PreflightResult
from ucode.smart_routing.pricing import model_key
from ucode.smart_routing.routing import unwrap_anthropic_gateway_model

HARNESS_LABELS = {"claude": "Claude Code", "codex": "Codex"}


def _print(console: Console, text: Text, indent: int = 0) -> None:
    console.print(Padding(text, (0, 0, 0, indent), expand=False), overflow="fold")


def _line(console: Console, state: bool | None | str, text: str | Text, *, indent: int = 4) -> None:
    symbol, style = (
        ("✓", "green")
        if state is True
        else ("✗", "red")
        if state is False
        else ("–", "dim")
        if state == "skipped"
        else ("?", "yellow")
    )
    line = Text()
    line.append(symbol + " ", style=style)
    line.append(text)
    _print(console, line, indent)


def _fix(console: Console, text: str) -> None:
    if text:
        _print(console, Text("Fix: " + text), 8)


def short_model(model: str) -> tuple[str, bool]:
    name = unwrap_anthropic_gateway_model(model, hosted_only=False)
    context = name.lower().endswith("[1m]")
    if context:
        name = name[:-4]
    if name.count(".") >= 2:
        name = name.split(".", 2)[2]
    return name.removeprefix("databricks-"), context


def print_workspace(console: Console, info: dict) -> None:
    url = str(info.get("workspace") or "not configured")
    line = Text("Workspace   " + url + "   ")
    line.append(
        "✓ signed in" if info.get("signed_in") else "✗ not signed in",
        style="green" if info.get("signed_in") else "red",
    )
    _print(console, line, 2)
    resolution = str(info.get("resolution") or "state.json current_workspace")
    _print(
        console,
        Text(
            f"{resolution} · profile {info.get('profile') or 'automatic'} · {info.get('auth_type') or 'unknown auth'}",
            style="dim",
        ),
        14,
    )
    if not info.get("signed_in"):
        if info.get("error"):
            _print(
                console,
                Text(
                    "Credentials are unavailable or expired."
                    if str(info["error"]).startswith("Credentials are unavailable")
                    else str(info["error"])
                ),
                14,
            )
        _fix(console, str(info.get("fix") or "Run `ug claude` once to sign in."))
    console.print()


def print_diagnostics(
    result: PreflightResult,
    console: Console,
    *,
    title: str = "Smart Router doctor",
    header: bool = True,
    workspace: bool = True,
) -> None:
    if header:
        console.print(Text(title, style="bold"))
        console.print()
    if workspace and result.workspace:
        print_workspace(console, result.workspace)
    harnesses = list(
        dict.fromkeys(
            [
                *result.skipped_harnesses,
                *(row["harness"] for row in result.checks if row["harness"] != "both"),
            ]
        )
    )
    auth_blocked = bool(result.workspace and not result.workspace.get("signed_in"))
    issues: set[str] = {"sign-in"} if auth_blocked else set()
    for harness in harnesses:
        _print(console, Text(HARNESS_LABELS.get(harness, harness), style="bold"), 2)
        if auth_blocked:
            _line(console, "skipped", "Model checks skipped until you're signed in")
            console.print()
            continue
        rows = [row for row in result.checks if row["harness"] == harness]
        by_name = {row["check"]: row for row in rows}
        for name, label in (
            ("Models source", "Databricks-hosted models"),
            ("ON routing/hook policy", "Routing allowed by your settings"),
            ("harness", "Harness ready"),
            ("readiness/auth", "Harness/model checks unavailable"),
        ):
            row = by_name.get(name)
            if row is None or name == "harness" and row["ok"] is True:
                continue
            _line(console, row["ok"], label)
            if row["ok"] is not True:
                _print(console, Text(row["detail"]), 8)
                _fix(console, row["hint"])
                if row["blocking"]:
                    issues.add(f"{harness}:{name}")
        recipe = result.recipe_tables.get(harness, {})
        recipe_rows = recipe.get("rows", [])
        offered = [
            row for row in recipe_rows if row["status"] == "recipe uses and your session offers"
        ]
        validation = by_name.get("routes:validate")
        if validation is not None:
            count = re.search(r"\d+", by_name.get("route options", {}).get("detail", ""))
            total = int(count.group()) if count else len(offered)
            text = f'Router "stable" can use {len(offered)} of {total} models'
            if recipe.get("notice"):
                text = 'Router "stable" accepted options; recipe list not returned'
            _line(console, validation["ok"], text)
            if validation["ok"] is not True:
                _print(console, Text(validation["detail"]), 8)
                _fix(console, validation["hint"])
                if validation["blocking"]:
                    issues.add(f"{harness}:router")
        ineligible = {
            model_key(row["model"]): row["model"]
            for row in recipe_rows
            if row["status"] == "ineligible"
        }
        models: dict[str, dict] = {}
        for row in rows:
            kind, separator, model = row["check"].partition(": ")
            if separator and kind in {"priced", "callable", "hosting", "listed"}:
                data = models.setdefault(model_key(model), {"model": model})
                data[kind] = row
        main = model_key(result.main_models.get(harness) or "")
        relevant = (
            {model_key(row["model"]) for row in offered}
            | {model_key(model) for model in result.probe_plan.get(harness, [])}
            | {main}
        )
        relevant |= {
            key
            for key, data in models.items()
            if any(
                row["ok"] is not True and row["blocking"]
                for name, row in data.items()
                if name != "model"
            )
        }
        for key, data in models.items():
            if key not in relevant or key in ineligible:
                continue
            model, context = short_model(data["model"])
            bad = [
                (name, row)
                for name, row in data.items()
                if name != "model" and row["ok"] is not True
            ]
            blocking = any(row["blocking"] for _, row in bad)
            price, responds = data.get("priced", {}).get("ok"), data.get("callable", {}).get("ok")
            if price is False:
                _line(console, False, f"{model} has no price — the demo can't compare its cost")
                _fix(console, "Check gateway USD rates or pass --skip-missing for optional models.")
            else:
                line = Text(model)
                if context:
                    line.append(" 1M", style="dim")
                if key == main:
                    line.append("  main", style="dim")
                line.append(
                    "   ✓ priced" if price is True else "   ? price UNKNOWN",
                    style="green" if price is True else "yellow",
                )
                line.append(
                    "  ✓ responds"
                    if responds is True
                    else "  ✗ does not respond"
                    if responds is False
                    else "  ? UNKNOWN",
                    style="green" if responds is True else "red" if responds is False else "yellow",
                )
                _print(console, line, 8)
                if bad and blocking:
                    _fix(
                        console,
                        "Check model access, or pass --skip-missing to waive UNKNOWN callability.",
                    )
            if blocking:
                issues.add(f"{harness}:model:{key}")
        unknown_other = [
            key
            for key, data in models.items()
            if key not in relevant
            and key not in ineligible
            and data.get("callable", {}).get("ok") is None
        ]
        if unknown_other:
            _line(
                console,
                None,
                f"{len(unknown_other)} additional model{'s' if len(unknown_other) != 1 else ''}: callability UNKNOWN (not probed)",
            )
        if ineligible:
            names = ", ".join(short_model(value)[0] for value in ineligible.values())
            _print(
                console, Text("not in recipe: " + names + " (callability UNKNOWN)", style="dim"), 6
            )
            unknown = [
                key
                for key in ineligible
                if models.get(key, {}).get("callable", {}).get("ok") is None
                and models.get(key, {}).get("callable", {}).get("blocking")
            ]
            if unknown:
                _line(
                    console,
                    None,
                    f"{len(unknown)} offered models have UNKNOWN callability (not probed)",
                )
                _fix(
                    console,
                    "Use --skip-missing to waive UNKNOWN models; they are not marked passed.",
                )
                issues.update(f"{harness}:model:{key}" for key in unknown)
        for row in rows:
            if (
                row["check"] in {"main model", "family defaults", "demo support"}
                and row["ok"] is not True
            ):
                _line(console, False if row["blocking"] else "skipped", row["detail"])
                if row["blocking"]:
                    _fix(console, row["hint"])
                    issues.add(f"{harness}:{row['check']}")
        console.print()
    for row in result.checks:
        if row["harness"] == "both" and row["ok"] is not True:
            _line(console, row["ok"], row["detail"], indent=2)
            _fix(console, row["hint"])
            if row["blocking"]:
                issues.add(row["check"])
    count = sum(map(len, result.probes_executed.values()))
    footer = (
        "May refresh sign-in tokens · details: --verbose"
        if auth_blocked
        else f"{count} tiny billable probe{'s' if count != 1 else ''} · may refresh sign-in tokens · details: --verbose"
    )
    _print(console, Text(footer, style="dim"), 2)
    # This verdict must be the last line, including blocked authentication and quiet exits.
    if result.blocked:
        number = max(len(issues), 1)
        _print(
            console,
            Text(
                f"{number} issue{'s' if number != 1 else ''} block{'s' if number == 1 else ''} the demo",
                style="bold red",
            ),
            2,
        )
    else:
        _print(console, Text("Ready for `ug smart-router demo`", style="bold green"), 2)


def render_diagnostics(
    result: PreflightResult, *, width: int = 80, title: str = "Smart Router doctor"
) -> str:
    output = io.StringIO()
    print_diagnostics(
        result,
        Console(file=output, width=min(width, 80), color_system=None, force_terminal=False),
        title=title,
    )
    return "\n".join(line.rstrip() for line in output.getvalue().splitlines()) + "\n"
