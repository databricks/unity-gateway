- date: 2026-12-16
- test: `tests/test_agent_claude.py::TestRelayBlockingManagedSettings::test_static_model_uses_the_matching_managed_relay`
- kind: caught regression
- PR: #2420

A signed-in developer with a relayed static model fell back to Databricks auth
because UG treated its managed relay URL as an enterprise override. Static model
selection now checks the trusted relay URL and expected routing headers together.
