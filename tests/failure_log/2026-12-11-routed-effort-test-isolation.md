- date: 2026-12-11
- test: `tests/test_codex_smart_routing_v2.py::test_codex_session_routing_under_default_and_auto_versions[None-fresh]`
- kind: test bug
- PR: #2295

The shared selector fixture did not restore the new routed-effort environment variable, causing teardown leaks. It now isolates that variable.
