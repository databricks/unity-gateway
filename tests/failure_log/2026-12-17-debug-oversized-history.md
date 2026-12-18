- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

A latest exchange over 6,000 characters removed itself from follow-up context and the restored pane. Retain a bounded excerpt of that exchange while saving the answer separately.
