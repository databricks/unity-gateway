- date: 2026-12-21
- test: `tests/test_smart_router_configure.py::test_optional_smart_router_failure_keeps_configured_agents`
- kind: test bug
- PR: #2615

The optional setup warning used the normal UI output stream. Check for the retry
command across both captured streams, since the warning is the contract.
