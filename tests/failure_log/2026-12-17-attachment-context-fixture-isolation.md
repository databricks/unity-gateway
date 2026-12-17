- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::test_codex_session_routing_under_default_and_auto_versions[None-fresh]`
- kind: test bug
- PR: pending

The version preset writes `ENABLE_SMART_ROUTER_ATTACHMENT_CONTEXT` directly. The
shared fixture deleted the flag without recording its initial absence, so the
report-only isolation guard found it after teardown. The failure reproduces with
unchanged main source. Include the flag in the existing product-selector fixture
so both set and absent values are restored; keep the leak guard unchanged.
