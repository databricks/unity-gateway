- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[orchestrator-brief.test.ts]`
- kind: caught regression
- PR: #2468

The budget read yielded between the duplicate check and the call reservation.
Two waiters could then route the same call. The check and reservation now run
together after the budget read.
