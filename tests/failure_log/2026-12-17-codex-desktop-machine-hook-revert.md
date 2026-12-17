- date: 2026-12-17
- test: `tests/test_published_agent_config.py::TestGlobalCli::test_shared_configure_installs_policy_trusted_desktop_hook`
- kind: test bug
- PR: #2231

The unit-test marker is in a temporary directory, outside the production
trusted location. Without reading the fixture's marker on the second configure
and revert, the test treated the machine as a fresh install. Both operations
now read the marker the first configure actually wrote.
