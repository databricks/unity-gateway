- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestRun::test_a_new_workspace_rebuilds_every_agent`
- kind: change detector
- PR: #2231

The test fixture now supplies the workspace inventory used when rebuilding the machine catalog.
