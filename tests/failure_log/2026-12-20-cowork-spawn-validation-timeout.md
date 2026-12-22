- date: 2026-12-20
- test: `tests/test_cowork_routing.py::test_spawn_validation_timeout_is_not_retried`
- kind: test bug
- PR: #2586

The spawn's shared 0.2-second budget can expire before the loopback server records a validation request; the Windows failure did not identify which stage consumed that budget. The test now waits for the deadline worker to settle and checks for at most one received request and no validation retry, without requiring the first request to arrive before the hook returns.
