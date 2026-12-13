- date: 2026-12-13
- test: `tests/test_cowork_connector_trace.py::test_stop_during_spawn_reaps_started_process`
- kind: test bug
- PR: #2378

A stop delivered after process creation but before the caller received the child
left the shell or connector running. Defer stop signals during process creation
and ensure the outer cleanup owns the child before cancellation is re-raised.
