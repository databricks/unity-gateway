- date: 2026-12-23
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::session cleanup continues while closing the feedback form stalls`
- kind: caught regression
- PR: #2484

On `c7855e8f`, `session.end` awaited the feedback pane close before forwarding the
event, so a close that never settled held every later session-end handler. The
component case timed out after 5 s. The handler now starts the close without
waiting, and later cleanup and the next report proceed.
