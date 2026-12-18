- date: 2026-12-17
- test: `tests/test_smart_router_demo.py::test_child_environment_is_clean_and_does_not_mutate_parent`
- kind: test bug
- PR: #2516

The Windows shard split the interpreter path at the drive colon. Use the platform path separator.
