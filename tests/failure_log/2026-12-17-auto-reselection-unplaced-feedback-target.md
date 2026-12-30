- date: 2026-12-17
- test: `tests/native_claude/mod_tests/auto-validation.test.ts` (Auto reselection after an unplaced empty-session report)
- kind: caught regression
- PR: #2484

After a feedback form failed to open in an empty session, explicitly selecting Auto
left its empty target pending. A later same-model report submitted `no-prior-task`
instead of its original task. The regression reproduced through `/auto`, the Auto
picker and `/model auto`. Public Auto selection now releases that pending target.
Internal Auto restoration and opening the model picker still preserve a failed
report for same-model retry after another task.
