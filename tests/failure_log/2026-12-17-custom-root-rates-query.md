- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_savings_refresh_prices_a_catalog_qualified_claude_root`
- kind: change detector
- PR: #2475

The query API now requests the custom service alongside the hosted model names.
The test checks all three sources in one request. Only the stripped alias returns
a rate, and the cached service price must still use the hosted billing model.
