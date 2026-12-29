- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_progress_summary_opt_in_is_launch_scoped`
- kind: test bug
- PR: #0000 (placeholder until the draft is opened)

The shared test harness assumed every revision registered a prompt hook. Routing-only revisions do not, so the harness now records the hook only when present.
