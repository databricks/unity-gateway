- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

A failed feedback form retained its task when the user supplied new feedback text
after another task. Both explicit categories and the category picker submitted the
older target. New text now starts a report about the current task; reopening an
empty form still retries the original target.

The new direct-text cases fail on the preceding source and pass with the fix.
Restored-history, empty-session and cancellation cases run in the native component
suite with Isaac and pane-placement boundaries replaced. They make no model calls
or live uploads.
