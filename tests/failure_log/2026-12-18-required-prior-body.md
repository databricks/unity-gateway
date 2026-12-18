- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2563

Omitting the previous body let recipe provenance record a missing caller value. Callers must now supply the previous body and parsed fields.
