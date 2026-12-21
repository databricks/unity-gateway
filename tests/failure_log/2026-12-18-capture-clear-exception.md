- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2563

A throwing release could leave a stale holder and stop pending-capture cleanup. Holders are removed even on error, and teardown releases the rest and reports failure without blocking session end.
