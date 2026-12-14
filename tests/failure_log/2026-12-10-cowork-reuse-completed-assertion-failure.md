- date: 2026-12-10
- test: `tests/test_macos_cowork_harness.py::test_job_reuses_one_desktop_across_independently_reported_checks`
- kind: caught regression
- PR: #2274

A completed Cowork task that failed its assertion shut down Desktop, preventing later
independent checks from reusing the healthy VM. Preserve the assertion failure while retaining
the session only when native task and subagent work are complete and VM readiness passes.
Incomplete, corrupt, dead or unhealthy sessions are cleared and stopped so a later check can
launch a replacement. Routing follow-ups keep the session busy until their commands finish.
