#!/usr/bin/env python3
"""Scan opted-in PRs (label `babysit`) and plan the next pr-babysitter action for each.

Subcommands: `scan` (plan; `--apply` executes the cheap actions only), `mark`, `guard`,
`escalate`, `lock`. Read-only unless `--apply` or a write subcommand is used. Fixes that need
code changes are performed by the agent running the cycle; see SKILL.md and fixer.md.

All state lives on GitHub. Per PR, one comment by the babysitter holds a hidden JSON event log
(`<!-- pr-babysitter:state {...} -->`) that is edited in place. Counters are derived from
events since the latest removal of the `babysit:needs-human` label, so a human unblocking a PR
resets its caps.

The decision logic (`decide`, `classify_failure`, `extract_state`, `fixer_may_push`, ...) is pure
and unit-tested; everything that talks to `gh` lives in the I/O section at the bottom.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

DEFAULT_REPO = "databricks/unity-gateway"
SUMMARY_ISSUE_TITLE = "PR babysitter daily summary"

BOT_LOGIN = "github-actions"
REQUIRED_CHECKS = ("test", "e2e")
# The workflow that reports REQUIRED_CHECKS. They are aggregator jobs that GitHub creates only
# once every job they need has finished, often 15-30 minutes into the run.
CI_WORKFLOW = "CI"
FORK_INTEGRATION_CONTEXT = "Fork integration"

LABEL_OPT_IN = "babysit"
TRUSTED_ASSOCIATIONS = ("MEMBER", "OWNER")
LABEL_NEEDS_HUMAN = "babysit:needs-human"
LABEL_READY = "ready-to-approve"
LABEL_FACTORY_APPROVAL = "ci-factory-approval"

STATE_MARKER = "pr-babysitter:state"
STATE_RE = re.compile(r"<!--\s*pr-babysitter:state\s+(\{.*?\})\s*-->", re.DOTALL)
MAX_EVENTS = 200


@dataclass(frozen=True)
class Caps:
    review_fix_rounds: int = 6  # per PR; one round can raise many threads
    flaky_reruns_per_sha: int = 2  # infra failures
    other_reruns_per_sha: int = 1  # non-infra failures get one cheap second chance
    ci_fix_attempts: int = 2  # per PR
    conflict_fix_attempts: int = 2  # per PR
    review_requests_per_sha: int = 3  # `/ug-review` posts on one head
    integration_requests_per_sha: int = 2  # `/integration-test` posts on one head
    max_fixes_per_cycle: int = 3
    branch_updates_per_day: int = 2  # `update-branch` merges of main per PR in 24 hours
    request_pending: timedelta = timedelta(minutes=45)  # ug-review 30 min; fork integration 11-24
    label_lag: timedelta = timedelta(minutes=10)  # bot review -> label
    settle: timedelta = timedelta(minutes=5)  # head must be quiet before /integration-test
    missing_checks: timedelta = timedelta(minutes=30)  # CI never started on the head
    ci_report_deadline: timedelta = timedelta(hours=3)  # CI started, required checks never reported
    mergeable_unknown: timedelta = timedelta(minutes=30)  # GitHub still computing mergeability
    integration_stuck: timedelta = timedelta(hours=2)  # Fork integration pending (runs ~20 min)


DEFAULT_CAPS = Caps()


# --------------------------------------------------------------------------------------------
# Pure logic
# --------------------------------------------------------------------------------------------


def _ts(value: str | None) -> datetime:
    if not value:
        return datetime.min.replace(tzinfo=UTC)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class StateError(Exception):
    """A state comment exists but cannot be parsed (for example, it was edited by hand)."""


def extract_state(comments: list[dict], trusted: set[str] | frozenset[str]) -> dict | None:
    """Find the babysitter's state comment; returns {id, events} or None."""
    for item in comments:
        if item.get("author") not in trusted:
            continue
        match = STATE_RE.search(item.get("body") or "")
        if match:
            try:
                raw = json.loads(match.group(1)).get("events", [])
                events = [{**e, "at": _ts(e["at"]), "kind": e["kind"]} for e in raw]
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                raise StateError(f"malformed state comment {item.get('id')}: {error}") from error
            return {"id": item.get("id"), "events": sorted(events, key=lambda e: e["at"])}
    return None


def render_state(events: list[dict]) -> str:
    kept = [
        {**e, "at": e["at"].isoformat() if isinstance(e["at"], datetime) else e["at"]}
        for e in events
    ]
    payload = json.dumps({"events": kept[-MAX_EVENTS:]}, separators=(",", ":"))
    return (
        "PR babysitter state (maintained by automation; edited in place, safe to ignore).\n"
        f"<!-- pr-babysitter:state {payload} -->"
    )


def make_event(kind: str, now: datetime, **attrs: str) -> dict:
    return {"kind": kind, "at": now, **{k: v for k, v in attrs.items() if v}}


def fixer_may_push(start_sha: str, remote_head_sha: str) -> bool:
    """Author wins: a fixer may push only if the PR head is still the commit it started from."""
    return bool(start_sha) and start_sha == remote_head_sha


_INFRA_PATTERNS = re.compile(
    r"(The runner has received a shutdown signal|"
    r"The hosted runner .* lost communication|runner .* lost communication|"
    r"lost communication with the server|"
    r"GitHub Actions had an internal error|An internal error occurred|"
    r"Set up job.*failed|Unable to (download|find) (action|tool)|"
    r"Failed to (download|install) (uv|python|setup-uv)|setup-uv.*(failed|error)|"
    r"error: Failed to (fetch|download) .*(pypi|files\.pythonhosted|uv)|"
    r"Failed to download (package|archive|artifact))",
    re.IGNORECASE,
)


def classify_failure(log_text: str, conclusion: str | None = None) -> str:
    """Return "infra" only for runner/setup failures, else "other".

    Network and server errors inside a test run are deliberately not infra: they may be real.
    """
    if conclusion == "STARTUP_FAILURE":
        return "infra"
    return "infra" if _INFRA_PATTERNS.search(log_text or "") else "other"


def main_failing_from_history(commits: list[dict]) -> set[str]:
    """Check names whose newest completed run on main (newest commit first) failed."""
    verdict: dict[str, str] = {}
    for commit in commits:
        latest: dict[str, tuple[datetime, str]] = {}
        for ctx in commit["checks"]:
            if ctx["status"] != "COMPLETED":
                continue
            started = _ts(ctx.get("startedAt"))
            if ctx["name"] not in latest or started >= latest[ctx["name"]][0]:
                latest[ctx["name"]] = (started, _check_state(ctx))
        for name, (_, state) in latest.items():
            verdict.setdefault(name, state)
    return {name for name, state in verdict.items() if state == "failure"}


def _entry(pr: dict, action: str, reason: str, **extra: object) -> dict:
    return {
        "number": pr["number"],
        "url": pr["url"],
        "author": pr["author"],
        "head_sha": pr["head_sha"],
        "action": action,
        "reason": reason,
        **extra,
    }


def active_events(pr: dict) -> list[dict]:
    """Events that count toward caps: those after the latest needs-human removal."""
    reset = pr.get("reset_at")
    return [e for e in pr["events"] if reset is None or e["at"] > reset]


def _matching(events: list[dict], kind: str, **attrs: str) -> list[dict]:
    return [e for e in events if e["kind"] == kind and all(e.get(k) == v for k, v in attrs.items())]


