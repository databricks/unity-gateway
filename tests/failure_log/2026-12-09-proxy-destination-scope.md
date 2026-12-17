- date: 2026-12-09
- test: `tests/test_gateway_proxy_security.py::test_destination_guard_runs_before_credentials_even_without_request_validation`
- kind: caught regression
- PR: #2259

The destination check initially confined a root-based gateway-auth handler to the
workspace origin but did not independently enforce its allowed gateway routes.
Compose the configured base path with the handler's allowed prefixes before checking
the final destination, so a path outside those routes is rejected before credentials.
