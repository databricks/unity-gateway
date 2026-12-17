- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestAfterPublishedAgentConfig::test_root_revert_removes_everything_then_runs_the_ordinary_restores`
- kind: change detector
- PR: #2231

The test stubbed `revert_desktop` with a no-argument lambda. Revert now passes the saved state so Codex Desktop's workspace opt-in can be cleared, which is part of the product change. The stub now accepts that state argument.
