- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[feedback-target.test.ts]`
- kind: caught regression
- PR: #2484

A deferred form open reported a failure after another form replaced it. In the Auto-off flow, its error cleanup also cleared the replacement pane identity. Return a neutral superseded result, including rejected opens, and guard Auto-off cleanup by request ownership. The regressions check silent completion and submission from the replacement form; Auto cases use the registered-handler adapter.
