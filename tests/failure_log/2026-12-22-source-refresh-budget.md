- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_bounded_price_refresh_reserves_time_for_hosted_rates`
- kind: change detector
- PR: #2637

The old controlled-clock test split the budget between metadata and hosted rates. It now verifies bounded rate-only refresh for all requested sources.
