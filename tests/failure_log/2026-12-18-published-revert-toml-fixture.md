- date: 2026-12-18
- test: `tests/test_published_agent_config.py::TestAfterPublishedAgentConfig::test_root_revert_removes_everything_then_runs_the_ordinary_restores`
- kind: test bug
- PR: #2495

The fixture wrote JSON `{}` into TOML requirements. Revert now reads requirements to
preserve external hook policy, exposing the invalid input. Use valid empty TOML in both
Linux and Windows revert fixtures; retain their existing removal assertions.
