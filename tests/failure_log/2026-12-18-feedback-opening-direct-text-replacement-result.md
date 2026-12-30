- date: 2026-12-18
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a late form closes after its replacement finishes by direct-text`
- kind: caught regression
- PR: #2484

A late opening returned retry guidance after its replacement had finished.
Retain the existing silent result for a superseded request with a replacement;
keep the late-pane cleanup and next-report assertions.
