- date: 2026-12-11
- test: `tests/test_cli.py::TestSubcommandRouting::test_antigravity_commands_consume_workspace_option`
- kind: caught regression
- PR: #2337

Both `ug antigravity --workspace URL` and `ug agy --workspace URL` forwarded the workspace
option to the agent instead of selecting the Databricks workspace, including the equals form.
All four regression cases failed on the original code. The commands now use the shared
workspace option and launch-state path; arguments after `--` remain agent-owned.
