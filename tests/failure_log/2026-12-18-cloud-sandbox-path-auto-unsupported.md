- date: 2026-12-18
- test: `tests/test_cloud.py::test_auto_matches_remote_ug_only_when_saved_session_support_is_missing[False]`
- kind: test bug
- PR: #2491

The fake Linux Sandbox probe used the test host's Python path. On Windows that path was not a
valid Sandbox executable, so the fixture now reports a fixed POSIX Sandbox path.
