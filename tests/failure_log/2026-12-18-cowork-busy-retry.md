- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

A busy late Cowork initialization marked itself complete without a body write. The stacked recipe now retries on a later environment update.
