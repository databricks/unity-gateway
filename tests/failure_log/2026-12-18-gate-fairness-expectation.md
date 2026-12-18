- date: 2026-12-18
- test: `tests/native_claude/test_mod.py::test_recipe_mod_validation_and_merge`
- kind: change detector
- PR: #2554

The compatible-body test expected later routed writers to pass a queued conflict. It now checks FIFO admission while preserving the marker-only case.
