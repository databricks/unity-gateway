- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: caught regression
- PR: #2470

A failed settings read was cached and omitted custom-route attribution. Failed reads are retried, and the known route proceeds ungated.
