- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::test_interposer_audits_native_spawn_without_delaying_tui`
- kind: caught regression
- PR: #2288

Codex native v2 activity carried the routing call ID, child thread ID and child model, but the audit did not consume it. The websocket regression failed with routing enabled. The interposer now records that native identity off the forwarding path and drains pending audit writes at shutdown. Disabled or unreadable controls do not write an audit.
