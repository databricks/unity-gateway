- date: 2026-12-16
- test: `tests/test_background_service.py::test_background_port_without_a_managed_claude_pin`
- kind: caught regression
- PR: #2420

The background service rejected port 24863 on machines without a managed Claude
relay. The test exercises both port environment variables, reuse of the saved
port, and restoring a listener to that port.
