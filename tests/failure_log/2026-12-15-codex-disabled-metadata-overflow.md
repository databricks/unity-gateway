- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_deferred_event_overflow_hides_affected_sessions_but_not_new_ones`
- kind: caught regression
- PR: #2247

Buffer overflow discarded disabled model updates without marking accounting incomplete.
Later enabled child work could then use the spawn model's stale price and report false
savings. Losing model or parentage metadata now suppresses affected estimates, including
when the update itself triggers overflow. Both receipt formats retain coverage for
disabled usage-only loss, which still preserves prior savings, and fresh-session recovery.
