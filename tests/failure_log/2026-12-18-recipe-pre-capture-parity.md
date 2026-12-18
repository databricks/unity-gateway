- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

The new gate serialized clients without a capture event. They now keep main's ungated wire behavior.