# A combined task spends one attempt of each family, so it counts toward both caps.
REVIEW_TASKS = ("review-fix", "review-ci-fix")
CI_TASKS = ("ci-fix", "review-ci-fix")
FIX_TASKS = ("conflict", "review-fix", "ci-fix", "review-ci-fix")


def live_dispatches(events: list[dict], *tasks: str) -> list[dict]:
    """Fix dispatches of `tasks` whose work was not thrown away.

    A fixer that finds the author pushed mid-cycle records `fixer-done` with `author-pushed` for
    the same task and head. Its work never landed, so that attempt must not use up a cap. Events
    written before `fixer-done` carried its task match on the head alone.
    """
    discarded = {
        (e.get("task"), e.get("sha"))
        for e in _matching(events, "fixer-done", outcome="author-pushed")
    }
    return [
        e
        for e in events
        if e["kind"] == "dispatch"
        and e.get("task") in tasks
        and (e.get("task"), e.get("sha")) not in discarded
        and (None, e.get("sha")) not in discarded
    ]


CI_CONFIG_PREFIXES = (".github/", "scripts/")


def repeated_failure(events: list[dict], head: str, tests: str) -> bool:
    """True when this head fails the way an earlier one already did, so a rerun would only
    repeat the failure: the fixer reported it pushed red on this head, or an earlier head failed
    with the same failed test ids (recorded on its rerun or fix dispatch)."""
    if any(
        e["kind"] == "fixer-done"
        and e.get("pushed_sha") == head
        and e.get("outcome") == "pushed-red"
        for e in events
    ):
        return True
    return bool(tests) and any(
        e["kind"] in ("rerun", "dispatch") and e.get("sha") != head and e.get("tests") == tests
        for e in events
    )


def ci_failures(pr: dict, main_failing: set[str] | frozenset[str]) -> tuple[list[str], list[str]]:
    """(own, pre): failing checks the PR must fix, and failing checks that also fail on main.

    The baseline is main's latest completed run of the same check (`main_failing`), never this
    PR's earlier heads. It is trusted only when the PR changes no CI config: a PR that edits
    workflows or scripts may have changed how the job behaves, so its failures stay its own even
    when main fails too. A required roll-up (`test`, `e2e`) is reported only when no job under it
    is its own.
    """
    failing = [n for n, state in pr["checks"].items() if state == "failure"]
    trusted = not any(p.startswith(CI_CONFIG_PREFIXES) for p in pr.get("changed_files", []))
    pre = [n for n in failing if trusted and n in main_failing]
    own = [n for n in failing if n not in pre]
    jobs = [n for n in own if n not in REQUIRED_CHECKS]
    return (jobs or own), pre


