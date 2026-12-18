- date: 2026-12-13
- test: `tests/test_codex_savings.py::test_bounded_price_refresh_reserves_time_for_hosted_rates`
- kind: caught regression
- PR: #2247

Custom-service metadata and hosted rates each received the entire eight-second
app-server startup allowance. A timed-out metadata lookup delayed even fast hosted
prices past the launch join. Controlled-clock cases reproduced nine and sixteen
seconds of requests. The refresh now reserves half the allowance for hosted rates
and limits that request to the remaining shared deadline. Unavailable metadata and
rates remain retryable instead of creating negative cache entries.
