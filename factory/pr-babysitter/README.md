# pr-babysitter

An opt-in factory skill that drives PRs to a merge-ready shape on `databricks/unity-gateway`:
no merge conflicts, `test` and `e2e` green, `/ug-review` run on the current head with
`ready-to-approve`, zero unresolved review threads, and a green `Fork integration` status from
`/integration-test` on the head. The babysitter then requests squash auto-merge; GitHub may
merge immediately or enqueue the PR if its requirements already pass. The existing Approval
Factory approves PRs that carry `ready-to-approve`; the babysitter does not approve or ping code
owners.

Opt in by adding the `babysit` label to a (non-draft, base `main`) PR; remove it to stop further
babysitter actions. `babysit:needs-human` is added when the babysitter escalates and pauses it on
that PR. Neither label cancels an existing auto-merge request or merge-queue entry: disable it or
remove the PR from the queue in GitHub separately if it must not merge.

This directory is not packaged: the wheel contains only `src/ucode` and `skills/`.

## Files

- `SKILL.md`: the cycle the scheduled agent follows.
- `scan.py`: GraphQL scan plus pure decision logic. Subcommands: `scan` (`--apply` for cheap
  actions), `mark`, `guard`, `escalate`, `lock`. Tests: `tests/test_pr_babysitter_scan.py`.
- `fixer.md`: the per-fix procedure the same agent follows, one PR at a time.

## Design notes

- One agent per cycle. The scheduled agent clones `main` to `/tmp/ug-main`, runs `scan.py` from
  there, and performs at most 3 fixes itself, sequentially, each in its own clone of the PR
  branch. There are no child sessions and nothing in flight across cycles. `scan.py` helper
  commands always run from the main clone, never from PR code.
- State lives in GitHub only: one comment per PR by `rohita5l` holds a hidden JSON event log
  (`ack`, `dispatch`, `fixer-done`, `rerun`, `requested`, `escalated`), edited in place and
  located by paginating all comments. A `/ug-review` or `/integration-test` request is recorded
  with the head SHA it was posted for and counts as pending for 45 minutes, so head association
  does not depend on commit timestamps.
- Counters restart when a human removes `babysit:needs-human`: only events after the latest
  removal count (the one-time `ack` is kept).
- Gate: only PRs with the `babysit` label are read at all. There is no repo-level kill switch;
  to stop further babysitter actions, pause or delete the Omnigent scheduled task. The cycle lock (the git
  ref `refs/pr-babysitter/lock`, 20 minute TTL renewed by heartbeats) is the only guard against
  overlapping cycles: the Omnigent schedule runs with overlap `allow`, its only supported mode.
- Caps: 6 review-fix rounds per PR, 2 ci-fix attempts per PR, 2 conflict fixes per PR, 3 fixes
  per cycle, 3 `/ug-review` and 2 `/integration-test` requests per head, 1 `update-branch` per
  head and 2 per PR per 24 hours. A fix attempt the author's push made moot (`fixer-done` with
  `author-pushed`) is not counted against its cap.
