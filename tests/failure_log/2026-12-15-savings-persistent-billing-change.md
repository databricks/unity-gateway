- date: 2026-12-15
- test: `tests/test_codex_savings.py::test_prompt_route_refresh_invalidates_persistent_custom_prices`
- kind: caught regression
- PR: #2247

A custom service changed its billing model while the rates API was unavailable.
The launch removed its own price, but the next launch recovered the obsolete price
from the persistent cache. Refreshes now copy invalidations even after a partial
API failure, while preserving the failure stamp and unchanged hosted prices' expiry.
