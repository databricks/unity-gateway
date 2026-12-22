- date: 2026-12-22
- test: `tests/test_cli.py::TestSubcommandRouting::test_codex_workspace_hook_approval_preserves_launch_selection`
- kind: test bug
- PR: #2632

The note assertion assumed every unmanaged hook case was routed. An ineligible preset has no
hook-review note either; the expectation now accounts for launch eligibility.
