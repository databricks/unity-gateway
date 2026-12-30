- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

The gate could wait indefinitely or release a mismatched body. It now warns and uses main's unclassified writer when coordination degrades.
