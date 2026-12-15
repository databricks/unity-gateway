- date: 2026-12-15
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[register.test.ts]`
- kind: caught regression
- PR: #2289

Concurrent native off commands confirmed two observations even when the second
CLI call reported an already-off session. Concurrent native commands now share
one pending operation. Confirmation requires the CLI's existing changed-state
reply; an unchanged reply still leaves routing off.
