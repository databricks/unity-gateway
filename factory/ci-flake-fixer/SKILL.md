---
name: ci-flake-fixer
description: Fix a flaky test from a CI job or PR, shepherd review and CI until the latest commit is green and reviewer-approved, and open separate PRs for unrelated flakes discovered along the way.
---

# CI flake fixer

Turn a CI failure or PR into a verified fix. Keep iterating on review and CI until the latest PR head has passing applicable checks and the repository's reviewer-applied approval signal. A passing retry alone is not a root-cause fix.

## Scope and authorization

- Accept a CI job/run URL or PR URL. Infer repository, branch, base and review conventions from the supplied link and repository instructions; do not hardcode a repository, model, platform or base branch.
- When explicitly invoked to execute this workflow, publishing fix branches/PRs, applying `ci-flake-fix` to its flake-fix PRs, replying to and resolving addressed comments, requesting the repository's automated review, and rerunning classified unrelated failures are part of the requested work, subject to the user's constraints and tool permissions. A question asking only for diagnosis remains read-only.
- Create new PRs as drafts. Mark them ready once the fix and local checks are complete when executing the full review-and-CI workflow; preserve an existing PR's state unless the requested workflow calls for changing it.
- Do not merge, admin-merge, manually approve or apply an approval label. Those require separate explicit authorization; approval of a parent PR does not authorize merging any follow-up PR.
- Honor applicable checkout, Git, build, credential and persistence instructions. Prefer service MCP tools; use the documented CLI fallback for missing capabilities. Never change accounts, permissions or access policies to work around a denial without user authorization.

## Establish what failed

1. Record the exact failing job, attempt, tested head/merge SHA, test and assertion. Retrieve relevant logs, artifacts and native application evidence; distinguish old/superseded checks from the current attempt.
2. Trace the assertion, shared helper and callers. Read the complete relevant function/configuration and its applicable instructions. Use the smallest evidence set that establishes the failure path.
3. Classify with evidence:

   | Classification | Action |
   | --- | --- |
   | Caused by this PR | Fix the current PR; a rerun is not remediation. |
   | Independently established pre-existing failure or unrelated flake | Rerun the smallest affected job/dependents and investigate a separate fix PR. |
   | Superseded/cancelled attempt | Follow the replacement run; do not call it a flake. |
   | Cause uncertain or evidence missing | Investigate, then implement the telemetry fallback below if the cause remains unknown; do not guess or declare it unrelated. |

   PR causality needs a concrete changed path, relevant baseline comparison, or equivalent evidence. Merely failing outside edited files, or passing on retry, is insufficient. Attribute an application crash, updater restart, request rejection or infrastructure failure only when its evidence supports that distinction.
4. If artifacts omit decisive details, follow the telemetry fallback below. A passing retry does not remove this obligation when the cause remains unknown.

## When the cause remains unknown

Implement and submit the smallest useful telemetry improvement before ending an unresolved investigation. Identify the missing observation that would distinguish the remaining hypotheses; extra counters that cannot answer that question are insufficient.

- Prefer existing shared test-harness instrumentation so related tests benefit too. Where the gap is in product code, use its established observability conventions and applicable rollout rules; keep the change limited to the investigation's scope.
- Capture structured, correlated lifecycle events at the missing boundary: for example child creation, request dispatch, first response, completion, error, timeout or process exit. Include available CI run/job/attempt URLs, commit, test/session/child identity, request/trace IDs, timestamps and relevant runtime versions. Mark unavailable identifiers explicitly rather than inventing them or claiming dispatch from a prompt snapshot alone.
- Collect only bounded, privacy-safe metadata. Do not log credentials, raw prompts, file contents, unrestricted headers or response bodies. Retain the evidence as a discoverable CI failure artifact even when the application exits; collection failures must not replace the original test failure or change assertions, retry limits or deadlines.
- Verify the telemetry with regression and privacy checks. Exercise the event-to-artifact path through a controlled failure where feasible; merely setting an exporter flag is not proof that capture or correlation works. Report native-platform validation gaps explicitly.
- Submit the change as a clearly identified **diagnostics-only** PR, normally separate from an unrelated parent fix. Apply `ci-flake-fix`, report it in `in flight prs:`, and record what a future occurrence should reveal and how to retrieve it. The label tracks the investigation; it does not establish that the flake is fixed. Keep the cause and repair status unresolved until evidence supports a correction.

