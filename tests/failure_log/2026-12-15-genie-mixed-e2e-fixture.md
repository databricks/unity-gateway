- date: 2026-12-15
- test: `tests/test_e2e.py::TestGenieConfigureLaunch::test_configure_and_launch_with_workspace_mcp_and_skill`
- kind: test bug
- PR: #2414

The isolated workspace fixture accepted one positional argument, while mixed-agent configure also passes the selected agents. The fixture now accepts both.
