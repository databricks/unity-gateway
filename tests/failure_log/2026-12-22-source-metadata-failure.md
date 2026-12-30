- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_custom_service_lookup_failure_preserves_only_retryable_prices`
- kind: change detector
- PR: #2637

The test tied price retention and telemetry to metadata lookups. Metadata is no longer needed; the replacement covers stale alias rejection and rates-outage behavior.
