- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::test_interposer_audits_native_spawn_without_delaying_tui`
- kind: caught regression
- PR: #2288

The native app-server sends the same subagent activity in item/started and item/completed. Recording both produced duplicate audit rows. The websocket regression now sends the pair and requires one identified row. The interposer records the completed copy while preserving forwarding, controls and shutdown draining.
