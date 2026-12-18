- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

Repeated settings reads delayed steps in one turn. The bounded snapshot is now shared for that turn and refreshed for the next.