def decide(
    pr: dict,
    *,
    now: datetime,
    failure_classes: dict[str, str] | None = None,
    failure_tests: dict[str, list[str]] | None = None,
    main_failing: set[str] | frozenset[str] = frozenset(),
    caps: Caps = DEFAULT_CAPS,
) -> dict:
    """Pick the single next action for one normalized PR (first matching rule wins).

    Actions: skip, wait, wait-human-threads, comment-ug-review, comment-integration-test,
    rerun-failed, update-branch, fix, escalate, merge-ready. `post_ack` is set independently.
    """
    failure_classes = failure_classes or {}
    labels = pr["labels"]
    events = active_events(pr)
    head = pr["head_sha"]

    # 0. skip
    if pr["is_draft"]:
        return _entry(pr, "skip", "draft")
    if pr["state"] != "OPEN":
        return _entry(pr, "skip", "not open")
    if LABEL_OPT_IN not in labels:
        return _entry(pr, "skip", "not opted in (no `babysit` label)")
    if LABEL_NEEDS_HUMAN in labels:
        return _entry(pr, "skip", "needs-human")
    if pr["base"] != "main":
        return _entry(pr, "skip", "base is not main")
    if pr["cross_repo"]:
        return _entry(pr, "skip", "fork PR (babysitter only runs same-repo branches)")
    if pr["author_association"] not in TRUSTED_ASSOCIATIONS:
        # /integration-test runs PR code with CI secrets; only members' own branches qualify.
        return _entry(pr, "skip", "author is not a MEMBER or OWNER")
    if pr.get("state_error"):
        return _entry(pr, "skip", f"{pr['state_error']}; fix or delete that comment")

    # 1. acknowledgement (combines with the action chosen below; lifetime, not reset)
    needs_ack = not any(e["kind"] == "ack" for e in pr["events"])

    def out(action: str, reason: str, **extra: object) -> dict:
        return _entry(pr, action, reason, post_ack=needs_ack, **extra)

    def escalate(reason: str) -> dict:
        return out("escalate", reason)

    approved_frozen = LABEL_FACTORY_APPROVAL in labels and pr["approved"]

    def fix(
        task: str, cap: int, reason: str, counted: tuple[str, ...] = (), **extra: object
    ) -> dict:
        counted = counted or (task,)
        if len(live_dispatches(events, *counted)) >= cap:
            return escalate(f"{reason}; {task} attempt cap ({cap}) reached")
        return out("fix", reason, task=task, **extra)

    def head_age() -> timedelta | None:
        """Time since the head was pushed: first check start, else first sighting by a cycle."""
        started = pr["head_started_at"]
        if started is None:
            seen = _matching(pr["events"], "seen", sha=head)
            started = min((e["at"] for e in seen), default=None)
        return None if started is None else now - started

    def requests(cmd: str) -> list[dict]:
        return _matching(events, "requested", cmd=cmd, sha=head)

    def pending(cmd: str) -> bool:
        reqs = requests(cmd)
        return bool(reqs) and now - max(e["at"] for e in reqs) < caps.request_pending

    # 2. merge conflict (allowed even on approved PRs)
    if pr["mergeable"] == "CONFLICTING":
        return fix("conflict", caps.conflict_fix_attempts, "merge conflict with main")
    if pr["mergeable"] != "MERGEABLE":
        # UNKNOWN until GitHub finishes computing it, which reading the PR starts. A head that
        # stays unknown falls through after a while rather than escalating: every later step is
        # gated on its own (CI can't run on a conflict, merge-ready needs MERGEABLE), and a
        # conflict GitHub reports later is fixed on that cycle.
        age = head_age()
        if age is None:
            return out(
                "wait",
                f"mergeability is {pr['mergeable']}; recording first sighting of this head",
                record_seen=True,
            )
        if age < caps.mergeable_unknown:
            return out("wait", f"mergeability is {pr['mergeable']}; GitHub is still computing it")

    # 3. unresolved bot review threads. When the head's CI has finished with failures the branch
    # owns, one push fixes both; while CI still runs, only the threads.
    bot_threads = [t for t in pr["threads"] if not t["resolved"] and t["author"] == BOT_LOGIN]
    own_ci, pre_ci = ci_failures(pr, main_failing)
    blocking = any(pr["checks"].get(n) == "failure" for n in REQUIRED_CHECKS)
    ci_running = any(v == "pending" for v in pr["checks"].values()) or (
        any(n not in pr["checks"] for n in REQUIRED_CHECKS) and pr.get("ci_started_at") is not None
    )
    non_infra_own = [n for n in own_ci if failure_classes.get(n, "other") != "infra"]
    tests_of = failure_tests or {}
    signature = ",".join(sorted({t for n in own_ci for t in tests_of.get(n, ())}))
    if bot_threads:
        if approved_frozen:
            return out("wait", "approved by factory; not pushing for review threads")
        reason = f"{len(bot_threads)} unresolved bot review thread(s)"
        thread_ids = [t["id"] for t in bot_threads]
        if blocking and non_infra_own and not ci_running:
            # Counts as one review round and one CI attempt, so it can't slip past either cap.
            if len(live_dispatches(events, *REVIEW_TASKS)) >= caps.review_fix_rounds:
                return escalate(
                    f"{reason} and failed check(s) {own_ci}; review-fix attempt cap "
                    f"({caps.review_fix_rounds}) reached"
                )
            if len(live_dispatches(events, *CI_TASKS)) >= caps.ci_fix_attempts:
                return escalate(
                    f"{reason} and failed check(s) {own_ci}; ci-fix attempt cap "
                    f"({caps.ci_fix_attempts}) reached"
                )
            return out(
                "fix",
                f"{reason} and failed check(s) {own_ci}; one push for both",
                task="review-ci-fix",
                thread_ids=thread_ids,
                failed_checks=own_ci,
                failed_tests=signature,
            )
        return fix(
            "review-fix",
            caps.review_fix_rounds,
            reason,
            counted=REVIEW_TASKS,
            thread_ids=thread_ids,
        )

    # 4. required checks: never started, still running, or failed
    missing = [n for n in REQUIRED_CHECKS if n not in pr["checks"]]
    ci_started = pr.get("ci_started_at")
    if missing and ci_started is not None:
        # CI is running: the required checks appear only when the jobs they need finish, so
        # their absence is not "never started", and holding /ug-review until then only delays it.
        if now - ci_started > caps.ci_report_deadline:
            return escalate(
                f"required check(s) {missing} never reported, {CI_WORKFLOW} started "
                f"{int((now - ci_started).total_seconds() // 60)} minutes ago"
            )
        missing = []
    if missing:
        age = head_age()
        if age is None:
            return out("wait", "first sighting of this head; recording it", record_seen=True)
        if age > caps.missing_checks:
            return escalate(
                f"required check(s) {missing} never started on the head: {CI_WORKFLOW} did not run"
            )
        # Hold /ug-review and /integration-test until CI has started so the request caps are
        # not spent before the head is actually being tested.
        return out("wait", f"required check(s) {missing} have not started yet")
    if blocking:
        if ci_running:
            return out("wait", "checks still running; acting on failures once they finish")
        repeat = repeated_failure(events, head, signature)
        if own_ci:
            # A check fails on the PR when main's latest run of it passes (see ci_failures).
            if non_infra_own:
                reruns = len(_matching(events, "rerun", sha=head))
                if reruns >= caps.other_reruns_per_sha or repeat:
                    if approved_frozen:
                        return out("wait", "approved by factory; not pushing for CI failures")
                    return fix(
                        "ci-fix",
                        caps.ci_fix_attempts,
                        f"required check(s) failed: {non_infra_own}",
                        counted=CI_TASKS,
                        failed_checks=own_ci,
                        failed_tests=signature,
                    )
                reason = f"check(s) {own_ci} failed; one rerun before attempting a fix"
            else:
                if len(_matching(events, "rerun", sha=head)) >= caps.flaky_reruns_per_sha:
                    return escalate(
                        f"infra failure of {own_ci} persists after {caps.flaky_reruns_per_sha} reruns"
                    )
                reason = f"infra failure of {own_ci}"
            run_ids = sorted({pr["failed_runs"][n] for n in own_ci if n in pr["failed_runs"]})
            if not run_ids:
                return escalate(f"cannot find the workflow run of failed check(s) {own_ci}")
            return out("rerun-failed", reason, run_ids=run_ids, checks=own_ci, tests=signature)
        # Only checks that also fail on main block: one rerun to confirm, then stop. A fix here
        # would be spent on a failure this PR didn't cause.
        run_ids = sorted({pr["failed_runs"][n] for n in pre_ci if n in pr["failed_runs"]})
        if run_ids and len(_matching(events, "rerun", sha=head)) < caps.other_reruns_per_sha:
            return out(
                "rerun-failed",
                f"pre-existing on main ({pre_ci}): one rerun to confirm",
                run_ids=run_ids,
                checks=pre_ci,
                tests=signature,
            )
        return escalate(
            f"pre-existing on main: {pre_ci} also fail on main's latest run; nothing on this PR "
            "to fix"
        )

    # 5. ug-review on the current head
    reviews_on_head = [r for r in pr["bot_reviews"] if r["commit"] == head]
    review_requests = requests("ug-review")
    newest_review = max((r["at"] for r in reviews_on_head), default=None)
    if pending("ug-review") and (
        newest_review is None or max(e["at"] for e in review_requests) > newest_review
    ):
        return out("wait", "ug-review requested; waiting for the bot review")
    if not reviews_on_head:
        if len(review_requests) >= caps.review_requests_per_sha:
            return escalate(f"ug-review produced no review after {len(review_requests)} requests")
        return out("comment-ug-review", "no ug-review on the current head")

    # 6. review done but not approved
    if LABEL_READY not in labels:
        if now - newest_review < caps.label_lag:
            return out("wait", "review just finished; waiting for ready-to-approve")
        why = (
            "touches src/ucode/cli.py (reviewer fails closed)"
            if pr["touches_cli_py"]
            else "reviewer did not recommend approval"
        )
        return escalate(f"ug-review finished without ready-to-approve: {why}")

    # 7. fork integration on the final head
    state = pr["fork_integration"]
    integration_requests = requests("integration-test")
    status_at = pr.get("fork_integration_at")
    # A run that dies before its report job leaves the status pending forever.
    stuck = (
        state == "pending" and status_at is not None and now - status_at > caps.integration_stuck
    )
    if state is None or state in ("failure", "error") or stuck:
        age = head_age()
        if state is None and (age is None or age < caps.settle):
            return out("wait", "head just pushed; letting it settle", record_seen=age is None)
        if pending("integration-test"):
            return out("wait", "integration test requested; waiting for its status")
        if len(integration_requests) >= caps.integration_requests_per_sha:
            return escalate(
                f"Fork integration {state or 'missing'} on the head after "
                f"{len(integration_requests)} requests"
            )
        return out(
            "comment-integration-test",
            "no Fork integration status on the head"
            if state is None
            else f"Fork integration {'stuck pending' if stuck else state}; retrying",
        )
    if state == "pending":
        return out("wait", "Fork integration running")

    # 8. everything green?
    if [t for t in pr["threads"] if not t["resolved"]]:
        return out("wait-human-threads", "unresolved non-bot thread(s)")
    if pr["mergeable"] != "MERGEABLE":
        return out("wait", f"mergeability is {pr['mergeable']}")
    if any(pr["checks"].get(n) != "success" for n in REQUIRED_CHECKS):
        return out("wait", "required checks pending")
    # Last, not earlier: updating restarts CI, `/ug-review` and `/integration-test` on the new
    # head, so it runs only once everything else is green. `main` is not required to be merged
    # in (the ruleset has strict status checks off), so a capped or already-tried update leaves
    # the PR merge-ready with the lag noted rather than escalating.
    behind = pr.get("behind_by") or 0
    if behind and not approved_frozen:
        if _matching(events, "branch-update", sha=head):
            return out("merge-ready", f"{behind} commit(s) behind main; already updated this head")
        day_ago = now - timedelta(hours=24)
        recent = [e for e in _matching(events, "branch-update") if e["at"] > day_ago]
        if len(recent) >= caps.branch_updates_per_day:
            return out("merge-ready", f"{behind} commit(s) behind main; daily update cap reached")
        return out(
            "update-branch",
            f"{behind} commit(s) behind main; merging main before merge-ready",
            behind_by=behind,
        )
    return out("merge-ready", "all merge-readiness conditions met")


