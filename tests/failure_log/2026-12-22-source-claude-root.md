- date: 2026-12-22
- test: `tests/test_claude_smart_routing_v2.py::test_savings_refresh_prices_a_catalog_qualified_claude_root`
- kind: change detector
- PR: #2637

The fixture answered only for a hosted destination and expected alias copying. It now answers for the catalog-qualified source and verifies its own rate.
