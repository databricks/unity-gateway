- date: 2026-12-17
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::session cleanup continues if closing the feedback form fails`
- kind: caught regression
- PR: #2484

A rejected feedback-pane close prevented the session-end handler from forwarding
the event. The registered-handler regression fails on `246bab8` with the rejected
close promise. Catching that rejection lets downstream session cleanup run and
allows the next feedback report to select the new task.
