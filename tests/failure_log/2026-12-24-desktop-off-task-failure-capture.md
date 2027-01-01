- date: 2026-12-24
- test: `tests/test_codex_desktop_evidence.py::test_task_failure_reads_fresh_public_parent_and_child_outcomes`
- kind: pending investigation
- PR: #2683

The native macOS journey passed baseline, routed work, logs detail and off controls,
then timed out waiting for the off task's visible result. Its last saved session
snapshot predated that task. Neither child failure nor a UI matching defect can be
inferred from the missing snapshot.

Task UI/completion failures now reread native rollouts and record a bounded public
projection of the matching parent turn and linked children. It preserves completion,
abort, public final and fixed delegation status metadata, with explicit truncation.
Prompts, reasoning, developer context, tool arguments, raw outputs and file paths
are excluded. Parent history is excluded from child completion evidence.

Assertions, expected task values, prompts, timeouts and production behavior remain
unchanged. Component checks cover fresh-file reads, private-data exclusions,
incomplete/error states, inherited history and bounds. Native cause remains unknown.
