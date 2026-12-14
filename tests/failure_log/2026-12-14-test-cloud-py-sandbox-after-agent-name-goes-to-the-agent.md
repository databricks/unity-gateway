- date: 2026-12-14
- test: `tests/test_cloud.py::test_sandbox_after_agent_name_goes_to_the_agent`
- kind: change detector
- PR: #2400

The test reset the `_warned_deprecations` registry and asserted no deprecation text. Both pinned the removed deprecation helper. The test still checks that `--sandbox` after the agent name reaches the agent.
