- date: 2026-12-17
- test: `tests/test_cloud.py::test_bookmark_hooks_are_scoped_to_a_persistent_cloud_terminal`
- kind: test bug
- PR: #2491

A separate hook variable leaked past fixture teardown and into a later test. The launcher
now marks the original environment variable as consumed without adding another variable.