def summarize(plan: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for entry in plan:
        counts[entry["action"]] = counts.get(entry["action"], 0) + 1
    return counts


def limit_fixes(plan: list[dict], caps: Caps = DEFAULT_CAPS) -> list[dict]:
    """Defer fixes beyond the per-cycle cap (lowest PR numbers go first)."""
    budget = caps.max_fixes_per_cycle
    for entry in sorted(plan, key=lambda e: e["number"]):
        if entry["action"] != "fix":
            continue
        if budget > 0:
            budget -= 1
        else:
            entry["action"] = "wait"
            entry["reason"] = "per-cycle fix cap reached; will fix in a later cycle"
    return plan


def render_summary(plan: list[dict], date: str) -> str:
    counts = summarize(plan)
    lines = [
        f"<!-- pr-babysitter:daily date={date} -->",
        f"### {date}",
        "",
        "Counts of the next action per babysat PR at the time of this scan: "
        + ", ".join(f"{k}: {v}" for k, v in sorted(counts.items())),
        "",
    ]
    for title, actions in (
        ("Merge-ready", {"merge-ready"}),
        ("Escalated / needs a human", {"escalate"}),
        ("Waiting on a human thread", {"wait-human-threads"}),
    ):
        rows = [e for e in plan if e["action"] in actions]
        if rows:
            lines.append(f"**{title}**")
            lines += [f"- {e['url']} (@{e['author']}): {e['reason']}" for e in rows]
            lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------
# Normalization of GraphQL nodes (pure)
# --------------------------------------------------------------------------------------------


def _check_state(node: dict) -> str:
    if node.get("status") != "COMPLETED":
        return "pending"
    return "success" if node.get("conclusion") in ("SUCCESS", "NEUTRAL", "SKIPPED") else "failure"


def _status_state(state: str) -> str:
    return {"SUCCESS": "success", "PENDING": "pending", "EXPECTED": "pending"}.get(state, "failure")


def _workflow(check_run: dict) -> str | None:
    run = (check_run.get("checkSuite") or {}).get("workflowRun") or {}
    return (run.get("workflow") or {}).get("name")


def normalize_pr(node: dict) -> dict:
    commit_node = (node["commits"]["nodes"] or [{}])[0].get("commit", {})
    contexts = ((commit_node.get("statusCheckRollup") or {}).get("contexts") or {}).get("nodes", [])
    checks: dict[str, str] = {}
    failed_runs: dict[str, int] = {}
    failed_jobs: dict[str, int] = {}
    failed_conclusions: dict[str, str] = {}
    fork_integration = None
    fork_integration_at = None
    latest: dict[str, datetime] = {}
    for ctx in contexts:
        if ctx["__typename"] == "CheckRun":
            name, state = ctx["name"], _check_state(ctx)
            # A queued attempt has no start time yet and must win over the older finished one.
            started = (
                _ts(ctx["startedAt"]) if ctx.get("startedAt") else datetime.max.replace(tzinfo=UTC)
            )
            if name in latest and started < latest[name]:
                continue
            latest[name] = started
            checks[name] = state
            failed_runs.pop(name, None)
            failed_jobs.pop(name, None)
            if state == "failure":
                failed_conclusions[name] = ctx.get("conclusion") or ""
                match = re.search(r"/actions/runs/(\d+)", ctx.get("detailsUrl") or "")
                if match:
                    failed_runs[name] = int(match.group(1))
                job = re.search(r"/job/(\d+)", ctx.get("detailsUrl") or "")
                if job:
                    failed_jobs[name] = int(job.group(1))
        elif ctx.get("context") == FORK_INTEGRATION_CONTEXT:
            fork_integration = _status_state(ctx["state"])
            fork_integration_at = _ts(ctx["createdAt"]) if ctx.get("createdAt") else None

    latest_review: dict[str, str] = {}
    for review in node["reviews"]["nodes"]:
        if review["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED") and review["author"]:
            latest_review[review["author"]["login"]] = review["state"]

    resets = [
        _ts(item["createdAt"])
        for item in node["timelineItems"]["nodes"]
        if (item.get("label") or {}).get("name") == LABEL_NEEDS_HUMAN
    ]

    return {
        "number": node["number"],
        "url": node["url"],
        "title": node["title"],
        "author": (node["author"] or {}).get("login", "ghost"),
        "state": node["state"],
        "is_draft": node["isDraft"],
        "base": node["baseRefName"],
        "head_sha": node["headRefOid"],
        "head_started_at": min(
            (
                _ts(c["startedAt"])
                for c in contexts
                if c["__typename"] == "CheckRun" and c.get("startedAt")
            ),
            default=None,
        ),
        "ci_started_at": min(
            (
                _ts(c["startedAt"])
                for c in contexts
                if c["__typename"] == "CheckRun"
                and c.get("startedAt")
                and _workflow(c) == CI_WORKFLOW
            ),
            default=None,
        ),
        "author_association": node["authorAssociation"],
        "cross_repo": node["isCrossRepository"],
        "mergeable": node["mergeable"],
        "labels": {label["name"] for label in node["labels"]["nodes"]},
        "approved": "APPROVED" in latest_review.values(),
        "touches_cli_py": any(f["path"] == "src/ucode/cli.py" for f in node["files"]["nodes"]),
        "changed_files": [f["path"] for f in node["files"]["nodes"]],
        "reset_at": max(resets, default=None),
        "threads": [
            {
                "id": thread["id"],
                "resolved": thread["isResolved"],
                "author": ((thread["comments"]["nodes"] or [{}])[0].get("author") or {}).get(
                    "login"
                ),
            }
            for thread in node["reviewThreads"]["nodes"]
        ],
        "bot_reviews": [
            {"commit": (r["commit"] or {}).get("oid"), "at": _ts(r["submittedAt"])}
            for r in node["reviews"]["nodes"]
            if (r["author"] or {}).get("login") == BOT_LOGIN
        ],
        "comments": [
            {
                "id": c["databaseId"],
                "author": (c["author"] or {}).get("login"),
                "body": c["body"],
            }
            for c in node["comments"]["nodes"]
        ],
        "checks": checks,
        "failed_runs": failed_runs,
        "failed_jobs": failed_jobs,
        "failed_conclusions": failed_conclusions,
        "fork_integration": fork_integration,
        "fork_integration_at": fork_integration_at,
        "events": [],
        "state_comment_id": None,
        "state_error": None,
    }


# --------------------------------------------------------------------------------------------
# I/O: gh CLI
# --------------------------------------------------------------------------------------------

PR_FIELDS = """
        number url title state isDraft baseRefName headRefOid mergeable authorAssociation
        isCrossRepository
        author { login }
        labels(first: 50) { nodes { name } }
        files(first: 100) { nodes { path } }
        reviewThreads(first: 100) { nodes { id isResolved comments(first: 1) { nodes { author { login } } } } }
        reviews(last: 60) { nodes { state submittedAt author { login } commit { oid } } }
        comments(last: 100) { nodes { databaseId author { login } body } }
        timelineItems(last: 30, itemTypes: [UNLABELED_EVENT]) { nodes { ... on UnlabeledEvent { createdAt label { name } } } }
        commits(last: 1) { nodes { commit { oid committedDate statusCheckRollup { contexts(first: 100) {
          pageInfo { hasNextPage endCursor }
          nodes {
          __typename
          ... on CheckRun { name status conclusion startedAt detailsUrl
                            checkSuite { workflowRun { workflow { name } } } }
          ... on StatusContext { context state createdAt }
        } } } } } }
"""

# Candidates come from a label search, so PRs without the opt-in label are never read.
PR_SEARCH_QUERY = (
    """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: 15, after: $cursor) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest {"""
    + PR_FIELDS
    + """} }
  }
}
"""
)

MAIN_HISTORY_QUERY = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { target { ... on Commit { history(first: 5) { nodes {
      oid
      statusCheckRollup { contexts(first: 100) {
        pageInfo { hasNextPage endCursor }
        nodes { __typename ... on CheckRun { name status conclusion startedAt } } } }
    } } } } }
  }
}
"""

# A head can carry far more than 100 check contexts (the unit-test shards alone are 48), so the
# required `test` and `e2e` runs may sit on a later page.
CONTEXTS_PAGE_QUERY = """
query($owner: String!, $name: String!, $oid: GitObjectID!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    object(oid: $oid) { ... on Commit { statusCheckRollup { contexts(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        __typename
        ... on CheckRun { name status conclusion startedAt detailsUrl
                          checkSuite { workflowRun { workflow { name } } } }
        ... on StatusContext { context state createdAt }
      }
    } } } }
  }
}
"""


def gh(*args: str, check: bool = True, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["gh", *args], capture_output=True, text=True, input=input_text, check=False
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def graphql(query: str, **variables: str | None) -> dict:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            args += ["-F", f"{key}={value}"]
    for attempt in range(4):
        try:
            return json.loads(gh(*args))["data"]
        except RuntimeError as error:
            # GitHub's GraphQL endpoint intermittently answers 502/504 on large queries.
            if attempt == 3 or not re.search(r"HTTP 50\d", str(error)):
                raise
            time.sleep(2**attempt)
    raise AssertionError("unreachable")


def complete_contexts(repo: str, oid: str, rollup: dict | None) -> list[dict]:
    """All check contexts of a commit, following pagination past the first 100."""
    if not rollup:
        return []
    contexts = rollup["contexts"]
    nodes = list(contexts["nodes"])
    owner, name = repo.split("/")
    page = contexts["pageInfo"]
    for _ in range(50):
        if not page["hasNextPage"]:
            break
        data = graphql(
            CONTEXTS_PAGE_QUERY, owner=owner, name=name, oid=oid, cursor=page["endCursor"]
        )
        page_contexts = data["repository"]["object"]["statusCheckRollup"]["contexts"]
        nodes += page_contexts["nodes"]
        page = page_contexts["pageInfo"]
    return nodes


def fetch_main_failing_checks(repo: str) -> set[str]:
    owner, name = repo.split("/")
    repository = graphql(MAIN_HISTORY_QUERY, owner=owner, name=name)["repository"]
    commits = []
    for commit in repository["defaultBranchRef"]["target"]["history"]["nodes"]:
        runs = [
            c
            for c in complete_contexts(repo, commit["oid"], commit["statusCheckRollup"])
            if c["__typename"] == "CheckRun"
        ]
        commits.append({"checks": runs})
    return main_failing_from_history(commits)


def fetch_candidate_prs(repo: str, label: str = LABEL_OPT_IN) -> list[dict]:
    """Open, non-draft, main-based PRs carrying the opt-in label."""
    search = f'repo:{repo} is:pr is:open draft:false base:main label:"{label}"'
    nodes: list[dict] = []
    cursor = None
    for _ in range(100):
        page = graphql(PR_SEARCH_QUERY, q=search, cursor=cursor)["search"]
        for node in page["nodes"]:
            if not node:
                continue
            commit = node["commits"]["nodes"][0]["commit"]
            if commit["statusCheckRollup"]:
                commit["statusCheckRollup"]["contexts"]["nodes"] = complete_contexts(
                    repo, commit["oid"], commit["statusCheckRollup"]
                )
            nodes.append(node)
        if not page["pageInfo"]["hasNextPage"]:
            return [normalize_pr(n) for n in nodes]
        cursor = page["pageInfo"]["endCursor"]
    raise RuntimeError("too many result pages")


def find_state_comment(repo: str, number: int, trusted: set[str]) -> dict | None:
    """Paginate every comment of the PR; the state comment may be outside the 100 newest."""
    out = gh(
        "api", "--paginate", f"repos/{repo}/issues/{number}/comments?per_page=100",
        "--jq", ".[] | {id, author: .user.login, body}",
    )  # fmt: skip
    comments = [json.loads(line) for line in out.splitlines() if line.strip()]
    return extract_state(comments, trusted)


def attach_state(repo: str, pr: dict, trusted: set[str]) -> None:
    try:
        state = extract_state(pr["comments"], trusted) or find_state_comment(
            repo, pr["number"], trusted
        )
    except StateError as error:
        pr["state_error"] = str(error)
        return
    if state:
        pr["events"], pr["state_comment_id"] = state["events"], state["id"]


def append_event(repo: str, number: int, event: dict, trusted: set[str]) -> None:
    """Append one event to the PR's state comment, creating the comment on first use."""
    state = find_state_comment(repo, number, trusted)
    events = [*(state["events"] if state else []), event]
    body = render_state(events)
    if state:
        gh(
            "api",
            "-X",
            "PATCH",
            f"repos/{repo}/issues/comments/{state['id']}",
            "-F",
            "body=@-",
            input_text=body,
        )
    else:
        gh(
            "api",
            "-X",
            "POST",
            f"repos/{repo}/issues/{number}/comments",
            "-F",
            "body=@-",
            input_text=body,
        )


