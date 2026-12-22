- date: 2026-12-21
- test: `tests/test_codex_managed_routing.py::test_app_server_uses_one_hook_source`
- kind: caught regression
- PR: #2611

Workspace-managed Codex launches selected a preapproved hook that discards the external
token command. Sessions that use the command now select launch-time hooks so they can refresh.
