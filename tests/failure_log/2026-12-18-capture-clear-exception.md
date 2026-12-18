- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2563

One throwing release callback stopped pending-capture cleanup. Remaining holders are now released before the first error is rethrown.
