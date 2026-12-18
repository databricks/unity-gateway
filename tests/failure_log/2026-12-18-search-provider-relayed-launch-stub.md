- date: 2026-12-18
- test: `tests/test_claude_search_provider.py::test_launch_paths_receive_external_override[relayed]`
- kind: change detector
- PR: #PR_NUMBER

The relayed launch now passes `server_side_web_search` to `_launch_relayed`. The test's stub
accepted only the three positional arguments, so it raised `TypeError` before checking the
search override. The stub now accepts keyword arguments, like the other `_launch_relayed` stubs.
