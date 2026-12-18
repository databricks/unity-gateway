- date: 2026-12-17
- test: `tests/test_codex_routing.py::test_non_throttle_router_errors_are_not_retried`
- kind: caught regression
- PR: #2502

Router POST retries inherited the GET status set and retried HTTP 499, 502 and 504.
The regression cases failed because each error triggered another selection request.
A local status set now retries only 429 and 503. A fake-clock check also rejects a
mutation that gives retries the full timeout instead of the remaining budget.
