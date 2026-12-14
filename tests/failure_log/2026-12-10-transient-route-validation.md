- date: 2026-12-10
- test: `tests/test_route_validation.py::test_validation_failure_policy`
- kind: caught regression
- PR: #2275

Loopback HTTP 429 and 500 responses disabled routing for the session. The shared verdict now
leaves routing enabled for HTTP 429 and 500–599 while preserving error metrics. Toggle checks
cover the same policy and the upper 5xx boundary. HTTP 408 with timeout text retains its HTTP error
classification instead of becoming a local timeout diagnostic.
