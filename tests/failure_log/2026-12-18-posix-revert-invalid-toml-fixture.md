- date: 2026-12-18
- test: `tests/test_published_agent_config.py::TestAfterPublishedAgentConfig::test_root_revert_removes_everything_then_runs_the_ordinary_restores`
- kind: test bug
- PR: #2231

The empty Codex requirements fixture contained JSON, not TOML. Use an empty
TOML document so revert can inspect hooks before removing the file.
