- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_orchestrated_app_server_retries_only_failed_price_fetches`
- kind: change detector
- PR: #2637

The test expected retries and source lists to depend on metadata lookups. It now checks retries for failed rate requests across source types.
