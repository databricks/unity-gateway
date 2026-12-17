- date: 2026-12-17
- test: `tests/test_smart_router_demo_review.py::test_whole_tree_terminal_usage_catches_missing_stream_data`
- kind: caught regression
- PR: pending

A partial child stream could appear complete after its first message. Terminal per-model modelUsage is now authoritative for root plus subagents; stream input/cache discrepancies and missing results suppress cost deltas. Final output replaces documented assistant placeholders.
