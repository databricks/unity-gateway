- date: 2026-12-16
- test: `tests/test_published_agent_config.py::TestRun::test_failure_partway_restores_every_file`
- kind: change detector
- PR: #2231

The test fixture supplies discovered models so the test reaches its intended write failure.
