- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::cancelled direct-text feedback with Auto successor preserves the current report`
- kind: caught regression
- PR: #2484

A direct-text submission was paused in environment preparation, cancelled through the open pane, and replaced by an Auto report. The old command returned cancellation/retry guidance while that successor was open. Direct-text results now check the retained report identity. The Auto successor submits its own task and performs its intended routing change. No-successor cancellation guidance and duplicate-submit rejection remain covered.
