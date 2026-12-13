- date: 2026-12-13
- test: `tests/test_mcp_proxy_shared.py::test_startup_sampler_retains_transient_descendant_connection[False]`
- kind: test bug
- PR: #2378

The diagnostic inspected the first connected client even when another client's backend
matched the warm-up. Select the client associated with the observed matching backend.
