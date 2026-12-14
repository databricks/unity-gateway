- date: 2026-12-07
- test: `tests/test_databricks.py::TestListAllMcpServices::test_metastore_pages_stream_with_metadata_before_callbacks`
- kind: change detector
- PR: #2190

The fixture included a service with `config.connection.status: FAILED`, a field shape the API
never returns, and expected the dead listing filter to drop it. Removing that filter made the
service appear in the result. The entry was removed from the fixture; the test still checks
paging, streaming order and metadata.
