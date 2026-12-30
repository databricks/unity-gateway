- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

Claude 2.1.290 rejected passing the engine interface into an imported classifier, preventing the mod from loading. The classifier now receives plain values.
