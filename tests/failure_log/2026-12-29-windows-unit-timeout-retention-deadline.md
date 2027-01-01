- date: 2026-12-29
- test: `tests/test_integration_contract.py::test_unit_shards_retain_failure_and_timeout_diagnostics`
- kind: pending investigation
- PR: #2683

Windows shard 23 in run 52444440771 started the job at 03:53:58 UTC and pytest
at 03:54:10, leaving forty-eight seconds between its nine-minute step deadline
and ten-minute job ceiling. Terminal metadata still showed the test step active
and upload pending; the job completed at 04:08:58, exactly five minutes after the
job ceiling. Setup consumed twelve seconds, so it did not exhaust the reserve.
The workflow at the run's reported head matched the checkout. Logs were not
available, so signal delivery versus stalled cancellation cleanup is unresolved.

Run pytest as a child with an internal deadline eight minutes after the job's
first step. Charge setup against that deadline, terminate the owned process tree
with bounded waits, and return failure status 124 on timeout. Preserve pytest's
normal status, output, selected files, sixty-second stack dump, coverage gates,
the nine-minute step fallback and ten-minute job ceiling. The existing always
upload has a one-minute bound. Component tests exercise successful and failed
child exits, setup exhaustion and termination of a real hanging child/descendant.
This repairs the opportunity to retain lifecycle evidence; the actual blocked
Windows test and the runner's cancellation failure remain unproven until CI
captures them. No retry, skip or timeout increase was added.
