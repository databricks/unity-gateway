- date: 2026-12-06
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_relayed_setup_fallback_reuses_listener_and_releases_port`
- kind: caught regression
- PR: #2175

Relay port reassignment attempted to serialize the launch's transient catalog. Keep it out of state until port persistence completes.
