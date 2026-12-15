- date: 2026-12-15
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_fixed_relay_route_survives_initial_token_failure_and_recovers_in_place`
- kind: caught regression
- PR: #2420

On background-service restart, the relay route factory fetched its first Databricks token while constructing the route. A transient credential error made the service skip that listener, so existing Claude sessions received 404 until a later launch registered it again. The fixed relay now defers that initial failure, keeps the route mounted, returns an actionable 503 while credentials remain unavailable, and retries on a later request without re-registering the listener.
