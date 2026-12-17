- date: 2026-12-06
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_relayed_setup_fallback_reuses_listener_and_releases_port`
- kind: test bug
- PR: #2175

The routing fixture replaced the cache refresh, so the new persistence regression could not observe the cached models. This case restores the real refresh.
