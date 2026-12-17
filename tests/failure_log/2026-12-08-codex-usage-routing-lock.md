- date: 2026-12-08
- test: `tests/test_smart_router_feedback.py::test_native_usage_does_not_block_routing_changes`
- kind: caught regression
- PR: #2206

Review found that a usage report held the router mutation lock while waiting for the
accounting worker, delaying on/off commands for up to five seconds. Reporting now
executes outside that lock while retaining root/argument validation. The regression
holds a report pending until on/off completes, including the off feedback flow,
then checks that returning the report preserves the updated routing state.
Execution is pending host verification: this repair worker has no pytest installed.
