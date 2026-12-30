- date: 2026-12-22
- test: `tests/test_smart_routing_pricing.py::TestPriceCache::test_dotted_mps_and_hosted_lookalike_keep_distinct_prices`
- kind: caught regression
- PR: #2639

The model-provider source key collapsed dots to hyphens and collided with a hosted name. Preserve the provider source identity so both costs remain distinct.
