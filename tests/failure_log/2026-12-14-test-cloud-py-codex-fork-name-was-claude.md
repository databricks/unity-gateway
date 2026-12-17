- date: 2026-12-14
- test: `tests/test_cloud.py::test_claude_fork_does_not_overwrite_saved_resume_pointer`
- kind: test bug
- PR: #2400

Renamed from test_codex_fork_does_not_overwrite_saved_resume_pointer: the test launches claude with --resume and --fork-session, so the codex name was wrong. No product change and no failure.
