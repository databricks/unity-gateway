- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

A concurrent legacy step saw an updated body before UG recorded ownership. Ownership now covers both the prior and pending body until the write completes; failed writes leave the previous body owned.
