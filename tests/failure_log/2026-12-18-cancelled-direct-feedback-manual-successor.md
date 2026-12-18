- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::cancelled direct-text feedback with manual successor preserves the current report`
- kind: caught regression
- PR: #2484

A direct-text submission was paused in environment preparation, cancelled through the open pane, and replaced by a manual report. The old command returned cancellation/retry guidance while that successor was open. Direct-text results now check the retained report identity. The successor stays usable and submits its own task without an old upload.
