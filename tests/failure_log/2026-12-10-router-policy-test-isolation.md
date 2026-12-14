- date: 2026-12-10
- test: `tests/test_codex_smart_routing_v2.py::test_codex_session_routing_under_default_and_auto_versions`
- kind: test bug
- PR: #2247

The shared product-selector fixture omitted `ROUTER_POLICIES_VERSION`. Applying a
configuration version left that flag in the test process, and the fixture leak
guard reported both function and session teardown errors. Track its absence and
restore its inherited value alongside the other routing selectors. No production
routing or environment-restoration behavior changes.
