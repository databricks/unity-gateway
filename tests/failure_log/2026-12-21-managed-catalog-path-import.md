# Managed Codex catalog test import after merging main

- test: `ruff check tests/integration/test_ug_configure_managed.py`
- classification: test bug

The managed catalog test referenced `Path` without importing it after the merge. Restore the import so the test can inspect the catalog.
