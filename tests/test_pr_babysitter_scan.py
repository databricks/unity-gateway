"""Decision-logic tests for factory/pr-babysitter/scan.py (pure functions only; no network)."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SCAN_PATH = Path(__file__).resolve().parent.parent / "factory" / "pr-babysitter" / "scan.py"
_spec = importlib.util.spec_from_file_location("pr_babysitter_scan", SCAN_PATH)
scan = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = scan
_spec.loader.exec_module(scan)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
HEAD = "a" * 40
OLD_HEAD = "b" * 40
ME = "rohita5l"


def ago(minutes: float) -> datetime:
    return NOW - timedelta(minutes=minutes)


def ev(kind: str, minutes_ago: float, **attrs: str) -> dict:
    return {"kind": kind, "at": ago(minutes_ago), **attrs}


def acked() -> dict:
    return ev("ack", 300)


def make_pr(**overrides) -> dict:
    """A PR that is fully merge-ready and already acknowledged; tests break one thing at a time."""
    pr = {
        "number": 7,
        "url": "https://github.com/databricks/unity-gateway/pull/7",
        "author": "alice",
        "state": "OPEN",
        "is_draft": False,
        "base": "main",
        "head_sha": HEAD,
        "head_started_at": ago(120),
        "author_association": "MEMBER",
        "state_error": None,
        "cross_repo": False,
        "mergeable": "MERGEABLE",
        "labels": {"babysit", "ready-to-approve"},
        "approved": False,
        "touches_cli_py": False,
        "reset_at": None,
        "threads": [],
        "bot_reviews": [{"commit": HEAD, "at": ago(60)}],
        "events": [acked()],
        "checks": {"test": "success", "e2e": "success"},
        "failed_runs": {},
        "failed_conclusions": {},
        "fork_integration": "success",
    }
    pr.update(overrides)
    return pr


def run(pr: dict, **kwargs) -> dict:
    return scan.decide(pr, now=NOW, **kwargs)


def dispatch(task: str, minutes_ago: float) -> dict:
    return ev("dispatch", minutes_ago, task=task, sha=OLD_HEAD)


def requested(cmd: str, minutes_ago: float, sha: str = HEAD) -> dict:
    return ev("requested", minutes_ago, cmd=cmd, sha=sha)


def bot_thread(resolved: bool = False, author: str = "github-actions") -> dict:
    return {"id": "T1", "resolved": resolved, "author": author}


class TestSkips:
    def test_merge_ready_baseline(self):
        assert run(make_pr())["action"] == "merge-ready"

    @pytest.mark.parametrize(
        ("overrides", "reason"),
        [
            ({"is_draft": True}, "draft"),
            ({"state": "CLOSED"}, "not open"),
            ({"state": "MERGED"}, "not open"),
            ({"labels": {"ready-to-approve"}}, "not opted in"),
            ({"labels": {"babysit", "babysit:needs-human"}}, "needs-human"),
            ({"base": "release"}, "base is not main"),
            ({"cross_repo": True}, "fork PR"),
            ({"author_association": "CONTRIBUTOR"}, "not a MEMBER or OWNER"),
            ({"author_association": "NONE"}, "not a MEMBER or OWNER"),
            ({"state_error": "malformed state comment 5: boom"}, "malformed state comment"),
        ],
    )
    def test_skipped(self, overrides, reason):
        entry = run(make_pr(**overrides))
        assert entry["action"] == "skip"
        assert reason in entry["reason"]

    def test_skipped_pr_never_gets_ack(self):
        assert "post_ack" not in run(make_pr(is_draft=True, events=[]))


class TestAck:
    def test_ack_when_missing_combines_with_next_action(self):
        entry = run(make_pr(events=[], mergeable="CONFLICTING"))
        assert entry["post_ack"] is True
        assert entry["action"] == "fix"

    def test_ack_never_repeated(self):
        assert run(make_pr())["post_ack"] is False

    def test_ack_survives_a_counter_reset(self):
        pr = make_pr(events=[ev("ack", 500)], reset_at=ago(100))
        assert run(pr)["post_ack"] is False


class TestConflict:
    def test_conflict_fix(self):
        entry = run(make_pr(mergeable="CONFLICTING"))
        assert (entry["action"], entry["task"]) == ("fix", "conflict")

    def test_conflict_cap_escalates(self):
        pr = make_pr(
            mergeable="CONFLICTING",
            events=[acked(), dispatch("conflict", 200), dispatch("conflict", 100)],
        )
        assert run(pr)["action"] == "escalate"

    def test_conflict_allowed_on_factory_approved_pr(self):
        pr = make_pr(
            mergeable="CONFLICTING", labels={"babysit", "ci-factory-approval"}, approved=True
        )
        assert run(pr)["action"] == "fix"

    def test_fork_pr_is_never_touched(self):
        pr = make_pr(mergeable="CONFLICTING", cross_repo=True)
        assert run(pr)["action"] == "skip"


class TestCapReset:
    def test_attempts_before_needs_human_removal_do_not_count(self):
        events = [acked(), dispatch("conflict", 200), dispatch("conflict", 150)]
        pr = make_pr(mergeable="CONFLICTING", events=events, reset_at=ago(100))
        assert run(pr)["action"] == "fix"

    def test_attempts_after_removal_count(self):
        events = [acked(), dispatch("conflict", 90), dispatch("conflict", 80)]
        pr = make_pr(mergeable="CONFLICTING", events=events, reset_at=ago(100))
        assert run(pr)["action"] == "escalate"

    def test_old_requests_on_same_head_are_forgotten_after_reset(self):
        events = [acked(), requested("ug-review", 30)]
        pr = make_pr(bot_reviews=[], events=events, reset_at=ago(10))
        assert run(pr)["action"] == "comment-ug-review"


class TestReviewThreads:
    def test_unresolved_bot_thread_fix(self):
        entry = run(make_pr(threads=[bot_thread()]))
        assert (entry["action"], entry["task"]) == ("fix", "review-fix")
        assert entry["thread_ids"] == ["T1"]

    def test_resolved_bot_thread_ignored(self):
        assert run(make_pr(threads=[bot_thread(resolved=True)]))["action"] == "merge-ready"

    def test_round_cap_escalates(self):
        events = [acked()] + [dispatch("review-fix", 600 - i * 100) for i in range(6)]
        entry = run(make_pr(threads=[bot_thread()], events=events))
        assert entry["action"] == "escalate"
        assert "cap" in entry["reason"]

    def test_two_rounds_still_fix(self):
        events = [acked()] + [dispatch("review-fix", 600 - i * 100) for i in range(2)]
        assert run(make_pr(threads=[bot_thread()], events=events))["action"] == "fix"

    def test_five_rounds_still_fix(self):
        events = [acked()] + [dispatch("review-fix", 600 - i * 100) for i in range(5)]
        assert run(make_pr(threads=[bot_thread()], events=events))["action"] == "fix"

    def test_factory_approved_pr_is_not_pushed_to(self):
        pr = make_pr(
            threads=[bot_thread()], labels={"babysit", "ci-factory-approval"}, approved=True
        )
        assert run(pr)["action"] == "wait"

    def test_label_without_approval_still_fixable(self):
        pr = make_pr(threads=[bot_thread()], labels={"babysit", "ci-factory-approval"})
        assert run(pr)["action"] == "fix"

    def test_human_thread_blocks_ready_but_is_not_fixed(self):
        entry = run(make_pr(threads=[bot_thread(author="bob")]))
        assert entry["action"] == "wait-human-threads"


class TestFailedChecks:
    failed = {"checks": {"test": "failure", "e2e": "success"}, "failed_runs": {"test": 99}}

    def test_non_infra_failure_gets_one_rerun_first(self):
        entry = run(make_pr(**self.failed), failure_classes={"test": "other"})
        assert entry["action"] == "rerun-failed"
        assert entry["run_ids"] == [99]

    def test_after_the_rerun_a_non_infra_failure_is_fixed(self):
        pr = make_pr(**self.failed, events=[acked(), ev("rerun", 30, sha=HEAD)])
        entry = run(pr, failure_classes={"test": "other"})
        assert (entry["action"], entry["task"]) == ("fix", "ci-fix")

    def test_unclassified_failure_is_non_infra(self):
        pr = make_pr(**self.failed, events=[acked(), ev("rerun", 30, sha=HEAD)])
        assert run(pr)["task"] == "ci-fix"

    def test_infra_failure_gets_two_reruns_then_escalates(self):
        classes = {"test": "infra"}
        one = make_pr(**self.failed, events=[acked(), ev("rerun", 30, sha=HEAD)])
        assert run(one, failure_classes=classes)["action"] == "rerun-failed"
        two = make_pr(
            **self.failed, events=[acked(), ev("rerun", 30, sha=HEAD), ev("rerun", 20, sha=HEAD)]
        )
        assert run(two, failure_classes=classes)["action"] == "escalate"

    def test_reruns_on_older_head_do_not_count(self):
        pr = make_pr(**self.failed, events=[acked(), ev("rerun", 30, sha=OLD_HEAD)])
        assert run(pr, failure_classes={"test": "other"})["action"] == "rerun-failed"

    def test_ci_fix_cap_escalates(self):
        events = [
            acked(),
            ev("rerun", 30, sha=HEAD),
            dispatch("ci-fix", 200),
            dispatch("ci-fix", 100),
        ]
        assert run(make_pr(**self.failed, events=events))["action"] == "escalate"

    def test_failing_on_main_gets_one_rerun_to_confirm_then_escalates(self):
        entry = run(make_pr(**self.failed), main_failing={"test"})
        assert (entry["action"], entry["run_ids"]) == ("rerun-failed", [99])
        pr = make_pr(**self.failed, events=[acked(), ev("rerun", 30, sha=HEAD)])
        entry = run(pr, main_failing={"test"})
        assert entry["action"] == "escalate"
        assert "pre-existing on main" in entry["reason"]

    def test_mixed_failures_are_treated_as_non_infra(self):
        pr = make_pr(
            checks={"test": "failure", "e2e": "failure"},
            failed_runs={"test": 1, "e2e": 2},
            events=[acked(), ev("rerun", 30, sha=HEAD)],
        )
        entry = run(pr, failure_classes={"test": "infra", "e2e": "other"})
        assert entry["task"] == "ci-fix"

    def test_missing_run_id_escalates(self):
        pr = make_pr(checks={"test": "failure", "e2e": "success"})
        assert run(pr)["action"] == "escalate"

    def test_approved_pr_not_pushed_for_real_failure(self):
        pr = make_pr(
            **self.failed,
            labels={"babysit", "ci-factory-approval"},
            approved=True,
            events=[acked(), ev("rerun", 30, sha=HEAD)],
        )
        assert run(pr)["action"] == "wait"

    def test_conflict_precedes_review_threads_precedes_failures(self):
        pr = make_pr(mergeable="CONFLICTING", threads=[bot_thread()], **self.failed)
        assert run(pr)["task"] == "conflict"
        pr = make_pr(threads=[bot_thread()], **self.failed)
        assert run(pr)["task"] == "review-ci-fix"


class TestMissingChecks:
    def test_checks_never_started_escalate_after_30_minutes(self):
        pr = make_pr(checks={"e2e": "success"}, head_started_at=ago(31))
        assert run(pr)["action"] == "escalate"

    def test_checks_not_yet_started_wait(self):
        pr = make_pr(checks={}, head_started_at=ago(10))
        assert run(pr)["action"] == "wait"

    def test_unknown_push_time_records_a_sighting_instead_of_escalating(self):
        entry = run(make_pr(checks={}, head_started_at=None))
        assert (entry["action"], entry["record_seen"]) == ("wait", True)

    def test_sighting_older_than_30_minutes_escalates(self):
        events = [acked(), ev("seen", 40, sha=HEAD)]
        pr = make_pr(checks={}, head_started_at=None, events=events)
        assert run(pr)["action"] == "escalate"

    def test_old_commit_date_is_irrelevant(self):
        pr = make_pr(checks={}, head_started_at=ago(1))
        assert run(pr)["action"] == "wait"


class TestClassifyFailure:
    @pytest.mark.parametrize(
        "log",
        [
            "The runner has received a shutdown signal",
            "The hosted runner: GitHub Actions 12 lost communication with the server",
            "GitHub Actions had an internal error",
            "Failed to download uv",
            "Set up job failed",
        ],
    )
    def test_runner_and_setup_failures_are_infra(self, log):
        assert scan.classify_failure(log) == "infra"

    def test_startup_failure_conclusion_is_infra(self):
        assert scan.classify_failure("", "STARTUP_FAILURE") == "infra"

    @pytest.mark.parametrize(
        "log",
        [
            "FAILED tests/test_x.py::test_y - AssertionError",
            "requests.exceptions.ReadTimeout: HTTPSConnectionPool",
            "ERROR: HTTP 503 from registry",
            "Connection refused",
            "The operation was canceled.",
            "",
        ],
    )
    def test_everything_else_is_not_infra(self, log):
        assert scan.classify_failure(log) == "other"


class TestMainFailing:
    def check(self, name, conclusion, status="COMPLETED", started="2026-12-08T10:00:00Z"):
        return {"name": name, "status": status, "conclusion": conclusion, "startedAt": started}

    def test_latest_completed_run_decides(self):
        commits = [
            {"checks": [self.check("test", None, "IN_PROGRESS")]},
            {"checks": [self.check("test", "FAILURE"), self.check("e2e", "SUCCESS")]},
            {"checks": [self.check("e2e", "FAILURE")]},
        ]
        assert scan.main_failing_from_history(commits) == {"test"}

    def test_latest_attempt_wins_within_a_commit(self):
        commits = [
            {
                "checks": [
                    self.check("test", "FAILURE", started="2026-12-08T09:00:00Z"),
                    self.check("test", "SUCCESS", started="2026-12-08T10:00:00Z"),
                ]
            }
        ]
        assert scan.main_failing_from_history(commits) == set()


class TestUgReview:
    def test_no_review_on_head_requests_it(self):
        entry = run(make_pr(bot_reviews=[{"commit": OLD_HEAD, "at": ago(500)}], labels={"babysit"}))
        assert entry["action"] == "comment-ug-review"

    def test_recent_request_for_this_head_waits(self):
        pr = make_pr(bot_reviews=[], events=[acked(), requested("ug-review", 10)])
        assert run(pr)["action"] == "wait"

    def test_request_for_another_head_does_not_count(self):
        pr = make_pr(bot_reviews=[], events=[acked(), requested("ug-review", 5, OLD_HEAD)])
        assert run(pr)["action"] == "comment-ug-review"

    def test_old_unanswered_request_is_retried(self):
        pr = make_pr(bot_reviews=[], events=[acked(), requested("ug-review", 100)])
        assert run(pr)["action"] == "comment-ug-review"

    def test_three_unanswered_requests_escalate(self):
        reqs = [requested("ug-review", 200 - 50 * i) for i in range(3)]
        assert run(make_pr(bot_reviews=[], events=[acked(), *reqs]))["action"] == "escalate"

    def test_rerequest_on_reviewed_head_waits_for_the_new_review(self):
        pr = make_pr(
            events=[acked(), requested("ug-review", 5)],
            bot_reviews=[{"commit": HEAD, "at": ago(30)}],
        )
        assert run(pr)["action"] == "wait"

    def test_rerequest_answered_by_a_newer_review_proceeds(self):
        pr = make_pr(
            events=[acked(), requested("ug-review", 20)],
            bot_reviews=[{"commit": HEAD, "at": ago(10)}],
        )
        assert run(pr)["action"] == "merge-ready"


class TestReviewOutcome:
    def test_review_without_label_escalates_after_lag(self):
        entry = run(make_pr(labels={"babysit"}))
        assert entry["action"] == "escalate"
        assert "ready-to-approve" in entry["reason"]

    def test_cli_py_is_called_out(self):
        entry = run(make_pr(labels={"babysit"}, touches_cli_py=True))
        assert "cli.py" in entry["reason"]

    def test_fresh_review_waits_for_label(self):
        pr = make_pr(labels={"babysit"}, bot_reviews=[{"commit": HEAD, "at": ago(2)}])
        assert run(pr)["action"] == "wait"

    def test_review_of_older_head_is_not_approval(self):
        pr = make_pr(bot_reviews=[{"commit": OLD_HEAD, "at": ago(60)}])
        assert run(pr)["action"] == "comment-ug-review"


class TestForkIntegration:
    def test_missing_status_requests_integration_test(self):
        assert run(make_pr(fork_integration=None))["action"] == "comment-integration-test"

    def test_fresh_head_settles_first(self):
        pr = make_pr(fork_integration=None, head_started_at=ago(2))
        assert run(pr)["action"] == "wait"

    def test_recent_request_waits(self):
        pr = make_pr(fork_integration=None, events=[acked(), requested("integration-test", 15)])
        assert run(pr)["action"] == "wait"

    def test_requests_for_another_head_do_not_count(self):
        pr = make_pr(
            fork_integration=None, events=[acked(), requested("integration-test", 5, OLD_HEAD)]
        )
        assert run(pr)["action"] == "comment-integration-test"

    def test_stale_requests_escalate_at_cap(self):
        reqs = [requested("integration-test", 200 - 60 * i) for i in range(2)]
        assert run(make_pr(fork_integration=None, events=[acked(), *reqs]))["action"] == "escalate"

    def test_pending_waits(self):
        assert run(make_pr(fork_integration="pending"))["action"] == "wait"

    def test_unknown_push_time_waits_and_records_a_sighting(self):
        entry = run(make_pr(fork_integration=None, head_started_at=None))
        assert (entry["action"], entry["record_seen"]) == ("wait", True)

    def test_known_sighting_allows_the_request(self):
        pr = make_pr(
            fork_integration=None,
            head_started_at=None,
            events=[acked(), ev("seen", 20, sha=HEAD)],
        )
        assert run(pr)["action"] == "comment-integration-test"

    def test_failure_retries_once_then_escalates(self):
        first = [acked(), requested("integration-test", 90)]
        assert (
            run(make_pr(fork_integration="failure", events=first))["action"]
            == "comment-integration-test"
        )
        second = [*first, requested("integration-test", 60)]
        assert run(make_pr(fork_integration="failure", events=second))["action"] == "escalate"

    def test_failure_after_repost_is_pending_for_45_minutes(self):
        pr = make_pr(
            fork_integration="failure", events=[acked(), requested("integration-test", 20)]
        )
        assert run(pr)["action"] == "wait"

    def test_integration_requested_only_after_review_is_approved(self):
        pr = make_pr(fork_integration=None, labels={"babysit"})
        assert run(pr)["action"] == "escalate"


class TestReadyAndWaiting:
    def test_pending_required_check_waits(self):
        assert run(make_pr(checks={"test": "pending", "e2e": "success"}))["action"] == "wait"

    def test_unknown_mergeability_waits(self):
        assert run(make_pr(mergeable="UNKNOWN"))["action"] == "wait"

    def test_merge_ready_is_report_only(self):
        entry = run(make_pr())
        assert entry["action"] == "merge-ready"
        assert set(entry) >= {"number", "url", "reason"}


class TestStateComment:
    def test_roundtrip(self):
        events = [ev("ack", 10), ev("requested", 5, cmd="ug-review", sha=HEAD)]
        body = scan.render_state(events)
        state = scan.extract_state([{"id": 5, "author": ME, "body": body}], {ME})
        assert state["id"] == 5
        assert [(e["kind"], e["at"]) for e in state["events"]] == [
            (e["kind"], e["at"]) for e in events
        ]
        assert state["events"][1]["sha"] == HEAD

    def test_state_from_untrusted_author_is_ignored(self):
        body = scan.render_state([ev("ack", 10)])
        assert scan.extract_state([{"id": 1, "author": "mallory", "body": body}], {ME}) is None

    def test_state_is_capped(self):
        body = scan.render_state([ev("rerun", 1, sha=str(i)) for i in range(scan.MAX_EVENTS + 50)])
        state = scan.extract_state([{"id": 1, "author": ME, "body": body}], {ME})
        assert len(state["events"]) == scan.MAX_EVENTS


class TestMalformedState:
    @pytest.mark.parametrize(
        "payload",
        ['{"events":[{"kind":"ack"}]}', '{"events":[{"at":"2026-12-08T10:00:00Z"}]}', "{not json}"],
    )
    def test_malformed_state_raises_a_state_error(self, payload):
        body = f"<!-- pr-babysitter:state {payload} -->"
        with pytest.raises(scan.StateError):
            scan.extract_state([{"id": 1, "author": ME, "body": body}], {ME})


class TestCycleLock:
    def _record(self, message: str) -> scan.LockRecord:
        return scan.parse_lock("sha", "tree", message)

    def held(self, expires_in: float) -> scan.LockRecord:
        expires = NOW + timedelta(minutes=expires_in)
        return self._record(
            scan.render_lock_message("held", "abc123", "box", ago(5), ago(1), expires)
        )

    def test_unexpired_held_lock_is_live(self):
        assert self.held(1).live(NOW)

    def test_expired_held_lock_is_not_live(self):
        assert not self.held(-1).live(NOW)

    def test_released_lock_is_not_live(self):
        assert not self._record(scan.render_lock_message("free", heartbeat=ago(1))).live(NOW)

    def test_message_roundtrip(self):
        lock = self.held(10)
        assert (lock.state, lock.token, lock.holder) == ("held", "abc123", "box")
        assert lock.expires == NOW + timedelta(minutes=10)

    def test_unreadable_message_counts_as_free(self):
        assert not self._record("pr-babysitter:lock state=held expires=garbage").live(NOW)

    def test_holder_with_spaces_survives(self):
        message = scan.render_lock_message("held", "t", "pr-babysitter 2026-12-08", NOW, NOW, NOW)
        assert self._record(message).holder == "pr-babysitter_2026-12-08"

    def test_status_line_names_holder_age_and_expiry(self):
        line = scan.describe_lock(self.held(10), NOW)
        assert "token=abc123" in line and "holder=box" in line
        assert "acquired 5m00s ago" in line and "expires in 10m00s" in line

    def test_ttl_is_under_two_ticks(self):
        assert scan.LOCK_TTL < timedelta(minutes=30)


class TestAuthorWins:
    def test_push_allowed_when_head_unchanged(self):
        assert scan.fixer_may_push(HEAD, HEAD)

    def test_push_refused_when_author_pushed_meanwhile(self):
        assert not scan.fixer_may_push(HEAD, OLD_HEAD)

    def test_push_refused_without_start_sha(self):
        assert not scan.fixer_may_push("", "")


class TestCli:
    def test_scan_options_exist_only_on_the_subcommand(self):
        parser = scan.build_parser()
        assert parser.parse_args(["scan", "--apply"]).apply is True
        with pytest.raises(SystemExit):
            parser.parse_args(["--apply"])

    def test_subcommand_is_required(self):
        with pytest.raises(SystemExit):
            scan.build_parser().parse_args([])


class TestPlanHelpers:
    def _plan(self, n):
        return [
            {"number": i, "action": "fix", "reason": "x", "url": "", "author": "a"}
            for i in range(1, n + 1)
        ]

    def test_cycle_cap_defers_extra_fixes(self):
        plan = scan.limit_fixes(self._plan(5))
        assert [e["action"] for e in plan] == ["fix"] * 3 + ["wait"] * 2

    def test_summarize(self):
        counts = scan.summarize([{"action": "wait"}, {"action": "wait"}, {"action": "skip"}])
        assert counts == {"wait": 2, "skip": 1}

    def test_summary_lists_ready_and_escalated(self):
        plan = [
            {"number": 1, "action": "merge-ready", "reason": "ok", "url": "u1", "author": "a"},
            {"number": 2, "action": "escalate", "reason": "stuck", "url": "u2", "author": "b"},
        ]
        text = scan.render_summary(plan, "2026-12-08")
        assert "pr-babysitter:daily date=2026-12-08" in text
        assert "u1" in text and "u2" in text and "stuck" in text


class TestNormalize:
    def _node(self, contexts, unlabeled=()):
        return {
            "number": 1,
            "url": "u",
            "title": "t",
            "state": "OPEN",
            "isDraft": False,
            "baseRefName": "main",
            "headRefOid": HEAD,
            "mergeable": "MERGEABLE",
            "authorAssociation": "MEMBER",
            "isCrossRepository": False,
            "author": {"login": "alice"},
            "labels": {"nodes": [{"name": "babysit"}]},
            "files": {"nodes": [{"path": "src/ucode/cli.py"}]},
            "reviewThreads": {"nodes": []},
            "reviews": {"nodes": []},
            "comments": {"nodes": []},
            "timelineItems": {
                "nodes": [{"createdAt": at, "label": {"name": name}} for name, at in unlabeled]
            },
            "commits": {
                "nodes": [
                    {
                        "commit": {
                            "committedDate": "2026-12-08T10:00:00Z",
                            "statusCheckRollup": {"contexts": {"nodes": contexts}},
                        }
                    }
                ]
            },
        }

    def _check(self, conclusion, started, name="test", url=""):
        return {
            "__typename": "CheckRun",
            "name": name,
            "status": "COMPLETED" if conclusion else "IN_PROGRESS",
            "conclusion": conclusion,
            "startedAt": started,
            "detailsUrl": url,
        }

    def test_checks_and_fork_integration(self):
        contexts = [
            self._check("FAILURE", "2026-12-08T10:01:00Z", url="https://x/actions/runs/123/job/4"),
            self._check(None, "2026-12-08T10:01:00Z", name="e2e"),
            {"__typename": "StatusContext", "context": "Fork integration", "state": "SUCCESS"},
        ]
        pr = scan.normalize_pr(self._node(contexts))
        assert pr["checks"] == {"test": "failure", "e2e": "pending"}
        assert pr["failed_runs"] == {"test": 123}
        assert pr["failed_conclusions"] == {"test": "FAILURE"}
        assert pr["fork_integration"] == "success"
        assert pr["touches_cli_py"] is True

    def test_ci_start_and_fork_integration_time(self):
        ci = self._check(None, "2026-12-08T10:05:00Z", name="Checks")
        ci["checkSuite"] = {"workflowRun": {"workflow": {"name": "CI"}}}
        other = self._check("SUCCESS", "2026-12-08T10:01:00Z", name="zizmor")
        other["checkSuite"] = {"workflowRun": {"workflow": {"name": "zizmor"}}}
        status = {
            "__typename": "StatusContext",
            "context": "Fork integration",
            "state": "PENDING",
            "createdAt": "2026-12-08T10:02:00Z",
        }
        pr = scan.normalize_pr(self._node([ci, other, status]))
        assert pr["ci_started_at"] == datetime(2026, 12, 8, 10, 5, tzinfo=UTC)
        assert pr["head_started_at"] == datetime(2026, 12, 8, 10, 1, tzinfo=UTC)
        assert pr["fork_integration_at"] == datetime(2026, 12, 8, 10, 2, tzinfo=UTC)

    def test_no_ci_check_runs_means_ci_not_started(self):
        other = self._check("SUCCESS", "2026-12-08T10:01:00Z", name="zizmor")
        assert scan.normalize_pr(self._node([other]))["ci_started_at"] is None

    def test_rerun_attempt_supersedes_older_failure(self):
        contexts = [
            self._check("SUCCESS", "2026-12-08T11:00:00Z"),
            self._check("FAILURE", "2026-12-08T10:00:00Z", url="https://x/actions/runs/9/job/1"),
        ]
        pr = scan.normalize_pr(self._node(contexts))
        assert pr["checks"]["test"] == "success"
        assert pr["failed_runs"] == {}

    def test_queued_rerun_supersedes_the_old_failed_attempt(self):
        queued = self._check(None, None)
        queued["status"] = "QUEUED"
        failed = self._check(
            "FAILURE", "2026-12-08T10:00:00Z", url="https://x/actions/runs/9/job/1"
        )
        for contexts in ([failed, queued], [queued, failed]):
            pr = scan.normalize_pr(self._node(contexts))
            assert pr["checks"]["test"] == "pending"
            assert pr["failed_runs"] == {}

    def test_head_start_is_the_earliest_check_start(self):
        contexts = [
            self._check("SUCCESS", "2026-12-08T11:00:00Z"),
            self._check("SUCCESS", "2026-12-08T10:30:00Z", name="e2e"),
        ]
        pr = scan.normalize_pr(self._node(contexts))
        assert pr["head_started_at"] == datetime(2026, 12, 8, 10, 30, tzinfo=UTC)
        assert scan.normalize_pr(self._node([]))["head_started_at"] is None

    def test_reset_is_latest_needs_human_removal(self):
        unlabeled = [
            ("babysit:needs-human", "2026-12-07T10:00:00Z"),
            ("other", "2026-12-08T11:00:00Z"),
            ("babysit:needs-human", "2026-12-08T09:00:00Z"),
        ]
        pr = scan.normalize_pr(self._node([], unlabeled))
        assert pr["reset_at"] == datetime(2026, 12, 8, 9, 0, tzinfo=UTC)


class TestContextPagination:
    def test_contexts_beyond_the_first_page_are_fetched(self, monkeypatch):
        later = [{"__typename": "CheckRun", "name": "test"}]
        calls = []

        def fake_graphql(query, **variables):
            calls.append(variables["cursor"])
            contexts = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": later}
            return {"repository": {"object": {"statusCheckRollup": {"contexts": contexts}}}}

        monkeypatch.setattr(scan, "graphql", fake_graphql)
        first = [{"__typename": "CheckRun", "name": "shard"}]
        rollup = {
            "contexts": {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": first}
        }
        nodes = scan.complete_contexts("o/r", "abc", rollup)
        assert [n["name"] for n in nodes] == ["shard", "test"]
        assert calls == ["c1"]

    def test_no_rollup_means_no_contexts(self):
        assert scan.complete_contexts("o/r", "abc", None) == []


class TestRequiredChecksNotStarted:
    def test_no_review_or_integration_request_until_checks_started(self):
        pr = make_pr(checks={}, bot_reviews=[], fork_integration=None, head_started_at=ago(10))
        entry = run(pr)
        assert entry["action"] == "wait"
        assert "have not started" in entry["reason"]

    def test_partially_started_checks_still_wait(self):
        pr = make_pr(checks={"test": "pending"}, bot_reviews=[], head_started_at=ago(10))
        assert run(pr)["action"] == "wait"

    def test_review_is_requested_once_checks_have_started(self):
        pr = make_pr(
            checks={"test": "pending", "e2e": "pending"}, bot_reviews=[], labels={"babysit"}
        )
        assert run(pr)["action"] == "comment-ug-review"


class TestUnknownMergeability:
    def test_fresh_head_waits_instead_of_counting_as_conflict_free(self):
        pr = make_pr(
            mergeable="UNKNOWN", bot_reviews=[], labels={"babysit"}, head_started_at=ago(5)
        )
        entry = run(pr)
        assert entry["action"] == "wait"
        assert "still computing" in entry["reason"]

    def test_unseen_head_records_its_first_sighting(self):
        entry = run(make_pr(mergeable="UNKNOWN", head_started_at=None))
        assert entry["action"] == "wait" and entry["record_seen"] is True

    def test_persistent_unknown_falls_through_instead_of_wedging(self):
        pr = make_pr(
            mergeable="UNKNOWN", bot_reviews=[], labels={"babysit"}, head_started_at=ago(45)
        )
        assert run(pr)["action"] == "comment-ug-review"

    def test_persistent_unknown_is_never_merge_ready(self):
        entry = run(make_pr(mergeable="UNKNOWN", head_started_at=ago(45)))
        assert entry["action"] == "wait" and "mergeability is UNKNOWN" in entry["reason"]

    def test_conflict_still_wins(self):
        assert run(make_pr(mergeable="CONFLICTING"))["task"] == "conflict"


class TestRequiredChecksWhileCiRuns:
    def test_review_is_requested_before_the_aggregator_checks_report(self):
        pr = make_pr(
            checks={"test": "success"},
            bot_reviews=[],
            labels={"babysit"},
            head_started_at=ago(45),
            ci_started_at=ago(44),
        )
        assert run(pr)["action"] == "comment-ug-review"

    def test_slow_ci_is_not_escalated_as_never_started(self):
        pr = make_pr(checks={}, head_started_at=ago(90), ci_started_at=ago(89))
        entry = run(pr)
        assert entry["action"] == "wait" and entry["reason"] == "required checks pending"

    def test_required_checks_that_never_report_escalate_eventually(self):
        pr = make_pr(checks={"test": "success"}, head_started_at=ago(200), ci_started_at=ago(190))
        entry = run(pr)
        assert entry["action"] == "escalate" and "never reported" in entry["reason"]

    def test_head_whose_ci_never_ran_escalates(self):
        # e.g. a head the babysitter pushed, or a PR whose workflow files don't load.
        entry = run(make_pr(checks={}, head_started_at=ago(45), ci_started_at=None))
        assert entry["action"] == "escalate" and "did not run" in entry["reason"]


class TestStuckForkIntegration:
    def test_recent_pending_waits(self):
        pr = make_pr(fork_integration="pending", fork_integration_at=ago(30))
        assert run(pr)["action"] == "wait"

    def test_pending_past_the_limit_is_retried(self):
        pr = make_pr(fork_integration="pending", fork_integration_at=ago(150))
        entry = run(pr)
        assert entry["action"] == "comment-integration-test"
        assert "stuck pending" in entry["reason"]

    def test_stuck_pending_retries_are_capped(self):
        reqs = [requested("integration-test", 300), requested("integration-test", 200)]
        pr = make_pr(
            fork_integration="pending", fork_integration_at=ago(150), events=[acked(), *reqs]
        )
        assert run(pr)["action"] == "escalate"


class TestPinnedIntegrationRequest:
    def test_integration_test_is_posted_with_the_head_sha_and_recorded(self, monkeypatch):
        posted, events = [], []
        monkeypatch.setattr(scan, "comment", lambda repo, number, body: posted.append(body))
        monkeypatch.setattr(
            scan, "append_event", lambda repo, number, event, trusted: events.append(event)
        )
        entry = {
            "number": 7,
            "author": "alice",
            "head_sha": HEAD,
            "action": "comment-integration-test",
            "reason": "x",
        }
        scan.apply_entry("o/r", entry, NOW, {ME})
        assert posted == [f"/integration-test {HEAD}"]
        assert (events[0]["cmd"], events[0]["sha"]) == ("integration-test", HEAD)


def author_pushed(task: str, sha: str = OLD_HEAD, minutes_ago: float = 5) -> dict:
    return ev("fixer-done", minutes_ago, task=task, sha=sha, outcome="author-pushed")


class TestDiscardedAttempts:
    def test_author_pushed_dispatch_does_not_count_toward_review_cap(self):
        events = [
            acked(),
            dispatch("review-fix", 300),
            dispatch("review-fix", 200),
            dispatch("review-fix", 100),
            author_pushed("review-fix"),
        ]
        pr = make_pr(threads=[bot_thread()], events=events)
        assert run(pr)["action"] == "fix"
        assert run(pr, caps=scan.Caps(review_fix_rounds=3))["action"] == "fix"

    def test_pushed_dispatches_still_count(self):
        events = [
            acked(),
            dispatch("review-fix", 300),
            dispatch("review-fix", 200),
            dispatch("review-fix", 100),
            ev("fixer-done", 5, task="review-fix", sha=OLD_HEAD, outcome="pushed"),
        ]
        entry = run(
            make_pr(threads=[bot_thread()], events=events), caps=scan.Caps(review_fix_rounds=3)
        )
        assert entry["action"] == "escalate" and "cap" in entry["reason"]

    def test_legacy_author_pushed_without_task_matches_by_head(self):
        # Events written before fixer.md passed --task have no task on fixer-done.
        events = [
            acked(),
            dispatch("review-fix", 300),
            dispatch("review-fix", 200),
            dispatch("review-fix", 100),
            ev("fixer-done", 5, sha=OLD_HEAD, outcome="author-pushed"),
        ]
        entry = run(
            make_pr(threads=[bot_thread()], events=events), caps=scan.Caps(review_fix_rounds=3)
        )
        assert entry["action"] == "fix"

    def test_author_pushed_for_another_task_does_not_exclude(self):
        events = [
            acked(),
            dispatch("review-fix", 300),
            dispatch("review-fix", 200),
            dispatch("review-fix", 100),
            author_pushed("ci-fix"),
        ]
        entry = run(
            make_pr(threads=[bot_thread()], events=events), caps=scan.Caps(review_fix_rounds=3)
        )
        assert entry["action"] == "escalate"

    def test_author_pushed_for_another_head_does_not_exclude(self):
        events = [
            acked(),
            dispatch("review-fix", 300),
            dispatch("review-fix", 200),
            dispatch("review-fix", 100),
            author_pushed("review-fix", sha="c" * 40),
        ]
        entry = run(
            make_pr(threads=[bot_thread()], events=events), caps=scan.Caps(review_fix_rounds=3)
        )
        assert entry["action"] == "escalate"

    def test_discarded_conflict_attempt_does_not_use_up_conflict_cap(self):
        events = [acked(), dispatch("conflict", 200), author_pushed("conflict")]
        pr = make_pr(mergeable="CONFLICTING", events=events)
        assert run(pr, caps=scan.Caps(conflict_fix_attempts=2))["action"] == "fix"
        pr = make_pr(
            mergeable="CONFLICTING",
            events=[
                acked(),
                dispatch("conflict", 200),
                dispatch("conflict", 100),
                author_pushed("conflict"),
            ],
        )
        assert run(pr, caps=scan.Caps(conflict_fix_attempts=2))["action"] == "fix"

    def test_discarded_ci_attempt_does_not_use_up_ci_cap(self):
        events = [acked(), dispatch("ci-fix", 200), author_pushed("ci-fix")]
        pr = make_pr(
            checks={"test": "failure", "e2e": "success"},
            failed_runs={"test": 1},
            events=events + [ev("rerun", 150, sha=HEAD)],
        )
        entry = run(pr, failure_classes={"test": "other"}, caps=scan.Caps(ci_fix_attempts=1))
        assert entry["action"] == "fix" and entry["task"] == "ci-fix"


class TestBranchUpdate:
    def test_behind_but_otherwise_green_plans_update_branch(self):
        entry = run(make_pr(behind_by=3))
        assert entry["action"] == "update-branch"
        assert entry["behind_by"] == 3

    def test_behind_while_ci_is_running_does_nothing_yet(self):
        pr = make_pr(
            behind_by=3, checks={"test": "success"}, head_started_at=ago(10), ci_started_at=ago(5)
        )
        entry = run(pr)
        assert entry["action"] == "wait"
        assert entry["reason"] == "required checks pending"

    def test_behind_before_ci_starts_does_nothing_yet(self):
        pr = make_pr(behind_by=3, checks={}, head_started_at=ago(5), ci_started_at=None)
        entry = run(pr)
        assert entry["action"] == "wait"

    def test_behind_with_pending_human_thread_does_not_update(self):
        entry = run(make_pr(behind_by=3, threads=[bot_thread(author="bob")]))
        assert entry["action"] == "wait-human-threads"

    def test_conflict_takes_priority_over_update(self):
        entry = run(make_pr(behind_by=3, mergeable="CONFLICTING"))
        assert (entry["action"], entry["task"]) == ("fix", "conflict")

    def test_up_to_date_is_merge_ready(self):
        assert run(make_pr(behind_by=0))["action"] == "merge-ready"

    def test_unknown_lag_is_merge_ready_without_update(self):
        assert run(make_pr(behind_by=None))["action"] == "merge-ready"

    def test_factory_approved_pr_is_not_pushed_to_for_update(self):
        pr = make_pr(
            behind_by=3,
            labels={"babysit", "ready-to-approve", "ci-factory-approval"},
            approved=True,
        )
        assert run(pr)["action"] == "merge-ready"

    def test_update_is_tried_once_per_head(self):
        pr = make_pr(behind_by=3, events=[acked(), ev("branch-update", 30, sha=HEAD)])
        entry = run(pr)
        assert entry["action"] == "merge-ready" and "already updated" in entry["reason"]

    def test_daily_update_cap_stops_updates_without_escalating(self):
        events = [
            acked(),
            ev("branch-update", 60, sha=OLD_HEAD),
            ev("branch-update", 300, sha=OLD_HEAD),
        ]
        entry = run(make_pr(behind_by=3, events=events))
        assert entry["action"] == "merge-ready" and "daily update cap" in entry["reason"]

    def test_updates_older_than_a_day_do_not_count(self):
        events = [
            acked(),
            ev("branch-update", 25 * 60, sha=OLD_HEAD),
            ev("branch-update", 300, sha=OLD_HEAD),
        ]
        assert run(make_pr(behind_by=3, events=events))["action"] == "update-branch"

    def test_apply_merges_main_server_side_with_expected_head_and_records_first(self, monkeypatch):
        calls, events = [], []
        monkeypatch.setattr(
            scan,
            "append_event",
            lambda repo, number, event, trusted: events.append(("event", event)),
        )
        entry = {
            "number": 7,
            "author": "alice",
            "head_sha": HEAD,
            "action": "update-branch",
            "reason": "x",
        }
        monkeypatch.setattr(scan, "gh", lambda *args, **kw: calls.append(args) or "")
        done = scan.apply_entry("o/r", entry, NOW, {ME})
        assert done == ["update-branch"]
        assert events[0][1]["kind"] == "branch-update" and events[0][1]["sha"] == HEAD
        assert calls == [
            (
                "api",
                "-X",
                "PUT",
                "repos/o/r/pulls/7/update-branch",
                "-f",
                f"expected_head_sha={HEAD}",
            )
        ]

    def test_behind_by_reads_compare_and_fails_closed(self, monkeypatch):
        pr = {"base": "main", "head_sha": HEAD}
        monkeypatch.setattr(scan, "gh", lambda *args, **kw: "4\n")
        assert scan.behind_by("o/r", pr) == 4

        def boom(*args, **kw):
            raise RuntimeError("gh api failed")

        monkeypatch.setattr(scan, "gh", boom)
        assert scan.behind_by("o/r", pr) is None

    def test_fixer_done_must_name_its_task(self, monkeypatch):
        monkeypatch.setattr(scan, "gh", lambda *args, **kw: f"{ME}\n")
        with pytest.raises(SystemExit):
            scan.main(
                ["mark", "--pr", "7", "--kind", "fixer-done", "--sha", HEAD, "--outcome", "pushed"]
            )


class FakeRefs:
    """GitHub's ref semantics in memory: create refuses an existing ref, and a move must be a fast
    forward. One mutex stands in for GitHub applying each ref write atomically."""

    def __init__(self, before_write=None):
        self.refs: dict[str, str] = {}
        self.commits: dict[str, tuple[str, str, str | None]] = {}
        self.mutex = threading.Lock()
        self.before_write = before_write  # called after the lock was read, before any write
        self.count = 0

    def read(self, ref):
        with self.mutex:
            sha = self.refs.get(ref)
            return None if sha is None else (sha, self.commits[sha][1], self.commits[sha][0])

    def base_tree(self):
        return "base-tree"

    def commit(self, message, tree, parent):
        if self.before_write:
            self.before_write()
        with self.mutex:
            self.count += 1
            sha = f"c{self.count}"
            self.commits[sha] = (message, tree, parent)
            return sha

    def create(self, ref, sha):
        with self.mutex:
            if ref in self.refs:
                raise scan.RefConflict("Reference already exists")
            self.refs[ref] = sha

    def advance(self, ref, sha):
        with self.mutex:
            current, walk = self.refs.get(ref), sha
            while walk is not None and walk != current:
                walk = self.commits[walk][2]
            if current is None or walk is None:
                raise scan.RefConflict("Update is not a fast forward")
            self.refs[ref] = sha


def race(refs: FakeRefs, takers: int, attempt) -> list:
    """Runs `attempt` in `takers` threads that all read the lock before any of them writes."""
    barrier = threading.Barrier(takers)
    refs.before_write = lambda: barrier.wait(timeout=5)
    results: list = [None] * takers

    def run(i):
        results[i] = attempt(i)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(takers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    refs.before_write = None
    return results


class TestRefLock:
    def test_first_acquire_creates_the_lock(self):
        refs = FakeRefs()
        token, why = scan.acquire_lock(refs, NOW, "box")
        assert token and why.startswith("acquired (was: no lock ref yet)")
        assert scan.read_lock(refs).token == token

    def test_concurrent_acquire_has_exactly_one_winner(self):
        refs = FakeRefs()
        results = race(refs, 5, lambda i: scan.acquire_lock(refs, NOW, f"box{i}"))
        winners = [token for token, _ in results if token]
        assert len(winners) == 1
        assert scan.read_lock(refs).token == winners[0]
        losers = [why for token, why in results if not token]
        assert all(why.startswith("locked: another cycle took the lock first") for why in losers)

    def test_live_lock_blocks_and_says_who_holds_it(self):
        refs = FakeRefs()
        token, _ = scan.acquire_lock(refs, NOW, "box")
        later = NOW + timedelta(minutes=5)
        assert scan.acquire_lock(refs, later, "other") == (
            None,
            f"locked: {scan.describe_lock(scan.read_lock(refs), later)}",
        )
        assert f"token={token}" in scan.describe_lock(scan.read_lock(refs), later)

    def test_expired_lock_is_reclaimed(self):
        refs = FakeRefs()
        dead, _ = scan.acquire_lock(refs, NOW, "crashed")  # never renewed or released
        later = NOW + scan.LOCK_TTL + timedelta(seconds=1)
        token, why = scan.acquire_lock(refs, later, "next")
        assert token and token != dead and "(was: held by token=" + dead in why
        assert scan.renew_lock(refs, dead, later)[0] is False

    def test_stale_takeover_race_has_exactly_one_winner(self):
        refs = FakeRefs()
        scan.acquire_lock(refs, NOW, "crashed")
        later = NOW + scan.LOCK_TTL + timedelta(minutes=1)
        results = race(refs, 4, lambda i: scan.acquire_lock(refs, later, f"taker{i}"))
        winners = [token for token, _ in results if token]
        assert len(winners) == 1 and scan.read_lock(refs).token == winners[0]

    def test_heartbeat_extends_expiry(self):
        refs = FakeRefs()
        token, _ = scan.acquire_lock(refs, NOW, "box")
        beat = NOW + timedelta(minutes=15)
        assert scan.renew_lock(refs, token, beat)[0]
        assert scan.read_lock(refs).expires == beat + scan.LOCK_TTL
        # Past the original expiry, but inside the renewed one: still held.
        assert scan.acquire_lock(refs, NOW + timedelta(minutes=25), "other")[0] is None

    def test_verify_early_in_the_ttl_does_not_write(self):
        refs = FakeRefs()
        token, _ = scan.acquire_lock(refs, NOW, "box")
        writes = refs.count
        assert scan.renew_lock(refs, token, NOW + timedelta(minutes=1))[0]
        assert refs.count == writes

    def test_renew_races_a_taker_and_only_one_wins(self):
        refs = FakeRefs()
        token, _ = scan.acquire_lock(refs, NOW, "slow")
        late = NOW + scan.LOCK_TTL + timedelta(seconds=5)

        def attempt(i):
            if i == 0:
                return scan.renew_lock(refs, token, late)[0]
            return scan.acquire_lock(refs, late, "taker")[0] is not None

        assert sorted(race(refs, 2, attempt)) == [False, True]

    def test_lost_lock_reports_lost(self):
        refs = FakeRefs()
        old, _ = scan.acquire_lock(refs, NOW, "old")
        later = NOW + scan.LOCK_TTL + timedelta(minutes=1)
        scan.acquire_lock(refs, later, "new")
        owned, why = scan.renew_lock(refs, old, later)
        assert not owned and why.startswith("lost: held by token=")

    def test_release_after_a_failed_step_frees_it_for_the_next_cycle(self):
        refs = FakeRefs()
        token, _ = scan.acquire_lock(refs, NOW, "box")
        try:
            raise RuntimeError("gh failed mid-cycle")
        except RuntimeError:
            pass
        finally:
            assert scan.release_lock(refs, token, NOW + timedelta(minutes=2)) == (True, "released")
        assert scan.acquire_lock(refs, NOW + timedelta(minutes=3), "next")[0]

    def test_release_after_lost_never_frees_the_new_holders_lock(self):
        refs = FakeRefs()
        old, _ = scan.acquire_lock(refs, NOW, "old")
        later = NOW + scan.LOCK_TTL + timedelta(minutes=1)
        new, _ = scan.acquire_lock(refs, later, "new")
        released, why = scan.release_lock(refs, old, later)
        assert not released and why.startswith("not released: the lock is not ours")
        assert scan.read_lock(refs).token == new and scan.read_lock(refs).live(later)

    def test_release_without_a_token_does_nothing(self):
        refs = FakeRefs()
        scan.acquire_lock(refs, NOW, "box")
        writes = refs.count
        assert scan.release_lock(refs, "", NOW)[0] is False and refs.count == writes


class TestGitHubRefs:
    def _refs(self, monkeypatch, error: str):
        def fake_gh(*args, **kw):
            raise RuntimeError(error)

        monkeypatch.setattr(scan, "gh", fake_gh)
        return scan.GitHubRefs("o/r")

    @pytest.mark.parametrize(
        "error",
        [
            "gh api failed: Reference already exists (HTTP 422)",
            "gh api failed: Update is not a fast forward (HTTP 422)",
        ],
    )
    def test_lost_races_are_conflicts(self, monkeypatch, error):
        with pytest.raises(scan.RefConflict):
            self._refs(monkeypatch, error).create(scan.LOCK_REF, "sha")

    def test_other_errors_are_not_mistaken_for_a_held_lock(self, monkeypatch):
        refs = self._refs(monkeypatch, "gh api failed: Reference name is invalid (HTTP 422)")
        with pytest.raises(RuntimeError) as raised:
            refs.create(scan.LOCK_REF, "sha")
        assert not isinstance(raised.value, scan.RefConflict)

    def test_missing_ref_reads_as_none(self, monkeypatch):
        assert (
            self._refs(monkeypatch, "gh api failed: Not Found (HTTP 404)").read("refs/x/y") is None
        )

    def test_fast_forward_only_update(self, monkeypatch):
        calls = []
        monkeypatch.setattr(scan, "gh", lambda *args, **kw: calls.append(args) or "")
        scan.GitHubRefs("o/r").advance(scan.LOCK_REF, "abc")
        assert calls == [
            (
                "api", "-X", "PATCH", "repos/o/r/git/refs/pr-babysitter/lock",
                "-f", "sha=abc", "-F", "force=false",
            )
        ]  # fmt: skip


class TestSummaryIssueNumber:
    def test_found_by_listing_not_search_lowest_number_first(self, monkeypatch):
        calls = []
        listed = "\n".join(
            [
                '{"number": 12, "title": "PR babysitter daily summary"}',
                '{"number": 10, "title": "PR babysitter daily summary"}',
                '{"number": 11, "title": "Something else"}',
            ]
        )
        monkeypatch.setattr(scan, "gh", lambda *args, **kw: calls.append(args) or listed)
        assert scan.summary_issue_number("o/r", {ME}) == 10
        assert len(calls) == 1 and calls[0][0] == "api" and f"creator={ME}" in calls[0][2]

    def test_created_when_none_is_open(self, monkeypatch):
        calls = []

        def fake_gh(*args, **kw):
            calls.append(args)
            return "https://github.com/o/r/issues/42\n" if args[:2] == ("issue", "create") else ""

        monkeypatch.setattr(scan, "gh", fake_gh)
        assert scan.summary_issue_number("o/r", {ME}) == 42
        assert [c[:2] for c in calls] == [("api", "--paginate"), ("issue", "create")]


JOB = "Unit tests · Linux · 17/24"


def failing_pr(**overrides) -> dict:
    """Head whose required roll-up fails because one job fails, with run ids for both."""
    base = {
        "checks": {"test": "failure", "e2e": "success", JOB: "failure"},
        "failed_runs": {"test": 99, JOB: 99},
    }
    base.update(overrides)
    return make_pr(**base)


class TestCombinedFix:
    def test_threads_and_completed_failing_ci_plan_one_combined_fix(self):
        entry = run(failing_pr(threads=[bot_thread()]), failure_classes={JOB: "other"})
        assert (entry["action"], entry["task"]) == ("fix", "review-ci-fix")
        assert entry["thread_ids"] == ["T1"]
        assert entry["failed_checks"] == [JOB]

    def test_threads_with_running_ci_plan_review_fix_only(self):
        pr = failing_pr(
            threads=[bot_thread()],
            checks={"test": "failure", "e2e": "pending", JOB: "failure"},
        )
        entry = run(pr, failure_classes={JOB: "other"})
        assert (entry["action"], entry["task"]) == ("fix", "review-fix")

    def test_ci_failing_only_on_the_pr_plans_ci_fix(self):
        pr = failing_pr(events=[acked(), ev("rerun", 30, sha=HEAD)])
        entry = run(pr, failure_classes={JOB: "other"})
        assert (entry["action"], entry["task"]) == ("fix", "ci-fix")
        assert entry["failed_checks"] == [JOB]

    def test_infra_only_failures_are_rerun_not_fixed_alongside_threads(self):
        entry = run(
            failing_pr(threads=[bot_thread()]), failure_classes={JOB: "infra", "test": "infra"}
        )
        assert entry["task"] == "review-fix"

    def test_combined_fix_counts_against_the_review_cap(self):
        events = [acked(), dispatch("review-fix", 300), dispatch("review-ci-fix", 200)]
        entry = run(
            failing_pr(threads=[bot_thread()], events=events),
            failure_classes={JOB: "other"},
            caps=scan.Caps(review_fix_rounds=2),
        )
        assert entry["action"] == "escalate" and "review-fix attempt cap" in entry["reason"]

    def test_combined_fix_counts_against_the_ci_cap(self):
        events = [acked(), dispatch("ci-fix", 300), dispatch("review-ci-fix", 200)]
        entry = run(
            failing_pr(threads=[bot_thread()], events=events),
            failure_classes={JOB: "other"},
            caps=scan.Caps(ci_fix_attempts=2),
        )
        assert entry["action"] == "escalate" and "ci-fix attempt cap" in entry["reason"]

    def test_plain_review_fix_also_counts_combined_rounds(self):
        events = [acked(), dispatch("review-ci-fix", 200)]
        entry = run(
            make_pr(threads=[bot_thread()], events=events), caps=scan.Caps(review_fix_rounds=1)
        )
        assert entry["action"] == "escalate"

    def test_discarded_combined_fix_does_not_count(self):
        events = [
            acked(),
            dispatch("review-ci-fix", 300),
            ev("fixer-done", 250, task="review-ci-fix", sha=OLD_HEAD, outcome="author-pushed"),
        ]
        entry = run(
            failing_pr(threads=[bot_thread()], events=events),
            failure_classes={JOB: "other"},
            caps=scan.Caps(review_fix_rounds=1, ci_fix_attempts=1),
        )
        assert (entry["action"], entry["task"]) == ("fix", "review-ci-fix")


class TestPreExistingBaseline:
    def test_check_also_failing_on_main_gets_one_rerun_then_escalates(self):
        pr = failing_pr()
        entry = run(pr, main_failing={"test", JOB})
        assert entry["action"] == "rerun-failed"
        pr = failing_pr(events=[acked(), ev("rerun", 30, sha=HEAD)])
        entry = run(pr, main_failing={"test", JOB})
        assert entry["action"] == "escalate"
        assert "pre-existing on main" in entry["reason"]

    def test_pre_existing_failure_plus_threads_is_fixed_as_review_only(self):
        pr = failing_pr(threads=[bot_thread()])
        entry = run(pr, main_failing={"test", JOB})
        assert (entry["action"], entry["task"]) == ("fix", "review-fix")

    def test_pr_changing_ci_config_keeps_failures_its_own(self):
        pr = failing_pr(
            changed_files=[".github/workflows/cowork.yml"],
            events=[acked(), ev("rerun", 30, sha=HEAD)],
        )
        entry = run(pr, failure_classes={JOB: "other"}, main_failing={"test", JOB})
        assert (entry["action"], entry["task"]) == ("fix", "ci-fix")
        assert entry["failed_checks"] == [JOB]

    def test_non_required_failure_on_main_does_not_block(self):
        pr = make_pr(
            checks={"test": "success", "e2e": "success", JOB: "failure"}, failed_runs={JOB: 9}
        )
        assert run(pr, main_failing={JOB})["action"] == "merge-ready"

    def test_leaf_jobs_are_reported_not_the_roll_up(self):
        own, pre = scan.ci_failures(failing_pr(), main_failing=set())
        assert own == [JOB] and pre == []


class TestRepeatFailure:
    def test_same_tests_on_a_new_head_skip_the_rerun(self):
        events = [acked(), ev("rerun", 60, sha=OLD_HEAD, tests="tests/x.py::test_a")]
        pr = make_pr(
            checks={"test": "failure", "e2e": "success"}, failed_runs={"test": 99}, events=events
        )
        entry = run(
            pr,
            failure_classes={"test": "other"},
            failure_tests={"test": ["tests/x.py::test_a"]},
        )
        assert (entry["action"], entry["task"]) == ("fix", "ci-fix")

    def test_different_tests_still_get_the_rerun_first(self):
        events = [acked(), ev("rerun", 60, sha=OLD_HEAD, tests="tests/x.py::test_a")]
        pr = make_pr(
            checks={"test": "failure", "e2e": "success"}, failed_runs={"test": 99}, events=events
        )
        entry = run(
            pr,
            failure_classes={"test": "other"},
            failure_tests={"test": ["tests/x.py::test_b"]},
        )
        assert entry["action"] == "rerun-failed"

    def test_fixer_reported_pushed_red_on_this_head_goes_straight_to_ci_fix(self):
        events = [
            acked(),
            ev(
                "fixer-done",
                10,
                task="review-fix",
                sha=OLD_HEAD,
                pushed_sha=HEAD,
                outcome="pushed-red",
            ),
        ]
        pr = make_pr(
            checks={"test": "failure", "e2e": "success"}, failed_runs={"test": 99}, events=events
        )
        entry = run(
            pr, failure_classes={"test": "other"}, failure_tests={"test": ["tests/x.py::t"]}
        )
        assert (entry["action"], entry["task"]) == ("fix", "ci-fix")

    def test_failed_test_ids_are_read_from_the_pytest_summary(self):
        log = "x FAILED tests/a.py::test_x - KeyError: 'k'\nFAILED tests/a.py::test_x - again\n"
        assert scan.failed_test_ids(log) == ["tests/a.py::test_x"]

    def test_rerun_records_its_failed_tests(self, monkeypatch):
        events, calls = [], []
        monkeypatch.setattr(
            scan, "append_event", lambda repo, n, event, trusted: events.append(event)
        )
        monkeypatch.setattr(scan, "gh", lambda *args, **kw: calls.append(args) or "")
        entry = {
            "number": 7,
            "author": "alice",
            "head_sha": HEAD,
            "action": "rerun-failed",
            "run_ids": [5],
            "tests": "tests/a.py::test_x",
        }
        scan.apply_entry("o/r", entry, NOW, {ME})
        assert events[0]["kind"] == "rerun" and events[0]["tests"] == "tests/a.py::test_x"


class TestAutoMerge:
    def info(self, **overrides):
        return {
            "autoMergeRequest": None,
            "state": "OPEN",
            "isDraft": False,
            "baseRefName": "main",
            "isCrossRepository": False,
            "labels": [{"name": "babysit"}, {"name": "ready-to-approve"}],
            "headRefOid": HEAD,
            **overrides,
        }

    def test_merge_ready_requests_squash_auto_merge_on_the_reviewed_head(self, monkeypatch):
        calls = []

        def fake_gh(*args, **kwargs):
            calls.append(args)
            return json.dumps(self.info()) if args[:2] == ("pr", "view") else ""

        monkeypatch.setattr(scan, "gh", fake_gh)
        result = scan.apply_entry("o/r", run(make_pr()), NOW, {ME})
        assert result == ["auto-merge requested"]
        assert calls[-1] == (
            "pr", "merge", "7", "--repo", "o/r", "--auto", "--squash",
            "--match-head-commit", HEAD,
        )  # fmt: skip

    def test_already_enabled_is_not_requested_again(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            scan,
            "gh",
            lambda *args, **kw: (
                calls.append(args) or json.dumps(self.info(autoMergeRequest={"enabledAt": "now"}))
            ),
        )
        assert scan.apply_entry("o/r", run(make_pr()), NOW, {ME}) == ["auto-merge already enabled"]
        assert len(calls) == 1

    @pytest.mark.parametrize(
        "changes",
        [
            {"state": "CLOSED"},
            {"isDraft": True},
            {"baseRefName": "release"},
            {"isCrossRepository": True},
            {"labels": [{"name": "ready-to-approve"}]},
            {"labels": [{"name": "babysit"}]},
            {
                "labels": [
                    {"name": "babysit"},
                    {"name": "ready-to-approve"},
                    {"name": "babysit:needs-human"},
                ]
            },
            {"headRefOid": OLD_HEAD},
        ],
    )
    def test_changed_pr_is_not_merged(self, monkeypatch, changes):
        calls = []
        monkeypatch.setattr(
            scan, "gh", lambda *args, **kw: calls.append(args) or json.dumps(self.info(**changes))
        )
        assert scan.apply_entry("o/r", run(make_pr()), NOW, {ME}) == [
            "auto-merge skipped: PR changed since scan"
        ]
        assert len(calls) == 1

    def test_unready_pr_does_not_request_auto_merge(self, monkeypatch):
        monkeypatch.setattr(scan, "gh", lambda *args, **kw: pytest.fail("unexpected GitHub call"))
        entry = run(make_pr(checks={"test": "pending", "e2e": "success"}))
        assert scan.apply_entry("o/r", entry, NOW, {ME}) == []

    def test_failed_request_is_reported_and_next_pr_continues(self, monkeypatch, capsys):
        prs = [make_pr(number=1), make_pr(number=2)]
        monkeypatch.setattr(scan, "fetch_candidate_prs", lambda *args: prs)
        monkeypatch.setattr(scan, "fetch_main_failing_checks", lambda *args: set())
        monkeypatch.setattr(scan, "attach_state", lambda *args: None)
        monkeypatch.setattr(scan, "build_failure_info", lambda *args: ({}, {}))
        monkeypatch.setattr(scan, "behind_by", lambda *args: 0)

        def fake_gh(*args, **kwargs):
            if args[:2] == ("api", "user"):
                return ME
            if args[:2] == ("pr", "view"):
                return json.dumps(self.info())
            if args[:3] == ("pr", "merge", "1"):
                raise RuntimeError("auto-merge not allowed")
            assert args[:3] == ("pr", "merge", "2")
            return ""

        monkeypatch.setattr(scan, "gh", fake_gh)
        assert scan.main(["scan", "--apply"]) == 0
        applied = json.loads(capsys.readouterr().out)["applied"]
        assert "auto-merge not allowed" in applied["1"]["error"]
        assert applied["2"] == ["auto-merge requested"]
