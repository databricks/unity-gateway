- date: 2026-12-18
- test: `tests/native_claude/mod_tests/auto-validation.test.ts::manual cancel during preparation prevents upload and permits a new report`
- kind: caught regression
- PR: #2484

Cancel closed a manual form while environment preparation was pending, but the
old request still uploaded. Explicit manual cancellation now supersedes that
request and releases its busy state. A later report can submit; Auto-off
cancellation retains its existing behavior.
