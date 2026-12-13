- date: 2026-12-13
- test: `tests/test_mcp_proxy_shared.py::test_startup_sampler_retains_transient_descendant_connection`
- kind: test bug
- PR: #2378

The reuse check sampled only at the later MCP step, after an early Desktop connector
could close and the warmed backend could expire. Sample the current launch in the
background and preserve an observed match for the shared session.
