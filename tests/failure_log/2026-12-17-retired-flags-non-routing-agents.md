- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_retired_flags_leave_tools_without_a_routing_preset_unchanged`
- kind: caught regression
- PR: #2475

The launch path also applies configuration for agents without a routing preset.
A retired flag in the shell triggered a lookup of a missing Copilot preset.
Only agents with a default preset now consume the migration or emit its notice.
