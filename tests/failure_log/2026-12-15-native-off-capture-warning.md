- date: 2026-12-15
- test: `tests/native_claude/mod_tests/register.test.ts`
- kind: caught regression
- PR: #2289

A successful off with an unreadable control acknowledgement warned about failed
capture even when feedback was disabled, sampling was disabled, or Omni had already
collected feedback. Those cases fail against the previous modules. The visible
warning now requires an attempted observation; other diagnostics go to debug.
Routing stays off and an unreadable acknowledgement never confirms capture.
