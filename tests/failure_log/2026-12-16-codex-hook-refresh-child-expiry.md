- date: 2026-12-16
- test: `tests/test_cli.py::TestSubcommandRouting::test_codex_subagent_hook_refreshes_near_expiry_oauth_token`
- kind: change detector
- PR: #2468

The spawn routing budget moved the codex subagent hook's token refresh from the in-process
custom OAuth client to the budgeted refresh child. The test patched
`custom_oauth.get_databricks_token`, which the child bypasses, so the hook failed open and
printed no JSON. The test stubs `prompt_route._refresh_token_child` and checks the returned
token reaches the route; `tests/test_workspace_selection.py` covers the child's
launch-workspace selection.
