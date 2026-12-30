- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: test bug
- PR: #2470

The compatible-body fixture left the Opus default unset, so native alias resolution correctly selected legacy. It now supplies a UC default.
