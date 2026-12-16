- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_cli_router_uses_workspace_services_with_desktop_catalog`
- kind: test bug
- PR: #2231

An accidental edit inserted assertions from a separate test. Removed the misplaced assertions.
