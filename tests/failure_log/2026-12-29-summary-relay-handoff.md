- date: 2026-12-29
- test: `tests/test_agents_init.py::test_agent_dispatch_isolates_injected_summary_setting`
- kind: caught regression
- PR: #2784

Relayed launches inherited their parent session's UG-owned flag. Direct agent dispatch now clears it for Codex and retains Claude's own launch setting.
