# UG review

Add either `ug-review` or `code-review` to an in-repository PR, mark an
in-repository draft PR ready for review, or have an organization member or owner
post exactly `/ug-review` on any PR, to run
[Open Code Review](https://github.com/alibaba/open-code-review) with the UG rubric.
Label and ready-for-review triggers do not run on fork PRs, whose `pull_request`
events cannot access the gateway secret; use the member comment instead. Findings
become inline review comments. OCR always posts a summary comment, so the workflow deletes it when every
finding was posted inline; Polly posts the overall review. The summary stays only
when it holds findings GitHub would not accept inline.

## Recommendation and label

After a complete review, `recommendation.py` derives an advisory approve/reject
recommendation. A zero-finding review approves without a model call; otherwise
the script sends the bounded finding briefs — ordered most severe first, so the
truncation bound never drops a critical or high finding — to the same gateway
model and requires the marker `RECOMMENDATION: APPROVE` or
`RECOMMENDATION: REJECT` followed by `REASONS:` bullets. Finding text is passed
to the model as untrusted pull-request data. The workflow posts the
recommendation as one bot comment that lists the reasons, replacing the previous
run's comment by its marker, and keeps the `ready-to-approve` label in sync:
approve adds the label (addLabels creates a missing repository label), while a
reject or a run without a recommendation removes any existing one. A missing or
unparseable marker, a failed gateway request, or a review that is incomplete or
carries warnings — with or without findings — becomes "No recommendation": the
note comment says why. The recommendation never approves or merges the PR, and
the review job reaches it only after the completeness check passed.

Before the model call, a deterministic gate blocks auto-approval of changes to
the user-visible `ug` command surface. The workflow collects the pull request's
changed files from the compare API pinned to the reviewed base and head into a
file under `$RUNNER_TEMP`; `recommendation.py` returns "No recommendation"
with a needs-human-review note when the diff touches `src/ucode/cli.py` at
all — every command, group, flag, and help string is registered in that one
file, and diff-content scanning cannot see past hunk context, so the file is
gated whole rather than parsed. A truncated file list (the compare API caps
the files array) or an unreadable list fails closed; a collection failure is
non-fatal and the gate then fails closed on the missing file. The rubric and
the recommendation prompt still treat changes to a command's visible flags or
help as major findings on top of the file gate.

The job retains the existing protected runner, workspace, service principal, and
`UG_CLI_REVIEW_BOT_SP_CLIENT_SECRET`. `auth.py` uses the same OAuth
`client_credentials` exchange with `scope=all-apis`, masks the result, and exposes
it only as a same-job step output. No Anthropic key or developer profile is needed.
OCR sends it as a bearer token to the native gateway route `/ai-gateway/anthropic`
with the `system.ai.claude-opus-5-5` service and adaptive thinking. The service
principal needs access to that service. The old `UG_CI_REVIEW_MODEL` variable is
no longer used.

## Action and CLI

The workflow is adapted from Omnigent's `open-code-review.yml`. It uses the
unmodified action at a pinned commit and the pinned `1.12.0` CLI. The action
installs the CLI with `npm install -g`; npm uses the existing `db-npm` proxy at
Databricks' JFrog, authenticated through the same GitHub OIDC setup used by the
repository's terminal-bench workflow. No registry secret is stored in GitHub. The
owner-only `.npmrc` lives under `runner.temp` and is removed even when review fails.
TLS verification stays enabled.

The filter check supports the output contract of the configured `1.12.0` CLI
and the pinned action. An unverified CLI version fails completeness, even if its
log contains no recognized failure marker. Before changing either pin, verify
the filter's failure markers and update the contract checks and fixtures.

`.github/open-code-review/rules.json` adds workflow and Python test files, which
OCR excludes by default, to the reviewed set. The trusted repository `AGENTS.md`
and UG rubric are passed as the review background. Raw OCR artifacts are not
uploaded; `completeness.py` reports coverage in the job summary and fails the job when
the review is incomplete or does not match the requested head commit. A failed
finding filter or missing OCR stderr log also fails completeness and prevents
the recommendation steps. A valid zero-removal decision still passes, and a
skipped review is reported as skipped and does not require a log from a filter
that never ran.
An unreadable result, malformed JSON or non-object result fails with an error
annotation directing the reader to the workflow logs.
The step summary retains bounded, redacted filter diagnostics and aggregate
review usage; the same JSON is written to
`$RUNNER_TEMP/ug-review-filter-diagnostics.json`. The pinned CLI does not emit
per-response stop reasons or usage, so these remain unavailable unless a later
CLI supplies them. Raw responses, reasoning, tool arguments and errors are not
copied into this diagnostic report.
Every diagnostic response is checked for failure, including lines with a leading
timestamp or ANSI reset. The report retains at most
128 responses and records the total count and whether metadata was truncated;
this retention limit does not reject a valid review.

## Trust boundary

The job fetches `auth.py`, `completeness.py`, `recommendation.py`, `AGENTS.md`, and
the rubric from the default branch. It copies the completeness and recommendation
scripts to `$RUNNER_TEMP` before the action re-checks out the workspace. Comment
events run the default-branch workflow, and the action checks out the default branch. Label and
ready-for-review events use the PR's workflow definition, and the action checks out
the PR merge ref; they are restricted to in-repository branches. OCR reads the
diff through Git and never installs dependencies or executes PR code.

## Verification

`uv run pytest tests/test_ug_review_bot.py` covers the token exchange, workflow
contract, and completeness script directly. These component checks do not establish
gateway inference, CLI installation through the proxy, or live comment posting.

After this workflow and its auth helper are merged to the default branch, test
against an open PR by adding either review label or posting `/ug-review`. Watch
the **UG Review** run for successful gateway authentication and a complete review,
then verify that an actionable finding appears inline on the changed lines.
Use a small deliberate logic bug on a disposable PR to test positive findings,
and remove it afterward. Remove and re-add a label, or post a new comment, to rerun.
Marking a draft PR ready for review requests one review; a PR opened as ready
does not. Existing labels, label removal, label edits, and ordinary pushes do not
request another review.

## Polly review

The same triggers (`ug-review` or `code-review` label on an in-repo PR, an in-repo
draft marked ready for review, or a member `/ug-review` comment) also start
**Polly AI Review** (`.github/workflows/polly-review.yml`), ported from Omnigent's `polly-review.yml`. It runs Omnigent's `examples/polly` reviewer from
a pinned Omnigent commit against a frozen PR diff and posts one summary comment, skipping a
head commit that already has a Polly review. The runner, service principal, and gateway
token are the same as above; Omnigent's providers point at the gateway's
`/ai-gateway/anthropic` and `/ai-gateway/codex/v1` routes. Omnigent's Python
dependencies and the `@anthropic-ai/claude-code` and `@openai/codex` CLIs (pinned to the
`integration.yml` versions) install through the Databricks JFrog proxies, authenticated with
GitHub OIDC. Polly reads the trusted default-branch `AGENTS.md` and UG rubric as policy and
treats the PR as untrusted data. Set the repository variables `UG_POLLY_HARNESS` and
`UG_POLLY_MODEL` to override the defaults (`codex`, `system.ai.gpt-6-1-sol`, the model main's old reviewer used through `UG_CI_REVIEW_MODEL`).

`.github/scripts/polly-review/summary.py` is adapted from Omnigent (Apache-2.0).
`tests/test_polly_review.py` covers the workflow contract and the summary helper, not live
inference. Disposable smoke runs on the protected runner verified the apt tmux install,
the frozen-lockfile Omnigent install through JFrog, and a posted review.
