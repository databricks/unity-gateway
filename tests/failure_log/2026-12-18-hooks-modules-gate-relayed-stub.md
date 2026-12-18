- date: 2026-12-18
- test: `tests/test_agent_claude.py::TestEnsureHooksModulesGate::test_launch_enables_gate`
- kind: change detector
- PR: #PR_NUMBER

The relayed launch now passes `server_side_web_search` to `_launch_relayed`. The test's stub
took only positional arguments, so it raised `TypeError` before checking the hooks-modules gate.
The stub now accepts keyword arguments.
