- date: 2026-12-17
- test: `tests/test_smart_router.py::test_explorer_root_fallback_is_not_declined`
- kind: test bug
- PR: #2466

An empty price map preserves the entire menu. The fixture now prices both models
so the hook filters out the costly candidate and exercises the root fallback.