def failed_log(repo: str, run_id: int, limit: int = 200_000) -> str:
    return gh("run", "view", str(run_id), "--repo", repo, "--log-failed", check=False)[-limit:]


def job_log(repo: str, job_id: int, limit: int = 200_000) -> str:
    """One job's log. `gh run view --log-failed` often fails on a stream error and returns
    nothing, so the job endpoint is the primary source."""
    out = gh(
        "api", f"repos/{repo}/actions/jobs/{job_id}/logs", "--allow-escape-sequences", check=False
    )
    return out[-limit:]


FAILED_TEST_RE = re.compile(r"\bFAILED (\S+::\S+)")


def failed_test_ids(log_text: str) -> list[str]:
    """pytest's `FAILED path::test` summary lines, so a repeat failure can be recognised."""
    return sorted(set(FAILED_TEST_RE.findall(log_text or "")))


def build_failure_info(repo: str, pr: dict) -> tuple[dict[str, str], dict[str, list[str]]]:
    """(class, failed test ids) per failing check. A run's log is downloaded once, however many
    of its jobs failed."""
    classes: dict[str, str] = {}
    tests: dict[str, list[str]] = {}
    if pr["is_draft"] or pr["base"] != "main" or LABEL_NEEDS_HUMAN in pr["labels"]:
        return classes, tests  # decide() skips these PRs; do not spend a log download on them
    logs: dict[int, str] = {}
    for name, state in pr["checks"].items():
        if state != "failure":
            continue
        job_id = pr.get("failed_jobs", {}).get(name)
        if job_id is not None:
            log = job_log(repo, job_id)
        else:
            run_id = pr["failed_runs"].get(name)
            if run_id is not None and run_id not in logs:
                logs[run_id] = failed_log(repo, run_id)
            log = logs.get(run_id, "") if run_id is not None else ""
        classes[name] = classify_failure(log, pr["failed_conclusions"].get(name))
        tests[name] = failed_test_ids(log)
    return classes, tests


