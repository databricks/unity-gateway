"""Measure CI test work independently of setup and evidence transfer."""

import argparse
import json
import math
import os
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path


def junit_has_retries(root: ET.Element) -> bool:
    return (
        root.find(".//testcase/properties/property[@name='ug_retried'][@value='true']") is not None
    )


def main() -> int:
    if sys.argv[1:2] == ["--start"]:
        print(time.monotonic())
        return 0
    if sys.argv[1:2] == ["--finish"]:
        elapsed = time.monotonic() - float(sys.argv[2])
        if elapsed < 0:
            raise ValueError("CI budget clock moved backwards")
        elapsed += float(os.environ.get("BUDGET_RUN_SECONDS", "0"))
        with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as output:
            output.write(f"BUDGET_RUN_SECONDS={elapsed}\n")
        return 0
    parser = argparse.ArgumentParser()
    parser.add_argument("--budgets", type=Path, required=True)
    parser.add_argument("--workflow", required=True)
    parser.add_argument("--job", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--started", type=int, required=True)
    parser.add_argument("--run-started", type=int, required=True)
    parser.add_argument("--ended", type=int, required=True)
    parser.add_argument("--run-seconds", type=float)
    parser.add_argument("--junit", type=Path, action="append", default=[])
    parser.add_argument("--retry-junit", type=Path, help="Retry evidence for wall-clock jobs")
    parser.add_argument("--integration-report", type=Path)
    parser.add_argument("--changed-files", default="")
    args = parser.parse_args()

    budgets = json.loads(args.budgets.read_text(encoding="utf-8"))
    budget = budgets.get(args.workflow, {}).get(args.job, {}).get(args.name)
    if budget is None:
        print(f"::error::No time budget for {args.workflow}/{args.job}/{args.name}")
        return 1
    if args.run_seconds == 0 and not args.junit:
        print("::error::No test-work timing evidence; no JUnit report or measured step completed")
        return 1
    run = args.run_seconds if args.run_seconds is not None else args.ended - args.run_started
    retried = args.retry_junit is not None and junit_has_retries(
        ET.parse(args.retry_junit).getroot()
    )
    for report in args.junit:
        root = ET.parse(report).getroot()
        retried |= junit_has_retries(root)
        durations = [float(suite.attrib["time"]) for suite in root.iter("testsuite")]
        if not durations:
            print(f"::error::No test-work timing evidence: {report} has no test suites")
            return 1
        if any(not math.isfinite(value) or value < 0 for value in durations):
            raise ValueError("Invalid JUnit duration")
        run += sum(durations)
    if args.integration_report:
        report = json.loads(args.integration_report.read_text(encoding="utf-8"))
        post_test_seconds = float(report["post_test_seconds"])
        if not math.isfinite(post_test_seconds) or post_test_seconds < 0:
            raise ValueError("Invalid post-test assertion duration")
        run += post_test_seconds
        print(f"Post-pytest assertions: {post_test_seconds:g}s")
    multiplier = float(os.environ.get("UG_CI_TIME_BUDGET_MULTIPLIER", "1") or "1")
    if not math.isfinite(multiplier) or multiplier <= 0:
        raise ValueError("UG_CI_TIME_BUDGET_MULTIPLIER must be a positive number")
    if multiplier != 1:
        budget = {phase: limit * multiplier for phase, limit in budget.items()}
        print(f"Time budget multiplier: {multiplier:g}x")
    if retried:
        budget["run"] *= 2
        budget["total"] *= 2
        print("Pytest retry recorded: applying 2x run and total budgets")
    times = {"setup": args.run_started - args.started, "run": run, "total": run}
    if args.ended < args.run_started or any(
        not math.isfinite(value) or value < 0 for value in times.values()
    ):
        raise ValueError("CI budget clock moved backwards")
    print(
        ", ".join(f"{phase}: {elapsed:g}s / {budget[phase]}s" for phase, elapsed in times.items())
    )
    print(
        f"Other setup/evidence/runner time: {args.ended - args.run_started - run:g}s (outside test budget)"
    )
    if times["setup"] > budget["setup"]:
        print(
            f"::notice::Setup over budget: {times['setup']:g}s > {budget['setup']}s (not test work)"
        )
    over = [
        f"{phase} {elapsed:g}s > {budget[phase]}s"
        for phase, elapsed in times.items()
        if phase != "setup" and elapsed > budget[phase]
    ]
    if not over:
        return 0
    if args.changed_files:
        print(f"::notice::Over budget after dependency changes: {', '.join(over)}")
        return 0
    print(f"::error::Over budget: {', '.join(over)}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
