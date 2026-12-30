- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

An empty extra-body string was parsed as JSON during child capture registration and prevented forwarding. The recipe hook now treats it as an empty object for capture matching.
