- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

An expired deadline, changing body or failed notice could disrupt a step. Each now leaves unrelated requests able to proceed.
