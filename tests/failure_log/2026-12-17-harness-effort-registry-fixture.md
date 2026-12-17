- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_app_server_launch_writes_the_first_prompt_route_command_for_its_launcher`
- kind: test bug
- PR: #2475

The harness split does not yet retire the effort registry key. Keep its explicit zero in the expected launcher environment until the registry removal ships; the command and environment contract remain fully asserted.
