---
name: pr-babysitter
description: Run one cycle of the PR babysitter on databricks/unity-gateway. Drives PRs carrying the `babysit` label to merge-ready and requests auto-merge after fixing conflicts and ug-review comments, retrying CI, and requesting /ug-review and /integration-test. Use when a scheduled task says "Read and follow factory/pr-babysitter/SKILL.md".
---

# PR babysitter cycle

One invocation is one cycle in a fresh sandbox, run by a single agent (you) as `rohita5l`.
Nothing is remembered between cycles; all state is on GitHub. Per PR, one comment by
`rohita5l` holds a hidden JSON event log (`<!-- pr-babysitter:state {...} -->`, edited in place)
that `scan.py` reads and writes. Never edit it by hand.

Opt-in only: a PR is in scope when it is open, not a draft, based on `main`, from a same-repo
branch by a MEMBER or OWNER, and carries the `babysit` label. Removing the label stops further
babysitter actions on that PR; pausing or deleting the Omnigent scheduled task stops all cycles.
Neither cancels a pending auto-merge request or merge-queue entry; cancel it separately in GitHub
if the PR must not merge. No fixer sessions are spawned: you do the fixes yourself, one after
another, inside this cycle.

When a PR is merge-ready, `scan.py --apply` requests squash auto-merge unless already enabled.
GitHub may merge immediately or enqueue it. Do not ping code owners or approve; the separate
Approval Factory approves PRs with `ready-to-approve`.

## 1. Setup

```bash
gh auth status || { echo "pr-babysitter: gh is not authenticated; aborting cycle"; exit 1; }
gh auth setup-git
gh repo clone databricks/unity-gateway /tmp/ug-main
cd /tmp/ug-main
python3 factory/pr-babysitter/scan.py --help >/dev/null
```

If `gh auth status` fails, stop the cycle and say so; do nothing else. Run every `scan.py`
command in this skill (`scan`, `lock`, `mark`, `guard`, `escalate`) from `/tmp/ug-main`, never
from a PR checkout, so PR code can never change the automation.

Take the cycle lock when applying (skip this in a dry run). The lock is the git ref
`refs/pr-babysitter/lock`; GitHub refuses a second taker atomically, and it expires 20 minutes
after its last renewal. If `acquire` prints `locked: ...`, another cycle holds it: end this cycle,
and quote that whole line (holder, age, expiry) in your report. Otherwise note the token.

```bash
python3 factory/pr-babysitter/scan.py lock acquire --holder "pr-babysitter $(date -u +%FT%TZ)"
# prints "ok token=<TOKEN> | acquired (was: ...)"; `lock status` shows the holder at any time
```

Keep it alive: before every write-side action (each fix, and each `mark` or `escalate` run on
your own) and at least every 10 minutes during long work such as tests, run
`python3 factory/pr-babysitter/scan.py lock verify --token <TOKEN>`. It renews the lock once half
its TTL is used. If it prints `lost: ...`, stop all work at once, push nothing, and go to
section 6. Pass the token to the scan so it checks before each PR:
`scan --apply --lock-token <TOKEN>`.

**Always finish with section 6**, however the cycle ends: success, `lost`, a failed command, a
cap, or an abort. Releasing is safe even after `lost`: it frees only a lock that still carries
your token.

## 2. Scan and cheap actions

```bash
python3 factory/pr-babysitter/scan.py scan                              # dry-run: JSON plan only
python3 factory/pr-babysitter/scan.py scan --apply --daily-summary --lock-token <TOKEN>
```

During the dry-run rollout phase never pass `--apply`; report the plan. `--apply` executes cheap
actions: the one-time acknowledgement, `/ug-review` and `/integration-test` comments, `gh run
rerun --failed`, escalation (`babysit:needs-human` label plus one comment mentioning the author),
and squash auto-merge for merge-ready PRs. The first four are recorded in the PR's state comment;
auto-merge is checked on GitHub before requesting it and guarded by the planned head SHA. A failed
request is reported under `applied` without stopping the cycle. It also posts the daily summary
once per UTC day. The only branch push it makes is `update-branch`: a server-side merge of `main`
into the head, guarded by `expected_head_sha` so GitHub refuses it if the author pushed since the
scan. It never rebases and never pushes a fix.

| action | meaning | who executes |
| --- | --- | --- |
| `skip`, `wait`, `wait-human-threads` | nothing to do | nobody |
| `comment-ug-review`, `comment-integration-test`, `rerun-failed`, `update-branch`, `escalate`, `merge-ready` | cheap action; `merge-ready` requests auto-merge | `scan.py --apply` |
| `fix` (`task` = `conflict`, `review-fix`, `ci-fix`, `review-ci-fix`) | needs code changes | you, section 3 |

