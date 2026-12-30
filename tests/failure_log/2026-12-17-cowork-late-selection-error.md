- date: 2026-12-17
- test: `tests/test_cowork_routing.py::test_cowork_reports_the_timeout_for_an_error_that_lands_after_the_deadline`
- kind: caught regression
- PR: #2468

A late worker error could replace timeout reporting. When no route survives its deadline, classify the result as timed out independently of the worker-written error.
