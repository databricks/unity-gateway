- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_native_cache_writes_stay_unavailable_without_a_five_minute_rate`
- kind: caught regression
- PR: #2476

The rebase renamed the existing rate-refresh helper and broke the main-branch cache-rate test. Keep its original name so the caller continues to exercise missing-rate handling.
