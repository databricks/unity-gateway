- date: 2026-12-30
- test: `tests/test_databricks.py::TestModelProviderServicesCache::test_one_call_serves_every_agent`
- kind: change detector
- PR: #2835

The test checks that one listing call serves every agent, then that each agent gets the services
matching its API. Codex now also takes an Anthropic service's Messages targets, which the gateway
translates for it, so Codex's expected list gains the Anthropic service.
