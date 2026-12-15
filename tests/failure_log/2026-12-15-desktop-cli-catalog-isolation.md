- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_configure_preserves_foreign_reference_and_cli_launch_preserves_desktop_catalog`
- kind: caught regression
- PR: #2231

Desktop collaboration metadata aliased the CLI/admin catalog. Deep-copy the Desktop catalog and remove the sticky CLI-flag workaround. Replace duplicated assertions with the CLI's preserved native capability requirement and assert no false custom-catalog warning on launch.
