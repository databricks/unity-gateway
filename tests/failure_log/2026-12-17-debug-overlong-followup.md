- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

An overlong follow-up wrote its validation error to the idle pane state, while the active investigation continued to display its previous note. Put the error on the active investigation. A native component case verifies the visible limit and unchanged capture, result and model-call counts.