def comment(repo: str, number: int, body: str) -> None:
    gh("pr", "comment", str(number), "--repo", repo, "--body-file", "-", input_text=body)


def behind_by(repo: str, pr: dict) -> int | None:
    """Commits `main` has that the PR head lacks; None when GitHub can't say (no update then)."""
    try:
        out = gh("api", f"repos/{repo}/compare/{pr['base']}...{pr['head_sha']}", "-q", ".behind_by")
        return int(out.strip())
    except (RuntimeError, ValueError):
        return None


def apply_entry(repo: str, entry: dict, now: datetime, trusted: set[str]) -> list[str]:
    """Execute the cheap actions of one plan entry; returns what was done.

    The request or rerun event is recorded before the command is posted, so a failed state
    write can never cause a duplicate post on the next cycle.
    """
    done = []
    number = entry["number"]
    sha = entry["head_sha"]
    if entry.get("record_seen"):
        append_event(repo, number, make_event("seen", now, sha=sha), trusted)
        done.append("seen")
    if entry.get("post_ack"):
        append_event(repo, number, make_event("ack", now), trusted)
        comment(
            repo,
            number,
            f"PR babysitter picked this up, @{entry['author']}: it will fix merge conflicts (by "
            "merging `main`), address `/ug-review` comments, retry flaky CI, re-request "
            "`/ug-review` and `/integration-test` after pushes, and request squash auto-merge "
            "when merge-ready. Your own commits always win. "
            f"Remove the `{LABEL_OPT_IN}` label to stop further babysitter actions; cancel any "
            "auto-merge or merge-queue entry separately if the PR must not merge.",
        )
        done.append("ack")
    action = entry["action"]
    if action == "comment-ug-review":
        append_event(repo, number, make_event("requested", now, cmd="ug-review", sha=sha), trusted)
        comment(repo, number, "/ug-review")
    elif action == "comment-integration-test":
        append_event(
            repo, number, make_event("requested", now, cmd="integration-test", sha=sha), trusted
        )
        comment(repo, number, f"/integration-test {sha}")
    elif action == "rerun-failed":
        append_event(
            repo, number, make_event("rerun", now, sha=sha, tests=entry.get("tests", "")), trusted
        )
        for run_id in entry["run_ids"]:
            gh("run", "rerun", str(run_id), "--repo", repo, "--failed")
    elif action == "update-branch":
        # Server-side merge of main into the head, not a rebase. expected_head_sha makes GitHub
        # refuse (422) if the author pushed since the scan, so the author's commits always win.
        append_event(repo, number, make_event("branch-update", now, sha=sha), trusted)
        gh(
            "api", "-X", "PUT", f"repos/{repo}/pulls/{number}/update-branch",
            "-f", f"expected_head_sha={sha}",
        )  # fmt: skip
    elif action == "escalate":
        append_event(repo, number, make_event("escalated", now, sha=sha), trusted)
        gh("pr", "edit", str(number), "--repo", repo, "--add-label", LABEL_NEEDS_HUMAN)
        comment(
            repo,
            number,
            f"@{entry['author']} pr-babysitter needs a human here: {entry['reason']}. I skip "
            f"this PR until the `{LABEL_NEEDS_HUMAN}` label is removed; removing it also resets "
            "my attempt counters.",
        )
    elif action == "merge-ready":
        # --auto can merge immediately, so never call it before the babysitter's own gates pass.
        info = json.loads(
            gh(
                "pr",
                "view",
                str(number),
                "--repo",
                repo,
                "--json",
                "autoMergeRequest,state,isDraft,baseRefName,isCrossRepository,labels,headRefOid",
            )
        )
        labels = {label["name"] for label in info["labels"]}
        if (
            info["state"] != "OPEN"
            or info["isDraft"]
            or info["baseRefName"] != "main"
            or info["isCrossRepository"]
            or LABEL_OPT_IN not in labels
            or LABEL_READY not in labels
            or LABEL_NEEDS_HUMAN in labels
            or info["headRefOid"] != sha
        ):
            return [*done, "auto-merge skipped: PR changed since scan"]
        if info["autoMergeRequest"] is not None:
            return [*done, "auto-merge already enabled"]
        gh(
            "pr",
            "merge",
            str(number),
            "--repo",
            repo,
            "--auto",
            "--squash",
            "--match-head-commit",
            sha,
        )
        return [*done, "auto-merge requested"]
    else:
        return done
    done.append(action)
    return done


def summary_issue_number(repo: str, trusted: set[str]) -> int:
    """The open summary issue a trusted identity created, lowest number first.

    Listed through the REST issues endpoint, not `gh issue list --search`, whose index lags a new
    issue: a lookup just after a create missed it and created a duplicate. The lowest number keeps
    every caller on one issue if duplicates exist. Only `scan --apply` calls this, under the cycle
    lock, so two cycles can't both create one.
    """
    numbers = []
    for creator in sorted(trusted):
        out = gh(
            "api", "--paginate", f"repos/{repo}/issues?state=open&creator={creator}&per_page=100",
            "--jq", ".[] | select(.pull_request == null) | {number, title}",
        )  # fmt: skip
        for line in out.splitlines():
            if line.strip() and (issue := json.loads(line))["title"] == SUMMARY_ISSUE_TITLE:
                numbers.append(issue["number"])
    if numbers:
        return min(numbers)
    url = gh(
        "issue", "create", "--repo", repo, "--title", SUMMARY_ISSUE_TITLE,
        "--body", "Daily status of PRs carrying the `babysit` label, one comment per UTC day.",
    ).strip()  # fmt: skip
    return int(url.rsplit("/", 1)[1])


def post_daily_summary(repo: str, plan: list[dict], now: datetime, trusted: set[str]) -> str:
    date = now.strftime("%Y-%m-%d")
    number = summary_issue_number(repo, trusted)
    existing = json.loads(gh("issue", "view", str(number), "--repo", repo, "--json", "comments"))
    if any(
        f"pr-babysitter:daily date={date}" in c["body"]
        and (c.get("author") or {}).get("login") in trusted
        for c in existing["comments"]
    ):
        return "already posted today"
    gh(
        "issue",
        "comment",
        str(number),
        "--repo",
        repo,
        "--body-file",
        "-",
        input_text=render_summary(plan, date),
    )
    return f"commented on #{number}"


