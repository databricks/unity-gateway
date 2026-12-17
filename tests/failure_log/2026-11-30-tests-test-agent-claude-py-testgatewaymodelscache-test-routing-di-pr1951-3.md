- date: 2026-11-30
- test: `tests/test_agent_claude.py::TestGatewayModelsCache::test_routing_discovery_refreshes_before_setup_or_fallback`
- kind: caught regression
- PR: #1951

Routing enabled discovery after the cache refresh opportunity; launch now settles picker eligibility before refresh for routed success and setup-error fallback.
