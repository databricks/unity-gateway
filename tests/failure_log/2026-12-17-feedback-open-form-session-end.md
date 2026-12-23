- date: 2026-12-17
- test: `tests/native_claude/mod_tests/feedback-target.test.ts::clearing the session closes an open feedback form`
- kind: caught regression
- PR: #2484

An already-placed feedback pane survived native `/clear` on `81a939f`, although
`session.end` cleared its selected task. The component regression reproduced the
remaining pane. The session-end handler now closes it before forwarding the event,
and a new report can select the next session's task.
