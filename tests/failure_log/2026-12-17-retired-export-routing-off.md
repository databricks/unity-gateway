- date: 2026-12-17
- test: `tests/test_claude_smart_routing_v2.py::test_routing_off_preserves_retired_flag_exports`
- kind: change detector
- PR: #2475

Retired flags are no longer managed control keys. Routing-off clears the registered controls but leaves those inherited exports alone. The replacement assertion verifies routing and orchestration are off despite the stale export, and that restoring the launch round-trips the input.
