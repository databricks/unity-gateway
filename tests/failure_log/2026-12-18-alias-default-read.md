- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

An exception reading a native family default escaped route classification and prevented the recipe hook from preparing the step. The unreadable route now uses unclassified behavior.
