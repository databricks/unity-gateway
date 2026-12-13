- date: 2026-12-10
- test: `tests/test_codex_savings.py::test_rates_failure_preserves_custom_prices_only_for_verified_billing`
- kind: caught regression
- PR: #2247

A component test with a seeded cache found that a failed hosted-rates request
returned before invalidating a custom service's old
price, even when fresh metadata showed external billing or a different hosted
model. The estimate could still claim savings using that rejected price. Invalidate
those custom prices during an outage while preserving unexpired prices for unchanged
verified billing, with their original expiry.
Interactive launches start with an empty cache; this is component coverage of
the refresh helper, not an observed live billing change.
