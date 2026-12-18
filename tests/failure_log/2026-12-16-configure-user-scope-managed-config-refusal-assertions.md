- date: 2026-12-16
- test: `tests/test_agents_init.py::TestConfigureToolUserScope::test_managed_config_blocks_user_scope`
- kind: change detector
- PR: #2455

Pinned the exact `ug configure --user` refusal wording and exit for a workspace that
publishes a managed config. `--user` now applies that config best effort to user
settings (skipping machine-wide-only keys with a warning), so the assertions moved to
the warning. The same change updated the coupled refusal expectations in
`tests/test_cli.py::TestConfigureScopeFlags` (single-agent and agents-list cases and
`test_managed_selection_without_enabled_agents_across_scopes[--user]`); the
managed-files refusal cases there kept their exit-1 assertions, since that refusal is
unchanged.
