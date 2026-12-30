- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: test bug
- PR: #2470

The empty-body regression installed its mock turn hook after the first engine call, which the native test harness rejects. The hook is now registered before dispatch.
