- date: 2026-12-07
- test: `tests/test_databricks.py::TestListMcpServices::test_rejects_explicit_non_active_status`
- kind: change detector
- PR: #2190

The test fed `config.connection.status: FAILED` to `list_mcp_services` and asserted the entry
was dropped. The API never returns `config.connection` (the source connection lives under
`config.source_connection` and the BASIC listing view omits it), so the filter it pinned was dead
code. Removing that filter failed the test. It is replaced by
`test_keeps_services_whatever_their_connection_state`, which uses the real field shape and asserts
the listing keeps such services, since a strict listing drives removal of managed servers.
`ug mcp add` now warns about broken connections with a per-service lookup instead.
