- date: 2026-12-03
- test: `tests/test_published_agent_config.py::TestOrdinaryCodexNativeConfig::test_launch_warns_when_requirements_locks_different_workspace`
- kind: test bug
- PR: #2003

Rich wrapped the stderr warning at 80 columns on CI runners (`ug \nconfigure --agents codex`),
splitting the asserted substring across lines. Normalized whitespace before checking stderr.
