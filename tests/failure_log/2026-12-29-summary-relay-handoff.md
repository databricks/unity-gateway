- date: 2026-12-29
- test: `tests/test_launcher.py::test_relay_child_launch_respects_outer_summary_policy`
- kind: caught regression
- PR: #2784

Relayed launches inherited their parent session's UG-owned flag. Direct agent dispatch now clears it for Codex and retains Claude's own launch setting.
