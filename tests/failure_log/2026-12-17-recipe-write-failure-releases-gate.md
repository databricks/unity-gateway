- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: test bug
- PR: #2470

A failed write skips its hook; the test checks the original body and that the next request does not wait on a leaked gate.
