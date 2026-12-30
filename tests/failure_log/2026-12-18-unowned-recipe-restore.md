- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2563

Restoring an unowned recipe body threw instead of leaving the caller body alone. It now leaves unowned bodies unchanged.
