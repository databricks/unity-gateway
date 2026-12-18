- date: 2026-12-18
- test: `tests/test_agent_claude.py::TestClaudeLaunch::test_gateway_discovery_enabled_for_relayed_provider`
- kind: change detector
- PR: #PR_NUMBER

The relayed launch now passes `server_side_web_search` to `_launch_relayed`. The test's stub
accepted only the three positional arguments, so it raised `TypeError` before checking model
discovery. The stub now accepts keyword arguments; the recorded call is unchanged.
