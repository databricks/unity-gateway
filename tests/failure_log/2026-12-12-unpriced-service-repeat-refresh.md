- date: 2026-12-12
- test: `tests/test_codex_savings.py::test_orchestrated_app_server_does_not_refetch_unpriced_service`
- kind: caught regression
- PR: #2332

A successful rates response without USD prices left the service absent from the workspace cache. Each later app-server launch fetched it again and could block on that request. The cache now remembers the unpriced result until it expires.
