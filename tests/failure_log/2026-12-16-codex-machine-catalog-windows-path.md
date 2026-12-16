- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_generated_catalog_cli_routes_only_workspace_models[machine]`
- kind: test bug
- PR: #2231

The machine-catalog test looked up the Unix path in the Windows configuration plan. It now isolates ProgramData and reads the same platform-specific config path as the installer.
