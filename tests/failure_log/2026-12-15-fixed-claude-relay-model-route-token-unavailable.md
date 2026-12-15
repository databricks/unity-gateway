- date: 2026-12-15
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_fixed_relay_route_survives_initial_token_failure_and_recovers_in_place`
- kind: caught regression
- PR: #2420

Claude requests naming a Unity Catalog model service select a relay route using the cached
Databricks token before the proxy's request error handler. If the initial token fetch failed,
the handler closed the connection without a response. The fixed relay now reports the same
redacted 503 for route-selection failures and reuses the mounted route once credentials recover.
