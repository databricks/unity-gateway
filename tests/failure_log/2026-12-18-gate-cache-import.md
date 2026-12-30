- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

The settings cache was referenced without its module import, preventing the recipe hooks from loading. The hook imports the cache alongside the gate.
