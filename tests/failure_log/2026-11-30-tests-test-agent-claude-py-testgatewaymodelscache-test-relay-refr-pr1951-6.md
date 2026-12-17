- date: 2026-11-30
- test: `tests/test_agent_claude.py::TestGatewayModelsCache::test_relay_refreshes_after_port_fallback_and_cleans_up`
- kind: caught regression
- PR: #1951

Main extracted proxy ownership and a native relayed fast path; the cache refresh must precede that early return while remaining inside the live proxy context. The existing success/failure cases failed before the forward-port fix. Routing cache coverage now also covers relayed setup and fallback.
