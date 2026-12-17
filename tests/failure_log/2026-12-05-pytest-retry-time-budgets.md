- date: 2026-12-05
- test: `tests/test_ci_time_budgets.py::test_retry_budget_covers_recovered_runs_and_rejects_overruns`
- kind: test bug
- PR: #2154

After #2067 enabled one retry across pytest suites, recovered tests could still fail
the time-budget step because JUnit suite durations include both attempts. For example,
[managed OpenCode](https://github.com/databricks/unity-gateway/actions/runs/47377002559/job/145194905260)
passed after a retry but took 215.952 seconds against a 120-second run limit.
Record actual retry attempts in JUnit and double run and total limits only for jobs
with that evidence. Keep the original configured budgets, setup limits and job timeouts.
Replay six recovered CI durations with and without retry evidence, check the new
managed OpenCode boundary, and verify real retry reporting in serial pytest and xdist.
The checker still rejects excessive test work. This does not fix the underlying flakes.
