- date: 2026-12-15
- test: `tests/test_codex_smart_routing_v2.py::test_codex_session_routing_under_default_and_auto_versions`
- kind: test bug
- PR: #2289

The launch preset wrote `ENABLE_SMART_ROUTER_PROMPT_ROUTE`, which the selector
fixture did not restore, causing function and session teardown errors. Register
it on the fixture's existing monkeypatch stack; keep the leak detector unchanged.
