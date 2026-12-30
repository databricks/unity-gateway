- date: 2026-12-22
- test: `tests/test_codex_savings.py::test_custom_services_price_completed_native_usage_after_background_refresh`
- kind: change detector
- PR: #2637

The old test used a hosted destination when the custom source returned empty costs. The corrected test keeps the estimate unavailable until the source returns its own rate.
