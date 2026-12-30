- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_rates_outage_keeps_cached_custom_prices`
- kind: change detector
- PR: #2637

The test coupled a cached price to metadata for its hosted backing. It now verifies fresh own prices survive a rates outage for custom and provider sources.
