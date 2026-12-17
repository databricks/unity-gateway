- date: 2026-12-09
- test: `tests/test_gateway_proxy_security.py::test_forwards_only_to_configured_workspace_with_query_and_refreshed_token`
- kind: test bug
- PR: #2259

The new mocked outbound response initially used an already-consumed body. Use a streaming
ByteStream so the real response relay can consume it once.
