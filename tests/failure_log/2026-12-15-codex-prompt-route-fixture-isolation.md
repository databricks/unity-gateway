- date: 2026-12-15
- test: `tests/test_codex_smart_routing_v2.py::test_codex_session_routing_under_default_and_auto_versions`
- kind: test bug
- PR: #2247

Applying a routing preset wrote `ENABLE_SMART_ROUTER_PROMPT_ROUTE`, which the shared
product-selector fixture did not yet track. The leak guard reported the flag at both
function and session teardown. Add it to the fixture's existing monkeypatch cleanup;
the leak guard and launch assertions remain unchanged.
