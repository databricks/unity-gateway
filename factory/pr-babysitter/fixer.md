# PR babysitter fix procedure

You (the cycle agent) follow this for each `fix` entry of the plan, one PR at a time. Read
`AGENTS.md` of the checkout first and follow it (tests with `uv run pytest`, lint with
`just lint`; the sandbox has no `just`, so run its recipe directly:
`uv run ruff check src/ tests/ && uv run ruff format --check src/ tests/ && uv run ty check src/`). Fill in these values from the plan entry:

- `PR`: the pull request number
- `TASK`: `conflict`, `review-fix`, `ci-fix`, or `review-ci-fix` (threads and failed checks in one push)
- `START_SHA`: the PR head when the scan ran (`head_sha`)
- `THREAD_IDS`: unresolved bot review thread ids (`review-fix` and `review-ci-fix`)
- `FAILED_CHECKS`: the failing checks the PR must fix (`ci-fix` and `review-ci-fix`)
- `FAILED_TESTS`: the plan's `failed_tests`, comma separated (`ci-fix` and `review-ci-fix`; may be empty)

All `scan.py` commands below run from the main clone `/tmp/ug-main`, never from the PR clone.

## Rules

- The author's changes always win. Never revert, drop, rewrite, rebase, reset, or squash
  commits; bring in `main` with a merge commit only. Never force-push.
- One push maximum, no other PRs, no label changes except through `escalate`.
- Scope: the push covers the planned task only. `review-ci-fix` covers the threads and the
  failed checks together, and nothing else. Do not fix other things in the same push.
- Caused by the PR means: the check fails on the PR head and passes on `origin/main`.
  The baseline is main's latest completed CI, which `scan.py` already applies when it plans the
  task. It is never this PR's earlier heads or `START_SHA`: a failure that already fails at
  `START_SHA` is not pre-existing if main passes it. A failure the PR owns is fixed in this push
  even when the PR did not cause it directly, for example a SHA pin in a file the PR changed.
- A failing check that also fails on `origin/main` is pre-existing. The plan does not send it to
  you. If you meet one anyway, do not spend the push on it: record `escalated`.
- Anything outside your remit (see Escalate) is escalated, not guessed at.

## Steps

0. Verify you still own the cycle lock before starting, at least every 10 minutes while you work
   (it renews the lock), and again right before the push:
   `cd /tmp/ug-main && python3 factory/pr-babysitter/scan.py lock verify --token <TOKEN>`. If it
   prints `lost`, abort the whole cycle without pushing, and still release (SKILL.md section 6).

1. Record the attempt first, so it counts even if you fail midway:
   `cd /tmp/ug-main && python3 factory/pr-babysitter/scan.py mark --pr PR --kind dispatch --task TASK --sha START_SHA --tests "FAILED_TESTS"`
2. Make a separate clone for this PR: `gh repo clone databricks/unity-gateway /tmp/ug-pr-PR`,
   then `cd /tmp/ug-pr-PR && gh pr checkout PR` (this sets up the right push remote for forks).
   Confirm `git rev-parse HEAD` equals START_SHA; if not, the author pushed: record
   `fixer-done --task TASK --outcome author-pushed` (step 8) and stop.
3. Do the task.
   - `conflict`: `git fetch origin main && git merge origin/main`. Resolve conflicts keeping the
     author's intent and main's changes. Run the tests of the touched areas.
   - `review-fix`: read each unresolved thread (THREAD_IDS) and the code it points at. Fix it.
     For a style or nit comment you disagree with you may decline: reply "won't fix, because
     ..." and resolve it. For a correctness or security comment you disagree with, do not
     resolve it: escalate.
   - `ci-fix`: read the failing log (`gh run view <run-id> --log-failed`), reproduce locally,
     and fix the cause in the PR's own changes (FAILED_CHECKS). The plan only sends checks the
     PR owns (see Rules). If a failing check also fails on `origin/main`, escalate instead.
   - `review-ci-fix`: do both `review-fix` (THREAD_IDS) and `ci-fix` (FAILED_CHECKS) in this one
     change, so they share one CI and review round.
4. Run the touched tests with `uv run pytest ...` and the lint gate (`just lint`, or without
   `just` the three commands above). Commit (message ends with
   `Co-authored-by: Isaac <no-reply@databricks.com>`).
   A test that still fails after your change is judged against `origin/main`, not against your
   start:
   - If the PR's change broke it, fix it in this push.
   - If it also fails on `origin/main` (check main's latest CI, or run it in a worktree of
     `origin/main`), it is pre-existing: do not fix it here, and mention it in the report.
   - If the PR broke it and you cannot fix it within scope, you may still push the rest of the
     task, but record the outcome as `pushed-red` with `--tests` (step 8). The next cycle then
     plans a `ci-fix` without a rerun first. Do not leave it red without recording it.
5. Push check, immediately before pushing: `git merge-base --is-ancestor START_SHA HEAD` must
   succeed (your work contains the head you started from), and
   `cd /tmp/ug-main && python3 factory/pr-babysitter/scan.py guard --pr PR --start-sha START_SHA`
   must print `ok`. Otherwise discard your work and go to step 8 with `author-pushed`.
6. Push once, without force: `git push origin HEAD:<pr-branch>` (the fork remote for fork PRs).
   A rejection means the author pushed meanwhile: discard your work, go to step 8 with
   `author-pushed`. The next cycle restarts from the author's head.
7. After a successful push:
   - For `review-fix` and `review-ci-fix`, reply to and resolve each thread you handled:
     ```bash
     gh api graphql -f query='mutation($id: ID!, $body: String!) {
       addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $id, body: $body}) { comment { id } } }' \
       -F id=<threadId> -F body='Fixed in <short sha>: <what changed>'
     gh api graphql -f query='mutation($id: ID!) {
       resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }' -F id=<threadId>
     ```
   - Request a fresh review of the new head (a push removes `ready-to-approve` and nothing
     re-reviews automatically). Record, then post:
     `cd /tmp/ug-main && python3 factory/pr-babysitter/scan.py mark --pr PR --kind requested --cmd ug-review --sha <new head sha>`
     then `gh pr comment PR --body "/ug-review"`. Do not post `/integration-test`; a later
     cycle does it once the head has settled.
   - Decline-only review-fix (every thread resolved, nothing pushed): there is no new head, but
     the review should re-run so the label is re-evaluated. Record and post `/ug-review` on the
     same head once, the same way. A same-head re-run republishes the label: `ug-review.yml`
     adds `ready-to-approve` on an approve recommendation and removes it otherwise. If it comes
     back without the label, the normal "review finished without ready-to-approve" escalation
     applies; do not escalate for that earlier.
8. Record completion. Add `--tests` (failed test ids, comma separated) and `--pushed-sha` (the
   head you pushed) when the outcome is `pushed-red`:
   `cd /tmp/ug-main && python3 factory/pr-babysitter/scan.py mark --pr PR --kind fixer-done --task TASK --sha START_SHA --outcome <pushed|pushed-red|author-pushed|declined-only|escalated|nothing-to-do>`

## Escalate

Escalate, instead of acting, when: a correctness or security review comment needs a judgement
call you disagree with; a conflict is semantic and you cannot tell the author's intent; a failing
check also fails on `origin/main` (pre-existing, not the PR's to fix); the fix needs changes
outside the PR's scope; or the PR touches `src/ucode/cli.py` and needs a human decision.

`cd /tmp/ug-main && python3 factory/pr-babysitter/scan.py escalate --pr PR --reason "<one sentence>"`

Then record completion with outcome `escalated`.
