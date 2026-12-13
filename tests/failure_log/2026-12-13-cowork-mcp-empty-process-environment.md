- date: 2026-12-13
- test: `tests/test_cowork_connector_trace.py::test_identity_diagnostics_rejects_empty_process_environment`
- kind: test bug
- PR: #2378

An empty process environment was reported as available. Treat an empty or unreadable
snapshot as unavailable rather than attributing differences to the connector.
