- date: 2026-12-18
- test: `tests/test_cloud.py::test_terminal_launch_never_runs_when_project_setup_fails`
- kind: caught regression
- PR: #2491

A terminal fallback swallowed a failed project `mkdir` or `cd` and launched from the wrong directory.
The best-effort terminal record is now grouped so it cannot suppress project setup failures.
