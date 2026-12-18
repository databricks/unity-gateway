- date: 2026-12-15
- test: `tests/test_smart_routing_pricing.py::test_invalidated_prices_stay_retryable_across_cache_copies`
- kind: caught regression
- PR: #2247

Merging the persistent-cache writer with custom-price invalidation left an obsolete
price in the target cache: deletion from the source did not travel with a copy.
Timestamped invalidation markers now survive copies, block older prices and remain
absent from the fresh-key set so a later refresh can retry.
