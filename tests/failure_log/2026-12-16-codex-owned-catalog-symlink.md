- date: 2026-12-16
- test: `tests/test_cli.py::TestExternalCodexConfigCatalog::test_unsafe_or_owned_catalog_falls_back[desktop-symlink]`
- kind: caught regression
- PR: #2437

A symlinked UG catalog directory caused the Desktop relay catalog to be classified as external. Compare the resolved destination against the resolved UG output path.
