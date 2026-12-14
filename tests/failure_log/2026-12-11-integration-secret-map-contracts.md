- date: 2026-12-11
- test: `tests/test_ci_time_budgets.py::test_budget_steps_do_not_inherit_job_level_secrets`
- kind: change detector
- PR: #2341

Explicit reusable-workflow secret maps were parsed as job environment variables.
The check now skips reusable-workflow calls, which have no local budget steps.
Runner jobs retain the existing environment-scrubbing assertions.
