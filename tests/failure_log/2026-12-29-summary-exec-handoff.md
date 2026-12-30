- date: 2026-12-29
- test: `tests/test_agents_init.py::test_agent_dispatch_isolates_injected_summary_setting`
- kind: caught regression
- PR: #2784

A normal Codex handoff inherited the parent Claude session's UG-owned flag. Direct agent dispatch now clears marked values before the handoff, preserving user exports.
