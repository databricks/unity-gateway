- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[routing-logs.test.ts]`
- kind: caught regression
- PR: #2497

A long selected model name overflowed the routing logs list because only the prompt preview
was shortened. The list now bounds the model label to the pane width, while the detail keeps
the full selected name and service ID.
