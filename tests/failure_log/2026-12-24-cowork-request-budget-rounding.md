- date: 2026-12-24
- test: `tests/test_cowork_routing.py::test_cowork_request_budget_cannot_grow_through_clock_rounding`
- kind: caught regression
- PR: #2683

Windows observed a request timeout of 10.000000000000014 against the ten-second
limit. Freezing the monotonic clock at 127.3 reproduces the same upward rounding
when a deadline crosses a binary precision boundary. Cap the request timeout by
the configured limit as well as remaining and attachment budgets. Preserve the
existing strict assertion and all elapsed-time, assignment and model checks.
