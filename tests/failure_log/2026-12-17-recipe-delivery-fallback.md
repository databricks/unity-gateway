- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`, `test_recipe_gate_delivers_a_conflicting_uc_child`
- kind: caught regression
- PR: #2470

The isolation deadline discarded steps. It now sends the current body and warns when isolation cannot finish.
