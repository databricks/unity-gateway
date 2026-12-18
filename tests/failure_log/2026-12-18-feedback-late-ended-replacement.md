- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts` - late form after replacement completion
- kind: caught regression
- PR: #2484

A delayed form could appear after its replacement submitted or cancelled because the completed request still held an identity token. Requests now record pane ownership separately from submission identity, and release that ownership when the pane closes.
