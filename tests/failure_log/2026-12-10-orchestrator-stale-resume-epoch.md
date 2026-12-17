- date: 2026-12-10
- test: `tests/test_skills.py::test_orchestrator_failed_resume_never_trusts_a_previous_epoch`
- kind: caught regression
- PR: #2298

An ENOSPC failure during resume left the previous epoch readable, so a delivery on the
abandoned branch still produced a reminder. Failed publication now removes or empties
the old marker. Unwritable retained state is not trusted, and missing-state publication
failures produce full context instead of recognizing the old acknowledgement. The test
covers both removable state and a real read-only marker inside a read-only directory.
