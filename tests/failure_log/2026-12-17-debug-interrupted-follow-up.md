- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

Sending an interrupted request result could fail after the next question was cleared. Keep the follow-up input until its own model request starts.
