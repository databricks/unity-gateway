- date: 2026-12-19
- test: `tests/test_cloud.py::test_ssh_discovery_failure_preserves_previous_shortcut`
- kind: caught regression
- PR: pending

Direct calls to the cloud launcher can omit Click metadata. Reading the default prompt
marker unconditionally raised AttributeError before launch. Missing metadata now keeps
the explicitly selected agent.
