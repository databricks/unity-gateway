- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2554

Clearing pending capture records left gate leases held; clear now releases every holder before discarding them.
