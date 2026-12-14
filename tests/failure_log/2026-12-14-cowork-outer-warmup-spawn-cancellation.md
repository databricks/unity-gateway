- date: 2026-12-14
- test: `tests/test_cowork_connector_trace.py::test_warm_shared_backend_stop_during_spawn_reaps_checker_and_connector`
- kind: test bug
- PR: #2378

On `2d42ac70`, SIGTERM delivered after the outer checker process started but before its
handle reached `warm_shared_backend` propagated without cleanup. The real-process regression
failed with `checker survived cancellation during spawn`; its connector was already running.
Existing spawn-cancellation tests covered only the inner checker and login-shell helpers.

Defer stop signals during the outer spawn and include the deferral exit in the cleanup scope.
The child handle is assigned before cancellation is replayed, allowing the existing terminate,
eight-second wait and three-second kill/reap path to clean up. The 150-second communication
budget is unchanged. SIGTERM, SIGINT and SIGALRM cases require the checker to be reaped and
the real connector to finish cleanup and exit before cancellation returns, with no warm-up
artifact recorded. The test's own finalizer also cleans up a failing reproduction.
