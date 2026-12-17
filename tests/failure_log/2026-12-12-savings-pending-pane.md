- date: 2026-12-12
- test: `tests/native_claude/mod_tests/savings.test.ts` - `/smart-router usage never waits for pending pricing or reports the previous session`, `the savings report keeps the completed amount across a long request`, `ordinary tool-loop steps save and price as each request completes`; `tests/test_smart_routing_savings.py::test_completed_requests_are_priced_while_others_are_pending`
- kind: change detector
- PR: #2360

The tests pinned the old rule that a pending request or unsaved change hid the estimate
and that completed steps were priced only at the turn boundary. The pane now keeps the
latest estimate from completed requests, reports the pending count, and prices each
completed request. Fail-closed cases (incomplete, failed save, expiry, inactive savings,
previous session) still hide the amount.
