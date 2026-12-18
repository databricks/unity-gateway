- date: 2026-12-13
- test: `tests/test_codex_savings.py::test_orchestrated_app_server_does_not_cache_failed_price_fetch`
- kind: caught regression
- PR: #2247

Main's shared app-server price cache retains authoritative unpriced results.
Combining that behavior with custom-service resolution cached failed metadata
and rate requests as unpriced for a day, preventing the next launch from retrying.
The custom-service cases reproduced both failures after the merge. Failed lookups
now remove unverified prices without caching a negative result. A later launch
retries, while authoritative unpriced results retain their existing expiry.
