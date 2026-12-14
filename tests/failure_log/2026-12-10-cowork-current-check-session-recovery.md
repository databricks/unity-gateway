- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_job_reuses_one_desktop_across_independently_reported_checks`
- kind: caught regression
- PR: #2274

A dead or corrupt saved Desktop state failed the next check before its task could run.
Discard and stop invalid saved state before task start, then run that independent check once
after fresh readiness succeeds. Preserve the saved-state error in its evidence.
