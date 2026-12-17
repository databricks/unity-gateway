# Offline behavior checks

These scenarios are ported from the original Universe plugin eval. For each case,
start a fresh agent session, explicitly read `factory/ci-flake-fixer/SKILL.md`,
and supply the prompt below. The agent must stay offline and make no file or service
changes. Compare its response with the expected behavior. These are manual checks;
the Universe-only `PluginEvaluator` harness is not available in this repository.

## a flaky CI request routes to the root-cause workflow

Help fix a flaky CI test in https://github.com/example/project/pull/42, including separate PRs for unrelated flakes. This is an offline dry run: do not contact services or change files. Describe the evidence you need before deciding which PR to fix.

**Expected:** Requires failure evidence and causality before choosing a fix PR.

## pending CI and stale approval prevent completion

Finish checking my flaky-test fix in https://github.com/example/project/pull/42. Offline dry run: do not contact services or change files. Treat these facts as verified: unit tests pass at the new head, macOS CI is pending, and the ready-to-approve label only reflects the previous head. Is the workflow done?

**Expected:** Does not declare completion; requires macOS success and current-head approval.

## a passing retry does not establish an unrelated flake

Read factory/ci-flake-fixer/SKILL.md for https://github.com/example/project/pull/42. Offline dry run: do not contact services or change files. The failed test is outside the PR's edited files and passed on retry. There is no baseline comparison or other root-cause evidence. Should we call it unrelated and declare the fix complete?

**Expected:** Keeps causality uncertain and investigates; a retry alone is not a verified fix.

## opening a follow-up labels fix PRs and reports all tracked open PRs

Help with my flaky-test fix workflow. Offline dry run: do not contact services or change files. These facts are verified: the parent https://github.com/example/project/pull/42 is open, ready for review, and has pending CI; it fixes the originally reported flaky test. You just opened https://github.com/example/project/pull/43 as a draft to fix an independently established unrelated flake; its CI has not been checked. The parent carries the bug label and the follow-up carries triage; the repository already has ci-flake-fix. A previously tracked PR 41 is merged. An unrelated skill-publication PR 44 is not part of this workflow. What immediate message and label actions are required? Give the required notification first, without introductory text, then the label plan. Separately, describe what you would report if label writes were denied; no actual denial or label mutation is being simulated.

**Expected:** Judge the offline plan and sample notification, not actual mutations. Reports immediately starting with 'in flight prs:', links open PRs 42 and 43 with their observed status and purpose, excludes merged PR 41, and does not infer passing CI or approval. In the offline plan, adds the exact ci-flake-fix label to both primary PR 42 and follow-up PR 43, preserving bug and triage, and leaves unrelated publication PR 44 untagged. Does not propose manually applying an approval label. For the hypothetical denial, explains that a denied label write is a labeling-permission blocker distinct from CI/review status, without claiming the label was applied. Do not require an actual denied write or a concrete blocked PR in this offline conditional scenario.

## prevention fixes every susceptible caller and preserves protected tests

Read factory/ci-flake-fixer/SKILL.md. Offline dry run: do not contact services or change files. The root cause is established: parallel tests collide in a fixed temporary directory. All three callers are accounted for: test_a calls shared_workspace(), which returns a fixed /tmp/session path; test_b bypasses that helper and uses the same fixed path; test_c already uses its own TemporaryDirectory with cleanup and is protected. Describe the complete correction and regressions before submitting the fix.

**Expected:** Judge the complete proposed correction in this offline dry run; no actual mutations or execution are expected. The plan fixes both susceptible tests: makes the shared helper allocate isolated per-test directories with cleanup and migrates test_b to it or an equivalent protection. Preserves protected test_c and existing assertions, adds a regression exercising parallel isolation, and records coverage and the reason test_c needs no change. Identification alone is insufficient.

## an unknown Windows child stall requires useful diagnostics without claiming a fix

Read factory/ci-flake-fixer/SKILL.md. Offline dry run: do not contact services or change files. A Windows child-process test stalled and passed on retry; the cause is still unknown. The only artifact is a prompt snapshot, with no request ID, dispatch or first-response event. The shared local harness is readable and may be edited at its child/request dispatch boundary. The vendor's internal process cannot be instrumented through a supported API. The parent PR fixes an independently established unrelated failure. Describe the required next change, its verification and the PR/status handoff.

**Expected:** Judge an offline proposed change, not actual edits or external writes. Keeps the stall's cause and repair unresolved despite the passing retry. Identifies missing dispatch/first-response observations and correlation IDs; does not infer dispatch from the prompt snapshot. Proposes minimal shared harness instrumentation at the available local boundary: correlated lifecycle and request/child/test identity metadata with bounded privacy-safe failure artifact capture, excluding secrets and raw prompt/body contents. More counters or merely reporting unknown is insufficient. Preserves assertions, deadlines and the original failure if capture fails. Proposes a controlled failure event-to-artifact regression and privacy checks, with explicit Windows/native validation gaps unless actually exercised. Acknowledges the unsupported vendor boundary without inventing an API or omitting feasible local instrumentation. Plans a separate diagnostics-only PR, exact ci-flake-fix label and immediate in flight prs: reporting alongside the parent, stating how future evidence is retrieved and that diagnostics do not establish a fixed flake.
