- date: 2026-12-29
- test: `tests/test_integration_contract.py::test_unit_shards_retain_failure_and_timeout_diagnostics`
- kind: test bug
- PR: #2683

Windows unit shard 23 in run 51613556776 exceeded the ten-minute job limit.
The job never reached its always-upload step: the run has 63 Windows shard
artifacts, with only shard 23 absent, and its job-log endpoint returns 404.
No active-test lifecycle record or stack is available to identify the hang.

The shared unit test step now has a nine-minute timeout inside the unchanged
ten-minute job ceiling. Observed setup took fifteen seconds, leaving about
forty-five seconds for the existing artifact upload after a step timeout.
Timeout still fails, and the sixty-second faulthandler dump, test selection,
assertions and coverage proof are unchanged. Upload remains subject to runner
availability; this retention repair does not fix or establish the timeout cause.

The existing contract failed before the change and now verifies the shorter
step deadline, job ceilings, upload order and absence of success fallbacks.
