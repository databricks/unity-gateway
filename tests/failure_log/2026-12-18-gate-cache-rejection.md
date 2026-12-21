- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2554

A rejected settings-read promise remained cached for the turn; rejected and synchronously thrown reads can now be retried.
