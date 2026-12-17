- date: 2026-12-17
- test: `tests/test_cloud.py::test_probe_only_resumes_after_confirmed_exit`
- kind: caught regression
- PR: #2486

The live probe treated a missing tmux command or a permission error as an ended agent.
Only confirmed server absence now enables transcript resume.
