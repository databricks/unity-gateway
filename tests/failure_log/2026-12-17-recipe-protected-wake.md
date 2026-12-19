- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

After a protected holder drained, a waiter could spin or wait past the host cutoff while a writer was preparing. It now yields, then sends with a warning at the turn's deadline.
