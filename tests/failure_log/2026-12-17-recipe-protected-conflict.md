- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`, `test_recipe_native_wire`
- kind: caught regression
- PR: #2470

The timeout could delete an uncaptured caller recipe. Pre-capture clients now keep main's ungated wire behavior; newer clients warn if isolation cannot finish.
