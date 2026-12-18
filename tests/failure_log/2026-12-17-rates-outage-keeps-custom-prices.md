- date: 2026-12-17
- test: `tests/test_codex_savings.py::test_rates_failure_preserves_custom_prices_only_for_verified_billing[None-v2]`
- kind: change detector
- PR: #2452

A transient rates failure (5xx, timeout, connection error) used to drop a cached custom or MPS
price whose billing model was not verified — `refreshed` still marked non-hosted services
unpriced, and `_keeps_verified_custom_price` retained only prices with a hosted
`billing_model`, so a successful fetch followed by HTTP 503 traded the price for an unpriced
marker and the estimate disappeared. The product change (a review fix) keeps every unexpired
cached price through a rates outage, the way hosted prices were already kept: only a
definitive answer (the query omitting the name or giving it empty costs, or a 403/404 metadata
lookup) may remove one, and never-priced models stay unmarked so the next launch retries them.
`test_rates_failure_preserves_custom_prices_only_for_verified_billing` pinned the old
billing-model-verified survival and failed on the correct change (its `[None]` and
`[system.ai.gpt-6-astra]` cases); it is now `test_rates_outage_keeps_cached_custom_prices`,
which keeps the cached price across every metadata answer during the outage.
`test_prompt_route_refresh_invalidates_persistent_custom_prices` pinned the same invalidation
for the persistent cache; it is now
`test_prompt_route_refresh_keeps_persistent_custom_prices_on_outage`, which keeps the custom
price alongside the hosted one, with the next successful refresh re-establishing a changed
billing model.
