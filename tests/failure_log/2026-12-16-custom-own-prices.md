- date: 2026-12-16
- test: `tests/test_codex_savings.py::test_bounded_price_refresh_reserves_time_for_hosted_rates`
- kind: change detector
- PR: #2449

`_refresh_savings_prices` now sends the original custom service and MPS names to the
endpoint-rates query in the same call as the hosted names, and a service the query endpoint
prices from its own rate (external destinations, MPS sources) keeps that price instead of
staying unpriced. The tests that pinned the old request flow failed on that correct change, and
the fixes were in the tests: the `rates` mock in
`test_bounded_price_refresh_reserves_time_for_hosted_rates` answers only the hosted names so the
metadata-retry scenario stays under test, `test_orchestrated_app_server_retries_only_failed_price_fetches`
expects the custom name in the query sources (alone until its metadata resolves),
`test_launch_refreshes_prices_for_savings_or_orchestration` prices `catalog.schema.custom` from
its own echoed rate, and `test_custom_service_lookup_failure_preserves_only_retryable_prices`
checks the metadata-failure behavior.
