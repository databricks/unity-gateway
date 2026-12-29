- date: 2026-12-29
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_nested_codex_clears_ug_owned_summary_flag_before_launch`
- kind: caught regression
- PR: #2784

A routed Codex launch inherited its parent Claude session's UG-owned flag. The preset boundary now restores the user's prior setting before its launch.