- CI failures are judged against main, not against the PR's earlier heads. A failing check is
  the PR's to fix unless main's latest completed run of the same job also fails (then it is
  pre-existing: one rerun to confirm, then escalation with a "pre-existing on main" reason). The
  baseline is not used when the PR changes `.github/` or `scripts/`: those failures stay the
  PR's. Only the jobs are judged, not the required roll-ups. Runner/setup failures (runner lost or shut down, setup or package download
  failures, startup failure, GitHub internal error) are infra: `gh run rerun --failed`, up to 2
  per head. Any other failure gets one rerun per head (pytest already reruns once, so this is a
  cheap second chance), then a fix attempt (max 2), then escalation. The rerun is skipped when
  the same test ids (from pytest's `FAILED` lines) already failed on an earlier head, or when the
  fixer reported `pushed-red` on this head. When there are review threads and the CI has
  finished with failures the branch owns, one `review-ci-fix` push covers both. Network or server errors
  inside a test run are not treated as infra. CI itself skips quarantined tests
  (docs/flaky-test-quarantine.md), so they need no handling here. If the `CI` workflow never
  starts on a head within 30 minutes, it escalates; once `CI` runs, missing `test`/`e2e` (they
  appear only when the jobs they need finish) escalate only after 3 hours.
- Pushes are plain `git push` after confirming the head is unchanged and contains the start
  SHA; a rejection means the author pushed, and the work is discarded.
- Keeping the branch current: the ruleset on `main` has `strict_required_status_checks_policy`
  off, so a branch behind `main` can still merge. The babysitter therefore does not update on
  every `main` move, which would re-run CI each time. `update-branch` (a server-side merge of
  `main`, never a rebase) fires only when the PR is otherwise merge-ready, so the update is the
  last step before `merge-ready`. It is not fired while CI is running, while a human thread is
  open, or on a factory-approved PR. `expected_head_sha` makes GitHub refuse it if the author
  pushed. If `main` conflicts with the head, GitHub refuses the update and the
  next cycle's conflict fix takes over. The lag is read from the compare API (`behind_by`); if that call fails, no update is planned.
- Auto-merge is requested only once the babysitter reports `merge-ready`, because `gh pr merge
  --auto` can merge immediately. Already-enabled requests are left alone; the head and eligibility
  are rechecked, and `--match-head-commit` guards against a concurrent push. Failed requests are
  reported per PR and retried on a later cycle.
- A decline-only review fix (all threads resolved, nothing pushed) re-posts `/ug-review` once on
  the same head. A same-head re-run re-evaluates the label: `ug-review.yml` adds
  `ready-to-approve` on an approve recommendation and removes it otherwise.
- Scope: same-repo branches by MEMBER or OWNER authors only. Fork PRs and other authors are
  skipped, because `/integration-test` runs PR code with CI secrets and the babysitter re-posts
  it on every new head.
- Trust: only comments by the identity running the cycle (`gh api user`) count as state, lock,
  or daily-summary comments; no login is hard-coded. A state comment that cannot be parsed
  makes that one PR skip (with the reason in the plan) instead of failing the scan.
- Push time: a head's age is the earliest check start on it; if there are no checks yet, the
  first cycle to see the head records a `seen` event and waits. Commit dates are not used.
- `/integration-test <head sha>` includes the full 40-character reviewed head SHA, so a later push cannot get
  a secret-bearing run on a commit the babysitter did not plan; the SHA is recorded in the
  state event.
- The cycle lock is a compare-and-swap on a git ref. Its commit message holds the holder's
  token, holder, acquire time, heartbeat and expiry. Taking, renewing and releasing it each
  write a commit whose parent is the lock commit just read and move the ref without force, so
  GitHub accepts only one of two writers that read the same lock (a create of an existing ref,
  or a move that isn't a fast forward, gets HTTP 422). A lock expires 20 minutes after its last
  renewal (under two 15 minute ticks); `lock verify` renews it once half the TTL is used, and
  release frees it only while it carries the cycle's token, so it is safe on every exit path.
  The namespace is outside `refs/heads` and `refs/tags`, so no branch ruleset or workflow applies.
  `lock acquire`, `verify`, `release` and `status` each print the holder, age and expiry. A failing `gh` call during `--apply` is recorded under
  `applied` for that PR and does not abort the others.
- Only a MEMBER or OWNER may trigger `/integration-test` (and `/ug-review` on PRs they do not
  own); `rohita5l` qualifies.
- `/ug-review` and `/integration-test` wait until the `CI` workflow has started on the head
  (escalating if it never starts within 30 minutes); they do not wait for `test` and `e2e` to
  report or finish.
- While GitHub reports mergeability as `UNKNOWN`, a head waits up to 30 minutes, then the later
  steps run, each gated on its own; merge-ready still needs `MERGEABLE`.
- A `Fork integration` status left pending for 2 hours (a run that died before reporting) counts
  as failed: it is requested again, within the same per-head cap.

## Omnigent schedule (create it by hand after this merges; this PR does not)

| field | value |
| --- | --- |
| agent | codex-native |
| permission_mode | full-access |
| rrule | `FREQ=MINUTELY;INTERVAL=15` |
| execution_target | `managed_sandbox` |
| overlap | allow (the only mode Omnigent accepts; the cycle lock prevents overlap) |
| cost cap | none |
| prompt | `Read and follow factory/pr-babysitter/SKILL.md on databricks/unity-gateway` |

Point it at `main`, so the skill is only live once this directory is merged.

## Rollout

1. Make sure the labels `babysit` and `babysit:needs-human` exist.
2. Dry-run: schedule with the skill told not to pass `--apply` (or run
   `python3 factory/pr-babysitter/scan.py scan` by hand) and check the JSON plan on a few labeled PRs.
   `--label <other-label>` (simulates opt-in for PRs with that label) exists for read-only
   exploration and is refused with `--apply`.
3. Apply: switch the cycle to `scan.py scan --apply --daily-summary` once the plans look right.

To stop further babysitter actions, pause or delete the Omnigent scheduled task. Cancel any
existing auto-merge requests or merge-queue entries separately.