If the missing boundary cannot be instrumented within available access or supported APIs, report the concrete blocker, the observation still needed and the next feasible capture point. Do not fabricate an exporter, change permissions or promise telemetry that cannot be collected. This exception is not a reason to omit feasible instrumentation elsewhere in the authorized path.

## Make the smallest complete fix

- Reproduce the observed failure with a meaningful regression before changing the implementation where feasible. Keep native protocol/UI checks distinct from component tests and report which actually ran.
- Fix the shared cause once and perform the prevention pass below; do not stop at the first failing test.
- Preserve task completion, model/provider, session/context identity, security and error checks. Do not weaken assertions, skip failures, add blanket retries or inflate timeouts to obtain green CI.
- Retry a proven safe operation, not an uncertain side effect. Never replay a submitted task, tool action or transaction merely because a UI response disappeared.
- When external software changes during a test, prefer its supported test-environment setup/pinning controls over per-test recovery. Validate shared setup ordering and coverage; keep normal user/product behavior outside a test-only fix.
- Run appropriate regression checks, repository metadata/contract checks and final lint/format/type checks. Inspect structured test results where available. A mocked envelope matching an assumption is not proof of the live failure.
- Apply a Ponytail/Simplify pass to the touched working code before publishing: reuse existing patterns and remove unnecessary complexity without changing behavior or deleting valuable regression coverage. Use the installed skills when available; the workflow does not depend on their presence.

## Prevent the same failure in related tests

Once the failure mechanism is established, trace its shared helpers, setup/cleanup, callers and equivalent test entrypoints. Check relevant platforms, providers and capability variants when they use that mechanism, including paths that have not failed yet. Similar names alone are not evidence of the same vulnerability.

- Build a small coverage map: affected path, the shared assumption that can fail, existing protection, and the correction or reason it is unaffected. Reuse already gathered code and artifact evidence.
- Fix all demonstrated susceptible paths, preferably at the common setup/helper boundary. Where equivalent callers bypass the shared protection, migrate them or add the smallest appropriate guard. Preserve their distinct behavior and assertions; do not apply another agent/platform's recovery contract without evidence.
- Add meaningful regression coverage for the failure condition at the shared boundary and any materially different caller or platform behavior. Exercise the previously failing case and negative controls so unrelated errors, wrong contexts or unsafe retries still fail.
- Keep prevention of this same cause in the current PR. Put independently rooted flakes in separate PRs and report them in `in flight prs:`. Do not duplicate a fix already merged or in flight; consume or reference it and verify the affected test uses it.
- Finish this pass when the identified mechanism's callers and relevant variants are accounted for. Report covered paths, intentional exclusions and live-validation gaps. Do not promise that all tests are flake-free or start an unrelated repository-wide audit.

## Publish and iterate

