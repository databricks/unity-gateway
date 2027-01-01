- date: 2026-12-31
- test: `tests/test_integration_contract.py::test_unit_test_times_accepts_a_complete_shard_run[True]`
- kind: change detector
- PR: #2859

The test expected a retried slow test to weigh the sum of its attempts. Summing doubles a flaky test's weight, so the audit now keeps the last attempt's time. The test now gives the failed first attempt a different time and checks that the last attempt's time is recorded.
