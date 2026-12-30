- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_mod_validation_and_event_forwarding[subagent-routing.test.ts]`
- kind: caught regression
- PR: #2468

A missing initial clock skipped model selection entirely. The mod now gives
each call a five-second routing window and skips its settings read, so the hook
marks the call instead of routing it with about half a second. A clock lost or
running backwards mid-call keeps the two-second marker reserve.
