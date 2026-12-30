- date: 2026-12-30
- test: `tests/test_databricks.py::TestModelProviderServicesCache::test_one_call_serves_every_agent`
- kind: change detector
- PR: #2835

Codex discovery now asks the gateway's Codex listing about an Anthropic service whose only compatible
targets are Messages targets, and offers that service only when the listing serves one of them. The
test's stub answered every request with the workspace's service listing, so the Codex listing counted
as a second call to that listing. The stub now answers the Codex listing separately and counts it on
its own; the workspace-listing count still expects one call.
