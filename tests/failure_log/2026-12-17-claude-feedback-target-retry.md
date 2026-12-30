- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

An unavailable or throwing feedback form let a later prompt replace the report's
selected task. Empty-session retries could also attach that later task. Keep a
separate pending target through retries, releasing it on submission, cancellation,
or session end. Submission and explicit cancellation clear it directly; a close
event also releases the target when the form was placed.

The target-retention cases fail on the previous source and pass with the repair
on Claude 2.1.325. Native feedback and Auto component checks also pass. Pane
placement and the outgoing Isaac process are substituted; host pane closure uses
the registered handlers. These checks make no model calls or live uploads.
