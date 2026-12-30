- date: 2026-12-29
- test: `tests/test_claude_smart_routing_v2.py::TestV2Launch::test_nested_plain_claude_drops_parent_summary_flag`
- kind: caught regression
- PR: #2784

Plain and fallback Claude launches inherited the parent flag even under v1; non-routed handoffs now restore the user's prior setting.
