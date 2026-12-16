- date: 2026-12-16
- test: `tests/test_codex_desktop_routing.py::test_cli_refresh_preserves_desktop_scope_and_foreign_references`
- kind: change detector
- PR: #2231

The test expected the bundled menu after refresh. It now checks bundled-only models are excluded.
