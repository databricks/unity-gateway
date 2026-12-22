- date: 2026-12-22
- test: `tests/test_smart_routing_pricing.py::TestPriceCache::test_custom_service_names_and_verified_billing_model_survive_the_cache`
- kind: change detector
- PR: #2637

The fixture populated a removed billing-model field. It now round-trips source prices, with separate coverage rejecting old cached aliases.
