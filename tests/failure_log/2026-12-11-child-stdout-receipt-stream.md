- date: 2026-12-11
- test: `tests/test_cli.py::TestChildStdoutLaunch::test_other_launches_keep_status_on_stdout`
- kind: caught regression
- PR: #2346

The new local coding agent config receipt wrote to stderr directly, so launches that keep stdout for
the status stream printed status on stderr. The receipt now uses the status console, which the
existing redirect already moves to stderr when an agent owns stdout. The fix is in `src/ucode/ui`.
