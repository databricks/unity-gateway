- date: 2026-12-13
- test: `tests/test_smart_routing_pricing.py::TestPriceCache::test_custom_service_names_and_verified_billing_model_survive_the_cache`, `tests/test_codex_savings.py::test_custom_services_price_completed_native_usage_after_background_refresh`
- kind: caught regression
- PR: #2247

Numeric UC names such as `proj-1.2.3-4` and `proj-1-2.3.4` collapsed to the same
price-cache key. The completed-usage case reported $22.25 instead of $12.35.
Only known native GPT and Claude version spellings now override the UC namespace
pattern. The cache version changes so old ambiguous entries cannot supply prices.
The added namespace cases fail before the fix and preserve separate costs afterward.
