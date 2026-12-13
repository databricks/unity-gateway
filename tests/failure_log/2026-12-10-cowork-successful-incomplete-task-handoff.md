- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_job_reuses_one_desktop_across_independently_reported_checks[unfinished]`
- kind: caught regression
- PR: #2274

A functional task could pass its assertions while native evidence still showed active work,
then hand its Desktop session to the next independent check. Require the existing idle evidence
before saving successful task sessions. Keep the functional result, stop and clear an unfinished
session, and let the next check launch a replacement without replaying the task.
