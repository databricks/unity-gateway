- date: 2026-12-17
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: test bug
- PR: #2470

The parallel route test raced request startup; it now waits for the handler to capture the body before competing.
