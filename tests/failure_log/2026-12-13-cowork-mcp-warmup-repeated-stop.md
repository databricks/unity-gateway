- date: 2026-12-13
- test: `tests/test_cowork_connector_trace.py::test_warm_shared_backend_waits_for_cleanup_after_repeated_stop`
- kind: test bug
- PR: #2378

A second stop signal interrupted the warm-up parent's wait for checker cleanup. Defer
the repeated stop until the checker is reaped, then propagate cancellation.
