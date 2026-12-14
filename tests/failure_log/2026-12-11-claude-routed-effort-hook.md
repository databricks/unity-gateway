- date: 2026-12-11
- test: `tests/test_claude_smart_routing_v2.py::TestSubagentRouting::test_legacy_hook_records_routed_effort_without_changing_spawn`
- kind: caught regression
- PR: #2295

The legacy hook added routed effort to the spawn input even though Claude only records the decision. It now leaves the spawn unchanged.
