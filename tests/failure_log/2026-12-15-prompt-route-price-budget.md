- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_bounded_price_refresh_reserves_time_for_hosted_rates`
- kind: caught regression
- PR: #2247

The interactive prompt-route launch limited its wait to eight seconds but did not
pass that budget into the refresh worker. Custom metadata could consume ten seconds
before the worker fetched healthy hosted rates, leaving the first prompt unpriced.
Forward the existing launch budget so metadata and rates share it. The expanded
controlled-clock test calls both launch paths and reproduced the missing budget in
the interactive cases. It checks prices at launch yield and keeps failures retryable;
it does not establish live request timing.
