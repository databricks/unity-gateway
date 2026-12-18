- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

A UC step could replace a caller recipe and a later legacy step then discarded it. The provenance helper now restores the original value while preserving pending-write safety.
