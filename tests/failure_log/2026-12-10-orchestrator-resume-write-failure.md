- date: 2026-12-10
- test: `tests/test_skills.py::test_orchestrator_resume_write_failure_never_suppresses_the_workflow`
- kind: caught regression
- PR: #2298

Writing the resume epoch raised an uncaught PermissionError for read-only session controls.
It could also leave an old acknowledged epoch after ENOSPC. Failed publication now invalidates
the old marker; a marker that cannot be removed is emptied when possible, and epoch reads
require write access so read-only retained state cannot acknowledge delivery. Missing epochs
are initialized once, while ongoing publication failures keep prompts conservative.

The regressions inject both write exceptions and exercise ENOSPC with an old epoch, including
real read-only file/directory permissions. Normal sessions still send one full copy followed
by reminders. The comparison helper strips only UG's ID and epoch metadata, preserving the
existing assertions on the instruction body. The unreadable-state fixture replaces the
newly initialized epoch file with its intended directory fault before checking output.
