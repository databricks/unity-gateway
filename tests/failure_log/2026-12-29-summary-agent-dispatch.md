- date: 2026-12-29
- test: `tests/test_agents_init.py::test_agent_dispatch_isolates_injected_summary_setting`
- kind: caught regression
- PR: #2784

Direct non-Claude agent dispatch inherited UG's Claude-only summary flag and marker. Dispatch now isolates marked values while retaining Claude's launch environment.
