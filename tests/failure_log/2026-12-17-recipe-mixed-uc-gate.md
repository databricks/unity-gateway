- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

Parallel UC children with different routing flags shared a gate key; the gate now distinguishes their recipes.
