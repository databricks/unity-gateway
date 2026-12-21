- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

A user mod could rewrite a model to a native alias; the recipe mod now resolves the configured native default first.
