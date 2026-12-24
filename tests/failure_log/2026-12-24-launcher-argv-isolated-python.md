- date: 2026-12-24
- test: `tests/test_cowork_routing.py::test_windows_hooks_use_bash_quoting`, `tests/test_cowork_routing.py::test_plugin_keeps_connector_hooks`, `tests/test_agent_cursor.py::TestGatewayCliVersionAndHelper::test_build_gateway_auth_argv_uses_sys_executable_and_state_cli_profile`
- kind: change detector
- PR: #2688

The Cowork hook and logs commands and Cursor's gateway auth helper now run `python -P -m ucode.cli`
so a project `types/` package cannot shadow the stdlib (report f1242b33; follows #2687). The three
tests that pin the exact argv expected it without `-P`; their expected argv now includes `-P`.
