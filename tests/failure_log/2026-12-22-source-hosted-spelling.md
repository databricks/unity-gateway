- date: 2026-12-22
- test: `tests/test_claude_smart_routing_v2.py::test_savings_refresh_prices_direct_hosted_alias`
- kind: change detector
- PR: #2637

The old test substituted a differently named hosted source. It now verifies that an unrequested hosted rate does not price the requested source.
