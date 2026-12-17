- date: 2026-11-30
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch` relayed fallback cases
- kind: change detector
- PR: #1951

The new cache HTTP boundary escaped routing-focused tests after main added relayed routing; those tests now isolate cache I/O, which remains exercised by TestGatewayModelsCache, without changing proxy/routing assertions.
