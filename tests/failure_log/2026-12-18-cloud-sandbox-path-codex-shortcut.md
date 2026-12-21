- date: 2026-12-18
- test: `tests/test_cloud.py::test_saved_codex_shortcut_reopens_and_keeps_its_claim`
- kind: test bug
- PR: #2491

The fake Linux Sandbox probe used the test host's Python path. On Windows that path was not a
valid Sandbox executable, so the fixture now reports a fixed POSIX Sandbox path.
