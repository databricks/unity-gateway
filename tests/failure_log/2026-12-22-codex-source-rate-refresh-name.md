- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_identical_endpoint_rates_price_native_cache_writes_for_every_source`
- kind: caught regression
- PR: #2476

The rebase renamed the existing shared rate-refresh helper and broke callers added on main. Retain the original helper name for every source.
