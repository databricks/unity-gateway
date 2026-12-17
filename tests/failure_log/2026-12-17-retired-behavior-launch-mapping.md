- date: 2026-12-17
- test: `tests/test_smart_routing_config.py::test_legacy_behavior_flags_map_only_a_no_selector_launch`
- kind: caught regression
- PR: #2475

Retiring behavior flags must not activate routing for a shell that never enabled it. The launch migration requires an existing V2 or subagent-routing opt-in, preserves explicit routing controls, and records the capable revision for hooks. The matrix covers both agents, routing off, orchestration alone, known and unknown selectors, and exported on/off values.
