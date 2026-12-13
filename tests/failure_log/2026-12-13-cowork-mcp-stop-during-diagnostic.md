- date: 2026-12-13
- test: `tests/test_mcp_proxy_shared.py::test_startup_sampler_retains_transient_descendant_connection[True]`
- kind: test bug
- PR: #2378

Stopping while process inspection was blocked discarded an already observed backend
match. Publish the match before optional inspection and freeze it on stop.
