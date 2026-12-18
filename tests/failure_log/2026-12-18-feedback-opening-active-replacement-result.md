- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a stale opening form cannot close its replacement report`
- kind: caught regression
- PR: #2484

A superseded opening returned retry guidance even though its replacement was
active. The old request now leaves the replacement to provide its own result,
while preserving the replacement pane and target.
