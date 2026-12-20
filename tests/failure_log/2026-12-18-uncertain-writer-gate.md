- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: change detector
- PR: #2470

The test expected unreadable routes to bypass the gate; it now expects conflicting writes to wait.
