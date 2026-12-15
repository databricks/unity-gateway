- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_bounded_price_refresh_reserves_time_for_hosted_rates`
- kind: caught regression
- PR: #2247

With several custom services, alphabetical metadata lookup exhausted the budget before
pricing the selected main model. Both added app-server and interactive cases failed on
the preceding source with a missing main price. Launches now retain main-model priority
and spend the existing metadata allowance on missing prices before revalidating warm
entries. The expanded cases require a price for the main on the first launch and progress
across subsequent launches, while preserving hosted-rate time and retryable failures.
These controlled-clock checks do not establish live gateway timing.
