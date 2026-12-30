- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: test bug
- PR: #2470

The test expected degraded output after the last holder had finished. It now distinguishes a drained gate from a stalled writer.