1. Inspect the actual diff. Open or update the PR with the cause, behavior change, verification and material limits. State explicitly whether the change affects the test harness, product behavior or both.
2. Push the complete tested change to the intended PR head. Verify the remote head; use a new branch from current mainline for each independent flake fix, preserving isolation from the parent PR. Add the exact `ci-flake-fix` label to every flake-fix or diagnostics-only investigation PR this workflow opens or updates, including the primary fix and each separate follow-up. Reuse the repository label, or create it with a concise flake-fix description if absent and permitted; preserve all other labels and verify the result. Record and report a blocked label write. Do not tag an unrelated feature PR merely because it was monitored, or label a skill-publication PR as a test fix.
3. Read all current inline review threads and relevant issue comments, including pagination. Check each actionable finding against code and evidence. Fix valid findings, respond individually with the change and verification, and resolve only addressed threads. Explain disagreements rather than silently resolving them. Issue comments may not have a resolvable state.
4. Request review using repository conventions. For Unity Gateway, discover/verify the `/ug-review` workflow and `ready-to-approve` label rather than assuming they exist elsewhere. If the workflow requires an exact comment body and MCP injects a footer, use the authorized CLI capability to send the exact command. Avoid duplicate requests while a review is pending.
5. Watch review and CI together. Delegate external-state polling to an available low-cost native agent when applicable instructions permit it; otherwise wait between bounded checks. Do not repeatedly re-investigate sources while waiting. Report meaningful findings, not poll churn.
6. For each new CI failure, return to the classification above. For a confirmed unrelated failure, allow one targeted rerun before new evidence is required; do not rerun indefinitely until lucky. Include necessary dependent aggregates. Open a separate draft PR with the grounded fix and regression; if its cause cannot be established, submit the telemetry fallback rather than inventing a fix.
7. Repeat fix, regression, simplify, push, response and review as needed. A push invalidates readiness evidence from older heads. Verify both CI and automated review on the new head or its matching tested merge commit.

Track the parent and follow-up PR URLs, heads, review requests/findings, classifications, reruns, fixes and checks in a concise journal in a persisted checkout. Reuse this state after interruptions. Do not create recurring scheduled tasks or promise monitoring beyond the active session unless separately requested.

## Report in-flight PRs

Immediately after opening any new PR, send the user a message starting with `in flight prs:`. List every open PR tracked by this workflow, including the parent and separate flake fixes. For each, provide a clickable full PR URL, its observed draft/review/CI status, and one sentence explaining why it was opened. Use `pending` or `not checked` when appropriate; do not infer approval or passing CI. Keep the list current in the journal and exclude merged/closed PRs from the in-flight list. If delegated work opens a PR, have its owner notify the user-facing agent immediately so reporting does not wait for the final handoff. Include the current list in the final handoff as well.

## Completion and stopping

Finish only after a fresh read establishes all of the following for the current parent head:

- Every applicable required check and started CI job is successful, with no failed, pending, timed-out, action-required or missing required check. Conditional advisory jobs that legitimately did not apply can be skipped/neutral; identify them explicitly. Read every page of matrix jobs/statuses and follow current attempts/aggregates.
- The repository's actual reviewer approval signal applies to that exact head. A stale label, approval on an old commit or manually added label is not evidence. If no automated review convention exists, use the repository's real review requirements and report any human dependency.
- Current actionable review comments are addressed and replied to; resolvable addressed threads are resolved.
- Every flake-fix or diagnostics-only investigation PR opened or updated by this workflow carries `ci-flake-fix`, or an explicit labeling-permission blocker is reported.
- The prevention pass accounts for related susceptible tests, with shared fixes/regressions and explicit exclusions or validation limits.
- Any separate flake PRs required by this run are submitted with their validation and remaining live-test limits reported. Their existence does not excuse a still-red parent. Unless the user requests shepherding those PRs too, report their outstanding CI/review state without recursively requiring every follow-up to reach readiness.

Do not keep mutating external state without progress. Stop repeated reruns if a flaky rerun fails again without a new grounded correction; continue with the telemetry fallback when the cause remains unknown. An unresolved investigation ends with a validated diagnostics PR or a concrete instrumentation blocker, not a claim of a fixed flake. Stop and report the exact unmet condition if access is denied, a service/manual approval is required, or the same finding recurs unchanged after a fix. Preserve work for resumption. A finite user-provided deadline or budget takes precedence; do not claim readiness when it expires.

If separately authorized to merge after green CI, re-read checks and head immediately before merging and pin the merge to that verified head. Never bypass a failed/pending check; do not automatically extend that authorization to separate PRs.

Return the parent PR, latest commit, actual CI/review evidence, responses/resolutions, separate PRs and material limits. Keep “locally tested,” “passed on rerun,” and “fixed and exercised live” distinct.
