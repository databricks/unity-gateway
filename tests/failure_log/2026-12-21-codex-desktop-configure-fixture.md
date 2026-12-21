- date: 2026-12-21
- test: `tests/test_codex_desktop_routing.py::test_configure_applies_workspace_policy_without_persisting_user_opt_in`
- kind: test bug
- PR: pending

The fixture skipped workspace configuration resolution and the explicit configure write context.
Apply the same policy overlay as configure and redirect privileged writes to the temporary home.
