- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[smart-router-debug.test.ts]`
- kind: caught regression
- PR: #1982

Stopping while the initial local checkpoint was pending still dispatched a feedback capture. Recheck cancellation before starting capture. A capture already in progress retains its feedback and records cancellation without inference.
