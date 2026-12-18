- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2554

Same-body arrivals could overtake a queued conflicting writer while preparation remained active. Queued writers now retain their admission order.
