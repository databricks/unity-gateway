- date: 2026-12-15
- test: `tests/test_desktop_mdm.py::test_repeated_global_mdm_command_refreshes_policy_without_changing_user_profile`
- kind: test bug
- PR: #2424

The new CLI regression initially supplied an OS name string where Unity Gateway compares its
`OS` enum, then assumed a policy key set and MCP server order that the renderer does not promise.
The test now uses the enum and asserts only the stable managed values.
