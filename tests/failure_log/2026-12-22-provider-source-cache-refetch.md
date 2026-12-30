- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_app_server_refetches_a_v3_price_cache`
- kind: caught regression
- PR: #2639

A version-3 cache may contain an ambiguous provider-source key. The cache version changes so the next launch ignores that cache and fetches fresh rates.
