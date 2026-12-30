- date: 2026-12-17
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::a form finishing opening after session end is closed before a new report`
- kind: caught regression
- PR: #2484

A deferred form open completed after `session.end` and left the old report available in
the new session. The case failed on `f550f82` because the command reported success.
The opener now retains its session epoch and pane ID, closes stale placement, and
allows a new report to select the resumed session's task.