Decision order, first match wins, one action per PR per run: skip rules, merge conflict,
mergeability still `UNKNOWN` (wait, at most 30 minutes),
unresolved bot review threads (with a finished CI that has failures the branch owns, the one fix
is `review-ci-fix`; while CI runs, `review-fix` only), required checks (`CI` never started for 30
minutes: escalate; `CI` running but `test`/`e2e` unreported for 3 hours: escalate; failed: a check
also failing on main's latest run is pre-existing: one rerun to confirm, then escalate; infra:
rerun up to 2 per head; anything else: one rerun, then a fix; a repeat failure with the same test
ids as an earlier head, or a fixer's `pushed-red`, goes straight to a fix), no `/ug-review` on the
head, review finished without `ready-to-approve`, no
`Fork integration` status on the head, all green, then `update-branch` if the head is behind
`main`. A requested `/ug-review` or
`/integration-test` counts as pending for 45 minutes. `/ug-review` and `/integration-test` wait until the `CI` workflow has started on the head (so
request caps are not spent before CI runs); they are posted while it is still running, and only the final "ready" verdict waits for `test` and `e2e` to finish. `/integration-test` is
posted as plain text with the full 40-character reviewed head SHA: `/integration-test <head sha>`. A PR
you fix this cycle gets its commands from the fixer procedure after the push, not from the plan.

## 3. Fixes

`scan.py` already limits the plan to 3 `fix` entries per cycle (the rest wait for the next
cycle). Do them sequentially. For each, follow `factory/pr-babysitter/fixer.md` with the
placeholders filled in (`PR`, `TASK`, `START_SHA` = the plan's `head_sha`, `THREAD_IDS`,
`FAILED_CHECKS`), in its own fresh clone of the PR branch (never `/tmp/ug-main`). A fix starts
and finishes inside this cycle; nothing stays in flight afterwards. In a dry run, only list what
would be fixed.

## 4. Guardrails

- The author's changes always win. Never revert or overwrite author commits. Merge `main`;
  never rebase, reset, squash, or force-push.
- A fix pushes at most once with a plain `git push`, and only if the PR head is still the SHA
  the fix started from. A rejected push means the author pushed meanwhile: discard the work;
  the next cycle starts from the author's head.
- Never push to a PR that has `ci-factory-approval` and an approval, unless it has a merge
  conflict. Pushes dismiss factory approvals. (`scan.py` already plans `wait` for fixes on those, and no `update-branch`.)
- Never touch drafts, PRs without the `babysit` label, PRs labeled `babysit:needs-human`, or
  PRs whose base is not `main`. Never act on a PR the plan does not list with an action.
- Caps, derived from the state comments: 6 review-fix rounds per PR, 2 flaky (infra) reruns and
  1 rerun of other failures per head SHA, 2 ci-fix attempts per PR, 2 conflict fixes per PR, 3
  `/ug-review` and 2 `/integration-test` requests per head, 3 fixes per cycle, 1 `update-branch`
  per head and 2 per PR per 24 hours. A `review-ci-fix` counts against both the review and the
  ci-fix caps, and a plain review-fix counts `review-ci-fix` attempts too. A fix attempt whose
  work was discarded (`fixer-done` with `author-pushed` for the same task and head) does not
  count toward its cap. Hitting a fix cap
  escalates; hitting an update cap does not, the PR is reported merge-ready with the lag noted.
  Never loop.
- When a human removes `babysit:needs-human`, the attempt counters restart: only events after
  the latest removal count.
- Create no Omnigent schedules or other recurring jobs.

## 5. Escalation and daily summary

Escalation adds `babysit:needs-human` and one comment mentioning the author. Escalate, do not
loop, for: `src/ucode/cli.py` PRs (the reviewer fails closed and never adds the label), a
correctness or security review comment you disagree with, a failure that also fails on `main`,
semantic conflicts, and any cap hit. From a fix:
`python3 factory/pr-babysitter/scan.py escalate --pr <N> --reason "<why>"`.

The daily summary is a comment on the single open issue titled `PR babysitter daily summary`
(created if missing), at most one per UTC day. The cycle lock no longer lives on this issue;
an old `pr-babysitter:lock` comment on it is ignored.

## 6. Finish

Release the lock with your token on every exit path, including after `lost` or an error:
`python3 factory/pr-babysitter/scan.py lock release --token <TOKEN>`. It prints `released`, or
`not released: ...` with the current holder if another cycle owns the lock now; include that line
in the report. Skip this only if `acquire` never printed a token. Report counts per
action, what `--apply` did (including any per-PR `error` under `applied`), which fixes you made (PR, task, outcome), which PRs are merge-ready,
and anything escalated.
