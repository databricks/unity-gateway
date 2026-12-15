- date: 2026-12-15
- test: `tests/test_codex_desktop_routing.py::test_cli_refresh_preserves_desktop_scope_and_foreign_references[True]`
- kind: test bug
- PR: #2231

The new assertion omitted an existing native alias in the restricted catalog. Compare the catalog before and after refresh and require that the new unrestricted model is absent. An unchanged restricted catalog does not require another approval call.
