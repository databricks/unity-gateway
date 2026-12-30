- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_spawn_hook_drops_a_late_pick`
- kind: test bug
- PR: #2468

The fixture provided a controls path without creating the file. Codex correctly
stopped on its strict controls read before reaching the targeted stage.
The fixture now provides the same empty JSON object as a new session.
