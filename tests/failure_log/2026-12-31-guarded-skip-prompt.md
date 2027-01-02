- date: 2026-12-31
- test: `tests/test_claude_smart_routing_v2.py::test_silent_hook_records_a_denial_row_only_for_a_guarded_spawn`
- kind: caught regression
- PR: #2775

The no-host, routing-off and no-token exits recorded a plaintext preview of the task.
Pass an empty task to the decision logger and keep the denial reason and tool-use ID.
