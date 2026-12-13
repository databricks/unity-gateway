- date: 2026-12-13
- test: `tests/test_cowork_connector_trace.py::test_connector_checker_reaps_child_if_stopped_during_cleanup`
- kind: test bug
- PR: #2378

SIGTERM during checker cleanup escaped the wait and left the connector running. Defer
the stop until the bounded terminate, kill, and reap sequence finishes.