# The cycle lock is a git ref whose commit message carries the holder. GitHub applies ref
# creation and non-force updates atomically: creating an existing ref is refused, and an update
# is refused unless the new commit descends from the ref's current commit. Every change is a
# commit whose parent is the commit it read, so of two cycles that read the same lock only the
# first update lands (compare-and-swap). A namespace outside heads/ and tags/ is covered by no
# branch ruleset and triggers no workflow.
LOCK_REF = "refs/pr-babysitter/lock"
LOCK_BASE_BRANCH = "main"  # its tree is reused for the lock's first commit
LOCK_TTL = timedelta(minutes=20)  # under two 15-minute ticks, so a dead cycle blocks at most one
LOCK_FIELDS_RE = re.compile(r"(\w+)=(\S+)")
REF_CONFLICTS = ("Reference already exists", "not a fast forward", "Reference does not exist")


class RefConflict(Exception):
    """GitHub refused a ref change because another writer changed the ref first."""


@dataclass(frozen=True)
class LockRecord:
    sha: str  # the lock commit the ref points at
    tree: str
    state: str  # held | free
    token: str = ""
    holder: str = ""
    acquired: datetime | None = None
    heartbeat: datetime | None = None
    expires: datetime | None = None

    def live(self, now: datetime) -> bool:
        return self.state == "held" and self.expires is not None and now < self.expires


def render_lock_message(
    state: str,
    token: str = "",
    holder: str = "",
    acquired: datetime | None = None,
    heartbeat: datetime | None = None,
    expires: datetime | None = None,
) -> str:
    fields = {"state": state, "token": token, "holder": re.sub(r"\s+", "_", holder)}
    for name, value in (("acquired", acquired), ("heartbeat", heartbeat), ("expires", expires)):
        if value is not None:
            fields[name] = value.isoformat()
    return "pr-babysitter:lock " + " ".join(f"{k}={v}" for k, v in fields.items() if v)


def parse_lock(sha: str, tree: str, message: str) -> LockRecord:
    fields = dict(LOCK_FIELDS_RE.findall(message))
    # Anything unreadable counts as free, so a mangled message can't wedge the lock forever.
    try:
        stamp = {k: _ts(fields[k]) for k in ("acquired", "heartbeat", "expires") if fields.get(k)}
    except ValueError:
        stamp, fields = {}, {}
    state = fields.get("state") if fields.get("state") in ("held", "free") else "free"
    return LockRecord(sha, tree, state, fields.get("token", ""), fields.get("holder", ""), **stamp)


def _age(now: datetime, then: datetime | None) -> str:
    if then is None:
        return "?"
    seconds = int((now - then).total_seconds())
    sign, seconds = ("-" if seconds < 0 else ""), abs(seconds)
    return f"{sign}{seconds // 60}m{seconds % 60:02d}s"


def describe_lock(lock: LockRecord | None, now: datetime) -> str:
    """One line saying who holds the lock and for how long, for the cycle's transcript."""
    if lock is None:
        return "no lock ref yet"
    if lock.state == "free":
        return f"free since {_age(now, lock.heartbeat)} ago"
    when = "expired" if not lock.live(now) else "expires in"
    left = _age(lock.expires, now) if lock.live(now) else f"{_age(now, lock.expires)} ago"
    return (
        f"held by token={lock.token} holder={lock.holder or '?'}, acquired "
        f"{_age(now, lock.acquired)} ago, heartbeat {_age(now, lock.heartbeat)} ago, "
        f"{when} {left} (at {lock.expires.isoformat() if lock.expires else '?'})"
    )


class GitHubRefs:
    """The git data API calls the lock needs; tests replace this with an in-memory store."""

    def __init__(self, repo: str):
        self.repo = repo

    def _api(self, *args: str) -> str:
        try:
            return gh("api", *args)
        except RuntimeError as error:
            if "HTTP 422" in str(error) and any(c in str(error) for c in REF_CONFLICTS):
                raise RefConflict(str(error)) from error
            raise

    def read(self, ref: str) -> tuple[str, str, str] | None:
        """(commit sha, tree sha, message) of the commit `ref` points at, or None if absent."""
        try:
            sha = gh("api", f"repos/{self.repo}/git/{_ref_path(ref)}", "-q", ".object.sha")
        except RuntimeError as error:
            if "HTTP 404" in str(error):
                return None
            raise
        commit = json.loads(gh("api", f"repos/{self.repo}/git/commits/{sha.strip()}"))
        return commit["sha"], commit["tree"]["sha"], commit["message"]

    def base_tree(self) -> str:
        head = self.read(f"refs/heads/{LOCK_BASE_BRANCH}")
        if head is None:
            raise RuntimeError(f"branch {LOCK_BASE_BRANCH} not found")
        return head[1]

    def commit(self, message: str, tree: str, parent: str | None) -> str:
        args = ["-X", "POST", f"repos/{self.repo}/git/commits", "-f", f"message={message}"]
        args += ["-f", f"tree={tree}"] + (["-f", f"parents[]={parent}"] if parent else [])
        return self._api(*args, "-q", ".sha").strip()

    def create(self, ref: str, sha: str) -> None:
        self._api(
            "-X", "POST", f"repos/{self.repo}/git/refs", "-f", f"ref={ref}", "-f", f"sha={sha}"
        )

    def advance(self, ref: str, sha: str) -> None:
        """Moves `ref` to `sha` only as a fast forward, so it fails if `ref` moved since read."""
        path = f"repos/{self.repo}/git/refs/{ref.removeprefix('refs/')}"
        self._api("-X", "PATCH", path, "-f", f"sha={sha}", "-F", "force=false")


def _ref_path(ref: str) -> str:
    return "ref/" + ref.removeprefix("refs/")


def read_lock(refs) -> LockRecord | None:
    found = refs.read(LOCK_REF)
    return parse_lock(*found) if found else None


def acquire_lock(
    refs, now: datetime, holder: str, ttl: timedelta = LOCK_TTL
) -> tuple[str | None, str]:
    """(this cycle's token or None, a line saying why). Takes a free or expired lock atomically."""
    current = read_lock(refs)
    if current is not None and current.live(now):
        return None, f"locked: {describe_lock(current, now)}"
    token = uuid.uuid4().hex[:12]
    message = render_lock_message("held", token, holder, now, now, now + ttl)
    previous = describe_lock(current, now)
    try:
        if current is None:
            refs.create(LOCK_REF, refs.commit(message, refs.base_tree(), None))
        else:
            refs.advance(LOCK_REF, refs.commit(message, current.tree, current.sha))
    except RefConflict:
        winner = describe_lock(read_lock(refs), now)
        return None, f"locked: another cycle took the lock first; now {winner}"
    return token, f"acquired (was: {previous}); expires at {(now + ttl).isoformat()}"


def renew_lock(
    refs, token: str, now: datetime, ttl: timedelta = LOCK_TTL, force: bool = False
) -> tuple[bool, str]:
    """Confirms `token` still holds the lock, extending it once half its TTL is used (always with
    `force`). An expired lock nobody took is still ours to renew; the compare-and-swap decides any
    race with a taker."""
    current = read_lock(refs)
    if not token or current is None or current.state != "held" or current.token != token:
        return False, f"lost: {describe_lock(current, now)}"
    if not force and current.expires is not None and current.expires - now > ttl / 2:
        return True, f"ok: {describe_lock(current, now)}"
    message = render_lock_message("held", token, current.holder, current.acquired, now, now + ttl)
    try:
        refs.advance(LOCK_REF, refs.commit(message, current.tree, current.sha))
    except RefConflict:
        return (
            False,
            f"lost: another cycle took the lock; now {describe_lock(read_lock(refs), now)}",
        )
    return True, f"ok: renewed; expires at {(now + ttl).isoformat()}"


