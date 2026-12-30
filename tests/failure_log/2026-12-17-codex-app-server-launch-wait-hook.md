- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_app_server_launch_runs_the_given_command_with_routing_settings`
- kind: change detector
- PR: #0000

The test unpacked exactly one PreToolUse hook group. The launch now registers a separate `^(?:multi_agent_v\\d+__)?wait_agent$` group that clamps oversized waits, next to the unchanged `Agent|.*spawn_agent$` routing group, so the test unpacks both groups and asserts both commands.
