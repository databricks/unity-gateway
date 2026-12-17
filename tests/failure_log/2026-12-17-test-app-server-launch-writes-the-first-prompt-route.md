- date: 2026-12-17
- test: `tests/test_codex_smart_routing_v2.py::TestLaunchCodex::test_app_server_launch_writes_the_first_prompt_route_command_for_its_launcher`
- kind: change detector
- PR: #2517

The expected launcher environment carried the effort registry key's explicit
`0` that the harness split kept until the registry removal shipped. The
launcher no longer receives the retired key, so the row is gone; the command
and environment contract remains fully asserted.
