- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2554

Compatible holders could both claim the same unconsumed degradation notice; the next holder now waits until the first resolves its claim.