def release_lock(refs, token: str, now: datetime) -> tuple[bool, str]:
    """Frees the lock only while it carries `token`, so it is safe on every exit path, including
    after the lock was lost: a later holder's lock is never touched."""
    current = read_lock(refs)
    if not token or current is None or current.state != "held" or current.token != token:
        return False, f"not released: the lock is not ours; {describe_lock(current, now)}"
    message = render_lock_message("free", heartbeat=now)
    try:
        refs.advance(LOCK_REF, refs.commit(message, current.tree, current.sha))
    except RefConflict:
        return False, f"not released: another cycle took it; {describe_lock(read_lock(refs), now)}"
    return True, "released"


def pr_head(repo: str, number: int) -> str:
    return gh(
        "pr", "view", str(number), "--repo", repo, "--json", "headRefOid", "-q", ".headRefOid"
    ).strip()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    sub = parser.add_subparsers(dest="command", required=True)

    scan_p = sub.add_parser("scan", help="print the plan; --apply executes cheap actions")
    scan_p.add_argument("--apply", action="store_true", help="execute cheap actions")
    scan_p.add_argument("--daily-summary", action="store_true", help="with --apply: daily issue")
    scan_p.add_argument(
        "--label", default=LABEL_OPT_IN, help="dry-run only: scan PRs with this label instead"
    )
    scan_p.add_argument("--lock-token", default="", help="with --apply: abort if the lock is lost")
    scan_p.add_argument("--only", type=int, action="append", help="restrict to these PR numbers")

    mark_p = sub.add_parser("mark", help="record a fix attempt, completion, or posted command")
    mark_p.add_argument("--pr", type=int, required=True)
    mark_p.add_argument("--kind", required=True, choices=["dispatch", "fixer-done", "requested"])
    mark_p.add_argument("--task", choices=FIX_TASKS)
    mark_p.add_argument("--cmd", choices=["ug-review", "integration-test"])
    mark_p.add_argument("--sha", required=True)
    mark_p.add_argument("--outcome", default="")
    mark_p.add_argument("--tests", default="", help="failed test ids, comma separated")
    mark_p.add_argument("--pushed-sha", default="", help="fixer-done: the head the fix pushed")

    esc_p = sub.add_parser("escalate", help="label babysit:needs-human and mention the author")
    esc_p.add_argument("--pr", type=int, required=True)
    esc_p.add_argument("--reason", required=True)

    guard_p = sub.add_parser("guard", help="exit 0 only if the PR head still equals --start-sha")
    guard_p.add_argument("--pr", type=int, required=True)
    guard_p.add_argument("--start-sha", required=True)

    lock_p = sub.add_parser("lock", help=f"cycle lock, the git ref {LOCK_REF}")
    lock_p.add_argument("action", choices=["acquire", "verify", "renew", "release", "status"])
    lock_p.add_argument("--token", default="", help="this cycle's token (verify, renew, release)")
    lock_p.add_argument(
        "--holder", default=socket.gethostname(), help="who holds it, shown to blocked cycles"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo = args.repo
    now = datetime.now(UTC)
    # Only the identity running this cycle is trusted for state and lock comments.
    trusted = {gh("api", "user", "-q", ".login").strip()}

    if args.command == "mark":
        if args.kind in ("dispatch", "fixer-done") and not args.task:
            # fixer-done must name its task: a discarded attempt is matched by (task, sha).
            parser.error(f"mark --kind {args.kind} requires --task")
        if args.kind == "requested" and not args.cmd:
            parser.error("mark --kind requested requires --cmd")
        event = make_event(
            args.kind,
            now,
            sha=args.sha,
            task=args.task,
            cmd=args.cmd,
            outcome=args.outcome,
            tests=args.tests,
            pushed_sha=args.pushed_sha,
        )
        append_event(repo, args.pr, event, trusted)
        return 0
    if args.command == "escalate":
        info = json.loads(
            gh("pr", "view", str(args.pr), "--repo", repo, "--json", "author,headRefOid")
        )
        entry = {
            "number": args.pr,
            "action": "escalate",
            "author": info["author"]["login"],
            "head_sha": info["headRefOid"],
            "reason": args.reason,
        }
        print(apply_entry(repo, entry, now, trusted))
        return 0
    if args.command == "guard":
        remote = pr_head(repo, args.pr)
        ok = fixer_may_push(args.start_sha, remote)
        print("ok" if ok else f"abort: head moved {args.start_sha[:8]} -> {remote[:8]}")
        return 0 if ok else 1
    if args.command == "lock":
        refs = GitHubRefs(repo)
        if args.action == "status":
            print(f"lock {describe_lock(read_lock(refs), now)}")
            return 0
        if args.action == "acquire":
            token, why = acquire_lock(refs, now, args.holder)
            print(f"ok token={token} | {why}" if token else why)
            return 0 if token else 1
        if args.action in ("verify", "renew"):
            owned, why = renew_lock(refs, args.token, now, force=args.action == "renew")
            print(why if owned else f"{why}; abort this cycle")
            return 0 if owned else 1
        released, why = release_lock(refs, args.token, now)
        print(why)
        return 0 if released else 1

    if args.apply and args.label != LABEL_OPT_IN:
        parser.error("--label is dry-run only")
    prs = fetch_candidate_prs(repo, args.label)
    main_failing = fetch_main_failing_checks(repo)
    if args.only:
        prs = [p for p in prs if p["number"] in args.only]
    if args.label != LABEL_OPT_IN:
        for pr in prs:  # dry-run simulation: pretend these PRs opted in
            pr["labels"].add(LABEL_OPT_IN)
    plan = []
    for pr in prs:
        attach_state(repo, pr, trusted)
        classes, tests = build_failure_info(repo, pr)
        pr["behind_by"] = behind_by(repo, pr) if not pr["is_draft"] else None
        plan.append(
            decide(
                pr,
                now=now,
                failure_classes=classes,
                failure_tests=tests,
                main_failing=main_failing,
            )
        )
    plan = limit_fixes(plan)

    applied = {}
    if args.apply:
        for entry in plan:
            if entry["action"] == "skip":
                applied[entry["number"]] = []
                continue
            if args.lock_token:
                owned, why = renew_lock(GitHubRefs(repo), args.lock_token, datetime.now(UTC))
                if not owned:
                    applied[entry["number"]] = {"error": f"cycle lock {why}; not acting"}
                    break
            try:
                applied[entry["number"]] = apply_entry(repo, entry, now, trusted)
            except (RuntimeError, ValueError, KeyError, TypeError) as error:
                # One failing GitHub action or malformed response must not abort the other PRs.
                applied[entry["number"]] = {"error": str(error)}
    result = {
        "dry_run": not args.apply,
        "main_failing_checks": sorted(main_failing),
        "counts": summarize(plan),
        "plan": plan,
        "applied": applied,
    }
    if args.apply and args.daily_summary:
        result["daily_summary"] = post_daily_summary(repo, plan, now, trusted)
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
