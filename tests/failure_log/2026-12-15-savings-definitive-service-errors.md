- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_custom_service_lookup_failure_preserves_only_retryable_prices`
- kind: caught regression
- PR: #2247

An absent or access-denied custom service was treated as a temporary API outage. It
retained obsolete prices and prevented the refresh completion callback, which suppresses
hosted-rate waiting on later launches. HTTP 403 and 404 now record an answered, unpriceable
service. Transport failures, deadlines and rejected credentials remain retryable and
retain verified prices only until their original expiry.
