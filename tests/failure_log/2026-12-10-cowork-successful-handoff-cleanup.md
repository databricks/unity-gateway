- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_job_reuses_one_desktop_across_independently_reported_checks[handoff-bootstrap-save]`
- kind: caught regression
- PR: #2274

A successful baseline response with a failed session handoff could be appended to the shared
Desktop list before shutdown and state clearing were confirmed. This left the successful result
unable to proceed safely to the next independent check. Skip sharing that app after a failed
handoff, preserve the outcome only after confirmed cleanup, and let the next check start a
replacement. Coverage includes task-backed and setup-only routing-bootstrap handoffs, plus
cleanup failures that must remain failures.
