- date: 2026-12-21
- test: `tests/test_cli.py::TestSubcommandRouting::test_codex_workspace_hook_approval_preserves_launch_selection`
- kind: caught regression
- PR: #2611

An Isaac-style recognized preset bypassed the managed-routing default, so an opted-in workspace
with validated published hooks still received launch-time hooks. The launch-policy regression
case failed before the fix. Hook approval now follows workspace opt-in and actual routing without
replacing the selected preset. Flag-only launches, external-command token refresh, disabled
routing, relay handling, and policy/runtime validation keep their existing boundaries.
