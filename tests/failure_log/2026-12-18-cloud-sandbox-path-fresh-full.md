- date: 2026-12-18
- test: `tests/test_cloud.py::test_fresh_interactive_session_uses_created_sandbox_identity[False]`
- kind: test bug
- PR: #2491

The fake Linux Sandbox probe used the test host's Python path. On Windows that path was not a
valid Sandbox executable, so the fixture now reports a fixed POSIX Sandbox path.
