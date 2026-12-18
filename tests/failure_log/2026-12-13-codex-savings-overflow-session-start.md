- date: 2026-12-13
- test: `tests/test_codex_savings.py::test_deferred_event_overflow_hides_affected_sessions_but_not_new_ones`
- kind: caught regression
- PR: #2247

An early-child event overflow cleared pending native session-start requests along
with the incomplete accounting. A new session whose start response arrived after
overflow therefore never opened its own ledger. Both native collaboration cases
failed with the pending request before the fix. Overflow now marks existing
sessions incomplete and clears deferred events while preserving pending starts.
