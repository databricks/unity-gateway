- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2554

A later contention timer rearmed a consumed degradation notice before the gate drained; it now keeps the consumed state.
