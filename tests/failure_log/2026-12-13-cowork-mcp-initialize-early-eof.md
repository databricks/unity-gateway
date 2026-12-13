- date: 2026-12-13
- test: `tests/test_mcp_proxy_shared.py::test_connector_checker_initializes_real_proxy_and_reuses_backend`
- kind: test bug
- PR: #0

PR number is pending. The diagnostic checker closed connector stdin immediately after
sending initialize, allowing the relay to exit before its reply. The real proxy regression
failed with `initialized: false`; keeping stdin open through the bounded reply fixes the
checker. Native Desktop reuse remains to be verified in macOS CI.
