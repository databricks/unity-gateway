- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_identical_endpoint_rates_price_native_cache_writes_for_every_source`
- kind: caught regression
- PR: #2637

Rate responses using equivalent case and context-window spellings were discarded. Refresh now matches the cache's model key.
