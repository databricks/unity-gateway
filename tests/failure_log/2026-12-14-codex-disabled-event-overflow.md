- date: 2026-12-14
- test: `tests/test_codex_savings.py::test_deferred_event_overflow_hides_affected_sessions_but_not_new_ones`
- kind: caught regression
- PR: #2247

Deferred events received while routing was disabled could overflow the buffer and
permanently hide earlier valid savings. The disabled-only case failed with both
native collaboration formats. Overflow now invalidates existing estimates only
when an enabled or unknown-state event is lost, including the incoming event.
The buffer stays bounded and still retains disabled lifecycle events for normal
replay. Coverage checks later enabled work and pending session starts as well.
