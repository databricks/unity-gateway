- date: 2026-12-15
- test: `tests/test_cli.py::TestForceAgentConfigCli::test_bare_ug_flag_sets_and_resets_force_agent_config`
- kind: caught regression
- PR: #2414

A Genie PAT check was placed in the root callback instead of configure. Moving it into configure restores the original launch path and rejects invalid setup before writes.
