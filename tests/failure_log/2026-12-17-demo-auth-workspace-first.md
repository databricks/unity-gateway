- date: 2026-12-17
- test: `tests/test_smart_router_demo_auth_ui.py::test_interactive_workspace_confirmation_precedes_normal_signin`
- kind: caught regression
- PR: pending

Diagnostics authenticated only during model inventory and could not offer the normal sign-in flow. Workspace confirmation/auth now precedes content/model checks, with interactive-only normal sign-in and explicit skipped model checks in noninteractive failure cases.
